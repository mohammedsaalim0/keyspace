"""Management command to restore KeySpace database and private file storage from backup."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from django.conf import settings
from django.core.management import BaseCommand, CommandError, call_command

from workspaces.storage import _get_s3_client


class Command(BaseCommand):
    help = "Restore KeySpace database records and private files from a backup_keyspace snapshot."

    def add_arguments(self, parser):
        parser.add_argument(
            "snapshot_dir",
            help="Path to the timestamped keyspace-<UTC> backup directory.",
        )
        parser.add_argument(
            "--flush",
            action="store_true",
            help="Flush existing database tables before loading database.json fixture.",
        )

    def handle(self, *args, **options):
        snap_dir = Path(options["snapshot_dir"]).resolve()
        if not snap_dir.is_dir():
            raise CommandError(f"Backup directory does not exist: {snap_dir}")

        manifest_path = snap_dir / "manifest.json"
        if manifest_path.exists():
            json.loads(manifest_path.read_text(encoding="utf-8"))

        db_method = self._restore_database(snap_dir, flush=bool(options["flush"]))
        restored_files = self._restore_files(snap_dir)
        self.stdout.write(
            self.style.SUCCESS(
                f"Restore completed from {snap_dir} ({db_method}, {restored_files} files)"
            )
        )

    def _restore_database(self, snap_dir: Path, *, flush: bool) -> str:
        sql_path = snap_dir / "database.sql"
        json_path = snap_dir / "database.json"
        db_url = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL")
        psql = shutil.which("psql")

        if sql_path.exists() and db_url and db_url.startswith(("postgres://", "postgresql://")) and psql:
            subprocess.run([psql, db_url, "-f", str(sql_path)], check=True)
            return "psql"

        if not json_path.exists():
            raise CommandError(f"No restorable database dump found in {snap_dir}")

        if flush:
            call_command("flush", interactive=False, verbosity=0)
        call_command("loaddata", str(json_path), verbosity=0)
        return "django_loaddata"

    def _restore_files(self, snap_dir: Path) -> int:
        files_dir = snap_dir / "files"
        if not files_dir.exists():
            return 0

        count = 0
        if settings.KEYSPACE_USE_S3:
            client = _get_s3_client()
            for item in files_dir.rglob("*"):
                if not item.is_file():
                    continue
                key = item.relative_to(files_dir).as_posix()
                client.upload_file(str(item), settings.AWS_STORAGE_BUCKET_NAME, key)
                count += 1
            return count

        dest_root = Path(settings.PRIVATE_MEDIA_ROOT).resolve()
        dest_root.mkdir(parents=True, exist_ok=True)
        for item in files_dir.rglob("*"):
            if not item.is_file():
                continue
            rel = item.relative_to(files_dir)
            dest = (dest_root / rel).resolve()
            if not str(dest).startswith(str(dest_root)):
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, dest)
            count += 1
        return count
