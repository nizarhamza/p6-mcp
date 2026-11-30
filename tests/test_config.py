import json
import os

import pytest

from p6mcp import config


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    for k in ("P6_DB_PATH", "P6_USER", "P6_BACKUP_DIR", "P6_LOG_DIR", "P6_SKIP_PROCESS_CHECK", "P6MCP_TOOL_PROFILE",
              "P6MCP_ALLOW_WRITES"):
        monkeypatch.delenv(k, raising=False)
    path = tmp_path / "config.json"
    monkeypatch.setenv("P6MCP_CONFIG", str(path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    return path


def write(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")


def test_no_file_means_no_database_and_safe_defaults(clean_env):
    st = config.load()
    assert st.source == "none" and st.db_path == ""
    assert st.db_problem == config.NO_DB_MESSAGE
    assert st.tool_profile == "basic" and st.allow_writes is False and st.backup_before_write is True
    assert st.block_when_p6_running is True


def test_unconfirmed_database_is_not_used(clean_env, golden):
    write(clean_env, {"schema_version": 4, "databases": [{"name": "a", "path": golden}], "active_database": "a"})
    st = config.load()
    assert st.db_path == "" and "not tested and confirmed" in st.db_problem


def test_confirmed_database_is_used(clean_env, golden):
    data = {"schema_version": 4, "databases": [{"name": "a", "path": golden}]}
    data = config.confirm_database(data, "a", {"fingerprint": "f", "label": "x", "projects": 1})
    config.save(data)
    st = config.load()
    assert st.db_path == os.path.abspath(golden) and st.db_name == "a" and st.source == "config"
    assert st.backup_dir.startswith(str(clean_env.parent / "local")) and st.backup_scope == "every_write"
    assert config.read_file()[0]["databases"][0]["tested_at"]


def test_missing_database_file(clean_env, tmp_path):
    write(clean_env, {"schema_version": 4, "databases": [{"name": "a", "path": str(tmp_path / "gone.db"),
                                                          "confirmed": True}], "active_database": "a"})
    st = config.load()
    assert st.db_path == "" and "not found" in st.db_problem


@pytest.mark.parametrize("data", [
    {"db_path": "x.db", "allow_writes": True},                                   # version 0: no schema_version
    {"schema_version": 1, "custom_commands": [], "commands_disabled": ["delay-whatif"]},
    {"schema_version": 2, "skills_disabled": ["delay-whatif"], "custom_skills": []},
])
def test_file_before_1_9_is_refused_and_reported(clean_env, data):
    """4.0 (B8): configs written before 1.9 are no longer converted; load() reports it, never raises."""
    write(clean_env, data)
    with pytest.raises(config.ConfigError, match="before 1.9"):
        config.read_file()
    st = config.load()
    assert st.db_path == "" and st.source == "none"
    assert st.config_error and "before 1.9" in st.config_error and "4.0 no longer converts it" in st.config_error
    version = data.get("schema_version", 0)
    assert f"(schema_version {version})" in st.config_error


def test_migration_from_version_3(clean_env, golden):
    write(clean_env, {"schema_version": 3, "databases": [{"name": "a", "path": golden, "confirmed": False}],
                      "core_skills_installed": True})
    data, steps = config.read_file()
    assert steps == ["3->4"] and data["schema_version"] == 4 and config.OLDEST == 3
    assert config.load().migrated == ("3->4",)
    assert config.validate({})["core_skills_installed"] is False  # no file: not installed either
    with pytest.raises(config.ConfigError, match="core_skills_installed"):
        config.validate({"core_skills_installed": "yes"})


def test_removed_keys_are_gone():
    assert "update_check" not in config.DEFAULTS and "skills_disabled" not in config.DEFAULTS


def test_newer_schema_version_is_reported_not_raised(clean_env):
    write(clean_env, {"schema_version": 99})
    st = config.load()
    assert st.db_path == "" and "newer MCP for Primavera P6" in st.config_error


def test_malformed_file_is_reported(clean_env):
    clean_env.write_text("{not json", encoding="utf-8")
    st = config.load()
    assert st.db_path == "" and "unreadable" in st.config_error and "Settings" in st.db_problem


def test_validation_errors(clean_env):
    with pytest.raises(config.ConfigError, match="tool_profile"):
        config.save({"tool_profile": "admin"})
    with pytest.raises(config.ConfigError, match="http_port"):
        config.save({"http_port": 80})
    with pytest.raises(config.ConfigError, match="not in databases"):
        config.save({"active_database": "x"})
    assert not clean_env.exists()  # nothing written by a refused save


def test_secrets_are_refused(clean_env):
    with pytest.raises(config.ConfigError, match="Credential Manager"):
        config.save({"databases": [{"name": "a", "path": "x.db", "password": "hunter2"}]})


def test_atomic_save_keeps_previous_copy(clean_env):
    config.save({"log_level": "INFO"})
    config.save({"log_level": "DEBUG"})
    assert json.loads(clean_env.read_text(encoding="utf-8"))["log_level"] == "DEBUG"
    assert json.loads((clean_env.parent / "config.json.bak").read_text(encoding="utf-8"))["log_level"] == "INFO"
    assert not [n for n in os.listdir(clean_env.parent) if n.endswith(".tmp")]


def test_unknown_keys_are_kept(clean_env):
    write(clean_env, {"schema_version": 4, "future_option": 3})
    assert config.read_file()[0]["future_option"] == 3


def test_environment_selection_uses_the_standard_folders(clean_env, monkeypatch, golden):
    """4.0 (B8): P6_DB_PATH without a config file no longer keeps the 2.x layout; the 2.x edit log is still read."""
    monkeypatch.setenv("P6_DB_PATH", golden)
    st = config.load()
    db_dir = os.path.dirname(os.path.abspath(golden))
    local = str(clean_env.parent / "local" / config.APP_DIR_NAME)
    assert st.source == "env" and st.db_path == os.path.abspath(golden)
    assert st.backup_dir == os.path.join(local, "backups") and st.edit_log_dir == os.path.join(local, "editlog")
    assert st.backup_scope == config.DEFAULTS["backup_scope"] and st.backup_scope != "session"
    assert st.backup_retention == config.DEFAULTS["backup_retention"] and st.backup_retention != 0
    assert st.legacy_log_dir == os.path.join(db_dir, config.LEGACY_LOG)  # the 2.x folder is still read
    assert st.tool_profile == "basic" and st.allow_writes is False  # still opt-in


def test_environment_overrides(clean_env, monkeypatch, golden):
    config.save({"tool_profile": "basic", "allow_writes": False})
    monkeypatch.setenv("P6MCP_TOOL_PROFILE", "full")
    monkeypatch.setenv("P6MCP_ALLOW_WRITES", "1")
    monkeypatch.setenv("P6_SKIP_PROCESS_CHECK", "1")
    st = config.load()
    assert st.tool_profile == "full" and st.allow_writes is True and st.block_when_p6_running is False


def test_cache_follows_file_changes(clean_env):
    config.save({"log_level": "INFO"})
    assert config.load().log_level == "INFO"
    config.save({"log_level": "ERROR"})
    assert config.load().log_level == "ERROR"
