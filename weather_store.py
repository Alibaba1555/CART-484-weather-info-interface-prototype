"""Five-minute sensor history and conservative experimental local estimates."""
import logging
import math
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ZONE = ZoneInfo('America/Toronto')
INTERVAL = 300
RETENTION = 365 * 86400


def connect(path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute('''CREATE TABLE IF NOT EXISTS readings (
        bucket INTEGER PRIMARY KEY, time REAL NOT NULL, temperature REAL NOT NULL,
        humidity REAL NOT NULL, pressure REAL NOT NULL, gas REAL, air_quality TEXT)''')
    return con


def normalize(stats):
    # Contract with Jimmy's sensor.py: Celsius, percent, hPa, ohms.
    result = {}
    for key, low, high in [('temperature', -50, 85), ('humidity', 0, 100), ('pressure', 300, 1100)]:
        value = stats.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not low <= value <= high:
            raise ValueError(f'Invalid {key}; expected Celsius, percent and hPa')
        result[key] = float(value)
    gas = stats.get('gas')
    result['gas'] = float(gas) if isinstance(gas, (int, float)) and math.isfinite(gas) and gas >= 0 else None
    result['air_quality'] = str(stats.get('air_quality') or 'Indisponible')
    return result


def save(path, stats, now):
    with connect(path) as con:
        con.execute('INSERT OR IGNORE INTO readings VALUES (?, ?, ?, ?, ?, ?, ?)',
                    (int(now // INTERVAL), now, stats['temperature'], stats['humidity'], stats['pressure'], stats['gas'], stats['air_quality']))
        con.execute('DELETE FROM readings WHERE time < ?', (now - RETENTION,))
        # SQLite reuses deleted pages; the database does not grow by a year each year.


def read_history(path, now):
    with connect(path) as con:
        con.execute('DELETE FROM readings WHERE time < ?', (now - RETENTION,))
        rows = [dict(r) for r in con.execute('SELECT * FROM readings WHERE time >= ? ORDER BY time', (now - 14*86400,))]  # covers the model's 72 h
        info = dict(con.execute('SELECT COUNT(*) AS count, MIN(time) AS first, MAX(time) AS last FROM readings').fetchone())
    return rows, info


def slope(rows, key):
    xs = [(r['time'] - rows[0]['time']) / 3600 for r in rows]
    xm = sum(xs) / len(xs)
    ym = sum(r[key] for r in rows) / len(rows)
    den = sum((x-xm)**2 for x in xs)
    return sum((x-xm)*(r[key]-ym) for x, r in zip(xs, rows)) / den if den else 0


def estimate_conditions(rows, recent, day_number):
    """Uncalibrated prototype rules, NOT a statistically measured probability.

    Use pressure relative to this station's own recent mean (not a sea-level
    pressure threshold). Humidity is local, so indoor use is not representative.
    Coefficients are design choices. No randomness or external weather input.
    """
    last = recent[-1]
    baseline = sum(r['pressure'] for r in rows) / len(rows)
    humidity_mean = sum(r['humidity'] for r in rows) / len(rows)
    weight = math.exp(-(day_number - 1) / 2)
    humidity = humidity_mean + (last['humidity'] - humidity_mean) * weight
    falling = max(-2, min(2, -slope(recent, 'pressure'))) * weight
    low_relative = max(-10, min(10, baseline - last['pressure'])) * weight
    score = 25 + (humidity - 60) * 1.2 + falling * 12 + low_relative * 2
    # Coarse 10% steps avoid implying fine precision; bounds are arbitrary too.
    probability = int(round(max(10, min(90, score)) / 10) * 10)
    if probability >= 60:
        description = 'Ciel couvert, précipitations possibles'
    elif humidity >= 75 or probability >= 40:
        description = 'Plutôt nuageux'
    elif humidity <= 55 and probability <= 20:
        description = 'Plutôt ensoleillé'
    else:
        description = 'Éclaircies et passages nuageux'
    return {'description': description, 'precipitation_probability': probability,
            'probability_calibrated': False, 'method': 'local_heuristic_v1'}


# ---- Trained model (weather_model_v4) ----
# The model expects hourly readings in fixed local standard time (UTC-5), with
# the latest hour and the readings 1, 3, 6, 12, 24, 48 and 72 hours before it.
LST = timezone(timedelta(hours=-5))
MODEL_LAGS = (0, 1, 3, 6, 12, 24, 48, 72)
SLACK = 15 * 60  # a reading counts for an hour if taken within 15 min of it
_model = {'weights': None, 'failed': False, 'key': None, 'result': None}


def hourly_samples(rows, now):
    """One reading per hour (the one closest to the top of the hour), keyed by LST hour."""
    best = {}
    for r in rows:
        top = round(r['time'] / 3600) * 3600
        gap = abs(r['time'] - top)
        if gap <= SLACK and (top not in best or gap < best[top][0]):
            best[top] = (gap, r)
    return {datetime.fromtimestamp(t, LST).replace(tzinfo=None): r for t, (_, r) in best.items() if t <= now}


def model_forecast(rows, now):
    """Return the v4 result, or None when the model or 72 h of history is unavailable."""
    if _model['failed']:
        return None
    hours = hourly_samples(rows, now)
    if not hours:
        return None
    latest = max(hours)
    if now - hours[latest]['time'] > 5400 or any(latest - timedelta(hours=lag) not in hours for lag in MODEL_LAGS):
        return None
    if _model['key'] == latest:
        return _model['result']  # recomputed once per hour, not on every page refresh
    try:
        from weather_model_v4.forecast import forecast as run, load_model
        if _model['weights'] is None:
            _model['weights'] = load_model()
        needed = [latest - timedelta(hours=lag) for lag in MODEL_LAGS]
        inputs = [{'time_lst': str(t), 'temperature_c': hours[t]['temperature'],
                   'humidity_pct': hours[t]['humidity'], 'pressure_kpa': hours[t]['pressure'] / 10} for t in needed]
        out = run(inputs, _model['weights'])
    except Exception:
        logging.exception('Weather model v4 unavailable; using the local estimate')
        _model['failed'] = True
        return None
    _model['key'], _model['result'] = latest, out
    return out


def _epoch(text):
    return datetime.fromisoformat(text).replace(tzinfo=LST).timestamp()


def from_model(out):
    hourly = [{'time': _epoch(h['time_lst']), 'temperature': h['temperature_c'], 'pressure': round(h['pressure_kpa'], 1),
               'humidity': h['humidity_pct'], 'precipitation_probability': h['precip_probability_pct'],
               'description': h['sky_estimate']} for h in out['next_12_hours']]
    daily = [{'date': d['date'], 'min': d['min_temperature_c'], 'max': d['max_temperature_c'],
              'description': d['sky_estimate'], 'precipitation_probability': d['precip_probability_pct'],
              'probability_calibrated': True, 'method': 'weather_model_v4',
              'confidence': 'Moyenne' if n == 0 else 'Faible'} for n, d in enumerate(out['next_3_days'])]
    first, last = hourly[0]['temperature'], hourly[-1]['temperature']
    trend = 'en hausse' if last - first > 1 else 'en baisse' if first - last > 1 else 'plutôt stable'
    summary = (f"Dans les 12 prochaines heures : température {trend}, "
               f"risque de précipitations {out['precip_probability_next_12h_pct']} %. "
               f"Demain : {daily[0]['description'].lower()}, entre {daily[0]['min']} et {daily[0]['max']} degrés Celsius.")
    return {'hourly': hourly, 'daily': daily, 'summary': summary, 'method': 'weather_model_v4',
            'precipitation_probability_12h': out['precip_probability_next_12h_pct'],
            'note': 'Modèle entraîné sur 74 ans de mesures de l’aéroport Montréal-Trudeau, calculé sur la station.',
            'probability_note': 'Probabilités de précipitations calibrées sur les observations historiques.'}


def forecast(rows, now):
    out = model_forecast(rows, now)
    if out is not None:
        return from_model(out)
    return local_forecast(rows, now)


def local_forecast(rows, now):
    result = {'hourly': [], 'daily': [], 'summary': 'Historique en cours de collecte.', 'method': 'local_heuristic_v1',
              'note': 'Estimation locale en attendant 72 heures de mesures pour le modèle.'}
    recent = [r for r in rows if now - 3*3600 <= r['time'] <= now]
    if not recent or now - recent[-1]['time'] > 900:
        result['summary'] = 'Mesures récentes indisponibles.'
        return result
    if len(recent) < 24 or recent[-1]['time'] - recent[0]['time'] < 2.5*3600 or any(b['time']-a['time'] > 1200 for a,b in zip(recent, recent[1:])):
        result['summary'] = 'Collecte des mesures : environ 3 heures nécessaires pour une première estimation.'
        return result
    last = recent[-1]
    ts = max(-2, min(2, slope(recent, 'temperature')))
    ps = max(-3, min(3, slope(recent, 'pressure')))
    trend = 'en hausse' if ts > .15 else 'en baisse' if ts < -.15 else 'plutôt stable'
    pressure = 'en hausse' if ps > .2 else 'en baisse' if ps < -.2 else 'stable'
    result['summary'] = f'Dans les prochaines heures : température {trend}. Pression {pressure}.'
    # Learn the daily cycle from completed, reasonably covered local days.
    days = {}
    today = datetime.fromtimestamp(now, ZONE).date()
    for row in rows:
        dt = datetime.fromtimestamp(row['time'], ZONE)
        if dt.date() < today:
            days.setdefault(dt.date(), []).append(row)
    covered = [v for v in days.values() if len(v) >= 200 and len({datetime.fromtimestamp(r['time'], ZONE).hour for r in v}) >= 20]
    bins = {h: [] for h in range(24)}
    for day in covered:
        mean = sum(r['temperature'] for r in day) / len(day)
        for r in day:
            bins[datetime.fromtimestamp(r['time'], ZONE).hour].append(r['temperature'] - mean)
    cycle = {h: sum(v)/len(v) for h,v in bins.items() if v}
    learned = len(covered) >= 3 and len(cycle) == 24
    current_hour = datetime.fromtimestamp(last['time'], ZONE).hour
    base = last['temperature'] - cycle.get(current_hour, 0)
    def estimate(t):
        h = max(0, (t-last['time'])/3600)
        # Damp the short trend; never extend its slope linearly for three days.
        offset = ts * 3 * (1-math.exp(-h/3)) * math.exp(-h/24)
        value = base + cycle[datetime.fromtimestamp(t, ZONE).hour] + offset if learned else last['temperature'] + ts*3*(1-math.exp(-h/3))
        return round(max(-50, min(85, value)), 1)
    for h in range(1, 25):
        t = now + h*3600
        result['hourly'].append({'time': t, 'temperature': estimate(t), 'pressure': round((last['pressure']+ps*3*(1-math.exp(-h/3)))/10, 1)})
    if learned:
        for n in range(1,4):
            date = today + timedelta(days=n)
            vals = [estimate(datetime(date.year,date.month,date.day,h,tzinfo=ZONE).timestamp()) for h in range(24)]
            result['daily'].append({'date': date.isoformat(), 'min': min(vals), 'max': max(vals), **estimate_conditions(rows, recent, n), 'confidence': 'Très faible'})
        result['summary'] += f" Demain : {result['daily'][0]['description'].lower()} selon l’estimation locale. Température estimée entre {result['daily'][0]['min']} et {result['daily'][0]['max']} degrés Celsius."
    else:
        result['daily_note'] = 'Au moins 3 journées complètes de mesures sont nécessaires pour estimer le cycle quotidien.'
    return result
