"""
Exportiert regelmäßig eine konsistente Kopie von credits.db nach EXPORT_DIR,
von wo die Website (geetslys41st.com) sie lädt.

Nur aktiv, wenn EXPORT_DIR gesetzt ist (auf dem Server). Ersetzt den früheren
Weg über `!git_push` → GitHub → Website.
"""

import asyncio
import os

from discord.ext import commands, tasks

from config import EXPORT_DIR, EXPORT_INTERVAL_MINUTES
from database import snapshot_database


class Export(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        if EXPORT_DIR:
            self.export_loop.change_interval(minutes=EXPORT_INTERVAL_MINUTES)
            self.export_loop.start()
            print(f"DB export enabled: every {EXPORT_INTERVAL_MINUTES} min to {EXPORT_DIR}")

    def cog_unload(self):
        self.export_loop.cancel()

    @tasks.loop(minutes=5)
    async def export_loop(self):
        target = os.path.join(EXPORT_DIR, "credits.db")
        try:
            await asyncio.to_thread(snapshot_database, target)
        except Exception as e:
            print(f"DB export failed: {e}")


async def setup(bot):
    await bot.add_cog(Export(bot))
