"""CART 484 weather model v5.0 - offline inference, Python standard library only.

Same three sensor inputs as v4: hourly temperature (C), relative humidity (%) and
station pressure (kPa), timestamps in fixed local standard time (UTC-5).

What v5 adds to v4:
* It forecasts from the first reading. With less than 72 hours of history the older hours
  are filled in and the result is averaged with models trained for short histories.
* Missing hours are filled instead of blocking the forecast.
* The full model averages v4 with a small neural network that also reads the other
  hours of the last three days and the averages of up to 30 days.
* Optional sensor calibration (calibration.json).

Trained on 1953-2026 hourly observations from Montreal-Trudeau airport (ECCC).
"""
import csv
import gzip
import json
import math
import struct
import sys
from array import array
from datetime import datetime, timedelta, timezone
from operator import mul
from pathlib import Path

if __package__:
    from .online import combine, screen
    from .station_features import expand
else:
    from online import combine, screen
    from station_features import expand

ROOT = Path(__file__).resolve().parent
ONE_HOUR = timedelta(hours=1)
MAGIC = b'C484v5\0\0'
LABELS = ('Possiblement dégagé', 'Partiellement nuageux', 'Nuageux')
PRECIP_LABEL = 'Risque de précipitations'
SIZES = {'f': 4, 'd': 8, 'i': 4, 'h': 2}
LAGS = (0, 1, 3, 6, 12, 24, 48, 72)
FINE = tuple(range(0, 25)) + tuple(range(27, 73, 3))
MAX_HISTORY = 720          # hours used at most (30 days)
FULL_HISTORY = 72          # hours needed by the full model
MAX_GAP = 24               # longest gap (hours) that is interpolated
AIRPORT_ELEVATION_M = 36   # Montreal-Trudeau, where the training pressure was measured
EPOCH = datetime(1970, 1, 1)
NO_CALIBRATION = {'temperature_offset_c': 0.0, 'pressure_offset_kpa': 0.0}


# ------------------------------------------------------------------ files
def load_model(path=None):
    blocks = {}
    with gzip.open(path or ROOT / 'weights.bin.gz', 'rb') as stream:
        if stream.read(8) != MAGIC:
            raise ValueError('Invalid CART 484 v5 model header')
        _, count = struct.unpack('<II', stream.read(8))
        for _ in range(count):
            (name_len,) = struct.unpack('<H', stream.read(2))
            name = stream.read(name_len).decode('ascii')
            code = stream.read(1).decode('ascii')
            (size,) = struct.unpack('<I', stream.read(4))
            values = array(code)
            values.frombytes(stream.read(SIZES[code] * size))
            if len(values) != size:
                raise ValueError('Truncated model')
            if sys.byteorder != 'little':
                values.byteswap()
            blocks[name] = values
        if stream.read(1):
            raise ValueError('Unexpected trailing model data')
    return blocks


def load_calibration(path=None):
    """Read calibration.json. Offsets are what the sensor reads too high.

    {"temperature_offset_c": 2.0, "elevation_m": 60}  (or "pressure_offset_kpa")
    """
    path = Path(path or ROOT / 'calibration.json')
    if not path.exists():
        return dict(NO_CALIBRATION)
    raw = json.loads(path.read_text(encoding='utf-8'))
    t = float(raw.get('temperature_offset_c') or 0)
    p = float(raw.get('pressure_offset_kpa') or 0)
    if raw.get('elevation_m') is not None:
        # pressure falls about 0.012 kPa per metre near sea level
        p += -0.012 * (float(raw['elevation_m']) - AIRPORT_ELEVATION_M)
    if not (abs(t) <= 15 and abs(p) <= 5):
        raise ValueError('Calibration offsets are implausibly large')
    return {'temperature_offset_c': t, 'pressure_offset_kpa': p}


# ------------------------------------------------------------------ physics
def _dew(t, rh):
    g = math.log(min(100., max(3., rh)) / 100) + 17.625 * t / (243.04 + t)
    return 243.04 * g / (17.625 - g)


def _rh(t, td):
    return min(100., max(3., 100 * math.exp(17.625 * td / (243.04 + td) - 17.625 * t / (243.04 + t))))


def _normal(hour_number, coef):
    """Usual airport temperature for this date and hour."""
    ann = math.tau * hour_number / (24 * 365.2425)
    clk = math.tau * (hour_number % 24) / 24
    a = [1.] + [f(k * ann) for k in (1, 2, 3) for f in (math.sin, math.cos)]
    b = [1.] + [f(k * clk) for k in (1, 2) for f in (math.sin, math.cos)]
    terms = [x * y for x in a for y in b] + [hour_number / 87660.]
    return sum(map(mul, terms, coef))


