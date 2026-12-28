# Homeboy monitoring

Alarm when an app on homeboy stops working, when the Pi itself dies, or when the home internet is gone.

How it works: `watchdog.py` runs every minute (`watchdog.timer`) on both servers (homeboy = Pi, homebigboy =
ThinkCentre, groups picked by hostname), tests each app (service running, local health URL, public URL through
the Cloudflare tunnel) plus disk, temperature and memory, and reports to [Healthchecks.io](https://healthchecks.io).

**One cause = one mail** (since 2026-12-05; before, a WLAN drop sent ~22 mails, one down + one up per check):

| Check | Alarms when | Mail |
|---|---|---|
| Zuhause online (Internet/WLAN) | both servers silent for 10 min (heartbeat, grace 10 min) | WLAN, router or internet gone; short drops stay quiet |
| every app / host group | a test fails 2 runs in a row -> `/fail` with the reasons | silence never alarms (timeout 30 days) |
| Pi erreichbar / ThinkCentre erreichbar | the *other* server cannot read this one's `state.json` over the LAN (ssh) or it is older than 3 min, 10 runs in a row | dead or hung server, or its watchdog stopped |

Dependencies: without internet nothing is pinged and public URLs are not judged (also not for 5 min after the
internet is back: the tunnel reconnects). If **every** public URL fails at once, that is one alarm in the Homeboy
group ("Tunnel, Proxy oder Cloudflare") instead of one per app. homebigboy skips its public URL (FIZ Alpin 27 goes
through the Pi's tunnel) while the Pi is unreachable or reports its tunnel down.

| Check            | Covers                                                                    |
|------------------|---------------------------------------------------------------------------|
| Wagerl           | service, `127.0.0.1:8220/health`, `https://wagerl.anmibu.com/health`      |
| Buchnancials     | service, `127.0.0.1:8200/health`, `https://buchnancials.anmibu.com/health`|
| Games            | service, `127.0.0.1:8210`, `https://games.anmibu.com`                     |
| Jellyfin         | `127.0.0.1:8096/health` (Docker container), media disk mounted and readable (`/mnt/media/Medien/Filme`, `/Serien`), disk < 95 %, SMART of the media disk (healthy, no growing error counters, < 55 °C) |
| MCP-Server       | gateway, site, e-paper, intervals.icu, system status (services + ports), `https://mcp.anmibu.com` |
| Homeboy          | cloudflared, claude-remote-control, Codex daemon, disk < 90 %, CPU < 80 °C, RAM, SMART of the system SSD (< 65 °C) |
| Homebigboy       | runs on the ThinkCentre itself (own copy of this repo, `GROUPS` picked by hostname): claude-remote-control, Codex daemon, disk < 90 %, CPU < 90 °C (k10temp), RAM, NVMe SMART (< 75 °C) |
| inky             | the e-paper loop on the Pi (system unit `homeboy`) and inky's API `http://192.168.8.25:5000/`; alarms only after 10 min (only a display, on WLAN) |
| FIZ Alpin 27        | on homebigboy: service, `100.107.75.124:8240`, `https://fizalpin.anmibu.com` |
| Backup *         | the backup scripts (Buchnancials, Wagerl, encrypted secrets bundle) ping after every successful run (daily, 4 h grace) |

Codex daemon (Remote Control for the ChatGPT app): `codex-remote.service` is a oneshot that starts a forking
daemon, so the test asks `codex app-server daemon version`; a stopped daemon is restarted once through the unit
(logged), only when that does not help it counts as a failure.

Fan (`fan.py`, homebigboy only, **log only, no alarm**, own service `fan-log.service`, not part of the watchdog): on
2026-12-28 the fan ran flat out without load and calmed down by itself, cause unknown. Measured every 5 seconds;
`fan/YYYY-MM.csv` gets one line per minute (speed, duty, temperatures, CPU use and clock, busiest programs, highest
values; 12 months). When the fan goes flat out, still is after 15 min, and calms down, a snapshot lands in
`fan/events/` (last 10 minutes in 5-second steps, sensors, chip registers, programs, system log).
`python3 fan.py` shows the last 24 hours. Linux has no driver for the chip (ITE IT8638), so its registers are read
directly through `sudo`; nothing is changed. Unit: `fan-log.service` in this repo, linked into `~/.config/systemd/user/`.

A test that fails once is ignored (a restart during a deploy); the second failure in a row sends
`<ping-url>/fail` with the reasons, which shows up in the alert. App alerts arrive ~2 minutes after a failure,
"Zuhause online" ~11-12 minutes after the network is gone.

## Setup (once)
1. Sign up at healthchecks.io (free: 20 checks), create a project, copy its **API key (read-write)** from
   Project Settings, and put it into `~/monitoring/healthchecks.env` as `HC_API_KEY=...` (`chmod 600`).
2. `cd ~/monitoring && python3 setup_checks.py` creates/updates the checks (timeouts too) and writes the ping URLs
   to `checks.json` (on the Pi). homebigboy has no API key: its `checks.json` holds only its own keys
   (`homebigboy`, `fizalpin`, `online`, `reach-homeboy`), copied from the Pi's.
3. In Healthchecks, open Integrations and add where the alerts go (email is on by default; Telegram,
   ntfy or Pushover give a push on the phone).

## Operate
    python3 watchdog.py --dry-run          # run all tests now, ping nothing
    python3 watchdog.py maintenance on homeboy   # Pi is being worked on / switched off (also silences the
                                                 # ThinkCentre's "Pi erreichbar" check); `off` ends it, 12 h max
    systemctl --user status watchdog.timer
    journalctl --user -u watchdog          # only state changes are logged
    python3 -m unittest discover -s tests

Add an app: add a group to `GROUPS` in `watchdog.py` and a line in `setup_checks.py` if it needs its own check,
then run `setup_checks.py` again (matched by name, no duplicates).
Backup scripts call `python3 ~/monitoring/watchdog.py ping backup-<name>`; without a check that is a no-op.

## SMART (disk health)
`smartctl` (package smartmontools) via `sudo -n`, once an hour per disk (`smart/<disk>.json` keeps the last result
and the error counters). Alarm when SMART says the disk fails, a value drops below the maker's threshold, a
counter of bad sectors / write / erase errors grows (one alarm per rise), or the disk is too warm. A sleeping
media disk is not woken up (`-n standby`).
