import pytest

from laserbeakd import __version__
from laserbeakd.cli import main


def test_version_string():
    assert __version__


def test_cli_help_exits_zero(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert "laserbeakd" in capsys.readouterr().out
