from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

import discord
from discord.ext import commands
from dotenv import load_dotenv

from cogs.lobby import setup as setup_lobby
from cogs.stats import setup as setup_stats
from db import Database

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("vlr-bot")


def make_bot(db: Database, guild_id: int | None) -> commands.Bot:
    intents = discord.Intents.default()
    intents.members = True
    bot = commands.Bot(command_prefix="!", intents=intents)

    @bot.event
    async def on_ready():
        log.info("Logged in as %s (id=%s)", bot.user, bot.user.id if bot.user else "?")
        try:
            if guild_id:
                guild = discord.Object(id=guild_id)
                bot.tree.copy_global_to(guild=guild)
                synced = await bot.tree.sync(guild=guild)
                log.info("Synced %d guild commands to %s", len(synced), guild_id)
            else:
                synced = await bot.tree.sync()
                log.info("Synced %d global commands", len(synced))
        except Exception:
            log.exception("Command sync failed")

    async def _add_cogs():
        await setup_lobby(bot, db)
        await setup_stats(bot, db)

    bot._add_cogs_task = _add_cogs  # type: ignore[attr-defined]
    return bot


async def main() -> None:
    load_dotenv()
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise SystemExit("Set DISCORD_TOKEN in environment or .env")
    guild_id_raw = os.getenv("DISCORD_GUILD_ID")
    guild_id = int(guild_id_raw) if guild_id_raw else None
    db_path = os.getenv("DB_PATH", "vlr.db")

    db = Database(Path(db_path))
    bot = make_bot(db, guild_id)

    async with bot:
        await bot._add_cogs_task()  # type: ignore[attr-defined]
        await bot.start(token)


if __name__ == "__main__":
    asyncio.run(main())
