"""CART 484 weather model v4.0 - offline inference, Python standard library only.

Inputs are the same as v3.0: hourly station temperature (C), relative humidity
(%) and station pressure (kPa) at the latest hour and 1, 3, 6, 12, 24, 48 and
72 hours before it, with timestamps in fixed local standard time (UTC-5).

Trained on 1953-2026 hourly observations from Montreal-Trudeau airport
(Environment and Climate Change Canada stations 5415 and 51157).

* Temperature: ridge regression (one model per issue hour, blended with an
  all-hours model) plus gradient-boosted corrections for the first 36 hours
  and for tomorrow's low and high.
* Humidity and pressure, next 12 hours: ridge regression.
* Precipitation chances (each of the next 12 hours, the next 12 hours as a
  whole, each of the next 3 calendar days) and cloud cover: gradient-boosted
  classifiers trained on ECCC weather reports.
"""
import csv
import gzip
import json
import math
import struct
import sys
from array import array
from datetime import datetime, timedelta, timezone
from pathlib import Path

if __package__:
    from .station_features import predictors
else:
    from station_features import predictors

ROOT = Path(__file__).resolve().parent
ONE_HOUR = timedelta(hours=1)
HISTORY = timedelta(hours=72)
MAGIC = b'C484v4\0\0'
LABELS = ('Possiblement dégagé', 'Partiellement nuageux', 'Nuageux')
PRECIP_LABEL = 'Risque de précipitations'
SIZES = {'f': 4, 'd': 8, 'i': 4, 'h': 2}


def load_model(path=None):
    """Read the typed blocks written by upgrade_v4/train_v4.py."""
    blocks = {}
    with gzip.open(path or ROOT / 'weights.bin.gz', 'rb') as stream:
        if stream.read(8) != MAGIC:
            raise ValueError('Invalid CART 484 v4 model header')
        features, count = struct.unpack('<II', stream.read(8))
        if features != 125:
            raise ValueError('Incompatible feature dimensions')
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


def trend(now):
    """Climate-trend input: decades since 2000 (the archive warms ~0.2 C per decade)."""
    start = datetime(now.year, 1, 1)
    return (now.year + (now - start).total_seconds() / (86400 * 365.2425) - 2000.0) / 10.0


def _linear(z, weights, bias):
    n = len(z)
    view = memoryview(weights)
    return [b + sum(a * v for a, v in zip(view[i * n:(i + 1) * n], z)) for i, b in enumerate(bias)]


def _ridge(x, model, name):
    # Standardise in float32 exactly as training did, then a double-precision
    # dot product with the stored weights.
    d = array('f', [v - m for v, m in zip(x, model[name + '.mean'])])
    z = array('f', [a / s for a, s in zip(d, model[name + '.scale'])])
    return _linear(z, model[name + '.W'], model[name + '.b'])


def _boost(x, model, name, n_class=1):
    """Sum of tree outputs (raw scores) of one flattened LightGBM model."""
    feat, thr = model[name + '.feat'], model[name + '.thr']
    left, right, leaf = model[name + '.left'], model[name + '.right'], model[name + '.leaf']
    out = [0.0] * n_class
    for t, node in enumerate(model[name + '.roots']):
        while node >= 0:
            node = left[node] if x[feat[node]] <= thr[node] else right[node]
        out[t % n_class] += leaf[~node]
    return out


def _sigmoid(t):
    if t >= 0:
        return 1 / (1 + math.exp(-t))
    e = math.exp(t)
    return e / (1 + e)


def _softmax(values):
    top = max(values)
    e = [math.exp(v - top) for v in values]
    total = sum(e)
    return [v / total for v in e]


