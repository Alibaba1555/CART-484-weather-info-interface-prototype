"""Clock tests without a Pi: python3 -m unittest test_clock"""
import logging
import tempfile
import unittest
from pathlib import Path

import weather_store as W
from station_clock import StationClock

logging.disable(logging.CRITICAL)
TRUE = 1798512780.                      # December 28, 2026, 9:53 p.m. in Montréal
STATS = dict(temperature=24.8, humidity=35., pressure=1011., gas=None, air_quality=None)


class FakePi:
    """A clock that is late, as after being switched off."""
    def __init__(self, late, internet=False, allowed=True):
        self.true, self.uptime, self.shift = TRUE, 60., -late
        self.internet, self.allowed, self.commands = internet, allowed, []

    def now(self):
        return self.true + self.shift

    def steady(self):
        return self.uptime

    def wait(self, seconds):
        self.true += seconds
        self.uptime += seconds

    def run(self, args):
        self.commands.append(args)
        if args[0] == 'timedatectl':
            return 0, 'yes\n' if self.internet else 'no\n'
        if not self.allowed:
            return 1, ''
        self.shift = float(args[3][1:]) - self.true
        return 0, ''


class ClockTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.db = Path(self.folder.name) / 'weather.db'

    def tearDown(self):
        self.folder.cleanup()

    def start(self, pi):
        return StationClock(self.db, run=pi.run, now=pi.now, steady=pi.steady)

    def times(self):
        with W.connect(self.db) as con:
            return [r[0] for r in con.execute('SELECT time FROM readings ORDER BY time')]

    def test_phone_corrects_clock_and_readings(self):
        late = 20 * 60
        W.save(self.db, STATS, TRUE - 28 * 60)                          # before it was switched off: right
        pi = FakePi(late)
        clock = self.start(pi)
        for _ in range(3):                                              # 10 minutes with the wrong time
            clock.note(W.save(self.db, STATS, pi.now()))
            pi.wait(300)
        self.assertTrue(clock.correct(pi.true))
        self.assertAlmostEqual(pi.now(), pi.true, places=2)
        got = self.times()
        self.assertEqual(got[0], TRUE - 28 * 60)                        # not touched
        for a, b in zip(got[1:], (TRUE, TRUE + 300, TRUE + 600)):
            self.assertAlmostEqual(a, b, places=1)
        self.assertFalse(clock.correct(pi.true + 5))                    # now they agree
        clock.note(W.save(self.db, STATS, pi.now()))
        self.assertEqual(len(self.times()), 5)

    def test_clock_set_from_the_internet_moves_readings_too(self):
        pi = FakePi(8 * 3600)
        clock = self.start(pi)
        clock.note(W.save(self.db, STATS, pi.now()))
        pi.wait(300)
        pi.shift = 0                                                    # done by the system, not by a phone
        clock.note(W.save(self.db, STATS, pi.now()))
        self.assertEqual([round(t - TRUE) for t in self.times()], [0, 300])

    def test_small_differences_are_left_alone(self):
        pi = FakePi(60)
        self.assertFalse(self.start(pi).correct(pi.true))
        self.assertEqual(pi.commands, [])

    def test_unbelievable_phones(self):
        for value in (0., 1577836800., float('nan'), float('inf'), 5e9):
            pi = FakePi(3600)
            self.assertFalse(self.start(pi).correct(value))
            self.assertEqual(pi.commands, [])

    def test_internet_time_wins_over_a_phone(self):
        pi = FakePi(0, internet=True)
        self.assertFalse(self.start(pi).correct(pi.true + 7200))
        self.assertEqual(pi.shift, 0)

    def test_not_allowed_to_set_the_clock(self):
        pi = FakePi(3600, allowed=False)
        clock = self.start(pi)
        clock.note(W.save(self.db, STATS, pi.now()))
        self.assertFalse(clock.correct(pi.true))
        self.assertEqual(self.times(), [TRUE - 3600])

    def test_web_address(self):
        import webapp
        pi = FakePi(1200)
        clock = self.start(pi)
        app = webapp.create_app(object(), self.db, clock=clock)
        page = app.test_client()
        self.assertEqual(page.post('/api/clock', data='x').status_code, 400)
        self.assertEqual(page.post('/api/clock', json={'time': True}).status_code, 400)
        self.assertEqual(page.post('/api/clock', json={'time': pi.true}).get_json(), {'changed': True})
        self.assertEqual(page.post('/api/clock', json={'time': pi.true}).get_json(), {'changed': False})
        self.assertIn('station_time', page.get('/api/stats').get_json())
        demo = webapp.create_app(object(), self.db, demo=True, clock=self.start(FakePi(1200))).test_client()
        self.assertEqual(demo.post('/api/clock', json={'time': pi.true}).get_json(), {'changed': False})


if __name__ == '__main__':
    unittest.main()
