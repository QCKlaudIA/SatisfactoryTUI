import os
from types import SimpleNamespace

import pytest

from satisfactorytui import access


def fake_accounts(monkeypatch, groups: dict[str, list[str]], primary: dict[str, int] | None = None):
    primary = primary or {}
    monkeypatch.setattr(access.pwd, "getpwnam",
                        lambda n: SimpleNamespace(pw_gid=primary.get(n, 999)) if n in ("jay", "bob", "eve") else (_ for _ in ()).throw(KeyError(n)))
    monkeypatch.setattr(access.grp, "getgrall",
                        lambda: [SimpleNamespace(gr_name=g, gr_mem=m, gr_gid=i) for i, (g, m) in enumerate(groups.items())])
    monkeypatch.setattr(access.grp, "getgrgid",
                        lambda gid: next((SimpleNamespace(gr_name=g) for i, g in enumerate(groups) if i == gid), None)
                        or (_ for _ in ()).throw(KeyError(gid)))


def test_user_is_allowed(monkeypatch):
    fake_accounts(monkeypatch, {"satisfactorytui": ["jay"], "wheel": ["bob"], "users": ["eve"]})
    assert access.user_is_allowed("jay") and access.user_is_allowed("bob") and access.user_is_allowed("root")
    assert not access.user_is_allowed("eve") and not access.user_is_allowed("nobody-such-user")


def test_primary_group_counts(monkeypatch):
    fake_accounts(monkeypatch, {"sudo": [], "satisfactorytui": []}, primary={"jay": 1})
    assert access.user_is_allowed("jay")                  # primary group id 1 == satisfactorytui


def test_sudo_user_only_trusted_as_root(monkeypatch):
    monkeypatch.setenv("SUDO_USER", "jay")
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(access.pwd, "getpwuid", lambda uid: SimpleNamespace(pw_name="eve"))
    assert access._real_username() == "eve"               # spoofed variable ignored
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    assert access._real_username() == "jay"


def test_denied_user_exits_with_hint(monkeypatch, capsys):
    monkeypatch.setattr(access, "_real_username", lambda: "eve")
    fake_accounts(monkeypatch, {"users": ["eve"]})
    with pytest.raises(SystemExit) as e:
        access.ensure_privileges([])
    assert e.value.code == 1 and "usermod -aG satisfactorytui eve" in capsys.readouterr().err


def test_reexec_through_sudo(monkeypatch):
    seen = []
    monkeypatch.setattr(access.os, "execvp", lambda f, argv: seen.append(argv))
    monkeypatch.setattr(access, "is_root", lambda: False)
    monkeypatch.setattr(access, "_real_username", lambda: "jay")
    fake_accounts(monkeypatch, {"satisfactorytui": ["jay"], "wheel": ["bob"]})
    access.ensure_privileges(["status"])
    assert seen[0][:3] == ["sudo", "-n", "--"] and seen[0][-1] == "status"      # group member: fail loudly, no prompt
    monkeypatch.setattr(access, "_real_username", lambda: "bob")
    access.ensure_privileges([])
    assert seen[1][:2] == ["sudo", "--"]                                          # admin: may be asked for a password


def test_root_returns_without_exec(monkeypatch):
    monkeypatch.setattr(access, "is_root", lambda: True)
    monkeypatch.setattr(access, "_real_username", lambda: "root")
    monkeypatch.setattr(access.os, "execvp", lambda *a: pytest.fail("must not exec"))
    access.ensure_privileges([])
