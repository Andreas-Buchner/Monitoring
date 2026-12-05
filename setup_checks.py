#!/usr/bin/env python3
"""Creates (or updates) the Healthchecks.io checks and stores their ping URLs in checks.json.

Needs the project's *read-write API key* in ~/monitoring/healthchecks.env as  HC_API_KEY=...  (chmod 600).
Safe to run again: checks are matched by name, nothing is duplicated.
"""

import json
import os
import sys
import urllib.request
from pathlib import Path

from watchdog import ALL_GROUPS, CHECKS_FILE, EXTRA_CHECKS, HERE, ONLINE_KEY

API = "https://healthchecks.io/api/v3/checks/"
# Backups report once a day. "Zuhause online" is the only check whose silence alarms within minutes (10 min grace:
# a short WLAN drop stays quiet, a long one is ONE mail). All other watchdog checks alarm only on an explicit /fail;
# their silence (Pi or internet gone) is covered by "Zuhause online" and the reach checks, so it may last 30 days.
QUIET = {"timeout": 30 * 86400, "grace": 86400}
BACKUPS = {"backup-buchnancials": "Backup Buchnancials", "backup-wagerl": "Backup Wagerl", "backup-secrets": "Backup Secrets"}


def api_key():
    for line in (HERE / "healthchecks.env").read_text().splitlines():
        if line.startswith("HC_API_KEY="):
            return line.split("=", 1)[1].strip()
    sys.exit("HC_API_KEY fehlt in healthchecks.env")


def upsert(key, payload):
    body = json.dumps({**payload, "unique": ["name"], "channels": "*", "tags": "homeboy"}).encode()
    request = urllib.request.Request(API, data=body, headers={"X-Api-Key": key, "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.loads(response.read())["ping_url"]


def main():
    key = api_key()
    urls = {}
    urls[ONLINE_KEY] = upsert(key, {"name": f"Homeboy: {EXTRA_CHECKS[ONLINE_KEY]}", "timeout": 60, "grace": 600,
                                    "desc": "Beide Server melden sich jede Minute. Schweigen sie 10 min: WLAN, Router oder Internet weg."})
    for group, (name, _tests) in ALL_GROUPS.items():
        urls[group] = upsert(key, {"name": f"Homeboy: {name}", **QUIET,
                                   "desc": "Alarm nur bei echtem Fehler (2 Läufe in Folge), mit Grund in der Mail. Netzausfall: siehe Zuhause online."})
    for check in EXTRA_CHECKS:
        if check != ONLINE_KEY:
            urls[check] = upsert(key, {"name": f"Homeboy: {EXTRA_CHECKS[check]}", **QUIET,
                                       "desc": "Der andere Server prüft übers Heimnetz, ob der Watchdog hier läuft. Alarm nach 10 min."})
    for group, name in BACKUPS.items():
        urls[group] = upsert(key, {"name": name, "timeout": 86400, "grace": 14400,
                                   "desc": "Meldet sich nach jedem erfolgreichen Backup (täglich)."})
    CHECKS_FILE.write_text(json.dumps(urls, indent=2))
    os.chmod(CHECKS_FILE, 0o600)
    print("angelegt:", ", ".join(urls))


if __name__ == "__main__":
    main()
