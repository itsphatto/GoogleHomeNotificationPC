"""Google Home Notification Center.

Watches Windows toast notifications (Discord, Teams, Outlook, anything that
pops a Windows notification) and speaks them on a Google Home / Nest speaker.

Usage:
    python notify_home.py                 # run the watcher
    python notify_home.py --list          # list Google Home / Cast devices
    python notify_home.py --test "hello"  # speak a test message
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import hashlib
import http.server
import json
import logging
import queue
import socket
import socketserver
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import edge_tts
import pychromecast
from gtts import gTTS
from winrt.windows.ui.notifications import KnownNotificationBindings, NotificationKinds
from winrt.windows.ui.notifications.management import (
    UserNotificationListener,
    UserNotificationListenerAccessStatus,
)

# When packaged as an .exe, keep config/log/audio next to the .exe, not in the temp unpack dir.
ROOT = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
# The app writes its config location here so the Claude voice hook uses the same settings.
CONFIG_POINTER = Path.home() / "AppData" / "Roaming" / "GoogleHomeNotify" / "config_location.txt"
AUDIO_DIR = ROOT / "audio_cache"
LOG_PATH = ROOT / "notify_home.log"

DEFAULT_CONFIG = {
    "device_name": "Bedroom speaker",
    "language": "en",
    "volume": None,
    "message_template": "{body}. From {title}, {app}",
    "speech_speed": 1.25,       # 1.0 = normal
    "voice": "en-GB-RyanNeural",       # male voice ("" = Google's female voice)
    "voice_thai": "th-TH-NiwatNeural",
    "read_body": True,
    "max_chars": 200,
    "allowed_apps": [],
    "blocked_apps": ["Snipping Tool"],
    "per_app_cooldown_seconds": 5,
    "quiet_hours": {"enabled": False, "start": "23:00", "end": "07:00"},
    "poll_interval_seconds": 1.0,
    "http_port": 8765,
    "address_as": "Sir",        # added to the end of every spoken message ("" to turn off)
    "address_as_thai": "ครับท่าน",  # used instead for Thai messages
}

log = logging.getLogger("notify_home")


# --------------------------------------------------------------------------- config

def load_config() -> dict:
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(json.dumps(DEFAULT_CONFIG, indent=2), encoding="utf-8")
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    return cfg


def in_quiet_hours(cfg: dict) -> bool:
    qh = cfg.get("quiet_hours") or {}
    if not qh.get("enabled"):
        return False
    now = datetime.now().strftime("%H:%M")
    start, end = qh.get("start", "23:00"), qh.get("end", "07:00")
    if start <= end:
        return start <= now < end
    return now >= start or now < end  # window crosses midnight


# --------------------------------------------------------------------------- audio server

class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):
        log.debug("HTTP %s " + fmt, self.client_address[0], *args)


def local_ip_towards(host: str) -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((host, 8009))
        return s.getsockname()[0]


def start_audio_server(port: int) -> None:
    AUDIO_DIR.mkdir(exist_ok=True)
    handler = functools.partial(_QuietHandler, directory=str(AUDIO_DIR))
    socketserver.ThreadingTCPServer.allow_reuse_address = True
    server = socketserver.ThreadingTCPServer(("0.0.0.0", port), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("Audio server on port %s", port)


# --------------------------------------------------------------------------- speaker

def voice_language(text: str, cfg: dict) -> str:
    """Thai text gets the Thai voice (the English voice can't read it); otherwise use the config language."""
    if cfg.get("auto_thai", True) and any("฀" <= ch <= "๿" for ch in text):
        return "th"
    return cfg["language"]



def with_address(text: str, cfg: dict) -> str:
    """'Opening YouTube.' -> 'Opening YouTube, Sir.' (Thai text gets the Thai form)."""
    thai = any("฀" <= ch <= "๿" for ch in text)
    name = (cfg.get("address_as_thai", "ครับท่าน") if thai else cfg.get("address_as", "Sir")) or ""
    name = name.strip()
    body = text.rstrip()
    if not name or body.lower().rstrip(".!?").endswith(name.lower()):
        return text
    if thai:
        return f"{body} {name}"
    core = body.rstrip(".!?…")
    end = body[len(core):] or "."
    if end.startswith("..."):  # cut-off message: keep the dots, then add the name
        return f"{body} {name}."
    return f"{core}, {name}{end}"


class Speaker:
    """Speaks text on one Google Home. Runs its own worker so messages never overlap."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.cast = None
        self.browser = None
        self.q: queue.Queue[str] = queue.Queue()
        threading.Thread(target=self._worker, daemon=True).start()

    def say(self, text: str) -> None:
        self.q.put(with_address(text, self.cfg))

    def _connect(self):
        if self.cast is not None:
            return self.cast
        name = self.cfg["device_name"]
        log.info("Looking for Google Home '%s'...", name)
        casts, self.browser = pychromecast.get_listed_chromecasts(friendly_names=[name], timeout=15)
        if not casts:
            self.browser.stop_discovery()
            raise RuntimeError(f"Device '{name}' not found. Run with --list to see names.")
        self.cast = casts[0]
        self.cast.wait(timeout=15)
        log.info("Connected to %s (%s)", self.cast.cast_info.friendly_name, self.cast.cast_info.host)
        return self.cast

    def _drop(self):
        try:
            if self.browser:
                self.browser.stop_discovery()
        except Exception:
            pass
        self.cast = None
        self.browser = None

    def _tts_file(self, text: str) -> str:
        lang = voice_language(text, self.cfg)
        voice = self.cfg.get("voice_thai" if lang == "th" else "voice") or ""
        if voice.split("-")[0] == lang.split("-")[0]:
            try:
                return self._cached(f"{voice}|{text}",
                                    lambda p: edge_tts.Communicate(text, voice).save_sync(p))
            except Exception as exc:  # better the wrong voice than silence
                log.warning("Male voice failed, using Google voice: %s", exc)
        return self._cached(f"{lang}|{text}", lambda p: gTTS(text=text, lang=lang).save(p))

    @staticmethod
    def _cached(key: str, synthesize) -> str:
        name = hashlib.sha1(key.encode()).hexdigest()[:16] + ".mp3"
        path = AUDIO_DIR / name
        if not path.exists():
            part = path.with_suffix(".part")  # a failed download must not be cached
            synthesize(str(part))
            part.replace(path)
        return name

    def _play(self, text: str) -> None:
        cast = self._connect()
        filename = self._tts_file(text)
        url = f"http://{local_ip_towards(cast.cast_info.host)}:{self.cfg['http_port']}/{filename}"

        old_volume = None
        if self.cfg.get("volume") is not None:
            old_volume = cast.status.volume_level if cast.status else None
            cast.set_volume(float(self.cfg["volume"]))

        mc = cast.media_controller
        mc.play_media(url, "audio/mpeg", title="PC notification")
        mc.block_until_active(timeout=10)

        # Wait for playback to finish so the next message doesn't cut this one off.
        deadline = time.time() + 60
        started = False
        sped_up = False
        speed = float(self.cfg.get("speech_speed", 1.0))
        while time.time() < deadline:
            state = mc.status.player_state if mc.status else None
            if state in ("PLAYING", "BUFFERING"):
                started = True
                if state == "PLAYING" and not sped_up and speed != 1.0:
                    sped_up = True
                    try:
                        mc.set_playback_rate(speed, timeout=5)
                    except Exception as exc:  # still speaks, just at normal speed
                        log.warning("Could not change speed: %s", exc)
            elif started and state in ("IDLE", "UNKNOWN", None):
                break
            elif not started and time.time() > deadline - 50:
                break  # never reported PLAYING within 10 s; move on
            time.sleep(0.3)

        log.info("  played=%s", started)
        if old_volume is not None:
            cast.set_volume(old_volume)

    def _worker(self):
        while True:
            text = self.q.get()
            for attempt in (1, 2):
                try:
                    log.info("Speaking: %s", text)
                    self._play(text)
                    break
                except Exception as exc:
                    log.warning("Speak failed (attempt %s): %s", attempt, exc)
                    self._drop()
                    time.sleep(2)
            self.q.task_done()


# --------------------------------------------------------------------------- notifications

def extract(notif) -> tuple[str, str, str]:
    app = ""
    try:
        app = notif.app_info.display_info.display_name
    except Exception:
        pass
    title, body = "", ""
    try:
        binding = notif.notification.visual.get_binding(KnownNotificationBindings.toast_generic)
        if binding:
            texts = [t.text for t in binding.get_text_elements() if t.text]
            if texts:
                title = texts[0]
                body = " ".join(texts[1:])
    except Exception:
        pass
    return app or "Notification", title, body


def build_message(cfg: dict, app: str, title: str, body: str) -> str:
    if not cfg.get("read_body", True):
        body = ""
    if not body:  # title-only notification: the title is the message
        title, body = "", title

    body = body.rstrip(" .")  # avoid "message.. From"

    def render(text: str) -> str:
        msg = cfg["message_template"].format(app=app, title=title, body=text)
        msg = " ".join(msg.split()).replace("From , ", "From ")
        while ". ." in msg:
            msg = msg.replace(". .", ".")
        msg = msg.replace("!.", "!").replace("?.", "?").replace("....", "...").strip(" ")
        msg = msg.lstrip(". ").rstrip(" .")
        return msg if msg.endswith(("!", "?")) else msg + "."

    msg = render(body)
    over = len(msg) - int(cfg.get("max_chars", 200))
    if over > 0:  # shorten the message itself so "From ..." is still spoken
        msg = render(body[:max(len(body) - over - 3, 0)].rsplit(" ", 1)[0] + "...")
    return msg


def app_allowed(cfg: dict, app: str) -> bool:
    a = app.lower()
    allowed = [x.lower() for x in cfg.get("allowed_apps", [])]
    blocked = [x.lower() for x in cfg.get("blocked_apps", [])]
    if any(b in a for b in blocked):
        return False
    return not allowed or any(x in a for x in allowed)


def windows_toasts_enabled() -> bool:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\PushNotifications") as k:
            return winreg.QueryValueEx(k, "ToastEnabled")[0] != 0
    except OSError:
        return True  # value missing = default (on)


async def watch(cfg: dict, speaker: Speaker, stop: threading.Event | None = None) -> None:
    if not windows_toasts_enabled():
        log.warning(
            "Windows notifications are turned OFF, so apps like Discord can't post any. "
            "Turn on Settings > System > Notifications (use Do Not Disturb if you don't want pop-ups)."
        )
    listener = UserNotificationListener.current
    status = await listener.request_access_async()
    if status != UserNotificationListenerAccessStatus.ALLOWED:
        log.error(
            "Windows blocked notification access. Turn it on in Settings > Privacy & security > "
            "Notifications > 'Let apps access your notifications', then restart."
        )
        return

    seen: set[int] = {n.id for n in await listener.get_notifications_async(NotificationKinds.TOAST)}
    last_spoken: dict[str, float] = {}
    log.info("Watching notifications (%d already on screen ignored). Ctrl+C to stop.", len(seen))

    while stop is None or not stop.is_set():
        try:
            current = await listener.get_notifications_async(NotificationKinds.TOAST)
            ids = set()
            for n in current:
                ids.add(n.id)
                if n.id in seen:
                    continue
                seen.add(n.id)
                app, title, body = extract(n)
                log.info("New notification: [%s] %s | %s", app, title, body)

                if ((cfg.get("claude_voice") or {}).get("enabled")
                        and app.lower().startswith(("claude", "breeze"))
                        and "input" in f"{title} {body}".lower()):
                    log.info("  skipped (the voice hook reads Claude's question itself)")
                    continue
                if not app_allowed(cfg, app):
                    log.info("  skipped (app filter)")
                    continue
                if in_quiet_hours(cfg):
                    log.info("  skipped (quiet hours)")
                    continue
                now = time.time()
                if now - last_spoken.get(app, 0) < cfg.get("per_app_cooldown_seconds", 0):
                    log.info("  skipped (cooldown)")
                    continue
                last_spoken[app] = now
                speaker.say(build_message(cfg, app, title, body))
            seen &= ids  # forget dismissed notifications
        except Exception as exc:
            log.warning("Poll error: %s", exc)
        await asyncio.sleep(cfg.get("poll_interval_seconds", 1.0))
    log.info("Watcher stopped.")


# --------------------------------------------------------------------------- CLI

def list_devices() -> None:
    print("Searching for Google Home / Cast devices (10 s)...")
    casts, browser = pychromecast.get_chromecasts(timeout=10)
    browser.stop_discovery()
    if not casts:
        print("None found. Is the PC on the same Wi-Fi/network as the speaker?")
    for c in casts:
        print(f'  "{c.cast_info.friendly_name}"  ({c.cast_info.model_name}, {c.cast_info.host})')
    print('Put the exact name in config.json -> "device_name".')


def main() -> None:
    parser = argparse.ArgumentParser(description="Speak PC notifications on Google Home")
    parser.add_argument("--list", action="store_true", help="list Cast devices and exit")
    parser.add_argument("--test", metavar="TEXT", help="speak TEXT and exit")
    parser.add_argument("--debug", action="store_true", help="verbose logging")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if "--debug" in sys.argv else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(LOG_PATH, encoding="utf-8"), logging.StreamHandler(sys.stdout)],
    )

    if args.list:
        list_devices()
        return

    cfg = load_config()
    start_audio_server(cfg["http_port"])
    speaker = Speaker(cfg)

    if args.test:
        speaker.say(args.test)
        speaker.q.join()
        return

    try:
        asyncio.run(watch(cfg, speaker))
    except KeyboardInterrupt:
        log.info("Stopped.")


if __name__ == "__main__":
    main()
