#!/usr/bin/env python3
"""Fan of homebigboy (ThinkCentre M75q Gen 2): read it, log it every minute, judge it.

Linux has no driver for the machine's sensor chip (ITE IT8638), so the registers are read directly. They follow
the other ITE chips (checked 2026-12-28: tachometer and duty changed together, 5900 rpm at 100 %, 2030 rpm at 43 %).
Nothing is ever changed: the only writes go to the chip's index port, which selects the register to read.

    fan.py           now and the last 24 hours, hour by hour (from the log)
    fan.py --raw     read the chip once (needs root), JSON; this is what the watchdog calls through sudo

Log: fan/YYYY-MM.csv, one line per watchdog run, kept for 12 months.
"""

import csv
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
FAN_DIR = HERE / "fan"
STATE = FAN_DIR / "state.json"
FIELDS = ["time", "rpm", "duty", "cpu_c", "nvme_c", "cpu_busy", "load1", "top"]
KEEP_MONTHS = 12
MODEL = "11JN000KGE"             # the port below is only known for this machine
BASE = 0xA20                     # hardware monitor of the chip; index port +5, data port +6
VENDOR_REG, VENDOR_ITE = 0x58, 0x90
TACH_LOW, TACH_HIGH, DUTY = 0x0D, 0x18, 0x63

FULL_DUTY = 90                   # % from here on "flat out"
IDLE_CELSIUS, IDLE_BUSY = 55, 30 # below both = there is no reason for a loud fan
FULL_MINUTES = 15                # flat out without load this long = alarm (cooling down after a load is normal)
STOPPED_CELSIUS = 60             # a standing fan only matters when the CPU is warm
UNREADABLE_MINUTES = 15
GAP = 300                        # no measurement for longer than this: a running episode starts again


