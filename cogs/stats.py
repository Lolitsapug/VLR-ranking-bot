from __future__ import annotations

import asyncio

import discord
from discord import app_commands
from discord.ext import commands

from cogs.lobby import LobbyCog, has_gated_role
from db import Database
from elo import compute_elo_updates
from rating import (
    PlayerStats,
    TrackerRow,
    adjusted_adr,
    aggregate_career,
    survival_rate,
    vlr_rating,
)
from tracker import TrackerError, fetch_match


def _rank_suffix(rank_name: str | None) -> str:
    return f" ({rank_name})" if rank_name else ""


class PendingManualMatch:
    """Per-channel buffer for manual-entry mode (Tracker fallback)."""

    def __init__(self, opener_id: int, rounds: int, map_name: str | None, notes: str | None):
        self.opener_id = opener_id
        self.rounds = rounds
        self.map_name = map_name
        self.notes = notes
        self.rows: list[tuple[int, str | None, PlayerStats, TrackerRow | None]] = []

    def add(
        self,
        player_id: int,
        team: str | None,
        stats: PlayerStats,
        tracker: TrackerRow | None = None,
    ) -> None:
        self.rows = [r for r in self.rows if r[0] != player_id]
        self.rows.append((player_id, team, stats, tracker))


class StatsCog(commands.Cog):
    def __init__(self, bot: commands.Bot, db: Database):
        self.bot = bot
        self.db = db
        self.pending: dict[int, PendingManualMatch] = {}

    def _lobby_cog(self) -> LobbyCog | None:
        cog = self.bot.get_cog("LobbyCog")
        return cog if isinstance(cog, LobbyCog) else None

    # ---------- import from Tracker ----------

    @app_commands.command(
        name="import-match",
        description="Import a Tracker.gg match. Only works while a lobby in this channel is LIVE.",
    )
    @app_commands.describe(link="Tracker.gg match URL or UUID")
    @app_commands.guild_only()
    async def import_match(self, interaction: discord.Interaction, link: str):
        if not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("Must be used in a server.", ephemeral=True)
            return
        gated_role = self.db.get_gated_role(interaction.guild_id)
        if not has_gated_role(interaction.user, gated_role):
            await interaction.response.send_message(
                "You don't have the role required to import matches.", ephemeral=True
            )
            return
        lobby_cog = self._lobby_cog()
        lobby = lobby_cog.live_lobby_for_channel(interaction.channel_id) if lobby_cog else None
        if lobby is None:
            await interaction.response.send_message(
                "No live lobby in this channel. Run `/lobby`, wait for it to fill (or `/force-start`), "
                "then import once the custom finishes.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True)
        try:
            match = await asyncio.to_thread(fetch_match, link)
        except TrackerError as e:
            await interaction.followup.send(f"Couldn't import: {e}", ephemeral=True)
            return

        existing_id = self.db.match_exists_by_external_id(match.external_id)
        if existing_id is not None:
            await interaction.followup.send(
                f"Match `{match.external_id}` is already in the DB as #{existing_id}.",
                ephemeral=True,
            )
            return

        # Sanity check: at least one lobby member's linked Riot ID must appear in the Tracker scoreboard.
        # This blocks the case of pasting a random match URL by mistake without forcing pre-linking.
        lobby_discord_ids = lobby.lobby_player_ids()
        lobby_riot_ids_lower: set[str] = set()
        for did in lobby_discord_ids:
            p = self.db.player_by_discord(did)
            if p is not None:
                lobby_riot_ids_lower.add(p["riot_id"].lower())
        tracker_riot_ids_lower = {ip.riot_id.lower() for ip in match.players}
        overlap = lobby_riot_ids_lower & tracker_riot_ids_lower
        if lobby_riot_ids_lower and not overlap:
            await interaction.followup.send(
                "This Tracker match doesn't include any of the linked players in this lobby. "
                "Double-check the link — refusing to import.",
                ephemeral=True,
            )
            return

        # Persist all 10 players. Unlinked Riot IDs become placeholder player rows.
        rows: list[tuple[int, str | None, PlayerStats, TrackerRow | None]] = []
        claimed_summary: list[str] = []
        placeholder_summary: list[str] = []
        for ip in match.players:
            existing = self.db.player_by_riot(ip.riot_id)
            if existing is not None:
                player_id = existing["id"]
                if existing["discord_id"] is not None:
                    # Best-effort refresh display name from Discord if we know them in the guild.
                    member = (
                        interaction.guild.get_member(existing["discord_id"])
                        if interaction.guild
                        else None
                    )
                    if member is not None:
                        self.db.update_display_name(player_id, member.display_name)
                    claimed_summary.append(
                        f"• `{ip.riot_id}` → <@{existing['discord_id']}>"
                        f"{_rank_suffix(ip.tracker.rank_name)}  "
                        f"({ip.tracker.kills}/{ip.tracker.deaths}/{ip.tracker.assists}, "
                        f"ACS {ip.tracker.acs:.0f})"
                    )
                else:
                    placeholder_summary.append(
                        f"• `{ip.riot_id}`{_rank_suffix(ip.tracker.rank_name)}  "
                        f"({ip.tracker.kills}/{ip.tracker.deaths}/{ip.tracker.assists}, "
                        f"ACS {ip.tracker.acs:.0f})"
                    )
            else:
                player_id = self.db.get_or_create_placeholder(ip.riot_id)
                placeholder_summary.append(
                    f"• `{ip.riot_id}`{_rank_suffix(ip.tracker.rank_name)}  "
                    f"({ip.tracker.kills}/{ip.tracker.deaths}/{ip.tracker.assists}, "
                    f"ACS {ip.tracker.acs:.0f})"
                )
            rows.append((player_id, ip.team, ip.stats, ip.tracker))

        notes = f"Tracker import • {match.score_a}-{match.score_b}"
        match_id = self.db.submit_match(
            rounds=match.rounds,
            map_name=match.map_name,
            notes=notes,
            rows=rows,
            external_id=match.external_id,
            source="tracker",
            guild_id=interaction.guild_id,
            score_a=match.score_a,
            score_b=match.score_b,
        )

        # Compute and persist ELO updates for all 10 players.
        player_ids = [r[0] for r in rows]
        teams = [r[1] or "A" for r in rows]
        match_player_stats = [r[2] for r in rows]
        current_elos = [self.db.get_player_elo(pid) for pid in player_ids]
        league_avg = self.db.league_avg_adr()
        elo_updates = compute_elo_updates(
            player_ids=player_ids,
            teams=teams,
            elos=current_elos,
            match_stats=match_player_stats,
            league_avg_adr=league_avg,
            score_a=match.score_a,
            score_b=match.score_b,
        )
        self.db.apply_elo_updates(match_id, elo_updates)
        elo_by_player = {u.player_id: u for u in elo_updates}

        winning_team = "A" if match.score_a > match.score_b else ("B" if match.score_b > match.score_a else None)
        outcome_label = f"Team {'A' if winning_team == 'A' else 'B'} won" if winning_team else "Draw"

        embed = discord.Embed(
            title=f"Match #{match_id} imported",
            description=(
                f"**{match.map_name or 'Unknown map'}** • {match.rounds} rounds • "
                f"A {match.score_a} – {match.score_b} B"
            ),
            color=0xFA4454,
        )
        if claimed_summary:
            embed.add_field(
                name=f"Linked ({len(claimed_summary)})",
                value="\n".join(claimed_summary),
                inline=False,
            )
        if placeholder_summary:
            embed.add_field(
                name=f"Unclaimed ({len(placeholder_summary)})",
                value="\n".join(placeholder_summary)
                + "\n\n_Players can run `/claim <Riot ID>` to attach their Discord later._",
                inline=False,
            )

        # ELO changes summary
        elo_lines: list[str] = []
        for ip in match.players:
            existing = self.db.player_by_riot(ip.riot_id)
            if existing is None:
                continue
            u = elo_by_player.get(existing["id"])
            if u is None:
                continue
            sign = "+" if u.delta >= 0 else ""
            elo_lines.append(
                f"`{ip.riot_id}` ({ip.team}) {u.elo_before:.0f} → **{u.elo_after:.0f}** ({sign}{u.delta:.1f})"
            )
        if elo_lines:
            embed.add_field(
                name=f"ELO Changes — {outcome_label}",
                value="\n".join(elo_lines),
                inline=False,
            )

        # Close the live lobby and promote waitlist if any.
        promoted_count = 0
        if lobby_cog is not None:
            promoted_count = await lobby_cog.close_lobby_and_promote(
                interaction.channel, interaction.guild
            )
        if promoted_count:
            embed.set_footer(text=f"Lobby closed. {promoted_count} waitlister(s) seeded a new lobby.")
        else:
            embed.set_footer(text="Lobby closed.")

        await interaction.followup.send(
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    # ---------- identity ----------

    @app_commands.command(name="set-riot-id", description="Register a fresh Riot ID on your Discord profile.")
    @app_commands.describe(riot_id="e.g. TenZ#SEN — exactly as shown on Tracker.gg")
    @app_commands.guild_only()
    async def set_riot_id(self, interaction: discord.Interaction, riot_id: str):
        if "#" not in riot_id:
            await interaction.response.send_message(
                "Riot ID must include the tag (e.g. `TenZ#SEN`).", ephemeral=True
            )
            return
        try:
            row = self.db.set_riot_id(
                interaction.user.id, interaction.user.display_name, riot_id
            )
        except ValueError as e:
            await interaction.response.send_message(str(e), ephemeral=True)
            return
        await interaction.response.send_message(
            f"Linked to `{row['riot_id']}`.", ephemeral=True
        )

    @app_commands.command(
        name="claim",
        description="Claim an existing unclaimed Riot ID (one that already has saved stats).",
    )
    @app_commands.describe(riot_id="Your Riot ID, exactly as shown on Tracker")
    @app_commands.guild_only()
    async def claim(self, interaction: discord.Interaction, riot_id: str):
        if "#" not in riot_id:
            await interaction.response.send_message(
                "Riot ID must include the tag (e.g. `TenZ#SEN`).", ephemeral=True
            )
            return
        try:
            row = self.db.claim(interaction.user.id, interaction.user.display_name, riot_id)
        except ValueError as e:
            await interaction.response.send_message(str(e), ephemeral=True)
            return
        # How many matches / rounds did they just inherit?
        matches = self.db.player_matches(row["id"])
        career = aggregate_career(matches)
        rounds = career.rounds if career else 0
        await interaction.response.send_message(
            f"Claimed `{row['riot_id']}` — you've inherited "
            f"{len(matches)} match(es) and {rounds} round(s) of stats.",
            ephemeral=True,
        )

    @app_commands.command(
        name="force-unlink",
        description="Strip a player's Discord link. Keeps their stats; the Riot ID becomes claimable again.",
    )
    @app_commands.describe(
        player="Discord user to unlink",
        riot_id="Or unlink by Riot ID (useful if the user has left the server)",
    )
    @app_commands.guild_only()
    async def force_unlink(
        self,
        interaction: discord.Interaction,
        player: discord.Member | None = None,
        riot_id: str | None = None,
    ):
        if not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("Must be used in a server.", ephemeral=True)
            return
        gated_role = self.db.get_gated_role(interaction.guild_id)
        if not has_gated_role(interaction.user, gated_role):
            await interaction.response.send_message(
                "You don't have the role required to force-unlink.", ephemeral=True
            )
            return
        if (player is None) == (riot_id is None):
            await interaction.response.send_message(
                "Pass exactly one of `player` or `riot_id`.", ephemeral=True
            )
            return

        row = self.db.player_by_discord(player.id) if player else self.db.player_by_riot(riot_id)
        if row is None:
            target = player.mention if player else f"`{riot_id}`"
            await interaction.response.send_message(
                f"No player record for {target}.",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if row["discord_id"] is None:
            await interaction.response.send_message(
                f"`{row['riot_id']}` is already unclaimed.", ephemeral=True
            )
            return

        old_discord_id = row["discord_id"]
        old_riot_id = row["riot_id"]
        self.db.unlink_player(row["id"])
        await interaction.response.send_message(
            f"Unlinked <@{old_discord_id}> from `{old_riot_id}`. "
            "Stats are preserved; the Riot ID can be `/claim`ed again.",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    # ---------- profile / leaderboard ----------

    def _resolve_player_row(self, target_member: discord.Member | None, riot_id: str | None):
        if riot_id is not None:
            return self.db.player_by_riot(riot_id)
        if target_member is not None:
            return self.db.player_by_discord(target_member.id)
        return None

    @app_commands.command(name="profile", description="Show a player's career stats and VLR rating.")
    @app_commands.describe(
        player="Discord user (defaults to you)",
        riot_id="Or look up by Riot ID (works for unclaimed players too)",
    )
    @app_commands.guild_only()
    async def profile(
        self,
        interaction: discord.Interaction,
        player: discord.Member | None = None,
        riot_id: str | None = None,
    ):
        target = player or (interaction.user if isinstance(interaction.user, discord.Member) else None)
        row = self._resolve_player_row(target, riot_id)
        if row is None:
            label = riot_id or (target.display_name if target else "?")
            await interaction.response.send_message(
                f"No stats found for {label}.", ephemeral=True
            )
            return

        player_id = row["id"]
        matches = self.db.player_matches(player_id)
        career = aggregate_career(matches)
        if career is None:
            await interaction.response.send_message("No recorded rounds yet.", ephemeral=True)
            return
        avg_adr = self.db.league_avg_adr()
        rating = vlr_rating(career, avg_adr)
        sr = survival_rate(career.dpr)
        adra = adjusted_adr(career.adr, avg_adr)

        title = row["display_name"]
        if row["discord_id"] is None:
            title += " (unclaimed)"
        embed = discord.Embed(title=f"{title} — Career", color=0xFA4454)
        embed.add_field(name="Riot ID", value=row["riot_id"], inline=True)
        if row["discord_id"]:
            embed.add_field(name="Discord", value=f"<@{row['discord_id']}>", inline=True)
        rank_name, _ = self.db.player_latest_rank(player_id)
        if rank_name:
            embed.add_field(name="Rank", value=rank_name, inline=True)
        embed.add_field(name="VLR Rating", value=f"**{rating:.3f}**", inline=False)
        embed.add_field(name="KPR", value=f"{career.kpr:.2f}", inline=True)
        embed.add_field(name="APR", value=f"{career.apr:.2f}", inline=True)
        embed.add_field(name="DPR", value=f"{career.dpr:.2f}", inline=True)
        embed.add_field(name="ADR", value=f"{career.adr:.1f}", inline=True)
        embed.add_field(name="ADRa", value=f"{adra:+.1f}", inline=True)
        embed.add_field(name="KAST", value=f"{career.kast*100:.1f}%", inline=True)
        embed.add_field(name="SR", value=f"{sr*100:.1f}%", inline=True)
        embed.add_field(name="Rounds", value=str(career.rounds), inline=True)
        embed.add_field(name="Matches", value=str(len(matches)), inline=True)

        tracker_summary = self.db.player_tracker_summary(player_id)
        if tracker_summary is not None:
            embed.add_field(name="ACS", value=f"{tracker_summary['acs']:.0f}", inline=True)
            embed.add_field(name="HS%", value=f"{tracker_summary['hs_pct']*100:.1f}%", inline=True)
            embed.add_field(
                name="FK / FD / MK",
                value=f"{tracker_summary['fk']} / {tracker_summary['fd']} / {tracker_summary['mk']}",
                inline=True,
            )
        embed.set_footer(text=f"League avg ADR: {avg_adr:.1f}")
        await interaction.response.send_message(
            embed=embed, allowed_mentions=discord.AllowedMentions.none()
        )

    @app_commands.command(name="leaderboard", description="Top players by VLR rating.")
    @app_commands.describe(
        min_rounds="Minimum rounds played to appear (default 0)",
        include_unclaimed="Include placeholder rows for unclaimed Riot IDs (default true)",
    )
    @app_commands.guild_only()
    async def leaderboard(
        self,
        interaction: discord.Interaction,
        min_rounds: int = 0,
        include_unclaimed: bool = True,
    ):
        rows = self.db.leaderboard(min_rounds=min_rounds, include_unclaimed=include_unclaimed)
        if not rows:
            await interaction.response.send_message("No players qualify yet.", ephemeral=True)
            return
        lines = []
        for i, r in enumerate(rows[:25], start=1):
            c = r["career"]
            tag = "" if r["claimed"] else " *(unclaimed)*"
            rank = f" — {r['rank_name']}" if r.get("rank_name") else ""
            lines.append(
                f"`{i:>2}.` **{r['display_name']}**{tag}{rank} — `{r['rating']:.3f}`  "
                f"(KPR {c.kpr:.2f} / ADR {c.adr:.0f} / KAST {c.kast*100:.0f}% / {c.rounds}r)"
            )
        embed = discord.Embed(
            title="VLR Rating Leaderboard",
            description="\n".join(lines),
            color=0xFA4454,
        )
        footer_bits = []
        if min_rounds:
            footer_bits.append(f"min rounds: {min_rounds}")
        if not include_unclaimed:
            footer_bits.append("claimed only")
        if footer_bits:
            embed.set_footer(text=" • ".join(footer_bits))
        await interaction.response.send_message(embed=embed)


    @app_commands.command(name="elo-leaderboard", description="Top players by ELO rating.")
    @app_commands.describe(
        min_matches="Minimum matches played to appear (default 0)",
        include_unclaimed="Include placeholder rows for unclaimed Riot IDs (default true)",
    )
    @app_commands.guild_only()
    async def elo_leaderboard(
        self,
        interaction: discord.Interaction,
        min_matches: int = 0,
        include_unclaimed: bool = True,
    ):
        rows = self.db.elo_leaderboard(min_matches=min_matches, include_unclaimed=include_unclaimed)
        if not rows:
            await interaction.response.send_message("No players qualify yet.", ephemeral=True)
            return
        lines = []
        for i, r in enumerate(rows[:25], start=1):
            tag = "" if r["claimed"] else " *(unclaimed)*"
            lines.append(
                f"`{i:>2}.` **{r['display_name']}**{tag} — `{r['elo']:.0f}` ELO  "
                f"({r['match_count']} match{'es' if r['match_count'] != 1 else ''})"
            )
        embed = discord.Embed(
            title="ELO Leaderboard",
            description="\n".join(lines),
            color=0xFA4454,
        )
        footer_bits = []
        if min_matches:
            footer_bits.append(f"min matches: {min_matches}")
        if not include_unclaimed:
            footer_bits.append("claimed only")
        footer_bits.append("Base ELO: 1000")
        embed.set_footer(text=" • ".join(footer_bits))
        await interaction.response.send_message(embed=embed)


    @app_commands.command(
        name="reset-leaderboard",
        description="[ADMIN] Delete all matches and reset every player's ELO to 1000.",
    )
    @app_commands.guild_only()
    async def reset_leaderboard(self, interaction: discord.Interaction):
        if not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("Must be used in a server.", ephemeral=True)
            return
        gated_role = self.db.get_gated_role(interaction.guild_id)
        if not has_gated_role(interaction.user, gated_role):
            await interaction.response.send_message(
                "You don't have the role required to reset the leaderboard.", ephemeral=True
            )
            return

        view = _ConfirmResetView(interaction.user.id)
        await interaction.response.send_message(
            "**Are you sure?** This will permanently delete **all matches and stats** "
            "and reset every player's ELO to 1000. This cannot be undone.",
            view=view,
            ephemeral=True,
        )
        await view.wait()
        if not view.confirmed:
            await interaction.edit_original_response(content="Reset cancelled.", view=None)
            return

        matches_deleted, players_reset = self.db.reset_leaderboard()
        await interaction.edit_original_response(
            content=(
                f"Leaderboard reset. Deleted **{matches_deleted}** match(es) and "
                f"reset ELO for **{players_reset}** player(s)."
            ),
            view=None,
        )


class _ConfirmResetView(discord.ui.View):
    def __init__(self, author_id: int):
        super().__init__(timeout=30)
        self.author_id = author_id
        self.confirmed = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Not your confirmation.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Yes, reset everything", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.confirmed = True
        await interaction.response.defer()
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        self.stop()


async def setup(bot: commands.Bot, db: Database) -> None:
    await bot.add_cog(StatsCog(bot, db))
