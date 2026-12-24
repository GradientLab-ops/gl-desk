"""Django's own Postgres driver, minus a round trip: the database is far away, and Django asks it "are you there?" before every page."""
import time

from django.db.backends.postgresql import base

TRUSTED = 60  # seconds since the last answer in which the connection is taken to be alive


class DatabaseWrapper(base.DatabaseWrapper):
    checked = 0

    def connect(self):
        super().connect()
        self.checked = time.time()  # not monotonic(): that one stands still while a Mac sleeps, and sleep is what kills connections

    def is_usable(self):
        if not self.errors_occurred and time.time() - self.checked < TRUSTED:
            return True
        usable = super().is_usable()
        self.checked = time.time() if usable else 0
        return usable
