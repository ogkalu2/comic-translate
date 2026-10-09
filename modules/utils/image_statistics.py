"""Exact colour statistics for byte-valued image pixels."""
from __future__ import annotations

import numpy as np


def pixel_quantiles(pixels: np.ndarray, percentiles) -> np.ndarray:
    """Match NumPy's linear percentiles without sorting large uint8 samples."""
    q = np.asarray(percentiles, dtype=np.float64)
    if pixels.dtype != np.uint8 or len(pixels) < 1024:
        return np.percentile(pixels.astype(np.float32, copy=False), q, axis=0)
    index = (len(pixels) - 1) * (q / 100.0)
    lower = np.floor(index).astype(np.int64)
    upper = np.ceil(index).astype(np.int64)
    weight = index - lower
    result = np.empty((len(q), pixels.shape[1]), dtype=np.float64)
    for channel in range(pixels.shape[1]):
        cumulative = np.cumsum(np.bincount(pixels[:, channel], minlength=256))
        a = np.searchsorted(cumulative, lower, side="right").astype(np.float64)
        b = np.searchsorted(cumulative, upper, side="right").astype(np.float64)
        difference = b - a
        # Use NumPy's interpolation direction to retain Float64 rounding.
        result[:, channel] = np.where(weight >= 0.5,
                                     b - difference * (1.0 - weight),
                                     a + difference * weight)
    return result


def pixel_median(pixels: np.ndarray) -> np.ndarray:
    if pixels.dtype != np.uint8:
        return np.median(pixels.astype(np.float32, copy=False), axis=0)
    return pixel_quantiles(pixels, [50])[0].astype(np.float32)
