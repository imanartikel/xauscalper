"""
Swing high/low detection and KMeans clustering → S/R zones.
"""

import logging
from dataclasses import dataclass

import numpy as np
import pandas as pd
from sklearn.cluster import KMeans
from sklearn.preprocessing import StandardScaler

log = logging.getLogger(__name__)


@dataclass
class Zone:
    price: float      # cluster centroid
    strength: int     # number of swing points absorbed


def find_swings(df: pd.DataFrame, window: int = 5) -> np.ndarray:
    """
    Return price levels for every swing high and swing low in df.

    A swing high at bar i: high[i] > all highs within `window` bars on both sides.
    A swing low  at bar i: low[i]  < all lows  within `window` bars on both sides.
    """
    highs = df["high"].values
    lows  = df["low"].values
    n     = len(df)
    pts: list[float] = []

    for i in range(window, n - window):
        if highs[i] > highs[i - window:i].max() and highs[i] > highs[i + 1:i + window + 1].max():
            pts.append(highs[i])
        if lows[i] < lows[i - window:i].min() and lows[i] < lows[i + 1:i + window + 1].min():
            pts.append(lows[i])

    log.debug("Found %d swing points", len(pts))
    return np.array(pts)


def cluster(swing_pts: np.ndarray, n_clusters: int = 5) -> list[Zone]:
    """
    Group swing prices into `n_clusters` zones via KMeans.
    Returns a list of Zone objects sorted by price ascending.
    Silently reduces n_clusters if there are fewer points than requested.
    """
    if len(swing_pts) == 0:
        return []

    k = min(n_clusters, len(swing_pts))
    X = StandardScaler().fit_transform(swing_pts.reshape(-1, 1))
    labels = KMeans(n_clusters=k, n_init=10, random_state=42).fit_predict(X)

    zones: list[Zone] = []
    for cid in range(k):
        members = swing_pts[labels == cid]
        zones.append(Zone(price=float(members.mean()), strength=len(members)))

    zones.sort(key=lambda z: z.price)
    log.debug("Produced %d zones from %d swing points", len(zones), len(swing_pts))
    return zones


def get_zones(df: pd.DataFrame, window: int = 5, n_clusters: int = 5) -> list[Zone]:
    """Convenience: detect swings then cluster in one call."""
    return cluster(find_swings(df, window), n_clusters)
