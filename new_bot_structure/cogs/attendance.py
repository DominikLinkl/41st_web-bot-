"""
Attendance-Befehle und Inactivity-Strikes.
Daten: "Geetsly's 41st Attendance Sheet" (veröffentlichtes Google Sheet, siehe attendance_sheet.py).
Speicher: Tabellen attendance_* in credits.db (siehe attendance_store.py).

Für alle:
    !att                 eigene Attendance der aktuellen Periode
    !attall              eigene Alltime-Attendance
NCO:
    !att <Squad> / !att<Squad>   Squad-Übersicht aktuelle Periode
                                 CPL bis SSGT: nur eigene Squads (Squad-Rolle), ab SGM: alle
    !attcheck [Einheit]          Auswertung der letzten abgeschlossenen Periode mit Strikes (SSGT+)
    !attcheck [Einheit] current  Zwischenstand der laufenden Periode (SSGT+)
    !strike @user                Strike-Stand anzeigen (SSGT+)
    !strike set @user <0-4>      Strike-Stand setzen, z. B. zum Übernehmen des alten Stands (SGM+)
    !attclose [force]            Periode von Hand abschließen (SGM+). Passiert sonst automatisch.

Periodenende: jeden zweiten Sonntag 10:00 (Europe/Berlin), Referenz 22.11.2026. Der Bot prüft
alle 30 Minuten, ob die Periode vorbei ist UND das Sheet umgestellt wurde (der Tab
"Python Last Period" hat sich geändert), schließt sie dann ab und meldet das im NCO-Kanal.
Wird das Sheet später umgestellt (Log-Rückstand), wartet der Bot einfach so lange.
"""

import asyncio
import io
import re
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands, tasks

import attendance_sheet as sheet
import attendance_store as store
from config import ATTENDANCE_CACHE_MINUTES

REGIMENT_GUILD_ID = 1138926753931346090
NCO_CHANNEL_ID = 1577784278987833475
TEST_CHANNELS = {"bot-test"}

TZ = ZoneInfo("Europe/Berlin")
PERIOD_ANCHOR = datetime(2026, 11, 22, 10, 0)   # ein Periodenende (Ortszeit)
PERIOD_LENGTH = timedelta(days=14)

# Rang-Erkennung: Discord-Rolle ODER Rang im Sheet. Immer der ganze Name,
# "Lance Corporal" / "LCPL" zählen also NICHT als Corporal.
OWN_SQUAD_RANKS = {"corporal", "cpl", "sergeant", "sgt", "staff sergeant", "ssgt"}
ALL_SQUAD_RANKS = {
    "sergeant major", "sgm", "2nd lieutenant", "2lt", "2ndlt", "lieutenant", "lt",
    "captain", "cpt", "capt", "major", "maj", "high command", "commander", "technical commander",
}
CHECK_RANKS = {"staff sergeant", "ssgt"} | ALL_SQUAD_RANKS   # !attcheck, !strike
CLOSE_RANKS = ALL_SQUAD_RANKS                                # !attclose, !strike set
STAFF_RANKS = OWN_SQUAD_RANKS | ALL_SQUAD_RANKS              # Hosting-Pflicht

PLATFORM_LABELS = {"pc": "PC", "ps": "PS", "xbox": "Xbox"}
SQUAD_SHORTCUT = re.compile(r"^!att([A-Za-z][\w-]*)$", re.IGNORECASE)
NO_PING = discord.AllowedMentions.none()


def normalize_rank(name):
    return re.sub(r"\s+", " ", (name or "").lower().replace(".", "")).strip()


