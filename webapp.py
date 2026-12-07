"""Run on Pi: python3 webapp.py. Local test: python webapp.py --demo."""
import argparse
import importlib.util
import json
import logging
import socket
import threading
import time
from pathlib import Path
from flask import Flask, jsonify, render_template, request, send_from_directory
from weather_store import normalize, save, read_history, forecast, INTERVAL
# from weather_model_v3.forecast import load_model, forecast

ROOT = Path(__file__).resolve().parent


def load_sensor(path):
    spec = importlib.util.spec_from_file_location('weather_sensor', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


VOICE_ACTIONS = ('temperature', 'humidity', 'pressure', 'air', 'test')


class StationVoice:
    """Talks to Jimmy's button program (station_control.py) on 127.0.0.1.

    The button program owns the speaker; the website only sends requests.
    """
    def __init__(self, port=8424):
        self.port = port

    def send(self, message):
        try:
            with socket.create_connection(('127.0.0.1', self.port), timeout=2) as conn:
                conn.sendall((json.dumps(message) + '\n').encode('utf-8'))
                reply = conn.makefile('r', encoding='utf-8').readline()
            return json.loads(reply)
        except (OSError, ValueError):
            logging.warning('Station voice unavailable on port %s', self.port)
            return None


class DemoVoice:
    """Computer test only: same replies as the station, no speaker."""
    def __init__(self):
        self.values = {'volume_level': 10, 'speed_level': 10}

    def send(self, message):
        cmd = message.get('cmd')
        if cmd == 'set':
            for key in self.values:
                if message.get(key) is not None:
                    self.values[key] = max(1, min(10, int(message[key])))
        elif cmd == 'reset':
            self.values = {'volume_level': 10, 'speed_level': 10}
        elif cmd == 'say':
            logging.info('DEMO station would say: %s', message.get('what'))
            return {'ok': True, **self.values, 'speaking': False, 'started': True}
        return {'ok': True, **self.values, 'speaking': False}


def create_app(sensor, db_path, demo=False, pressure_unit=None, voice=None):
    pressure_unit = pressure_unit or "hPa"
    if pressure_unit not in ("kPa", "hPa"):
        raise ValueError("pressure_unit must be kPa or hPa")
    app = Flask(__name__)
    state = {'error': None, 'battery_pct': None, 'battery_time': 0}
    lock = threading.Lock()
    stop = threading.Event()
    def collect():
        level = None
        try:
            reader = getattr(sensor, 'get_battery', None)
            if reader is not None:
                value = reader()
                if type(value) in (int, float) and 0 <= value <= 100:
                    level = value
        except Exception:
            logging.exception('Battery reading failed')
        with lock:
            state['battery_pct'] = level
            state['battery_time'] = time.time()
        try:
            stats = dict(sensor.get_stats())
            # Convert only when explicitly configured for a kPa sensor.
            if pressure_unit == 'kPa':
                pressure = stats.get('pressure')
                if isinstance(pressure, bool) or not isinstance(pressure, (int, float)):
                    raise ValueError('Pressure must be a numeric kPa value')
                stats['pressure'] = pressure * 10
            if stats.get('gas') is not None:
                stats['air_quality'] = sensor.air_quality_label(stats['gas'])
            save(db_path, normalize(stats), time.time())
            with lock:
                state['error'] = None
        except Exception:
            logging.exception('Sensor collection failed')
            with lock:
                state['error'] = 'Lecture du capteur impossible.'
    def worker():
        while not stop.is_set():
            collect()
            stop.wait(max(1, INTERVAL - time.time() % INTERVAL))
    @app.route('/')
    def home():
        return render_template('index.html')
    @app.route('/index.html')
    def standalone():
        return send_from_directory(ROOT, 'index.html')
    @app.route('/api/stats')
    def api_stats():
        now = time.time()
        rows, info = read_history(db_path, now)
        with lock:
            error = state['error']
            battery = state['battery_pct'] if now - state['battery_time'] <= 900 else None
        latest = rows[-1] if rows else None
        response = jsonify(battery_pct=battery, current=latest, history=info, forecast=forecast(rows, now), demo=demo,
                           error=error, stale=not latest or now-latest['time'] > 900,
                           sampled_every_seconds=INTERVAL, retention_days=365)
        response.headers['Cache-Control'] = 'no-store'
        return response
    voice = voice or (DemoVoice() if demo else StationVoice())

    def voice_reply(reply):
        if not reply or not reply.get('ok'):
            return jsonify(available=False), 503
        return jsonify(available=True, volume_level=reply.get('volume_level'),
                       speed_level=reply.get('speed_level'), speaking=bool(reply.get('speaking')),
                       busy=bool(reply.get('busy')), started=bool(reply.get('started')))

    @app.get('/api/voice')
    def voice_get():
        return voice_reply(voice.send({'cmd': 'get'}))

    @app.post('/api/voice')
    def voice_set():
        body = request.get_json(silent=True) or {}
        if body.get('reset'):
            return voice_reply(voice.send({'cmd': 'reset'}))
        message = {'cmd': 'set'}
        for key in ('volume_level', 'speed_level'):
            value = body.get(key)
            if value is not None:
                if isinstance(value, bool) or not isinstance(value, int):
                    return jsonify(error='levels must be integers 1-10'), 400
                message[key] = max(1, min(10, value))
        return voice_reply(voice.send(message))

    @app.post('/api/voice/say')
    def voice_say():
        what = (request.get_json(silent=True) or {}).get('what')
        if what not in VOICE_ACTIONS:
            return jsonify(error='unknown action'), 400
        return voice_reply(voice.send({'cmd': 'say', 'what': what}))

    app.extensions['weather_collect'] = collect
    app.extensions['weather_worker'] = worker
    app.extensions['weather_stop'] = stop
    return app


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--demo', action='store_true', help='Use local mock sensor and a separate test database')
    parser.add_argument('--pressure-unit', choices=['kPa', 'hPa'], default=None, help='Sensor output unit: default hPa (Adafruit BME680)')
    parser.add_argument('--port', type=int, default=80)
    parser.add_argument('--voice-port', type=int, default=8424, help="Port of the button program's local control server")
    parser.add_argument('--sensor-path', type=Path, default=Path.home()/'bme680'/'sensor.py')
    args = parser.parse_args()
    path = ROOT/'sensor.py' if args.demo else args.sensor_path.expanduser()
    if not path.is_file():
        parser.error(f'Sensor file missing: {path}. For computer testing use --demo. On Pi use --sensor-path if needed.')
    app = create_app(load_sensor(path), ROOT/'data'/('weather-demo.db' if args.demo else 'weather.db'), args.demo, args.pressure_unit,
                     None if args.demo else StationVoice(args.voice_port))
    threading.Thread(target=app.extensions['weather_worker'], daemon=True).start()
    try:
        app.run(host='0.0.0.0', port=args.port, use_reloader=False)
    finally:
        app.extensions['weather_stop'].set()
