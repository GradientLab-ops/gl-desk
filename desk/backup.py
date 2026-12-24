"""Daily copies of the database and attachments, kept for 30 days."""
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from django.conf import settings
from django.core import serializers
from django.db import connection, transaction
from django.db.migrations.loader import MigrationLoader
from django.utils import timezone

KEEP = 30
FOLDER = settings.BACKUP_DIR


def backups():
    return sorted((p for p in FOLDER.glob("gldesk-*") if p.suffix in (".sqlite3", ".json")), reverse=True)


def write_json(path):
    """Every row of every table, deleted leads too, in the form `loaddata` reads.

    The tables are read as the applied migrations left them, so this also works just before an update, when the code is ahead of the database.
    """
    loader = MigrationLoader(connection)
    models = loader.project_state([n for n in loader.applied_migrations if n in loader.graph.nodes]).apps.get_models()
    skip = {"contenttypes.contenttype", "auth.permission", "sessions.session"}

    def rows():
        for model in models:
            if model._meta.label_lower not in skip:
                links = [f.name for f in model._meta.many_to_many]
                yield from model._base_manager.order_by("pk").prefetch_related(*links).iterator(chunk_size=2000)

    with transaction.atomic(), path.open("w") as file:
        if connection.vendor == "postgresql":  # all tables as of one moment, or a restore could miss a row another one points to
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        serializers.serialize("json", rows(), stream=file)


def make_backup(name=None):
    FOLDER.mkdir(mode=0o700, exist_ok=True)
    sqlite = connection.vendor == "sqlite"
    target = FOLDER / f"gldesk-{name or timezone.localtime().strftime('%Y-%m-%d-%H%M%S')}.{'sqlite3' if sqlite else 'json'}"
    part = target.with_suffix(".part")
    if sqlite:
        with closing(sqlite3.connect(settings.DATABASES["default"]["NAME"])) as live, closing(sqlite3.connect(part)) as copy:
            live.backup(copy)
    else:  # Supabase keeps its own daily backups too; this JSON copy loads back with loaddata.
        write_json(part)
    part.chmod(0o600)
    part.rename(target)
    if Path(settings.MEDIA_ROOT).exists():
        shutil.copytree(settings.MEDIA_ROOT, FOLDER / "media", dirs_exist_ok=True)
    for old in backups()[KEEP:]:
        old.unlink()
    return target


def daily_backup():
    if settings.ON_VERCEL:  # a copy in Vercel's wiped /tmp is no copy; Supabase keeps the daily backups there
        return
    today = timezone.localdate().isoformat()
    if not any(today in b.name for b in backups()):
        make_backup(today)
