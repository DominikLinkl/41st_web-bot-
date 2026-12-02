"""
Lesen des Attendance-Sheets ("Geetsly's 41st Attendance Sheet"), das als CSV im Web
veröffentlicht ist. Reine Parser-Funktionen, damit sie ohne Discord testbar sind.

Tabs (gid):
    ROSTER      versteckte flache Liste (CT, Rank, Name, Company, Platoon, Squad, ...).
                Achtung: Die Zahlen darin sind die der LETZTEN Periode. Wir nutzen den
                Tab nur für die Squad-Zuordnung.
    CURRENT     "PYTHON REGIMENT"     aktuelle Periode, Blöcke pro Company/Platoon
    LAST        "Python Last Period"  letzte Periode, gleiches Layout
    RAIDS       "Raids Hosted"        Hostings aktuelle Periode (Name, Anzahl)
    RAIDS_LAST  "Raids Hosted Last"   Hostings letzte Periode
"""

import csv
import hashlib
import io
import re

import aiohttp

from config import ATTENDANCE_PUB_URL

GID_ROSTER = "480160795"
GID_CURRENT = "1519900315"
GID_LAST = "1165638842"
GID_RAIDS = "655543365"
GID_RAIDS_LAST = "2109913306"

CT_PATTERN = re.compile(r"[A-Za-z]+-?(\d{4})\b")
PLATFORM_PATTERN = re.compile(r"\((PC(?:\s*EU)?|PS|XBOX)\)", re.IGNORECASE)
IGNORED_VALUES = ("please select", "tbd")


# ---------- kleine Helfer ----------

def extract_ct(text):
    if not text:
        return None
    match = CT_PATTERN.search(text)
    return match.group(1) if match else None


def normalize_unit(name):
    """'Artemis Platoon' / 'GREEN COMPANY (PC)' / 'Ripper Squad' -> 'artemis' / 'green' / 'ripper'"""
    name = re.sub(r"\(.*?\)", "", (name or "").lower())
    name = re.sub(r"\b(squad|platoon|company)\b", "", name)
    return re.sub(r"\s+", " ", name).strip()


def is_valid(value):
    value = (value or "").strip().lower()
    return bool(value) and not any(v in value for v in IGNORED_VALUES)


def to_int(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return 0


def tidy(name):
    """'GREEN COMPANY (PC)' -> 'Green Company'"""
    name = re.sub(r"\(.*?\)", "", name or "")
    return " ".join(w.capitalize() for w in name.split())


def platform_of(header):
    match = PLATFORM_PATTERN.search(header or "")
    if not match:
        return None
    value = match.group(1).upper().replace(" ", "")
    return "pc" if value.startswith("PC") else value.lower()


def csv_grid(text):
    return [[cell.strip() for cell in row] for row in csv.reader(io.StringIO(text))]


def cell(grid, r, c):
    row = grid[r] if 0 <= r < len(grid) else []
    return row[c] if 0 <= c < len(row) else ""


# ---------- Parser ----------

def parse_roster(text):
    """Flache Liste -> {ct: {rank, company, platoon, squad}}. Nur für die Struktur."""
    result = {}
    grid = csv_grid(text)
    for row in grid[1:]:
        row = row + [""] * 12
        ct = extract_ct(row[0])
        if ct:
            result[ct] = {"rank": row[1], "company": row[4], "platoon": row[5], "squad": row[6]}
    return result


def parse_blocks(text):
    """
    Tabs im Layout von "PYTHON REGIMENT" / "Python Last Period":
    Zeile mit "... COMPANY (PC)" Überschriften, Zeile mit "... PLATOON", darunter je
    Platoon die Spalten NAMES | ATTENDANCE PERIOD | TOTAL ATTENDANCE.
    -> {ct: {label, att, total, company, platform, platoon, loa}}
    """
    grid = csv_grid(text)
    company_row = next((i for i, row in enumerate(grid)
                        if any(re.search(r"\bCOMPANY\b", c, re.I) for c in row)), None)
    platoon_row = next((i for i, row in enumerate(grid)
                        if sum(1 for c in row if re.search(r"(PLATOON|RESERVES)\s*$", c, re.I)) >= 2), None)
    if company_row is None or platoon_row is None:
        return {}

    companies = [(c, value) for c, value in enumerate(grid[company_row]) if value]

    result = {}
    for r in range(platoon_row + 1, len(grid)):
        for c, value in enumerate(grid[r]):
            ct = extract_ct(value)
            att = cell(grid, r, c + 1)
            if not ct or not att.isdigit():
                continue
            header = next((name for col, name in reversed(companies) if col <= c), "")
            loa = re.search(r"\(\s*loa\s*\)", value, re.I) is not None
            result[ct] = {
                "label": re.sub(r"\s*\(\s*loa\s*\)", "", value, flags=re.I).strip(),
                "att": int(att),
                "total": to_int(cell(grid, r, c + 2)),
                "company": tidy(header),
                "platform": platform_of(header),
                "platoon": tidy(cell(grid, platoon_row, c)),
                "loa": loa,
            }
    return result


def parse_pairs(text):
    """Tabs im Layout von "Raids Hosted": Name, Anzahl nebeneinander -> {ct: anzahl}"""
    result = {}
    for row in csv_grid(text):
        for c, value in enumerate(row):
            ct = extract_ct(value)
            nxt = row[c + 1] if c + 1 < len(row) else ""
            if ct and nxt.isdigit():
                result[ct] = int(nxt)
    return result


def build_troopers(blocks, raids, roster):
    """Alles zu einer Liste pro Trooper zusammenführen."""
    troopers = {}
    for ct, b in blocks.items():
        info = roster.get(ct, {})
        squad = info.get("squad", "")
        troopers[ct] = {
            "ct": ct,
            "label": b["label"],
            "rank": b["label"].split()[0] if b["label"] else info.get("rank", ""),
            "company": b["company"] or tidy(info.get("company", "")),
            "platoon": b["platoon"] or tidy(info.get("platoon", "")),
            "squad": (squad if squad.lower().endswith("squad") else f"{squad} Squad") if is_valid(squad) else "",
            "platform": b["platform"],
            "att": b["att"],
            "total": b["total"],
            "raids": raids.get(ct, 0),
            "loa": b["loa"],
        }
    return troopers


def fingerprint(blocks):
    """Ändert sich, sobald im Tab andere Zahlen stehen (z. B. nach dem Periodenwechsel)."""
    data = "|".join(f"{ct}:{b['att']}:{b['total']}" for ct, b in sorted(blocks.items()))
    return hashlib.sha1(data.encode()).hexdigest()


# ---------- Abruf ----------

async def fetch_tabs(*gids):
    """Mehrere Tabs laden. Gibt die Texte in derselben Reihenfolge zurück."""
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        texts = []
        for gid in gids:
            async with session.get(f"{ATTENDANCE_PUB_URL}&gid={gid}") as resp:
                resp.raise_for_status()
                texts.append(await resp.text(encoding="utf-8"))
        return texts