def read_chip():
    """Read the registers (root). Twice, because the BIOS uses the same index port and may get in between."""
    if Path("/sys/class/dmi/id/product_name").read_text().strip() != MODEL:
        raise RuntimeError("anderer Rechner")
    fd = os.open("/dev/port", os.O_RDWR)
    try:
        def reg(number):
            os.pwrite(fd, bytes([number]), BASE + 5)
            return os.pread(fd, 1, BASE + 6)[0]
        if reg(VENDOR_REG) != VENDOR_ITE:
            raise RuntimeError("Lüfterchip antwortet nicht")
        previous = None
        for _ in range(10):
            values = (reg(TACH_HIGH) << 8 | reg(TACH_LOW), reg(DUTY))
            if previous and abs(values[0] - previous[0]) <= max(3, previous[0] // 20) and values[1] == previous[1]:
                return {"rpm": rpm(values[0]), "duty": round(values[1] * 100 / 255)}
            previous = values
            time.sleep(0.02)
        raise RuntimeError("Lüfterwerte schwanken")
    finally:
        os.close(fd)


def rpm(count):
    return 0 if count in (0, 0xFFFF) else 675000 // count


def read_fan():
    r = subprocess.run(["sudo", "-n", sys.executable, "-I", str(HERE / "fan.py"), "--raw"],
                       capture_output=True, text=True, timeout=15)
    if r.returncode:
        raise RuntimeError((r.stderr.strip().splitlines() or ["?"])[-1])
    return json.loads(r.stdout)


def hwmon(name):
    for folder in Path("/sys/class/hwmon").glob("hwmon*"):
        try:
            if (folder / "name").read_text().strip() == name:
                return int((folder / "temp1_input").read_text()) / 1000
        except (OSError, ValueError):
            continue
    return None


def read_system():
    """Temperatures, CPU use over one second and the busiest programs in it."""
    out = subprocess.run(["top", "-b", "-n2", "-d1", "-w200"], capture_output=True, text=True, timeout=15,
                         env={**os.environ, "LC_ALL": "C"}).stdout
    busy, programs = parse_top(out, os.cpu_count() or 1)
    return {"cpu_c": hwmon("k10temp"), "nvme_c": hwmon("nvme"), "cpu_busy": busy,
            "load1": round(os.getloadavg()[0], 2), "top": programs}


def parse_top(out, cpus):
    """-> (CPU use of the whole machine in %, 'name 95%, ...') from the second screen of `top -b -n2`."""
    lines = out[out.rindex("top - "):].splitlines()
    start = next(i for i, line in enumerate(lines) if line.split()[:1] == ["PID"])
    programs = []
    for line in lines[start + 1:]:
        cols = line.split(None, 11)
        if len(cols) == 12 and cols[11].strip() != "top":
            programs.append((float(cols[8]), cols[11].strip()))
    cpu_line = next(line for line in lines if line.startswith("%Cpu"))
    idle = float(next(part for part in cpu_line.split(":")[1].split(",") if part.strip().endswith("id")).split()[0])
    top = sorted(programs, reverse=True)[:3]
    return round(100 - idle), ", ".join(f"{name} {use / cpus:.0f}%" for use, name in top if use / cpus >= 1)


def write_log(row, now):
    path = FAN_DIR / time.strftime("%Y-%m.csv", time.localtime(now))
    new = not path.exists()
    with path.open("a", newline="") as f:
        out = csv.DictWriter(f, FIELDS)
        if new:
            out.writeheader()
        out.writerow(row)
    if new:
        for old in sorted(FAN_DIR.glob("????-??.csv"))[:-KEEP_MONTHS]:
            old.unlink()


def lasting(state, key, active, now):
    """Minutes the condition has been true without a break."""
    if not active:
        state.pop(key, None)
        return 0
    return (now - state.setdefault(key, now)) / 60


def check(now=None, fan=read_fan, system=read_system):
    """One measurement for the log -> None or the German reason for an alarm."""
    now = time.time() if now is None else now
    FAN_DIR.mkdir(exist_ok=True)
    try:
        state = json.loads(STATE.read_text())
    except (OSError, ValueError):
        state = {}
    if now - state.get("last", now) > GAP:
        state = {}
    state["last"] = now
    values, error = {"rpm": None, "duty": None}, None
    try:
        values = fan()
    except Exception as exc:
        error = exc
    values = {**values, **system()}
    write_log({"time": time.strftime("%Y-%m-%d %H:%M", time.localtime(now)), **values}, now)

    cpu = values["cpu_c"] or 0
    msg = None
    unreadable = lasting(state, "unreadable", error is not None, now)
    if error is not None:
        if unreadable >= UNREADABLE_MINUTES:
            msg = f"Lüfter nicht lesbar ({error})"
    else:
        idle = cpu < IDLE_CELSIUS and values["cpu_busy"] < IDLE_BUSY
        full = lasting(state, "full", values["duty"] >= FULL_DUTY and idle, now)
        if full >= FULL_MINUTES:
            msg = (f"Lüfter läuft seit {full:.0f} min ohne Last auf Anschlag ({values['rpm']} U/min, "
                   f"CPU {cpu:.0f} °C, {values['cpu_busy']} % ausgelastet)")
        elif values["rpm"] == 0 and cpu >= STOPPED_CELSIUS:
            msg = f"Lüfter steht, CPU {cpu:.0f} °C"
    STATE.write_text(json.dumps(state))
    return msg


def show(hours=24):
    rows = []
    for path in sorted(FAN_DIR.glob("????-??.csv"))[-2:]:
        with path.open(newline="") as f:
            rows += csv.DictReader(f)
    since = time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() - hours * 3600))
    rows = [r for r in rows if r["time"] >= since and r["rpm"]]
    if not rows:
        print("Noch keine Messwerte"); return
    last = rows[-1]
    print(f"{last['time']}: {last['rpm']} U/min ({last['duty']} %), CPU {float(last['cpu_c'] or 0):.0f} °C, "
          f"{last['cpu_busy']} % ausgelastet\n")
    print("Stunde            U/min min  mittel  max   CPU °C max  Auslastung  auf Anschlag")
    by_hour = {}
    for r in rows:
        by_hour.setdefault(r["time"][:13], []).append(r)
    for hour, part in by_hour.items():
        speeds = [int(r["rpm"]) for r in part]
        print(f"{hour} Uhr {min(speeds):>10} {sum(speeds) // len(speeds):>7} {max(speeds):>5}"
              f" {max(float(r['cpu_c'] or 0) for r in part):>11.0f}"
              f" {sum(int(r['cpu_busy']) for r in part) / len(part):>9.0f} %"
              f" {sum(int(r['duty']) >= FULL_DUTY for r in part):>8} min")


if __name__ == "__main__":
    if "--raw" in sys.argv:
        print(json.dumps(read_chip()))
    else:
        show()
