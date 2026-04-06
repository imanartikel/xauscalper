"""
Swing high/low detection and KMeans clustering to produce S/R zones.
"""

import logging
import numpy as np
import pandas as pd
from dataclasses import dataclass
from sklearn.cluster import KMeans
from sklearn.preprocessing import StandardScaler

logger = logging.getLogger(__name__)


@dataclass
class SRZone:
    price: float       # cluster centroid
    strength: int      # number of swing points in this cluster
    zone_type: str     # 'support' | 'resistance' | 'both'


def find_swing_points(df: pd.DataFrame, window: int = 5) -> np.ndarray:
    """
    Detect swing highs and lows using a rolling window.

    A swing high is a candle whose high is greater than all highs within
    `window` bars on either side. Swing lows are symmetric.

    Returns a 1-D array of price levels (highs + lows combined).
    """
    highs = df["high"].values
    lows = df["low"].values
    n = len(df)

    swing_prices: list[float] = []

    for i in range(window, n - window):
        left_h = highs[i - window : i]
        right_h = highs[i + 1 : i + window + 1]
        if highs[i] > left_h.max() and highs[i] > right_h.max():
            swing_prices.append(highs[i])

        left_l = lows[i - window : i]
        right_l = lows[i + 1 : i + window + 1]
        if lows[i] < left_l.min() and lows[i] < right_l.min():
            swing_prices.append(lows[i])

    logger.debug("Found %d swing points", len(swing_prices))
    return np.array(swing_prices)


def cluster_levels(swing_points: np.ndarray, n_clusters: int = 5) -> list[SRZone]:
    """
    Cluster swing price levels with KMeans to find dominant S/R zones.

    Returns a list of SRZone objects sorted by price ascending.
    Falls back gracefully if there are fewer points than requested clusters.
    """
    if len(swing_points) == 0:
        logger.warning("No swing points to cluster")
        return []

    n_clusters = min(n_clusters, len(swing_points))
    X = swing_points.reshape(-1, 1)

    scaler = StandardScaler()
    X_scaled = scaler.fit_transform(X)

    km = KMeans(n_clusters=n_clusters, n_init=10, random_state=42)
    labels = km.fit_predict(X_scaled)

    zones: list[SRZone] = []
    for cluster_id in range(n_clusters):
        members = swing_points[labels == cluster_id]
        centroid = float(members.mean())
        zones.append(SRZone(price=centroid, strength=len(members), zone_type="both"))

    zones.sort(key=lambda z: z.price)
    logger.debug("Produced %d S/R zones from %d swing points", len(zones), len(swing_points))
    return zones


def get_sr_zones(df: pd.DataFrame, window: int = 5, n_clusters: int = 5) -> list[SRZone]:
    """
    Convenience wrapper: detect swings then cluster into S/R zones.
    """
    swing_points = find_swing_points(df, window=window)
    return cluster_levels(swing_points, n_clusters=n_clusters)
