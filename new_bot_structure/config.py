"""
Zentrale Konfiguration (Pfade, Token, Server-Optionen).

Alles ist per Umgebungsvariable überschreibbar. Ohne Variablen verhält sich der Bot
wie bisher auf dem Raspberry Pi: Datenbank und Token liegen im Code-Ordner.

| Variable                  | Standard                         | Zweck                                         |
|---------------------------|----------------------------------|-----------------------------------------------|
| BOT_TOKEN                 | Inhalt von bot_token.txt         | Discord-Bot-Token                             |
| DATA_DIR                  | Code-Ordner                      | Ort von credits.db, Backups, CT-Nummern       |
| EXPORT_DIR                | (leer = aus)                     | Kopie der DB für die Website (alle N Minuten) |
| EXPORT_INTERVAL_MINUTES   | 5                                | Intervall für EXPORT_DIR                      |
| BACKUP_KEEP_DAYS          | 30                               | Wie viele Tages-Backups behalten werden       |
| RESTART_SCRIPT            | (leer)                           | Skript für !kill (Pi); leer = Docker startet  |
| DISABLE_GIT_PUSH          | (leer)                           | "1" = !git_push abschalten (Server)           |
| ATTENDANCE_PUB_URL        | veröffentlichtes Attendance-Sheet| Basis-URL (CSV), Tabs per &gid=...            |
| ATTENDANCE_CACHE_MINUTES  | 5                                | Wie lange das Sheet zwischengespeichert wird  |
"""

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR") or BASE_DIR)

DB_PATH = str(DATA_DIR / "credits.db")
BACKUP_DIR = DATA_DIR / "backups"
BACKUP_KEEP_DAYS = int(os.environ.get("BACKUP_KEEP_DAYS", "30"))
CT_NUMBERS_PATH = DATA_DIR / "41st CT Numbers.txt"
MEDALS_PATH = BASE_DIR / "Regiment medals python.txt"

EXPORT_DIR = os.environ.get("EXPORT_DIR") or None
EXPORT_INTERVAL_MINUTES = float(os.environ.get("EXPORT_INTERVAL_MINUTES", "5"))

RESTART_SCRIPT = os.environ.get("RESTART_SCRIPT") or None
GIT_PUSH_DISABLED = os.environ.get("DISABLE_GIT_PUSH", "").lower() in ("1", "true", "yes")

# "Geetsly's 41st Attendance Sheet", im Web veröffentlicht. Tabs werden mit &gid=<id>
# angehängt (IDs in attendance_sheet.py).
ATTENDANCE_PUB_URL = os.environ.get("ATTENDANCE_PUB_URL") or (
    "https://docs.google.com/spreadsheets/d/e/2PACX-1vQPqaGJ-IiXcNI47Hs-q7bodMNUUAs4iqus-KXRNVK6PcQKBC00dJQtN_nQ53hn0vWqJ1Rbn6Ie-Bv0"
    "/pub?single=true&output=csv"
)
ATTENDANCE_CACHE_MINUTES = float(os.environ.get("ATTENDANCE_CACHE_MINUTES", "5"))


def get_bot_token() -> str:
    token = os.environ.get("BOT_TOKEN")
    if token:
        return token.strip()
    with open(BASE_DIR / "bot_token.txt", "r") as f:
        return f.read().strip()
