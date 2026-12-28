#!/usr/bin/env python3
"""Homeboy watchdog: checks every app and reports to Healthchecks.io (stdlib only).

Runs every minute on both home servers (homeboy = Pi, homebigboy = ThinkCentre), each with its own groups.
One outage should be one mail, so the checks are split by what they detect:
  - "online" (Zuhause online): heartbeat from both hosts. Only its silence alarms (grace 10 min), so a dead
    WLAN / internet / router is ONE mail instead of one per app.
  - every app / host group: alarms only on an explicit <url>/fail (long timeout, silence never alarms).
    A test failed twice in a row -> /fail with the reasons; once -> quiet (deploy restarts).
  - "reach-<host>": each host checks the other over the LAN (its watchdog wrote state.json in the last
    3 minutes). A dead Pi is reported by the ThinkCentre and vice versa, 10 minutes in a row -> /fail.
Dependencies, so one cause gives one alarm: without internet nothing is pinged and public URLs are not judged
(also not for 5 minutes after it came back, the tunnel reconnects); if every public URL fails at once, that is
reported once in the "homeboy" group (tunnel/proxy), not per app; homebigboy skips its public URL while the Pi
is unreachable or reports the tunnel down.

    watchdog.py              run all groups and ping
    watchdog.py --dry-run    run all groups, print the result, ping nothing
    watchdog.py ping KEY     send a success ping for KEY (used by the backup scripts)
    watchdog.py maintenance on|off KEY   silence a group while it is being worked on (auto-expires after 12 h);
                                         KEY = the host group (homeboy / homebigboy) also silences the other
                                         host's "reach" check, so the Pi can be switched off
"""

import json
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import fan

HERE = Path(__file__).resolve().parent
CHECKS_FILE = HERE / "checks.json"   # group key -> ping URL (written by setup_checks.py, secret)
STATE_FILE = HERE / "state.json"     # consecutive failures per group
FAILS_BEFORE_ALERT = 2
MAINT_DIR = HERE / "maintenance"      # one empty file per group key = "being worked on, do not alarm"
MAINT_MAX_HOURS = 12                  # a forgotten flag must not silence a group for good
SMART_DIR = HERE / "smart"            # per disk: last SMART result and the error counters seen so far
SMART_EVERY = 3600                    # read SMART once an hour; in between the last result counts
# raw counters that only ever grow when the disk gets worse: any rise is one alarm (then the new value is the baseline)
SMART_GROWING = {5: "defekte Sektoren (ersetzt)", 187: "nicht korrigierbare Fehler", 196: "Sektor-Ersetzungen",
                 197: "wackelige Sektoren", 198: "unlesbare Sektoren", 178: "Reserveblöcke verbraucht",
                 181: "Schreibfehler", 182: "Löschfehler"}
USER_AGENT = "homeboy-watchdog/1"
NET_SETTLE = 300          # after the internet was gone: public URLs are not judged for 5 min (tunnel reconnects)
INTERNET_PROBES = [("hc-ping.com", 443), ("1.1.1.1", 443), ("9.9.9.9", 443)]
PEER_STALE = 180          # the other host's state.json older than this = its watchdog is not running
PEER_FAILS = 10           # minutes in a row before "other host not reachable" alarms (a short WLAN drop stays quiet)
GROUP_FAILS = {"inky": 10}   # groups that may be gone a while before it matters (inky: only a display, on WLAN)
HOST = socket.gethostname()
PEERS = {"homeboy": "homebigboy", "homebigboy": "homeboy"}   # who watches whom (ssh alias = hostname)
TUNNEL_HOST, TUNNEL_GROUP = "homeboy", "homeboy"             # cloudflared + proxy for every *.anmibu.com run here

