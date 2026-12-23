"""Portable model weights: a random forest stored as plain numpy arrays.

The cloud deployment runs the model from data/models/<version>/weights.npz, so it
needs neither scikit-learn nor pickle files (small install, fast start, and a
weights file cannot run code). Results are identical to scikit-learn's.

    python server/app/weights.py      # (re)create weights.npz for the active model
"""
import json

import numpy as np


def export_forest(forest, features, path, **info):
    """Write a fitted RandomForestClassifier to path. info: threshold, algorithm, ..."""
    left, right, feat, thr, val, roots = [], [], [], [], [], []
    offset = 0
    for est in forest.estimators_:
        t = est.tree_
        leaf = t.children_left == -1
        idx = np.arange(t.node_count) + offset
        left.append(np.where(leaf, idx, t.children_left + offset))
        right.append(np.where(leaf, idx, t.children_right + offset))
        feat.append(np.where(leaf, -1, t.feature))
        thr.append(t.threshold)
        v = t.value[:, 0, :]
        val.append(v / v.sum(axis=1, keepdims=True))
        roots.append(offset)
        offset += t.node_count
    meta = {"classes": [str(c) for c in forest.classes_], "features": list(features), **info}
    np.savez_compressed(path, left=np.concatenate(left).astype(np.int32), right=np.concatenate(right).astype(np.int32),
                        feature=np.concatenate(feat).astype(np.int16), threshold=np.concatenate(thr),
                        value=np.concatenate(val), roots=np.array(roots, np.int32), meta=np.array(json.dumps(meta)))


class Forest:
    """Drop-in for the fitted classifier (classes_ and predict_proba)."""

    def __init__(self, path):
        with np.load(path, allow_pickle=False) as z:
            self.info = json.loads(str(z["meta"]))
            # plain lists: much faster than numpy for walking one sample down a tree
            self._left, self._right = z["left"].tolist(), z["right"].tolist()
            self._feature, self._threshold = z["feature"].tolist(), z["threshold"].tolist()
            self._value, self._roots = z["value"], z["roots"].tolist()
        self.classes_ = self.info["classes"]

    def predict_proba(self, X):
        left, right, feature, threshold = self._left, self._right, self._feature, self._threshold
        out = np.empty((len(X), len(self.classes_)))
        for i, row in enumerate(np.asarray(X, dtype=np.float32).tolist()):  # scikit-learn compares float32 inputs
            leaves = []
            for n in self._roots:
                f = feature[n]
                while f >= 0:
                    n = left[n] if row[f] <= threshold[n] else right[n]
                    f = feature[n]
                leaves.append(n)
            out[i] = self._value[leaves].mean(axis=0)
        return out


if __name__ == "__main__":
    from pathlib import Path

    import joblib

    models = Path(__file__).resolve().parents[2] / "data" / "models"
    vdir = models / json.loads((models / "active.json").read_text())["version"]
    bundle = joblib.load(vdir / "model.joblib")
    m = json.loads((vdir / "meta.json").read_text())
    if m["algorithm"] != "random_forest":
        raise SystemExit("The active model is not a random forest: train again to create cloud weights.")
    export_forest(bundle["model"], bundle["features"], vdir / "weights.npz", algorithm=m["algorithm"],
                  threshold=m.get("target", {}).get("threshold", 0.5), test_accuracy=m["test_accuracy"])
    print("Wrote", vdir / "weights.npz")
