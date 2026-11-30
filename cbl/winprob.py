"""Win-probability model: P(blue side wins | game state at minute m).

One L2-regularised logistic regression per 5-minute bucket, fitted with Newton's method
(numpy only). Features are blue-minus-red differences of gold, XP, kills, towers,
inhibitors, dragons, barons, elder dragons, void grubs and heralds.
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from .db import FC

FEATURES = ["bias", "gold_k", "xp_k", "kills", "towers", "inhibs", "dragons", "barons",
            "elders", "grubs", "heralds"]
BUCKET_MIN = 5
N_BUCKETS = 8  # 0-4, 5-9, ..., 35+


def features(frames: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """frames (n, len(FRAME_COLS)) -> X (n, len(FEATURES)), bucket index (n,)"""
    f = frames.astype(np.float64)
    d = lambda name: f[:, FC[name + "100"]] - f[:, FC[name + "200"]]
    X = np.column_stack([
        np.ones(len(f)),
        d("gold") / 1000.0,
        d("xp") / 1000.0,
        d("kills"),
        d("towers"),
        d("inhibs"),
        d("dragons"),
        d("barons"),
        d("elders"),
        d("grubs"),
        d("heralds"),
    ])
    minute = f[:, FC["ts"]] / 60.0
    bucket = np.minimum((minute // BUCKET_MIN).astype(int), N_BUCKETS - 1)
    return X, bucket


def _sigmoid(z):
    return 1.0 / (1.0 + np.exp(-np.clip(z, -30, 30)))


def fit_logistic(X: np.ndarray, y: np.ndarray, l2: float = 1.0, iters: int = 30) -> np.ndarray:
    w = np.zeros(X.shape[1])
    reg = np.full(X.shape[1], l2)
    reg[0] = 1e-6  # don't shrink the intercept
    for _ in range(iters):
        p = _sigmoid(X @ w)
        g = X.T @ (p - y) + reg * w
        h = (X * (p * (1 - p))[:, None]).T @ X + np.diag(reg)
        try:
            step = np.linalg.solve(h, g)
        except np.linalg.LinAlgError:
            step = np.linalg.lstsq(h, g, rcond=None)[0]
        w -= step
        if np.max(np.abs(step)) < 1e-7:
            break
    return w


class WinProbModel:
    def __init__(self, weights: list[list[float]], metrics: list[dict] | None = None):
        self.weights = np.array(weights, dtype=np.float64)
        self.metrics = metrics or []

    def predict(self, frames: np.ndarray) -> np.ndarray:
        """P(team 100 wins) at each frame."""
        X, b = features(frames)
        z = np.einsum("ij,ij->i", X, self.weights[b])
        return _sigmoid(z)

    def to_json(self) -> dict:
        return {"features": FEATURES, "bucket_minutes": BUCKET_MIN,
                "weights": self.weights.round(6).tolist(), "metrics": self.metrics}

    def save(self, path: Path) -> None:
        path.write_text(json.dumps(self.to_json(), indent=1), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "WinProbModel":
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(data["weights"], data.get("metrics"))


def train(frame_sets: list[np.ndarray], winners: list[int], seed: int = 7,
          l2: float = 1.0) -> WinProbModel:
    """frame_sets[i]: frames of match i; winners[i]: 100 or 200."""
    Xs, bs, ys, gs = [], [], [], []
    rng = np.random.default_rng(seed)
    holdout = rng.random(len(frame_sets)) < 0.2
    for i, (fr, win) in enumerate(zip(frame_sets, winners)):
        X, b = features(fr)
        Xs.append(X)
        bs.append(b)
        ys.append(np.full(len(X), 1.0 if win == 100 else 0.0))
        gs.append(np.full(len(X), holdout[i]))
    X = np.vstack(Xs)
    b = np.concatenate(bs)
    y = np.concatenate(ys)
    test = np.concatenate(gs)

    weights = []
    metrics = []
    prev = np.zeros(X.shape[1])
    for k in range(N_BUCKETS):
        tr = (b == k) & ~test
        te = (b == k) & test
        if tr.sum() < 50:
            w = prev.copy()  # not enough data this late: reuse the previous bucket
        else:
            w = fit_logistic(X[tr], y[tr], l2=l2)
        weights.append(w)
        prev = w
        if te.sum() > 0:
            p = _sigmoid(X[te] @ w)
            yt = y[te]
            eps = 1e-9
            metrics.append({
                "bucket": f"{k * BUCKET_MIN}-{k * BUCKET_MIN + BUCKET_MIN - 1}" if k < N_BUCKETS - 1
                else f"{k * BUCKET_MIN}+",
                "n_test": int(te.sum()),
                "accuracy": round(float(((p > 0.5) == (yt > 0.5)).mean()), 4),
                "logloss": round(float(-(yt * np.log(p + eps) + (1 - yt) * np.log(1 - p + eps)).mean()), 4),
                "brier": round(float(((p - yt) ** 2).mean()), 4),
            })
    return WinProbModel([w.tolist() for w in weights], metrics)
