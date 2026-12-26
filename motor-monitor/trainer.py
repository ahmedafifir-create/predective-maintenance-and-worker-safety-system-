"""Batch training for the same LSTM autoencoder used by inference.py."""
import csv
from collections import deque
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import time

import numpy as np

from features import FEATURE_COLUMNS, SENSORS, WINDOW, WINDOW_SECONDS, FeatureStream
from inference import load_model
from operating_mode import RESUME_WINDOWS, RUNNING_CURRENT_A

DENSE = ("bottleneck", "decoder_seed", "readout")
RECURRENT = ("encoder", "decoder")
KEYS = [layer + "." + name for layer in DENSE for name in ("weight", "bias")]
KEYS += [layer + "." + name for layer in RECURRENT
         for name in ("weight_ih_l0", "weight_hh_l0", "bias_ih_l0", "bias_hh_l0")]


def lstm(x, p, layer, initial=None):
    """Time-major arrays. Retain the activations needed for reverse-mode differentiation."""
    wi, wh, bi, bh = [p[layer + "." + name] for name in
                      ("weight_ih_l0", "weight_hh_l0", "bias_ih_l0", "bias_hh_l0")]
    h = np.zeros((len(x[0]), wh.shape[1]), dtype=x.dtype) if initial is None else initial
    cell = np.zeros_like(h)
    steps, out = [], []
    for drive in x @ wi.T + bi + bh:
        gates = drive + h @ wh.T
        i, f, g, o = np.split(1 / (1 + np.exp(-np.clip(gates, -80, 80))), 4, axis=1)
        g = np.tanh(gates[:, 2*h.shape[1]:3*h.shape[1]])
        prev = cell
        cell = f * prev + i * g
        c = np.tanh(cell)
        steps.append((i, f, g, o, prev, c, h))
        h = o * c
        out.append(h)

    def backward(dout, grads):
        dh = np.zeros_like(h)
        dc = np.zeros_like(h)
        dgates = np.empty((*x.shape[:2], len(wi)), dtype=x.dtype)
        for t in reversed(range(len(x))):
            i, f, g, o, prev, c, _ = steps[t]
            dh += dout[t]
            dc += dh * o * (1 - c*c)
            grad = np.concatenate((dc*g*i*(1-i), dc*prev*f*(1-f),
                                   dc*i*(1-g*g), dh*c*o*(1-o)), axis=1)
            dgates[t] = grad
            dh = grad @ wh
            dc *= f
        flat = dgates.reshape(-1, len(wi))
        grads[layer + ".weight_ih_l0"] = flat.T @ x.reshape(-1, x.shape[-1])
        grads[layer + ".weight_hh_l0"] = flat.T @ np.concatenate([s[-1] for s in steps])
        grads[layer + ".bias_ih_l0"] = grads[layer + ".bias_hh_l0"] = flat.sum(axis=0)
        return dgates @ wi, dh
    return np.stack(out), backward


def loss_and_grad(batch, p):
    x = batch.transpose(1, 0, 2)
    encoded, back_enc = lstm(np.clip(x, -50, 50), p, "encoder")
    context = np.tanh(encoded[-1] @ p["bottleneck.weight"].T + p["bottleneck.bias"])
    seed = np.tanh(context @ p["decoder_seed.weight"].T + p["decoder_seed.bias"])
    decoded, back_dec = lstm(np.repeat(context[None], len(x), axis=0), p, "decoder", seed)
    diff = decoded @ p["readout.weight"].T + p["readout.bias"] - x
    # Smooth L1 loss limits the influence of outliers while approximating the deployed MAE.
    mag = np.abs(diff)
    loss = np.where(mag <= 1, diff*diff/2, mag - 0.5).mean()
    d = np.clip(diff, -1, 1) / diff.size
    grads = {"readout.weight": d.reshape(-1, d.shape[-1]).T @ decoded.reshape(-1, decoded.shape[-1]),
             "readout.bias": d.sum(axis=(0, 1))}
    dc, ds = back_dec(d @ p["readout.weight"], grads)
    ds *= 1 - seed*seed
    grads["decoder_seed.weight"] = ds.T @ context
    grads["decoder_seed.bias"] = ds.sum(axis=0)
    dz = (dc.sum(axis=0) + ds @ p["decoder_seed.weight"]) * (1 - context*context)
    grads["bottleneck.weight"] = dz.T @ encoded[-1]
    grads["bottleneck.bias"] = dz.sum(axis=0)
    de = np.zeros_like(encoded)
    de[-1] = dz @ p["bottleneck.weight"]
    back_enc(de, grads)
    return float(loss), grads


