from __future__ import annotations

import random
from enum import Enum

import discord
from discord import app_commands
from discord.ext import commands

from db import Database
from elo import DEFAULT_ELO, balanced_teams

TEAM_SIZE = 5
LOBBY_SIZE = TEAM_SIZE * 2


def has_gated_role(member: discord.Member, role_id: int | None) -> bool:
    """True if the gated role is unset (everyone allowed) or the member has it / has Manage Guild."""
    if role_id is None:
        return True
    if member.guild_permissions.manage_guild:
        return True
    return any(r.id == role_id for r in member.roles)


class LobbyState(Enum):
    QUEUEING = "queueing"
    LIVE = "live"
    CLOSED = "closed"


class Lobby:
    def __init__(
        self,
        host_id: int,
        channel_id: int,
        map_name: str | None = None,
        balanced: bool = False,
    ):
        self.host_id = host_id
        self.channel_id = channel_id
        self.map_name = map_name
        self.balanced = balanced
        self.state = LobbyState.QUEUEING
        self.queue: list[int] = []         # current lobby (capped at LOBBY_SIZE)
        self.waitlist: list[int] = []      # overflow, auto-promoted when this lobby closes
        self.team_a: list[int] = []
        self.team_b: list[int] = []
        self.team_a_avg_elo: float | None = None
        self.team_b_avg_elo: float | None = None
        self.message: discord.Message | None = None

    # ---------- queue management ----------

    def all_in_lobby(self) -> set[int]:
        return set(self.queue) | set(self.team_a) | set(self.team_b)

    def is_known(self, uid: int) -> bool:
        return uid in self.all_in_lobby() or uid in self.waitlist

    def join(self, uid: int) -> str:
        if self.state != LobbyState.QUEUEING:
            return "Lobby is already live — no joining."
        if self.is_known(uid):
            return "You're already in the queue."
        if len(self.queue) < LOBBY_SIZE:
            self.queue.append(uid)
            return f"Joined queue ({len(self.queue)}/{LOBBY_SIZE})."
        self.waitlist.append(uid)
        return f"Lobby's full — you're #{len(self.waitlist)} on the waitlist."

    def leave(self, uid: int) -> str:
        if self.state == LobbyState.LIVE:
            # Allow leaving the live roster (we'll just record them as not present),
            # but block to keep the lobby intact. Simpler: refuse.
            return "Lobby is already live; you can't leave now."
        if uid in self.queue:
            self.queue.remove(uid)
            # Promote first waitlister into the freed slot.
            if self.waitlist:
                self.queue.append(self.waitlist.pop(0))
            return "Left the queue."
        if uid in self.waitlist:
            self.waitlist.remove(uid)
            return "Left the waitlist."
        return "You weren't in the queue."

    # ---------- starting ----------

    def is_full(self) -> bool:
        return len(self.queue) == LOBBY_SIZE

    def start(
        self,
        *,
        team_a: list[int] | None = None,
        team_b: list[int] | None = None,
        team_a_avg_elo: float | None = None,
        team_b_avg_elo: float | None = None,
    ) -> bool:
        """Lock the queue into team A/B. Returns False if no one is queued.

        Pass team_a/team_b explicitly for ELO-balanced splits; omit for random.
        """
        if self.state != LobbyState.QUEUEING:
            return False
        if not self.queue:
            return False
        if team_a is not None and team_b is not None:
            self.team_a = team_a
            self.team_b = team_b
        else:
            pool = list(self.queue)
            random.shuffle(pool)
            half = len(pool) // 2 + len(pool) % 2  # if odd, team A gets the extra
            self.team_a = pool[:half]
            self.team_b = pool[half:]
        self.team_a_avg_elo = team_a_avg_elo
        self.team_b_avg_elo = team_b_avg_elo
        self.queue.clear()
        self.state = LobbyState.LIVE
        return True

    def lobby_player_ids(self) -> list[int]:
        return self.team_a + self.team_b

    def close(self) -> list[int]:
        """Mark the lobby closed. Returns the waitlist (caller can seed a new lobby with these)."""
        self.state = LobbyState.CLOSED
        promoted = list(self.waitlist)
        self.waitlist.clear()
        return promoted


def _fmt_ids(guild: discord.Guild | None, ids: list[int]) -> str:
    if not ids:
        return "_empty_"
    lines = []
    for uid in ids:
        m = guild.get_member(uid) if guild else None
        lines.append(f"• {m.mention if m else f'<@{uid}>'}")
    return "\n".join(lines)


