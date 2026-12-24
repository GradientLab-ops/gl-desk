import logging
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from desk.reminders import run_once

log = logging.getLogger(__name__)


def loop():
    while True:
        try:
            close_old_connections()
            run_once()
        except Exception:  # one bad round must not stop tomorrow's reminders
            log.exception("A reminder round failed")
        time.sleep(30)


class Command(BaseCommand):
    help = "Send reminders without the web app. `start` already does this."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Run one round and stop")

    def handle(self, once, **options):
        if once:
            return run_once()
        self.stdout.write("Reminders are running. Press Ctrl+C to stop.")
        try:
            loop()
        except KeyboardInterrupt:
            pass
