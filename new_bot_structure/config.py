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


def get_bot_token() -> str:
    token = os.environ.get("BOT_TOKEN")
    if token:
        return token.strip()
    with open(BASE_DIR / "bot_token.txt", "r") as f:
        return f.read().strip()
