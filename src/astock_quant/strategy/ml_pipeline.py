"""Leak-proof ML feature pipeline (DK_I vs DK_L) & FreqAI-style OOD DissimilarityIndex gate.

- `MLFeaturePipeline`: separates `shared_processors`, `infer_processors` (never drops rows,
  never touches labels), and `learn_processors` (training-only filtering/weighting), enforcing
  strict `fit` on training windows before `transform` on inference windows.
- `DissimilarityIndexGate`: fits training feature centroid/scale and computes normalized
  distance `DI_t` at inference time to down-weight ML signals during out-of-distribution regimes.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Protocol

import numpy as np
from pydantic import BaseModel


class PanelProcessor(Protocol):
    def fit(self, X_train: np.ndarray, y_train: np.ndarray | None = None) -> "PanelProcessor": ...
    def transform(self, X: np.ndarray) -> np.ndarray: ...


class InfCleanProcessor:
    """Stateless processor replacing +/-inf with NaN and optional median fill per column."""

    def __init__(self, fill_value: float = 0.0) -> None:
        self.fill_value = float(fill_value)

    def fit(self, X_train: np.ndarray, y_train: np.ndarray | None = None) -> "InfCleanProcessor":
        return self

    def transform(self, X: np.ndarray) -> np.ndarray:
        out = np.asarray(X, dtype=np.float64).copy()
        bad = ~np.isfinite(out)
        if bad.any():
            out[bad] = self.fill_value
        return out


class TrainWindowZScoreProcessor:
    """Stateful z-score normalizer strictly fit on training window statistics."""

    def __init__(self, clip: float = 5.0) -> None:
        self.clip = float(clip)
        self.mean_: np.ndarray | None = None
        self.std_: np.ndarray | None = None

    def fit(self, X_train: np.ndarray, y_train: np.ndarray | None = None) -> "TrainWindowZScoreProcessor":
        arr = np.asarray(X_train, dtype=np.float64)
        self.mean_ = np.nanmean(arr, axis=0)
        std = np.nanstd(arr, axis=0)
        self.std_ = np.where((~np.isfinite(std)) | (std < 1e-12), 1.0, std)
        return self

    def transform(self, X: np.ndarray) -> np.ndarray:
        if self.mean_ is None or self.std_ is None:
            raise RuntimeError("TrainWindowZScoreProcessor 必须先在训练集上调用 fit()")
        arr = np.asarray(X, dtype=np.float64)
        z = (arr - self.mean_) / self.std_
        if self.clip > 0:
            z = np.clip(z, -self.clip, self.clip)
        return z


@dataclass
class MLFeaturePipeline:
    """Dual-view pipeline enforcing strict separation of infer (DK_I) and learn (DK_L) views."""

    shared_processors: list[PanelProcessor] = field(default_factory=lambda: [InfCleanProcessor()])
    infer_processors: list[PanelProcessor] = field(default_factory=lambda: [TrainWindowZScoreProcessor()])
    learn_label_clip: float | None = 5.0

    def fit_learn(
        self,
        X_train: np.ndarray,
        y_train: np.ndarray,
        *,
        valid_mask: np.ndarray | None = None,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Fit shared+infer processors strictly on `X_train` and apply learn-only label filtering."""
        X_work = np.asarray(X_train, dtype=np.float64)
        y_work = np.asarray(y_train, dtype=np.float64)
        if X_work.shape[0] != y_work.shape[0]:
            raise ValueError("X_train 与 y_train 样本行数不一致")

        mask = np.isfinite(y_work)
        if valid_mask is not None:
            mask = mask & np.asarray(valid_mask, dtype=bool)

        for proc in self.shared_processors:
            proc.fit(X_work, None)
            X_work = proc.transform(X_work)
        for proc in self.infer_processors:
            proc.fit(X_work[mask] if mask.any() else X_work, None)
            X_work = proc.transform(X_work)

        X_learn = X_work[mask]
        y_learn = y_work[mask].copy()
        if self.learn_label_clip is not None and self.learn_label_clip > 0 and y_learn.size > 0:
            y_std = float(np.nanstd(y_learn))
            y_mean = float(np.nanmean(y_learn))
            if math.isfinite(y_std) and y_std > 1e-12:
                lo = y_mean - self.learn_label_clip * y_std
                hi = y_mean + self.learn_label_clip * y_std
                y_learn = np.clip(y_learn, lo, hi)
        return X_learn, y_learn, mask

    def transform_infer(self, X_infer: np.ndarray) -> np.ndarray:
        """Transform inference matrix (DK_I): NEVER drops rows and NEVER reads labels."""
        X_work = np.asarray(X_infer, dtype=np.float64)
        n_rows = X_work.shape[0]
        for proc in self.shared_processors:
            X_work = proc.transform(X_work)
        for proc in self.infer_processors:
            X_work = proc.transform(X_work)
        assert X_work.shape[0] == n_rows, "infer_pipeline 禁止丢弃任何待交易样本行"
        return X_work


