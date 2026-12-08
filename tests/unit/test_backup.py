"""Резервное копирование и восстановление (ТЗ §36)."""

import re
import sqlite3
from pathlib import Path

import pytest

from app.auth import service as auth_service
from app.backup import service


class _FakeSettings:
    def __init__(self, db_path, storage, backups):
        self.sqlalchemy_url = f"sqlite:///{db_path}"
        self.storage_path = str(storage)
        self.backup_path = str(backups)
        self.backup_retention_days = 14
        # для ветки postgres (не используется в sqlite-тесте)
        self.database_password = ""
        self.database_host = ""
        self.database_port = 0
        self.database_user = ""
        self.database_name = ""


def test_backup_restore_roundtrip(tmp_path, monkeypatch):
    db_path = tmp_path / "data.db"
    storage = tmp_path / "storage"
    storage.mkdir()
    (storage / "logo.txt").write_text("LOGO", encoding="utf-8")
    backups = tmp_path / "backups"

    fake = _FakeSettings(db_path, storage, backups)
    monkeypatch.setattr("app.backup.service.get_settings", lambda: fake)

    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE t (x INTEGER)")
    con.execute("INSERT INTO t VALUES (42)")
    con.commit()
    con.close()

    archive = service.create_backup()
    assert archive.exists()
    assert len(service.list_backups()) == 1

    # Портим данные и удаляем файл
    con = sqlite3.connect(db_path)
    con.execute("DELETE FROM t")
    con.commit()
    con.close()
    (storage / "logo.txt").unlink()

    # Восстанавливаем
    manifest = service.restore_backup(archive)
    assert manifest["engine"] == "sqlite"

    con = sqlite3.connect(db_path)
    rows = con.execute("SELECT x FROM t").fetchall()
    con.close()
    assert rows == [(42,)]
    assert (storage / "logo.txt").read_text(encoding="utf-8") == "LOGO"


def test_restore_keeps_storage_mount_point(tmp_path, monkeypatch):
    """STORAGE_PATH — точка монтирования тома в Docker: сам каталог не удаляется,
    заменяется только содержимое (старые файлы уходят, файлы архива появляются)."""
    db_path = tmp_path / "data.db"
    storage = tmp_path / "storage"
    (storage / "photos").mkdir(parents=True)
    (storage / "photos" / "a.jpg").write_bytes(b"A")
    backups = tmp_path / "backups"

    fake = _FakeSettings(db_path, storage, backups)
    monkeypatch.setattr("app.backup.service.get_settings", lambda: fake)
    sqlite3.connect(db_path).close()
    archive = service.create_backup()

    (storage / "photos" / "a.jpg").unlink()
    (storage / "stale.txt").write_text("old", encoding="utf-8")
    (storage / "old_dir").mkdir()
    (storage / "old_dir" / "x.pdf").write_bytes(b"X")

    real_rmtree = service.shutil.rmtree

    def rmtree_except_mount(path, *args, **kwargs):
        if Path(path) == storage:
            raise OSError(16, "Device or resource busy", str(path))
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(service.shutil, "rmtree", rmtree_except_mount)

    service.restore_backup(archive)

    assert (storage / "photos" / "a.jpg").read_bytes() == b"A"
    assert not (storage / "stale.txt").exists()
    assert not (storage / "old_dir").exists()


def test_retention_removes_old(tmp_path, monkeypatch):
    import os
    import time

    fake = _FakeSettings(tmp_path / "d.db", tmp_path / "s", tmp_path / "b")
    (tmp_path / "b").mkdir()
    fake.backup_retention_days = 1
    monkeypatch.setattr("app.backup.service.get_settings", lambda: fake)

    old = tmp_path / "b" / "backup_20200101_000000.tar.gz"
    old.write_bytes(b"x")
    os.utime(old, (time.time() - 3 * 86400, time.time() - 3 * 86400))
    new = tmp_path / "b" / "backup_20990101_000000.tar.gz"
    new.write_bytes(b"x")

    assert service.apply_retention() == 1
    assert not old.exists() and new.exists()


def test_get_backup_rejects_traversal(tmp_path, monkeypatch):
    fake = _FakeSettings(tmp_path / "d.db", tmp_path / "s", tmp_path / "b")
    monkeypatch.setattr("app.backup.service.get_settings", lambda: fake)
    assert service.get_backup("../secret") is None
    assert service.get_backup("evil.tar.gz") is None  # не начинается с backup_


@pytest.fixture
def auth_client(client, db_session):
    auth_service.create_user(db_session, "admin", "pass123")
    token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login").text).group(1)
    client.post(
        "/login",
        data={"username": "admin", "password": "pass123", "csrf_token": token},
        follow_redirects=False,
    )
    return client


def test_backup_page_renders(auth_client):
    page = auth_client.get("/backup")
    assert page.status_code == 200
    assert "Резервные копии" in page.text
    assert "Восстановление" in page.text


def _set_auto(monkeypatch, *, auto, external):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "backup_auto", auto)
    monkeypatch.setattr(get_settings(), "backup_auto_external", external)


def _auto_status(page_text: str) -> str:
    return " ".join(re.search(r"Авто-backup:(.*?)</div>", page_text, re.S).group(1).split())


def test_backup_page_auto_status_in_process(auth_client, monkeypatch):
    _set_auto(monkeypatch, auto=True, external=False)
    status = _auto_status(auth_client.get("/backup").text)
    assert "включён, ежедневно в" in status
    assert "scheduler" not in status and "выключен" not in status


def test_backup_page_auto_status_external_scheduler(auth_client, monkeypatch):
    # Docker: web с BACKUP_AUTO=false, копии делает сервис scheduler — не «выключен».
    _set_auto(monkeypatch, auto=False, external=True)
    status = _auto_status(auth_client.get("/backup").text)
    assert "включён, ежедневно в" in status
    assert "(сервис scheduler)" in status
    assert "выключен" not in status


def test_backup_page_auto_status_disabled(auth_client, monkeypatch):
    _set_auto(monkeypatch, auto=False, external=False)
    status = _auto_status(auth_client.get("/backup").text)
    assert status.startswith("выключен")
    assert "BACKUP_AUTO=true" in status


def test_compose_marks_web_auto_backup_as_external():
    """В Docker web не делает авто-backup сам, но сообщает, что его делает scheduler."""
    compose = (Path(__file__).resolve().parents[2] / "docker-compose.yml").read_text(
        encoding="utf-8"
    )
    services = re.split(r"\n  (?=[a-z]+:\n)", compose.split("\nservices:\n", 1)[1])
    by_name = {block.split(":", 1)[0].strip(): block for block in services}
    assert 'BACKUP_AUTO: "false"' in by_name["web"]
    assert 'BACKUP_AUTO_EXTERNAL: "true"' in by_name["web"]
    assert 'BACKUP_AUTO: "true"' in by_name["scheduler"]
    assert "BACKUP_AUTO_EXTERNAL" not in by_name["scheduler"]
