"""Tests of the Internet option with a simulated Wi-Fi. Run: python3 -m unittest test_online"""
import json
import logging
import shutil
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path

import online_sync as S
import weather_store
from weather_model_v5.online import load_params, screen

logging.disable(logging.CRITICAL)
AP, OTHER = 'ap-uuid', 'other-uuid'      # the station's hotspot, and a Wi-Fi the Pi has joined by itself
IW = """BSS aa:bb:cc:dd:ee:01(on wlan0)
\tcapability: ESS Privacy ShortSlotTime (0x0411)
\tsignal: -48.00 dBm
\tSSID: Maison de J\\xc3\\xa9r\\xc3\\xb4me
\tRSN:\t * Version: 1
\t\t * Authentication suites: PSK
BSS aa:bb:cc:dd:ee:02(on wlan0)
\tcapability: ESS Privacy (0x0411)
\tsignal: -80.00 dBm
\tSSID: Maison de J\\xc3\\xa9r\\xc3\\xb4me
\tRSN:\t * Version: 1
\t\t * Authentication suites: PSK
BSS aa:bb:cc:dd:ee:03(on wlan0)
\tcapability: ESS (0x0401)
\tsignal: -75.00 dBm
\tSSID: Cafe
BSS aa:bb:cc:dd:ee:04(on wlan0)
\tcapability: ESS Privacy (0x0411)
\tsignal: -50.00 dBm
\tSSID: Concordia
\tRSN:\t * Version: 1
\t\t * Authentication suites: IEEE 802.1X
BSS aa:bb:cc:dd:ee:05(on wlan0)
\tcapability: ESS Privacy (0x0411)
\tsignal: -40.00 dBm
\tSSID: \\x00\\x00\\x00
\tRSN:\t * Version: 1
"""
# copied from a real nmcli 1.46
NMCLI = 'Bureau:90:WPA2 802.1X\n:88:WPA2\nMaison de Jérôme:70:WPA2\nChez\\: nous\\\\:61:WPA2\nMaison de Jérôme:35:WPA2\nOuvert:30:\nMeteo:99:WPA2\n'
DEVICES = 'wlan0:wifi:connected\np2p-dev-wlan0:wifi-p2p:disconnected\neth0:ethernet:unavailable\nlo:loopback:connected (externally)\n'


