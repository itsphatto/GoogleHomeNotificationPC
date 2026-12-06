"""Desktop window for Google Home Notification Center (builds into GoogleHomeNotify.exe).

Start/stop the watcher, pick the speaker, send a test message, and turn
"start with Windows" on or off with one checkbox.

    python gui.py               # open the window
    python gui.py --minimized   # used by auto-start: open minimized and start watching
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import os
import queue
import sys
import threading
import tkinter as tk
import winreg
from pathlib import Path
from tkinter import messagebox, scrolledtext, ttk

import pychromecast

import notify_home as nh

APP_NAME = "GoogleHomeNotify"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
OLD_STARTUP_LNK = Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs\Startup\GoogleHomeNotify.lnk"


# --------------------------------------------------------------------------- autostart

def autostart_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --minimized'
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    return f'"{pythonw}" "{Path(__file__).resolve()}" --minimized'


def autostart_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, APP_NAME)
            return True
    except OSError:
        return OLD_STARTUP_LNK.exists()


def set_autostart(on: bool) -> None:
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, autostart_command())
        else:
            try:
                winreg.DeleteValue(k, APP_NAME)
            except FileNotFoundError:
                pass
    # The old install_autostart.bat shortcut would start a second copy; remove it either way.
    if OLD_STARTUP_LNK.exists():
        OLD_STARTUP_LNK.unlink()


# --------------------------------------------------------------------------- helpers

def already_running() -> bool:
    ctypes.windll.kernel32.CreateMutexW(None, False, f"Local\\{APP_NAME}")
    return ctypes.windll.kernel32.GetLastError() == 183  # ERROR_ALREADY_EXISTS


class QueueLogHandler(logging.Handler):
    def __init__(self, q: queue.Queue):
        super().__init__()
        self.q = q

    def emit(self, record):
        self.q.put(self.format(record))


def save_config(cfg: dict) -> None:
    nh.CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


# --------------------------------------------------------------------------- window

class App:
    def __init__(self, root: tk.Tk, minimized: bool):
        self.root = root
        self.cfg = nh.load_config()
        self.speaker: nh.Speaker | None = None
        self.server_started = False
        self.stop_event = threading.Event()
        self.watch_thread: threading.Thread | None = None
        self.log_q: queue.Queue[str] = queue.Queue()

        self._setup_logging()
        self._build()
        self.root.after(200, self._tick)

        if minimized:
            self.root.iconify()
            self.start()

    # ---- ui
    def _build(self):
        r = self.root
        r.title("Google Home Notifications")
        r.geometry("560x440")
        r.minsize(460, 360)
        pad = {"padx": 10, "pady": 4}

        top = ttk.Frame(r)
        top.pack(fill="x", **pad)
        self.status = ttk.Label(top, text="● Stopped", foreground="gray", font=("Segoe UI", 12, "bold"))
        self.status.pack(side="left")
        self.toggle_btn = ttk.Button(top, text="Start", command=self.toggle, width=10)
        self.toggle_btn.pack(side="right")

        dev = ttk.LabelFrame(r, text="Speaker")
        dev.pack(fill="x", **pad)
        self.device = tk.StringVar(value=self.cfg["device_name"])
        self.device_box = ttk.Combobox(dev, textvariable=self.device, values=[self.cfg["device_name"]])
        self.device_box.pack(side="left", fill="x", expand=True, padx=6, pady=6)
        self.find_btn = ttk.Button(dev, text="Find speakers", command=self.find_devices)
        self.find_btn.pack(side="left", padx=3)
        ttk.Button(dev, text="Test", command=self.test).pack(side="left", padx=(3, 6))

        self.autostart = tk.BooleanVar(value=autostart_enabled())
        if self.autostart.get():
            try:
                set_autostart(True)  # refresh the path in case the .exe was moved
            except OSError:
                pass
        ttk.Checkbutton(
            r, text="Start automatically when I sign in to Windows",
            variable=self.autostart, command=self.on_autostart,
        ).pack(anchor="w", **pad)

        self.log_box = scrolledtext.ScrolledText(r, height=14, state="disabled", font=("Consolas", 9))
        self.log_box.pack(fill="both", expand=True, **pad)

        ttk.Label(r, text=f"Settings: {nh.CONFIG_PATH}", foreground="gray").pack(anchor="w", padx=10, pady=(0, 8))

    def _setup_logging(self):
        fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S")
        qh = QueueLogHandler(self.log_q)
        qh.setFormatter(fmt)
        fh = logging.FileHandler(nh.LOG_PATH, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        nh.log.setLevel(logging.INFO)
        nh.log.addHandler(qh)
        nh.log.addHandler(fh)

    def _tick(self):
        while not self.log_q.empty():
            line = self.log_q.get_nowait()
            self.log_box.configure(state="normal")
            self.log_box.insert("end", line + "\n")
            self.log_box.see("end")
            self.log_box.configure(state="disabled")
        running = self.watch_thread is not None and self.watch_thread.is_alive()
        self.status.configure(text="● Running" if running else "● Stopped",
                              foreground="green" if running else "gray")
        self.toggle_btn.configure(text="Stop" if running else "Start")
        self.root.after(200, self._tick)

    # ---- actions
    def _apply_device(self):
        name = self.device.get().strip()
        if name and name != self.cfg["device_name"]:
            self.cfg["device_name"] = name
            save_config(self.cfg)
            if self.speaker:
                self.speaker._drop()

    def _ensure_speaker(self) -> nh.Speaker:
        self._apply_device()
        if not self.server_started:
            nh.start_audio_server(self.cfg["http_port"])
            self.server_started = True
        if self.speaker is None:
            self.speaker = nh.Speaker(self.cfg)
        return self.speaker

    def toggle(self):
        if self.watch_thread and self.watch_thread.is_alive():
            self.stop_event.set()
            self.toggle_btn.configure(state="disabled")
            self.root.after(1500, lambda: self.toggle_btn.configure(state="normal"))
        else:
            self.start()

    def start(self):
        try:
            speaker = self._ensure_speaker()
        except OSError as exc:
            messagebox.showerror("Can't start", f"Port {self.cfg['http_port']} is busy: {exc}")
            return
        self.stop_event = threading.Event()
        self.watch_thread = threading.Thread(
            target=lambda: asyncio.run(nh.watch(self.cfg, speaker, self.stop_event)), daemon=True)
        self.watch_thread.start()

    def test(self):
        try:
            self._ensure_speaker().say("This is a test from your PC.")
        except OSError as exc:
            messagebox.showerror("Can't test", str(exc))

    def find_devices(self):
        self.find_btn.configure(state="disabled", text="Searching...")

        def work():
            names = []
            try:
                casts, browser = pychromecast.get_chromecasts(timeout=8)
                browser.stop_discovery()
                names = sorted(c.cast_info.friendly_name for c in casts)
            except Exception as exc:
                nh.log.warning("Search failed: %s", exc)
            self.root.after(0, lambda: self._found(names))

        threading.Thread(target=work, daemon=True).start()

    def _found(self, names):
        self.find_btn.configure(state="normal", text="Find speakers")
        if not names:
            nh.log.info("No speakers found. Is the PC on the same network as the speaker?")
            return
        nh.log.info("Found: %s", ", ".join(names))
        self.device_box.configure(values=names)
        if self.device.get() not in names:
            self.device.set(names[0])

    def on_autostart(self):
        try:
            set_autostart(self.autostart.get())
            nh.log.info("Start with Windows: %s", "ON" if self.autostart.get() else "OFF")
        except OSError as exc:
            self.autostart.set(not self.autostart.get())
            messagebox.showerror("Couldn't change auto-start", str(exc))


def main():
    if already_running():
        ctypes.windll.user32.MessageBoxW(None, "Google Home Notifications is already running.", APP_NAME, 0x40)
        return
    root = tk.Tk()
    App(root, minimized="--minimized" in sys.argv)
    root.mainloop()


if __name__ == "__main__":
    main()
