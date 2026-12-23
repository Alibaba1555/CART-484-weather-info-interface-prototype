"""Tests of the Internet option with a simulated Wi-Fi. Run: python3 -m unittest test_online"""
import json
import logging
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

import online_sync as S

logging.disable(logging.CRITICAL)
AP = 'ap-uuid'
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
NMCLI = 'Chez\\: nous:71:WPA2\n:60:WPA2\nBureau:90:WPA2 802.1X\nOuvert:30:\nMeteo:99:WPA2\n'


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

    def __init__(self, managed=True, phones=0, home_works=True, hotspot_failures=0, systemd=True, autoconnect='yes'):
        self.active, self.home, self.log = AP, None, []
        self.managed, self.phones, self.home_works = managed, phones, home_works
        self.failures, self.systemd, self.autoconnect = hotspot_failures, systemd, autoconnect
        self.watchdog = self.rebooted = self.live_scan = False

    def __call__(self, args, timeout):
        self.log.append(args)
        a = ' '.join(args)
        if 'show --active' in a:
            return 0, f'{self.active}:802-11-wireless:wlan0\nx:loopback:lo\n' if self.managed else 'x:loopback:lo\n'
        if '802-11-wireless.mode' in a:
            return 0, 'ap\n' if args[-1] == AP else 'infrastructure\n'
        if 'connection.autoconnect connection show' in a:
            return 0, self.autoconnect + '\n'
        if '802-11-wireless.ssid' in a and args[-1] == AP:
            return 0, 'Meteo\n'
        if ' scan ap-force' in a:
            return (0, IW) if self.live_scan else (240, '')
        if 'device wifi list' in a:
            return (0, NMCLI) if self.active is None else (0, 'Meteo:90:WPA2\n')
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
        self.assertEqual([n['name'] for n in mode.status()['networks']], ['Chez: nous', 'Ouvert'])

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
        for pi in (FakePi(systemd=False), FakePi(managed=False)):
            mode = self.make(pi)
            with self.assertRaises(S.SyncError):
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


if __name__ == '__main__':
    unittest.main()
