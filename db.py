import sqlite3
from contextlib import contextmanager
from pathlib import Path

from elo import DEFAULT_ELO, EloUpdate
from rating import PlayerStats, TrackerRow, aggregate_career, vlr_rating

SCHEMA = """
-- A player is identified by their Riot ID. They may or may not be linked to a
-- Discord account yet; placeholder rows let us save stats from Tracker imports
-- before the player has /claim'd their Riot ID.
CREATE TABLE IF NOT EXISTS players (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    discord_id   INTEGER UNIQUE,
    riot_id      TEXT NOT NULL,
    display_name TEXT NOT NULL,
    claimed_at   TEXT,  -- when a Discord user linked this Riot ID (NULL = unclaimed)
    elo          REAL NOT NULL DEFAULT 1000
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_players_riot_id_nocase
    ON players(lower(riot_id));

CREATE TABLE IF NOT EXISTS matches (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    rounds      INTEGER NOT NULL,
    map         TEXT,
    notes       TEXT,
    external_id TEXT UNIQUE,  -- Tracker match UUID, lets us dedupe imports
    source      TEXT,         -- 'manual' or 'tracker'
    guild_id    INTEGER,      -- which Discord guild this match was imported from
    score_a     INTEGER,      -- rounds won by Team A (Red)
    score_b     INTEGER       -- rounds won by Team B (Blue)
);

CREATE TABLE IF NOT EXISTS match_stats (
    match_id  INTEGER NOT NULL REFERENCES matches(id) ON DELETE CASCADE,
    player_id INTEGER NOT NULL REFERENCES players(id),
    team      TEXT,
    kpr REAL NOT NULL,
    apr REAL NOT NULL,
    dpr REAL NOT NULL,
    adr REAL NOT NULL,
    kast REAL NOT NULL,
    rounds INTEGER NOT NULL,
    acs REAL,
    kills INTEGER,
    deaths INTEGER,
    assists INTEGER,
    kd REAL,
    dd_delta REAL,
    hs_pct REAL,
    fk INTEGER,
    fd INTEGER,
    mk INTEGER,
    rank_name TEXT,        -- e.g. "Immortal 1" at match time
    rank_tier INTEGER,     -- e.g. 24 (numeric tier from Tracker)
    elo_before REAL,       -- player ELO before this match
    elo_after  REAL,       -- player ELO after this match
    PRIMARY KEY (match_id, player_id)
);

CREATE INDEX IF NOT EXISTS idx_match_stats_player ON match_stats(player_id);

CREATE TABLE IF NOT EXISTS guild_config (
    guild_id      INTEGER PRIMARY KEY,
    gated_role_id INTEGER
);
"""


