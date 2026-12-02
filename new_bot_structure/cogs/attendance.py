"""
Attendance-Befehle. Die Daten kommen aus demselben veröffentlichten Google-Sheet-CSV
wie auf der Website (geetslys41st.com), die Werte sind also identisch.

Befehle:
    !att              eigene Attendance der aktuellen Periode
    !attall           eigene Alltime-Attendance (+ Raids Hosted)
    !att <Squad>      alle Mitglieder eines Squads, aktuelle Periode (NCO+)
    !att<Squad>       dasselbe ohne Leerzeichen, z. B. !attRipper

Rechte für die Squad-Ansicht:
    CPL bis SSGT      nur Squads, für die man die Squad-Rolle hat (z. B. "Ripper Squad")
    ab SGM            alle Squads
Der Rang wird über die Discord-Rolle ODER die Rang-Spalte im Sheet erkannt.

Zuordnung Discord-Nutzer -> Zeile im Sheet über die 4-stellige CT-Nummer im
Nickname (wie auf der Website). Squad-Rollen werden über den Namen erkannt:
eine Rolle "Ripper" oder "Ripper Squad" gehört zum Squad "Ripper" im Sheet.
"""

import asyncio
import csv
import io
import re
import time

import aiohttp
import discord
from discord.ext import commands

from config import ATTENDANCE_CSV_URL, ATTENDANCE_CACHE_MINUTES

REGIMENT_GUILD_ID = 1138926753931346090

# Rang-Erkennung: Discord-Rollenname ODER Rang-Spalte im Sheet (CPL, SGT, ...).
# Vergleich ohne Groß-/Kleinschreibung und ohne Punkte, immer als ganzer Name,
# "Lance Corporal" / "LCPL" zählen also NICHT als Corporal.
OWN_SQUAD_RANKS = {
    "corporal", "cpl",
    "sergeant", "sgt",
    "staff sergeant", "ssgt",
}
ALL_SQUAD_RANKS = {
    "sergeant major", "sgm",
    "2nd lieutenant", "2lt", "2ndlt",
    "lieutenant", "lt",
    "captain", "cpt", "capt",
    "major", "maj",
    "high command",
    "commander",
    "technical commander",
}

# Platzhalter aus dem Sheet, die keine echten Squads sind
IGNORED_VALUES = ("please select", "tbd")

CT_PATTERN = re.compile(r"[A-Za-z]+-?(\d{4})\b")
SQUAD_SHORTCUT = re.compile(r"^!att([A-Za-z][\w-]*)$", re.IGNORECASE)


def extract_ct(text):
    if not text:
        return None
    match = CT_PATTERN.search(text)
    return match.group(1) if match else None


def normalize_squad(name):
    """'Ripper Squad' / 'ripper' / ' RIPPER ' -> 'ripper'"""
    name = (name or "").lower()
    name = re.sub(r"\bsquad\b", "", name)
    return re.sub(r"\s+", " ", name).strip()


