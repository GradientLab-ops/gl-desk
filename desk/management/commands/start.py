import logging
import sys
from logging.handlers import RotatingFileHandler
import threading

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.core.wsgi import get_wsgi_application
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from waitress import create_server

from desk.backup import make_backup
from desk.models import User

from .remind import loop


class Command(BaseCommand):
    help = "Start GL Desk: updates the database, serves the app and sends reminders."

    def add_arguments(self, parser):
        parser.add_argument("--port", type=int, default=8000)

    def handle(self, port, **options):
        settings.LOG_FILE.parent.mkdir(exist_ok=True)
        log_file = RotatingFileHandler(settings.LOG_FILE, maxBytes=2_000_000, backupCount=5)
        log_file.setLevel(logging.WARNING)
        log_file.setFormatter(logging.Formatter("{asctime} {levelname} {name}: {message}", style="{"))
        logging.getLogger().addHandler(log_file)
        executor = MigrationExecutor(connection)
        if executor.migration_plan(executor.loader.graph.leaf_nodes()):
            if executor.loader.applied_migrations:
                self.stdout.write(f"Backup made before updating: {make_backup()}")
            call_command("migrate", verbosity=0)
        try:
            # Only this computer can connect. Put a web server with HTTPS in front to share it.
            # Each thread keeps a database connection, and Supabase allows 15 in all: 6, one for reminders, and as many for a second copy.
            server = create_server(get_wsgi_application(), host="127.0.0.1", port=port, threads=6)
        except OSError:
            raise CommandError(f"Port {port} is in use. GL Desk may already be running in another terminal; stop that one first.")
        threading.Thread(target=loop, daemon=True).start()
        self.stdout.write(self.style.SUCCESS(f"GL Desk is running at http://localhost:{port}. Press Ctrl+C to stop."))
        if not User.objects.exists():
            self.stdout.write("There are no people yet. Run this in another terminal: bin/python manage.py createsuperuser")
        sys.stdout.flush()
        try:
            server.run()
        except KeyboardInterrupt:
            pass
        self.stdout.write("GL Desk has stopped.")
