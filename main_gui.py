#!/usr/bin/env python3
"""Custom ROM Multi-Device Installer GUI - Main Application.

Architecture notes (responsiveness & performance):

    1. Every adb / fastboot call is blocking, so all of them run inside
       background QThreads. The GUI thread only receives signals and repaints.
       Device operations such as `wait-for-device` or `sideload` can therefore
       never freeze the window ("Not Responding").

    2. External commands are invoked with an argv list and shell=False, so no
       cmd.exe hop is involved, and CREATE_NO_WINDOW suppresses the console
       window flash. On Windows this removes a fixed per-call overhead and
       eliminates shell quoting defects entirely.

    3. The device poller caches the model name per serial and only queries
       getprop once per device, with a backoff on failures, instead of
       spawning a subprocess for every device on every scan cycle.

    4. The device table is refreshed incrementally (serial -> row index, O(n))
       instead of the previous nested O(n^2) traversal.

    5. The log widget caps its block count, so a long session cannot slow down
       rendering through an ever-growing document.
"""

from __future__ import annotations

import html
import os
import re
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtGui import QColor, QFont
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from core import parts

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
APT_DIR = os.path.join(BASE_DIR, "apt")
DOWNLOAD_DIR = os.path.join(BASE_DIR, "downloads")

IS_WINDOWS = os.name == "nt"
# Suppress the console window of child processes (Windows only).
CREATE_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0
EXE_SUFFIX = ".exe" if IS_WINDOWS else ""

# Polling and timeout tuning
SCAN_INTERVAL_SECONDS = 2.0      # device poll interval
SCAN_TIMEOUT_SECONDS = 8         # timeout for lightweight scan commands
CMD_TIMEOUT_SECONDS = 30         # timeout for regular device commands
FLASH_TIMEOUT_SECONDS = 300      # timeout for flashing a single image
SIDELOAD_TIMEOUT_SECONDS = 3600  # timeout for sideload (large package)
RECOVERY_WAIT_SECONDS = 90       # max wait for recovery to come back online
NAME_RETRY_BACKOFF = 10.0        # seconds between failed model lookups

MAX_LOG_BLOCKS = 2000            # paragraphs kept by the log widget

# Log colouring (same semantics as the ANSI palette used by installer.py)
LOG_COLORS = {
    "info": "#3A3A3A",      # plain information
    "progress": "#00838F",  # cyan: work in progress
    "success": "#1B8A2F",   # green: succeeded
    "error": "#C62828",     # red: failed
    "notice": "#FFC000",    # bright yellow + bold: manual step required
}
LOG_BOLD_LEVELS = {"notice", "success", "error"}

# Device mode -> display label (values are already the labels we want)
MODE_LABEL = {
    "ADB": "ADB",
    "Recovery": "Recovery",
    "Fastboot": "Fastboot",
    "Sideload": "Sideload",
    "Unauthorized": "Unauthorized",
    "Offline": "Offline",
}

# Device mode -> table text colour
MODE_COLORS = {
    "ADB": "#1B8A2F",
    "Recovery": "#1565C0",
    "Fastboot": "#E65100",
    "Sideload": "#6A1B9A",
    "Unauthorized": "#C62828",
    "Offline": "#757575",
}

UPDATE_FILES = parts.part_files()


def ensure_directories() -> None:
    """Make sure the directories required at runtime exist."""
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    for pkg in ("core", "gui"):
        pkg_dir = os.path.join(BASE_DIR, pkg)
        os.makedirs(pkg_dir, exist_ok=True)
        init_file = os.path.join(pkg_dir, "__init__.py")
        if not os.path.exists(init_file):
            with open(init_file, "w", encoding="utf-8") as fh:
                fh.write('"""Package initialized."""\n')


def human_size(num_bytes: float) -> str:
    """Format a byte count into a human readable string."""
    for unit in ("B", "KB", "MB", "GB"):
        if abs(num_bytes) < 1024.0 or unit == "GB":
            return f"{num_bytes:.0f} {unit}" if unit == "B" else f"{num_bytes:.1f} {unit}"
        num_bytes /= 1024.0
    return f"{num_bytes:.1f} GB"


# --------------------------------------------------------------------------- #
# Device manager
# --------------------------------------------------------------------------- #

