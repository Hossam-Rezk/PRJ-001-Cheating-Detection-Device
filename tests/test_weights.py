"""The deployed weights must give the same answers as the trained scikit-learn model."""
import json
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))

from app.config import MODELS_DIR  # noqa: E402
from app.dataset import Dataset  # noqa: E402
from app.weights import Forest  # noqa: E402


def test_weights_match_sklearn():
    import joblib
    vdir = MODELS_DIR / json.loads((MODELS_DIR / "active.json").read_text())["version"]
    X, y, _, _ = Dataset().build_matrix()
    X = X[::5]
    bundle, forest = joblib.load(vdir / "model.joblib"), Forest(vdir / "weights.npz")
    assert forest.info["features"] == bundle["features"]
    a, b = bundle["model"].predict_proba(X), forest.predict_proba(X)
    assert len(X) > 1000
    assert np.abs(a - b).max() < 1e-9
