"""
Attendance-Befehle. Die Daten kommen aus demselben veröffentlichten Google-Sheet-CSV
wie auf der Website (geetslys41st.com), die Werte sind also identisch.

Befehle:
    !att              eigene Attendance der aktuellen Periode
    !attall           eigene Alltime-Attendance (+ Raids Hosted)
    !att <Squad>      alle Mitglieder eines Squads, aktuelle Periode (NCO+)
    !att<Squad>       dasselbe ohne Leerzeichen, z. B. !attRipper
    !attcheck [Einheit]  Attendance-Check am Periodenende (SSGT+, NCO-Kanal)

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

# ---------- !attcheck ----------
ATTCHECK_CHANNEL_ID = 1577784278987833475      # NCO-Kanal
ATTCHECK_TEST_CHANNELS = {"bot-test"}            # zusätzlich erlaubt (Testen)
CHECK_RANKS = {"staff sergeant", "ssgt"} | ALL_SQUAD_RANKS   # wer !attcheck nutzen darf
STAFF_RANKS = OWN_SQUAD_RANKS | ALL_SQUAD_RANKS              # wer als Staff zählt (Hosting-Pflicht)

# Plattform-Rollen (Rollenname, ohne Groß-/Kleinschreibung)
PLATFORM_ROLES = {
    "pc": {"personal computer", "pc"},
    "ps": {"playstation", "ps", "ps4", "ps5"},
    "xbox": {"xbox"},
}
PLATFORM_LABELS = {"pc": "PC", "ps": "PS", "xbox": "Xbox"}

# Anforderungen pro Periode. att = Trooper, staff_att/staff_host = Staff (CPL+)
REQUIREMENTS = {
    "pc":   {"att": 1, "staff_att": 2, "staff_host": 1},
    "ps":   {"att": 2, "staff_att": 2, "staff_host": 2},
    "xbox": {"att": 2, "staff_att": 2, "staff_host": 2},
}
LOA_ROLE = "loa"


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


def normalize_unit(name):
    """'Artemis Platoon' / 'Green Company' / 'Ripper Squad' -> 'artemis' / 'green' / 'ripper'"""
    name = (name or "").lower()
    name = re.sub(r"\b(squad|platoon|company)\b", "", name)
    return re.sub(r"\s+", " ", name).strip()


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

    async def get_rows(self, force=False):
        """CSV laden, für ATTENDANCE_CACHE_MINUTES zwischenspeichern.
        Schlägt der Abruf fehl, wird der letzte Stand weiterverwendet."""
        async with self._lock:
            if not force and self._rows and time.time() - self._loaded_at < ATTENDANCE_CACHE_MINUTES * 60:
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
        if not match or self.bot.get_command("att" + match.group(1)):
            return  # echte Befehle wie !attall / !attcheck nicht abfangen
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

    # ---------- !attcheck ----------

    def rank_set(self, member, row):
        ranks = set()
        if member is not None:
            ranks |= {normalize_rank(r.name) for r in member.roles}
        if row is not None:
            ranks.add(normalize_rank(row["rank"]))
        return ranks

    def ct_member_map(self):
        """CT-Nummer -> Mitglied auf dem Regiment-Server"""
        guild = self.bot.get_guild(REGIMENT_GUILD_ID)
        result = {}
        if guild is None:
            return result
        for m in guild.members:
            for src in (m.nick, m.display_name, m.global_name, m.name):
                ct = extract_ct(src)
                if ct:
                    result.setdefault(ct, m)
                    break
        return result

    @staticmethod
    def find_unit(rows, text):
        """(Ebene, Name wie im Sheet) für Platoon, Company oder Squad"""
        key = normalize_unit(text)
        for level in ("platoon", "company", "squad"):
            for r in rows:
                if is_valid(r[level]) and normalize_unit(r[level]) == key:
                    return level, r[level]
        return None, None

    @staticmethod
    def unit_names(rows):
        names = set()
        for r in rows:
            for level in ("company", "platoon", "squad"):
                if is_valid(r[level]):
                    names.add(r[level])
        return sorted(names)

    @staticmethod
    def platforms_of(member):
        roles = {normalize_rank(r.name) for r in member.roles}
        return [p for p, names in PLATFORM_ROLES.items() if roles & names]

    @staticmethod
    def is_loa(member, row):
        if member is not None and any(normalize_rank(r.name) == LOA_ROLE for r in member.roles):
            return True
        text = f"{row['name']} {row['optional']}".lower()
        return re.search(r"\bloa\b", text) is not None

    def build_check(self, rows, level, unit):
        members_by_ct = self.ct_member_map()
        unit_rows = [r for r in rows if r["ct"] and normalize_unit(r[level]) == normalize_unit(unit)]

        failed_att, failed_host, passed, hosting, loa, no_platform, lost = [], [], [], [], [], [], []
        for r in unit_rows:
            label = f"{r['rank']} {r['name']} {r['ct_raw']}".strip()
            member = members_by_ct.get(r["ct"])
            if member is None:
                lost.append(label)
                continue
            mention = member.mention
            if self.is_loa(member, r):
                loa.append((r["period"], f"{mention} {r['period']} attendance"))
                continue

            staff = bool(self.rank_set(member, r) & STAFF_RANKS)
            platforms = self.platforms_of(member)
            if not platforms:
                no_platform.append((r["period"], f"{mention} {r['period']} attendance" + (f", {r['raids']} hosting" if staff else "")))
                continue
            # mehrere Plattform-Rollen -> strengste Anforderung
            req = max((REQUIREMENTS[p] for p in platforms),
                      key=lambda q: (q["staff_att"] if staff else q["att"], q["staff_host"]))
            platform = "/".join(PLATFORM_LABELS[p] for p in platforms)
            need_att = req["staff_att"] if staff else req["att"]
            tag = f" · {platform}" + (" · staff" if staff else "")

            if r["period"] < need_att:
                failed_att.append((r["period"], f"{mention} {r['period']}/{need_att} attendance{tag}"))
            else:
                passed.append((r["period"], f"{mention} {r['period']} attendance{tag}"))
            if staff:
                need_host = req["staff_host"]
                hosting.append((r["raids"], f"{mention} {r['raids']} hosting"))
                if r["raids"] < need_host:
                    failed_host.append((r["raids"], f"{mention} {r['raids']}/{need_host} hosting{tag}"))

        def section(title, items, reverse=False):
            if not items:
                return []
            items = sorted(items, key=lambda x: x[0], reverse=reverse)
            return ["", f"**{title} ({len(items)}):**"] + [text for _, text in items]

        req_text = " | ".join(
            f"{PLATFORM_LABELS[p]}: {q['att']} att, staff {q['staff_att']} att + {q['staff_host']} hosting"
            for p, q in REQUIREMENTS.items())
        lines = [
            f"**Attendance Check: {unit}**",
            f"-# Current period from the attendance sheet, loaded {time.strftime('%d.%m.%Y %H:%M', time.localtime(self._loaded_at))}",
            f"-# Requirements: {req_text}",
        ]
        lines += section("Not meeting attendance requirements", failed_att)
        lines += section("Staff not meeting hosting requirements", failed_host)
        lines += section("Meeting requirements", passed, reverse=True)
        lines += section("Staff hosting", hosting, reverse=True)
        lines += section("On LOA (not counted)", loa)
        lines += section("No platform role (requirement unknown)", no_platform)
        if lost:
            lines += ["", f"**In the sheet but not on the server ({len(lost)}):**"] + sorted(lost)
        return lines, len(unit_rows)

    @staticmethod
    def chunk_lines(lines, limit=1900):
        chunks, current = [], ""
        for line in lines:
            if len(current) + len(line) + 1 > limit:
                chunks.append(current)
                current = ""
            current += line + "\n"
        if current.strip():
            chunks.append(current)
        return chunks

    @commands.command(name="attcheck")
    async def attcheck(self, ctx, *, unit: str = None):
        """Attendance-Check am Periodenende für Platoon, Company oder Squad (SSGT+)"""
        if ctx.channel.id != ATTCHECK_CHANNEL_ID and getattr(ctx.channel, "name", "") not in ATTCHECK_TEST_CHANNELS:
            await ctx.send(f"This command can only be used in <#{ATTCHECK_CHANNEL_ID}>.")
            return

        rows = await self.get_rows(force=True)
        if not rows:
            await ctx.send("Attendance data is currently unavailable. Please try again later.")
            return

        own_row = self.find_row(rows, ctx.author)
        if not self.rank_set(self.regiment_member(ctx.author), own_row) & CHECK_RANKS:
            await ctx.send("The attendance check is only available from SSGT upwards.")
            return

        if unit:
            level, name = self.find_unit(rows, unit)
        elif own_row and is_valid(own_row["platoon"]):
            level, name = "platoon", own_row["platoon"]
        else:
            level, name = None, None
        if level is None:
            await ctx.send(f"Unknown unit `{unit or ''}`. Usage: `!attcheck <platoon/company/squad>`\n"
                           f"Available: {', '.join(self.unit_names(rows))}")
            return

        lines, count = self.build_check(rows, level, name)
        if count == 0:
            await ctx.send(f"No troopers found for {name}.")
            return

        none = discord.AllowedMentions.none()  # Mentions anzeigen, aber niemanden pingen
        for chunk in self.chunk_lines(lines):
            await ctx.send(chunk, allowed_mentions=none)

        raw = io.BytesIO("\n".join(lines).encode("utf-8"))
        filename = f"attendance-check-{normalize_unit(name).replace(' ', '-') or 'unit'}.txt"
        await ctx.send("Copy-ready version with mentions:", file=discord.File(raw, filename=filename),
                       allowed_mentions=none)


async def setup(bot):
    await bot.add_cog(Attendance(bot))