def period_end_for(now):
    """Letztes planmäßiges Periodenende <= now (als date)."""
    local = now.astimezone(TZ).replace(tzinfo=None)
    return (PERIOD_ANCHOR + ((local - PERIOD_ANCHOR) // PERIOD_LENGTH) * PERIOD_LENGTH).date()


def fmt_date(iso):
    return datetime.strptime(str(iso), "%Y-%m-%d").strftime("%d.%m.%Y")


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


def requirements_text():
    return " | ".join(f"{PLATFORM_LABELS[p]}: {q['att']} att, staff {q['staff_att']} att + {q['staff_host']} hosting"
                      for p, q in store.REQUIREMENTS.items())


def find_unit(items, text):
    """(Ebene, Name) für Platoon, Company oder Squad. items = Dicts mit company/platoon/squad."""
    key = sheet.normalize_unit(text)
    for level in ("platoon", "company", "squad"):
        for item in items:
            if sheet.is_valid(item.get(level)) and sheet.normalize_unit(item[level]) == key:
                return level, item[level]
    return None, None


def unit_names(items, levels=("company", "platoon", "squad")):
    return sorted({i[l] for i in items for l in levels if sheet.is_valid(i.get(l))})


def in_unit(item, level, name):
    return sheet.normalize_unit(item.get(level)) == sheet.normalize_unit(name)


class Attendance(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._current = {}
        self._loaded_at = 0.0
        self._lock = asyncio.Lock()
        self._close_lock = asyncio.Lock()
        self._waiting_logged = None
        store.init_tables()
        self.auto_close.start()

    def cog_unload(self):
        self.auto_close.cancel()

    # ---------- Daten ----------

    async def current_troopers(self, force=False):
        """Aktuelle Periode: PYTHON REGIMENT + Raids Hosted + Squad aus dem Roster. 5 min Cache."""
        async with self._lock:
            if not force and self._current and time.time() - self._loaded_at < ATTENDANCE_CACHE_MINUTES * 60:
                return self._current
            try:
                roster, blocks, raids = await sheet.fetch_tabs(sheet.GID_ROSTER, sheet.GID_CURRENT, sheet.GID_RAIDS)
                troopers = sheet.build_troopers(sheet.parse_blocks(blocks), sheet.parse_pairs(raids),
                                                sheet.parse_roster(roster))
                if troopers:
                    self._current = troopers
                    self._loaded_at = time.time()
            except Exception as e:
                print(f"Attendance-Sheet konnte nicht geladen werden: {e}")
            return self._current

    async def last_period(self):
        """Letzte Periode: Python Last Period + Raids Hosted Last. -> (troopers, fingerprint)"""
        roster, blocks, raids = await sheet.fetch_tabs(sheet.GID_ROSTER, sheet.GID_LAST, sheet.GID_RAIDS_LAST)
        parsed = sheet.parse_blocks(blocks)
        return sheet.build_troopers(parsed, sheet.parse_pairs(raids), sheet.parse_roster(roster)), sheet.fingerprint(parsed)

    def regiment(self):
        return self.bot.get_guild(REGIMENT_GUILD_ID)

    def regiment_member(self, user):
        guild = self.regiment()
        return guild.get_member(user.id) if guild else None

    def ct_member_map(self):
        guild = self.regiment()
        result = {}
        for m in (guild.members if guild else []):
            for src in (m.nick, m.display_name, m.global_name, m.name):
                ct = sheet.extract_ct(src)
                if ct:
                    result.setdefault(ct, m)
                    break
        return result

    def ct_of(self, user):
        for m in (self.regiment_member(user), user):
            if m is None:
                continue
            for src in (getattr(m, "nick", None), m.display_name, m.global_name, m.name):
                ct = sheet.extract_ct(src)
                if ct:
                    return ct
        return None

    def ranks_of(self, member, trooper=None):
        ranks = {normalize_rank(r.name) for r in member.roles} if member else set()
        if trooper:
            ranks.add(normalize_rank(trooper["rank"]))
        return ranks

    def staff_cts(self, troopers, members_by_ct):
        return {ct for ct, t in troopers.items()
                if self.ranks_of(members_by_ct.get(ct), t) & STAFF_RANKS}

    async def has_rank(self, ctx, allowed):
        troopers = await self.current_troopers()
        trooper = troopers.get(self.ct_of(ctx.author))
        return bool(self.ranks_of(self.regiment_member(ctx.author), trooper) & allowed)

    def in_nco_channel(self, ctx):
        return ctx.channel.id == NCO_CHANNEL_ID or getattr(ctx.channel, "name", "") in TEST_CHANNELS

    @staticmethod
    def mention(discord_id, label):
        return f"<@{discord_id}>" if discord_id else label

    # ---------- Periode abschließen ----------

    async def close_period(self, closed_by, force=False):
        """-> (erfolgreich, Nachricht)"""
        async with self._close_lock:
            now = datetime.now(TZ)
            period_end = period_end_for(now).isoformat()
            periods = store.get_periods()
            latest = periods[-1] if periods else None
            replace = latest is not None and latest["period_end"] == period_end

            if replace and not force:
                return False, (f"The period ending {fmt_date(period_end)} is already closed. "
                               f"Use `!attclose force` to evaluate it again.")
            troopers, fp = await self.last_period()
            if not troopers:
                return False, "Could not read the 'Python Last Period' tab."
            if latest and not replace and latest["fingerprint"] == fp and not force:
                return False, ("The 'Python Last Period' tab has not changed since the last close, "
                               "so the sheet has probably not been rolled over yet. "
                               "Use `!attclose force` if it really is up to date.")

            previous = [p for p in periods if p["period_end"] < period_end]
            prev_results = store.get_results(previous[-1]["period_end"]) if previous else []
            strike_map = store.get_strike_map()
            if replace:  # Stand vor dem ersten Abschluss dieser Periode wiederherstellen
                for r in store.get_results(period_end):
                    strike_map.setdefault(r["ct"], {}).update(strikes=r["strikes_before"], streak=r["streak_before"])
            baseline = not previous

            members = self.ct_member_map()
            results = store.apply_period(period_end, troopers, self.staff_cts(troopers, members),
                                         members, strike_map, prev_results, baseline)
            await asyncio.to_thread(store.save_period, period_end, now.isoformat(timespec="seconds"),
                                    closed_by, fp, baseline, results, replace)
            return True, self.close_summary(period_end, results, baseline)

    @staticmethod
    def close_summary(period_end, results, baseline):
        count = lambda f: sum(1 for r in results if f(r))
        lines = [f"**Attendance period ending {fmt_date(period_end)} closed.**"]
        if baseline:
            lines.append("This is the first recorded period (baseline): results are saved, strikes were not changed. "
                         "Enter the current strikes with `!strike set @user <n>`.")
        lines.append(
            f"{count(lambda r: r['status'] in ('pass', 'fail', 'new'))} evaluated · "
            f"{count(lambda r: r['status'] == 'fail')} not meeting requirements · "
            f"{count(lambda r: r['strikes_after'] > r['strikes_before'])} new strikes · "
            f"{count(lambda r: r['strikes_before'] > 0 and r['strikes_after'] == 0)} redeemed · "
            f"{count(lambda r: r['strikes_after'] >= store.MAX_STRIKES and r['status'] != 'left')} kick recommended · "
            f"{count(lambda r: r['status'] == 'left')} left the server")
        lines.append("Details per unit: `!attcheck <platoon/company/squad>`")
        return "\n".join(lines)

    @tasks.loop(minutes=30)
    async def auto_close(self):
        period_end = period_end_for(datetime.now(TZ)).isoformat()
        if store.get_period(period_end):
            return
        try:
            ok, message = await self.close_period("auto")
        except Exception as e:
            print(f"Automatischer Periodenabschluss fehlgeschlagen: {e}")
            return
        if not ok:
            if self._waiting_logged != period_end:
                print(f"Periodenabschluss {period_end} wartet: {message}")
                self._waiting_logged = period_end
            return
        channel = self.bot.get_channel(NCO_CHANNEL_ID)
        if channel:
            await channel.send(message, allowed_mentions=NO_PING)

    @auto_close.before_loop
    async def before_auto_close(self):
        await self.bot.wait_until_ready()

    # ---------- Ausgabe ----------

    def result_line(self, r):
        if r["att"] is None:
            return f"{self.mention(r['discord_id'], r['label'])} ({r['label']})"
        att = f"{r['att']}/{r['req_att']} att" if r["req_att"] else f"{r['att']} att"
        host = f", {r['raids']}/{r['req_host']} hosting" if r["staff"] and r["req_host"] else ""
        mark = {"pass": " ✓", "fail": " ✗", "loa": " (LOA)", "new": " (new)"}.get(r["status"], "")
        return f"{self.mention(r['discord_id'], r['label'])} {att}{host}{mark}"

    def closed_report(self, period, results, unit):
        def section(title, rows, line=self.result_line):
            return ["", f"**{title} ({len(rows)}):**"] + [line(r) for r in rows] if rows else []

        active = [r for r in results if r["status"] != "left"]
        by_att = lambda rows: sorted(rows, key=lambda r: (r["att"] or 0))
        lines = [f"**Attendance Check: {unit}** (period ending {fmt_date(period['period_end'])})",
                 f"-# Requirements: {requirements_text()}"]
        if period["baseline"]:
            lines.append("-# Baseline period: strikes were not changed by this close.")
        for n in (1, 2, 3):
            lines += section(f"Inactive {n}", by_att([r for r in active if r["strikes_after"] == n]))
        lines += section("Kick recommended (failed again on Inactive 3)",
                         [r for r in active if r["strikes_after"] >= store.MAX_STRIKES])
        lines += section("Left the server", [r for r in results if r["status"] == "left"],
                         line=lambda r: f"{self.mention(r['discord_id'], r['label'])} ({r['label']})")
        lines += section("The Redeemed (no longer on Inactivity Strike)",
                         [r for r in active if r["strikes_before"] > 0 and r["strikes_after"] == 0])
        lines += section("Not meeting requirements", by_att([r for r in active if r["status"] == "fail"]))
        lines += section("Meeting requirements", by_att([r for r in active if r["status"] == "pass"])[::-1])
        lines += section("Staff hosting", sorted([r for r in active if r["staff"] and r["req_host"]],
                                                 key=lambda r: -(r["raids"] or 0)),
                         line=lambda r: f"{self.mention(r['discord_id'], r['label'])} {r['raids']} hosting")
        lines += section("On LOA (not counted)", [r for r in active if r["status"] == "loa"])
        lines += section("New this period (no strike)", [r for r in active if r["status"] == "new"])
        lines += section("In the sheet but not on the server (no strikes)",
                         [r for r in active if not r["on_server"]], line=lambda r: r["label"])
        return lines

    def live_report(self, troopers, members, unit):
        strikes = store.get_strike_map()
        staff = self.staff_cts(troopers, members)
        rows = []
        for ct, t in troopers.items():
            status, req = store.evaluate(t, ct in staff)
            member = members.get(ct)
            rows.append({**t, "status": status, "staff": ct in staff, "discord_id": member.id if member else None,
                         "req_att": req[0] if req else None, "req_host": req[1] if req else None,
                         "on_server": member is not None, "strikes": strikes.get(ct, {}).get("strikes", 0)})

        def line(r):
            text = self.result_line(r)
            return text + (f" · Inactive {r['strikes']}" if r["strikes"] else "")

        def section(title, items, fn=line):
            return ["", f"**{title} ({len(items)}):**"] + [fn(r) for r in items] if items else []

        lines = [f"**Attendance so far: {unit}** (current period, ends {fmt_date(self.next_period_end())})",
                 f"-# Requirements: {requirements_text()}"]
        lines += section("Not meeting requirements yet", sorted([r for r in rows if r["status"] == "fail"], key=lambda r: r["att"]))
        lines += section("Meeting requirements", sorted([r for r in rows if r["status"] == "pass"], key=lambda r: -r["att"]))
        lines += section("Staff hosting", sorted([r for r in rows if r["staff"] and r["req_host"]], key=lambda r: -r["raids"]),
                         fn=lambda r: f"{self.mention(r['discord_id'], r['label'])} {r['raids']} hosting")
        lines += section("On LOA", [r for r in rows if r["status"] == "loa"])
        lines += section("In the sheet but not on the server", [r for r in rows if not r["on_server"]], fn=lambda r: r["label"])
        return lines

    def next_period_end(self):
        return (period_end_for(datetime.now(TZ)) + PERIOD_LENGTH).isoformat()

    async def send_report(self, ctx, lines, unit):
        for chunk in chunk_lines(lines):
            await ctx.send(chunk, allowed_mentions=NO_PING)
        raw = io.BytesIO("\n".join(lines).encode("utf-8"))
        name = sheet.normalize_unit(unit).replace(" ", "-") or "unit"
        await ctx.send("Copy-ready version with mentions:", allowed_mentions=NO_PING,
                       file=discord.File(raw, filename=f"attendance-{name}.txt"))

    # ---------- Befehle für alle ----------

    async def own_trooper(self, ctx):
        troopers = await self.current_troopers()
        if not troopers:
            await ctx.send("Attendance data is currently unavailable. Please try again later.")
            return None
        trooper = troopers.get(self.ct_of(ctx.author))
        if trooper is None:
            await ctx.send("I couldn't find you in the attendance sheet. "
                           "Make sure your nickname contains your designation (e.g. CT-1234).")
        return trooper

    @commands.command(name="att")
    async def att(self, ctx, *, squad: str = None):
        """!att = eigene Periode, !att <Squad> = Squad-Übersicht (NCO)"""
        if squad:
            await self.send_squad(ctx, squad)
            return
        t = await self.own_trooper(ctx)
        if t is None:
            return
        embed = discord.Embed(title="Attendance - Current Period", color=discord.Color.green())
        embed.add_field(name="Trooper", value=t["label"], inline=False)
        embed.add_field(name="This Period", value=str(t["att"]))
        embed.add_field(name="Raids Hosted", value=str(t["raids"]))
        if t["squad"]:
            embed.add_field(name="Squad", value=t["squad"])
        if t["loa"]:
            embed.add_field(name="Status", value="LOA")
        embed.set_footer(text=f"Period ends {fmt_date(self.next_period_end())} · !attall for all-time")
        await ctx.send(embed=embed)

    @commands.command(name="attall")
    async def attall(self, ctx):
        """Eigene Alltime-Attendance"""
        t = await self.own_trooper(ctx)
        if t is None:
            return
        embed = discord.Embed(title="Attendance - All Time", color=discord.Color.dark_green())
        embed.add_field(name="Trooper", value=t["label"], inline=False)
        embed.add_field(name="Total Attendance", value=str(t["total"]))
        embed.add_field(name="This Period", value=str(t["att"]))
        await ctx.send(embed=embed)

    @commands.Cog.listener()
    async def on_message(self, message):
        """!attRipper ohne Leerzeichen -> wie !att Ripper"""
        if message.author.bot or isinstance(message.channel, discord.DMChannel):
            return
        match = SQUAD_SHORTCUT.match(message.content.strip())
        if not match or self.bot.get_command("att" + match.group(1)):
            return  # echte Befehle wie !attall / !attcheck nicht abfangen
        await self.send_squad(await self.bot.get_context(message), match.group(1))

    async def send_squad(self, ctx, squad_input):
        troopers = await self.current_troopers()
        if not troopers:
            await ctx.send("Attendance data is currently unavailable. Please try again later.")
            return
        member = self.regiment_member(ctx.author)
        ranks = self.ranks_of(member, troopers.get(self.ct_of(ctx.author)))
        if not ranks & (OWN_SQUAD_RANKS | ALL_SQUAD_RANKS):
            await ctx.send("Squad attendance is only available from CPL upwards.")
            return

        squads = {sheet.normalize_unit(t["squad"]): t["squad"] for t in troopers.values() if t["squad"]}
        key = sheet.normalize_unit(squad_input)
        if key not in squads:
            await ctx.send(f"Unknown squad `{squad_input}`. Available squads: {', '.join(sorted(squads.values())) or 'none'}")
            return
        own = {sheet.normalize_unit(r.name) for r in member.roles} if member else set()
        if not ranks & ALL_SQUAD_RANKS and key not in own:
            await ctx.send("You can only view the attendance of your own squad(s).")
            return

        rows = sorted((t for t in troopers.values() if sheet.normalize_unit(t["squad"]) == key),
                      key=lambda t: (-t["att"], -t["total"], t["label"].lower()))
        table = [f"{'Trooper':<26}{'Period':>7}{'Total':>7}"]
        for t in rows:
            label = t["label"] + (" (LOA)" if t["loa"] else "")
            table.append(f"{label[:25]:<26}{t['att']:>7}{t['total']:>7}")
        unit = " / ".join(v for v in (rows[0]["company"], rows[0]["platoon"]) if v)
        zero = sum(1 for t in rows if t["att"] == 0 and not t["loa"])
        embed = discord.Embed(title=f"{squads[key]} - Current Period",
                              description="```\n" + "\n".join(table)[:4000] + "\n```", color=discord.Color.blue())
        embed.set_footer(text=f"{unit + ' · ' if unit else ''}{len(rows)} troopers · {zero} without attendance this period")
        await ctx.send(embed=embed)

    # ---------- NCO-Befehle ----------

    @commands.command(name="attcheck")
    async def attcheck(self, ctx, *, args: str = ""):
        """Auswertung der letzten Periode mit Strikes, oder mit 'current' der laufenden Periode (SSGT+)"""
        if not self.in_nco_channel(ctx):
            await ctx.send(f"This command can only be used in <#{NCO_CHANNEL_ID}>.")
            return
        if not await self.has_rank(ctx, CHECK_RANKS):
            await ctx.send("The attendance check is only available from SSGT upwards.")
            return

        words = args.split()
        live = bool(words) and words[-1].lower() in ("current", "live", "now")
        unit_text = " ".join(words[:-1] if live else words)

        if live:
            troopers = await self.current_troopers(force=True)
            items = list(troopers.values())
        else:
            periods = store.get_periods()
            if not periods:
                await ctx.send("No period has been closed yet. It closes automatically after the period ends, "
                               "or manually with `!attclose`. For the running period use `!attcheck <unit> current`.")
                return
            period = periods[-1]
            results = store.get_results(period["period_end"])
            items = results

        if unit_text:
            level, unit = find_unit(items, unit_text)
        else:  # eigenes Platoon
            own = (await self.current_troopers()).get(self.ct_of(ctx.author))
            level, unit = ("platoon", own["platoon"]) if own and own["platoon"] else (None, None)
        if level is None:
            await ctx.send(f"Unknown unit `{unit_text}`. Usage: `!attcheck <platoon/company/squad> [current]`\n"
                           f"Available: {', '.join(unit_names(items))}")
            return

        if live:
            members = self.ct_member_map()
            selected = {ct: t for ct, t in troopers.items() if in_unit(t, level, unit)}
            lines = self.live_report(selected, members, unit)
        else:
            lines = self.closed_report(period, [r for r in results if in_unit(r, level, unit)], unit)
        await self.send_report(ctx, lines, unit)

    @commands.command(name="attclose")
    async def attclose(self, ctx, option: str = ""):
        """Letzte Periode von Hand abschließen (SGM+). 'force' = trotz Warnung / erneut auswerten."""
        if not self.in_nco_channel(ctx):
            await ctx.send(f"This command can only be used in <#{NCO_CHANNEL_ID}>.")
            return
        if not await self.has_rank(ctx, CLOSE_RANKS):
            await ctx.send("Closing a period is only available from SGM upwards.")
            return
        async with ctx.typing():
            ok, message = await self.close_period(str(ctx.author), force=option.lower() == "force")
        await ctx.send(message, allowed_mentions=NO_PING)

    @commands.group(name="strike", invoke_without_command=True)
    async def strike(self, ctx, member: discord.Member = None):
        """Strike-Stand eines Troopers anzeigen (SSGT+)"""
        if not self.in_nco_channel(ctx) or not await self.has_rank(ctx, CHECK_RANKS):
            await ctx.send(f"This command is only available from SSGT upwards in <#{NCO_CHANNEL_ID}>.")
            return
        if member is None:
            await ctx.send("Usage: `!strike @user` or `!strike set @user <0-4>`")
            return
        ct = self.ct_of(member)
        entry = store.get_strike_map().get(ct) if ct else None
        strikes = entry["strikes"] if entry else 0
        text = "Kick recommended" if strikes >= store.MAX_STRIKES else (f"Inactive {strikes}" if strikes else "no strikes")
        streak = f" · {entry['streak']} passed period(s) in a row" if entry and strikes else ""
        await ctx.send(f"{member.mention}: {text}{streak}", allowed_mentions=NO_PING)

    @strike.command(name="set")
    async def strike_set(self, ctx, member: discord.Member, strikes: int):
        """Strike-Stand setzen (SGM+), z. B. um den bisherigen Stand zu übernehmen"""
        if not self.in_nco_channel(ctx) or not await self.has_rank(ctx, CLOSE_RANKS):
            await ctx.send(f"This command is only available from SGM upwards in <#{NCO_CHANNEL_ID}>.")
            return
        if not 0 <= strikes <= store.MAX_STRIKES:
            await ctx.send(f"Strikes must be between 0 and {store.MAX_STRIKES}.")
            return
        ct = self.ct_of(member)
        if ct is None:
            await ctx.send("This member has no designation (e.g. CT-1234) in their nickname.")
            return
        await asyncio.to_thread(store.set_strikes, ct, member.id, strikes,
                                datetime.now(TZ).isoformat(timespec="seconds"))
        await ctx.send(f"{member.mention} is now on {'no strikes' if strikes == 0 else f'Inactive {strikes}'}.",
                       allowed_mentions=NO_PING)


async def setup(bot):
    await bot.add_cog(Attendance(bot))
