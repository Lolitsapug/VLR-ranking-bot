# VLR Ranking Bot

Discord bot for Valorant customs. Players queue in a channel, the bot auto-starts at 10 with randomized teams, and after the custom is done you paste the Tracker.gg match link to save everyone's stats. Career VLR rating leaderboard included.

## Setup

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
notepad .env  # paste DISCORD_TOKEN and DISCORD_GUILD_ID
python bot.py
```

Create the bot at <https://discord.com/developers/applications>, enable **Server Members Intent**, and invite it with `bot` + `applications.commands` scopes. Set `DISCORD_GUILD_ID` in `.env` to your server ID so slash commands appear immediately.

## How the flow works

1. **Configure once (server admin)**: `/set-role role:@CustomsHost` — only members with this role (or Manage Server permission) can run `/lobby`, `/force-start`, and `/import-match`. If you don't set a role, anyone can.
2. **Players link themselves once**: `/set-riot-id riot_id:Name#Tag` — must match the exact string Tracker shows, including `#TAG`.
3. **Run a custom**: `/lobby` opens a queue. Players hit **Join Queue**. At 10/10 the bot auto-locks the lobby and randomly splits into Team A / Team B. (Players 11+ go on a waitlist.)
4. **Force-start** if you want to start with fewer than 10: `/force-start` — randomly splits whoever's currently queued.
5. **Play the custom** in Valorant.
6. **Import the stats**: `/import-match link:<tracker URL>` in the same channel. The bot saves all 10 players' stats:
   - Linked players → stats land directly on their profile
   - Unlinked players → stats saved under a placeholder row keyed by Riot ID
7. **Unlinked players catch up later** with `/claim riot_id:Name#Tag` to inherit their saved stats.
8. After `/import-match`, the lobby closes. If anyone was on the waitlist, the bot posts a fresh lobby seeded with them.

## Commands

### Lobby
- `/lobby [map]` — open a queue. **Role-gated.**
- `/force-start` — start now with whoever's queued (≥1 player). Randomizes teams. **Role-gated.**
- `/set-role [role]` — configure the gated role. Manage Server only. Pass no role to clear.

### Stats
- `/import-match link:<tracker URL>` — must be in a channel with a LIVE lobby. **Role-gated.**
- `/set-riot-id riot_id:Name#Tag` — link your Discord to a fresh Riot ID.
- `/claim riot_id:Name#Tag` — attach your Discord to an unclaimed placeholder.
- `/force-unlink [player] [riot_id]` — strip a player's Discord link. Stats are kept; the Riot ID becomes claimable again. Pass exactly one of `player` (Discord user) or `riot_id`. **Role-gated.** Useful for fixing wrong-Riot-ID typos or unlinking someone who left the server.
- `/profile [player] [riot_id]` — career stats + VLR rating. Either pick a Discord user or look up by Riot ID (works for unclaimed too).
- `/leaderboard [min_rounds] [include_unclaimed]` — top players by VLR rating.

## VLR Rating formula

Uses the Run It Back approximation:

```
VLR ≈ 0.898·KPR + 0.228·APR − 0.434·DPR + 0.0025·ADRa + 0.434·SR + 0.313·KAST + 0.175
```

- **SR (Survival Rate)** = `1 − DPR`.
- **ADRa (Adjusted ADR)** = `ADR − league_avg_ADR`. The league average is the round-weighted mean ADR across every saved row.
- **KAST** is stored as a decimal (0.72 = 72%).

Career numbers are aggregated as round-weighted averages.

## Why no manual stat entry?

Earlier versions had `/start-match` + `/submit-stat`. That's gone — the rule is "only customs count," which we can only enforce through the lobby. If you typed stats manually, the bot couldn't tell whether they were from a custom or a random ranked game. So the only path to saved stats is `/import-match` while a lobby is live.

If Tracker.gg is ever unreachable (their API is undocumented and Cloudflare-gated), the import command will fail and you'll just have to wait until it's back up.

## Caveats

- **Rank shown is the player's rank at the time of their most recently imported match.** `/profile` and `/leaderboard` both pull from that snapshot. The match summary embed shows each player's rank at the time of *that* match. Tracker's current rank isn't queried — re-importing newer matches is what refreshes it.
- **Tracker is undocumented.** `api.tracker.gg` can change shape or tighten gating without notice. If `/import-match` starts failing, the scraper in `tracker.py` is where to look.
- **Riot IDs are case-insensitive but special characters matter.** `Λddtex#GOAT` ≠ `Addtex#GOAT`. The `/import-match` summary shows the exact string Tracker is using — copy that to `/claim` it.
- **One Discord = one Riot ID.** No multi-account linking. `/set-riot-id` and `/claim` both refuse if your Discord is already linked elsewhere.
- **Re-importing is blocked.** Once a Tracker match UUID is in the DB, re-running `/import-match` with that link is rejected. If you need to fix something, delete the match row in `vlr.db` first.
- **Lobby state is in-memory.** A bot restart wipes any open lobbies. Saved match data is in SQLite and survives.

## Schema

- `players(id PK, discord_id UNIQUE NULL, riot_id UNIQUE, display_name, claimed_at NULL)` — `claimed_at IS NULL` = placeholder
- `matches(id PK, created_at, rounds, map, notes, external_id UNIQUE, source, guild_id)`
- `match_stats(match_id, player_id, team, kpr, apr, dpr, adr, kast, rounds, acs, kills, deaths, assists, kd, dd_delta, hs_pct, fk, fd, mk, rank_name, rank_tier)` — PK (match_id, player_id)
- `guild_config(guild_id PK, gated_role_id)`

Wipe the DB by deleting `vlr.db`. (Recommended if upgrading from an earlier schema.)
