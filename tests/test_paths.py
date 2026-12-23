from pathlib import Path

from laserbeakd.paths import default_data_dir, resolve_roots


def test_env_home_overrides(tmp_path):
    r = resolve_roots(env={"LASERBEAKD_HOME": str(tmp_path / "home")})
    assert r.data_dir == tmp_path / "home"
    assert r.config_dir == tmp_path / "home" / "config"
    assert r.jobs_dir == r.data_dir / "jobs"
    assert r.machines_dir == r.config_dir / "machines"


def test_explicit_args_win(tmp_path):
    r = resolve_roots(
        data_dir=tmp_path / "d",
        config_dir=tmp_path / "c",
        env={"LASERBEAKD_HOME": str(tmp_path / "ignored")},
    )
    assert r.data_dir == tmp_path / "d"
    assert r.config_dir == tmp_path / "c"


def test_ensure_creates_layout(tmp_path):
    r = resolve_roots(data_dir=tmp_path / "root").ensure()
    for p in (
        r.config_dir,
        r.machines_dir,
        r.materials_dir,
        r.incoming_dir,
        r.jobs_dir,
        r.logs_dir,
        r.tmp_dir,
    ):
        assert p.is_dir()


def test_windows_default(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))
    d = default_data_dir("Windows")
    assert d == tmp_path / "LocalAppData" / "laserbeakd"


def test_linux_default(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    d = default_data_dir("Linux")
    assert d == tmp_path / "xdg" / "laserbeakd"


def test_macos_default(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    d = default_data_dir("Darwin")
    assert d == tmp_path / "Library" / "Application Support" / "laserbeakd"


def test_paths_are_pathlib(tmp_path):
    r = resolve_roots(data_dir=tmp_path)
    assert isinstance(r.data_dir, Path)
    assert isinstance(r.active_file, Path)