# Test specs: ("unit", name: user unit) ("sysunit", name: system unit) ("http", url, ok) ("public", url, ok: like http, but through the tunnel) ("tcp", port) ("disk", path, max_percent) ("temp", max_celsius)
# ("mem", min_available_percent) ("media", folder: mounted disk answers and is not empty)
# ("smart", /dev/disk/by-id/..., label, max_celsius: SMART health, growing error counters, temperature) For "http", ok is a set of status codes or "<500" (any answer from the app).
GROUPS = {
    "wagerl": ("Wagerl", [
        ("unit", "wagerl"),
        ("http", "http://127.0.0.1:8220/health", {200}),
        ("public", "https://wagerl.anmibu.com/health", {200}),
    ]),
    "buchnancials": ("Buchnancials", [
        ("unit", "buchnancials"),
        ("http", "http://127.0.0.1:8200/health", {200}),
        ("public", "https://buchnancials.anmibu.com/health", {200}),
    ]),
    "games": ("Games", [
        ("unit", "games"),
        ("http", "http://127.0.0.1:8210/", {200}),
        ("public", "https://games.anmibu.com/", {200}),
    ]),
    "mcp": ("MCP-Server", [
        ("unit", "mcp-gateway"), ("unit", "mcp-gateway-site"), ("unit", "epaper-backend"),
        ("unit", "intervals-icu-backend"), ("unit", "system-status-backend"),
        ("http", "http://127.0.0.1:8001/", "<500"),       # gateway: answers 404/401, any answer means alive
        ("tcp", 8000), ("tcp", 8100), ("tcp", 8101),       # intervals.icu, e-paper, system status (no health URL)
        ("public", "https://mcp.anmibu.com/", "<500"),
    ]),
    "jellyfin": ("Jellyfin (Medien)", [
        ("http", "http://127.0.0.1:8096/health", {200}),   # Docker container, no user unit to ask
        ("media", "/mnt/media/Medien/Filme"), ("media", "/mnt/media/Medien/Serien"),
        ("disk", "/mnt/media", 95),
        ("smart", "/dev/disk/by-id/ata-WDC_WD20SPZX-22UA7T0_WD-WXF1EA83DVRS", "Mediendisk", 55),
    ]),
    "access-log": ("Zugriffs-Log (Proxy, Admin-Panel)", [
        ("unit", "access-log-proxy"), ("unit", "access-log-panel"),
        ("http", "http://127.0.0.1:8300/__access-log/health", {200}),
        ("http", "http://127.0.0.1:8310/health", {200}),
    ]),
    "homeboy": ("Homeboy (Pi, Tunnel)", [
        ("unit", "cloudflared"), ("unit", "claude-remote-control"), ("codex",),
        ("disk", "/", 90), ("temp", 80), ("mem", 8),
        ("smart", "/dev/disk/by-id/ata-Dogfish_SSD_256GB_KC20210317268", "System-SSD", 65),
    ]),
    # inky (Pi Zero 2 W, 192.168.8.25) only shows what the e-paper loop here sends it; its API answers 404 on "/".
    "inky": ("inky (E-Paper-Anzeige)", [
        ("sysunit", "homeboy"),                              # the e-paper loop on this Pi (a system unit)
        ("http", "http://192.168.8.25:5000/", "<500"),
    ]),
}
# homebigboy (ThinkCentre M75q, Ubuntu) runs its own copy of this watchdog; the Pi watches that it keeps running.
BIGBOY_GROUPS = {
    "homebigboy": ("Homebigboy (ThinkCentre)", [
        ("unit", "claude-remote-control"), ("codex",),
        ("disk", "/", 90), ("temp", 90), ("mem", 8),
        ("smart", "/dev/disk/by-id/nvme-SAMSUNG_MZVL4512HBLU-00BL7_S67VNF0TB45439", "System-SSD", 75),
    ]),
    # FIZ Alpin 27 (until 2026-12-16 Skiwunder) lives on homebigboy since 2026-11-20; the proxy on homeboy forwards to it over Tailscale.
    "fizalpin": ("FIZ Alpin 27", [
        ("unit", "fizalpin"),
        ("http", "http://100.107.75.124:8240/", {200}),
        ("public", "https://fizalpin.anmibu.com/", {200}),
    ]),
}
ALL_GROUPS = {**GROUPS, **BIGBOY_GROUPS}   # setup_checks.py creates every check, each host only runs its own
if HOST == "homebigboy":
    GROUPS = BIGBOY_GROUPS