class DeviceManager:
    """Wraps adb / fastboot invocation.

    Every method in this class is **blocking** and must be called from a
    background thread. Never call these from the Qt GUI thread, or the window
    will stop responding.
    """

    def __init__(self, download_dir: str = DOWNLOAD_DIR) -> None:
        self.adb = os.path.join(APT_DIR, "adb" + EXE_SUFFIX)
        self.fastboot = os.path.join(APT_DIR, "fastboot" + EXE_SUFFIX)
        self.download_dir = download_dir

        ensure_directories()

        self._name_cache: Dict[str, str] = {}      # serial -> model
        self._name_attempt: Dict[str, float] = {}  # serial -> last getprop try
        self._fb_attempt: Dict[str, float] = {}    # serial -> last getvar try
        self._cache_lock = threading.Lock()

    # ---------------- low level execution ---------------- #

    @staticmethod
    def _run(argv: List[str], timeout: int) -> Tuple[bool, str]:
        """Run one command (no shell) and return (success, combined output)."""
        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                creationflags=CREATE_NO_WINDOW,
            )
        except subprocess.TimeoutExpired:
            return False, f"Command timed out after {timeout}s: {' '.join(argv)}"
        except FileNotFoundError:
            return False, f"Executable not found: {argv[0]}"
        except OSError as exc:
            return False, f"Failed to launch command: {exc}"
        output = (proc.stdout or "") + (proc.stderr or "")
        return proc.returncode == 0, output

    @staticmethod
    def _kill_quietly(proc: subprocess.Popen) -> None:
        try:
            proc.kill()
        except Exception:  # noqa: BLE001 - nothing useful to do on the exit path
            pass

    def _run_stream(
        self,
        argv: List[str],
        timeout: Optional[int] = None,
        on_line: Optional[Callable[[str], None]] = None,
    ) -> Tuple[bool, str]:
        """Run a command while streaming its output line by line.

        A watchdog timer enforces the timeout bound. Text mode uses universal
        newlines, so progress output advanced with '\\r' (as produced by
        `adb sideload`) is split into lines and reported in real time.
        """
        try:
            proc = subprocess.Popen(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=CREATE_NO_WINDOW,
            )
        except FileNotFoundError:
            return False, f"Executable not found: {argv[0]}"
        except OSError as exc:
            return False, f"Failed to launch command: {exc}"

        timed_out = threading.Event()

        def _watchdog() -> None:
            timed_out.set()
            self._kill_quietly(proc)

        timer: Optional[threading.Timer] = None
        if timeout:
            timer = threading.Timer(timeout, _watchdog)
            timer.daemon = True
            timer.start()

        collected: List[str] = []
        try:
            assert proc.stdout is not None
            while True:
                line = proc.stdout.readline()
                if line:
                    collected.append(line)
                    if on_line is not None:
                        try:
                            on_line(line)
                        except Exception:  # noqa: BLE001 - never break the command
                            pass
                    continue
                if proc.poll() is not None:
                    break
        finally:
            # Drain any remaining buffered output so nothing is lost.
            try:
                if proc.stdout is not None:
                    rest = proc.stdout.read()
                    if rest:
                        collected.append(rest)
            except Exception:  # noqa: BLE001
                pass
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except Exception:  # noqa: BLE001
                    pass
            if timer is not None:
                timer.cancel()

        output = "".join(collected)
        if timed_out.is_set():
            return False, output + f"\nCommand timed out after {timeout}s: {' '.join(argv)}"
        try:
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            self._kill_quietly(proc)
        return proc.returncode == 0, output

    def _adb(self, serial: Optional[str], *args: str,
             timeout: int = CMD_TIMEOUT_SECONDS) -> Tuple[bool, str]:
        argv = [self.adb]
        if serial:
            argv += ["-s", serial]
        argv += list(args)
        return self._run(argv, timeout)

    def _fastboot(self, serial: Optional[str], *args: str,
                  timeout: int = CMD_TIMEOUT_SECONDS) -> Tuple[bool, str]:
        argv = [self.fastboot]
        if serial:
            argv += ["-s", serial]
        argv += list(args)
        return self._run(argv, timeout)

    # ---------------- device enumeration ---------------- #

    def list_adb_devices(self) -> Dict[str, str]:
        """Return {serial: state}, e.g. {'ABC123': 'device'}."""
        ok, output = self._run([self.adb, "devices"], SCAN_TIMEOUT_SECONDS)
        if not ok:
            return {}
        states: Dict[str, str] = {}
        for raw in output.splitlines()[1:]:
            line = raw.strip()
            if not line or line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) >= 2:
                states[parts[0]] = parts[1]
        return states

    def list_fastboot_devices(self) -> List[str]:
        """Return the serials of devices currently in fastboot mode."""
        ok, output = self._run([self.fastboot, "devices"], SCAN_TIMEOUT_SECONDS)
        if not ok:
            return []
        devices: List[str] = []
        for raw in output.splitlines():
            line = raw.strip()
            if not line or line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "fastboot":
                devices.append(parts[0])
            elif len(parts) == 1 and parts[0] != "?":
                devices.append(parts[0])
        return devices

    @staticmethod
    def resolve_mode(adb_status: str) -> str:
        """Map an `adb devices` state string onto our internal mode name."""
        status = (adb_status or "").lower()
        if status == "device":
            return "ADB"
        if status == "recovery":
            return "Recovery"
        if status == "sideload":
            return "Sideload"
        if status == "unauthorized":
            return "Unauthorized"
        return "Offline"

    def get_device_state(self, serial: str) -> str:
        """Determine the mode a given device is currently in."""
        if serial in self.list_fastboot_devices():
            return "Fastboot"
        return self.resolve_mode(self.list_adb_devices().get(serial, ""))

    # ---------------- model name (cached) ---------------- #

    def get_device_name(self, serial: str, force: bool = False) -> Optional[str]:
        """Look up the device model, cached permanently with failure backoff."""
        with self._cache_lock:
            if serial in self._name_cache:
                return self._name_cache[serial]
            if not force:
                last = self._name_attempt.get(serial)
                if last is not None and (time.monotonic() - last) < NAME_RETRY_BACKOFF:
                    return None
            self._name_attempt[serial] = time.monotonic()

        ok, output = self._adb(
            serial, "shell", "getprop", "ro.product.model",
            timeout=SCAN_TIMEOUT_SECONDS,
        )
        name = output.strip() if ok else ""
        if name:
            with self._cache_lock:
                self._name_cache[serial] = name
            return name
        return None

    def get_fastboot_product(self, serial: str, force: bool = False) -> Optional[str]:
        """Read the product name via `getvar` while in fastboot (cached)."""
        with self._cache_lock:
            if serial in self._name_cache:
                return self._name_cache[serial]
            if not force:
                last = self._fb_attempt.get(serial)
                if last is not None and (time.monotonic() - last) < NAME_RETRY_BACKOFF:
                    return None
            self._fb_attempt[serial] = time.monotonic()

        ok, output = self._fastboot(serial, "getvar", "product",
                                    timeout=SCAN_TIMEOUT_SECONDS)
        if not ok:
            return None
        for line in output.splitlines():
            line = line.strip()
            if line.lower().startswith("product:"):
                name = line.split(":", 1)[1].strip()
                if name:
                    with self._cache_lock:
                        self._name_cache[serial] = name
                    return name
        return None

    # ---------------- device operations ---------------- #
    # Uniform signature: (serial, progress_cb, log_cb) -> (success, output)

    @staticmethod
    def _noop(_msg: str) -> None:
        return None

    def reboot_bootloader(
        self,
        serial: str,
        progress_cb: Optional[Callable[[int], None]] = None,
        log_cb: Optional[Callable[[str], None]] = None,
    ) -> Tuple[bool, str]:
        """Reboot a device from ADB into the bootloader."""
        log = log_cb or self._noop
        log(f"{serial}: rebooting to Fastboot...")
        ok, output = self._adb(serial, "reboot", "bootloader")
        if ok:
            log(f"{serial}: bootloader reboot command sent")
        return ok, output

    def reboot_recovery(
        self,
        serial: str,
        progress_cb: Optional[Callable[[int], None]] = None,
        log_cb: Optional[Callable[[str], None]] = None,
    ) -> Tuple[bool, str]:
        """Reboot a device into Recovery, adapting to its current mode.

        The original implementation ran an unbounded `adb wait-for-device` on
        the Qt GUI thread -- that was the direct cause of the "Not Responding"
        freeze. Its command string also carried a stray trailing quote, and the
        `-s` selector was appended after the subcommand, so the ADB path could
        never succeed. This version dispatches on the current mode and replaces
        the unbounded wait with a bounded poll.
        """
        log = log_cb or self._noop
        state = self.get_device_state(serial)
        log(f"{serial}: current mode is {MODE_LABEL.get(state, state)}")

        if state == "Fastboot":
            ok, output = self._fastboot(serial, "reboot", "recovery",
                                        timeout=CMD_TIMEOUT_SECONDS)
            if not ok:
                return False, ("'fastboot reboot recovery' failed: "
                               + output.strip())
            log(f"{serial}: Fastboot -> Recovery command sent")

            ok_wait, wait_detail = self._wait_for_adb(serial, RECOVERY_WAIT_SECONDS)
            if ok_wait:
                log(f"{serial}: ADB is back online ({wait_detail}), confirming recovery")
                self._adb(serial, "reboot", "recovery")
            else:
                log(f"{serial}: ADB did not come back within {RECOVERY_WAIT_SECONDS}s; "
                    f"the device is probably booting into Recovery "
                    f"(normal for a stock recovery)")
            return True, output

        if state in ("ADB", "Recovery"):
            ok, output = self._adb(serial, "reboot", "recovery")
            if ok:
                log(f"{serial}: recovery reboot command sent")
            return ok, output

        return False, (f"device {serial} is not usable right now "
                       f"({MODE_LABEL.get(state, state)}); make sure it is connected "
                       f"and that USB debugging has been authorised")

    def _wait_for_adb(self, serial: str, timeout: int) -> Tuple[bool, str]:
        """Bounded poll for a device to reappear over ADB.

        Replaces the unbounded `adb wait-for-device` used previously.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            states = self.list_adb_devices()
            if serial in states:
                return True, f"{serial} / {states[serial]}"
            # Some models expose a different serial in adb than in fastboot;
            # in a single-device setup we can safely adopt the only candidate.
            if len(states) == 1:
                only = next(iter(states))
                return True, f"{only} (serial changed)"
            time.sleep(1.0)
        return False, ""

    def reboot_system(
        self,
        serial: str,
        progress_cb: Optional[Callable[[int], None]] = None,
        log_cb: Optional[Callable[[str], None]] = None,
    ) -> Tuple[bool, str]:
        """Reboot into the system from fastboot."""
        log = log_cb or self._noop
        log(f"{serial}: rebooting into the system...")
        return self._fastboot(serial, "reboot", timeout=CMD_TIMEOUT_SECONDS)

    def flash_recovery(
        self,
        serial: str,
        progress_cb: Optional[Callable[[int], None]] = None,
        log_cb: Optional[Callable[[str], None]] = None,
    ) -> Tuple[bool, str]:
        """Flash recovery.img and splash.img."""
        log = log_cb or self._noop

        recovery_path = os.path.join(self.download_dir, "recovery.img")
        splash_path = os.path.join(self.download_dir, "splash.img")
        missing = [p for p in (recovery_path, splash_path) if not os.path.exists(p)]
        if missing:
            return False, ("missing image file(s): "
                           + ", ".join(os.path.basename(p) for p in missing))

        state = self.get_device_state(serial)
        if state != "Fastboot":
            return False, (f"device is in {MODE_LABEL.get(state, state)}; flashing "
                           f"requires Fastboot mode -- run 'Reboot to Bootloader' first")

        if progress_cb:
            progress_cb(5)
        log(f"{serial}: flashing recovery.img...")
        ok, out1 = self._run_stream(
            [self.fastboot, "-s", serial, "flash", "recovery", recovery_path],
            timeout=FLASH_TIMEOUT_SECONDS,
        )
        if not ok:
            return False, f"flashing recovery.img failed: {out1.strip()[-800:]}"

        if progress_cb:
            progress_cb(50)
        log(f"{serial}: flashing splash.img...")
        ok2, out2 = self._run_stream(
            [self.fastboot, "-s", serial, "flash", "splash", splash_path],
            timeout=FLASH_TIMEOUT_SECONDS,
        )
        if not ok2:
            return False, f"flashing splash.img failed: {out2.strip()[-800:]}"

        if progress_cb:
            progress_cb(100)
        log(f"{serial}: images flashed")
        return True, out1 + out2

    @staticmethod
    def _parse_sideload_percent(line: str) -> Optional[int]:
        match = re.search(r"\(~?\s*(\d+)%\)", line)
        if match:
            return int(match.group(1))
        match = re.search(r"(\d+)%", line)
        return int(match.group(1)) if match else None

    def sideload_software(
        self,
        serial: str,
        progress_cb: Optional[Callable[[int], None]] = None,
        log_cb: Optional[Callable[[str], None]] = None,
    ) -> Tuple[bool, str]:
        """Sideload software.zip."""
        log = log_cb or self._noop
        software_path = os.path.join(self.download_dir, "software.zip")
        if not os.path.exists(software_path):
            return False, "missing file: software.zip"

        log(f"{serial}: sideloading software.zip "
            f"(large file, do not unplug the cable)...")

        def on_line(line: str) -> None:
            if progress_cb is None:
                return
            percent = self._parse_sideload_percent(line)
            if percent is not None:
                progress_cb(percent)

        ok, output = self._run_stream(
            [self.adb, "-s", serial, "sideload", software_path],
            timeout=SIDELOAD_TIMEOUT_SECONDS,
            on_line=on_line,
        )
        if ok and progress_cb:
            progress_cb(100)
        return ok, output


# --------------------------------------------------------------------------- #
# Background threads
# --------------------------------------------------------------------------- #

class DeviceTaskWorker(QThread):
    """Runs one device task off the GUI thread and reports back via signals.

    Task signature: task(serial, progress_cb, log_cb) -> (success, output)
    """

    progress = pyqtSignal(str, int)           # serial, percent
    message = pyqtSignal(str, str)            # serial, log text
    finished_op = pyqtSignal(str, bool, str)  # serial, success, output

    def __init__(self, serial: str, task: Callable, parent=None) -> None:
        super().__init__(parent)
        self.serial = serial
        self._task = task

    def run(self) -> None:  # noqa: D102
        try:
            success, output = self._task(
                self.serial,
                lambda percent: self.progress.emit(self.serial, int(percent)),
                lambda msg: self.message.emit(self.serial, str(msg)),
            )
        except Exception as exc:  # noqa: BLE001 - every failure must reach the GUI
            success, output = False, f"{type(exc).__name__}: {exc}"
        self.finished_op.emit(self.serial, bool(success), output or "")


class NetworkWorker(QThread):
    """Runs one short server check off the GUI thread."""

    done = pyqtSignal(object, object)  # result, DownloadError or None

    def __init__(self, task: Callable[[], Any], parent=None) -> None:
        super().__init__(parent)
        self._task = task

    def run(self) -> None:  # noqa: D102
        result, error = None, None
        try:
            result = self._task()
        except parts.DownloadError as exc:
            error = exc
        except Exception as exc:  # noqa: BLE001 - every failure must reach the GUI
            error = parts.DownloadError(f"Unexpected error ({type(exc).__name__}).")
        self.done.emit(result, error)


class DownloadWorker(QThread):
    """Downloads the flash files in the background.

    Writes to a `.part` file first and then swaps it in atomically, so an
    interrupted download can never leave a truncated image behind.
    """

    message = pyqtSignal(str, str)   # text, level
    progress = pyqtSignal(int)       # overall percent
    finished_all = pyqtSignal(bool)  # all downloads succeeded
    login_rejected = pyqtSignal(str)  # reason; emitted after finished_all

    def __init__(self, files: Dict[str, str], download_dir: str,
                 login: Optional[parts.Login] = None, parent=None) -> None:
        super().__init__(parent)
        self._files = files
        self._download_dir = download_dir
        self._login = login
        self._cancel = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()

    def run(self) -> None:  # noqa: D102
        names = list(self._files.items())
        all_ok = True
        for index, (filename, url) in enumerate(names):
            if self._cancel.is_set():
                self.message.emit("Download cancelled", "notice")
                self.finished_all.emit(False)
                return

            target = os.path.join(self._download_dir, filename)
            self.message.emit(f"Downloading {filename}...", "progress")
            last_percent = -1

            def on_progress(done: int, total: int) -> None:
                nonlocal last_percent
                if total <= 0:
                    return
                percent = done * 100 // total
                # Report every 10% to avoid signal/log churn.
                if percent >= last_percent + 10 or (percent == 100 != last_percent):
                    last_percent = percent
                    self.progress.emit(
                        int((index + percent / 100.0) / len(names) * 100)
                    )
                    self.message.emit(
                        f"  {filename}: {percent}% "
                        f"({human_size(done)} / {human_size(total)})",
                        "progress",
                    )

            try:
                parts.download_file(url, target, self._login, on_progress,
                                    self._cancel.is_set)
                self.message.emit(
                    f"{filename} downloaded ({human_size(os.path.getsize(target))})",
                    "success",
                )
            except parts.LoginRejected as exc:
                self.message.emit(f"Download stopped: {exc}", "error")
                self.finished_all.emit(False)
                self.login_rejected.emit(str(exc))
                return
            except parts.DownloadCancelled:
                all_ok = False  # the next loop turn or the end reports it
            except parts.DownloadError as exc:
                all_ok = False
                self.message.emit(f"{filename} download failed: {exc}", "error")
            except Exception as exc:  # noqa: BLE001 - the GUI must always hear back
                all_ok = False
                self.message.emit(
                    f"{filename} download failed ({type(exc).__name__})", "error")

        self.progress.emit(100)
        self.finished_all.emit(all_ok)


class DeviceDetectorThread(QThread):
    """Polls ADB / Fastboot in the background and only reports real changes."""

    devices_changed = pyqtSignal(dict)  # {serial: (model, mode)}

    def __init__(
        self,
        device_manager: DeviceManager,
        busy_check: Optional[Callable[[str], bool]] = None,
        interval: float = SCAN_INTERVAL_SECONDS,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.device_manager = device_manager
        self._busy_check = busy_check or (lambda _serial: False)
        self._interval = interval
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        # Start at None so the very first scan always publishes a snapshot
        # (including the "no devices" case).
        self._last_snapshot: Optional[Dict[str, Tuple[str, str]]] = None

    def request_scan(self) -> None:
        """Ask for an immediate scan (used by the Refresh Devices button)."""
        self._wake_event.set()

    def stop(self, timeout_ms: int = 5000) -> None:
        """Stop the thread and make sure it really exits.

        If it does not exit in time (e.g. it is blocked in a read-only call),
        terminate it: this only runs on the application exit path, where a hard
        stop is preferable to "QThread: Destroyed while thread is still
        running" aborting the process.
        """
        self._stop_event.set()
        self._wake_event.set()
        if not self.wait(timeout_ms):
            self.terminate()
            self.wait(1000)

    def run(self) -> None:  # noqa: D102
        while not self._stop_event.is_set():
            try:
                snapshot = self._scan_once()
            except Exception:  # noqa: BLE001 - polling must never die
                snapshot = dict(self._last_snapshot or {})

            if snapshot != self._last_snapshot:
                self._last_snapshot = snapshot
                self.devices_changed.emit(snapshot)

            self._wake_event.wait(self._interval)
            self._wake_event.clear()

    def _scan_once(self) -> Dict[str, Tuple[str, str]]:
        """Run one scan cycle.

        The model name is looked up once per device instead of on every cycle,
        and devices that are busy flashing are skipped so that polling never
        competes with an operation for the adb/fastboot channel.
        """
        dm = self.device_manager
        snapshot: Dict[str, Tuple[str, str]] = {}

        for serial, status in dm.list_adb_devices().items():
            mode = dm.resolve_mode(status)
            # getprop is only meaningful in ADB / Recovery. In sideload or
            # unauthorised states it always fails, so skip it rather than
            # spawning a doomed subprocess on every scan.
            if mode in ("ADB", "Recovery"):
                model = dm.get_device_name(serial) or "reading..."
            else:
                model = "-"
            snapshot[serial] = (model, mode)

        for serial in dm.list_fastboot_devices():
            if serial in snapshot:
                continue
            model = None
            if not self._busy_check(serial):
                model = dm.get_fastboot_product(serial)
            snapshot[serial] = (model or "reading...", "Fastboot")

        return snapshot


# --------------------------------------------------------------------------- #
# Login dialog
# --------------------------------------------------------------------------- #

class LoginDialog(QDialog):
    """Asks for the download login. Only use this from the GUI thread."""

    def __init__(self, reason: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Download login")

        reason_label = QLabel(reason)
        reason_label.setWordWrap(True)
        self.user_edit = QLineEdit()
        self.password_edit = QLineEdit()
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)

        layout = QFormLayout(self)
        layout.addRow(reason_label)
        layout.addRow("Username", self.user_edit)
        layout.addRow("Password", self.password_edit)
        layout.addRow(self.buttons)

        self.user_edit.textChanged.connect(self._update_ok)
        self.password_edit.textChanged.connect(self._update_ok)
        self._update_ok()

    def _update_ok(self) -> None:
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(
            bool(self.user_edit.text().strip() and self.password_edit.text())
        )

    def login(self) -> parts.Login:
        return parts.Login(self.user_edit.text().strip(), self.password_edit.text())


# --------------------------------------------------------------------------- #
# Main window
# --------------------------------------------------------------------------- #

class ROMInstallerGUI(QMainWindow):
    """Main window of the multi-device ROM installer."""

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Custom ROM Multi-Device Installer")
        self.setGeometry(100, 100, 1240, 820)

        self.device_manager = DeviceManager()
        self.selected_devices: set[str] = set()
        self.device_progress: Dict[str, QProgressBar] = {}
        self._busy_devices: set[str] = set()
        self._workers: Dict[str, DeviceTaskWorker] = {}
        self._worker_pool: List[QThread] = []
        self._progress_log_last: Dict[str, int] = {}
        self._download_worker: Optional[DownloadWorker] = None
        self._closing = False

        self.setup_ui()
        self.start_device_detector()
        self.log("Application started, scanning for devices...", "info")
        self.log("[IMPORTANT] Enable 'USB debugging' on the phone and tap "
                 "'Allow' on the authorisation prompt.", "notice")
        self.start_update_check()

    # ---------------- UI construction ---------------- #

    def setup_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)

        button_style = (
            "QPushButton { padding: 8px; font-size: 12px; min-height: 32px; "
            "text-align: left; }"
        )

        # ---- left: device list ---- #
        self.device_table = QTableWidget(0, 5)
        self.device_table.setHorizontalHeaderLabels(
            ["Select", "Serial", "Model", "State", "Progress"]
        )
        header = self.device_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.device_table.verticalHeader().setVisible(False)
        self.device_table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self.device_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)

        left_layout = QVBoxLayout()
        left_label = QLabel("Connected Devices")
        left_label.setStyleSheet("font-weight: bold; font-size: 13px;")
        left_layout.addWidget(left_label)
        left_layout.addWidget(self.device_table, 1)

        left_panel = QWidget()
        left_panel.setLayout(left_layout)

        # ---- right: action buttons ---- #
        right_layout = QVBoxLayout()
        right_layout.setSpacing(8)

        group_device = QGroupBox("Device Actions")
        group_device_layout = QVBoxLayout()
        group_device_layout.setSpacing(6)

        self.btn_reboot_bootloader = self._make_button(
            "🔄 Reboot to Bootloader", button_style, self.on_reboot_bootloader
        )
        self.btn_flash_recovery = self._make_button(
            "⚡ Flash Recovery", button_style, self.on_flash_recovery
        )
        self.btn_reboot_recovery = self._make_button(
            "↩️ Reboot to Recovery", button_style, self.on_reboot_recovery
        )
        self.btn_sideload = self._make_button(
            "📦 Sideload Software", button_style, self.on_sideload
        )

        for btn in (
            self.btn_reboot_bootloader,
            self.btn_flash_recovery,
            self.btn_reboot_recovery,
            self.btn_sideload,
        ):
            group_device_layout.addWidget(btn)
        group_device.setLayout(group_device_layout)

        group_file = QGroupBox("Files & Refresh")
        group_file_layout = QVBoxLayout()
        group_file_layout.setSpacing(6)

        self.btn_refresh = self._make_button(
            "🔍 Refresh Devices", button_style, self.on_refresh_devices
        )
        self.btn_update_files = self._make_button(
            "📥 Update Files", button_style, self.on_update_files
        )
        self.btn_change_login = self._make_button(
            "🔑 Change Download Login", button_style, self.on_change_login
        )
        group_file_layout.addWidget(self.btn_refresh)
        group_file_layout.addWidget(self.btn_update_files)
        group_file_layout.addWidget(self.btn_change_login)
        group_file.setLayout(group_file_layout)

        right_layout.addWidget(group_device)
        right_layout.addWidget(group_file)
        right_layout.addStretch(1)

        right_panel = QWidget()
        right_panel.setLayout(right_layout)
        right_panel.setMaximumWidth(260)

        top_layout = QHBoxLayout()
        top_layout.addWidget(left_panel, 1)
        top_layout.addWidget(right_panel, 0)

        # ---- bottom: status log ---- #
        log_header = QHBoxLayout()
        log_label = QLabel("Status Log")
        log_label.setStyleSheet("font-weight: bold; font-size: 13px;")
        self.global_progress = QProgressBar()
        self.global_progress.setMaximumWidth(260)
        self.global_progress.setVisible(False)
        log_header.addWidget(log_label)
        log_header.addStretch(1)
        log_header.addWidget(self.global_progress)

        self.log_text = QTextEdit()
        self.log_text.setReadOnly(True)
        self.log_text.setMaximumHeight(220)
        self.log_text.setFont(QFont("Consolas", 9))
        # Cap the paragraph count: a long session can no longer slow down
        # rendering through an ever-growing document.
        self.log_text.document().setMaximumBlockCount(MAX_LOG_BLOCKS)

        bottom_layout = QVBoxLayout()
        bottom_layout.addLayout(log_header)
        bottom_layout.addWidget(self.log_text)

        full_layout = QVBoxLayout(central)
        full_layout.addLayout(top_layout, 1)
        full_layout.addLayout(bottom_layout, 0)

        self.statusBar().showMessage("Ready")
        self._refresh_status_bar()

    @staticmethod
    def _make_button(text: str, style: str, slot: Callable) -> QPushButton:
        btn = QPushButton(text)
        btn.setStyleSheet(style)
        btn.clicked.connect(slot)
        return btn

    # ---------------- logging ---------------- #

    def log(self, message: str, level: str = "info") -> None:
        """Append one colour-coded message to the log panel."""
        color = LOG_COLORS.get(level, LOG_COLORS["info"])
        weight = "bold" if level in LOG_BOLD_LEVELS else "normal"
        safe = html.escape(str(message)).replace("\n", "<br>")
        stamp = time.strftime("%H:%M:%S")
        self.log_text.append(
            f'<span style="color:#9E9E9E;">[{stamp}]</span> '
            f'<span style="color:{color}; font-weight:{weight};">{safe}</span>'
        )
        scrollbar = self.log_text.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def _append_from_worker(self, _serial: str, message: str) -> None:
        self.log(message, "info")

    # ---------------- device polling ---------------- #

    def start_device_detector(self) -> None:
        self.detector_thread = DeviceDetectorThread(
            self.device_manager,
            busy_check=lambda serial: serial in self._busy_devices,
        )
        self.detector_thread.devices_changed.connect(self.update_device_table)
        self.detector_thread.start()

    def update_device_table(self, devices: Dict[str, Tuple[str, str]]) -> None:
        """Refresh the table incrementally (O(n)).

        Replaces the previous nested traversal, which rebuilt row lookups on
        every scan and grew quadratically with the device count.
        """
        current_serials = set(devices)

        # 1) drop rows for devices that went away (reverse order: index safe)
        for row in range(self.device_table.rowCount() - 1, -1, -1):
            item = self.device_table.item(row, 1)
            if item is None:
                self.device_table.removeRow(row)
                continue
            serial = item.text()
            if serial not in current_serials:
                self.device_table.removeRow(row)
                self.selected_devices.discard(serial)
                self.device_progress.pop(serial, None)
                self._progress_log_last.pop(serial, None)
                self.log(f"Device disconnected: {serial}", "notice")

        # 2) build a serial -> row index
        row_of_serial: Dict[str, int] = {}
        for row in range(self.device_table.rowCount()):
            item = self.device_table.item(row, 1)
            if item is not None:
                row_of_serial[item.text()] = row

        # 3) update in place, or append new rows
        for serial, (model, mode) in devices.items():
            row = row_of_serial.get(serial)
            if row is None:
                row = self.device_table.rowCount()
                self.device_table.insertRow(row)
                row_of_serial[serial] = row
                self._create_row(row, serial)
            self._update_row(row, model, mode)

        self._refresh_status_bar()

    def _create_row(self, row: int, serial: str) -> None:
        checkbox = QCheckBox()
        checkbox.stateChanged.connect(
            lambda state, s=serial: self.on_device_selected(s, state)
        )
        self.device_table.setCellWidget(row, 0, checkbox)

        serial_item = QTableWidgetItem(serial)
        serial_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
        self.device_table.setItem(row, 1, serial_item)

        model_item = QTableWidgetItem("reading...")
        self.device_table.setItem(row, 2, model_item)

        state_item = QTableWidgetItem("-")
        self.device_table.setItem(row, 3, state_item)

        progress_bar = QProgressBar()
        progress_bar.setValue(0)
        progress_bar.setTextVisible(True)
        self.device_table.setCellWidget(row, 4, progress_bar)
        self.device_progress[serial] = progress_bar

    def _update_row(self, row: int, model: str, mode: str) -> None:
        model_item = self.device_table.item(row, 2)
        if model_item is not None and model_item.text() != model:
            model_item.setText(model)

        state_item = self.device_table.item(row, 3)
        if state_item is not None and state_item.text() != mode:
            state_item.setText(mode)
            state_item.setForeground(QColor(MODE_COLORS.get(mode, "#3A3A3A")))

    def _refresh_status_bar(self) -> None:
        total = self.device_table.rowCount()
        selected = len(self.selected_devices)
        busy = len(self._busy_devices)
        text = f"Connected: {total}   |   Selected: {selected}"
        if busy:
            text += f"   |   Running: {busy}"
        self.statusBar().showMessage(text)

    def on_device_selected(self, serial: str, state: int) -> None:
        if state == Qt.CheckState.Checked.value:
            self.selected_devices.add(serial)
            self.log(f"Selected device: {serial}", "info")
        else:
            self.selected_devices.discard(serial)
            self.log(f"Deselected device: {serial}", "info")
        self._refresh_status_bar()

    # ---------------- progress ---------------- #

    def set_device_progress(self, serial: str, percent: int) -> None:
        bar = self.device_progress.get(serial)
        if bar is None:
            return
        try:
            bar.setValue(max(0, min(100, int(percent))))
        except RuntimeError:  # widget was destroyed together with its row
            self.device_progress.pop(serial, None)

    def _on_progress(self, serial: str, percent: int) -> None:
        self.set_device_progress(serial, percent)
        last = self._progress_log_last.get(serial, -1)
        if percent == 100 or percent - last >= 10:
            self._progress_log_last[serial] = percent
            self.log(f"  {serial}: {percent}%", "progress")

    # ---------------- background task dispatch ---------------- #

    def _require_selection(self) -> bool:
        if not self.selected_devices:
            QMessageBox.warning(self, "No Device",
                                "Please select at least one device first.")
            return False
        return True

    def _start_device_task(self, serial: str, task: Callable,
                           kind: str, label: str) -> None:
        """Hand one device operation to a background thread and return at once."""
        if serial in self._busy_devices:
            self.log(f"{serial}: another operation is already running, skipped",
                     "notice")
            return

        self._busy_devices.add(serial)
        self._progress_log_last[serial] = -1
        self.set_device_progress(serial, 0)
        self.log(f"{serial}: {label} started...", "progress")

        worker = DeviceTaskWorker(serial, task, parent=self)
        worker.progress.connect(self._on_progress)
        worker.message.connect(self._append_from_worker)
        worker.finished_op.connect(
            lambda s, ok, out, k=kind, lb=label: self._on_task_finished(s, ok, out, k, lb)
        )
        worker.finished.connect(lambda w=worker: self._release_worker(w))

        self._workers[serial] = worker
        self._worker_pool.append(worker)
        worker.start()
        self._refresh_status_bar()

    def _release_worker(self, worker: QThread) -> None:
        if worker in self._worker_pool:
            self._worker_pool.remove(worker)
        worker.deleteLater()

    def _on_task_finished(self, serial: str, success: bool, output: str,
                          kind: str, label: str) -> None:
        self._busy_devices.discard(serial)
        self._workers.pop(serial, None)

        if success:
            if kind in ("flash", "sideload"):
                self.set_device_progress(serial, 100)
            self.log(f"{serial}: {label} finished", "success")
        else:
            self.set_device_progress(serial, 0)
            detail = (output or "").strip()
            if len(detail) > 600:
                detail = detail[:600] + "... (output truncated)"
            self.log(f"{serial}: {label} failed -- {detail or 'no output'}", "error")

        if kind == "sideload" and success:
            self.log("[IMPORTANT] Now select 'Reboot System Now' on the phone's "
                     "Recovery screen to finish.", "notice")
        self._refresh_status_bar()

    # ---------------- button slots ---------------- #

    def on_reboot_bootloader(self) -> None:
        if not self._require_selection():
            return
        for serial in sorted(self.selected_devices):
            self._start_device_task(
                serial, self.device_manager.reboot_bootloader,
                "reboot", "Reboot to Bootloader",
            )

    def on_flash_recovery(self) -> None:
        if not self._require_selection():
            return
        self.log("[IMPORTANT] Flashing requires the device to be in Fastboot "
                 "mode; run 'Reboot to Bootloader' first.", "notice")
        for serial in sorted(self.selected_devices):
            self._start_device_task(
                serial, self.device_manager.flash_recovery,
                "flash", "Flash Recovery",
            )

    def on_reboot_recovery(self) -> None:
        if not self._require_selection():
            return
        for serial in sorted(self.selected_devices):
            self._start_device_task(
                serial, self.device_manager.reboot_recovery,
                "reboot", "Reboot to Recovery",
            )

    def on_sideload(self) -> None:
        if not self._require_selection():
            return
        answer = QMessageBox.question(
            self,
            "Confirm",
            "Please confirm the following is already done:\n\n"
            "1. The device is in Recovery mode;\n"
            "2. Factory Reset has been performed;\n"
            "3. 'Apply Update' -> 'Apply from ADB' has been selected.\n\n"
            "Continue with the sideload?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            self.log("Sideload cancelled", "info")
            return

        for serial in sorted(self.selected_devices):
            self._start_device_task(
                serial, self.device_manager.sideload_software,
                "sideload", "Sideload Software",
            )

    def on_refresh_devices(self) -> None:
        self.log("Refreshing device list...", "progress")
        self.detector_thread.request_scan()

    def on_update_files(self) -> None:
        if self._download_worker is not None and self._download_worker.isRunning():
            QMessageBox.warning(self, "Download in progress",
                                "The flash files are still downloading.")
            return

        start = QMessageBox.question(
            self,
            "Update Files",
            "splash.img, recovery.img and software.zip will be downloaded from "
            "updates.simplephone.nl and will overwrite the files of the same "
            "name in the downloads folder.\n\nContinue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if start != QMessageBox.StandardButton.Yes:
            return

        self._update_files()

    def _update_files(self) -> None:
        """Download with the known login, or first find out if one is needed."""
        login = parts.find_login()
        if login is not None:
            self._start_download(login)
        else:
            self._check_login(None, then_download=True)

    def _start_download(self, login: Optional[parts.Login]) -> None:
        self._set_file_buttons(False)
        self.global_progress.setValue(0)
        self.global_progress.setVisible(True)

        self._download_worker = DownloadWorker(
            UPDATE_FILES, self.device_manager.download_dir, login, parent=self
        )
        self._download_worker.message.connect(self.log)
        self._download_worker.progress.connect(self.global_progress.setValue)
        self._download_worker.finished_all.connect(self._on_download_finished)
        self._download_worker.login_rejected.connect(self._on_download_login_rejected)
        self._download_worker.start()

    def _on_download_finished(self, success: bool) -> None:
        self.global_progress.setVisible(False)
        self._set_file_buttons(True)
        if success:
            self.log("All flash files updated", "success")
        else:
            self.log("Not all flash files were updated, see the log above", "error")

    def _on_download_login_rejected(self, reason: str) -> None:
        self._ask_login(reason, then_download=True)

    def _set_file_buttons(self, enabled: bool) -> None:
        self.btn_update_files.setEnabled(enabled)
        self.btn_change_login.setEnabled(enabled)

    # ---------------- download login ---------------- #

    def _run_network(self, task: Callable[[], Any],
                     on_done: Callable[[Any, Any], None]) -> None:
        worker = NetworkWorker(task, parent=self)
        worker.done.connect(on_done)
        worker.finished.connect(lambda w=worker: self._release_worker(w))
        self._worker_pool.append(worker)
        worker.start()

    def on_change_login(self) -> None:
        # The server has to ask for a login, or a new one cannot be verified.
        self._check_login(None, then_download=False)

    def _check_login(self, login: Optional[parts.Login], then_download: bool) -> None:
        self._set_file_buttons(False)
        self.log("Checking the download login...", "progress")
        self._run_network(
            lambda: parts.check_login(login),
            lambda _result, error: self._on_login_checked(login, then_download, error),
        )

    def _on_login_checked(self, login: Optional[parts.Login], then_download: bool,
                          error: Optional[parts.DownloadError]) -> None:
        self._set_file_buttons(True)
        if self._closing:
            return
        if isinstance(error, parts.LoginRejected):
            if login is not None:
                self.log(str(error), "error")
            self._ask_login(str(error), then_download)
            return
        if error is not None:
            self.log(f"The download login could not be checked: {error}", "error")
            return

        if login is not None:
            if parts.save_login(login):
                self.log("Download login accepted and stored", "success")
            else:
                self.log("Download login accepted, but it could not be stored; "
                         "you will be asked again next time", "notice")
        if then_download:
            self._start_download(login)
        elif login is not None:
            self.start_update_check()
        else:
            QMessageBox.information(
                self, "Download login",
                "The server does not ask for a login at the moment, so a new "
                "login cannot be verified. Nothing was changed.")

    def _ask_login(self, reason: str, then_download: bool) -> None:
        if self._closing:
            return
        if parts.login_from_env() is not None:
            reason += (f"\n\nNote: {parts.ENV_USER} and {parts.ENV_PASS} are set and "
                       f"are always used first. Correct or remove them as well.")
        dialog = LoginDialog(reason, self)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        login = dialog.login() if accepted else None
        dialog.deleteLater()
        if login is None:
            self.log("No new login entered", "info")
            return
        self._check_login(login, then_download)

    # ---------------- update check ---------------- #

    def start_update_check(self) -> None:
        """Look for new files in the background; this never downloads anything."""
        login = parts.find_login()
        download_dir = self.device_manager.download_dir
        self._run_network(
            lambda: parts.check_for_updates(download_dir, login),
            self._on_updates_checked,
        )

    def _on_updates_checked(self, result: Any,
                            error: Optional[parts.DownloadError]) -> None:
        if self._closing:
            return
        if error is not None:
            hint = (" Use 'Change Download Login' to enter it."
                    if isinstance(error, parts.LoginRejected) else "")
            self.log(f"Could not check for new files: {error}{hint}", "notice")
            return
        new, problems = result
        for problem in problems:
            self.log(f"Could not check {problem}", "notice")
        if not new:
            if not problems:
                self.log("The flash files are up to date", "info")
            return

        names = ", ".join(new)
        self.log(f"New files available: {names}", "notice")
        # Do not interrupt a download, a login check or another open dialog.
        if (not self.btn_update_files.isEnabled()
                or QApplication.activeModalWidget() is not None):
            return
        answer = QMessageBox.question(
            self, "New files available",
            f"New files are available on the server:\n\n{names}\n\n"
            f"Download all flash files now? This replaces the files in the "
            f"downloads folder.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self._update_files()

    # ---------------- shutdown ---------------- #

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt naming convention
        if self._busy_devices:
            answer = QMessageBox.question(
                self,
                "Confirm exit",
                f"{len(self._busy_devices)} device operation(s) are still running. "
                f"Forcing exit may interrupt a flash and corrupt the device.\n\n"
                f"Exit anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return

        self._closing = True
        if self._download_worker is not None:
            self._download_worker.cancel()
            if (self._download_worker.isRunning()
                    and not self._download_worker.wait(3000)):
                self._download_worker.terminate()
                self._download_worker.wait(1000)

        self.detector_thread.stop()

        # Bounded wait; anything still running is terminated on the exit path
        # so that "QThread: Destroyed while thread is still running" cannot
        # abort the process.
        for worker in list(self._worker_pool):
            try:
                if worker.isRunning() and not worker.wait(5000):
                    worker.terminate()
                    worker.wait(1000)
            except RuntimeError:
                pass

        event.accept()


def main() -> None:
    """Application entry point."""
    ensure_directories()
    app = QApplication(sys.argv)
    app.setApplicationName("Custom ROM Multi-Device Installer")
    window = ROMInstallerGUI()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
