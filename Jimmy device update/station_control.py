"""Shared voice settings + local control server for the weather station.

The button program (bme680_test.py) owns the speaker. The website (webapp.py)
never plays sound itself: it sends small JSON requests to this server on
127.0.0.1, so the two programs never talk over each other and the website does
not need access to PulseAudio.

Volume and speed are stored as levels 1-10 in voice_settings.json (next to this
file) and survive a reboot. Default: 10/10 for both (loudest, fastest).

Website and knobs: the last change wins. A website change is used until someone
turns a knob; turning a knob is used until the website changes it again.
"""
import json
import logging
import os
import socketserver
import threading
from pathlib import Path

SETTINGS_PATH = Path(__file__).with_name("voice_settings.json")
CONTROL_PORT = 8424
LEVELS = 10
DEFAULTS = {"volume_level": 10, "speed_level": 10}

# eSpeak ranges used by Jimmy's knobs (controls.py).
VOLUME_MIN, VOLUME_MAX = 20, 200   # -a amplitude
SPEED_MIN, SPEED_MAX = 80, 450     # -s words per minute


def _clamp_level(value):
    return max(1, min(LEVELS, int(value)))


def level_to_espeak(level, low, high):
    return round(low + (_clamp_level(level) - 1) * (high - low) / (LEVELS - 1))


def knob_raw_to_level(raw):
    """MCP3008 raw value (0-65535) -> level 1-10."""
    return _clamp_level(1 + round(max(0, min(65535, raw)) / 65535 * (LEVELS - 1)))


class VoiceSettings:
    def __init__(self, path=SETTINGS_PATH):
        self.path = Path(path)
        self.lock = threading.Lock()
        self._save_timer = None
        self.values = dict(DEFAULTS)
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            for key in DEFAULTS:
                if key in saved:
                    self.values[key] = _clamp_level(saved[key])
        except FileNotFoundError:
            pass
        except Exception:
            logging.exception("voice_settings.json unreadable, using defaults")

    def get(self):
        with self.lock:
            return dict(self.values)

    def espeak_args(self):
        v = self.get()
        return (level_to_espeak(v["volume_level"], VOLUME_MIN, VOLUME_MAX),
                level_to_espeak(v["speed_level"], SPEED_MIN, SPEED_MAX))

    def update(self, volume_level=None, speed_level=None, save_delay=0.0):
        with self.lock:
            if volume_level is not None:
                self.values["volume_level"] = _clamp_level(volume_level)
            if speed_level is not None:
                self.values["speed_level"] = _clamp_level(speed_level)
            result = dict(self.values)
        self._schedule_save(save_delay)
        return result

    def reset(self):
        return self.update(**DEFAULTS)

    def knob_changed(self, kind, raw):
        """Called by knob_feedback while a knob turns. Saves 1 s after it stops."""
        level = knob_raw_to_level(raw)
        if kind == "volume":
            self.update(volume_level=level, save_delay=1.0)
        elif kind == "speed":
            self.update(speed_level=level, save_delay=1.0)

    def _schedule_save(self, delay):
        with self.lock:
            if self._save_timer:
                self._save_timer.cancel()
            if delay <= 0:
                self._save_timer = None
            else:
                self._save_timer = threading.Timer(delay, self._save)
                self._save_timer.daemon = True
                self._save_timer.start()
                return
        self._save()

    def _save(self):
        data = self.get()
        tmp = self.path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, self.path)  # atomic: never a half-written file
        except Exception:
            logging.exception("Could not save voice settings")


def start_control_server(settings, actions, is_speaking, port=CONTROL_PORT):
    """Listen on 127.0.0.1 only (not reachable from the phone directly).

    One JSON object per line, one JSON reply:
      {"cmd": "get"}
      {"cmd": "set", "volume_level": 1-10, "speed_level": 1-10}
      {"cmd": "reset"}
      {"cmd": "say", "what": "temperature" | "humidity" | "pressure" | "air" | "test"}
    `actions` maps each "what" to a function that speaks it.
    """

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            try:
                request = json.loads(self.rfile.readline(4096).decode("utf-8") or "{}")
                reply = dispatch(request)
            except Exception as error:
                logging.exception("Control request failed")
                reply = {"ok": False, "error": str(error)}
            self.wfile.write((json.dumps(reply) + "\n").encode("utf-8"))

    def status(**extra):
        return {"ok": True, **settings.get(), "speaking": is_speaking(), **extra}

    def dispatch(request):
        cmd = request.get("cmd")
        if cmd == "get":
            return status()
        if cmd == "set":
            settings.update(request.get("volume_level"), request.get("speed_level"))
            return status()
        if cmd == "reset":
            settings.reset()
            return status()
        if cmd == "say":
            action = actions.get(request.get("what"))
            if action is None:
                return {"ok": False, "error": "unknown"}
            if is_speaking():
                return status(busy=True)
            threading.Thread(target=action, daemon=True).start()
            return status(started=True)
        return {"ok": False, "error": "unknown command"}

    class Server(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    server = Server(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