class LobbyView(discord.ui.View):
    def __init__(self, cog: "LobbyCog", lobby: Lobby):
        super().__init__(timeout=None)
        self.cog = cog
        self.lobby = lobby

    async def _refresh(self, interaction: discord.Interaction) -> None:
        # Disable buttons once the lobby is no longer in QUEUEING state.
        if self.lobby.state != LobbyState.QUEUEING:
            for child in self.children:
                child.disabled = True
        embed = self.cog.render_embed(self.lobby, interaction.guild)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Join Queue", style=discord.ButtonStyle.success, custom_id="lobby_join")
    async def join(self, interaction: discord.Interaction, _: discord.ui.Button):
        msg = self.lobby.join(interaction.user.id)
        # Auto-start when full.
        if self.lobby.is_full() and self.lobby.state == LobbyState.QUEUEING:
            if self.lobby.balanced:
                team_a, team_b, avg_a, avg_b = self.cog._compute_balanced_teams(self.lobby)
                self.lobby.start(team_a=team_a, team_b=team_b, team_a_avg_elo=avg_a, team_b_avg_elo=avg_b)
            else:
                self.lobby.start()
        await self._refresh(interaction)
        await interaction.followup.send(msg, ephemeral=True)

    @discord.ui.button(label="Leave", style=discord.ButtonStyle.danger, custom_id="lobby_leave")
    async def leave(self, interaction: discord.Interaction, _: discord.ui.Button):
        msg = self.lobby.leave(interaction.user.id)
        await self._refresh(interaction)
        await interaction.followup.send(msg, ephemeral=True)


