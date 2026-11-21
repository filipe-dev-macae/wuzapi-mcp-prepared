from contextlib import closing
import json
import sqlite3
import stat

import pytest

from attendance_core import instance_db
from attendance_core.attendance_bridge import Attendance
from attendance_core.backup import exclusive
from attendance_core.bridge import Bridge


@pytest.fixture
def paths(tmp_path):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({
        "dispatch_enabled": False,
        "policy_approved": True,
        "allow_all_private": True,
        "allowed_chats": [],
        "agent_id": "synthetic",
        "instance_ids": ["Store"],
    }))
    config.chmod(0o600)
    return config, tmp_path / "queue?#.sqlite", tmp_path / "backup.sqlite"


def rows(database, query):
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(query).fetchall()


def legacy(paths):
    config, database, backup = paths
    bridge = Attendance(config, database)
    with bridge.db() as db:
        db.execute("INSERT INTO events(id,payload,created,updated) VALUES ('event', ?, 1, 1)",
                   (json.dumps({"instance_id": "Store"}),))
        db.execute("INSERT INTO transcript VALUES ('event', 'synthetic', 'in', 'sample', 1)")
        db.execute("DROP TABLE runtime_state")
    return config, database, backup


def test_new_database_binds_and_reopens(paths):
    config, database, _ = paths
    assert not database.exists()
    Attendance(config, database)
    assert rows(database, "SELECT * FROM runtime_state") == [("attendance_instance", "Store")]
    Attendance(config, database)


@pytest.mark.parametrize("binding", [None, "Other", ""])
def test_startup_refuses_existing_database_without_changes(paths, binding):
    config, database, _ = legacy(paths)
    if binding is not None:
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("CREATE TABLE runtime_state (key TEXT PRIMARY KEY, value TEXT)")
            db.execute("INSERT INTO runtime_state VALUES ('attendance_instance', ?)", (binding,))
    database.chmod(0o640)
    before = database.read_bytes()
    with pytest.raises(ValueError, match="binding|another instance"):
        Attendance(config, database)
    assert database.read_bytes() == before
    assert stat.S_IMODE(database.stat().st_mode) == 0o640


def test_startup_refuses_existing_empty_file(paths):
    config, database, _ = paths
    database.touch()
    with pytest.raises(ValueError, match="binding"):
        Attendance(config, database)
    assert database.read_bytes() == b""


def test_preflight_refuses_unbound_database_created_during_reservation(paths, monkeypatch):
    config, database, _ = paths
    before = None

    def reserve(path):
        nonlocal before
        assert path == database
        assert not path.exists()
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE transcript (content TEXT)")
            db.execute("INSERT INTO transcript VALUES ('synthetic history')")
        before = path.read_bytes()
        raise FileExistsError(path)

    def unexpected_bridge(*args, **kwargs):
        pytest.fail("Bridge initialized before the database binding was validated")

    monkeypatch.setattr(instance_db, "_reserve", reserve)
    monkeypatch.setattr(Bridge, "__init__", unexpected_bridge)
    with pytest.raises(ValueError, match="no instance binding"):
        Attendance(config, database)
    assert database.read_bytes() == before


@pytest.mark.parametrize("omitted", ["--config", "--database", "--confirm-instance", "--backup"])
def test_migration_command_requires_arguments(paths, omitted, monkeypatch, capsys):
    monkeypatch.setattr(instance_db.os, "umask", lambda _: None)
    config, database, backup = legacy(paths)
    before = database.read_bytes()
    args = {"--config": config, "--database": database, "--confirm-instance": "Store", "--backup": backup}
    monkeypatch.setattr("sys.argv", ["migration"] + [
        arg for flag, value in args.items() if flag != omitted for arg in (flag, str(value))
    ])
    with pytest.raises(SystemExit) as exc:
        instance_db.main()
    assert exc.value.code == 2
    assert omitted in capsys.readouterr().err
    assert database.read_bytes() == before
    assert not backup.exists()


def test_migration_rejects_nonliteral_confirmation(paths):
    config, database, backup = legacy(paths)
    before = database.read_bytes()
    with pytest.raises(ValueError, match="exactly"):
        instance_db.migrate(config, database, "store", backup)
    assert database.read_bytes() == before
    assert not backup.exists()