# checks without a test group (names for setup_checks.py)
ONLINE_KEY = "online"
EXTRA_CHECKS = {ONLINE_KEY: "Zuhause online (Internet/WLAN)",
                "reach-homeboy": "Pi (homeboy) erreichbar, geprüft vom ThinkCentre",
                "reach-homebigboy": "ThinkCentre (homebigboy) erreichbar, geprüft vom Pi"}


def check_unit(name, scope="--user"):
    r = subprocess.run(["systemctl", scope, "is-active", name], capture_output=True, text=True, timeout=10)
    state = r.stdout.strip() or "unknown"
    return None if state == "active" else f"Dienst {name} ist {state}"


CODEX = Path.home() / ".local/bin/codex"


def codex_status(codex=CODEX):
    """'running' when the Codex app-server daemon (Remote Control for the ChatGPT app) is up."""
    r = subprocess.run([str(codex), "app-server", "daemon", "version"], capture_output=True, text=True, timeout=20)
    try:
        return json.loads(r.stdout.strip().splitlines()[-1]).get("status", "unknown")
    except (ValueError, IndexError, AttributeError):
        return "unknown"


def restart_codex():
    # through the unit, so the daemon gets the unit's PATH (MCP servers like Playwright need node)
    subprocess.run(["systemctl", "--user", "restart", "codex-remote"], capture_output=True, timeout=90)


def check_codex(codex=CODEX, restart=restart_codex):
    """codex-remote.service is a oneshot that starts a forking daemon, so the unit stays 'active' after a crash.
    A stopped daemon is started once more; only when it still is not running that is a failure."""
    if not Path(codex).exists():
        return f"{codex} fehlt"
    status = codex_status(codex)
    if status == "running":
        return None
    restart()
    if codex_status(codex) == "running":
        print(f"Codex-Daemon war {status}, neu gestartet", flush=True)
        return None
    return f"Codex-Daemon (Remote Control) läuft nicht ({status}), Neustart half nicht"


def check_http(url, ok):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            code = response.status
    except urllib.error.HTTPError as exc:
        code = exc.code
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return f"{url} nicht erreichbar ({getattr(exc, 'reason', exc)})"
    good = code < 500 if ok == "<500" else code in ok
    return None if good else f"{url} antwortet mit {code}"


def check_tcp(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5):
            return None
    except OSError as exc:
        return f"Port {port} nimmt keine Verbindung an ({exc})"


def check_disk(path, max_percent):
    usage = shutil.disk_usage(path)
    percent = usage.used * 100 / usage.total
    return None if percent < max_percent else f"Festplatte {path} zu {percent:.0f} % voll"


def cpu_celsius():
    """The Pi has thermal_zone0; AMD PCs (homebigboy) only show the CPU as hwmon "k10temp"."""
    try:
        return int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000
    except (OSError, ValueError):
        pass
    for hwmon in Path("/sys/class/hwmon").glob("hwmon*"):
        try:
            if (hwmon / "name").read_text().strip() == "k10temp":
                return int((hwmon / "temp1_input").read_text()) / 1000
        except (OSError, ValueError):
            continue
    return None


def check_temp(max_celsius):
    celsius = cpu_celsius()
    if celsius is None:
        return None  # no sensor, nothing to judge
    return None if celsius < max_celsius else f"CPU-Temperatur {celsius:.0f} °C"


def check_mem(min_percent):
    values = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, _, rest = line.partition(":")
        values[key] = int(rest.split()[0])
    percent = values["MemAvailable"] * 100 / values["MemTotal"]
    return None if percent >= min_percent else f"Nur noch {percent:.0f} % Arbeitsspeicher frei"


def check_media(path):
    """The external disk is mounted at boot with nofail, so it can simply be missing; a hung USB disk must not hang us."""
    try:
        r = subprocess.run(["ls", "-A", path], capture_output=True, text=True, timeout=8)
    except subprocess.TimeoutExpired:
        return f"{path} antwortet nicht (Platte hängt?)"
    if r.returncode != 0:
        return f"{path} nicht lesbar (Platte nicht eingehängt?)"
    return None if r.stdout.strip() else f"{path} ist leer (Platte nicht eingehängt?)"