def reply(now):
    start = int(now // 3600 * 3600) - 86400
    times = [start + 3600 * i for i in range(216)]
    hourly = {'time': times}
    for v in S.VARIABLES:
        for m in S.MODELS:
            hourly[f'{v}_{m}'] = [1.0] * 216
    return {'hourly': hourly}


class FakePi:
    """Just enough nmcli / iw / systemd to follow what happens to the Wi-Fi."""

    def __init__(self, managed=True, phones=0, home_works=True, hotspot_failures=0, systemd=True, autoconnect='yes',
                 joined=False):
        self.active, self.home, self.log = OTHER if joined else AP, None, []
        self.managed, self.phones, self.home_works = managed, phones, home_works
        self.failures, self.systemd, self.autoconnect = hotspot_failures, systemd, autoconnect
        self.watchdog = self.rebooted = self.live_scan = False

    def __call__(self, args, timeout):
        self.log.append(args)
        a = ' '.join(args)
        if 'show --active' in a:
            return 0, f'{self.active}:802-11-wireless:wlan0\nx:loopback:lo\n' if self.managed else 'x:loopback:lo\n'
        if 'device status' in a:
            return 0, DEVICES if self.managed else DEVICES.replace('wlan0:wifi:connected', 'wlan0:wifi:unmanaged')
        if '802-11-wireless.mode' in a:
            return 0, 'ap\n' if args[-1] == AP else 'infrastructure\n'
        if 'connection.autoconnect connection show' in a:
            return 0, self.autoconnect + '\n'
        if '802-11-wireless.ssid' in a and args[-1] == AP:
            return 0, 'Meteo\n'
        if ' scan ap-force' in a:
            return (0, IW) if self.live_scan else (240, '')
        if 'device wifi list' in a:
            return 0, 'Meteo:90:WPA2\n' if self.active == AP else NMCLI
        if 'connection down' in a:
            self.active = None
            return 0, ''
        if '802-11-wireless.ssid' in a:
            return (0, self.home + '\n') if self.home else (10, '')
        if a == f'nmcli connection show {S.HOME}':
            return (0 if self.home else 10), ''
        if 'connection add' in a:
            self.home = args[args.index('ssid') + 1]
            return 0, ''
        if 'connection delete' in a:
            self.home = None
            return 0, ''
        if args[0] == 'systemd-run':
            self.watchdog = self.systemd
            return (0 if self.systemd else 1), ''
        if a.startswith('systemctl stop'):
            self.watchdog = False
            return 0, ''
        if a == 'systemctl reboot':
            self.rebooted = True
            return 0, ''
        if 'station dump' in a:
            return 0, 'Station aa:bb (on wlan0)\n' * self.phones
        if 'connection up uuid' in a:
            if self.failures:
                self.failures -= 1
                return 4, ''
            self.active = AP
            return 0, ''
        if 'connection up id' in a:
            self.active = 'home' if self.home_works else None
            return (0 if self.home_works else 4), ''
        return 0, ''

    def touched_wifi(self):
        return any(a[0] == 'nmcli' and 'up' in a for a in self.log)


class OnlineTest(unittest.TestCase):
    def make(self, pi, internet=True, clock=None, bad=None):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        clock = clock or time.time

        def download():
            if bad:
                raise bad
            if pi.active != 'home' or not internet:
                raise OSError('no route')
            times, data = S.check(reply(clock()))
            return dict(fetched_at=clock(), times=times, hourly=data), clock()
        mode = S.OnlineMode(self.dir.name, wifi=S.Wifi(pi), download=download, clock=clock, sleep=lambda s: None)
        mode.configure('Maison de Jérôme', 'motdepasse:1\\2')
        return mode

    def back(self, pi):
        self.assertEqual(pi.active, AP)
        self.assertFalse(pi.watchdog)

    def test_success(self):
        pi = FakePi()
        mode = self.make(pi)
        self.assertTrue(mode.sync())
        self.back(pi)
        self.assertIsNotNone(mode.current())
        again = S.OnlineMode(self.dir.name, wifi=S.Wifi(pi))
        self.assertIsNotNone(again.current())          # survives a restart

    def test_wrong_password_or_out_of_range(self):
        pi = FakePi(home_works=False)
        mode = self.make(pi)
        self.assertFalse(mode.sync())
        self.back(pi)
        self.assertIn('mot de passe', mode.status()['last_error'])

    def test_wifi_without_internet(self):
        pi = FakePi()
        mode = self.make(pi, internet=False)
        self.assertFalse(mode.sync())
        self.back(pi)

    def test_unexpected_crash_still_restores(self):
        pi = FakePi()
        mode = self.make(pi)
        calls = []

        def crash():
            calls.append(1)
            if len(calls) == 1:
                raise OSError('no cable')
            raise RuntimeError('boom')
        mode.download = crash
        self.assertFalse(mode.sync())
        self.back(pi)

    def test_hotspot_needs_several_tries(self):
        pi = FakePi(hotspot_failures=3)
        self.assertTrue(self.make(pi).sync())
        self.back(pi)
        self.assertFalse(pi.rebooted)

    def test_hotspot_never_returns_restarts_once(self):
        pi = FakePi(hotspot_failures=99)
        mode = self.make(pi)
        mode.sync()
        self.assertTrue(pi.rebooted and pi.watchdog)
        pi.rebooted = False
        pi.active = AP
        mode.sync()
        self.assertFalse(pi.rebooted)                  # at most one restart a day

    def test_no_restart_if_hotspot_does_not_start_at_boot(self):
        pi = FakePi(hotspot_failures=99, autoconnect='no')
        self.make(pi).sync()
        self.assertFalse(pi.rebooted)

    def test_phone_connected(self):
        pi = FakePi(phones=1)
        mode = self.make(pi)
        self.assertFalse(mode.sync())
        self.assertFalse(pi.touched_wifi())
        self.assertTrue(mode.sync(force=True))
        self.back(pi)

    def test_other_hotspot_software_is_left_alone(self):
        pi = FakePi(managed=False)
        self.assertFalse(self.make(pi).sync(force=True))
        self.assertFalse(pi.touched_wifi())

    def test_no_watchdog_no_change(self):
        pi = FakePi(systemd=False)
        self.assertFalse(self.make(pi).sync(force=True))
        self.assertFalse(pi.touched_wifi())

    def test_schedule(self):
        clock = [datetime(2026, 12, 22, 12, 0, tzinfo=S.ZONE).timestamp()]
        pi = FakePi(phones=1)
        mode = self.make(pi, clock=lambda: clock[0])
        ran = []
        for _ in range(60 * 24 * 2):
            was = mode.state['last_success']
            mode.tick()
            if mode.state['last_success'] != was:
                ran.append(datetime.fromtimestamp(clock[0], S.ZONE).strftime('%d %H'))
            elif not pi.active == AP:
                self.fail('hotspot off')
            clock[0] += 60
        self.assertEqual(ran, ['23 05', '24 05'])      # postponed for the phone until 5 a.m.
        pi.phones = 0
        clock[0] = datetime(2026, 12, 25, 2, 0, tzinfo=S.ZONE).timestamp()
        for _ in range(120):
            mode.tick()
            clock[0] += 60
        self.assertEqual(datetime.fromtimestamp(mode.state['last_success'], S.ZONE).hour, 3)

    def test_off_by_default_and_when_disabled(self):
        pi = FakePi()
        with tempfile.TemporaryDirectory() as folder:
            mode = S.OnlineMode(folder, wifi=S.Wifi(pi), download=lambda: self.fail('must not download'))
            for _ in range(5):
                mode.tick()
            self.assertIsNone(mode.current())
        mode = self.make(pi)
        mode.sync()
        mode.disable()
        self.assertIsNone(mode.current())
        self.assertEqual(pi.home, 'Maison de Jérôme')   # the password is typed only once
        mode.configure('', '')
        self.assertTrue(mode.sync())
        self.assertIsNotNone(mode.current())
        mode.forget_wifi()
        self.assertIsNone(pi.home)
        self.assertFalse(mode.status()['enabled'])
        self.assertEqual(sorted(p.name for p in Path(self.dir.name).iterdir()), ['online_state.json'])

    def test_password_is_never_shown_or_stored_by_the_app(self):
        mode = self.make(FakePi())
        mode.sync()
        text = json.dumps(mode.status()) + ''.join(p.read_text() for p in Path(self.dir.name).iterdir())
        self.assertNotIn('motdepasse', text)

    def test_search_with_hotspot_running(self):
        pi = FakePi()
        pi.live_scan = True
        mode = self.make(pi)
        self.assertFalse(mode.look_around())
        self.assertEqual([(n['name'], n['signal'], n['password']) for n in mode.status()['networks']],
                         [('Maison de Jérôme', 'bon', True), ('Cafe', 'moyen', False)])
        self.assertFalse(pi.touched_wifi())

    def test_search_with_a_pause(self):
        pi = FakePi()
        mode = self.make(pi)
        self.assertTrue(mode.look_around())            # refused: asks before stopping the hotspot
        self.assertFalse(pi.touched_wifi())
        self.assertFalse(mode.look_around(pause=True))
        self.back(pi)
        self.assertEqual([n['name'] for n in mode.status()['networks']], ['Maison de Jérôme', 'Chez: nous\\', 'Ouvert'])

    def test_search_when_the_pi_has_joined_a_wifi(self):
        for pause in (False, True):
            pi = FakePi(joined=True)                   # no hotspot is running
            mode = self.make(pi)
            self.assertFalse(mode.look_around(pause=pause))
            self.assertEqual([(n['name'], n['password']) for n in mode.status()['networks']],
                             [('Meteo', True), ('Maison de Jérôme', True), ('Chez: nous\\', True), ('Ouvert', False)])
            self.assertEqual(pi.active, OTHER)
            self.assertFalse(pi.touched_wifi() or pi.watchdog)

    def test_nothing_found(self):
        pi = FakePi(joined=True)
        mode = self.make(pi)
        mode.wifi.scan = lambda device, own='': []
        self.assertFalse(mode.look_around())
        self.assertEqual(mode.status()['networks'], [])

    @unittest.skipUnless(shutil.which('sh'), 'needs a Unix shell')
    def test_accents_survive_the_command_line(self):
        self.assertEqual(S.Wifi._run(['sh', '-c', 'printf "%s %s" "$LC_ALL" "$1"', 'x', 'Jérôme']), (0, 'C.UTF-8 Jérôme'))

    def test_search_crash_restores_hotspot(self):
        pi = FakePi()
        mode = self.make(pi)

        def crash(uuid, device):
            pi.active = None
            raise RuntimeError('boom')
        mode.wifi.scan_alone = crash
        with self.assertRaises(RuntimeError):
            mode.look_around(pause=True)
        self.back(pi)
        self.assertFalse(mode.busy.locked())

    def test_search_without_protection_or_networkmanager(self):
        for pi, words in ((FakePi(systemd=False), 'protection'), (FakePi(managed=False), 'câble')):
            mode = self.make(pi)
            with self.assertRaisesRegex(S.SyncError, words):
                mode.look_around(pause=True)
            self.assertFalse(pi.touched_wifi())

    def test_bad_replies(self):
        good = reply(time.time())
        S.check(good)
        for change in ({}, {'hourly': {}}, {'hourly': {'time': [1, 2]}}, {'hourly': {'time': good['hourly']['time']}}):
            with self.assertRaises(ValueError):
                S.check(change)
        good['hourly']['temperature_2m_gem_seamless'][5] = 999
        self.assertIsNone(S.check(good)[1]['temperature_2m']['gem_seamless'][5])

    def test_input_rules(self):
        mode = self.make(FakePi())
        for ssid, password in (('x' * 33, ''), ('ok', 'short'), ('a\nb', '')):
            with self.assertRaises(S.SyncError):
                mode.configure(ssid, password)


class StationIndoorsTest(unittest.TestCase):
    """A reading that cannot be outdoor air must not bend the public forecast (1 degree everywhere here)."""
    now = datetime(2026, 12, 23, 16)                                   # local standard time

    def setUp(self):
        self.utc = (self.now - datetime(1970, 1, 1)).total_seconds() + 5 * 3600
        times, data = S.check(reply(self.utc))
        self.saved = dict(fetched_at=self.utc - 720, times=times, hourly=data)

    def screen(self, temperatures, saved=None):
        readings = {self.now - timedelta(hours=lag): (t, 35., 101.7) for lag, t in temperatures.items()}
        kept, doubt = screen(readings, self.now, saved or self.saved, load_params())
        return {int((self.now - when).total_seconds() // 3600): v for when, v in kept.items()}, doubt

    def test_outdoor_readings_are_used(self):
        kept, doubt = self.screen({0: 4., 1: 3., 2: -4., 60: 24.})     # 60 h ago: older than the download
        self.assertIsNone(doubt)
        self.assertEqual({lag: v[0] for lag, v in kept.items()}, {0: 4., 1: 3., 2: -4., 60: 24.})

    def test_indoor_readings_are_set_aside(self):
        kept, doubt = self.screen({0: 24., 1: 24., 60: 24.})
        self.assertEqual(doubt['measured'], 24.)
        self.assertAlmostEqual(doubt['expected'], 1., delta=1.5)
        self.assertEqual(sorted(kept), [0, 1])                          # what cannot be checked is dropped
        for t, rh, p in kept.values():
            self.assertAlmostEqual(t, 1., delta=1.5)
            self.assertEqual((rh, p), (70., 101.7))                     # the pressure is the same indoors

    def test_back_outside(self):
        kept, doubt = self.screen({0: 2., 1: 24., 2: 24.})
        self.assertIsNone(doubt)
        self.assertEqual(kept[0], (2., 35., 101.7))
        self.assertLess(max(kept[1][0], kept[2][0]), 3.)

    def test_no_check_without_a_recent_download(self):
        old = dict(self.saved, fetched_at=self.utc - 6 * 86400)
        self.assertEqual(self.screen({0: 24.}, old), ({0: (24., 35., 101.7)}, None))

    def page(self, temperature):
        weather_store._model['key'] = None                              # forget the forecast of the other case
        rows = [dict(time=self.utc - 300 * k, temperature=temperature, humidity=35., pressure=1017.) for k in range(36, -1, -1)]
        return weather_store.forecast(rows, self.utc, self.saved)

    def test_page(self):
        inside, outside = self.page(24.), self.page(4.)
        self.assertRegex(inside['note'], 'elle indique 24 degrés, .* environ [12] degrés? dehors')
        self.assertEqual([weather_store._degrees(x) for x in (-7.4, -1.2, -.3, 1.4, 1.6)],
                         ['-7 degrés', '-1 degré', '0 degré', '1 degré', '2 degrés'])
        self.assertIn('à l’intérieur', inside['note'])
        self.assertLess(max(h['temperature'] for h in inside['hourly']), 3.)
        self.assertLess(max(d['max'] for d in inside['daily']), 4.)
        self.assertIn('corrigées avec les mesures de la station', outside['note'])
        self.assertGreater(outside['hourly'][0]['temperature'], 3.)     # a believable reading still counts


if __name__ == '__main__':
    unittest.main()
