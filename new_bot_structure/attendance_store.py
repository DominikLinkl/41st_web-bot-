"""
Speicher für abgeschlossene Attendance-Perioden und Inactivity-Strikes (Tabellen in credits.db),
plus die Strike-Regeln als reine Funktion.

Regeln:
    Periode nicht geschafft (Attendance, bei Staff auch Hosting)  -> +1 Strike
    PS / Xbox: 1 Periode alles geschafft                         -> -1 Strike
    PC:        2 Perioden in Folge alles geschafft                -> -1 Strike
    LOA: Strikes und Serie bleiben unverändert
    Neu (in der vorigen Periode noch nicht dabei): keine Änderung
    Ohne Plattform (z. B. Reserves): keine Anforderung, keine Änderung
    Im Sheet, aber nicht auf dem Server: keine Änderung
    Strike 4 = Inactive 3 und erneut nicht geschafft -> Kick empfohlen
"""

from database import create_connection, db_lock

MAX_STRIKES = 4
PASSES_FOR_REDUCTION = {"pc": 2, "ps": 1, "xbox": 1}

# Anforderungen pro Periode. att = Trooper, staff_att/staff_host = Staff (CPL+)
REQUIREMENTS = {
    "pc":   {"att": 1, "staff_att": 2, "staff_host": 1},
    "ps":   {"att": 2, "staff_att": 2, "staff_host": 2},
    "xbox": {"att": 2, "staff_att": 2, "staff_host": 2},
}

RESULT_COLUMNS = (
    "period_end", "ct", "discord_id", "label", "company", "platoon", "squad", "platform",
    "staff", "att", "raids", "req_att", "req_host", "status", "on_server",
    "strikes_before", "streak_before", "strikes_after", "streak_after",
)


# ---------- Tabellen ----------

def init_tables():
    with db_lock:
        con = create_connection()
        con.executescript("""
            CREATE TABLE IF NOT EXISTS attendance_periods (
                period_end  TEXT PRIMARY KEY,   -- Datum des Periodenendes (YYYY-MM-DD)
                closed_at   TEXT NOT NULL,
                closed_by   TEXT,
                fingerprint TEXT NOT NULL,      -- Prüfsumme des Last-Period-Tabs
                baseline    INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS attendance_results (
                period_end TEXT NOT NULL, ct TEXT NOT NULL, discord_id INTEGER,
                label TEXT, company TEXT, platoon TEXT, squad TEXT, platform TEXT,
                staff INTEGER, att INTEGER, raids INTEGER, req_att INTEGER, req_host INTEGER,
                status TEXT,                    -- pass, fail, loa, new, exempt, absent, left
                on_server INTEGER,
                strikes_before INTEGER, streak_before INTEGER,
                strikes_after INTEGER, streak_after INTEGER,
                PRIMARY KEY (period_end, ct)
            );
            CREATE TABLE IF NOT EXISTS attendance_strikes (
                ct         TEXT PRIMARY KEY,
                discord_id INTEGER,
                strikes    INTEGER NOT NULL DEFAULT 0,
                streak     INTEGER NOT NULL DEFAULT 0,  -- geschaffte Perioden in Folge
                updated_at TEXT
            );
        """)
        con.commit()
        con.close()


def _rows(sql, params=()):
    with db_lock:
        con = create_connection()
        cur = con.execute(sql, params)
        names = [d[0] for d in cur.description]
        rows = [dict(zip(names, row)) for row in cur.fetchall()]
        con.close()
    return rows


def get_periods():
    return _rows("SELECT * FROM attendance_periods ORDER BY period_end")


def get_period(period_end):
    rows = _rows("SELECT * FROM attendance_periods WHERE period_end = ?", (period_end,))
    return rows[0] if rows else None


def get_results(period_end):
    return _rows("SELECT * FROM attendance_results WHERE period_end = ?", (period_end,))


def get_strike_map():
    return {r["ct"]: r for r in _rows("SELECT * FROM attendance_strikes")}


def set_strikes(ct, discord_id, strikes, now):
    with db_lock:
        con = create_connection()
        con.execute("""
            INSERT INTO attendance_strikes (ct, discord_id, strikes, streak, updated_at)
            VALUES (?, ?, ?, 0, ?)
            ON CONFLICT(ct) DO UPDATE SET discord_id = excluded.discord_id,
                strikes = excluded.strikes, streak = 0, updated_at = excluded.updated_at
        """, (ct, discord_id, strikes, now))
        con.commit()
        con.close()


