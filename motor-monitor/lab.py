"""Local CSV capture controls, model library and isolated training jobs."""
import csv
import hmac
from functools import lru_cache
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from threading import Lock, Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4
from zipfile import BadZipFile
import zlib

import numpy as np
from features import SENSORS
from inference import load_model

HERE = Path(__file__).resolve().parent
COLLECTOR = "http://127.0.0.1:8765/api/datasets"
DATASETS = HERE.parent / "ds18b20-dashboard" / "datasets"
LIBRARY = HERE / "models"
CSV = re.compile(r"dataset-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}\.csv")
MODEL = re.compile(r"(?:signed-v1|magnitude-v2|run-[0-9a-f]{12})\.npz")
ACTIONS = {"/api/recordings/start", "/api/recordings/stop", "/api/training/start", "/api/training/cancel"}
ACTIONS.update({"/api/recordings/delete", "/api/training/delete", "/api/training/activate", "/api/history/cloud-preview",
                "/api/history/cloud-delete"})
MODEL_ERRORS = (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError,
                ArithmeticError, BadZipFile, EOFError, zlib.error)
DELETE_KEY = Path.home() / ".config" / "motor-monitor" / "delete-code"


def authorize(data):
    code = data.get("code")
    if (not isinstance(code, str) or not code.isascii() or len(code) < 12
            or not DELETE_KEY.is_file() or not hmac.compare_digest(code, DELETE_KEY.read_text().strip())):
        raise PermissionError("Invalid deletion code.")


class Conflict(Exception):
    pass


def collector(action=None):
    request = Request(COLLECTOR + ("/" + action if action else ""))
    if action:
        request.data = b""
        request.add_header("Content-Type", "application/json")
    try:
        with urlopen(request, timeout=6 if action else 2) as response:
            return json.load(response)
    except HTTPError as exc:
        with exc:
            raise Conflict(json.load(exc).get("error", "Recorder request failed.")) from None
    except OSError:
        raise Conflict("Cannot reach the sensor collector. Check port 8765.") from None


@lru_cache(maxsize=1024)
def dataset_info(path, size, modified):
    with path.open(encoding="utf-8-sig", newline="") as source:
        fields = next(csv.reader(source), [])
        compatible = {"timestamp_utc", *SENSORS}.issubset(fields)
        populated = bool(source.readline().strip())
    summary = {}
    try:
        summary = json.loads(path.with_suffix(".csv.json").read_text())
    except (OSError, ValueError):
        pass
    issue = ""
    if not compatible:
        issue = "Legacy columns"
    elif not populated:
        issue = "Empty file"
    elif summary.get("seconds", 121) < 120:
        issue = "Too short"
    elif summary.get("missing", 0) == summary.get("rows", -1):
        issue = "Missing sensors"
    return {"id": path.name, "bytes": size, "issue": issue, "stats": summary}


def recordings():
    state = collector()
    files = []
    for name in state["files"]:
        path = DATASETS / name
        if CSV.fullmatch(name) and not path.is_symlink() and path.is_file():
            stat = path.stat()
            files.append(dataset_info(path, stat.st_size, stat.st_mtime_ns))
    state["files"] = files
    state["free"] = shutil.disk_usage(DATASETS.parent).free
    return state


@lru_cache(maxsize=256)
def model_info(path, modified):
    names = {"signed-v1.npz": "Original · signed current", "magnitude-v2.npz": "Original · current magnitude"}
    with np.load(path, allow_pickle=False) as a:
        meta = json.loads(str(a["training_metadata"])) if "training_metadata" in a else {}
        return {"id": path.name, "name": meta.get("name", names.get(path.name, "Default model")),
                "warning": float(a["warning_threshold"]), "alert": float(a["alert_threshold"]),
                "created": meta.get("created"), "epochs": meta.get("epochs"), "parent": meta.get("parent"),
                "loss": meta["losses"][-1] if meta.get("losses") else None,
                "sequences": meta.get("sequences"), "datasets": meta.get("datasets", []),
                "skipped": meta.get("skipped", [])}


def describe_model(name, path):
    item = model_info(path, path.stat().st_mtime_ns)
    label = "Default model" if name == "live.npz" else item["name"]
    if name.startswith("run-"):
        label += " · " + name[4:10]
    result = {**item, "id": name, "label": label}
    # A bad archive must not prevent the rest of the library from being served.
    json.dumps(result, allow_nan=False)
    return result


