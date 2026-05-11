"""ELO rating system for VLR customs.

Formula:
  expected  = 1 / (1 + 10^((opp_avg_elo - player_elo) / 400))
  blended   = 0.7 * team_result + 0.3 * performance_score
  elo_delta = K * (blended - expected)

performance_score maps (player_match_vlr / match_avg_vlr) into [0, 1].
  ratio = 1.0  → 0.5  (perfectly average, neutral)
  ratio = 2.0  → 1.0  (excellent)
  ratio = 0.0  → 0.0  (worst possible)

This means winners who overperformed gain extra ELO, and losers who
overperformed lose less — but results still dominate (70%).
"""
from __future__ import annotations

from dataclasses import dataclass
from itertools import combinations

from rating import PlayerStats, vlr_rating

K: float = 32.0
DEFAULT_ELO: float = 1000.0
PERF_WEIGHT: float = 0.3


@dataclass
class EloUpdate:
    player_id: int
    elo_before: float
    elo_after: float
    delta: float


def elo_expected(rating: float, opponent_avg: float) -> float:
    return 1.0 / (1.0 + 10.0 ** ((opponent_avg - rating) / 400.0))


def _perf_score(player_vlr: float, match_avg_vlr: float) -> float:
    if match_avg_vlr <= 0:
        return 0.5
    return min(max(0.5 * player_vlr / match_avg_vlr, 0.0), 1.0)


def compute_elo_updates(
    player_ids: list[int],
    teams: list[str],
    elos: list[float],
    match_stats: list[PlayerStats],
    league_avg_adr: float,
    score_a: int,
    score_b: int,
) -> list[EloUpdate]:
    a_elos = [e for e, t in zip(elos, teams) if t == "A"]
    b_elos = [e for e, t in zip(elos, teams) if t == "B"]
    avg_a = sum(a_elos) / len(a_elos) if a_elos else DEFAULT_ELO
    avg_b = sum(b_elos) / len(b_elos) if b_elos else DEFAULT_ELO

    vlrs = [vlr_rating(s, league_avg_adr) for s in match_stats]
    match_avg_vlr = sum(vlrs) / len(vlrs) if vlrs else 1.0

    if score_a > score_b:
        winning_team: str | None = "A"
    elif score_b > score_a:
        winning_team = "B"
    else:
        winning_team = None  # draw

    updates: list[EloUpdate] = []
    for pid, team, elo, stats, vlr in zip(player_ids, teams, elos, match_stats, vlrs):
        opp_avg = avg_b if team == "A" else avg_a
        expected = elo_expected(elo, opp_avg)

        if winning_team is None:
            actual = 0.5
        else:
            actual = 1.0 if team == winning_team else 0.0

        perf = _perf_score(vlr, match_avg_vlr)
        blended = (1.0 - PERF_WEIGHT) * actual + PERF_WEIGHT * perf
        delta = K * (blended - expected)
        new_elo = max(elo + delta, 1.0)
        updates.append(EloUpdate(player_id=pid, elo_before=elo, elo_after=new_elo, delta=delta))

    return updates


def balanced_teams(
    player_ids: list[int], elos: list[float]
) -> tuple[list[int], list[int]]:
    """Brute-force the C(n, n//2) possible splits and return the one with the
    smallest absolute difference in average ELO between the two halves.
    Fine for n <= 10 (252 combinations).
    """
    n = len(player_ids)
    half = n // 2
    if n == 0:
        return [], []

    best_diff = float("inf")
    best_a_idx: tuple[int, ...] = tuple(range(half))

    for combo in combinations(range(n), half):
        a_set = set(combo)
        b_set = set(range(n)) - a_set
        b_size = n - half
        diff = abs(
            sum(elos[i] for i in a_set) / half
            - sum(elos[i] for i in b_set) / b_size
        )
        if diff < best_diff:
            best_diff = diff
            best_a_idx = combo

    a_set = set(best_a_idx)
    b_set = set(range(n)) - a_set
    return (
        [player_ids[i] for i in sorted(a_set)],
        [player_ids[i] for i in sorted(b_set)],
    )
