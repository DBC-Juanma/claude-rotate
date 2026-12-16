#!/usr/bin/python3
"""claude-rotate-overlay: a click-through panel, always on top, with this machine's load and the Claude accounts."""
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
SAMPLE_MS = 2000
ACCOUNTS_MS = 5000
ACCOUNTS_TIMEOUT_MS = 4000
DISK = re.compile(r"(nvme\d+n\d+|sd[a-z]+|vd[a-z]+|mmcblk\d+)")
SECTOR = 512
USE_LEVELS = (75, 90)
MEMORY_STALL_LEVELS = (5, 10)
IO_STALL_LEVELS = (15, 30)
LEVELS = ("fg", "warn", "bad")
DAYS = ("lu", "ma", "mi", "ju", "vi", "sá", "do")
DOTS = {"active": ("● ", "live", "fg"), "stopped": ("● ", "bad", "bad"), "available": ("● ", "ok", "fg"),
        "limited": ("○ ", "mute", "mute")}
GPU_QUERY = ["--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu", "--format=csv,noheader,nounits", "-l", "2"]
CORNERS = ("bottom-right", "bottom-left", "top-right", "top-left")
MARGIN = (16, 72)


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


class Sample(NamedTuple):
    cpu: int
    cpu_stall: float
    memory: Memory
    memory_stall: float
    gpu: Optional[Gpu]
    io_stall: float
    read_rate: float
    write_rate: float


class Account(NamedTuple):
    name: str
    state: str
    session: Optional[int]
    session_resets: Optional[float]
    weekly: Optional[int]
    weekly_resets: Optional[float]


class Rotation(NamedTuple):
    accounts: tuple
    out: tuple
    stopped_until: Optional[float]


class Cell(NamedTuple):
    text: str
    tone: str
    meter: Optional[int] = None


class Rule(NamedTuple):
    labels: tuple


def percent(part: float, whole: float) -> int:
    return round(100 * part / whole) if whole else 0


def cpu_times(stat: str) -> Cpu:
    """Busy and total jiffies from the first line of /proc/stat; idle and iowait are not busy."""
    user, nice, system, idle, iowait, irq, softirq, steal = (int(v) for v in stat.split("\n", 1)[0].split()[1:9])
    busy = user + nice + system + irq + softirq + steal
    return Cpu(busy, busy + idle + iowait)


def cpu_percent(prev: Cpu, cur: Cpu) -> int:
    return percent(cur.busy - prev.busy, cur.total - prev.total)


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


def gpu(line: str) -> Gpu:
    """One line of nvidia-smi's GPU_QUERY: use in percent, memory used and total in MiB, temperature in °C."""
    return Gpu(*(int(v) for v in line.split(",")))


def short(email: str) -> str:
    return email.split("@")[0]


def account(a: dict) -> Account:
    """One account of /api/accounts; a serving account whose limit is reached is "stopped"."""
    limits = {lim["kind"]: lim for lim in a["limits"] or []}
    session, weekly = limits.get("session", {}), limits.get("weekly_all", {})
    state = "stopped" if a["state"] == "active" and a["limited_until"] else a["state"]
    return Account(short(a["email"]), state, session.get("percent"), session.get("resets_at"), weekly.get("percent"),
                   weekly.get("resets_at"))


def rotation(doc: dict) -> Rotation:
    """What the panel shows of the watcher's /api/accounts answer: every account that is not failed, in rotation order,
    the failed ones by name, and until when nothing serves when every account is limited."""
    usable = [a for a in doc["accounts"] if a["state"] != "failed"]
    serving = any(a["state"] == "available" or a["state"] == "active" and not a["limited_until"] for a in usable)
    waits = [a["limited_until"] for a in usable if a["limited_until"]]
    return Rotation(
        accounts=tuple(account(a) for a in usable),
        out=tuple(short(a["email"]) for a in doc["accounts"] if a["state"] == "failed"),
        stopped_until=None if serving or not waits else min(waits))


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


