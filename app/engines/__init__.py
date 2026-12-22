"""Group 3 engine registry and event ownership."""
from __future__ import annotations

from app.engines import liquidity_sweep, orb
from app.engines.common import Signal
from app.engines.series import Series

__all__ = ["Series", "Signal", "scan"]


def scan(series: Series, i: int, symbol: str, *, enable_orb: bool = True,
         enable_sweep: bool = True, min_score: int = 65,
         orb_params: orb.OrbParams = orb.OrbParams()) -> Signal | None:
    """At most one primary signal per symbol per closed candle."""
    found: list[Signal] = []
    if enable_orb:
        found += orb.evaluate(series, i, symbol, orb_params)
    if enable_sweep:
        found += liquidity_sweep.evaluate(series, i, symbol)
    found = [s for s in found if s.score >= min_score]
    if not found or len({s.direction for s in found}) > 1:
        return None  # nothing, or the engines disagree
    # A sweep of a minor level never outranks an accepted breakout; otherwise
    # the engine whose defining event happened first owns the alert.
    found.sort(key=lambda s: (not s.major, s.event_time, -s.score))
    primary = found[0]
    if len(found) > 1:
        primary.secondary = found[1].engine
    return primary