def save_period(period_end, now, closed_by, fingerprint, baseline, results, replace=False):
    """Periode speichern und Strikes übernehmen, alles in einer Transaktion.
    replace=True: bereits gespeicherte Periode vorher zurückrollen (Strikes wiederherstellen)."""
    with db_lock:
        con = create_connection()
        try:
            if replace:
                old = con.execute(
                    "SELECT ct, strikes_before, streak_before FROM attendance_results WHERE period_end = ?",
                    (period_end,)).fetchall()
                for ct, strikes, streak in old:
                    con.execute("UPDATE attendance_strikes SET strikes = ?, streak = ? WHERE ct = ?",
                                (strikes, streak, ct))
                con.execute("DELETE FROM attendance_results WHERE period_end = ?", (period_end,))
                con.execute("DELETE FROM attendance_periods WHERE period_end = ?", (period_end,))

            con.execute("INSERT INTO attendance_periods VALUES (?, ?, ?, ?, ?)",
                        (period_end, now, closed_by, fingerprint, int(baseline)))
            placeholders = ", ".join("?" for _ in RESULT_COLUMNS)
            con.executemany(f"INSERT INTO attendance_results ({', '.join(RESULT_COLUMNS)}) VALUES ({placeholders})",
                            [tuple(r[c] for c in RESULT_COLUMNS) for r in results])
            for r in results:
                if r["status"] == "left":
                    continue
                con.execute("""
                    INSERT INTO attendance_strikes (ct, discord_id, strikes, streak, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(ct) DO UPDATE SET discord_id = COALESCE(excluded.discord_id, discord_id),
                        strikes = excluded.strikes, streak = excluded.streak, updated_at = excluded.updated_at
                """, (r["ct"], r["discord_id"], r["strikes_after"], r["streak_after"], now))
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()


# ---------- Regeln ----------

def requirement(platform, staff):
    """(benötigte Attendance, benötigtes Hosting) oder None, wenn keine Anforderung gilt."""
    req = REQUIREMENTS.get(platform)
    if req is None:
        return None
    return (req["staff_att"], req["staff_host"]) if staff else (req["att"], 0)


def evaluate(trooper, staff):
    """'pass', 'fail', 'loa' oder 'exempt' für eine Periode (ohne Strikes)."""
    if trooper["loa"]:
        return "loa", None
    req = requirement(trooper["platform"], staff)
    if req is None:
        return "exempt", None
    need_att, need_host = req
    ok = trooper["att"] >= need_att and trooper["raids"] >= need_host
    return ("pass" if ok else "fail"), req


def apply_period(period_end, troopers, staff_cts, members_by_ct, strike_map, prev_results, baseline):
    """
    Wertet eine abgeschlossene Periode aus.
    troopers:       {ct: trooper} aus dem Last-Period-Tab
    staff_cts:      Menge der CTs, die als Staff zählen
    members_by_ct:  {ct: discord.Member} aktuell auf dem Regiment-Server
    strike_map:     {ct: {strikes, streak}} aktueller Stand
    prev_results:   Ergebnisse der vorigen Periode (für "neu" und "left"), leer beim ersten Mal
    baseline:       True beim allerersten Abschluss: nur speichern, Strikes nicht ändern
    -> Liste von Ergebnis-Dicts (RESULT_COLUMNS)
    """
    prev_by_ct = {r["ct"]: r for r in prev_results}
    results = []

    for ct, t in troopers.items():
        member = members_by_ct.get(ct)
        staff = ct in staff_cts
        status, req = evaluate(t, staff)
        current = strike_map.get(ct, {})
        strikes = current.get("strikes", 0)
        streak = current.get("streak", 0)
        new_strikes, new_streak = strikes, streak

        is_new = bool(prev_results) and (ct not in prev_by_ct or prev_by_ct[ct]["status"] == "left")
        if status in ("pass", "fail") and member is None:
            status = "absent"   # steht im Sheet, ist aber nicht auf dem Server: keine Strikes
        elif status in ("pass", "fail") and is_new:
            status = "new"

        if not baseline and status == "fail":
            new_strikes, new_streak = min(strikes + 1, MAX_STRIKES), 0
        elif not baseline and status == "pass":
            if strikes > 0:
                new_streak = streak + 1
                if new_streak >= PASSES_FOR_REDUCTION.get(t["platform"], 1):
                    new_strikes, new_streak = strikes - 1, 0
            else:
                new_streak = 0

        prev_id = prev_by_ct.get(ct, {}).get("discord_id")
        results.append({
            "period_end": period_end, "ct": ct,
            "discord_id": member.id if member else (current.get("discord_id") or prev_id),
            "label": t["label"], "company": t["company"], "platoon": t["platoon"], "squad": t["squad"],
            "platform": t["platform"], "staff": int(staff), "att": t["att"], "raids": t["raids"],
            "req_att": req[0] if req else None, "req_host": req[1] if req else None,
            "status": status, "on_server": int(member is not None),
            "strikes_before": strikes, "streak_before": streak,
            "strikes_after": new_strikes, "streak_after": new_streak,
        })

    # War letztes Mal auf dem Server und ist es jetzt nicht mehr -> left/kicked
    for ct, prev in prev_by_ct.items():
        if prev["status"] == "left" or not prev["on_server"] or ct in members_by_ct:
            continue
        existing = next((r for r in results if r["ct"] == ct), None)
        if existing:
            existing["status"] = "left"
            continue
        current = strike_map.get(ct, {})
        results.append({
            **{c: prev.get(c) for c in RESULT_COLUMNS},
            "period_end": period_end, "status": "left", "on_server": 0, "att": None, "raids": None,
            "strikes_before": current.get("strikes", 0), "streak_before": current.get("streak", 0),
            "strikes_after": current.get("strikes", 0), "streak_after": current.get("streak", 0),
        })
    return results
