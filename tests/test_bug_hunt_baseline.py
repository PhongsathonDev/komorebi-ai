"""Phase 1 baseline regression tests for HERANDHIM_HOME isolation and Agent typing."""

from __future__ import annotations

import json
import typing

from herandhim import config, daemon
from herandhim.core.agent import Agent


def test_agent_finalize_reply_type_hints_resolve():
    """BUG-002: Agent._finalize_reply uses Any in annotations; typing.get_type_hints must resolve."""
    hints = typing.get_type_hints(Agent._finalize_reply)
    assert hints["message_obj"] is typing.Any


def test_switching_herandhim_home_env_mid_process_isolates_config_and_daemon(
    monkeypatch,
    tmp_path,
):
    """BUG-004: Swapping HERANDHIM_HOME mid-process must isolate config reads and daemon files."""
    home_a = tmp_path / "home_a"
    home_b = tmp_path / "home_b"
    home_c = tmp_path / "home_c"
    for d, lang in ((home_a, "th"), (home_b, "ja"), (home_c, "en")):
        d.mkdir(parents=True, exist_ok=True)
        (d / "herandhim.json").write_text(
            json.dumps({"agent": {"language": lang}}),
            encoding="utf-8",
        )

    config._configs.clear()
    config._config_paths.clear()

    # Ensure _HERANDHIM_BASE starts at its initial value so env changes are observed.
    monkeypatch.setattr(config, "_HERANDHIM_BASE", config._INITIAL_HERANDHIM_BASE)

    monkeypatch.setenv("HERANDHIM_HOME", str(home_a))
    assert config.HERANDHIM_HOME == home_a
    assert config.get_str("agent", "language", default="") == "th"
    daemon._write_pid(11111)
    assert (home_a / "herandhim.pid").is_file()
    assert daemon.read_pid() == 11111

    # Switch HERANDHIM_HOME mid-process WITHOUT clearing config._configs manually.
    monkeypatch.setenv("HERANDHIM_HOME", str(home_b))
    assert config.HERANDHIM_HOME == home_b
    assert config.get_str("agent", "language", default="") == "ja"
    assert daemon.read_pid() is None
    daemon._write_pid(22222)
    assert (home_b / "herandhim.pid").is_file()
    assert daemon.read_pid() == 22222
    assert (home_a / "herandhim.pid").read_text(encoding="utf-8").strip() == "11111"

    # Legacy test pattern: monkeypatching config._HERANDHIM_BASE directly still works.
    monkeypatch.setattr(config, "_HERANDHIM_BASE", home_c)
    assert config.HERANDHIM_HOME == home_c
    assert config.get_str("agent", "language", default="") == "en"


def test_daemon_status_cleans_stale_pid_without_crashing(monkeypatch, tmp_path):
    """Stale PID files (common after reboot on Windows) must clean up cleanly, not raise OSError."""
    monkeypatch.setenv("HERANDHIM_HOME", str(tmp_path))
    dead_pid = 99999999
    daemon._write_pid(dead_pid)
    daemon._write_meta({"pid": dead_pid, "port": 7788})

    assert daemon._is_alive(dead_pid) is False
    assert daemon.daemon_status() is None
    assert not (tmp_path / "herandhim.pid").exists()
    assert not (tmp_path / "daemon.meta.json").exists()
