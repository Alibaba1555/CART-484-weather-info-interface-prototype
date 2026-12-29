"""Keep the station's clock right without Internet.

A Raspberry Pi 3 has no clock battery. When it is switched on again, its clock goes on from the time it was
switched off, so the readings and the hours of the forecast are late. A phone knows the time. When the page is
opened and the two clocks disagree, the page sends the phone's time and the station sets its own clock.
Readings stored while the clock was wrong get the right time too. Standard library only.
"""
import logging
import subprocess
import threading
import time

from weather_store import move_readings

LIMIT = 90                 # seconds: smaller differences are left alone
EARLIEST = 1796083200      # December 1, 2026. A phone set to an older date is not believed.
LATEST = 4102444800        # January 1, 2100


def _run(args):
    try:
        done = subprocess.run(args, capture_output=True, encoding='utf-8', errors='replace', timeout=10)
        return done.returncode, done.stdout
    except (OSError, subprocess.SubprocessError):
        return 1, ''


class StationClock:
    def __init__(self, db_path, run=_run, now=time.time, steady=time.monotonic):
        self.db_path, self.run, self.now, self.steady = db_path, run, now, steady
        self.lock = threading.Lock()
        self.saved = []                        # readings stored since this program started, by 5-minute slot
        self.base = now() - steady()           # changes only when somebody sets the clock

    def _follow(self):
        """If the clock was set since the last look (by a phone or from the Internet), move this session's readings."""
        base = self.now() - self.steady()
        jump, self.base = base - self.base, base
        if abs(jump) > LIMIT:
            logging.warning('The clock moved by %.0f s; %d readings move with it', jump, len(self.saved))
            self.saved = move_readings(self.db_path, self.saved, jump)

    def note(self, slot):
        """Call after each stored reading. slot: what weather_store.save returned."""
        with self.lock:
            self._follow()
            if slot is not None:
                self.saved = self.saved[-9000:] + [slot]        # about a month

    def from_internet(self):
        """True when the system set its clock from the Internet in the last hours: then it knows better than a phone."""
        code, text = self.run(['timedatectl', 'show', '-p', 'NTPSynchronized', '--value'])
        return code == 0 and text.strip() == 'yes'

    def correct(self, phone):
        """phone: seconds since 1970. Returns True when the station's clock was changed."""
        with self.lock:
            self._follow()
            if not EARLIEST <= phone < LATEST or abs(phone - self.now()) <= LIMIT or self.from_internet():
                return False
            if self.run(['date', '-u', '-s', '@%.3f' % phone])[0] != 0:
                logging.error('The clock is wrong and could not be set. The website must run as root.')
                return False
            self._follow()
            return True
