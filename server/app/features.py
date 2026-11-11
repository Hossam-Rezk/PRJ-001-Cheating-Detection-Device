"""Turn raw Pico frames into the feature vector used by the ML model.

The same extractor is used live and when replaying recorded sessions for
training, so a model always sees features computed the same way.
"""
from collections import deque

import numpy as np

from . import ble as blelib

FEATURE_NAMES = [
    "hall_dev_mean",      # mean |sample - baseline| in this frame
    "hall_dev_max",       # max  |sample - baseline| in this frame
    "hall_signed_mean",   # mean (sample - baseline): pole / orientation
    "hall_frame_std",     # within-frame noise
    "hall_win_dev_mean",  # mean deviation over the ~1 s window
    "hall_win_std",       # std of frame means over the window
    "hall_win_p2p",       # peak-to-peak of frame means over the window
    "hall_slope",         # trend of frame means (counts per frame)
    "hall_digital",       # KY-024 comparator output
    "moving",             # motors running (they add magnetic noise)
    "ble_count",
    "ble_audio_count",
    "ble_audio_max_rssi",
    "ble_audio_rssi_delta",
    "ble_apple_count",
    "ble_max_rssi",
    # GY-271 compass (all 0 when the compass is missing or faulty)
    "mag_ok",             # 1 when the compass reading is valid
    "mag_dev",            # | |B| - |B baseline| | in microtesla (insensitive to turning)
    "mag_vec_dev",        # |B - B baseline| in microtesla (most sensitive when parked)
    "mag_win_std",        # std of |B| over the ~1 s window
    "mag_win_p2p",        # peak-to-peak of |B| over the window
]

WINDOW = 10
NO_RSSI = -100.0


class FeatureExtractor:
    def __init__(self, window: int = WINDOW):
        self.means = deque(maxlen=window)
        self.audio_rssi = deque(maxlen=window)
        self.mag_norms = deque(maxlen=window)
        self.mag_ref = None   # first valid reading: baseline when none is calibrated

    def reset(self):
        self.means.clear()
        self.audio_rssi.clear()
        self.mag_norms.clear()
        self.mag_ref = None

    def _mag(self, frame, mag_baseline):
        mag = frame.get("mag")
        if not frame.get("mag_ok") or not isinstance(mag, (list, tuple)) or len(mag) != 3:
            self.mag_norms.clear()
            return {"mag_ok": 0.0, "mag_dev": 0.0, "mag_vec_dev": 0.0, "mag_win_std": 0.0, "mag_win_p2p": 0.0}, None
        b = np.asarray(mag, dtype=float)
        if mag_baseline is not None and len(mag_baseline) == 3:
            ref = np.asarray(mag_baseline, dtype=float)
        else:
            if self.mag_ref is None:
                self.mag_ref = b
            ref = self.mag_ref
        norm = float(np.linalg.norm(b))
        self.mag_norms.append(norm)
        mn = np.asarray(self.mag_norms)
        return {"mag_ok": 1.0, "mag_dev": abs(norm - float(np.linalg.norm(ref))),
                "mag_vec_dev": float(np.linalg.norm(b - ref)),
                "mag_win_std": float(mn.std()), "mag_win_p2p": float(mn.max() - mn.min())}, norm

    def extract(self, frame: dict, baseline: float, ignored_macs=frozenset(),
                mag_baseline=None) -> tuple[np.ndarray, dict]:
        samples = frame.get("hall") or [frame.get("hall_analog", baseline)]
        x = np.asarray(samples, dtype=float)
        dev = x - baseline
        fmean = float(x.mean())
        self.means.append(fmean)
        m = np.asarray(self.means)
        mdev = np.abs(m - baseline)
        slope = float(np.polyfit(np.arange(len(m)), m, 1)[0]) if len(m) >= 3 else 0.0

        devices = []
        for d in frame.get("ble") or []:
            if d.get("mac") in ignored_macs:
                continue
            info = blelib.classify(d)
            devices.append({**d, **info})
        audio = [d for d in devices if d["audio"]]
        audio_max = max((d["rssi"] for d in audio), default=NO_RSSI)
        self.audio_rssi.append(audio_max)
        delta = audio_max - self.audio_rssi[0] if len(self.audio_rssi) > 1 else 0.0

        f = {
            "hall_dev_mean": float(np.abs(dev).mean()),
            "hall_dev_max": float(np.abs(dev).max()),
            "hall_signed_mean": float(dev.mean()),
            "hall_frame_std": float(x.std()),
            "hall_win_dev_mean": float(mdev.mean()),
            "hall_win_std": float(m.std()),
            "hall_win_p2p": float(m.max() - m.min()),
            "hall_slope": slope,
            "hall_digital": float(frame.get("hall_digital", 0)),
            "moving": float(frame.get("motor", "S") != "S"),
            "ble_count": float(len(devices)),
            "ble_audio_count": float(len(audio)),
            "ble_audio_max_rssi": float(audio_max),
            "ble_audio_rssi_delta": float(delta),
            "ble_apple_count": float(sum(1 for d in devices if (d.get("mfg") or "").startswith("4c00"))),
            "ble_max_rssi": float(max((d["rssi"] for d in devices), default=NO_RSSI)),
        }
        mag_f, mag_norm = self._mag(frame, mag_baseline)
        f.update(mag_f)
        vec = np.array([f[n] for n in FEATURE_NAMES], dtype=float)
        return vec, {"features": f, "devices": devices, "mag_norm": mag_norm}
