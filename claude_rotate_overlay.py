#!/usr/bin/python3
"""claude-rotate-overlay: a panel, always on top, with this machine's load and the Claude accounts. It has three sizes
and can be dragged anywhere on the screen."""
import argparse
import json
import os
import re
import signal
import sys
import time
from pathlib import Path
from typing import NamedTuple, Optional

ACCOUNTS_URL = "http://127.0.0.1:8790/api/accounts"
LAYOUT_PATH = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "claude-rotate" / "overlay.json"
SAMPLE_MS = 2000
ACCOUNTS_MS = 5000
ACCOUNTS_TIMEOUT_MS = 4000
DISK = re.compile(r"(nvme\d+n\d+|sd[a-z]+|vd[a-z]+|mmcblk\d+)")
SECTOR = 512
PAGE = os.sysconf("SC_PAGE_SIZE")
TICK = os.sysconf("SC_CLK_TCK")
CPU_CHIPS = ("k10temp", "coretemp", "zenpower")
USE_LEVELS = (75, 90)
MEMORY_STALL_LEVELS = (5, 10)
IO_STALL_LEVELS = (15, 30)
LEVELS = ("fg", "warn", "bad")
DAYS = ("lu", "ma", "mi", "ju", "vi", "sá", "do")
DOTS = {"active": ("● ", "live", "fg"), "stopped": ("● ", "bad", "bad"), "available": ("● ", "ok", "fg"),
        "limited": ("○ ", "mute", "mute"), "failed": ("× ", "bad", "mute")}
GPU_QUERY = ["--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu", "--format=csv,noheader,nounits", "-l", "2"]
CORNERS = ("bottom-right", "bottom-left", "top-right", "top-left")
MODES = ("collapsed", "normal", "expanded")
DRAG = 4
TOP = 4
WIDE = 64
NAME_WIDE = (8, 10)
PROCESS_WIDE = (21, 9)


class Cpu(NamedTuple):
    busy: int
    total: int


class Memory(NamedTuple):
    ram_used: int
    ram_total: int
    swap_used: int
    swap_total: int


class Disk(NamedTuple):
    read: int
    written: int


class Gpu(NamedTuple):
    percent: int
    memory_used: int
    memory_total: int
    temperature: int


class Proc(NamedTuple):
    name: str
    ticks: int
    pages: int


class Group(NamedTuple):
    name: str
    count: int
    cpu: Optional[float]
    rss: int


class Sample(NamedTuple):
    cpu: int
    cpu_stall: float
    memory: Memory
    memory_stall: float
    gpu: Optional[Gpu]
    io_stall: float
    read_rate: float
    write_rate: float
    load: tuple
    cpu_temp: Optional[int]
    top_cpu: Optional[tuple]
    top_ram: Optional[tuple]


class Account(NamedTuple):
    name: str
    state: str
    session: Optional[int]
    session_resets: Optional[float]
    weekly: Optional[int]
    weekly_resets: Optional[float]
    scoped: Optional[int]
    token_expires: Optional[float]
    read_at: Optional[float]


class Failed(NamedTuple):
    account: Account
    reason: str
    retry: Optional[float]


class Session(NamedTuple):
    title: Optional[str]
    status: Optional[str]


class Rotation(NamedTuple):
    accounts: tuple
    stopped_until: Optional[float]
    failed: tuple
    sessions: tuple


class Cell(NamedTuple):
    text: str
    tone: str
    meter: Optional[int] = None


class Rule(NamedTuple):
    labels: tuple


class Spot(NamedTuple):
    corner: str
    x: int
    y: int


class Layout(NamedTuple):
    mode: str
    spot: Spot


SPOT = Spot("bottom-right", 16, 72)
LAYOUT = Layout("normal", SPOT)


def percent(part: float, whole: float) -> int:
    return round(100 * part / whole) if whole else 0


def cpu_times(stat: str) -> Cpu:
    """Busy and total jiffies from the first line of /proc/stat; idle and iowait are not busy."""
    user, nice, system, idle, iowait, irq, softirq, steal = (int(v) for v in stat.split("\n", 1)[0].split()[1:9])
    busy = user + nice + system + irq + softirq + steal
    return Cpu(busy, busy + idle + iowait)


def cpu_percent(prev: Cpu, cur: Cpu) -> int:
    return percent(cur.busy - prev.busy, cur.total - prev.total)


