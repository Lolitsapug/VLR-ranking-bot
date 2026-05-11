from dataclasses import dataclass


@dataclass(frozen=True)
class PlayerStats:
    kpr: float
    apr: float
    dpr: float
    adr: float
    kast: float  # decimal, e.g. 0.72
    rounds: int


@dataclass(frozen=True)
class TrackerRow:
    """Raw per-player Tracker.gg stats stored alongside the derived PlayerStats."""

    acs: float
    kills: int
    deaths: int
    assists: int
    kd: float
    dd_delta: float  # damage delta per round (Tracker stores per-round, not total)
    adr: float
    hs_pct: float  # decimal, e.g. 0.17
    kast: float  # decimal, e.g. 0.84
    fk: int
    fd: int
    mk: int
    rank_name: str | None = None  # e.g. "Immortal 1" at match time
    rank_tier: int | None = None  # e.g. 24


def survival_rate(dpr: float) -> float:
    return 1.0 - dpr


def adjusted_adr(adr: float, league_avg_adr: float) -> float:
    return adr - league_avg_adr


def vlr_rating(s: PlayerStats, league_avg_adr: float) -> float:
    sr = survival_rate(s.dpr)
    adra = adjusted_adr(s.adr, league_avg_adr)
    return (
        0.898 * s.kpr
        + 0.228 * s.apr
        - 0.434 * s.dpr
        + 0.0025 * adra
        + 0.434 * sr
        + 0.313 * s.kast
        + 0.175
    )


def round_weighted_avg(rows: list[tuple[float, int]]) -> float:
    total_rounds = sum(r for _, r in rows)
    if total_rounds == 0:
        return 0.0
    return sum(v * r for v, r in rows) / total_rounds


def aggregate_career(matches: list[PlayerStats]) -> PlayerStats | None:
    if not matches:
        return None
    total_rounds = sum(m.rounds for m in matches)
    if total_rounds == 0:
        return None

    def wavg(attr: str) -> float:
        return sum(getattr(m, attr) * m.rounds for m in matches) / total_rounds

    return PlayerStats(
        kpr=wavg("kpr"),
        apr=wavg("apr"),
        dpr=wavg("dpr"),
        adr=wavg("adr"),
        kast=wavg("kast"),
        rounds=total_rounds,
    )