def used(value: Optional[int]) -> Cell:
    return Cell("   –", "mute") if value is None else Cell(f"{value:>3}%", level(value, USE_LEVELS), value)


def machine(sample: Sample) -> tuple:
    """One row: CPU, RAM and swap in use, GPU use and the IO stall, each in percent with its meter. RAM also turns on
    memory stall."""
    m, g = sample.memory, sample.gpu
    ram = percent(m.ram_used, m.ram_total)
    marks = [
        ("CPU", sample.cpu, level(sample.cpu, USE_LEVELS)),
        ("RAM", ram, max(level(ram, USE_LEVELS), level(sample.memory_stall, MEMORY_STALL_LEVELS), key=LEVELS.index)),
        ("SWP", percent(m.swap_used, m.swap_total), level(percent(m.swap_used, m.swap_total), USE_LEVELS)),
        ("GPU", None if g is None else g.percent, "fg" if g is None else level(g.percent, USE_LEVELS)),
        ("IO", round(sample.io_stall), level(sample.io_stall, IO_STALL_LEVELS)),
    ]
    return tuple(c for i, (label, value, tone) in enumerate(marks)
                 for c in (Cell((" " if i else "") + label, "mute"), Cell(f"{'…' if value is None else value:>3}", tone, value)))


def panel(sample: Sample, rot: Optional[Rotation], now: float) -> list:
    """The panel's rows: the machine, a Rule naming the columns, one row of cells per account with its 5-hour and weekly
    use and when each resets, and the failed accounts by name (rot is None when the watcher did not answer)."""
    if rot is None:
        return [machine(sample), Rule(()), (Cell("claude-rotate no responde", "bad"),)]
    wide = max((len(a.name) for a in rot.accounts), default=0)
    rows = [machine(sample), Rule(((wide + 3, "5h"), (wide + 15, "semana")) if rot.accounts else ())]
    for a in rot.accounts:
        dot, dot_tone, name_tone = DOTS[a.state]
        rows.append((Cell(dot, dot_tone), Cell(f"{a.name.ljust(wide)} ", name_tone), used(a.session),
                     Cell(f" {when(a.session_resets, now).ljust(5)}  ", "mute"), used(a.weekly),
                     Cell(f" {when(a.weekly_resets, now)}", "mute")))
    if rot.stopped_until:
        rows.append((Cell(f"SIN CUENTA hasta {clock(rot.stopped_until)}", "bad"),))
    if rot.out:
        rows.append((Cell("× ", "bad"), Cell(" · ".join(rot.out), "mute")))
    return rows


class Meter:
    """Reads this machine's counters under root; read() gives the use since the reading before it."""

    def __init__(self, root: Path = Path("/proc"), clock=time.monotonic):
        self.root, self.clock = root, clock
        self.last = self.counters()

    def text(self, name: str) -> str:
        return (self.root / name).read_text()

    def counters(self) -> tuple:
        return cpu_times(self.text("stat")), disk_bytes(self.text("diskstats")), self.clock()

    def read(self, gpu_now: Optional[Gpu]) -> Sample:
        (cpu0, disk0, t0), (cpu1, disk1, t1) = self.last, self.counters()
        self.last = cpu1, disk1, t1
        return Sample(
            cpu=cpu_percent(cpu0, cpu1), cpu_stall=pressure(self.text("pressure/cpu")),
            memory=memory(self.text("meminfo")), memory_stall=pressure(self.text("pressure/memory")), gpu=gpu_now,
            io_stall=pressure(self.text("pressure/io")),
            read_rate=(disk1.read - disk0.read) / (t1 - t0), write_rate=(disk1.written - disk0.written) / (t1 - t0))


