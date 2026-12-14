"""ML engine: collects labelled samples, (re)trains XGBoost, serves P(Up) predictions.

Lifecycle: COLLECTING -> TRAINING -> READY. The bot does not trade until READY.
"""

from __future__ import annotations

from collections import deque
from enum import Enum
import json
from pathlib import Path
import threading

import numpy as np
from sklearn.metrics import brier_score_loss, roc_auc_score
from xgboost import XGBClassifier

from .config import BotConfig
from .features import FEATURE_NAMES


class ModelStatus(str, Enum):
    COLLECTING = "COLLECTING"
    TRAINING = "TRAINING"
    READY = "READY"


class MLEngine:
    def __init__(self, cfg: BotConfig):
        self.cfg = cfg
        self.status = ModelStatus.COLLECTING
        self.model: XGBClassifier | None = None
        self.X: deque[np.ndarray] = deque(maxlen=cfg.max_train_samples)
        self.y: deque[int] = deque(maxlen=cfg.max_train_samples)
        self.pending: dict[int, list[np.ndarray]] = {}  # window start -> unlabelled vectors
        self.windows_since_train = 0
        self.train_count = 0
        self.metrics: dict[str, float] = {}
        self._lock = threading.Lock()

    # -- data collection ---------------------------------------------------------
    def add_unlabelled(self, window_start: int, vec: np.ndarray) -> None:
        self.pending.setdefault(window_start, []).append(vec)

    def label_window(self, window_start: int, went_up: bool) -> None:
        vecs = self.pending.pop(window_start, [])
        for v in vecs:
            self.X.append(v)
            self.y.append(int(went_up))
        self.windows_since_train += 1
        if self._should_train():
            self.train()

    def _should_train(self) -> bool:
        if len(self.y) < self.cfg.min_train_samples or len(set(self.y)) < 2:
            return False
        return self.model is None or self.windows_since_train >= self.cfg.retrain_every_windows

    # -- training ----------------------------------------------------------------
    def train(self) -> None:
        self.status = ModelStatus.TRAINING
        X = np.vstack(self.X)
        y = np.array(self.y)
        # time-ordered holdout (last 20%) for honest out-of-sample metrics
        cut = int(len(y) * 0.8)
        m = XGBClassifier(**self.cfg.xgb_params)
        m.fit(X[:cut], y[:cut])
        p = m.predict_proba(X[cut:])[:, 1]
        metrics = {"samples": float(len(y)), "holdout_brier": float(brier_score_loss(y[cut:], p))}
        if len(set(y[cut:])) == 2:
            metrics["holdout_auc"] = float(roc_auc_score(y[cut:], p))
        # final model on all data
        final = XGBClassifier(**self.cfg.xgb_params)
        final.fit(X, y)
        with self._lock:
            self.model = final
            self.metrics = metrics
            self.train_count += 1
            self.windows_since_train = 0
            self.status = ModelStatus.READY

    # -- inference ---------------------------------------------------------------
    def predict_up(self, vec: np.ndarray) -> float | None:
        with self._lock:
            if self.model is None:
                return None
            return float(self.model.predict_proba(vec.reshape(1, -1))[0, 1])

    def feature_importance(self, top: int = 8) -> list[tuple[str, float]]:
        if self.model is None:
            return []
        imp = self.model.feature_importances_
        return sorted(zip(FEATURE_NAMES, imp.tolist()), key=lambda t: -t[1])[:top]

    # -- persistence -------------------------------------------------------------
    def save(self, path: str | Path) -> None:
        path = Path(path)
        path.mkdir(parents=True, exist_ok=True)
        if self.model is not None:
            self.model.save_model(path / "xgb.json")
        np.savez_compressed(path / "samples.npz", X=np.array(self.X), y=np.array(self.y))
        (path / "meta.json").write_text(json.dumps({"metrics": self.metrics, "features": FEATURE_NAMES}))

    def load(self, path: str | Path) -> None:
        path = Path(path)
        meta = path / "meta.json"
        if meta.exists() and json.loads(meta.read_text()).get("features") != FEATURE_NAMES:
            return  # saved state was built with a different feature set: start fresh
        if (path / "samples.npz").exists():
            d = np.load(path / "samples.npz")
            for x, y in zip(d["X"], d["y"]):
                self.X.append(x)
                self.y.append(int(y))
        if (path / "xgb.json").exists():
            m = XGBClassifier()
            m.load_model(path / "xgb.json")
            self.model = m
            self.status = ModelStatus.READY
        elif self._should_train():
            self.train()