class Lab:
    def __init__(self, live):
        self.live = live.resolve()
        self.active_id = "live.npz"
        self.selection_error = ""
        self.lock = Lock()
        self.job = {"state": "idle"}
        self.process = None

    def models(self):
        paths = [p for p in LIBRARY.glob("*.npz") if MODEL.fullmatch(p.name)
                 and not p.is_symlink() and p.is_file()]
        paths.sort(key=lambda p: p.stat().st_mtime_ns, reverse=True)
        return {"live.npz": self.live, **{p.name: p for p in paths}}

    def status(self):
        with self.lock:
            models = []
            for name, path in self.models().items():
                try:
                    models.append(describe_model(name, path))
                except MODEL_ERRORS:
                    models.append({"id": name, "label": name, "issue": "Unreadable model file"})
            return {"models": models, "job": self.job.copy(), "active_id": self.active_id,
                    "selection_error": self.selection_error}

    def restore(self, monitor):
        selection = LIBRARY / "active.json"
        if not selection.exists():
            return
        try:
            saved = json.loads(selection.read_text())
            if saved["default"] == str(self.live):
                self.activate(saved["id"], monitor, persist=False)
        except (OSError, ValueError, KeyError, TypeError, Conflict):
            logging.warning("Could not restore the selected model", exc_info=True)
            self.selection_error = "Could not load the saved selection. The default model is active."

    def activate(self, name, monitor, *, persist=True):
        with self.lock:
            models = self.models()
            if not isinstance(name, str) or name not in models:
                raise ValueError("Select an available model from the library.")
            if name == self.active_id and not self.selection_error:
                return
            path = models[name]
            try:
                item = describe_model(name, path)
                model = load_model(path)
                monitor.validate_model(model)
                score, _ = model.score(np.tile(model.centers, (model.sequence_windows, 1)))
                if not np.isfinite(score):
                    raise ValueError("Non-finite test score")
            except MODEL_ERRORS as exc:
                logging.warning("Rejected model %s: %s", name, exc)
                raise ValueError("This model failed the live inference check. The current model is unchanged.") from None

            # Commit the choice before changing running inference. Keep every NPZ intact.
            if persist:
                LIBRARY.mkdir(exist_ok=True, mode=0o700)
                pending = LIBRARY / (uuid4().hex + ".pending")
                try:
                    pending.write_text(json.dumps({"default": str(self.live), "id": name}))
                    pending.replace(LIBRARY / "active.json")
                except OSError:
                    raise Conflict("Could not save the model selection. Check Pi storage and permissions.") from None
                finally:
                    pending.unlink(missing_ok=True)
            monitor.switch_model(model, {"id": name, "label": item["label"]})
            self.active_id = name
            self.selection_error = ""
            logging.info("Activated motor model %s", name)

    def start(self, data):
        files, parent = data.get("files"), data.get("parent")
        name, epochs = data.get("name"), data.get("epochs")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 60 or not name.isprintable():
            raise ValueError("Enter a model name of up to 60 characters.")
        if type(epochs) is not int or not 1 <= epochs <= 200:
            raise ValueError("Choose 1–200 epochs.")
        if not isinstance(files, list) or not 1 <= len(files) <= 100 or not all(
                isinstance(f, str) and CSV.fullmatch(f) for f in files) or len(set(files)) != len(files):
            raise ValueError("Choose 1–100 different completed recordings.")
        available = {f["id"] for f in recordings()["files"] if not f["issue"]}
        if not set(files) <= available:
            raise ValueError("Choose completed recordings with compatible columns and enough data.")
        models = self.models()
        if "parent" not in data or (parent is not None and (not isinstance(parent, str) or parent not in models)):
            raise ValueError("Select an available base model.")
        with self.lock:
            if self.process is not None:
                raise Conflict("A training job is already running.")
            if any(not (DATASETS / f).is_file() for f in files) or (parent and parent not in self.models()):
                raise Conflict("A selected file has been removed. Refresh and retry.")
            LIBRARY.mkdir(exist_ok=True, mode=0o700)
            output = LIBRARY / ("run-" + uuid4().hex[:12] + ".npz")
            spec = dict(base=str(models[parent or "live.npz"]), fresh=parent is None, parent=parent,
                        files=[str(DATASETS / f) for f in files], epochs=epochs,
                        output=str(output), name=name.strip())
            proc = subprocess.Popen([sys.executable, "-B", str(HERE / "trainer.py")],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                    env={**os.environ, "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"})
            self.process = proc
            self.inputs = {*files, parent}
            self.job = dict(state="running", stage="Starting", name=spec["name"], epochs=epochs,
                            percent=0, epoch=0, sequences=0)
            Thread(target=self.watch, args=(proc, spec, output), daemon=True).start()

    def watch(self, proc, spec, output):
        try:
            with proc.stdin:
                json.dump(spec, proc.stdin)
            with proc.stdout:
                for line in proc.stdout:
                    event = json.loads(line)
                    with self.lock:
                        self.job.update(event)
        except (OSError, ValueError):
            logging.exception("Training worker communication failed")
            proc.terminate()
        finally:
            code = proc.wait()
            output.with_suffix(".pending").unlink(missing_ok=True)
            with self.lock:
                if output.is_file():
                    self.job.update(state="complete", percent=100, output=output.name)
                elif self.job["state"] == "cancelling":
                    self.job.update(state="cancelled")
                else:
                    self.job.update(state="failed", error=self.job.get("error") or f"Training stopped (exit {code}).")
                self.process = None

    def cancel(self):
        with self.lock:
            if self.process is not None:
                self.job.update(state="cancelling")
                self.process.terminate()

    def delete_file(self, name, recording):
        if not isinstance(name, str):
            raise ValueError("Select one saved file.")
        with self.lock:
            if self.process is not None and name in self.inputs:
                raise Conflict("This file is being used by the active training job.")
            if recording:
                if not CSV.fullmatch(name) or name not in collector()["files"]:
                    raise Conflict("Only completed recordings can be deleted.")
                path = DATASETS / name
            else:
                if name == self.active_id or not name.startswith("run-") or name not in self.models():
                    raise Conflict("Live and original models are protected.")
                path = LIBRARY / name
            if path.is_symlink() or not path.is_file() or path.samefile(self.live):
                raise Conflict("The selected file is protected or no longer available.")
            path.unlink()
            if recording:
                path.with_suffix(".csv.json").unlink(missing_ok=True)
            elif self.job.get("output") == name:
                self.job = {"state": "idle"}

    def action(self, handler, path):
        try:
            length = handler.headers.get("Content-Length", "")
            if (handler.headers.get_content_type() != "application/json" or handler.headers.get("Transfer-Encoding")
                    or not re.fullmatch(r"[0-9]{1,5}", length) or not 2 <= int(length) <= 8192):
                raise ValueError("Expected a small JSON request.")
            handler.connection.settimeout(5)
            data = json.loads(handler.rfile.read(int(length)))
            if not isinstance(data, dict):
                raise ValueError("Expected a JSON object.")
            if path in ("/api/recordings/delete", "/api/training/delete"):
                authorize(data)
                self.delete_file(data.get("id"), path == "/api/recordings/delete")
            elif path in ("/api/history/cloud-preview", "/api/history/cloud-delete"):
                store = handler.server.history
                if not store or not store.cloud:
                    raise Conflict("Supabase is not configured.")
                confirm = path.endswith("-delete")
                if confirm:
                    authorize(data)
                result = store.cloud_removal(data, confirm)
                handler.history_json(200, result, True)
                return
            elif path == "/api/training/start":
                self.start(data)
            elif path == "/api/training/cancel":
                self.cancel()
            elif path == "/api/training/activate":
                self.activate(data.get("id"), handler.server.monitor)
            elif path == "/api/recordings/start":
                if collector()["target"] != 800:
                    raise Conflict("Configure the collector for 800 Hz before recording.")
                collector("start")
            elif path == "/api/recordings/stop":
                collector("stop")
            handler.history_json(200, {"ok": True}, True)
        except PermissionError:
            handler.history_json(403, {"error": "Check the deletion code or file permissions."}, True)
        except RuntimeError as exc:
            handler.history_json(503, {"error": str(exc)}, True)
        except (ValueError, Conflict) as exc:
            handler.history_json(409 if isinstance(exc, Conflict) else 400, {"error": str(exc)}, True)
        except OSError:
            logging.exception("Could not start recording or training action")
            handler.history_json(503, {"error": "Check the collector and Pi storage."}, True)

    def respond(self, handler, path, body):
        try:
            if path in ("/api/recordings", "/api/training"):
                info = recordings() if path.endswith("recordings") else self.status()
                if path.endswith("recordings"):
                    snap = handler.server.monitor.snapshot(include_history=False)
                    info["reading"] = snap["reading"] if snap["source"]["status"] == "live" else None
                handler.history_json(200, info, body)
                return
            name = path.split("/", 3)[-1]
            if path.startswith("/api/recordings/") and CSV.fullmatch(name) and name in collector()["files"]:
                target = DATASETS / name
                media = "text/csv; charset=utf-8"
            elif path.startswith("/api/training/") and name in self.models():
                target = self.models()[name]
                media = "application/octet-stream"
            else:
                raise FileNotFoundError
            if target.is_symlink() or not target.is_file():
                raise FileNotFoundError
            with target.open("rb") as src:
                handler.send_response(200)
                handler.send_header("Content-Type", media)
                handler.send_header("Content-Disposition", f'attachment; filename="{name}"')
                handler.send_header("Content-Length", str(os.fstat(src.fileno()).st_size))
                handler.send_header("Cache-Control", "no-store")
                handler.end_headers()
                if body:
                    shutil.copyfileobj(src, handler.wfile, 65536)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except FileNotFoundError:
            handler.history_json(404, {"error": "File unavailable."}, body)
        except (OSError, ValueError, Conflict) as exc:
            handler.history_json(503, {"error": str(exc)}, body)