def sequences(path, length, report):
    """Never bridge files, gaps, invalid windows or stopped periods."""
    stream = FeatureStream()
    recent = deque(maxlen=length)
    running, previous = 0, None
    size = path.stat().st_size
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        if not {"timestamp_utc", *SENSORS}.issubset(reader.fieldnames or []):
            raise ValueError(f"{path.name} is missing required columns.")
        for n, row in enumerate(reader):
            if n % 16384 == 0:
                report(source.buffer.tell() / size)
            stamp = datetime.fromisoformat(row["timestamp_utc"])
            win = stream.push(stamp, row)
            if win is None:
                continue
            if previous and win["timestamp_utc"] - previous != WINDOW:
                running = 0
                recent.clear()
            previous = win["timestamp_utc"]
            if (win["current_median_a"] or 0) < RUNNING_CURRENT_A:
                running = 0
                recent.clear()
                continue
            running += 1
            if running == RESUME_WINDOWS:
                stream = FeatureStream()
                previous = None
            if running <= RESUME_WINDOWS or not win["eligible"] or "suspect" in win["quality_flags"]:
                recent.clear()
                continue
            recent.append([win[name] for name in FEATURE_COLUMNS])
            if len(recent) == length:
                yield list(recent)


def optimize(x, archive, fresh, epochs, report):
    rng = np.random.default_rng(42)
    if fresh:
        archive["centers"] = np.median(x, axis=(0, 1))
        archive["scales"] = np.maximum(x.std(axis=(0, 1)), [0.05, 0.25, 0.005, 0.01, 0.01])
        archive["current_representation"] = np.array("signed")
        for key in KEYS:
            shape = archive[key].shape
            if "weight" in key:
                bound = np.sqrt(6 / sum(shape))
                archive[key] = rng.uniform(-bound, bound, size=shape).astype("f")
            else:
                archive[key] = np.zeros(shape, dtype="f")
                if "bias_ih" in key:
                    np.split(archive[key], 4)[1][:] = 1
    if str(archive.get("current_representation", "signed")) == "magnitude":
        x[:, :, 2] = abs(x[:, :, 2])
    x = np.clip((x - archive["centers"]) / archive["scales"], -1e6, 1e6).astype("f")
    step = int(archive.get("steps", 0)) if not fresh else 0
    for k in KEYS:
        for prefix in ("m/", "v/"):
            if not step:
                archive[prefix + k] = np.zeros_like(archive[k])
    rate = 0.002 if fresh else 0.0005
    for epoch in range(epochs):
        total = 0.
        order = rng.permutation(len(x))
        for start in range(0, len(x), 32):
            batch = x[order[start:start+32]]
            loss, grads = loss_and_grad(batch, archive)
            if not np.isfinite(loss):
                raise ValueError("Training became unstable. Check the input data.")
            total += loss * len(batch)
            step += 1
            for key in KEYS:
                g = grads[key]
                m, v = archive["m/" + key], archive["v/" + key]
                m *= 0.9
                m += 0.1 * g
                v *= 0.999
                v += 0.001 * g*g
                archive[key] -= rate * (m / (1 - 0.9**step)) / (np.sqrt(v / (1 - 0.999**step)) + 1e-8)
        report(epoch + 1, total / len(x))
    archive["steps"] = np.array(step)


def train(spec, publish):
    base = Path(spec["base"])
    model = load_model(base)
    if model.feature_names != FEATURE_COLUMNS or model.window_seconds != WINDOW_SECONDS:
        raise ValueError("Incompatible model features.")
    with np.load(base, allow_pickle=False) as saved:
        archive = dict(saved)
    files = [Path(f) for f in spec["files"]]
    data, skipped = [], []
    for index, path in enumerate(files):
        def progress(fraction):
            publish(stage="Reading CSV", file=path.name, sequences=len(data),
                    percent=round(50 * (index + fraction) / len(files), 1))
        progress(0)
        before = len(data)
        for seq in sequences(path, model.sequence_windows, progress):
            data.append(seq)
        if len(data) == before:
            skipped.append(path.name)
    if len(data) < 2:
        raise ValueError("Need two complete sequences. Record at least 3 minutes with all sensors live and current above +0.10 A.")
    x = np.asarray(data, dtype=float)
    del data
    losses = []
    def on_epoch(epoch, loss):
        losses.append(loss)
        publish(stage="Training", epoch=epoch, sequences=len(x), skipped=skipped,
                loss=loss, percent=50 + 49 * epoch / spec["epochs"])
    publish(stage="Training", sequences=len(x), skipped=skipped, percent=50)
    optimize(x, archive, spec["fresh"], spec["epochs"], on_epoch)
    meta = dict(name=spec["name"], parent=spec["parent"], datasets=[f.name for f in files],
                skipped=skipped, sequences=len(x), losses=losses, epochs=spec["epochs"],
                created=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    archive["training_metadata"] = np.array(json.dumps(meta))
    output = Path(spec["output"])
    pending = output.with_suffix(".pending")
    try:
        with pending.open("xb") as dest:
            np.savez(dest, **archive)
        score, _ = load_model(pending).score(x[0])
        if not np.isfinite(score):
            raise ValueError("Model did not pass the inference check.")
        pending.replace(output)
    finally:
        pending.unlink(missing_ok=True)


if __name__ == "__main__":
    if hasattr(os, "nice"):
        os.nice(8)
    def publish(**values):
        print(json.dumps(values, allow_nan=False), flush=True)
    try:
        train(json.load(sys.stdin), publish)
    except (ValueError, OSError, csv.Error, KeyError, TypeError) as exc:
        publish(error=str(exc))
        sys.exit(1)

