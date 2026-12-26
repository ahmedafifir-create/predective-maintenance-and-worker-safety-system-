"""Run the trained motor autoencoder on a Raspberry Pi with NumPy alone."""

from pathlib import Path

import numpy as np


FEATURE_LABELS = {
    "temperature_rate_c_per_min": "Temperature trend",
    "sound_median_db": "Relative sound",
    "current_median_a": "DC current",
    "vibration_dynamic_rms": "Vibration RMS",
    "vibration_dynamic_p95": "Vibration 95th percentile",
}


def lstm_layer(inputs, parameters, initial_hidden=None):
    input_weights, hidden_weights, input_bias, hidden_bias = parameters
    hidden_size = hidden_weights.shape[1]
    hidden = np.zeros(hidden_size, dtype=np.float32) if initial_hidden is None else initial_hidden
    cell = np.zeros(hidden_size, dtype=np.float32)
    outputs = np.empty((len(inputs), hidden_size), dtype=np.float32)
    driving_terms = inputs @ input_weights.T + input_bias
    for index, driving_term in enumerate(driving_terms):
        gates = driving_term + (hidden_weights @ hidden + hidden_bias)
        input_gate, forget_gate, candidate, output_gate = np.split(gates, 4)
        sigmoid_inputs = np.clip(np.stack((input_gate, forget_gate, output_gate)), -80, 80)
        inserted, retained, exposed = 1.0 / (1.0 + np.exp(-sigmoid_inputs))
        cell = retained * cell + inserted * np.tanh(candidate)
        hidden = exposed * np.tanh(cell)
        outputs[index] = hidden
    return outputs


def layer_weights(archive, layer, recurrent=False):
    names = ("weight_ih_l0", "weight_hh_l0", "bias_ih_l0", "bias_hh_l0") if recurrent else ("weight", "bias")
    weights = tuple(np.asarray(archive[f"{layer}.{name}"], dtype=np.float32) for name in names)
    if not all(np.isfinite(values).all() for values in weights):
        raise ValueError(f"The exported {layer} layer has non-finite weights.")
    return weights


class MotorAutoencoder:
    def __init__(self, archive, current_representation="signed"):
        self.feature_names = tuple(str(name) for name in archive["feature_names"])
        if current_representation not in {"signed", "magnitude"}:
            raise ValueError("Unsupported current representation.")
        self.current_representation = current_representation
        self.current_index = self.feature_names.index("current_median_a") if current_representation == "magnitude" else None
        self.sequence_windows = int(archive["sequence_windows"].item())
        self.window_seconds = int(archive["window_seconds"].item())
        self.warning_threshold = float(archive["warning_threshold"].item())
        self.alert_threshold = float(archive["alert_threshold"].item())
        self.centers = np.asarray(archive["centers"], dtype=np.float64)
        self.scales = np.asarray(archive["scales"], dtype=np.float64)
        self.encoder = layer_weights(archive, "encoder", recurrent=True)
        self.bottleneck = layer_weights(archive, "bottleneck")
        self.decoder_seed = layer_weights(archive, "decoder_seed")
        self.decoder = layer_weights(archive, "decoder", recurrent=True)
        self.readout = layer_weights(archive, "readout")

        feature_count = len(self.feature_names)
        if self.centers.shape != (feature_count,) or self.scales.shape != (feature_count,):
            raise ValueError("The exported normalization does not match the feature list.")
        if not np.isfinite(self.centers).all() or not np.isfinite(self.scales).all() or not (self.scales > 0).all():
            raise ValueError("The exported normalization must use finite centers and positive scales.")
        if not 0 < self.warning_threshold < self.alert_threshold < np.inf:
            raise ValueError("The exported Warning and Alert thresholds are inconsistent.")
        if self.sequence_windows < 1 or self.window_seconds < 1:
            raise ValueError("The exported window configuration is invalid.")

    def score(self, sequence):
        """Return reconstruction error and the two channels with the largest error."""
        values = np.asarray(sequence, dtype=np.float64)
        shape = (self.sequence_windows, len(self.feature_names))
        if values.shape != shape or not np.isfinite(values).all():
            raise ValueError(f"The model needs a finite sequence with shape {shape}.")
        if self.current_index is not None:
            values = values.copy()
            values[:, self.current_index] = np.abs(values[:, self.current_index])

        with np.errstate(over="ignore"):
            standardized = np.clip((values - self.centers) / self.scales, -1e6, 1e6).astype(np.float32)
        encoded = lstm_layer(np.clip(standardized, -50, 50), self.encoder)
        context = np.tanh(self.bottleneck[0] @ encoded[-1] + self.bottleneck[1])
        seed = np.tanh(self.decoder_seed[0] @ context + self.decoder_seed[1])
        decoder_input = np.repeat(context[None, :], self.sequence_windows, axis=0)
        decoded = lstm_layer(decoder_input, self.decoder, seed)
        reconstruction = decoded @ self.readout[0].T + self.readout[1]
        errors = np.abs(standardized - reconstruction).mean(axis=0)
        largest = np.argsort(-errors, kind="stable")[:2]
        reasons = []
        for index in largest:
            feature = self.feature_names[index]
            label = FEATURE_LABELS.get(feature, feature.replace("_", " "))
            if index == self.current_index:
                label = "DC current magnitude"
            reasons.append(f"{label} {errors[index]:.2f} normalized reconstruction error")
        return float(errors.mean()), " · ".join(reasons)


def load_model(path=None):
    """Load the numeric export without pickle or training dependencies."""
    if path is None:
        path = Path(__file__).with_name("model.npz")
    with np.load(path, allow_pickle=False) as archive:
        version = archive["format_version"].item()
        if version == 1:
            return MotorAutoencoder(archive)
        if version == 2:
            return MotorAutoencoder(archive, str(archive["current_representation"].item()))
        raise ValueError("Unsupported motor autoencoder export format.")