def read_smart(device):
    """smartctl's JSON for the disk, or None while a sleeping hard disk is not to be woken up (-n standby)."""
    r = subprocess.run(["sudo", "-n", "smartctl", "-n", "standby", "-H", "-A", "-j", device],
                       capture_output=True, text=True, timeout=60)
    data = json.loads(r.stdout or "{}")
    if r.returncode & 3:  # bit 0/1: smartctl could not run or open the disk; exit 2 with power_mode standby = asleep
        if "standby" in json.dumps(data.get("power_mode", "")).lower() or "STANDBY" in r.stdout:
            return None
        raise RuntimeError(f"smartctl Fehler {r.returncode}")
    return data


def check_smart(device, label, max_celsius, now=None, reader=read_smart):
    """The disk's own health report (SMART). Read once an hour; the last result counts in between."""
    now = time.time() if now is None else now
    SMART_DIR.mkdir(exist_ok=True)
    path = SMART_DIR / (Path(device).name + ".json")
    st = load(path)
    if "checked" in st and now - st["checked"] < SMART_EVERY:
        return st.get("msg")
    try:
        data = reader(device)
    except Exception as exc:
        msg = f"{label}: SMART nicht lesbar ({exc})"
        path.write_text(json.dumps({**st, "checked": now, "msg": msg}))
        return msg
    if data is None:  # asleep: keep the last verdict, look again next minute
        return st.get("msg")
    msgs, baseline = [], st.get("baseline", {})
    if data.get("smart_status", {}).get("passed") is False:
        msgs.append(f"{label}: SMART meldet, dass die Platte ausfällt")
    for a in data.get("ata_smart_attributes", {}).get("table", []):
        raw, key = a.get("raw", {}).get("value", 0), str(a["id"])
        if a.get("thresh", 0) > 0 and a.get("value", 255) <= a["thresh"]:
            msgs.append(f"{label}: {a['name']} unter der Herstellergrenze ({a['value']} <= {a['thresh']})")
        if a["id"] in SMART_GROWING:
            if key in baseline and raw > baseline[key]:
                msgs.append(f"{label}: {SMART_GROWING[a['id']]} gestiegen von {baseline[key]} auf {raw}")
            baseline[key] = raw
    nvme = data.get("nvme_smart_health_information_log")
    if nvme:  # NVMe has no attribute table, only a health log
        if nvme.get("critical_warning", 0):
            msgs.append(f"{label}: NVMe meldet eine kritische Warnung ({nvme['critical_warning']})")
        if nvme.get("percentage_used", 0) >= 90:
            msgs.append(f"{label}: zu {nvme['percentage_used']} % abgenutzt")
        raw = nvme.get("media_errors", 0)
        if "nvme_media" in baseline and raw > baseline["nvme_media"]:
            msgs.append(f"{label}: Medienfehler gestiegen von {baseline['nvme_media']} auf {raw}")
        baseline["nvme_media"] = raw
    celsius = data.get("temperature", {}).get("current")
    if celsius is not None and celsius > max_celsius:
        msgs.append(f"{label}: {celsius} °C warm")
    msg = "; ".join(msgs) or None
    path.write_text(json.dumps({"checked": now, "msg": msg, "baseline": baseline}))
    return msg


CHECKS = {"smart": check_smart, "unit": check_unit, "codex": check_codex, "sysunit": lambda name: check_unit(name, "--system"), "http": check_http, "public": check_http, "tcp": check_tcp, "disk": check_disk, "temp": check_temp, "mem": check_mem, "media": check_media}


def run_test(spec):
    """None when the test passes, otherwise a short German reason."""
    try:
        return CHECKS[spec[0]](*spec[1:])
    except Exception as exc:  # a broken test must show up as a failure, not as silence
        return f"Test {spec[0]} {spec[1:]} ist abgestürzt: {exc}"


def run_group(tests, skip_public=False):
    """-> (failures of local tests, failures of public tests, number of public tests run)."""
    local, public, n_public = [], [], 0
    for t in tests:
        if t[0] == "public":
            if skip_public:
                continue
            n_public += 1
        msg = run_test(t)
        if msg:
            (public if t[0] == "public" else local).append(msg)
    return local, public, n_public


def internet_ok():
    """Any of a few well-known hosts answers on 443. False = WLAN, router or provider is down."""
    for host, port in INTERNET_PROBES:
        try:
            with socket.create_connection((host, port), timeout=5):
                return True
        except OSError:
            continue
    return False