def cpu_count(stat: str) -> int:
    return len(re.findall(r"^cpu\d+ ", stat, re.M))


def memory(meminfo: str) -> Memory:
    """RAM and swap in kB from /proc/meminfo; RAM in use is what is not available."""
    kb = {name: int(rest.split()[0]) for name, rest in (line.split(":") for line in meminfo.splitlines())}
    return Memory(kb["MemTotal"] - kb["MemAvailable"], kb["MemTotal"], kb["SwapTotal"] - kb["SwapFree"], kb["SwapTotal"])


def disk_bytes(diskstats: str) -> Disk:
    """Bytes read and written since boot by the whole disks of /proc/diskstats (no partitions, loop, dm or zram)."""
    disks = [f for f in (line.split() for line in diskstats.splitlines()) if DISK.fullmatch(f[2])]
    return Disk(sum(int(f[5]) for f in disks) * SECTOR, sum(int(f[9]) for f in disks) * SECTOR)


def pressure(text: str) -> float:
    """Percent of the last 10 s in which some task waited, from a /proc/pressure file."""
    return float(re.search(r"some avg10=([\d.]+)", text).group(1))


def load(text: str) -> tuple:
    """The 1, 5 and 15 minute load averages of /proc/loadavg."""
    return tuple(float(v) for v in text.split()[:3])


def cpu_temperature(root: Path) -> Optional[int]:
    """The CPU's temperature in °C from the hwmon chip under root (/sys) named as a CPU sensor; None without one."""
    for chip in sorted((root / "class" / "hwmon").glob("hwmon*")):
        if (chip / "name").read_text().strip() in CPU_CHIPS:
            return round(int((chip / "temp1_input").read_text()) / 1000)
    return None


def gpu(line: str) -> Gpu:
    """One line of nvidia-smi's GPU_QUERY: use in percent, memory used and total in MiB, temperature in °C."""
    return Gpu(*(int(v) for v in line.split(",")))


def process(stat: str) -> Proc:
    """A /proc/<pid>/stat: the name (it may hold spaces and parentheses), user plus system ticks and resident pages."""
    fields = stat[stat.rindex(")") + 2:].split()
    return Proc(stat[stat.index("(") + 1:stat.rindex(")")], int(fields[11]) + int(fields[12]), int(fields[21]))


def top(procs: dict, before: Optional[dict], seconds: float, cpus: int) -> tuple:
    """The TOP groups of same-named processes by CPU and by resident memory, from {pid: Proc}. A group's CPU is the
    percent of the whole machine its pids spent since before ({pid: ticks} of the previous pass, seconds ago); a pid
    that is new counts all its ticks. Without a previous pass there is no CPU list and no CPU figure."""
    count, held, spent = {}, {}, {}
    for pid, p in procs.items():
        count[p.name] = count.get(p.name, 0) + 1
        held[p.name] = held.get(p.name, 0) + p.pages * PAGE
        if before is not None:
            earlier = before.get(pid, 0)
            spent[p.name] = spent.get(p.name, 0) + p.ticks - (earlier if earlier <= p.ticks else 0)
    whole = seconds * TICK * cpus
    groups = [Group(name, count[name], None if before is None else 100 * spent[name] / whole, held[name]) for name in count]
    by_ram = tuple(sorted(groups, key=lambda g: (-g.rss, g.name))[:TOP])
    return (None if before is None else tuple(sorted(groups, key=lambda g: (-g.cpu, g.name))[:TOP])), by_ram


def short(email: str) -> str:
    return email.split("@")[0]


def account(a: dict) -> Account:
    """One account of /api/accounts; a serving account whose limit is reached is "stopped"."""
    limits = {lim["kind"]: lim for lim in a["limits"] or []}
    session, weekly = limits.get("session", {}), limits.get("weekly_all", {})
    state = "stopped" if a["state"] == "active" and a["limited_until"] else a["state"]
    return Account(short(a["email"]), state, session.get("percent"), session.get("resets_at"), weekly.get("percent"),
                   weekly.get("resets_at"), limits.get("weekly_scoped", {}).get("percent"), a["token_expires"], a["read_at"])


