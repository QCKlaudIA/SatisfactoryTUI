import io
import os
import struct
import tarfile

import pytest

from satisfactorytui import saves, service, users


def fstring(text: str, wide: bool = False) -> bytes:
    if wide:
        raw = (text + "\0").encode("utf-16-le")
        return struct.pack("<i", -(len(text) + 1)) + raw
    return struct.pack("<i", len(text) + 1) + text.encode() + b"\0"


def sav(session="My Base", wide=False, header=14, payload=b"data") -> bytes:
    return (struct.pack("<iii", header, 46, 400000) + fstring("Persistent_Level") + fstring("?startloc=Grass")
            + fstring(session, wide) + payload)


def write_save(settings, name, session="My Base", mtime=None, **kw):
    path = settings.saves_dir / f"{name}.sav"
    path.write_bytes(sav(session, **kw))
    if mtime:
        os.utime(path, (mtime, mtime))
    return path


@pytest.mark.parametrize("wide", [False, True])
def test_check_save(wide):
    assert saves.check_save(io.BytesIO(sav("Fabrik", wide=wide))) == "Fabrik"


@pytest.mark.parametrize("blob", [b"", b"PK\x03\x04" + b"\0" * 50, sav(header=2), sav("bad/name"), sav()[:30],
                                  struct.pack("<iii", 14, 46, 1) + struct.pack("<i", 5000)])
def test_check_save_rejects(blob):
    with pytest.raises(ValueError):
        saves.check_save(io.BytesIO(blob))


def test_list_and_sessions(settings):
    write_save(settings, "A_autosave_0", "A", mtime=100)
    write_save(settings, "A_manual", "A", mtime=300)
    write_save(settings, "B", "B", mtime=200)
    junk = settings.saves_dir / "junk.sav"
    junk.write_text("nope")
    os.utime(junk, (50, 50))
    (settings.saves_dir / "readme.txt").write_text("x")
    listed = saves.list_saves(settings)
    assert [s.name for s in listed] == ["A_manual", "B", "A_autosave_0", "junk"]
    assert [s.autosave for s in listed] == [False, False, True, False]
    grouped = saves.sessions(settings)
    assert [s.name for s in grouped["A"]] == ["A_manual", "A_autosave_0"]
    assert "(unknown)" in grouped


def test_backup_prune_and_restore(settings, monkeypatch):
    monkeypatch.setattr(service, "is_active", lambda s: False)
    monkeypatch.setattr(users, "get_service_account",
                        lambda n: users.ServiceAccount(n, os.getuid(), os.getgid()))
    settings.keep_backups = 2
    write_save(settings, "one")
    first = saves.backup_all(settings)
    assert oct(first.stat().st_mode & 0o777) == "0o600"
    write_save(settings, "two")
    for _ in range(3):
        saves.backup_all(settings)
    assert len(saves.list_backups(settings)) == 2
    (settings.saves_dir / "one.sav").unlink()
    (settings.saves_dir / "two.sav").unlink()
    newest = saves.list_backups(settings)[0]
    saves.restore_backup(settings, newest)
    assert {s.name for s in saves.list_saves(settings)} == {"one", "two"}
    assert not settings.saves_dir.with_name("server.old").exists()


def test_restore_refuses_unsafe_archives(settings, monkeypatch):
    monkeypatch.setattr(service, "is_active", lambda s: False)
    monkeypatch.setattr(users, "get_service_account",
                        lambda n: users.ServiceAccount(n, os.getuid(), os.getgid()))
    evil = settings.backup_dir / "saves-20260101-000000.tar.gz"
    with tarfile.open(evil, "w:gz") as tar:
        info = tarfile.TarInfo("saves/../../etc/x")
        info.size = 1
        tar.addfile(info, io.BytesIO(b"x"))
    with pytest.raises(ValueError, match="unsafe"):
        saves.restore_backup(settings, evil)
    link = settings.backup_dir / "saves-20260101-000001.tar.gz"
    with tarfile.open(link, "w:gz") as tar:
        info = tarfile.TarInfo("saves/a.sav")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tar.addfile(info)
    with pytest.raises(ValueError, match="unsupported"):
        saves.restore_backup(settings, link)
    with pytest.raises(ValueError, match="not one of"):
        saves.restore_backup(settings, settings.backup_dir / "other.tar.gz")


def test_restore_needs_stopped_server(settings, monkeypatch):
    monkeypatch.setattr(service, "is_active", lambda s: True)
    write_save(settings, "x")
    with pytest.raises(Exception, match="stop the server"):
        saves.restore_backup(settings, saves.backup_all(settings))


def test_upload_offline_and_validation(settings, user, monkeypatch):
    monkeypatch.setattr(service, "is_active", lambda s: False)
    (user.home / "good.sav").write_bytes(sav("Imported"))
    (user.home / "bad.sav").write_bytes(b"not a save")
    dest = saves.upload(settings, user, user.home / "good.sav", os.getuid(), os.getgid(), load=False)
    assert dest == settings.saves_dir / "good.sav" and dest.exists()
    with pytest.raises(FileExistsError):
        saves.upload(settings, user, user.home / "good.sav", os.getuid(), os.getgid(), load=False)
    with pytest.raises(ValueError):
        saves.upload(settings, user, user.home / "bad.sav", os.getuid(), os.getgid(), load=False)
    with pytest.raises(ValueError, match="running server"):
        saves.upload(settings, user, user.home / "good.sav", os.getuid(), os.getgid(), load=True)


def test_upload_online_goes_through_api(settings, user, monkeypatch):
    monkeypatch.setattr(service, "is_active", lambda s: True)
    sent = {}

    class FakeClient:
        def upload(self, function, data, path):
            sent.update(function=function, data=data, content=path.read_bytes())

    monkeypatch.setattr(saves.api, "client", lambda s, timeout=10: FakeClient())
    (user.home / "good.sav").write_bytes(sav("Imported"))
    saves.upload(settings, user, user.home / "good.sav", 1, 1, load=True)
    assert sent["function"] == "UploadSaveGame" and sent["data"]["SaveName"] == "good"
    assert sent["data"]["LoadSaveGame"] is True and sent["content"] == sav("Imported")


def test_download_and_delete(settings, user, monkeypatch):
    monkeypatch.setattr(service, "is_active", lambda s: False)
    write_save(settings, "mine")
    out = saves.download(settings, user, "mine")
    assert out.parent == user.home / "satisfactory-saves" and out.read_bytes() == sav()
    for bad in ("../mine", "nope"):
        with pytest.raises((ValueError, FileNotFoundError)):
            saves.download(settings, user, bad)
    backup = saves.delete(settings, "mine")
    assert backup.exists() and not (settings.saves_dir / "mine.sav").exists()
    with pytest.raises(FileNotFoundError):
        saves.delete(settings, "mine")


def test_delete_while_running_uses_api(settings, monkeypatch):
    monkeypatch.setattr(service, "is_active", lambda s: True)
    called = []
    monkeypatch.setattr(saves.api, "delete_save", lambda s, n: called.append(n))
    write_save(settings, "mine")
    saves.delete(settings, "mine")
    assert called == ["mine"] and (settings.saves_dir / "mine.sav").exists()