def read_peer(host):
    """-> (the other host's watchdog state, None) or (None, German reason). Over the LAN by ssh."""
    try:
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", host,
                            "stat -c %Y monitoring/state.json && cat monitoring/state.json"],
                           capture_output=True, text=True, timeout=20)
    except subprocess.TimeoutExpired:
        return None, f"{host} antwortet nicht (ssh hängt)"
    if r.returncode != 0:
        why = (r.stderr.strip().splitlines() or ["?"])[-1]
        return None, f"{host} nicht erreichbar ({why})"
    mtime, _, body = r.stdout.partition("\n")
    age = time.time() - int(mtime)
    if age > PEER_STALE:
        return None, f"Watchdog auf {host} läuft seit {age / 60:.0f} min nicht mehr"
    try:
        return json.loads(body), None
    except ValueError:
        return {}, None


def ping(url, body=None):
    """Healthchecks accepts GET and POST pings; retried because the point is to survive a bad moment."""
    data = body.encode()[:9000] if body else None
    for attempt in range(3):
        try:
            request = urllib.request.Request(url, data=data, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=10):
                return True
        except (urllib.error.URLError, OSError):
            pass
    return False


def load(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def decide(failures, previous_fails, needed=FAILS_BEFORE_ALERT):
    """-> (action, consecutive_failures); action is 'ok', 'fail' or 'wait'."""
    if not failures:
        return "ok", 0
    count = previous_fails + 1
    return ("fail" if count >= needed else "wait"), count


def in_maintenance(key, now=None):
    flag = MAINT_DIR / key
    try:
        age = (now or time.time()) - flag.stat().st_mtime
    except OSError:
        return False
    return age < MAINT_MAX_HOURS * 3600


def set_maintenance(key, on):
    """Skip the group (its check only alarms on /fail, so silence is fine). For the host group the other host
    also stops checking that this one is reachable, so the machine may be switched off."""
    if key not in GROUPS:
        print(f"unbekannte Gruppe '{key}'", file=sys.stderr); return 1
    MAINT_DIR.mkdir(exist_ok=True)
    flag = MAINT_DIR / key
    if on:
        flag.touch()
    else:
        flag.unlink(missing_ok=True)
    print(f"{key}: Wartung {'an (laeuft nach %d h von selbst ab)' % MAINT_MAX_HOURS if on else 'beendet'}")
    peer = PEERS.get(HOST)
    if key == HOST and peer:
        remote = f"monitoring/maintenance/reach-{HOST}"
        cmd = f"mkdir -p monitoring/maintenance && touch {remote}" if on else f"rm -f {remote}"
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", peer, cmd],
                           capture_output=True, text=True, timeout=20)
        print(f"{peer}: prueft {HOST} " + ("nicht mehr" if on else "wieder") if r.returncode == 0 else
              f"{peer} nicht erreichbar, dort bitte selbst: python3 ~/monitoring/watchdog.py maintenance {'on' if on else 'off'} reach-{HOST}")
    return 0


