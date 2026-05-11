"""Tracker.gg match scraper.

Pulls a Valorant match from `api.tracker.gg` and normalises it into our
per-player row format. The API is public-ish but undocumented and gated by
Cloudflare; we mimic a browser by setting a Referer header. No auth needed
for individual match pages as of the schema revision this was written against.

This is fragile by nature — Tracker can change response shapes or tighten
gating at any time. The bot falls back cleanly to manual entry when this
breaks.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib import error as urlerror
from urllib import request as urlrequest

import json

from rating import PlayerStats, TrackerRow

_MATCH_ID_RE = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", re.I)
_API_URL = "https://api.tracker.gg/api/v2/valorant/standard/matches/{match_id}"
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)


class TrackerError(Exception):
    pass


@dataclass(frozen=True)
class ImportedPlayer:
    riot_id: str  # "Name#Tag"
    team: str  # "A" (Red) or "B" (Blue)
    agent: str | None
    stats: PlayerStats
    tracker: TrackerRow


@dataclass(frozen=True)
class ImportedMatch:
    external_id: str
    map_name: str | None
    rounds: int
    score_a: int  # Red rounds won
    score_b: int  # Blue rounds won
    players: list[ImportedPlayer]


def parse_match_id(url_or_id: str) -> str:
    m = _MATCH_ID_RE.search(url_or_id)
    if not m:
        raise TrackerError("That doesn't look like a Tracker match URL or UUID.")
    return m.group(1).lower()


def _fetch_json(match_id: str) -> dict:
    url = _API_URL.format(match_id=match_id)
    req = urlrequest.Request(
        url,
        headers={
            "User-Agent": _USER_AGENT,
            "Accept": "application/json",
            "Origin": "https://tracker.gg",
            "Referer": f"https://tracker.gg/valorant/match/{match_id}",
        },
    )
    try:
        with urlrequest.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urlerror.HTTPError as e:
        if e.code == 404:
            raise TrackerError("Tracker doesn't have this match (404).") from e
        if e.code == 403:
            raise TrackerError(
                "Tracker blocked the request (403). They may have tightened bot protection; "
                "fall back to manual entry."
            ) from e
        raise TrackerError(f"Tracker returned HTTP {e.code}.") from e
    except urlerror.URLError as e:
        raise TrackerError(f"Couldn't reach Tracker: {e.reason}") from e


def _stat(seg_stats: dict, key: str, default=None):
    """Pull `.value` from a Tracker stat cell, with a safe default."""
    cell = seg_stats.get(key)
    if isinstance(cell, dict) and "value" in cell:
        return cell["value"]
    return default


def _stat_meta(seg_stats: dict, key: str, meta_key: str, default=None):
    """Pull `.metadata.<meta_key>` from a Tracker stat cell, with a safe default."""
    cell = seg_stats.get(key)
    if isinstance(cell, dict):
        meta = cell.get("metadata") or {}
        if meta_key in meta:
            return meta[meta_key]
    return default


def _team_letter(team_id: str | None) -> str:
    # Red = first team in metadata, treat as A; Blue = B. Arbitrary but consistent.
    if team_id and team_id.lower() == "red":
        return "A"
    return "B"


def fetch_match(url_or_id: str) -> ImportedMatch:
    """Fetch a match from Tracker and normalise it. Raises TrackerError on failure."""
    match_id = parse_match_id(url_or_id)
    payload = _fetch_json(match_id)
    data = payload.get("data") or {}
    metadata = data.get("metadata") or {}
    rounds = metadata.get("rounds")
    if not isinstance(rounds, int) or rounds <= 0:
        raise TrackerError("Match metadata is missing a valid round count.")

    map_name = metadata.get("mapName") or metadata.get("map")
    segments = data.get("segments") or []

    score_red = score_blue = 0
    for seg in segments:
        if seg.get("type") != "team-summary":
            continue
        team_name = (seg.get("metadata") or {}).get("name", "")
        wins = _stat(seg.get("stats") or {}, "roundsWon", 0) or 0
        if team_name.lower() == "red":
            score_red = int(wins)
        elif team_name.lower() == "blue":
            score_blue = int(wins)

    players: list[ImportedPlayer] = []
    for seg in segments:
        if seg.get("type") != "player-summary":
            continue
        attrs = seg.get("attributes") or {}
        meta = seg.get("metadata") or {}
        stats = seg.get("stats") or {}

        riot_id = attrs.get("platformUserIdentifier")
        if not riot_id:
            continue

        kills = int(_stat(stats, "kills", 0) or 0)
        deaths = int(_stat(stats, "deaths", 0) or 0)
        assists = int(_stat(stats, "assists", 0) or 0)
        adr = float(_stat(stats, "damagePerRound", 0.0) or 0.0)
        kast_pct = float(_stat(stats, "kast", 0.0) or 0.0)  # already a percent (0-100)
        acs = float(_stat(stats, "scorePerRound", 0.0) or 0.0)
        kpr = float(_stat(stats, "killsPerRound", kills / rounds) or (kills / rounds))
        hs_acc = float(_stat(stats, "hsAccuracy", 0.0) or 0.0)  # already 0-100
        kd = float(_stat(stats, "kdRatio", 0.0) or 0.0)
        dd_delta = float(_stat(stats, "damageDeltaPerRound", 0.0) or 0.0)
        fk = int(_stat(stats, "firstKills", 0) or 0)
        fd = int(_stat(stats, "firstDeaths", 0) or 0)
        mk = int(_stat(stats, "multiKills", 0) or 0)
        rank_name = _stat(stats, "rank")
        rank_tier = _stat_meta(stats, "rank", "tierId")
        if isinstance(rank_tier, str) and rank_tier.isdigit():
            rank_tier = int(rank_tier)
        elif not isinstance(rank_tier, int):
            rank_tier = None

        player_stats = PlayerStats(
            kpr=kpr,
            apr=assists / rounds,
            dpr=deaths / rounds,
            adr=adr,
            kast=kast_pct / 100.0,
            rounds=rounds,
        )
        tracker_row = TrackerRow(
            acs=acs,
            kills=kills,
            deaths=deaths,
            assists=assists,
            kd=kd,
            dd_delta=dd_delta,
            adr=adr,
            hs_pct=hs_acc / 100.0,
            kast=kast_pct / 100.0,
            fk=fk,
            fd=fd,
            mk=mk,
            rank_name=rank_name,
            rank_tier=rank_tier,
        )
        players.append(
            ImportedPlayer(
                riot_id=riot_id,
                team=_team_letter(meta.get("teamId")),
                agent=meta.get("agentName"),
                stats=player_stats,
                tracker=tracker_row,
            )
        )

    if not players:
        raise TrackerError("No players found in the Tracker response.")

    return ImportedMatch(
        external_id=match_id,
        map_name=map_name,
        rounds=rounds,
        score_a=score_red,
        score_b=score_blue,
        players=players,
    )
