"""Time windows and date helpers."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone


@dataclass(frozen=True)
class Window:
    """Half-open UTC window [start, end). The current window ends at midnight tonight (UTC)."""

    start: datetime
    end: datetime
    now: datetime

    @classmethod
    def last_days(cls, days: int, now: datetime | None = None) -> "Window":
        if not isinstance(days, int) or days < 1 or days > 365:
            raise ValueError("days must be an integer between 1 and 365")
        now = now or datetime.now(timezone.utc)
        end = datetime.combine(now.date() + timedelta(days=1), time.min, tzinfo=timezone.utc)
        return cls(end - timedelta(days=days), end, now)

    def previous(self) -> "Window":
        length = self.end - self.start
        return Window(self.start - length, self.start, self.now)

    @property
    def days(self) -> int:
        return (self.end - self.start).days

    @property
    def weeks(self) -> float:
        return self.days / 7

    @property
    def today(self) -> date:
        return self.now.date()

    # SOQL literals
    @property
    def s(self) -> str:
        return soql_dt(self.start)

    @property
    def e(self) -> str:
        return soql_dt(self.end)

    @property
    def sd(self) -> str:
        return self.start.date().isoformat()

    @property
    def ed(self) -> str:
        return self.end.date().isoformat()

    def contains(self, dt: datetime | None) -> bool:
        return dt is not None and self.start <= dt < self.end

    def describe(self) -> dict:
        return {
            "start": self.start.date().isoformat(),
            "end_exclusive": self.end.date().isoformat(),
            "days": self.days,
        }


def soql_dt(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_dt(value) -> datetime | None:
    """Parse Salesforce datetime ('2026-11-02T10:00:00.000+0000') or date ('2026-11-02')."""
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    s = str(value)
    if len(s) == 10:
        return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)
    s = s.replace("Z", "+00:00")
    if len(s) >= 5 and (s[-5] in "+-") and s[-3] != ":":
        s = s[:-2] + ":" + s[-2:]
    dt = datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_date(value) -> date | None:
    dt = parse_dt(value)
    return dt.date() if dt else None


def iso_week(dt: datetime) -> str:
    y, w, _ = dt.isocalendar()
    return f"{y}-W{w:02d}"


def pct(part, whole, digits: int = 1):
    if not whole:
        return None
    return round(100.0 * part / whole, digits)


def rnd(value, digits: int = 1):
    return None if value is None else round(value, digits)