def rotation(doc: dict) -> Rotation:
    """What the panel shows of the watcher's /api/accounts answer: every account that is not failed, in rotation order,
    the failed ones with their last reading, reason and next try, until when nothing serves when every account is
    limited, and the sessions of every config dir."""
    usable = [a for a in doc["accounts"] if a["state"] != "failed"]
    failed = [a for a in doc["accounts"] if a["state"] == "failed"]
    serving = any(a["state"] == "available" or a["state"] == "active" and not a["limited_until"] for a in usable)
    waits = [a["limited_until"] for a in usable if a["limited_until"]]
    return Rotation(
        accounts=tuple(account(a) for a in usable),
        stopped_until=None if serving or not waits else min(waits),
        failed=tuple(Failed(account(a), a["failed"]["reason"], a["failed"]["retry"]) for a in failed),
        sessions=tuple(Session(s["title"], s["status"]) for d in doc["dirs"] for s in d["sessions"]))


def level(value: float, levels: tuple) -> str:
    warn, bad = levels
    return "bad" if value >= bad else "warn" if value >= warn else "fg"


def clock(ts: float) -> str:
    return time.strftime("%H:%M", time.localtime(ts))


def when(ts: Optional[float], now: float) -> str:
    """A reset time: the hour within a day, the weekday and hour beyond it, a dash when there is none ahead."""
    if not ts or ts <= now:
        return "–"
    return clock(ts) if ts - now < 86400 else f"{DAYS[time.localtime(ts).tm_wday]} {clock(ts)}"


def ago(ts: Optional[float], now: float) -> str:
    """How long ago ts was: minutes within the hour, hours within two days, days beyond; a dash when never."""
    if ts is None:
        return "–"
    minutes = int(now - ts) // 60
    return f"{minutes} min" if minutes < 60 else f"{minutes // 60} h" if minutes < 2880 else f"{minutes // 1440} d"


def cut(text: str, wide: int) -> str:
    return text if len(text) <= wide else text[:wide - 1] + "…"


def used(value: Optional[int]) -> Cell:
    return Cell("   –", "mute") if value is None else Cell(f"{value:>3}%", level(value, USE_LEVELS), value)


def marks(sample: Sample) -> list:
    """(label, percent, tone) of CPU, RAM and swap in use, GPU use and the IO stall. RAM also turns on memory stall; the
    GPU's percent is None before its first reading."""
    m, g = sample.memory, sample.gpu
    ram, swap = percent(m.ram_used, m.ram_total), percent(m.swap_used, m.swap_total)
    return [
        ("CPU", sample.cpu, level(sample.cpu, USE_LEVELS)),
        ("RAM", ram, max(level(ram, USE_LEVELS), level(sample.memory_stall, MEMORY_STALL_LEVELS), key=LEVELS.index)),
        ("SWP", swap, level(swap, USE_LEVELS)),
        ("GPU", None if g is None else g.percent, "fg" if g is None else level(g.percent, USE_LEVELS)),
        ("IO", round(sample.io_stall), level(sample.io_stall, IO_STALL_LEVELS)),
    ]


def machine(sample: Sample) -> tuple:
    """One row: CPU, RAM and swap in use, GPU use and the IO stall, each in percent with its meter."""
    return tuple(c for i, (label, value, tone) in enumerate(marks(sample))
                 for c in (Cell((" " if i else "") + label, "mute"), Cell(f"{'…' if value is None else value:>3}", tone, value)))


def health(sample: Sample, rot: Optional[Rotation]) -> str:
    """The tone of the collapsed dot: bad without the watcher or without an account that serves, else the worst tone of
    the machine's numbers, live when none is over its level."""
    if rot is None or rot.stopped_until:
        return "bad"
    worst = max((tone for _, _, tone in marks(sample)), key=LEVELS.index)
    return "live" if worst == "fg" else worst


