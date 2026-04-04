"""
S/R level detection via swing points + KMeans clustering.

Pipeline
--------
    df  →  find_swing_points()  →  cluster_levels()  →  [Zone, ...]

The two steps are kept separate so the backtest engine can call them
independently and inspect intermediate results during parameter tuning.

Key design choices
------------------
- Swing detection uses a pure rolling-window comparison (no TA library
  dependency). Window size is the main tuning knob per pair.
- KMeans operates on StandardScaler-normalised prices so cluster quality
  is not distorted by absolute price magnitude (important for BTC vs XRP).
- Zone strength = number of swing points absorbed by the cluster.
  Higher strength → more times price has respected this level.
- n_clusters is silently clamped to len(swing_points) so the function
  never raises on thin data (e.g. first few candles of a new listing).
"""

import logging
from dataclasses import dataclass

import numpy as np
import pandas as pd
from sklearn.cluster import KMeans
from sklearn.preprocessing import StandardScaler

log = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Data types
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class Zone:
    price:    float   # cluster centroid — the "level" to trade against
    strength: int     # swing points in cluster — proxy for how tested the level is
    high:     float   # highest swing point in cluster (zone upper boundary)
    low:      float   # lowest  swing point in cluster (zone lower boundary)

    @property
    def width_pct(self) -> float:
        """Zone width as % of price — useful for filtering noise clusters."""
        return (self.high - self.low) / self.price * 100 if self.price else 0.0

    def __repr__(self) -> str:
        return (
            f"Zone(price={self.price:.4f}  strength={self.strength}"
            f"  width={self.width_pct:.2f}%)"
        )


# ─────────────────────────────────────────────────────────────────────────────
# Step 1 — swing detection
# ─────────────────────────────────────────────────────────────────────────────

def find_swing_points(df: pd.DataFrame, window: int = 5) -> np.ndarray:
    """
    Return a 1-D array of price levels for every swing high and swing low.

    Definition
    ----------
    Swing high at bar i:  high[i] strictly greater than every high in
                          [i-window, i) and (i, i+window]
    Swing low  at bar i:  low[i]  strictly less    than every low  in
                          the same window on both sides.

    Parameters
    ----------
    df      : DataFrame with 'high' and 'low' columns (standard OHLCV).
    window  : Number of bars to look left AND right.
              Smaller → more swings detected (noisier).
              Larger  → fewer, more significant swings.
              Typical range: 3–10. Start with 5.

    Returns
    -------
    numpy array of float prices (highs and lows interleaved in time order).
    Empty array if df is too short for the given window.
    """
    if len(df) < 2 * window + 1:
        log.warning(
            "Not enough candles (%d) for swing_window=%d — need at least %d",
            len(df), window, 2 * window + 1,
        )
        return np.array([])

    highs = df["high"].to_numpy(dtype=float)
    lows  = df["low"].to_numpy(dtype=float)
    n     = len(df)
    pts: list[float] = []

    for i in range(window, n - window):
        left_h  = highs[i - window : i]
        right_h = highs[i + 1     : i + window + 1]
        if highs[i] > left_h.max() and highs[i] > right_h.max():
            pts.append(highs[i])

        left_l  = lows[i - window : i]
        right_l = lows[i + 1     : i + window + 1]
        if lows[i] < left_l.min() and lows[i] < right_l.min():
            pts.append(lows[i])

    log.debug("swing_window=%d → %d swing points from %d candles", window, len(pts), n)
    return np.array(pts, dtype=float)


# ─────────────────────────────────────────────────────────────────────────────
# Step 2 — KMeans clustering
# ─────────────────────────────────────────────────────────────────────────────

def cluster_levels(swing_points: np.ndarray, n_clusters: int = 4) -> list[Zone]:
    """
    Group swing price levels into S/R zones using KMeans.

    Parameters
    ----------
    swing_points : Output of find_swing_points().
    n_clusters   : Target number of zones.
                   Clamped to len(swing_points) on thin data.
                   Sensitivity: more clusters → finer zones but more false signals.
                   Fewer clusters → wider zones, more robust but less precise.

    Returns
    -------
    List of Zone objects sorted by price ascending (support → resistance).

    Why StandardScaler?
    -------------------
    KMeans uses Euclidean distance. Without normalisation, a ±$100 BTC swing
    and a ±$0.01 XRP swing would be treated as wildly different despite being
    similar in % terms. Scaling to unit variance makes n_clusters comparable
    across pairs regardless of absolute price.
    """
    if len(swing_points) == 0:
        log.warning("No swing points to cluster — returning empty zone list")
        return []

    k = min(n_clusters, len(swing_points))
    if k < n_clusters:
        log.debug(
            "Clamped n_clusters from %d to %d (only %d swing points)",
            n_clusters, k, len(swing_points),
        )

    X        = swing_points.reshape(-1, 1)
    X_scaled = StandardScaler().fit_transform(X)

    km     = KMeans(n_clusters=k, n_init=10, random_state=42)
    labels = km.fit_predict(X_scaled)

    zones: list[Zone] = []
    for cid in range(k):
        members = swing_points[labels == cid]
        zones.append(Zone(
            price    = float(members.mean()),
            strength = int(len(members)),
            high     = float(members.max()),
            low      = float(members.min()),
        ))

    zones.sort(key=lambda z: z.price)
    log.debug(
        "n_clusters=%d → %d zones  strengths=%s",
        k, len(zones), [z.strength for z in zones],
    )
    return zones


# ─────────────────────────────────────────────────────────────────────────────
# Convenience wrapper
# ─────────────────────────────────────────────────────────────────────────────

def get_sr_zones(
    df: pd.DataFrame,
    window: int = 5,
    n_clusters: int = 4,
) -> list[Zone]:
    """
    Full pipeline: OHLCV DataFrame → list of S/R Zones.

    This is the function called by signals.py and backtest/engine.py.
    Keeping it as a thin wrapper over the two steps means either step
    can be tested or replaced independently.
    """
    swings = find_swing_points(df, window=window)
    return cluster_levels(swings, n_clusters=n_clusters)