class LobbyCog(commands.Cog):
    def __init__(self, bot: commands.Bot, db: Database):
        self.bot = bot
        self.db = db
        # One active lobby per channel.
        self.lobbies: dict[int, Lobby] = {}

    def _compute_balanced_teams(
        self, lobby: Lobby
    ) -> tuple[list[int], list[int], float, float]:
        """Look up ELOs for all queued Discord users and return ELO-balanced teams.
        Returns (team_a_ids, team_b_ids, avg_elo_a, avg_elo_b).
        Players without a linked Riot ID are assigned DEFAULT_ELO.
        """
        queue = lobby.queue
        elos = [self.db.get_elo_for_discord(uid) for uid in queue]
        team_a, team_b = balanced_teams(queue, elos)
        id_to_elo = dict(zip(queue, elos))
        avg_a = sum(id_to_elo[uid] for uid in team_a) / len(team_a) if team_a else DEFAULT_ELO
        avg_b = sum(id_to_elo[uid] for uid in team_b) / len(team_b) if team_b else DEFAULT_ELO
        return team_a, team_b, avg_a, avg_b

    # Exposed for other cogs (e.g. stats) to query the active lobby.
    def live_lobby_for_channel(self, channel_id: int) -> Lobby | None:
        lob = self.lobbies.get(channel_id)
        if lob is not None and lob.state == LobbyState.LIVE:
            return lob
        return None

    def render_embed(
        self,
        lobby: Lobby,
        guild: discord.Guild | None,
    ) -> discord.Embed:
        if lobby.state == LobbyState.QUEUEING:
            title = "Valorant Customs — Queue"
            color = 0xFA4454
        elif lobby.state == LobbyState.LIVE:
            title = "Valorant Customs — LIVE"
            color = 0x00B894
        else:
            title = "Valorant Customs — Closed"
            color = 0x636E72

        embed = discord.Embed(title=title, color=color)
        if lobby.map_name:
            embed.add_field(name="Map", value=lobby.map_name, inline=True)
        host = guild.get_member(lobby.host_id) if guild else None
        embed.add_field(
            name="Host",
            value=host.mention if host else f"<@{lobby.host_id}>",
            inline=True,
        )

        if lobby.state == LobbyState.QUEUEING:
            embed.add_field(
                name=f"Queue ({len(lobby.queue)}/{LOBBY_SIZE})",
                value=_fmt_ids(guild, lobby.queue),
                inline=False,
            )
            if lobby.waitlist:
                embed.add_field(
                    name=f"Waitlist ({len(lobby.waitlist)})",
                    value=_fmt_ids(guild, lobby.waitlist),
                    inline=False,
                )
            mode = "ELO-balanced" if lobby.balanced else "randomized"
            embed.set_footer(text=f"Auto-starts at 10/10. Teams will be {mode}.")
        else:
            a_label = f"Team A ({len(lobby.team_a)})"
            b_label = f"Team B ({len(lobby.team_b)})"
            if lobby.team_a_avg_elo is not None:
                a_label += f" — avg ELO {lobby.team_a_avg_elo:.0f}"
            if lobby.team_b_avg_elo is not None:
                b_label += f" — avg ELO {lobby.team_b_avg_elo:.0f}"
            embed.add_field(name=a_label, value=_fmt_ids(guild, lobby.team_a), inline=False)
            embed.add_field(name=b_label, value=_fmt_ids(guild, lobby.team_b), inline=False)
            if lobby.state == LobbyState.LIVE:
                embed.set_footer(
                    text="Lobby is live — run /import-match <tracker link> when the custom ends."
                )
            else:
                embed.set_footer(text="Closed.")

        return embed

    # ---------- commands ----------

    @app_commands.command(name="lobby", description="Open a Valorant customs lobby in this channel.")
    @app_commands.describe(map="Optional map name", balanced="Balance teams by ELO instead of randomizing (default: False)")
    @app_commands.guild_only()
    async def lobby(self, interaction: discord.Interaction, map: str | None = None, balanced: bool = False):
        if not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("Must be used in a server.", ephemeral=True)
            return
        gated_role = self.db.get_gated_role(interaction.guild_id)
        if not has_gated_role(interaction.user, gated_role):
            await interaction.response.send_message(
                "You don't have the role required to create a lobby.", ephemeral=True
            )
            return
        existing = self.lobbies.get(interaction.channel_id)
        if existing is not None and existing.state != LobbyState.CLOSED:
            await interaction.response.send_message(
                f"There's already an active {existing.state.value} lobby in this channel.",
                ephemeral=True,
            )
            return

        lobby = Lobby(
            host_id=interaction.user.id,
            channel_id=interaction.channel_id,
            map_name=map,
            balanced=balanced,
        )
        self.lobbies[interaction.channel_id] = lobby
        view = LobbyView(self, lobby)
        embed = self.render_embed(lobby, interaction.guild)
        await interaction.response.send_message(embed=embed, view=view)
        lobby.message = await interaction.original_response()

    @app_commands.command(
        name="force-start",
        description="Force-start the lobby even if it's not full. Randomly splits whoever's queued.",
    )
    @app_commands.guild_only()
    async def force_start(self, interaction: discord.Interaction):
        if not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("Must be used in a server.", ephemeral=True)
            return
        gated_role = self.db.get_gated_role(interaction.guild_id)
        if not has_gated_role(interaction.user, gated_role):
            await interaction.response.send_message(
                "You don't have the role required to force-start.", ephemeral=True
            )
            return
        lobby = self.lobbies.get(interaction.channel_id)
        if lobby is None or lobby.state != LobbyState.QUEUEING:
            await interaction.response.send_message(
                "No queueing lobby in this channel.", ephemeral=True
            )
            return
        if not lobby.queue:
            await interaction.response.send_message("Queue is empty.", ephemeral=True)
            return
        if lobby.balanced:
            team_a, team_b, avg_a, avg_b = self._compute_balanced_teams(lobby)
            lobby.start(team_a=team_a, team_b=team_b, team_a_avg_elo=avg_a, team_b_avg_elo=avg_b)
        else:
            lobby.start()
        if lobby.message is not None:
            view = LobbyView(self, lobby)
            for child in view.children:
                child.disabled = True
            try:
                await lobby.message.edit(
                    embed=self.render_embed(lobby, interaction.guild), view=view
                )
            except discord.HTTPException:
                pass
        mode = "ELO-balanced" if lobby.balanced else "randomized"
        await interaction.response.send_message(
            f"Lobby force-started with {len(lobby.lobby_player_ids())} player(s) — teams {mode}."
        )

    @app_commands.command(name="set-role", description="Set the role allowed to create/force-start lobbies.")
    @app_commands.describe(role="Role allowed to use /lobby and /force-start. Pass nothing to clear.")
    @app_commands.guild_only()
    async def set_role(self, interaction: discord.Interaction, role: discord.Role | None = None):
        if not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("Must be used in a server.", ephemeral=True)
            return
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message(
                "You need Manage Server permission to configure the gated role.",
                ephemeral=True,
            )
            return
        self.db.set_gated_role(interaction.guild_id, role.id if role else None)
        if role is None:
            await interaction.response.send_message(
                "Gated role cleared — anyone can create or force-start lobbies.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                f"Gated role set to {role.mention}. Members with this role (or Manage Server) "
                "can use `/lobby`, `/force-start`, and `/import-match`.",
                ephemeral=True,
            )

    async def close_lobby_and_promote(
        self, channel: discord.abc.Messageable, guild: discord.Guild | None
    ) -> int:
        """Close the live lobby in this channel and, if there's a waitlist, post a fresh lobby
        seeded with those players. Returns the count of promoted players (0 if none)."""
        channel_id = getattr(channel, "id", None)
        if channel_id is None:
            return 0
        lobby = self.lobbies.get(channel_id)
        if lobby is None:
            return 0
        promoted = lobby.close()
        # Disable buttons on the closed lobby message.
        if lobby.message is not None:
            view = LobbyView(self, lobby)
            for child in view.children:
                child.disabled = True
            try:
                await lobby.message.edit(embed=self.render_embed(lobby, guild), view=view)
            except discord.HTTPException:
                pass
        self.lobbies.pop(channel_id, None)
        if not promoted:
            return 0
        new_lobby = Lobby(
            host_id=lobby.host_id,
            channel_id=channel_id,
            map_name=lobby.map_name,
            balanced=lobby.balanced,
        )
        new_lobby.queue = promoted[:LOBBY_SIZE]
        new_lobby.waitlist = promoted[LOBBY_SIZE:]
        self.lobbies[channel_id] = new_lobby
        view = LobbyView(self, new_lobby)
        embed = self.render_embed(new_lobby, guild)
        try:
            msg = await channel.send(embed=embed, view=view)
            new_lobby.message = msg
        except discord.HTTPException:
            pass
        return len(promoted)


async def setup(bot: commands.Bot, db: Database) -> None:
    await bot.add_cog(LobbyCog(bot, db))