class OODAssessment(BaseModel):
    di_score: float
    di_threshold: float
    ood_warning: bool
    confidence_scale: float
    train_p95_dist: float


class DissimilarityIndexGate:
    """FreqAI-inspired Out-Of-Distribution (OOD) Dissimilarity Index gate."""

    def __init__(self, di_threshold: float = 2.0, min_confidence_scale: float = 0.25) -> None:
        self.di_threshold = max(0.5, float(di_threshold))
        self.min_confidence_scale = max(0.0, min(1.0, float(min_confidence_scale)))
        self.mean_: np.ndarray | None = None
        self.std_: np.ndarray | None = None
        self.train_mean_dist_: float = 1.0
        self.train_p95_dist_: float = 1.0

    def fit(self, X_train: np.ndarray) -> "DissimilarityIndexGate":
        arr = np.asarray(X_train, dtype=np.float64)
        if arr.ndim != 2 or arr.shape[0] == 0:
            raise ValueError("X_train 必须为非空二维特征矩阵")
        clean = np.where(np.isfinite(arr), arr, 0.0)
        self.mean_ = np.mean(clean, axis=0)
        std = np.std(clean, axis=0)
        self.std_ = np.where((~np.isfinite(std)) | (std < 1e-12), 1.0, std)
        z = (clean - self.mean_) / self.std_
        dists = np.linalg.norm(z, axis=1) / math.sqrt(max(1, z.shape[1]))
        mean_d = float(np.mean(dists))
        self.train_mean_dist_ = mean_d if (math.isfinite(mean_d) and mean_d > 1e-9) else 1.0
        self.train_p95_dist_ = float(np.percentile(dists, 95))
        return self

    def evaluate(self, X_live: np.ndarray) -> OODAssessment:
        if self.mean_ is None or self.std_ is None:
            raise RuntimeError("DissimilarityIndexGate 必须先在训练集上调用 fit()")
        arr = np.asarray(X_live, dtype=np.float64)
        if arr.ndim == 1:
            arr = arr.reshape(1, -1)
        clean = np.where(np.isfinite(arr), arr, 0.0)
        z = (clean - self.mean_) / self.std_
        live_dists = np.linalg.norm(z, axis=1) / math.sqrt(max(1, z.shape[1]))
        live_mean = float(np.mean(live_dists)) if live_dists.size > 0 else 0.0
        di_score = live_mean / self.train_mean_dist_
        ood = di_score > self.di_threshold
        scale = (
            max(self.min_confidence_scale, min(1.0, self.di_threshold / max(di_score, 1e-9)))
            if ood
            else 1.0
        )
        return OODAssessment(
            di_score=round(di_score, 4),
            di_threshold=self.di_threshold,
            ood_warning=ood,
            confidence_scale=round(scale, 4),
            train_p95_dist=round(self.train_p95_dist_, 4),
        )
