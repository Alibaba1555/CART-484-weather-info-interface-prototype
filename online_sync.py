"""Optional Internet mode: download public forecasts, then go back to the station's hotspot.

The Pi's Wi-Fi can run the hotspot or join a network, not both. So:
1. If any connection already works (network cable), download without touching the hotspot.
2. Otherwise, at night, switch the Wi-Fi to the home network for a short time.
Whatever happens, the hotspot is started again. A separate systemd timer also restores it
if this program is killed halfway.

Wi-Fi switching needs a hotspot managed by NetworkManager. With any other set-up this
module never touches the Wi-Fi and only uses a cable.
Nothing measured by the station is sent. The request holds only the coordinates below.
"""
import json
import logging
import math
import os
import re
import subprocess
import tempfile
import threading
import time
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

ZONE = ZoneInfo('America/Toronto')
API = 'https://api.open-meteo.com/v1/forecast'
MODELS = ('gem_seamless', 'ecmwf_ifs025', 'gfs_seamless', 'icon_seamless')
VARIABLES = ('temperature_2m', 'precipitation', 'cloud_cover')
LATITUDE, LONGITUDE = 45.47, -73.74   # Montreal-Trudeau airport, where the correction was trained
HOME = 'meteo-internet'               # name of the saved home Wi-Fi connection
NIGHT = (3, 6)                        # local hours in which the hotspot may be switched off
RETRY = 1800                          # after a failed or postponed attempt
CABLE_EVERY = 3 * 3600                # with a cable, refresh every 3 hours
WATCHDOG = 'meteo-hotspot-restore'
WATCHDOG_SECONDS = 300
MAX_BYTES = 2_000_000


class SyncError(Exception):
    """message: French text for the page."""


# ------------------------------------------------------------------ download
def check(raw):
    """Validate the reply and keep only what the model uses."""
    hourly = raw.get('hourly') or {}
    times = hourly.get('time') or []
    if len(times) < 96 or any(b - a != 3600 for a, b in zip(times, times[1:])):
        raise ValueError('unexpected time axis')
    limits = {'temperature_2m': (-60, 60), 'precipitation': (0, 500), 'cloud_cover': (0, 100)}
    data = {}
    for name in VARIABLES:
        lo, hi = limits[name]
        data[name] = {}
        for m in MODELS:
            values = hourly.get(f'{name}_{m}')
            if isinstance(values, list) and len(values) == len(times):
                data[name][m] = [v if isinstance(v, (int, float)) and not isinstance(v, bool)
                                 and math.isfinite(v) and lo <= v <= hi else None for v in values]
    full = [m for m, v in data['temperature_2m'].items() if sum(x is not None for x in v) >= 96]
    if len(full) < 2:
        raise ValueError('fewer than two weather services in the reply')
    return times, data


def fetch(timeout=20):
    """Return (saved forecast, server time). Raises OSError/ValueError when it fails."""
    query = urlencode(dict(latitude=LATITUDE, longitude=LONGITUDE, hourly=','.join(VARIABLES),
                           models=','.join(MODELS), forecast_days=8, past_days=1,
                           timeformat='unixtime', timezone='GMT'))
    with urlopen(Request(API + '?' + query, headers={'User-Agent': 'CART484-weather-station/5'}), timeout=timeout) as r:
        body = r.read(MAX_BYTES + 1)
        date = r.headers.get('Date')
    if len(body) > MAX_BYTES:
        raise ValueError('reply too large')
    times, data = check(json.loads(body))
    server = parsedate_to_datetime(date).timestamp() if date else None
    return dict(fetched_at=server or time.time(), times=times, hourly=data, source='open-meteo.com'), server


