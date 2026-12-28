#!/usr/bin/env python3
"""Fan of homebigboy (ThinkCentre M75q Gen 2): log everything that could explain why it sometimes runs flat out.

Only a log, it never alarms (Andreas, 2026-12-28).

Linux has no driver for the machine's sensor chip (ITE IT8638), so the registers are read directly. They follow
the other ITE chips (checked 2026-12-28: tachometer and duty changed together, 5900 rpm at 100 %, 2030 rpm at 43 %).
Nothing is ever changed: the only writes go to the chip's index port, which selects the register to read.

    fan.py           now and the last 24 hours, hour by hour (from the log)
    fan.py --watch   measure every 5 seconds and keep the log (fan-log.service)
    fan.py --raw [--dump]   read the chip once (needs root), JSON
    fan.py --stream  read it every 5 seconds (needs root); --watch starts this once through sudo

Log: fan/YYYY-MM.csv, one line per minute with the last value and the highest of the minute, kept for 12 months.
Snapshots: fan/events/<time>-<laut|anhaltend|leise>.txt when the fan goes flat out, still is after 15 minutes, and
calms down: the 5-second values of the last 10 minutes, all sensors, chip registers, programs and the system log.
(Once a minute was too coarse: on 2026-12-28 at 14:36 it missed a whole minute at 100 % during a build.)
"""

import csv
import json
import os
import subprocess
import sys
import time
from collections import deque
from pathlib import Path

HERE = Path(__file__).resolve().parent
FAN_DIR = HERE / "fan"
FIELDS = ["time", "rpm", "rpm_max", "duty", "duty_max", "cpu_c", "cpu_max", "nvme_c", "gpu_c", "chip1_c", "chip2_c",
          "chip3_c", "cpu_busy", "cpu_mhz", "load1", "top"]
EVENTS = FAN_DIR / "events"
KEEP_EVENTS = 300
KEEP_MONTHS = 12
MODEL = "11JN000KGE"             # the port below is only known for this machine
BASE = 0xA20                     # hardware monitor of the chip; index port +5, data port +6
VENDOR_REG, VENDOR_ITE = 0x58, 0x90
TACH_LOW, TACH_HIGH, DUTY = 0x0D, 0x18, 0x63
CHIP_TEMPS = (0x29, 0x2A, 0x2B)  # the chip's own three sensors; the BIOS may steer by one of them
CLEAR_ON_READ = (1, 2, 3)        # interrupt status: reading resets it, so it is left out of the snapshot

FULL_DUTY = 90                   # % from here on "flat out"
FULL_MINUTES = 15                # still flat out after this long: one more snapshot
EVERY = 5                        # seconds between two measurements
HISTORY = 600                    # seconds of single measurements in a snapshot


def read_chip(dump=False):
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
                result = {"rpm": rpm(values[0]), "duty": round(values[1] * 100 / 255)}
                result.update({f"chip{i}_c": reg(number) for i, number in enumerate(CHIP_TEMPS, 1)})
                if dump:
                    result["registers"] = {f"{n:02x}": f"{reg(n):02x}" for n in range(0xC0) if n not in CLEAR_ON_READ}
                return result
            previous = values
            time.sleep(0.02)
        raise RuntimeError("Lüfterwerte schwanken")
    finally:
        os.close(fd)


def rpm(count):
    return 0 if count in (0, 0xFFFF) else 675000 // count


def stream():
    """Root side of --watch: one JSON line every 5 seconds, until nobody reads them any more."""
    while True:
        try:
            values = read_chip()
        except Exception as exc:
            values = {"error": str(exc)}
        print(json.dumps({"at": time.time(), "cpu_c": hwmon("k10temp"), **values}), flush=True)
        time.sleep(EVERY)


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
    return {"nvme_c": hwmon("nvme"), "gpu_c": hwmon("amdgpu"),
            "cpu_busy": busy, "cpu_mhz": cpu_mhz(),
            "load1": round(os.getloadavg()[0], 2), "top": programs}


def cpu_mhz():
    """Average clock of all cores."""
    clocks = [int(p.read_text()) for p in Path("/sys/devices/system/cpu").glob("cpu[0-9]*/cpufreq/scaling_cur_freq")]
    return round(sum(clocks) / len(clocks) / 1000) if clocks else None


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


