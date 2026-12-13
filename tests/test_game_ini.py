import os
import subprocess
from pathlib import Path

import pytest

from satisfactorytui import game_ini

ENTRYPOINT = Path(__file__).resolve().parent.parent / "container" / "entrypoint.sh"


def run_entrypoint(home: Path, **env):
    full = {"PATH": os.environ["PATH"], "HOME": str(home), "MAX_PLAYERS": "8", "PORT": "7777",
            "RELIABLE_PORT": "8888", "SERVER_CMD": "true", **env}
    return subprocess.run(["sh", str(ENTRYPOINT)], env=full, capture_output=True, text=True)


def test_read_max_players(settings):
    assert game_ini.read_max_players(settings) is None
    settings.game_config_dir.mkdir(parents=True)
    (settings.game_config_dir / "Game.ini").write_text(
        "[/Script/Other]\nMaxPlayers=99\n[/Script/Engine.GameSession]\nMaxPlayers = 12\n")
    assert game_ini.read_max_players(settings) == 12


def test_ini_path_rejects_unknown(settings):
    with pytest.raises(ValueError):
        game_ini.ini_path(settings, "../../etc/passwd")


def test_entrypoint_creates_game_ini(tmp_path, settings):
    res = run_entrypoint(tmp_path)
    assert res.returncode == 0, res.stderr
    cfg = tmp_path / ".config/Epic/FactoryGame/Saved/Config/LinuxServer/Game.ini"
    assert cfg.read_text().splitlines()[-2:] == ["[/Script/Engine.GameSession]", "MaxPlayers=8"]


def test_entrypoint_keeps_other_settings_and_is_idempotent(tmp_path):
    cfg = tmp_path / ".config/Epic/FactoryGame/Saved/Config/LinuxServer/Game.ini"
    cfg.parent.mkdir(parents=True)
    cfg.write_text("[/Script/Other]\nKeep=1\n\n[/Script/Engine.GameSession]\nMaxPlayers=2\nOther=x\n[/Script/Last]\nZ=1\n")
    for _ in range(2):
        assert run_entrypoint(tmp_path).returncode == 0
    text = cfg.read_text()
    assert text.count("MaxPlayers") == 1 and "MaxPlayers=8" in text
    assert "Keep=1" in text and "Other=x" in text and "Z=1" in text


def test_entrypoint_adds_line_to_existing_empty_section(tmp_path):
    cfg = tmp_path / ".config/Epic/FactoryGame/Saved/Config/LinuxServer/Game.ini"
    cfg.parent.mkdir(parents=True)
    cfg.write_text("[/Script/Engine.GameSession]\n[/Script/Last]\nZ=1\n")
    assert run_entrypoint(tmp_path).returncode == 0
    lines = cfg.read_text().splitlines()
    assert lines.index("MaxPlayers=8") == lines.index("[/Script/Engine.GameSession]") + 1


@pytest.mark.parametrize("name", ["MAX_PLAYERS", "PORT", "RELIABLE_PORT"])
def test_entrypoint_rejects_non_numbers(tmp_path, name):
    res = run_entrypoint(tmp_path, **{name: "8; rm -rf /"})
    assert res.returncode != 0 and name in res.stderr
