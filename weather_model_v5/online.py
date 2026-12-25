"""Online add-on for weather model v5: public forecasts corrected for this station.

Input: the last forecast downloaded from Open-Meteo (four weather services) plus the
station's own readings. Output: the same fields as the offline model. Hours that the
download no longer covers well keep the offline model's values. Readings that cannot be
outdoor air (station indoors or in full sun) are not used. Standard library only.
"""
import json
import math
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MODELS = ('gem_seamless', 'ecmwf_ifs025', 'gfs_seamless', 'icon_seamless')
VARIABLES = ('temperature_2m', 'precipitation', 'cloud_cover')
EPOCH = datetime(1970, 1, 1)
USUAL_HUMIDITY = 70.     # used when the station's own reading is set aside


def load_params(path=None):
    return json.loads(Path(path or ROOT / 'online.json').read_text(encoding='utf-8'))


def _dot(w, x):
    return sum(a * b for a, b in zip(w, x))


def _sig(t):
    t = max(-30., min(30., t))
    return 1 / (1 + math.exp(-t))


class Download:
    """One saved download. Hours are counted as in the model: UTC-5 hours since 1970."""

    def __init__(self, saved, params):
        self.p = params
        self.fetched = saved['fetched_at'] / 3600 - 5
        self.first = int(saved['times'][0] // 3600) - 5
        self.data = saved['hourly']
        self.n = len(saved['times'])

    def lead_class(self, hour):
        """1 = made up to a day ahead, 2 = up to two days... (6 h allowance for publication)."""
        return max(1, math.ceil((hour - self.fetched + 6) / 24))

    def values(self, variable, hour):
        i = hour - self.first
        if not 0 <= i < self.n:
            return []
        out = []
        for m in MODELS:
            v = self.data.get(variable, {}).get(m)
            v = v[i] if v and i < len(v) else None
            out.append(v if isinstance(v, (int, float)) and math.isfinite(v) else None)
        return out

    def temperature(self, hour):
        """Corrected temperature, or None when the download does not cover this hour."""
        N = self.lead_class(hour)
        vals = self.values('temperature_2m', hour)
        good = [v for v in vals if v is not None]
        if N > 7 or len(good) < 2:
            return None
        mu = sum(good) / len(good)
        a, h = math.tau * (_day_of_year(hour) / 365.2425), math.tau * (hour % 24) / 24
        sa, ca, sh, ch = math.sin(a), math.cos(a), math.sin(h), math.cos(h)
        x = [1., mu / 10] + [0. if v is None else v - mu for v in vals]
        x += [sa, ca, sh, ch, math.sin(2 * h), math.cos(2 * h), sa * sh, sa * ch, ca * sh, ca * ch]
        return mu + _dot(self.p['temperature'][N - 1], x)

    def rain(self, hour):
        """(mean log amount, share of services with rain) or None."""
        good = [v for v in self.values('precipitation', hour) if v is not None]
        if self.lead_class(hour) > 7 or len(good) < 2:
            return None
        return sum(math.log1p(4 * max(0., v)) for v in good) / len(good), sum(v >= .1 for v in good) / len(good)

    def cloud(self, hour):
        good = [v for v in self.values('cloud_cover', hour) if v is not None]
        if self.lead_class(hour) > 7 or len(good) < 2:
            return None
        return sum(good) / len(good) / 100


def _day_of_year(hour):
    t = EPOCH + timedelta(hours=hour)
    return (t - datetime(t.year, 1, 1)).total_seconds() / 86400


def _nowcast(table, h):
    """Coefficients at lead h, interpolated between the fitted leads."""
    leads = sorted(int(k) for k in table)
    if h >= leads[-1]:
        return [0.] * 4 if h > leads[-1] else table[str(h)]
    for a, b in zip(leads, leads[1:]):
        if a <= h <= b:
            w = (h - a) / (b - a)
            return [x + (y - x) * w for x, y in zip(table[str(a)], table[str(b)])]
    return table[str(leads[0])]


def _sky(p1, p2):
    p2 = min(p1, p2)
    return [1 - p1, p1 - p2, p2]


def screen(readings, now, saved, params):
    """Set aside readings that cannot be outdoor air.

    readings: {time: (temperature, humidity, pressure)}. An hour whose temperature is further from the
    corrected public forecast than params['station_gap'] takes the forecast's temperature and a usual
    humidity. The pressure is kept: it is the same indoors. Returns (readings, None), or
    (readings, {'measured', 'expected'}) when the latest reading itself was set aside.
    """
    d = Download(saved, params)
    if not _fresh(d, _hour(now), params):
        return readings, None
    kept, unknown, doubt = {}, [], None
    for when, (t, rh, p) in readings.items():
        hour = _hour(when)
        guess = d.temperature(hour)
        if guess is None:
            unknown.append(when)
        elif abs(t - guess) > params['station_gap'][d.lead_class(hour) - 1]:
            if when == now:
                doubt = {'measured': t, 'expected': guess}
            t, rh = guess, USUAL_HUMIDITY
        kept[when] = (t, rh, p)
    if doubt:
        for when in unknown:      # older than the download: cannot be checked, so not trusted either
            del kept[when]
    return kept, doubt


def _hour(when):
    return int((when - EPOCH).total_seconds() // 3600)


def _fresh(download, hour, params):
    return -2 <= hour - download.fetched < 24 * params['max_age_days']


def combine(out, history, saved, params, trust_station=True):
    """Replace offline values by corrected online ones where they are better. Returns a new dict.

    trust_station=False: the latest reading was set aside (see `screen`). The public forecast is then
    used alone, for as long as it covers the hour.
    """
    d, n0 = Download(saved, params), history.n0
    age = n0 - d.fetched
    if not _fresh(d, n0, params):
        return dict(out, source='offline')
    k = min(int(max(0, age) // 24), len(params['nowcast']) - 1)
    raw = [d.temperature(n0 + h) for h in range(1, 97)]
    if any(v is None for v in raw[:12]):
        return dict(out, source='offline')
    # how far the download is from the station right now, and over the last hours
    errors = []
    for lag in (0, 1, 3):
        guess = d.temperature(n0 - lag)
        j = min(lag, history.K)
        t = history.temperature(j)
        errors.append(0. if guess is None or not trust_station else t - guess)
    new = dict(out)
    hourly = []
    for h in range(1, 97):
        N = d.lead_class(n0 + h)
        too_old = h <= 12 and k > params['max_age_first_12h'] and trust_station
        if raw[h - 1] is None or N > params['max_lead_class'] or too_old:
            hourly.append(None)
        else:
            hourly.append(raw[h - 1] + _dot(_nowcast(params['nowcast'][k], h), [1.] + errors))
    used = [v is not None for v in hourly]
    new['hourly'] = [o if v is None else v for v, o in zip(hourly, out['hourly'])]
    start = 23 - history.now.hour
    lows, highs = list(out['lows']), list(out['highs'])
    precip_days, cloud_days = list(out['precip_days']), list(out['cloud_days'])
    days_used = []
    for i in range(3):
        a = start + 24 * i                       # index of midnight in `hourly`
        N = d.lead_class(n0 + a + 1 + 12)
        ok = all(used[a:a + 24]) and N <= 7
        days_used.append(ok)
        if not ok:
            continue
        day = new['hourly'][a:a + 24]
        lows[i] = min(day) + params['low'][N - 1]
        highs[i] = max(day) + params['high'][N - 1]
        rain = [d.rain(n0 + a + 1 + q) for q in range(24)]
        if all(rain):
            precip_days[i] = _sig(_dot(params['wet_day'][N - 1], [1., sum(r[0] for r in rain) / 24,
                                                                sum(r[1] for r in rain) / 24, max(r[1] for r in rain)]))
        cc = [d.cloud(n0 + a + 1 + q) for q in range(24)]
        if None not in cc:
            x = [1., sum(cc) / 24]
            cloud_days[i] = _sky(_sig(_dot(params['sky_day'][0], x)), _sig(_dot(params['sky_day'][1], x)))
    rhz = (history.RH[0] - 70) / 25
    dp3 = history.P[0] - history.P[min(3, history.K)]
    precip, cloud = list(out['precip_hourly']), list(out['cloud_hourly'])
    if k <= params['max_age_rain_12h'] or not trust_station:
        rain = [d.rain(n0 + h) for h in range(0, 14)]
        cc = [d.cloud(n0 + h) for h in range(0, 14)]
        if all(rain):
            for h in range(1, 13):
                f = math.exp(-h / 6)
                x = [1., rain[h][0], rain[h][1], (rain[h - 1][1] + rain[h + 1][1]) / 2, rhz * f, dp3 * f]
                value = _sig(_dot(params['wet_hour'][d.lead_class(n0 + h) - 1], x))
                # The first two hours: the station's own model is as good, so average the two.
                precip[h - 1] = (value + precip[h - 1]) / 2 if h <= 2 and trust_station else value
            r = rain[1:13]
            x = [1., sum(v[0] for v in r) / 12, sum(v[1] for v in r) / 12, max(v[1] for v in r), rhz, dp3]
            new['precip_12h'] = max(_sig(_dot(params['wet_12h'][d.lead_class(n0 + 6) - 1], x)), max(precip))
        if None not in cc:
            for h in range(1, 13):
                x = [1., cc[h], (cc[h - 1] + cc[h] + cc[h + 1]) / 3]
                cloud[h - 1] = _sky(_sig(_dot(params['sky_hour'][0], x)), _sig(_dot(params['sky_hour'][1], x)))
    new.update(lows=lows, highs=highs, precip_days=precip_days, cloud_days=cloud_days,
               precip_hourly=precip, cloud_hourly=cloud, source='online', online_age_hours=round(max(0., age), 1),
               online_first_12h=all(used[:12]), online_days=days_used)
    return new