def machine_detail(sample: Sample) -> list:
    """One row each for CPU, RAM, swap, GPU and IO: the percent with its meter, then temperature and load, GB in use
    and the memory stall, the GPU's temperature and memory, and what the disks read and write."""
    m, g = sample.memory, sample.gpu
    cpu, ram, swap, graphics, io = (
        (Cell(label.ljust(5), "mute"), Cell("  …", tone) if value is None else Cell(f"{value:>3}%", tone, value))
        for label, value, tone in marks(sample))
    rows = [
        cpu + (Cell("  –" if sample.cpu_temp is None else f"  {sample.cpu_temp}°C", "fg"), Cell("  carga ", "mute"),
               Cell(" ".join(f"{v:.1f}" for v in sample.load), "fg")),
        ram + (Cell(f"  {m.ram_used / 2**20:.1f} / {m.ram_total / 2**20:.1f} GB", "fg"), Cell("  espera ", "mute"),
               Cell(f"{sample.memory_stall:.1f}%", level(sample.memory_stall, MEMORY_STALL_LEVELS))),
        swap + (Cell(f"  {m.swap_used / 2**20:.1f} / {m.swap_total / 2**20:.1f} GB", "fg"),),
        graphics + (() if g is None else (
            Cell(f"  {g.temperature}°C  {g.memory_used / 2**10:.1f} / {g.memory_total / 2**10:.1f} GB", "fg"),)),
        io + (Cell("  lee ", "mute"), Cell(f"{sample.read_rate / 1e6:.1f} MB/s", "fg"), Cell("  escribe ", "mute"),
              Cell(f"{sample.write_rate / 1e6:.1f} MB/s", "fg")),
    ]
    return [Rule(((2, "máquina"),))] + rows


def heaviest(sample: Sample) -> list:
    """The process groups that use most CPU, beside the ones that hold most RAM; an ellipsis for a list not read yet."""
    name_wide, value_wide = PROCESS_WIDE
    rule = Rule(((2, "por CPU"), (name_wide + value_wide + 6, "por RAM")))
    if sample.top_ram is None:
        return [rule, (Cell("…", "mute"),)]

    def side(group: Optional[Group], value: str) -> tuple:
        if group is None:
            return (Cell(" " * (name_wide + value_wide), "fg"),)
        name = group.name if group.count == 1 else f"{group.name} ×{group.count}"
        return Cell(cut(name, name_wide).ljust(name_wide), "fg"), Cell(value.rjust(value_wide), "fg")

    by_cpu = () if sample.top_cpu is None else sample.top_cpu
    rows = []
    for i in range(max(len(by_cpu), len(sample.top_ram))):
        a, b = (by_cpu[i] if i < len(by_cpu) else None), (sample.top_ram[i] if i < len(sample.top_ram) else None)
        left = side(a, "" if a is None else f"{a.cpu:.1f}%")
        if sample.top_cpu is None and i == 0:
            left = (Cell("…".ljust(name_wide + value_wide), "mute"),)
        rows.append(left + (Cell("    ", "fg"),) + side(b, "" if b is None else f"{b.rss / 2**30:.1f} GB"))
    return [rule] + [strip(row) for row in rows]


def strip(row: tuple) -> tuple:
    """row without the blank cells at its end."""
    while row and not row[-1].text.strip():
        row = row[:-1]
    return row


def account_row(a: Account, wide: int, now: float, detail: bool) -> tuple:
    """One account's row: its dot and name, its 5-hour and weekly use and when each resets; with detail also the model's
    weekly use, when the token expires and how long ago the account was read."""
    dot, dot_tone, name_tone = DOTS[a.state]
    row = (Cell(dot, dot_tone), Cell(f"{cut(a.name, wide).ljust(wide)} ", name_tone), used(a.session),
           Cell(f" {when(a.session_resets, now).ljust(5)}  ", "mute"), used(a.weekly))
    if not detail:
        return row + (Cell(f" {when(a.weekly_resets, now)}", "mute"),)
    token = "–" if a.token_expires is None else clock(a.token_expires)
    return row + (Cell(f" {when(a.weekly_resets, now).ljust(8)}  ", "mute"), used(a.scoped),
                  Cell(f"    {token.ljust(5)}  {ago(a.read_at, now).rjust(6)}", "mute"))


def account_rows(rot: Rotation, now: float, detail: bool) -> list:
    """The Rule naming the columns and one row per account with its 5-hour and weekly use and when each resets, the
    failed accounts last with their last reading (the limits belong to the email, with or without a licence). With
    detail a row also has the model's weekly use, when the token expires and how long ago the account was read, and
    every failed account has a second row with its reason and next try."""
    shown = list(rot.accounts) + [f.account for f in rot.failed]
    wide = max((len(a.name) for a in shown), default=0)
    if detail:
        wide = min(max(wide, NAME_WIDE[0]), NAME_WIDE[1])
    labels = ((wide + 3, "5h"), (wide + 15, "semana")) if shown else ()
    if detail and labels:
        labels = ((2, "cuentas"),) + labels + ((wide + 30, "modelo"), (wide + 38, "token"), (wide + 45, "leída"))
    rows = [Rule(labels)] + [account_row(a, wide, now, detail) for a in rot.accounts]
    for f in rot.failed:
        rows.append(account_row(f.account, wide, now, detail))
        if detail:
            tail = f"  reint. {clock(f.retry)}" if f.retry else ""
            room = WIDE - 2 - len(tail)
            reason = cut(f.reason, room)
            rows.append((Cell("  ", "mute"),)
                        + ((Cell(reason.ljust(room), "mute"), Cell(tail, "mute")) if tail else (Cell(reason, "mute"),)))
    return rows