def run(corner: str, margin: tuple, url: str) -> int:
    """Show the panel margin (x, y) pixels from a corner of the primary screen until SIGINT or SIGTERM; return the exit
    code. The window is an X11 override-redirect one (XWayland on a Wayland desktop), which is what keeps it above every
    other window and means the desktop's own panels are not avoided: the margin does that."""
    os.environ["QT_QPA_PLATFORM"] = "xcb"
    from PyQt5.QtCore import QProcess, QRectF, Qt, QTimer, QUrl
    from PyQt5.QtGui import QColor, QFont, QFontMetrics, QPainter
    from PyQt5.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest
    from PyQt5.QtWidgets import QApplication, QWidget

    pad = 10
    back, track = QColor(24, 24, 37, 240), QColor("#313244")
    tones = {"fg": QColor("#cdd6f4"), "mute": QColor("#7f849c"), "live": QColor("#89b4fa"), "ok": QColor("#a6e3a1"),
             "warn": QColor("#f9e2af"), "bad": QColor("#f38ba8")}

    class Panel(QWidget):
        def __init__(self):
            super().__init__()
            self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.X11BypassWindowManagerHint | Qt.Tool
                                | Qt.WindowTransparentForInput)
            self.setAttribute(Qt.WA_TranslucentBackground)
            self.font = QFont("monospace", 9)
            self.font.setStyleHint(QFont.Monospace)
            self.metrics = QFontMetrics(self.font)
            self.char, self.high = self.metrics.horizontalAdvance("0"), self.metrics.height() + 4
            self.rows, self.gpu, self.rotation = [], None, None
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
            self.rows = panel(self.meter.read(self.gpu), self.rotation, time.time())
            widest = max(self.metrics.horizontalAdvance("".join(c.text for c in row)) for row in self.rows
                         if not isinstance(row, Rule))
            self.setFixedSize(2 * pad + widest, 2 * pad + self.high * len(self.rows))
            screen = QApplication.primaryScreen().geometry()
            x = screen.left() + margin[0] if corner.endswith("left") else screen.right() - margin[0] - self.width()
            y = screen.top() + margin[1] if corner.startswith("top") else screen.bottom() - margin[1] - self.height()
            self.move(x, y)
            self.show()
            self.update()

        def paintEvent(self, _event) -> None:
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(Qt.NoPen)
            p.setBrush(back)
            p.drawRoundedRect(QRectF(self.rect()), 9, 9)
            p.setFont(self.font)
            for i, row in enumerate(self.rows):
                y = pad + i * self.high
                if isinstance(row, Rule):
                    self.paint_rule(p, row, y)
                    continue
                x = pad
                for cell in row:
                    wide = self.metrics.horizontalAdvance(cell.text)
                    p.setPen(tones[cell.tone])
                    p.drawText(x, y, wide, self.metrics.height(), Qt.AlignVCenter | Qt.AlignLeft, cell.text)
                    if cell.meter is not None:
                        self.paint_meter(p, cell, x + 1, y + self.high - 3, wide - 2)
                    x += wide

        def paint_meter(self, p, cell: Cell, x: int, y: int, wide: int) -> None:
            p.setPen(Qt.NoPen)
            p.setBrush(track)
            p.drawRoundedRect(QRectF(x, y, wide, 2), 1, 1)
            p.setBrush(tones["live" if cell.tone == "fg" else cell.tone])
            p.drawRoundedRect(QRectF(x, y, wide * min(cell.meter, 100) / 100, 2), 1, 1)

        def paint_rule(self, p, rule: Rule, y: int) -> None:
            middle, x = y + self.high // 2, pad
            p.setPen(tones["mute"])
            for column, text in rule.labels:
                at, wide = pad + column * self.char, self.metrics.horizontalAdvance(text)
                p.fillRect(QRectF(x, middle, at - 4 - x, 1), track)
                p.drawText(at, y, wide, self.high, Qt.AlignVCenter | Qt.AlignLeft, text)
                x = at + wide + 4
            p.fillRect(QRectF(x, middle, self.width() - pad - x, 1), track)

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
    ap.add_argument("--corner", choices=CORNERS, default=CORNERS[0])
    ap.add_argument("--margin", type=int, nargs=2, metavar=("X", "Y"), default=MARGIN)
    ap.add_argument("--url", default=ACCOUNTS_URL)
    a = ap.parse_args(argv)
    sys.exit(run(a.corner, tuple(a.margin), a.url))


if __name__ == "__main__":
    main()
