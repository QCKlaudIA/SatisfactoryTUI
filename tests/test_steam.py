import pytest

from satisfactorytui import steam
from satisfactorytui.system import CommandResult

SAMPLE = '''Steam Console Client (c) Valve Corporation
-- type 'quit' to exit --
Loading Steam API...OK
"1690800"
{
\t"common"
\t{
\t\t"name"\t\t"Satisfactory Dedicated Server"
\t}
\t"depots"
\t{
\t\t"branches"
\t\t{
\t\t\t"public"
\t\t\t{
\t\t\t\t"buildid"\t\t"17839201"
\t\t\t\t"timeupdated"\t\t"1760000000"
\t\t\t}
\t\t\t"experimental"
\t\t\t{
\t\t\t\t"buildid"\t\t"17900000"
\t\t\t\t"timeupdated"\t\t"1760100000"
\t\t\t}
\t\t\t"secret"
\t\t\t{
\t\t\t\t"buildid"\t\t"1"
\t\t\t\t"pwdrequired"\t\t"1"
\t\t\t}
\t\t}
\t}
}
Steam>
'''


def test_parse_vdf_nested_and_escapes():
    doc = steam.parse_vdf('"a" { "b" "c\\"d" "e" { "f" "1" } }')
    assert doc == {"a": {"b": 'c"d', "e": {"f": "1"}}}


@pytest.mark.parametrize("bad", ["", "no quotes here", '"a" { "b" ', '"a" "b"', '"a" { "b" } '])
def test_parse_vdf_rejects_malformed(bad):
    with pytest.raises(ValueError):
        steam.parse_vdf(bad)


def test_latest_build_and_branches(monkeypatch):
    monkeypatch.setattr(steam, "run", lambda cmd, **kw: CommandResult(0, SAMPLE, ""))
    assert steam.latest_build("public").build_id == "17839201"
    assert steam.latest_build("experimental").time_updated == 1760100000
    assert [b.branch for b in steam.list_branches()] == ["experimental", "public"]   # secret branch skipped


def test_latest_build_errors(monkeypatch):
    monkeypatch.setattr(steam, "run", lambda cmd, **kw: CommandResult(0, "no app info", ""))
    with pytest.raises(steam.SteamError):
        steam.latest_build()
    with pytest.raises(steam.SteamError):
        steam.latest_build("nonsense")