def output(*command):
    try:
        r = subprocess.run(command, capture_output=True, text=True, timeout=20, env={**os.environ, "LC_ALL": "C"})
        return (r.stdout + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"({exc})"


def snapshot(kind, now, row, history=()):
    """Everything that could explain a change of the fan, as one text file."""
    EVENTS.mkdir(parents=True, exist_ok=True)
    journal = output("sudo", "-n", "journalctl", "--since", "-15 min", "--no-pager", "-o", "short-iso")
    # our own reading of the chip and AppArmor's repeated lines would bury the rest
    journal = [line for line in journal.splitlines() if "fan.py" not in line and "pam_unix(sudo" not in line
               and 'apparmor="DENIED"' not in line][-1500:]
    parts = {
        "Messung": "\n".join(f"{k}: {v}" for k, v in row.items()),
        "Letzte 10 Minuten": "\n".join(
            f"{time.strftime('%H:%M:%S', time.localtime(h['at']))}  {h['rpm']:>5} U/min {h['duty']:>4} %  CPU {h['cpu_c']} °C"
            f"  Chip {h.get('chip1_c')} / {h.get('chip2_c')} / {h.get('chip3_c')} °C" for h in history),
        "Chip-Register": output("sudo", "-n", sys.executable, "-I", str(HERE / "fan.py"), "--raw", "--dump"),
        "Sensoren": output("sensors"),
        "Laufzeit": output("uptime"),
        "Programme": output("ps", "-eo", "pid,etime,time,pcpu,pmem,args", "--sort=-pcpu", "--cols", "160"),
        "Container": output("docker", "ps"),
        "Systemlog der letzten 15 min": "\n".join(journal),
    }
    name = time.strftime("%Y-%m-%d_%H%M", time.localtime(now)) + f"-{kind}.txt"
    (EVENTS / name).write_text("\n\n".join(f"===== {title}\n{text}" for title, text in parts.items()) + "\n")
    for old in sorted(EVENTS.glob("*.txt"))[:-KEEP_EVENTS]:
        old.unlink()


class Recorder:
    """Takes the single measurements: one log line per minute, a snapshot when the fan goes flat out, stays or calms."""

    def __init__(self, system=read_system, snap=snapshot):
        self.system, self.snap = system, snap
        self.minute, self.samples = None, []
        self.history = deque(maxlen=HISTORY // EVERY)
        self.full_since, self.long, self.error = None, False, None

    def add(self, sample):
        minute = int(sample["at"] // 60)
        if self.minute is not None and minute != self.minute:
            self.write()
        self.minute = minute
        self.samples.append(sample)
        error = sample.get("error")
        if error != self.error:   # only the change goes to the journal
            print(f"Lüfter nicht lesbar: {error}" if error else "Lüfter wieder lesbar", flush=True)
            self.error = error
        if error:
            return
        self.history.append(sample)
        kind = None
        if sample["duty"] >= FULL_DUTY:
            if self.full_since is None:
                self.full_since, kind = sample["at"], "laut"
            elif not self.long and sample["at"] - self.full_since >= FULL_MINUTES * 60:
                self.long, kind = True, "anhaltend"
        elif self.full_since is not None:
            self.full_since, self.long, kind = None, False, "leise"
        if kind:
            self.snap(kind, sample["at"], {**sample, **self.system()}, list(self.history))

    def write(self):
        good = [s for s in self.samples if "error" not in s]
        at = self.minute * 60
        row = {k: v for k, v in (good or self.samples)[-1].items() if k in FIELDS}
        if good:
            row.update(rpm_max=max(s["rpm"] for s in good), duty_max=max(s["duty"] for s in good))
        row["cpu_max"] = max((s["cpu_c"] or 0 for s in self.samples))
        write_log({"time": time.strftime("%Y-%m-%d %H:%M", time.localtime(at)), **row, **self.system()}, at)
        self.samples = []


def watch():
    FAN_DIR.mkdir(exist_ok=True)
    recorder = Recorder()
    # one sudo for the whole run instead of one per measurement (each writes three lines to the system log)
    with subprocess.Popen(["sudo", "-n", sys.executable, "-I", str(HERE / "fan.py"), "--stream"],
                          stdout=subprocess.PIPE, text=True) as reader:
        for line in reader.stdout:
            recorder.add(json.loads(line))
    return 1   # the reader ended: systemd starts both again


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
        print(f"{hour} Uhr {min(speeds):>10} {sum(speeds) // len(speeds):>7} {max(int(r['rpm_max'] or r['rpm']) for r in part):>5}"
              f" {max(float(r['cpu_max'] or r['cpu_c'] or 0) for r in part):>11.0f}"
              f" {sum(int(r['cpu_busy']) for r in part) / len(part):>9.0f} %"
              f" {sum(int(r['duty_max'] or r['duty']) >= FULL_DUTY for r in part):>8} min")
    events = sorted(EVENTS.glob("*.txt"))[-10:]
    if events:
        print("\nLetzte Momentaufnahmen:", *events, sep="\n")


if __name__ == "__main__":
    if "--raw" in sys.argv:
        print(json.dumps(read_chip("--dump" in sys.argv)))
    elif "--stream" in sys.argv:
        try:
            stream()
        except BrokenPipeError:
            os._exit(0)
    elif "--watch" in sys.argv:
        sys.exit(watch())
    else:
        show()