# ------------------------------------------------------------------ history
class History:
    """Hour-by-hour record going back from `now`, gaps filled."""

    def __init__(self, readings, now, coef, max_gap=MAX_GAP):
        n0 = int((now - EPOCH).total_seconds() // 3600)
        known = {}
        for stamp, (t, rh, p) in readings.items():
            lag = int((now - stamp).total_seconds() // 3600)
            if 0 <= lag <= MAX_HISTORY:
                known[lag] = (t - _normal(n0 - lag, coef), _dew(t, rh), p, rh)
        if 0 not in known:
            raise ValueError('The latest hour has no reading')
        lags = sorted(known)
        self.filled = 0
        A, Td, P, RH = ([v] for v in known[0])
        for lo, hi in zip(lags, lags[1:]):
            if hi - lo - 1 > max_gap:
                break
            self.filled += hi - lo - 1
            for lag in range(lo + 1, hi + 1):
                w = (lag - lo) / (hi - lo)
                a, b = known[lo], known[hi]
                for series, x, y in zip((A, Td, P, RH), a, b):
                    series.append(y if lag == hi else x + (y - x) * w)
        self.K = len(A) - 1
        self.A, self.Td, self.P, self.RH = A, Td, P, RH
        self.now, self.n0, self.coef = now, n0, coef

    def padded(self):
        """Same history extended to 72 h by holding the oldest known departure from normal."""
        h = object.__new__(History)
        h.now, h.n0, h.coef, h.filled = self.now, self.n0, self.coef, self.filled
        more, k = range(self.K + 1, FULL_HISTORY + 1), self.K
        h.A, h.Td, h.P = (s + [s[k]] * len(more) for s in (self.A, self.Td, self.P))
        h.RH = self.RH + [_rh(_normal(self.n0 - lag, self.coef) + self.A[k], self.Td[k]) for lag in more]
        h.K = FULL_HISTORY
        return h

    def temperature(self, lag):
        return _normal(self.n0 - lag, self.coef) + self.A[lag]

    def samples(self, K):
        """The eight v4 samples; hours older than K keep the oldest known departure."""
        out = []
        for lag in LAGS:
            j = min(lag, K)
            t = _normal(self.n0 - lag, self.coef) + self.A[j]
            out.append([t, self.RH[j] if lag <= K else _rh(t, self.Td[j]), self.P[j]])
        return out


def _base_features(samples, now):
    annual = math.tau * (now - datetime(now.year, 1, 1)).total_seconds() / (86400 * 365.2425)
    clock = math.tau * now.hour / 24
    phase = [math.sin(clock), math.cos(clock), math.sin(annual), math.cos(annual),
             math.sin(2 * annual), math.cos(2 * annual)]
    trend = [[v - past for v, past in zip(samples[0], s)] for s in samples[1:]]
    features = expand([v for row in samples + trend for v in row] + phase)
    start = datetime(now.year, 1, 1)
    decades = (now.year + (now - start).total_seconds() / (86400 * 365.2425) - 2000.0) / 10.0
    return array('f', [0.0 if abs(v) < 1e-9 else v for v in features] + [decades])


def _extra_features(h):
    A, Td, P, K = h.A, h.Td, h.P, min(h.K, MAX_HISTORY)
    mean = lambda s, w, back=0: sum(s[back:back + w]) / w  # noqa: E731
    F = []
    for lag in FINE:
        F += [A[lag], Td[lag], P[lag]]
    F.append(_normal(h.n0, h.coef) + A[0] - Td[0])
    for w in (6, 12, 24, 72):
        for s, spread in ((A, True), (Td, False), (P, True)):
            q = s[:w]
            m = sum(q) / w
            F += [m, s[0] - m]
            if spread:
                F += [math.sqrt(sum((v - m) ** 2 for v in q) / w), min(q) - s[0], max(q) - s[0]]
    for w in (168, 336, 720):
        F += [mean(s, min(w, K)) for s in (A, P, Td)]
    for d in (96, 120, 144, 168):
        b = min(d, K - 23)
        F += [mean(A, 24, b), mean(P, 24, b)]
    for k in (1, 2, 3, 6):
        F += [P[0] - P[k], P[0] - 2 * P[k] + P[2 * k], Td[0] - Td[k]]
    F.append(K / 720.)
    return array('f', F)


# ------------------------------------------------------------------ models
def _linear(z, weights, bias):
    n = len(z)
    view = memoryview(weights)
    return [b + sum(map(mul, view[i * n:(i + 1) * n], z)) for i, b in enumerate(bias)]


def _ridge(x, model, name):
    d = array('f', [v - m for v, m in zip(x, model[name + '.mean'])])
    z = array('f', [a / s for a, s in zip(d, model[name + '.scale'])])
    return _linear(z, model[name + '.W'], model[name + '.b'])


def _boost(x, model, name, n_class=1):
    feat, thr = model[name + '.feat'], model[name + '.thr']
    left, right, leaf = model[name + '.left'], model[name + '.right'], model[name + '.leaf']
    out = [0.0] * n_class
    for t, node in enumerate(model[name + '.roots']):
        while node >= 0:
            node = left[node] if x[feat[node]] <= thr[node] else right[node]
        out[t % n_class] += leaf[~node]
    return out


def _sigmoid(t):
    return 1 / (1 + math.exp(-t)) if t >= 0 else math.exp(t) / (1 + math.exp(t))


def _softmax(values):
    top = max(values)
    e = [math.exp(v - top) for v in values]
    return [v / sum(e) for v in e]


def _v4_temperatures(x, hour, model):
    """v4: returns (ridge only, ridge + boosted corrections), 102 values each."""
    ridge = [a * s + (1 - a) * p for a, s, p in
             zip(model['cfg.w_temp'], _ridge(x, model, 'T_S%02d' % hour), _ridge(x, model, 'T_L'))]
    targets = model['cfg.gbm_targets']
    corr = [_boost(list(x) + list(array('f', [ridge[t]])), model, 'TG%02d' % k)[0] for k, t in enumerate(targets)]
    n = len(targets) - 2
    table = model['cfg.corr_matrix']
    final = list(ridge)
    for h in range(96):
        final[h] += sum(map(mul, corr, table[h * n:(h + 1) * n]))
    final[96] += corr[-2]
    final[99] += corr[-1]
    return ridge, final


def _network(x, extra, model):
    z = [max(-8., min(8., (v - m) / s)) for v, m, s in zip(list(x) + list(extra), model['N.mu'], model['N.sd'])]
    layer = 0
    while 'N.W%d' % layer in model:
        if layer:
            z = [max(0., v) for v in z]
        z = _linear(array('f', z), model['N.W%d' % layer], model['N.b%d' % layer])
        layer += 1
    return [v * s for v, s in zip(z, model['N.rs'])]


def _pad_weight(K):
    """Weight of the full model against the short-history model, for 96 hours + 3 lows + 3 highs."""
    if K < 6:
        return [0.5] * 102
    hourly = [1 - 0.5 * min(1., max(0., (h - 24) / 24)) for h in range(1, 97)]
    return hourly + [0.75, 0.5, 0.5] * 2


def predict(history, model):
    """All model outputs for one issue time (numbers only, unrounded)."""
    now, hour = history.now, history.now.hour
    full = history if history.K >= FULL_HISTORY else history.padded()
    x = _base_features(full.samples(FULL_HISTORY), now)
    ridge, v4 = _v4_temperatures(x, hour, model)
    net = _network(x, _extra_features(full), model)
    w = model['cfg.w_net'][0]
    temps = [(1 - w) * a + w * (r + n) for a, r, n in zip(v4, ridge, net)]
    a = model['cfg.w_rhp'][0]
    rhp = [a * s + (1 - a) * p for s, p in
           zip(_ridge(x, model, 'R_S%02d' % hour), _ridge(x, model, 'R_L'))]
    if history.K < FULL_HISTORY:
        tier = max(t for t in model['cfg.tiers'] if t <= history.K)
        xs = _base_features(history.samples(tier), now)
        short = [(p + g) / 2 for p, g in zip(_ridge(xs, model, 'K%02d.P' % tier),
                                             _ridge(xs, model, 'K%02d.G%d' % (tier, hour // 3)))]
        temps = [q * f + (1 - q) * s for q, f, s in zip(_pad_weight(history.K), temps, short)]
        rhp = [(f + s) / 2 for f, s in zip(rhp, short[102:])]
    precip = [_sigmoid(_boost(x, model, 'PG%02d' % j)[0]) for j in range(16)]
    weights, clim = model['cfg.pop_model_weight'], model['pop_clim']
    for d in range(3):
        if weights[d] < 1:
            month = (now + timedelta(days=d + 1)).month
            precip[13 + d] = weights[d] * precip[13 + d] + (1 - weights[d]) * clim[month - 1]
    cloud = [_softmax(_boost(x, model, 'CG%02d' % j, 3)) for j in range(15)]
    return dict(hourly=temps[:96], lows=temps[96:99], highs=temps[99:102],
                humidity=[max(0., min(100., v)) for v in rhp[:12]], pressure=rhp[12:24],
                precip_hourly=precip[:12], precip_12h=precip[12], precip_days=precip[13:16],
                cloud_hourly=cloud[:12], cloud_days=cloud[12:15], v4_temps=v4)


def _label(p_precip, cloud_probs, threshold):
    if p_precip >= threshold:
        return PRECIP_LABEL
    return LABELS[max(range(3), key=cloud_probs.__getitem__)]


def read_rows(rows, calibration):
    """rows -> ({hour: (temperature, humidity, pressure)}, latest hour). Unusable rows are skipped."""
    dt, dp = calibration['temperature_offset_c'], calibration['pressure_offset_kpa']
    readings = {}
    for row in rows:
        stamp = datetime.fromisoformat(row['time_lst'])
        if stamp.tzinfo is not None or stamp.minute or stamp.second or stamp.microsecond:
            raise ValueError('Expected hourly timestamps in fixed local standard time (UTC-5)')
        try:
            t, rh, p = (float(row[k]) for k in ('temperature_c', 'humidity_pct', 'pressure_kpa'))
        except (TypeError, ValueError):
            continue
        if not (-60 <= t <= 60 and 0 <= rh <= 100 and 85 <= p <= 110):
            continue
        if dt:   # same water vapour, corrected temperature
            rh = _rh(t - dt, _dew(t, rh))
            t -= dt
        readings[stamp] = (t, rh, p - dp)
    if not readings:
        raise ValueError('No observations')
    return readings, max(readings)


def forecast(rows, model, reference_time=None, calibration=None, download=None, online_params=None):
    """download: last saved public forecast (see online.py), or None for the offline model alone."""
    calibration = calibration or NO_CALIBRATION
    readings, now = read_rows(rows, calibration)
    if reference_time is not None and not 0 <= (reference_time - now).total_seconds() <= 5400:
        raise ValueError('Latest hourly input is in the future or over 90 minutes old')
    doubt = None
    if download and online_params:
        readings, doubt = screen(readings, now, download, online_params)
    history = History(readings, now, model['clim'])
    out = predict(history, model)
    if download and online_params:
        out = combine(out, history, download, online_params, trust_station=doubt is None)
    hour_cut, day_cut = model['cfg.thresholds']
    hourly = []
    for h in range(12):
        hourly.append(dict(time_lst=str(now + (h + 1) * ONE_HOUR),
                           temperature_c=round(out['hourly'][h], 1),
                           humidity_pct=round(out['humidity'][h], 1),
                           pressure_kpa=round(out['pressure'][h] + calibration['pressure_offset_kpa'], 2),
                           sky_estimate=_label(out['precip_hourly'][h], out['cloud_hourly'][h], hour_cut),
                           precip_probability_pct=round(100 * out['precip_hourly'][h])))
    daily = []
    for d in range(3):
        start = 23 - now.hour + 24 * d
        high = out['highs'][d]
        low = min(out['lows'][d], high)
        visible = hourly[start:12]
        if visible:
            low = min(low, min(r['temperature_c'] for r in visible))
            high = max(high, max(r['temperature_c'] for r in visible))
        daily.append(dict(date=str((now + timedelta(days=d + 1)).date()),
                          min_temperature_c=round(low, 1), max_temperature_c=round(high, 1), hours=24,
                          sky_estimate=_label(out['precip_days'][d], out['cloud_days'][d], day_cut),
                          precip_probability_pct=round(100 * out['precip_days'][d])))
    return dict(issued_at_lst=str(now), experimental=True, model_version='5.0',
                history_hours=min(history.K, MAX_HISTORY), filled_hours=history.filled,
                source=out.get('source', 'offline'), online_age_hours=out.get('online_age_hours'),
                online_days=out.get('online_days', [False] * 3),
                station_set_aside=doubt and {k: round(v, 1) for k, v in doubt.items()},
                mode='full' if history.K >= 12 else 'short_history',
                precip_probability_next_12h_pct=round(100 * out['precip_12h']),
                next_12_hours=hourly, next_3_days=daily)


def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('csv', nargs='?', default=str(ROOT / 'example_input.csv'))
    parser.add_argument('--live', action='store_true', help='Reject stale or future hourly data')
    args = parser.parse_args()
    reference = datetime.now(timezone(-5 * ONE_HOUR)).replace(tzinfo=None) if args.live else None
    with open(args.csv, encoding='utf-8-sig', newline='') as f:
        print(json.dumps(forecast(csv.DictReader(f), load_model(), reference, load_calibration()),
                         ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
