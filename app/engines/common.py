from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime

MAJOR_LEVELS = ("PDH", "PDL", "PWH", "PWL")


@dataclass
class Signal:
    symbol: str
    engine: str
    direction: str          # LONG | SHORT
    score: int
    candle_time: datetime   # start of the confirmation candle
    entry: float
    stop: float
    target1: float
    target2: float
    target3: float
    event: str
    event_key: str
    event_time: datetime
    invalidation: str
    adx: float
    rvol: float
    vwap: float
    reasons: list[str] = field(default_factory=list)
    secondary: str = ""
    major: bool = True      # False: event at a minor level, yields to ORB

    @property
    def grade(self) -> str:
        return "A+" if self.score >= 90 else "A" if self.score >= 80 else "B"

    def payload(self) -> dict:
        data = asdict(self)
        for name in ("candle_time", "event_time"):
            data[name] = data[name].isoformat()
        return data

    @classmethod
    def from_payload(cls, data: dict) -> "Signal":
        data = dict(data)
        for name in ("candle_time", "event_time"):
            data[name] = datetime.fromisoformat(data[name])
        return cls(**data)


def room_in_r(entry: float, risk: float, sign: int, levels: dict[str, float]) -> tuple[float, float | None]:
    """Distance in R to the nearest major level in the trade direction."""
    ahead = [v for k, v in levels.items() if k in MAJOR_LEVELS and sign * (v - entry) > 0]
    if not ahead:
        return float("inf"), None
    nearest = min(ahead, key=lambda v: sign * (v - entry))
    return sign * (nearest - entry) / risk, nearest


def targets(entry: float, risk: float, sign: int, room: float, level: float | None):
    """1R / 2R / 3R, with T2 pulled in to a major level sitting before 3R."""
    t1, t2, t3 = (entry + sign * risk * m for m in (1, 2, 3))
    if level is not None and 1.2 <= room < 3:
        t2 = level
    return t1, t2, t3


def scale(value: float, low: float, high: float, points: int) -> int:
    if high == low:
        return points
    return round(points * max(0.0, min(1.0, (value - low) / (high - low))))
