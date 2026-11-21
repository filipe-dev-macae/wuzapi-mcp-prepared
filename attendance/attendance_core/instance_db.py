"""Preflight and explicit migration of the attendance SQLite binding."""
import argparse
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import stat


def _sidecars(database):
    return tuple(database.with_name(database.name + suffix) for suffix in ("-journal", "-wal", "-shm"))


def _require_no_sidecars(database):
    if any(os.path.lexists(path) for path in _sidecars(database)):
        raise ValueError("attendance database has SQLite sidecars; review offline before proceeding")


def _read_only(database):
    # A normal read-only connection can create or update WAL shared memory.
    # Immutable reads are safe here only with the service lock and no sidecars.
    _require_no_sidecars(database)
    return sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)


def _binding(db):
    table = db.execute("SELECT type FROM sqlite_schema WHERE name='runtime_state' COLLATE NOCASE").fetchone()
    if table is None:
        return None
    if table != ("table",):
        raise ValueError("invalid attendance database binding")
    rows = db.execute("SELECT value FROM runtime_state WHERE key COLLATE BINARY='attendance_instance' LIMIT 2").fetchall()
    if not rows:
        return None
    if len(rows) != 1 or not isinstance(rows[0][0], str) or not rows[0][0]:
        raise ValueError("invalid attendance database binding")
    return rows[0][0]


def _check_binding(db, instance_id):
    bound = _binding(db)
    if bound is not None and bound != instance_id:
        raise ValueError("attendance database belongs to another instance")
    return bound


def _bind(db, instance_id):
    db.execute("CREATE TABLE IF NOT EXISTS runtime_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    db.execute("INSERT INTO runtime_state(key, value) VALUES ('attendance_instance', ?)", (instance_id,))


def _reject_conflicting_history(db, instance_id):
    # History may contradict the operator's choice, but cannot establish provenance.
    for table, column in (("events", "payload"), ("activity", "latest")):
        if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,)).fetchone():
            conflicting = db.execute(
                f"SELECT 1 FROM {table} WHERE json_extract({column}, '$.instance_id') != ? LIMIT 1",
                (instance_id,),
            ).fetchone()
            if conflicting:
                raise ValueError("attendance database contains events from another instance")


def _reserve(path):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


def preflight(database, instance_id):
    database = Path(database).absolute()
    try:
        if not os.path.lexists(database):
            _require_no_sidecars(database)
            database.parent.mkdir(parents=True, exist_ok=True)
            try:
                _reserve(database)
            except FileExistsError:
                # Another creator won the race. Validate its file read-only below.
                pass
            else:
                with closing(sqlite3.connect(database)) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    _bind(db, instance_id)
                return
        if not stat.S_ISREG(database.lstat().st_mode):
            raise ValueError("attendance database must be a regular file")
        with closing(_read_only(database)) as db:
            if _check_binding(db, instance_id) is None:
                raise ValueError("attendance database has no instance binding; run the explicit migration")
    except sqlite3.Error:
        raise ValueError("could not validate the attendance database binding") from None


def migrate(config, database, confirm_instance, backup):
    from .backup import exclusive
    from .bridge import settings

    instance_id = settings(Path(config))["instance_ids"][0]
    if confirm_instance != instance_id:
        raise ValueError("--confirm-instance must match the configured instance ID exactly")

    database = Path(database).absolute()
    backup = Path(backup).absolute()
    if not stat.S_ISREG(database.lstat().st_mode) or not database.stat().st_size:
        raise ValueError("migration requires an existing regular SQLite database")
    if backup.resolve() in _sidecars(database.resolve()):
        raise ValueError("backup path conflicts with the source SQLite sidecars")

    with exclusive(database.parent):
        with closing(_read_only(database)) as source:
            if _check_binding(source, instance_id) is not None:
                raise ValueError("attendance database is already bound")
            _reject_conflicting_history(source, instance_id)
            _require_no_sidecars(backup)
            _reserve(backup)
            with closing(sqlite3.connect(backup)) as destination:
                source.backup(destination)
                if destination.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise ValueError("attendance backup failed SQLite quick_check")
        # Persist the validated backup and its directory entry before binding.
        with backup.open("rb") as saved:
            os.fsync(saved.fileno())
        directory = os.open(backup.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

        with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if _check_binding(db, instance_id) is not None:
                raise ValueError("attendance database is already bound")
            if db.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='trigger' AND tbl_name='runtime_state' COLLATE NOCASE"
            ).fetchone():
                raise ValueError("unexpected trigger on attendance runtime state")
            _bind(db, instance_id)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--database", required=True)
    parser.add_argument("--confirm-instance", required=True)
    parser.add_argument("--backup", required=True)
    args = parser.parse_args()
    try:
        migrate(args.config, args.database, args.confirm_instance, args.backup)
    except FileExistsError:
        parser.exit(1, "Migração recusada: destino de backup já existe.\n")
    except (OSError, sqlite3.Error, ValueError):
        parser.exit(1, "Migração recusada: confira configuração, confirmação, banco, serviço e destino do backup.\n")
    print("Backup SQLite validado e vínculo gravado.")


if __name__ == "__main__":
    main()
