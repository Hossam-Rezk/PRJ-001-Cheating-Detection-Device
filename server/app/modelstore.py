"""Load trained models and predict. No scikit-learn import here: the cloud
deployment runs from the portable weights (weights.py)."""
import json

from .config import MODELS_DIR, TARGET_LABEL
from .features import FEATURE_NAMES
from .weights import Forest

ACTIVE_FILE = MODELS_DIR / "active.json"


class ModelStore:
    def __init__(self, portable=False):
        self.portable = portable   # use weights.npz instead of the scikit-learn model
        self.model = None
        self.meta = None
        self.threshold = 0.5
        self.stale = None   # version that was trained on a different feature list
        active = json.loads(ACTIVE_FILE.read_text()).get("version") if ACTIVE_FILE.exists() else None
        if active:
            try:
                self.activate(active)
            except FileNotFoundError:
                pass

    def list(self):
        out = []
        for p in sorted(MODELS_DIR.glob("v*/meta.json"), reverse=True):
            m = json.loads(p.read_text())
            out.append({k: m.get(k) for k in ("version", "created", "algorithm", "test_accuracy", "macro_f1",
                                              "meets_requirement", "synthetic_share", "split_mode", "n_sessions")}
                       | {"active": self.meta is not None and self.meta["version"] == m["version"],
                          "fpr": m.get("target", {}).get("fpr")})
        return out

    def get_meta(self, version):
        return json.loads((MODELS_DIR / version / "meta.json").read_text())

    def activate(self, version):
        if self.portable:
            est = Forest(MODELS_DIR / version / "weights.npz")
            bundle = {"model": est, "classes": est.classes_, "features": est.info["features"]}
        else:
            import joblib
            bundle = joblib.load(MODELS_DIR / version / "model.joblib")
        if list(bundle.get("features") or []) != FEATURE_NAMES:
            # trained before the feature list changed: its inputs no longer line up
            self.model, self.meta, self.stale = None, None, version
            print(f"[model] {version} was trained on an older feature list and cannot be used. "
                  "Train a new one: python server/cli.py train")
            return
        self.stale = None
        est = bundle["model"]
        if hasattr(est, "n_jobs"):
            est.n_jobs = 1  # single-sample live inference: threads only add latency
        self.model = bundle
        self.meta = self.get_meta(version)
        self.threshold = self.meta.get("target", {}).get("threshold", 0.5)
        if self.portable:
            self.threshold = est.info["threshold"]
            self.meta |= {k: est.info[k] for k in ("algorithm", "test_accuracy")}
        else:
            ACTIVE_FILE.write_text(json.dumps({"version": version}))

    def deactivate(self):
        self.model, self.meta = None, None
        ACTIVE_FILE.unlink(missing_ok=True)

    def predict(self, vec):
        if not self.model:
            return None
        m = self.model["model"]
        p = m.predict_proba(vec.reshape(1, -1))[0]
        probs = {c: float(p[list(m.classes_).index(c)]) for c in self.model["classes"]}
        return {"probs": probs, "label": max(probs, key=probs.get), "p_target": probs.get(TARGET_LABEL, 0.0)}