def session_rows(sessions: tuple) -> list:
    """The sessions waiting for the operator and the ones working, by title, then how many are idle and how many are
    in any other state; nothing without sessions."""
    if not sessions:
        return []
    rows = [Rule(((2, "sesiones"),))]
    for status, dot, tone in (("waiting", "? ", "warn"), ("busy", "● ", "live")):
        rows += [(Cell(dot, tone), Cell(cut(s.title or "sin título", WIDE - 2), "fg")) for s in sessions if s.status == status]
    idle = sum(s.status == "idle" for s in sessions)
    other = sum(s.status not in ("waiting", "busy", "idle") for s in sessions)
    parts = [f"{n} {what}" for n, what in ((idle, "en reposo"), (other, "otras")) if n]
    return rows + ([(Cell("· ", "mute"), Cell(" · ".join(parts), "mute"))] if parts else [])


def panel(sample: Sample, rot: Optional[Rotation], now: float, mode: str = "normal") -> list:
    """The panel's rows (rot is None when the watcher did not answer). Normal: the machine, a Rule naming the columns
    and one row of cells per account, failed ones included, with its 5-hour and weekly use and when each resets.
    Expanded: the machine in detail, the heaviest processes, the accounts in detail and the sessions."""
    detail = mode == "expanded"
    rows = machine_detail(sample) + heaviest(sample) if detail else [machine(sample)]
    if rot is None:
        return rows + [Rule(()), (Cell("claude-rotate no responde", "bad"),)]
    rows += account_rows(rot, now, detail)
    stopped = [(Cell(f"SIN CUENTA hasta {clock(rot.stopped_until)}", "bad"),)] if rot.stopped_until else []
    return rows + stopped + (session_rows(rot.sessions) if detail else [])


def inside(x: int, y: int, size: tuple, screen: tuple) -> tuple:
    """(x, y) moved so that a window of size (wide, high) there lies within screen (left, top, wide, high)."""
    (wide, high), (left, top, across, down) = size, screen
    return max(left, min(x, left + across - wide)), max(top, min(y, top + down - high))


def place(spot: Spot, size: tuple, screen: tuple) -> tuple:
    """The top-left corner of a window of size (wide, high) at spot, its margins counted from a corner of screen
    (left, top, wide, high), and always within the screen."""
    (wide, high), (left, top, across, down) = size, screen
    x = left + spot.x if spot.corner.endswith("left") else left + across - spot.x - wide
    y = top + spot.y if spot.corner.startswith("top") else top + down - spot.y - high
    return inside(x, y, size, screen)


def dock(x: int, y: int, size: tuple, screen: tuple) -> Spot:
    """The Spot of a window of size at (x, y): the corner of screen nearest to its centre and the margins from it."""
    (wide, high), (left, top, across, down) = size, screen
    east, south = x + wide / 2 >= left + across / 2, y + high / 2 >= top + down / 2
    return Spot(f"{'bottom' if south else 'top'}-{'right' if east else 'left'}",
                left + across - x - wide if east else x - left, top + down - y - high if south else y - top)


def dragged(start: tuple, now: tuple) -> bool:
    """Whether the pointer went far enough from where it was pressed to mean a drag and not a click."""
    return abs(now[0] - start[0]) + abs(now[1] - start[1]) > DRAG


def after(mode: str, button: Optional[str]) -> str:
    """The size after a click on the collapse or the toggle button, or (button None) on the panel itself, which only
    opens the collapsed dot."""
    if button == "collapse":
        return "collapsed"
    if button == "toggle":
        return "expanded" if mode == "normal" else "normal"
    return "normal" if mode == "collapsed" else mode