def to_int(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return 0


def normalize_rank(name):
    return re.sub(r"\s+", " ", (name or "").lower().replace(".", "")).strip()


def is_valid(value):
    value = (value or "").strip().lower()
    return bool(value) and not any(v in value for v in IGNORED_VALUES)


def parse_csv(text):
    """Gleiche Spaltenreihenfolge wie parseAttendanceCSV() in der Website."""
    rows = []
    reader = csv.reader(io.StringIO(text))
    next(reader, None)  # Kopfzeile
    for cols in reader:
        cols = [c.strip() for c in cols] + [""] * 12
        if not cols[0]:
            continue
        rows.append({
            "ct_raw": cols[0],
            "rank": cols[1],
            "name": cols[2],
            "regiment": cols[3],
            "company": cols[4],
            "platoon": cols[5],
            "squad": cols[6],
            "squad_position": cols[7],
            "optional": cols[8],
            "period": to_int(cols[9]),
            "total": to_int(cols[10]),
            "raids": to_int(cols[11]),
            "ct": extract_ct(cols[0]),
        })
    return rows


class Attendance(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._rows = []
        self._loaded_at = 0.0
        self._lock = asyncio.Lock()

    # ---------- Daten ----------

    async def get_rows(self):
        """CSV laden, für ATTENDANCE_CACHE_MINUTES zwischenspeichern.
        Schlägt der Abruf fehl, wird der letzte Stand weiterverwendet."""
        async with self._lock:
            if self._rows and time.time() - self._loaded_at < ATTENDANCE_CACHE_MINUTES * 60:
                return self._rows
            try:
                timeout = aiohttp.ClientTimeout(total=20)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.get(ATTENDANCE_CSV_URL) as resp:
                        resp.raise_for_status()
                        text = await resp.text(encoding="utf-8")
                rows = parse_csv(text)
                if rows:
                    self._rows = rows
                    self._loaded_at = time.time()
            except Exception as e:
                print(f"Attendance CSV konnte nicht geladen werden: {e}")
            return self._rows

    def regiment_member(self, user):
        guild = self.bot.get_guild(REGIMENT_GUILD_ID)
        return guild.get_member(user.id) if guild else None

    def find_row(self, rows, member_or_user):
        by_ct = {r["ct"]: r for r in rows if r["ct"]}
        sources = []
        regiment = self.regiment_member(member_or_user)
        for m in (regiment, member_or_user):
            if m is None:
                continue
            sources += [getattr(m, "nick", None), m.display_name, m.global_name, m.name]
        for src in sources:
            ct = extract_ct(src)
            if ct and ct in by_ct:
                return by_ct[ct]
        return None

    @staticmethod
    def squad_names(rows):
        """normalisierter Name -> Name wie im Sheet"""
        names = {}
        for r in rows:
            if is_valid(r["squad"]):
                names.setdefault(normalize_squad(r["squad"]), r["squad"])
        return names

    def access_level(self, member, row):
        """'all', 'own' oder None. Prüft Discord-Rollen und die Rang-Spalte im Sheet."""
        ranks = set()
        if member is not None:
            ranks |= {normalize_rank(r.name) for r in member.roles}
        if row is not None:
            ranks.add(normalize_rank(row["rank"]))
        if ranks & ALL_SQUAD_RANKS:
            return "all"
        if ranks & OWN_SQUAD_RANKS:
            return "own"
        return None

    @staticmethod
    def member_squads(member, known):
        return {normalize_squad(r.name) for r in member.roles} & set(known)

    # ---------- Befehle ----------

    @commands.command(name="att")
    async def att(self, ctx, *, squad: str = None):
        """!att = eigene Periode, !att <Squad> = Squad-Übersicht (NCO+)"""
        if squad:
            await self.send_squad(ctx, squad)
            return

        rows = await self.get_rows()
        if not rows:
            await ctx.send("Attendance data is currently unavailable. Please try again later.")
            return
        row = self.find_row(rows, ctx.author)
        if row is None:
            await ctx.send("I couldn't find you in the attendance sheet. "
                           "Make sure your nickname contains your designation (e.g. CT-1234).")
            return

        embed = discord.Embed(title="Attendance - Current Period", color=discord.Color.green())
        embed.add_field(name="Trooper", value=f"{row['rank']} {row['name']}".strip() or row["ct_raw"], inline=False)
        embed.add_field(name="This Period", value=str(row["period"]))
        embed.add_field(name="Raids Hosted", value=str(row["raids"]))
        if is_valid(row["squad"]):
            embed.add_field(name="Squad", value=row["squad"])
        embed.set_footer(text="Use !attall for your all-time attendance")
        await ctx.send(embed=embed)

    @commands.command(name="attall")
    async def attall(self, ctx):
        """Eigene Alltime-Attendance"""
        rows = await self.get_rows()
        if not rows:
            await ctx.send("Attendance data is currently unavailable. Please try again later.")
            return
        row = self.find_row(rows, ctx.author)
        if row is None:
            await ctx.send("I couldn't find you in the attendance sheet. "
                           "Make sure your nickname contains your designation (e.g. CT-1234).")
            return

        embed = discord.Embed(title="Attendance - All Time", color=discord.Color.dark_green())
        embed.add_field(name="Trooper", value=f"{row['rank']} {row['name']}".strip() or row["ct_raw"], inline=False)
        embed.add_field(name="Total Attendance", value=str(row["total"]))
        embed.add_field(name="This Period", value=str(row["period"]))
        embed.add_field(name="Raids Hosted", value=str(row["raids"]))
        await ctx.send(embed=embed)

    @commands.Cog.listener()
    async def on_message(self, message):
        """!attRipper ohne Leerzeichen -> wie !att Ripper"""
        if message.author.bot or isinstance(message.channel, discord.DMChannel):
            return
        match = SQUAD_SHORTCUT.match(message.content.strip())
        if not match or match.group(1).lower() == "all":
            return
        ctx = await self.bot.get_context(message)
        await self.send_squad(ctx, match.group(1))

    async def send_squad(self, ctx, squad_input):
        rows = await self.get_rows()
        if not rows:
            await ctx.send("Attendance data is currently unavailable. Please try again later.")
            return

        member = self.regiment_member(ctx.author)
        level = self.access_level(member, self.find_row(rows, ctx.author))
        if level is None:
            await ctx.send("Squad attendance is only available from CPL upwards.")
            return

        known = self.squad_names(rows)
        key = normalize_squad(squad_input)
        if key not in known:
            options = ", ".join(sorted(known.values())) or "none"
            await ctx.send(f"Unknown squad `{squad_input}`. Available squads: {options}")
            return

        if level == "own" and key not in self.member_squads(member, known):
            await ctx.send("You can only view the attendance of your own squad(s).")
            return

        members = [r for r in rows if normalize_squad(r["squad"]) == key]
        members.sort(key=lambda r: (-r["period"], -r["total"], r["name"].lower()))

        lines = [f"{'Trooper':<26}{'Period':>7}{'Total':>7}"]
        for r in members:
            label = f"{r['rank']} {r['name']}".strip() or r["ct_raw"]
            lines.append(f"{label[:25]:<26}{r['period']:>7}{r['total']:>7}")

        zero = sum(1 for r in members if r["period"] == 0)
        first = members[0]
        unit = " / ".join(v for v in (first["company"], first["platoon"]) if is_valid(v))

        embed = discord.Embed(
            title=f"{known[key]} - Current Period",
            description="```\n" + "\n".join(lines)[:4000] + "\n```",
            color=discord.Color.blue(),
        )
        embed.set_footer(text=f"{unit + ' · ' if unit else ''}{len(members)} troopers · {zero} without attendance this period")
        await ctx.send(embed=embed)


async def setup(bot):
    await bot.add_cog(Attendance(bot))