def write_json(path, value):
    """Write in one step, so a power cut never leaves half a file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent, suffix='.tmp')
    try:
        with os.fdopen(handle, 'w', encoding='utf-8') as f:
            json.dump(value, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default


# ------------------------------------------------------------------ list of networks
def _unescape(text):
    """iw writes unusual bytes as \\xNN."""
    raw = re.sub(rb'\\x([0-9a-fA-F]{2})', lambda m: bytes([int(m[1], 16)]), text.encode('utf-8'))
    return raw.decode('utf-8', 'replace')


def parse_iw(text):
    """[(name, strength 0-100, needs a password, usable)] from `iw dev X scan`."""
    found = []
    for block in re.split(r'^BSS ', text, flags=re.M)[1:]:
        name = re.search(r'^\s*SSID: (.*)$', block, re.M)
        power = re.search(r'^\s*signal: (-?[\d.]+) dBm', block, re.M)
        wpa = re.search(r'^\s*(RSN|WPA):', block, re.M) is not None
        privacy = re.search(r'^\s*capability:.*Privacy', block, re.M) is not None
        usable = '802.1X' not in block and (wpa or not privacy)      # no company log-in, no WEP
        strength = max(0, min(100, round(2 * (float(power[1]) + 100)))) if power else 0
        found.append((_unescape(name[1]) if name else '', strength, wpa or privacy, usable))
    return found


def _fields(line):
    """Split a line of `nmcli -t`. Inside a value, nmcli puts a backslash before ':' and before a backslash."""
    parts, now, chars = [], '', iter(line)
    for c in chars:
        if c == '\\':
            now += next(chars, '')
        elif c == ':':
            parts.append(now)
            now = ''
        else:
            now += c
    return parts + [now]


def parse_nmcli(text):
    """Same, from `nmcli -t -f SSID,SIGNAL,SECURITY device wifi list`."""
    found = []
    for line in text.split('\n'):
        parts = _fields(line)
        if len(parts) == 3 and parts[1].isdigit():
            safe = parts[2].strip() not in ('', '--')
            found.append((parts[0], int(parts[1]), safe, '802.1X' not in parts[2] and 'WEP' not in parts[2]))
    return found


def tidy(found, own):
    """Strongest first, one line per name, without hidden networks and the station itself."""
    best = {}
    for name, strength, locked, usable in found:
        if usable and name.strip('\0 ') and name.isprintable() and name != own:
            if name not in best or strength > best[name]['strength']:
                best[name] = dict(name=name, strength=strength, password=locked)
    nets = sorted(best.values(), key=lambda n: -n['strength'])[:20]
    for n in nets:
        n['signal'] = 'bon' if n['strength'] >= 65 else 'moyen' if n['strength'] >= 45 else 'faible'
    return nets


# ------------------------------------------------------------------ Wi-Fi
class Wifi:
    """The few NetworkManager actions needed. `run` can be replaced in tests."""

    def __init__(self, run=None):
        self.run = run or self._run

    @staticmethod
    def _run(args, timeout=30):
        # English words, but in UTF-8: with plain "C", nmcli writes "J?r?me" for "Jérôme".
        done = subprocess.run(args, capture_output=True, encoding='utf-8', errors='replace', timeout=timeout,
                              env={**os.environ, 'LC_ALL': 'C.UTF-8', 'LANGUAGE': ''})
        return done.returncode, done.stdout

    def ok(self, *args, timeout=30):
        try:
            return self.run(list(args), timeout)[0] == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def out(self, *args, timeout=30):
        try:
            code, text = self.run(list(args), timeout)
            return text if code == 0 else ''
        except (OSError, subprocess.SubprocessError):
            return ''

    def hotspot(self):
        """(uuid, device) of the running hotspot, or None if NetworkManager does not run one."""
        for line in self.out('nmcli', '-t', '-f', 'UUID,TYPE,DEVICE', 'connection', 'show', '--active').splitlines():
            parts = line.split(':')
            if len(parts) == 3 and parts[1] == '802-11-wireless':
                if self.out('nmcli', '-g', '802-11-wireless.mode', 'connection', 'show', parts[0]).strip() == 'ap':
                    return parts[0], parts[2]
        return None

    def starts_at_boot(self, uuid):
        return self.out('nmcli', '-g', 'connection.autoconnect', 'connection', 'show', uuid).strip() == 'yes'

    def phones(self, device):
        """Number of phones on the hotspot, or None when unknown."""
        if not self.ok('iw', 'dev', device, 'info'):
            return None
        return self.out('iw', 'dev', device, 'station', 'dump').count('Station ')

    def device(self):
        """The Wi-Fi device, or None if NetworkManager cannot use it."""
        for line in self.out('nmcli', '-t', '-f', 'DEVICE,TYPE,STATE', 'device', 'status').splitlines():
            parts = _fields(line)
            if len(parts) == 3 and parts[1] == 'wifi' and parts[2] not in ('unmanaged', 'unavailable'):
                return parts[0]
        return None

    def ssid(self, connection):
        return self.out('nmcli', '-e', 'no', '-g', '802-11-wireless.ssid', 'connection', 'show', connection).rstrip('\n')

    def scan_with_hotspot(self, uuid, device):
        """Look around while the hotspot runs. Many Wi-Fi chips refuse: then the list is empty."""
        found = parse_iw(self.out('iw', 'dev', device, 'scan', 'ap-force', timeout=20))
        return tidy(found, self.ssid(uuid))

    def scan(self, device, own=''):
        """Look around while no hotspot runs."""
        ask = ('nmcli', '-t', '-f', 'SSID,SIGNAL,SECURITY', 'device', 'wifi', 'list', 'ifname', device, '--rescan')
        return tidy(parse_nmcli(self.out(*ask, 'yes', timeout=40) or self.out(*ask, 'no')), own)

    def scan_alone(self, uuid, device):
        """Stop the hotspot, then look around."""
        self.ok('nmcli', 'connection', 'down', 'uuid', uuid)
        return self.scan(device, self.ssid(uuid))

    def saved(self):
        return self.ok('nmcli', 'connection', 'show', HOME)

    def name(self):
        return self.ssid(HOME)

    def save(self, ssid, password):
        self.forget()
        args = ['nmcli', 'connection', 'add', 'type', 'wifi', 'con-name', HOME, 'ssid', ssid,
                'connection.autoconnect', 'no']     # never joined at start-up: the hotspot comes first
        if password:
            args += ['wifi-sec.key-mgmt', 'wpa-psk', 'wifi-sec.psk', password]
        if not self.ok(*args):
            self.forget()
            return False
        return True

    def forget(self):
        while self.saved() and self.ok('nmcli', 'connection', 'delete', HOME):
            pass

    def arm_watchdog(self, uuid):
        self.disarm_watchdog()
        return self.ok('systemd-run', '--unit', WATCHDOG, f'--on-active={WATCHDOG_SECONDS}',
                       'nmcli', '--wait', '60', 'connection', 'up', 'uuid', uuid)

    def disarm_watchdog(self):
        self.ok('systemctl', 'stop', WATCHDOG + '.timer')
        self.ok('systemctl', 'reset-failed', WATCHDOG + '.service')

    def up(self, *which):
        return self.ok('nmcli', '--wait', '60', 'connection', 'up', *which, timeout=75)

    def reboot(self):
        return self.ok('systemctl', 'reboot')


# ------------------------------------------------------------------ manager
class OnlineMode:
    def __init__(self, folder, demo=False, wifi=None, download=fetch, clock=time.time, sleep=time.sleep):
        folder = Path(folder)
        self.forecast_path = folder / 'online_forecast.json'
        self.state_path = folder / 'online_state.json'
        self.demo, self.download, self.clock, self.sleep = demo, download, clock, sleep
        self.wifi = None if demo else (wifi or Wifi())
        self.busy = threading.Lock()
        self.networks, self.networks_time = [], None
        self.state = {'enabled': False, 'last_success': None, 'last_try': None, 'last_error': None,
                      'last_reboot': None, 'via': None, **read_json(self.state_path, {})}
        self.saved = read_json(self.forecast_path, None)

    def remember(self, **changes):
        self.state.update(changes)
        try:
            write_json(self.state_path, self.state)
        except OSError:
            logging.exception('Could not save the online state')

    def current(self):
        """The last download for the forecast, or None when the mode is off."""
        return self.saved if self.state['enabled'] else None

    def store(self, result, via):
        saved, server = result
        if server and self.wifi and abs(server - self.clock()) > 60:
            # The Pi has no clock battery: after a power cut its time can be wrong.
            self.wifi.ok('date', '-u', '-s', '@%d' % server)
        write_json(self.forecast_path, saved)
        self.saved = saved
        self.remember(last_success=saved['fetched_at'], last_try=self.clock(), last_error=None, via=via)

    def direct(self):
        """Use a connection that already works (cable, or the computer in demo mode)."""
        try:
            self.store(self.download(), 'cable')
            return True
        except (OSError, ValueError) as error:
            logging.info('No direct Internet connection: %s', error)
            return False

    def through_wifi(self, force):
        """Leave the hotspot, download, come back. Raises SyncError."""
        wifi = self.wifi
        if not wifi.saved():
            raise SyncError('Aucun Wi-Fi enregistré.')
        spot = wifi.hotspot()
        if spot is None:
            raise SyncError('Le Wi-Fi de la station ne peut pas être changé automatiquement. Utilisez un câble réseau.')
        uuid, device = spot
        if not force and wifi.phones(device):
            raise SyncError('Mise à jour reportée : un téléphone utilise la station.')
        if not wifi.arm_watchdog(uuid):
            raise SyncError('La protection du Wi-Fi de la station n’est pas disponible. Rien n’a été changé.')
        problem, result = None, None
        try:
            if not wifi.up('id', HOME):
                problem = 'Connexion au Wi-Fi de la maison impossible. Si le mot de passe est faux, appuyez sur Oublier ce Wi-Fi et recommencez.'
            else:
                for attempt in range(4):
                    try:
                        result = self.download()
                        break
                    except (OSError, ValueError) as error:
                        logging.warning('Download attempt %d failed: %s', attempt + 1, error)
                        self.sleep(5)
                else:
                    problem = 'Wi-Fi connecté, mais le téléchargement a échoué.'
        finally:
            back = self.restore(uuid)
        if result:
            self.store(result, 'wifi')
        if not back:
            self.last_resort(uuid)
        if problem:
            raise SyncError(problem)

    def restore(self, uuid):
        for attempt in range(5):
            if self.wifi.up('uuid', uuid):
                self.wifi.disarm_watchdog()
                return True
            logging.error('Hotspot did not start (attempt %d)', attempt + 1)
            self.sleep(5)
        return False      # the watchdog stays armed

    def last_resort(self, uuid):
        """Restart the Pi, at most once a day, and only if the hotspot starts by itself at boot."""
        now = self.clock()
        if self.wifi.starts_at_boot(uuid) and now - (self.state['last_reboot'] or 0) > 86400:
            self.remember(last_reboot=now, last_error='Station redémarrée pour rétablir son Wi-Fi.')
            logging.error('Restarting to bring the hotspot back')
            self.wifi.reboot()

    def sync(self, force=False):
        """One attempt. Returns True on success."""
        if not self.busy.acquire(blocking=False):
            return False
        try:
            if self.direct():
                return True
            if self.demo:
                raise SyncError('Pas de connexion Internet.')
            self.through_wifi(force)
            return True
        except SyncError as error:
            self.remember(last_try=self.clock(), last_error=str(error))
            return False
        except Exception:
            logging.exception('Online update failed')
            self.remember(last_try=self.clock(), last_error='Mise à jour impossible.')
            return False
        finally:
            self.busy.release()

    def tick(self):
        """Called every few minutes by the web app."""
        if not self.state['enabled'] or self.busy.locked():
            return
        now = self.clock()
        since_try = now - (self.state['last_try'] or 0)
        since_ok = now - (self.state['last_success'] or 0)
        if since_try < 0 or since_ok < 0:      # the clock moved back
            since_try = since_ok = float('inf')
        local = datetime.fromtimestamp(now, ZONE)
        night = NIGHT[0] <= local.hour < NIGHT[1]
        if night and since_ok > 12 * 3600 and since_try >= RETRY:
            # A phone left connected all night must not block the update for ever:
            # from 5 a.m. it goes ahead anyway.
            self.sync(force=local.hour >= NIGHT[1] - 1)
        elif since_ok >= CABLE_EVERY and since_try >= RETRY and self.direct_only():
            pass

    def direct_only(self):
        """Daytime: a cable may be plugged in. Never touches the Wi-Fi."""
        if not self.busy.acquire(blocking=False):
            return False
        try:
            if self.direct():
                return True
            # keep the error shown from the last night, only note the time of this try
            self.remember(last_try=self.clock())
            return False
        finally:
            self.busy.release()

    # ---- page
    def status(self):
        return dict(enabled=self.state['enabled'], demo=self.demo, busy=self.busy.locked(),
                    last_success=self.state['last_success'], last_try=self.state['last_try'],
                    last_error=self.state['last_error'], via=self.state['via'],
                    network=(self.wifi.name() or None) if self.wifi else self.demo_network,
                    networks=self.networks if self.networks_time and 0 <= self.clock() - self.networks_time < 3600 else [])

    demo_network = None

    def look_around(self, pause=False):
        """Fill the list of networks. Returns True when the hotspot must be stopped to look.

        pause=False never stops the hotspot. pause=True stops it for about half a minute."""
        if not self.busy.acquire(blocking=False):
            raise SyncError('La station est déjà en train de travailler. Réessayez dans quelques minutes.')
        try:
            if self.demo:
                nets = tidy([('Démo Maison', 80, True, True), ('Démo Voisin', 50, True, True)], '')
            else:
                spot = self.wifi.hotspot()
                if spot is None:
                    # The Pi has joined a Wi-Fi, or its hotspot is off: looking around interrupts nothing.
                    device = self.wifi.device()
                    if device is None:
                        logging.warning('NetworkManager has no usable Wi-Fi device')
                        raise SyncError('Cette station ne peut ni chercher ni changer de Wi-Fi. Utilisez un câble réseau.')
                    nets = self.wifi.scan(device)
                elif not pause:
                    nets = self.wifi.scan_with_hotspot(*spot)
                    if not nets:
                        return True
                else:
                    if not self.wifi.arm_watchdog(spot[0]):
                        raise SyncError('La protection du Wi-Fi de la station n’est pas disponible. Rien n’a été changé.')
                    try:
                        nets = self.wifi.scan_alone(*spot)
                    finally:
                        if not self.restore(spot[0]):
                            self.last_resort(spot[0])
                    self.remember(last_error=None if nets else 'Aucun Wi-Fi trouvé. Écrivez le nom du Wi-Fi.')
            self.networks, self.networks_time = nets, self.clock()
            return False
        finally:
            self.busy.release()

    def configure(self, ssid, password):
        """Save the home Wi-Fi and switch the mode on. Without a name, keep the saved Wi-Fi (or use a cable)."""
        ssid, password = ssid.strip(), password
        if ssid:
            if len(ssid.encode('utf-8')) > 32 or not ssid.isprintable():
                raise SyncError('Nom du Wi-Fi invalide.')
            if password and not (8 <= len(password) <= 63 and password.isascii() and password.isprintable()):
                raise SyncError('Le mot de passe doit avoir entre 8 et 63 caractères.')
            if self.wifi and not self.wifi.save(ssid, password):
                raise SyncError('Impossible d’enregistrer ce Wi-Fi sur la station.')
            if self.demo:
                self.demo_network = ssid
        self.remember(enabled=True, last_error=None, last_try=None)

    def forget_wifi(self):
        """Erase the home Wi-Fi and its password, and go offline."""
        if self.wifi:
            self.wifi.forget()
            if self.wifi.saved():
                raise SyncError('Impossible d’effacer ce Wi-Fi.')
        self.demo_network = None
        self.disable()

    def disable(self):
        """Offline. The home Wi-Fi stays saved, so the password is typed only once."""
        self.saved = None
        self.forecast_path.unlink(missing_ok=True)
        self.remember(enabled=False, last_success=None, last_try=None, last_error=None, via=None)