class Database:
    def __init__(self, path: str | Path):
        self.path = str(path)
        self._init()

    @contextmanager
    def conn(self):
        c = sqlite3.connect(self.path)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys = ON")
        try:
            yield c
            c.commit()
        finally:
            c.close()

    def _init(self) -> None:
        with self.conn() as c:
            c.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Add columns introduced after initial schema deployment."""
        migrations = [
            "ALTER TABLE players ADD COLUMN elo REAL NOT NULL DEFAULT 1000",
            "ALTER TABLE matches ADD COLUMN score_a INTEGER",
            "ALTER TABLE matches ADD COLUMN score_b INTEGER",
            "ALTER TABLE match_stats ADD COLUMN elo_before REAL",
            "ALTER TABLE match_stats ADD COLUMN elo_after REAL",
        ]
        with self.conn() as c:
            for sql in migrations:
                try:
                    c.execute(sql)
                except sqlite3.OperationalError:
                    pass  # column already exists

    # ---------- players ----------

    def player_by_id(self, player_id: int) -> sqlite3.Row | None:
        with self.conn() as c:
            return c.execute("SELECT * FROM players WHERE id = ?", (player_id,)).fetchone()

    def player_by_discord(self, discord_id: int) -> sqlite3.Row | None:
        with self.conn() as c:
            return c.execute(
                "SELECT * FROM players WHERE discord_id = ?", (discord_id,)
            ).fetchone()

    def player_by_riot(self, riot_id: str) -> sqlite3.Row | None:
        with self.conn() as c:
            return c.execute(
                "SELECT * FROM players WHERE lower(riot_id) = lower(?)", (riot_id,)
            ).fetchone()

    def set_riot_id(self, discord_id: int, display_name: str, riot_id: str) -> sqlite3.Row:
        """Link a Discord user to a Riot ID.

        - If the Riot ID already has a row (placeholder or claimed by someone else),
          raises ValueError.
        - If the Discord user already has a different Riot ID, updates it.
        - Otherwise creates a fresh claimed row.
        """
        with self.conn() as c:
            existing_riot = c.execute(
                "SELECT * FROM players WHERE lower(riot_id) = lower(?)", (riot_id,)
            ).fetchone()
            existing_discord = c.execute(
                "SELECT * FROM players WHERE discord_id = ?", (discord_id,)
            ).fetchone()

            if existing_riot is not None:
                # The Riot ID already exists in the DB. Either claimed (block) or unclaimed (block too,
                # per the user's rule: /set-riot-id won't claim placeholders — use /claim).
                if existing_riot["discord_id"] == discord_id:
                    return existing_riot  # idempotent
                raise ValueError(
                    f"`{riot_id}` is already in the database. "
                    "If it's unclaimed, use `/claim` instead of `/set-riot-id`."
                )

            if existing_discord is not None:
                # User is moving their link to a new Riot ID.
                c.execute(
                    """
                    UPDATE players SET riot_id = ?, display_name = ?, claimed_at = datetime('now')
                    WHERE discord_id = ?
                    """,
                    (riot_id, display_name, discord_id),
                )
                return c.execute(
                    "SELECT * FROM players WHERE discord_id = ?", (discord_id,)
                ).fetchone()

            cur = c.execute(
                """
                INSERT INTO players(discord_id, riot_id, display_name, claimed_at)
                VALUES (?, ?, ?, datetime('now'))
                """,
                (discord_id, riot_id, display_name),
            )
            return c.execute("SELECT * FROM players WHERE id = ?", (cur.lastrowid,)).fetchone()

    def claim(self, discord_id: int, display_name: str, riot_id: str) -> sqlite3.Row:
        """Attach a Discord user to an existing UNCLAIMED placeholder row.

        Rule (per user spec): the Riot ID must already exist as a placeholder
        AND no Discord user has set-riot-id'd it before. claimed_at is the gate
        — if it's NOT NULL, refuse.
        """
        with self.conn() as c:
            existing_discord = c.execute(
                "SELECT * FROM players WHERE discord_id = ?", (discord_id,)
            ).fetchone()
            if existing_discord is not None:
                raise ValueError(
                    f"Your Discord is already linked to `{existing_discord['riot_id']}`."
                )

            placeholder = c.execute(
                "SELECT * FROM players WHERE lower(riot_id) = lower(?)", (riot_id,)
            ).fetchone()
            if placeholder is None:
                raise ValueError(
                    f"No stats found for `{riot_id}`. Use `/set-riot-id` to register a fresh Riot ID."
                )
            if placeholder["claimed_at"] is not None or placeholder["discord_id"] is not None:
                raise ValueError(f"`{riot_id}` is already claimed.")

            c.execute(
                """
                UPDATE players
                SET discord_id = ?, display_name = ?, claimed_at = datetime('now')
                WHERE id = ?
                """,
                (discord_id, display_name, placeholder["id"]),
            )
            return c.execute(
                "SELECT * FROM players WHERE id = ?", (placeholder["id"],)
            ).fetchone()

    def unlink_player(self, player_id: int) -> None:
        """Strip the Discord link from a player row. Stats and Riot ID are kept;
        the row reverts to unclaimed so someone else can /claim it."""
        with self.conn() as c:
            c.execute(
                """
                UPDATE players
                SET discord_id = NULL, claimed_at = NULL, display_name = riot_id
                WHERE id = ?
                """,
                (player_id,),
            )

    def get_or_create_placeholder(self, riot_id: str) -> int:
        """Return the player_id for a Riot ID, creating an unclaimed row if missing."""
        with self.conn() as c:
            row = c.execute(
                "SELECT id FROM players WHERE lower(riot_id) = lower(?)", (riot_id,)
            ).fetchone()
            if row is not None:
                return row["id"]
            cur = c.execute(
                "INSERT INTO players(discord_id, riot_id, display_name) VALUES (NULL, ?, ?)",
                (riot_id, riot_id),
            )
            return cur.lastrowid

    def update_display_name(self, player_id: int, display_name: str) -> None:
        # Keep display_name fresh when we see a claimed player.
        with self.conn() as c:
            c.execute(
                "UPDATE players SET display_name = ? WHERE id = ? AND display_name != ?",
                (display_name, player_id, display_name),
            )

    # ---------- elo ----------

    def get_player_elo(self, player_id: int) -> float:
        with self.conn() as c:
            row = c.execute("SELECT elo FROM players WHERE id = ?", (player_id,)).fetchone()
            return row["elo"] if row else DEFAULT_ELO

    def get_elo_for_discord(self, discord_id: int) -> float:
        with self.conn() as c:
            row = c.execute(
                "SELECT elo FROM players WHERE discord_id = ?", (discord_id,)
            ).fetchone()
            return row["elo"] if row else DEFAULT_ELO

    def apply_elo_updates(self, match_id: int, updates: list[EloUpdate]) -> None:
        with self.conn() as c:
            for u in updates:
                c.execute("UPDATE players SET elo = ? WHERE id = ?", (u.elo_after, u.player_id))
                c.execute(
                    """
                    UPDATE match_stats SET elo_before = ?, elo_after = ?
                    WHERE match_id = ? AND player_id = ?
                    """,
                    (u.elo_before, u.elo_after, match_id, u.player_id),
                )

    def elo_leaderboard(
        self, min_matches: int = 0, include_unclaimed: bool = True
    ) -> list[dict]:
        with self.conn() as c:
            rows = c.execute(
                """
                SELECT p.id, p.discord_id, p.riot_id, p.display_name, p.claimed_at, p.elo,
                       COUNT(DISTINCT ms.match_id) AS match_count
                FROM players p
                LEFT JOIN match_stats ms ON ms.player_id = p.id
                GROUP BY p.id
                """
            ).fetchall()
        out = []
        for row in rows:
            if not include_unclaimed and row["discord_id"] is None:
                continue
            if row["match_count"] < min_matches:
                continue
            out.append(
                {
                    "player_id": row["id"],
                    "discord_id": row["discord_id"],
                    "display_name": row["display_name"],
                    "riot_id": row["riot_id"],
                    "claimed": row["claimed_at"] is not None,
                    "elo": row["elo"],
                    "match_count": row["match_count"],
                }
            )
        out.sort(key=lambda r: r["elo"], reverse=True)
        return out

    # ---------- guild config ----------

    def get_gated_role(self, guild_id: int) -> int | None:
        with self.conn() as c:
            row = c.execute(
                "SELECT gated_role_id FROM guild_config WHERE guild_id = ?", (guild_id,)
            ).fetchone()
            return row["gated_role_id"] if row else None

    def set_gated_role(self, guild_id: int, role_id: int | None) -> None:
        with self.conn() as c:
            c.execute(
                """
                INSERT INTO guild_config(guild_id, gated_role_id) VALUES (?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET gated_role_id = excluded.gated_role_id
                """,
                (guild_id, role_id),
            )

    # ---------- matches ----------

    def match_exists_by_external_id(self, external_id: str) -> int | None:
        with self.conn() as c:
            row = c.execute(
                "SELECT id FROM matches WHERE external_id = ?", (external_id,)
            ).fetchone()
            return row["id"] if row else None

    def submit_match(
        self,
        rounds: int,
        map_name: str | None,
        notes: str | None,
        rows: list[tuple[int, str | None, PlayerStats, TrackerRow | None]],
        external_id: str | None = None,
        source: str = "manual",
        guild_id: int | None = None,
        score_a: int = 0,
        score_b: int = 0,
    ) -> int:
        """Insert a match and its per-player stat rows. Returns match id.

        Each row is (player_id, team, PlayerStats, optional TrackerRow).
        """
        with self.conn() as c:
            cur = c.execute(
                "INSERT INTO matches(rounds, map, notes, external_id, source, guild_id, score_a, score_b) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (rounds, map_name, notes, external_id, source, guild_id, score_a, score_b),
            )
            match_id = cur.lastrowid
            c.executemany(
                """
                INSERT INTO match_stats(
                    match_id, player_id, team,
                    kpr, apr, dpr, adr, kast, rounds,
                    acs, kills, deaths, assists, kd, dd_delta, hs_pct, fk, fd, mk,
                    rank_name, rank_tier
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        match_id,
                        player_id,
                        team,
                        s.kpr,
                        s.apr,
                        s.dpr,
                        s.adr,
                        s.kast,
                        s.rounds,
                        t.acs if t else None,
                        t.kills if t else None,
                        t.deaths if t else None,
                        t.assists if t else None,
                        t.kd if t else None,
                        t.dd_delta if t else None,
                        t.hs_pct if t else None,
                        t.fk if t else None,
                        t.fd if t else None,
                        t.mk if t else None,
                        t.rank_name if t else None,
                        t.rank_tier if t else None,
                    )
                    for player_id, team, s, t in rows
                ],
            )
            return match_id

    # ---------- aggregates ----------

    def player_matches(self, player_id: int) -> list[PlayerStats]:
        with self.conn() as c:
            cur = c.execute(
                "SELECT kpr, apr, dpr, adr, kast, rounds FROM match_stats WHERE player_id = ?",
                (player_id,),
            )
            return [PlayerStats(**dict(r)) for r in cur.fetchall()]

    def league_avg_adr(self) -> float:
        with self.conn() as c:
            row = c.execute(
                "SELECT SUM(adr * rounds) AS num, SUM(rounds) AS den FROM match_stats"
            ).fetchone()
            if not row or not row["den"]:
                return 0.0
            return row["num"] / row["den"]

    def all_players(self) -> list[sqlite3.Row]:
        with self.conn() as c:
            return c.execute(
                "SELECT id, discord_id, riot_id, display_name, claimed_at, elo FROM players"
            ).fetchall()

    def player_tracker_summary(self, player_id: int) -> dict | None:
        with self.conn() as c:
            row = c.execute(
                """
                SELECT
                    SUM(acs * rounds)    AS acs_num,
                    SUM(hs_pct * rounds) AS hs_num,
                    SUM(rounds)          AS rd_den,
                    SUM(kills)           AS kills,
                    SUM(deaths)          AS deaths,
                    SUM(assists)         AS assists,
                    SUM(fk)              AS fk,
                    SUM(fd)              AS fd,
                    SUM(mk)              AS mk
                FROM match_stats
                WHERE player_id = ? AND acs IS NOT NULL
                """,
                (player_id,),
            ).fetchone()
            if not row or not row["rd_den"]:
                return None
            den = row["rd_den"]
            return {
                "acs": row["acs_num"] / den,
                "hs_pct": row["hs_num"] / den,
                "kills": row["kills"] or 0,
                "deaths": row["deaths"] or 0,
                "assists": row["assists"] or 0,
                "fk": row["fk"] or 0,
                "fd": row["fd"] or 0,
                "mk": row["mk"] or 0,
            }

    def player_latest_rank(self, player_id: int) -> tuple[str | None, int | None]:
        """Return (rank_name, rank_tier) from this player's most recently imported match."""
        with self.conn() as c:
            row = c.execute(
                """
                SELECT ms.rank_name, ms.rank_tier
                FROM match_stats ms
                JOIN matches m ON m.id = ms.match_id
                WHERE ms.player_id = ? AND ms.rank_name IS NOT NULL
                ORDER BY m.created_at DESC, m.id DESC
                LIMIT 1
                """,
                (player_id,),
            ).fetchone()
            if not row:
                return (None, None)
            return (row["rank_name"], row["rank_tier"])

    def reset_leaderboard(self) -> tuple[int, int]:
        """Delete all matches and match_stats, reset every player's ELO to default.
        Returns (matches_deleted, players_reset)."""
        with self.conn() as c:
            matches_deleted = c.execute("SELECT COUNT(*) FROM matches").fetchone()[0]
            players_reset = c.execute("SELECT COUNT(*) FROM players").fetchone()[0]
            c.execute("DELETE FROM matches")  # cascades to match_stats via FK
            c.execute(f"UPDATE players SET elo = {DEFAULT_ELO}")
        return matches_deleted, players_reset

    def leaderboard(self, min_rounds: int = 0, include_unclaimed: bool = True) -> list[dict]:
        avg = self.league_avg_adr()
        out: list[dict] = []
        for p in self.all_players():
            if not include_unclaimed and p["discord_id"] is None:
                continue
            matches = self.player_matches(p["id"])
            career = aggregate_career(matches)
            if career is None or career.rounds < min_rounds:
                continue
            rank_name, rank_tier = self.player_latest_rank(p["id"])
            out.append(
                {
                    "player_id": p["id"],
                    "discord_id": p["discord_id"],
                    "display_name": p["display_name"],
                    "riot_id": p["riot_id"],
                    "claimed": p["claimed_at"] is not None,
                    "career": career,
                    "rating": vlr_rating(career, avg),
                    "rank_name": rank_name,
                    "rank_tier": rank_tier,
                }
            )
        out.sort(key=lambda r: r["rating"], reverse=True)
        return out