def load_layout(path: Path) -> Layout:
    """The size and spot saved at path; the normal size at the default spot when nothing was saved yet."""
    if not path.exists():
        return LAYOUT
    doc = json.loads(path.read_text())
    return Layout(MODES[MODES.index(doc["mode"])], Spot(CORNERS[CORNERS.index(doc["corner"])], int(doc["x"]), int(doc["y"])))


def save_layout(path: Path, layout: Layout) -> None:
    """Write layout at path in one step, so a reader never sees half a file; the file is the owner's alone."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".tmp")
    partial.touch(mode=0o600)
    partial.write_text(json.dumps({"mode": layout.mode, "corner": layout.spot.corner, "x": layout.spot.x, "y": layout.spot.y}))
    os.replace(partial, path)


class Meter:
    """Reads this machine's counters under root (/proc) and sys_root (/sys); read() gives the use since the reading before
    it."""

    def __init__(self, root: Path = Path("/proc"), clock=time.monotonic, sys_root: Path = Path("/sys")):
        self.root, self.clock, self.sys_root = root, clock, sys_root
        self.cpus = cpu_count(self.text("stat"))
        self.last = self.counters()
        self.ticks = None

    def text(self, name: str) -> str:
        return (self.root / name).read_text()

    def counters(self) -> tuple:
        return cpu_times(self.text("stat")), disk_bytes(self.text("diskstats")), self.clock()

    def processes(self) -> dict:
        """{pid: Proc} of every process; one that ends while it is being read is left out."""
        found = {}
        for entry in self.root.iterdir():
            if entry.name.isdigit():
                try:
                    found[int(entry.name)] = process((entry / "stat").read_text())
                except (FileNotFoundError, ProcessLookupError):
                    continue
        return found

    def read(self, gpu_now: Optional[Gpu], processes: bool = False) -> Sample:
        """The use since the last read. The process lists are read only when processes is set, and the pass before is
        forgotten when it is not, so the first pass after it has no CPU figures."""
        (cpu0, disk0, t0), (cpu1, disk1, t1) = self.last, self.counters()
        self.last = cpu1, disk1, t1
        top_cpu, top_ram, found = None, None, self.processes() if processes else None
        if found is not None:
            top_cpu, top_ram = top(found, self.ticks, t1 - t0, self.cpus)
        self.ticks = None if found is None else {pid: p.ticks for pid, p in found.items()}
        return Sample(
            cpu=cpu_percent(cpu0, cpu1), cpu_stall=pressure(self.text("pressure/cpu")),
            memory=memory(self.text("meminfo")), memory_stall=pressure(self.text("pressure/memory")), gpu=gpu_now,
            io_stall=pressure(self.text("pressure/io")),
            read_rate=(disk1.read - disk0.read) / (t1 - t0), write_rate=(disk1.written - disk0.written) / (t1 - t0),
            load=load(self.text("loadavg")), cpu_temp=cpu_temperature(self.sys_root), top_cpu=top_cpu, top_ram=top_ram)


def run(url: str, layout_path: Path) -> int:
    """Show the panel until SIGINT or SIGTERM and return the exit code. Its size and spot are read from layout_path and
    saved there when a button or a drag changes them. The window is an X11 override-redirect one (XWayland on a Wayland
    desktop), which is what keeps it above every other window and means the desktop's own panels are not avoided."""
    os.environ["QT_QPA_PLATFORM"] = "xcb"
    from PyQt5.QtCore import QProcess, QRect, QRectF, Qt, QTimer, QUrl
    from PyQt5.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
    from PyQt5.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest
    from PyQt5.QtWidgets import QApplication, QWidget

    pad, dot, knob = 10, 24, 14
    back, track = QColor(24, 24, 37, 240), QColor("#313244")
    tones = {"fg": QColor("#cdd6f4"), "mute": QColor("#7f849c"), "live": QColor("#89b4fa"), "ok": QColor("#a6e3a1"),
             "warn": QColor("#f9e2af"), "bad": QColor("#f38ba8")}

    class Panel(QWidget):
        def __init__(self):
            super().__init__()
            self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.X11BypassWindowManagerHint | Qt.Tool)
            self.setAttribute(Qt.WA_TranslucentBackground)
            self.setMouseTracking(True)
            self.font = QFont("monospace", 9)
            self.font.setStyleHint(QFont.Monospace)
            self.metrics = QFontMetrics(self.font)
            self.char, self.high = self.metrics.horizontalAdvance("0"), self.metrics.height() + 4
            self.saved = load_layout(layout_path)
            self.rows, self.buttons, self.reading, self.gpu, self.rotation = [], {}, None, None, None
            self.held, self.moving, self.hover = None, False, None
            self.meter = Meter()
            self.net, self.reply = QNetworkAccessManager(self), None
            self.smi = QProcess(self)
            self.smi.readyReadStandardOutput.connect(self.read_gpu)
            self.smi.finished.connect(self.gpu_gone)
            self.smi.errorOccurred.connect(self.gpu_gone)
            self.smi.start("nvidia-smi", GPU_QUERY)
            self.timers = [self.every(SAMPLE_MS, self.sample), self.every(ACCOUNTS_MS, self.ask)]
            self.ask()

        def every(self, ms: int, slot) -> QTimer:
            timer = QTimer(self)
            timer.timeout.connect(slot)
            timer.start(ms)
            return timer

        def read_gpu(self) -> None:
            while self.smi.canReadLine():
                self.gpu = gpu(bytes(self.smi.readLine()).decode())

        def gpu_gone(self, *_) -> None:
            print("nvidia-smi stopped:", self.smi.errorString(), file=sys.stderr)
            QApplication.exit(1)

        def ask(self) -> None:
            if self.reply is not None:
                return
            request = QNetworkRequest(QUrl(url))
            request.setTransferTimeout(ACCOUNTS_TIMEOUT_MS)
            self.reply = self.net.get(request)
            self.reply.finished.connect(self.answered)

        def answered(self) -> None:
            reply, self.reply = self.reply, None
            failed = reply.error() != QNetworkReply.NoError
            self.rotation = None if failed else rotation(json.loads(bytes(reply.readAll())))
            reply.deleteLater()

        def sample(self) -> None:
            self.reading = self.meter.read(self.gpu, self.saved.mode == "expanded")
            self.lay()

        def area(self) -> tuple:
            screen = QApplication.primaryScreen().geometry()
            return screen.left(), screen.top(), screen.width(), screen.height()

        def lay(self) -> None:
            """Build the rows of the current size from the last reading, resize, and put the window at its spot unless
            the pointer holds it. It is raised every time: XWayland gives the clicks to the top window of the X11 stack,
            and a window activated later goes above this one there even though the desktop still draws it below."""
            if self.reading is None:
                return
            if self.saved.mode == "collapsed":
                self.rows, size = [], (dot, dot)
            else:
                self.rows = panel(self.reading, self.rotation, time.time(), self.saved.mode)
                widest = max(self.metrics.horizontalAdvance("".join(c.text for c in row)) for row in self.rows
                             if not isinstance(row, Rule))
                if self.saved.mode == "expanded":
                    widest = max(widest, WIDE * self.char)
                size = (2 * pad + widest, 2 * pad + self.high * len(self.rows))
            self.setFixedSize(*size)
            self.buttons = self.controls(size[0])
            if self.held is None:
                self.move(*place(self.saved.spot, size, self.area()))
            self.show()
            self.raise_()
            self.update()

        def controls(self, wide: int) -> dict:
            """Where the toggle and the collapse button are: at the right end of the first Rule row."""
            first = next((i for i, row in enumerate(self.rows) if isinstance(row, Rule)), None)
            if first is None:
                return {}
            y = pad + first * self.high + (self.high - knob) // 2
            right = wide - pad
            return {"toggle": QRect(right - 2 * knob - 4, y, knob, knob), "collapse": QRect(right - knob, y, knob, knob)}

        def button_at(self, point) -> Optional[str]:
            return next((name for name, box in self.buttons.items() if box.contains(point)), None)

        def keep(self, layout: Layout) -> None:
            self.saved, self.hover = layout, None
            save_layout(layout_path, layout)
            self.lay()

        def mousePressEvent(self, event) -> None:
            if event.button() == Qt.LeftButton:
                self.held, self.moving = (self.button_at(event.pos()), event.globalPos(), self.pos()), False

        def mouseMoveEvent(self, event) -> None:
            if self.held is None:
                over = self.button_at(event.pos())
                if over != self.hover:
                    self.hover = over
                    self.update()
                return
            button, start, origin = self.held
            now = event.globalPos()
            if button is None and (self.moving or dragged((start.x(), start.y()), (now.x(), now.y()))):
                self.moving = True
                self.move(*inside(origin.x() + now.x() - start.x(), origin.y() + now.y() - start.y(),
                                  (self.width(), self.height()), self.area()))

        def mouseReleaseEvent(self, event) -> None:
            if event.button() != Qt.LeftButton or self.held is None:
                return
            (button, _, _), moving = self.held, self.moving
            self.held, self.moving = None, False
            if moving:
                self.keep(self.saved._replace(spot=dock(self.x(), self.y(), (self.width(), self.height()), self.area())))
            elif button == self.button_at(event.pos()) and after(self.saved.mode, button) != self.saved.mode:
                self.keep(self.saved._replace(mode=after(self.saved.mode, button)))

        def leaveEvent(self, _event) -> None:
            if self.hover is not None:
                self.hover = None
                self.update()

        def paintEvent(self, _event) -> None:
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(Qt.NoPen)
            p.setBrush(back)
            p.drawRoundedRect(QRectF(self.rect()), 9, 9)
            if self.saved.mode == "collapsed":
                p.setBrush(tones[health(self.reading, self.rotation)])
                p.drawEllipse(QRectF(dot / 2 - 4, dot / 2 - 4, 8, 8))
                return
            p.setFont(self.font)
            ruled = False
            for i, row in enumerate(self.rows):
                y = pad + i * self.high
                if isinstance(row, Rule):
                    self.paint_rule(p, row, y, self.width() - pad if ruled else self.buttons["toggle"].left() - 6)
                    ruled = True
                    continue
                x = pad
                for cell in row:
                    wide = self.metrics.horizontalAdvance(cell.text)
                    p.setPen(tones[cell.tone])
                    p.drawText(x, y, wide, self.metrics.height(), Qt.AlignVCenter | Qt.AlignLeft, cell.text)
                    if cell.meter is not None:
                        self.paint_meter(p, cell, x + 1, y + self.high - 3, wide - 2)
                    x += wide
            self.paint_buttons(p)

        def paint_meter(self, p, cell: Cell, x: int, y: int, wide: int) -> None:
            p.setPen(Qt.NoPen)
            p.setBrush(track)
            p.drawRoundedRect(QRectF(x, y, wide, 2), 1, 1)
            p.setBrush(tones["live" if cell.tone == "fg" else cell.tone])
            p.drawRoundedRect(QRectF(x, y, wide * min(cell.meter, 100) / 100, 2), 1, 1)

        def paint_rule(self, p, rule: Rule, y: int, end: int) -> None:
            middle, x = y + self.high // 2, pad
            p.setPen(tones["mute"])
            for column, text in rule.labels:
                at, wide = pad + column * self.char, self.metrics.horizontalAdvance(text)
                p.fillRect(QRectF(x, middle, at - 4 - x, 1), track)
                p.drawText(at, y, wide, self.high, Qt.AlignVCenter | Qt.AlignLeft, text)
                x = at + wide + 4
            p.fillRect(QRectF(x, middle, end - x, 1), track)

        def paint_buttons(self, p) -> None:
            """The toggle is an outline square, smaller when a click on it shrinks the panel; the collapse is a low
            bar."""
            p.setBrush(Qt.NoBrush)
            for name, box in self.buttons.items():
                pen = QPen(tones["fg" if self.hover == name else "mute"])
                pen.setWidthF(1.4)
                p.setPen(pen)
                if name == "collapse":
                    p.drawLine(box.left() + 3, box.bottom() - 3, box.right() - 3, box.bottom() - 3)
                else:
                    inset = 3 if self.saved.mode == "normal" else 5
                    p.drawRect(QRectF(box).adjusted(inset, inset, -inset, -inset))

    app = QApplication(sys.argv[:1])
    shown = Panel()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: app.quit())
    code = app.exec_()
    shown.smi.finished.disconnect()
    shown.smi.errorOccurred.disconnect()
    shown.smi.kill()
    shown.smi.waitForFinished(2000)
    return code


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(prog="claude-rotate-overlay")
    ap.add_argument("--url", default=ACCOUNTS_URL)
    ap.add_argument("--layout", type=Path, default=LAYOUT_PATH)
    a = ap.parse_args(argv)
    sys.exit(run(a.url, a.layout))


if __name__ == "__main__":
    main()