def run(dry=False, now=None):
    now = time.time() if now is None else now
    urls, state = load(CHECKS_FILE), load(STATE_FILE)
    names = {**{k: v[0] for k, v in GROUPS.items()}, **EXTRA_CHECKS}

    online = internet_ok()
    if not online:
        state["offline_at"] = now
    if online == bool(state.get("offline_logged")) and not dry:   # log only the change
        print("Internet wieder da" if online else "Kein Internet: nichts wird gemeldet, öffentliche Adressen ruhen", flush=True)
        state["offline_logged"] = not online
    settling = now - float(state.get("offline_at", 0)) < NET_SETTLE   # tunnel and the other host still reconnecting

    peer_host = PEERS.get(HOST)
    reach_key = f"reach-{peer_host}" if peer_host else None
    peer, peer_why = read_peer(peer_host) if peer_host else (None, None)

    # Public URLs go through the tunnel on TUNNEL_HOST: not judged without internet, right after it came back,
    # or (on the other host) while the tunnel host is unreachable or itself reports the tunnel down.
    skip_public = not online or settling
    if HOST != TUNNEL_HOST and peer_host == TUNNEL_HOST and (peer is None or peer.get("tunnel_down")):
        skip_public = True

    active = [key for key in GROUPS if not in_maintenance(key)]
    with ThreadPoolExecutor(max_workers=len(GROUPS)) as pool:
        raw = dict(zip(active, pool.map(lambda key: run_group(GROUPS[key][1], skip_public), active)))
    n_public = sum(r[2] for r in raw.values())
    public_fails = [msg for r in raw.values() for msg in r[1]]
    # every public URL down at once = one cause (tunnel, proxy, Cloudflare): one alarm in the tunnel group, not one per app
    tunnel_down = HOST == TUNNEL_HOST and n_public >= 2 and len(public_fails) == n_public
    results = {key: local + ([] if tunnel_down else public) for key, (local, public, _) in raw.items()}
    if tunnel_down and TUNNEL_GROUP in results:
        results[TUNNEL_GROUP].append(f"Keine App von außen erreichbar (Tunnel, Proxy oder Cloudflare), z. B. {public_fails[0]}")
    state["tunnel_down"] = tunnel_down

    needed = {key: GROUP_FAILS[key] for key in results if key in GROUP_FAILS}
    if reach_key and not in_maintenance(reach_key):
        if online and not settling:
            results[reach_key] = [peer_why] if peer_why else []
            needed[reach_key] = PEER_FAILS
        else:
            state[reach_key] = 0   # cannot report anyway, and the other host is probably just reconnecting too

    for key in list(GROUPS) + ([reach_key] if reach_key else []):
        if key not in results:
            state[key] = 0
            state[f"{key}_logged"] = False
            if dry and key in active + [reach_key]:
                print(f"{names[key]}: ruht (kein Internet / gerade erst wieder da)")
            elif dry:
                print(f"{names[key]}: Wartung, wird uebersprungen")
    pings = [(urls[ONLINE_KEY], None)] if online and urls.get(ONLINE_KEY) else []
    for key, failures in results.items():
        name = names[key]
        action, state[key] = decide(failures, int(state.get(key, 0)), needed.get(key, FAILS_BEFORE_ALERT))
        line = f"{name}: " + ("ok" if not failures else "; ".join(failures))
        if dry:
            print(line, f"[{action}]" if failures else "")
            continue
        if failures and not state.get(f"{key}_logged"):
            print(line, flush=True)  # goes to the journal; only changes are logged
        elif not failures and state.get(f"{key}_logged"):
            print(f"{name}: wieder ok", flush=True)
        state[f"{key}_logged"] = bool(failures)
        url = urls.get(key)
        if not url or not online:
            continue
        if action == "ok":
            pings.append((url, None))
        elif action == "fail":
            pings.append((url + "/fail", line))
    if dry:
        print(f"Internet: {'ja' if online else 'NEIN'}{' (gerade erst wieder da)' if online and settling else ''}; "
              f"öffentliche Adressen {'ruhen' if skip_public else 'geprüft'}")
        return results
    # In parallel: one slow ping (e.g. broken IPv6, ~40 s per ping) must not delay the others
    with ThreadPoolExecutor(max_workers=max(len(pings), 1)) as pool:
        list(pool.map(lambda args: ping(*args), pings))
    STATE_FILE.write_text(json.dumps(state))   # also the "I am alive" sign the other host reads
    return results


def main(argv):
    if argv[:1] == ["ping"] and len(argv) == 2:
        url = load(CHECKS_FILE).get(argv[1])
        if not url:
            print(f"kein Check '{argv[1]}' eingerichtet", file=sys.stderr)
            return 0  # a missing monitor must never break the job that calls us
        return 0 if ping(url) else 1
    if argv[:1] == ["maintenance"] and len(argv) == 3 and argv[1] in ("on", "off"):
        return set_maintenance(argv[2], argv[1] == "on")
    run(dry="--dry-run" in argv)
    if HOST == "homebigboy" and "--dry-run" not in argv:
        try:
            fan.record()   # only a log, never an alarm; after the checks so it cannot delay or break them
        except Exception as exc:
            print(f"Lüfter-Protokoll: {exc!r}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