@pytest.mark.parametrize("destination", ["file", "symlink", "dangling"])
def test_migration_refuses_existing_backup_path(paths, tmp_path, destination):
    config, database, backup = legacy(paths)
    target = tmp_path / "target.sqlite"
    if destination == "file":
        backup.write_bytes(b"existing")
    else:
        if destination == "symlink":
            target.write_bytes(b"existing")
        backup.symlink_to(target)
    before = database.read_bytes()
    with pytest.raises(FileExistsError):
        instance_db.migrate(config, database, "Store", backup)
    assert database.read_bytes() == before
    if destination == "dangling":
        assert backup.is_symlink()
        assert not target.exists()
    else:
        assert backup.read_bytes() == b"existing"


def test_migration_refuses_rebind(paths):
    config, database, backup = paths
    Attendance(config, database)
    config.write_text(config.read_text().replace("Store", "Other"))
    before = database.read_bytes()
    with pytest.raises(ValueError, match="another instance"):
        instance_db.migrate(config, database, "Other", backup)
    assert database.read_bytes() == before
    assert not backup.exists()


def test_migration_validates_backup_before_binding_and_preserves_history(paths, monkeypatch):
    monkeypatch.setattr(instance_db.os, "umask", lambda _: None)
    config, database, backup = legacy(paths)
    before = database.read_bytes()
    original_bind = instance_db._bind

    def bind(db, instance_id):
        assert database.read_bytes() == before
        assert rows(backup, "PRAGMA quick_check") == [("ok",)]
        assert rows(backup, "SELECT name FROM sqlite_schema WHERE name='runtime_state'") == []
        assert stat.S_IMODE(backup.stat().st_mode) == 0o600
        original_bind(db, instance_id)

    monkeypatch.setattr(instance_db, "_bind", bind)
    monkeypatch.setattr("sys.argv", [
        "migration", "--config", str(config), "--database", str(database),
        "--confirm-instance", "Store", "--backup", str(backup),
    ])
    instance_db.main()
    Attendance(config, database)
    assert rows(database, "SELECT * FROM runtime_state") == [("attendance_instance", "Store")]
    for table in ("events", "transcript"):
        assert rows(database, f"SELECT * FROM {table}") == rows(backup, f"SELECT * FROM {table}")
        assert len(rows(database, f"SELECT * FROM {table}")) == 1


def test_migration_refuses_conflicting_history(paths):
    config, database, backup = legacy(paths)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("UPDATE events SET payload=?", (json.dumps({"instance_id": "Other"}),))
    before = database.read_bytes()
    with pytest.raises(ValueError, match="events from another instance"):
        instance_db.migrate(config, database, "Store", backup)
    assert database.read_bytes() == before
    assert not backup.exists()


def test_sqlite_sidecars_are_left_intact(paths):
    config, database, backup = legacy(paths)
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        with db:
            db.execute("UPDATE transcript SET content='pending checkpoint'")
        sqlite_files = [database, database.with_name(database.name + "-wal"),
                        database.with_name(database.name + "-shm")]
        before = [path.read_bytes() for path in sqlite_files]
        with pytest.raises(ValueError, match="sidecars"):
            Attendance(config, database)
        with pytest.raises(ValueError, match="sidecars"):
            instance_db.migrate(config, database, "Store", backup)
        assert [path.read_bytes() for path in sqlite_files] == before
        assert not backup.exists()


def test_backup_failure_prevents_binding(paths, monkeypatch):
    config, database, backup = legacy(paths)
    before = database.read_bytes()

    def fail_sync(_):
        raise OSError("synthetic backup sync failure")

    monkeypatch.setattr(instance_db.os, "fsync", fail_sync)
    with pytest.raises(OSError, match="backup sync failure"):
        instance_db.migrate(config, database, "Store", backup)
    assert database.read_bytes() == before


def test_migration_refuses_running_service(paths):
    config, database, backup = legacy(paths)
    before = database.read_bytes()
    with exclusive(database.parent), pytest.raises(BlockingIOError):
        instance_db.migrate(config, database, "Store", backup)
    assert database.read_bytes() == before
    assert not backup.exists()


def test_migration_preserves_runtime_state(paths):
    config, database, backup = legacy(paths)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TABLE runtime_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execute("INSERT INTO runtime_state VALUES ('active_engine', 'codex')")
    instance_db.migrate(config, database, "Store", backup)
    assert rows(backup, "SELECT * FROM runtime_state") == [("active_engine", "codex")]
    assert rows(database, "SELECT * FROM runtime_state ORDER BY key") == [
        ("active_engine", "codex"), ("attendance_instance", "Store"),
    ]