def predict(features, now, model):
    """All model outputs for one issue time (numbers only, unrounded)."""
    # Training stored the inputs as float32; round the same way so the trees
    # see exactly the values they were trained on.
    # Snap round-off around zero (e.g. cos(3*pi/2) = -1.8e-16) exactly as training did.
    x = list(array('f', [0.0 if abs(v) < 1e-9 else v for v in features] + [trend(now)]))
    hour = now.hour
    w = model['cfg.w_temp']
    pooled = _ridge(x, model, 'T_L')
    by_hour = _ridge(x, model, 'T_S%02d' % hour)
    temps = [a * s + (1 - a) * p for a, s, p in zip(w, by_hour, pooled)]
    # boosted corrections: anchor hours -> all 96 hours, plus tomorrow's low/high
    targets = model['cfg.gbm_targets']
    corr = []
    for k, target in enumerate(targets):
        xb = x + list(array('f', [temps[target]]))  # boosters were trained on float32 inputs
        corr.append(_boost(xb, model, 'TG%02d' % k)[0])
    n_anchor = len(targets) - 2
    cmat = model['cfg.corr_matrix']
    final = list(temps)
    for h in range(96):
        row = cmat[h * n_anchor:(h + 1) * n_anchor]
        final[h] += sum(c * r for c, r in zip(corr, row))
    final[96] += corr[-2]
    final[99] += corr[-1]
    a = model['cfg.w_rhp'][0]
    rhp = [a * s + (1 - a) * p for s, p in
           zip(_ridge(x, model, 'R_S%02d' % hour), _ridge(x, model, 'R_L'))]
    precip = [_sigmoid(_boost(x, model, 'PG%02d' % j)[0]) for j in range(16)]
    weights, clim = model['cfg.pop_model_weight'], model['pop_clim']
    for d in range(3):
        if weights[d] < 1:
            month = (now + timedelta(days=d + 1)).month
            precip[13 + d] = weights[d] * precip[13 + d] + (1 - weights[d]) * clim[month - 1]
    cloud = [_softmax(_boost(x, model, 'CG%02d' % j, 3)) for j in range(15)]
    return dict(hourly=final[:96], lows=final[96:99], highs=final[99:102],
                humidity=[max(0., min(100., v)) for v in rhp[:12]], pressure=rhp[12:24],
                precip_hourly=precip[:12], precip_12h=precip[12], precip_days=precip[13:16],
                cloud_hourly=cloud[:12], cloud_days=cloud[12:15])


def _label(p_precip, cloud_probs, threshold):
    if p_precip >= threshold:
        return PRECIP_LABEL
    return LABELS[max(range(3), key=cloud_probs.__getitem__)]


def forecast(rows, model, reference_time=None):
    history = {}
    now = None
    for row in rows:
        stamp = datetime.fromisoformat(row['time_lst'])
        if stamp.tzinfo is not None or stamp.minute or stamp.second or stamp.microsecond:
            raise ValueError('Expected hourly timestamps in fixed local standard time (UTC-5)')
        now = max(now, stamp) if now else stamp
        if stamp >= now - HISTORY:
            history[stamp] = row
        if len(history) > 145:
            history = {t: r for t, r in history.items() if t >= now - HISTORY}
    if now is None:
        raise ValueError('No observations')
    if reference_time is not None and not 0 <= (reference_time - now).total_seconds() <= 5400:
        raise ValueError('Latest hourly input is in the future or over 90 minutes old')
    _, features = predictors(history, now)
    out = predict(features, now, model)
    hour_cut, day_cut = model['cfg.thresholds']
    hourly = []
    for h in range(12):
        hourly.append(dict(time_lst=str(now + (h + 1) * ONE_HOUR),
                           temperature_c=round(out['hourly'][h], 1),
                           humidity_pct=round(out['humidity'][h], 1),
                           pressure_kpa=round(out['pressure'][h], 2),
                           sky_estimate=_label(out['precip_hourly'][h], out['cloud_hourly'][h], hour_cut),
                           precip_probability_pct=round(100 * out['precip_hourly'][h])))
    daily = []
    for d in range(3):
        start = 23 - now.hour + 24 * d
        high = out['highs'][d]
        low = min(out['lows'][d], high)
        # If tomorrow starts inside the displayed 12 hours, include those
        # public hourly estimates in the daily bounds (same rule as v3).
        visible = hourly[start:12]
        if visible:
            low = min(low, min(r['temperature_c'] for r in visible))
            high = max(high, max(r['temperature_c'] for r in visible))
        daily.append(dict(date=str((now + timedelta(days=d + 1)).date()),
                          min_temperature_c=round(low, 1), max_temperature_c=round(high, 1), hours=24,
                          sky_estimate=_label(out['precip_days'][d], out['cloud_days'][d], day_cut),
                          precip_probability_pct=round(100 * out['precip_days'][d])))
    return dict(issued_at_lst=str(now), experimental=True, model_version='4.0',
                sky_method='trained on ECCC weather reports (Montreal-Trudeau airport, 1953-2026); '
                           'precipitation chances are calibrated probabilities',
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
        print(json.dumps(forecast(csv.DictReader(f), load_model(), reference), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
