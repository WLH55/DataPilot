"""Unit tests for unified multi-environment `.env` loading and production safety checks."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest
from pydantic import ValidationError

from datapilot.api.settings import ApiSettings
from datapilot.core.env import (
    APP_ENV_VAR,
    ENV_FILE_OVERRIDE_VAR,
    load_env_mapping,
    normalize_app_env,
    parse_dotenv_file,
    resolve_env_files,
)
from datapilot.core.errors import ConfigurationError
from datapilot.core.security import SECRET_KEYS_ENV, PasswordCipher, generate_fernet_key
from datapilot.db.tables import metadata


def test_parse_dotenv_file_handles_bom_export_quotes_and_comments(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_bytes(
        (
            "\ufeff"
            "# header comment\n"
            "export DATAPILOT_ACTOR = alice # inline comment\n"
            'QUOTED_HASH="value # keep hash" # trailing comment\n'
            "SINGLE_QUOTED='hello # world'\n"
            "URL_WITH_HASH=https://example.com/v1#frag\n"
            "EMPTY_VAL=\n"
        ).encode("utf-8")
    )

    parsed = parse_dotenv_file(env_file)
    assert parsed == {
        "DATAPILOT_ACTOR": "alice",
        "QUOTED_HASH": "value # keep hash",
        "SINGLE_QUOTED": "hello # world",
        "URL_WITH_HASH": "https://example.com/v1#frag",
        "EMPTY_VAL": "",
    }


def test_layered_env_precedence_dev_prod_and_test_skips_local(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        "A=base\nB=base\nC=base\nD=base\nE=base\n",
        encoding="utf-8",
    )
    (tmp_path / ".env.dev").write_text("B=dev\nC=dev\nD=dev\n", encoding="utf-8")
    (tmp_path / ".env.local").write_text("C=local\nD=local\nE=local\n", encoding="utf-8")
    (tmp_path / ".env.dev.local").write_text("D=dev_local\n", encoding="utf-8")
    (tmp_path / ".env.test").write_text("B=test\nC=test\n", encoding="utf-8")
    (tmp_path / ".env.test.local").write_text("D=test_local\n", encoding="utf-8")

    # dev: .env < .env.dev < .env.local < .env.dev.local < process environ
    dev_map = load_env_mapping(base_dir=tmp_path, environ={"E": "os_env"})
    assert dev_map["DATAPILOT_ENV"] == "dev"
    assert dev_map["A"] == "base"
    assert dev_map["B"] == "dev"
    assert dev_map["C"] == "local"
    assert dev_map["D"] == "dev_local"
    assert dev_map["E"] == "os_env"

    # test: skips .env.local so personal dev overrides do not pollute tests
    test_files = resolve_env_files(base_dir=tmp_path, environ={APP_ENV_VAR: "test"})
    assert [p.name for p in test_files] == [".env", ".env.test", ".env.test.local"]
    test_map = load_env_mapping(base_dir=tmp_path, environ={APP_ENV_VAR: "test"})
    assert test_map["DATAPILOT_ENV"] == "test"
    assert test_map["B"] == "test"
    assert test_map["C"] == "test"
    assert test_map["D"] == "test_local"
    assert test_map["E"] == "base"


def test_app_env_inferred_from_base_dotenv_and_invalid_value_fails_fast(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("DATAPILOT_ENV=prod\nX=base\n", encoding="utf-8")
    (tmp_path / ".env.prod").write_text("X=prod_override\n", encoding="utf-8")

    inferred = load_env_mapping(base_dir=tmp_path, environ={})
    assert inferred[APP_ENV_VAR] == "prod"
    assert inferred["X"] == "prod_override"

    # Process DATAPILOT_ENV overrides .env DATAPILOT_ENV
    overridden = load_env_mapping(base_dir=tmp_path, environ={APP_ENV_VAR: "dev"})
    assert overridden[APP_ENV_VAR] == "dev"
    assert overridden["X"] == "base"

    with pytest.raises(ConfigurationError, match=APP_ENV_VAR):
        normalize_app_env("staging")

    with pytest.raises(ConfigurationError, match=APP_ENV_VAR):
        load_env_mapping(base_dir=tmp_path, environ={APP_ENV_VAR: "invalid_env"})


def test_env_file_override_none_custom_and_missing(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("ONLY_BASE=1\n", encoding="utf-8")
    custom = tmp_path / "custom.env"
    custom.write_text("CUSTOM_ONLY=yes\n", encoding="utf-8")

    # Disable file loading explicitly
    assert resolve_env_files(base_dir=tmp_path, environ={ENV_FILE_OVERRIDE_VAR: "none"}) == ()
    disabled_map = load_env_mapping(base_dir=tmp_path, environ={ENV_FILE_OVERRIDE_VAR: "none"})
    assert "ONLY_BASE" not in disabled_map

    # Load explicit single file
    custom_map = load_env_mapping(
        base_dir=tmp_path,
        environ={ENV_FILE_OVERRIDE_VAR: "custom.env"},
    )
    assert custom_map["CUSTOM_ONLY"] == "yes"
    assert "ONLY_BASE" not in custom_map

    # Missing explicit file fails fast
    with pytest.raises(ConfigurationError, match=ENV_FILE_OVERRIDE_VAR):
        resolve_env_files(base_dir=tmp_path, environ={ENV_FILE_OVERRIDE_VAR: "missing.env"})


def test_api_settings_dynamic_env_switching_and_prod_anonymous_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / ".env").write_text(
        "DATAPILOT_ADMIN_TOKEN=base-tok\nDATAPILOT_DRIFT_PATROL_INTERVAL_MINUTES=5\n",
        encoding="utf-8",
    )
    (tmp_path / ".env.dev").write_text("DATAPILOT_ADMIN_TOKEN=dev-tok\n", encoding="utf-8")
    (tmp_path / ".env.prod").write_text(
        "DATAPILOT_ADMIN_TOKEN=prod-tok\nDATAPILOT_DRIFT_PATROL_INTERVAL_MINUTES=15\n",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATAPILOT_ENV_FILE", raising=False)
    monkeypatch.delenv("DATAPILOT_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("DATAPILOT_DEV_ALLOW_ANONYMOUS", raising=False)
    monkeypatch.delenv("DATAPILOT_DRIFT_PATROL_INTERVAL_MINUTES", raising=False)

    monkeypatch.setenv(APP_ENV_VAR, "dev")
    dev_settings = ApiSettings()
    assert dev_settings.env == "dev"
    assert dev_settings.admin_token == "dev-tok"
    assert dev_settings.drift_patrol_interval_minutes == 5

    monkeypatch.setenv(APP_ENV_VAR, "prod")
    prod_settings = ApiSettings()
    assert prod_settings.env == "prod"
    assert prod_settings.admin_token == "prod-tok"
    assert prod_settings.drift_patrol_interval_minutes == 15

    # Production fail-fast guard against dev_allow_anonymous=True
    with pytest.raises(ValidationError, match="DATAPILOT_DEV_ALLOW_ANONYMOUS"):
        ApiSettings(env="prod", dev_allow_anonymous=True)


def test_api_settings_logging_defaults_and_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATAPILOT_ENV_FILE", "none")
    for var in (
        "DATAPILOT_ENV",
        "DATAPILOT_LOG_LEVEL",
        "DATAPILOT_LOG_DIR",
        "DATAPILOT_LOG_FORMAT",
        "DATAPILOT_LOG_MAX_BYTES",
        "DATAPILOT_LOG_RETENTION_DAYS",
    ):
        monkeypatch.delenv(var, raising=False)

    dev_cfg = ApiSettings(env="dev")
    assert dev_cfg.log_level == "INFO"
    assert dev_cfg.log_format == "auto"
    assert dev_cfg.log_max_bytes == 50 * 1024 * 1024
    assert dev_cfg.log_retention_days == 14
    assert dev_cfg.resolve_log_dir() == ".datapilot_data/logs"

    prod_cfg = ApiSettings(env="prod")
    assert prod_cfg.resolve_log_dir() == ".datapilot_data/logs"

    test_cfg = ApiSettings(env="test")
    assert test_cfg.resolve_log_dir() is None

    # Empty string disables file writes in any environment
    monkeypatch.setenv("DATAPILOT_LOG_DIR", "")
    assert ApiSettings(env="dev").resolve_log_dir() is None
    assert ApiSettings(env="prod").resolve_log_dir() is None

    # Explicit directory overrides even in test environment, and level/format normalize case
    monkeypatch.setenv("DATAPILOT_LOG_DIR", "custom_logs")
    monkeypatch.setenv("DATAPILOT_LOG_LEVEL", "debug")
    monkeypatch.setenv("DATAPILOT_LOG_FORMAT", "JSON")
    custom_cfg = ApiSettings(env="test")
    assert custom_cfg.resolve_log_dir() == "custom_logs"
    assert custom_cfg.log_level == "DEBUG"
    assert custom_cfg.log_format == "json"


def test_password_cipher_from_explicit_env() -> None:
    key = generate_fernet_key()
    cipher = PasswordCipher.from_env(env={SECRET_KEYS_ENV: key})
    token = cipher.encrypt("db-pass")
    assert cipher.decrypt(token) == "db-pass"


def _load_conftest_module() -> ModuleType:
    conftest_path = Path(__file__).resolve().parents[1] / "conftest.py"
    spec = importlib.util.spec_from_file_location("datapilot_tests_conftest", conftest_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_conftest_test_db_env_loading_guard_and_dynamic_truncate(tmp_path: Path) -> None:
    conftest = _load_conftest_module()

    # 1. Auto-resolves .env.test and ignores .env.local in test mode.
    (tmp_path / ".env").write_text(
        "DATAPILOT_TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:5432/base_test\n",
        encoding="utf-8",
    )
    (tmp_path / ".env.local").write_text(
        "DATAPILOT_TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:5432/local_override_test\n",
        encoding="utf-8",
    )
    (tmp_path / ".env.test").write_text(
        "DATAPILOT_TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:5432/datapilot_test\n",
        encoding="utf-8",
    )
    resolved = conftest.resolve_test_db_url_from_env(repo_root=tmp_path, environ={})
    assert resolved == "postgresql://postgres@127.0.0.1:5432/datapilot_test"

    # Process env overrides dotenv files.
    overridden = conftest.resolve_test_db_url_from_env(
        repo_root=tmp_path,
        environ={"DATAPILOT_TEST_DATABASE_URL": "postgresql://postgres@127.0.0.1:5432/ci_test"},
    )
    assert overridden == "postgresql://postgres@127.0.0.1:5432/ci_test"

    # 2. Fail-closed DB-name guard rejects non-test databases before Alembic/TRUNCATE.
    assert (
        conftest.validate_test_db_url("postgresql://postgres@127.0.0.1:5432/datapilot_test")
        == "postgresql+psycopg://postgres@127.0.0.1:5432/datapilot_test"
    )
    assert (
        conftest.validate_test_db_url("postgresql+psycopg://postgres@127.0.0.1:5432/MyTestDB")
        == "postgresql+psycopg://postgres@127.0.0.1:5432/MyTestDB"
    )
    with pytest.raises(ValueError, match="must contain 'test'"):
        conftest.validate_test_db_url("postgresql+psycopg://postgres@127.0.0.1:5432/datapilot")
    with pytest.raises(ValueError, match="must contain 'test'"):
        conftest.validate_test_db_url("postgresql+psycopg://postgres@127.0.0.1:5432/prod")

    # 3. Dynamic TRUNCATE SQL covers every table defined in SQLAlchemy metadata.
    truncate_sql = conftest.build_truncate_tables_sql()
    assert truncate_sql.startswith("TRUNCATE ")
    assert truncate_sql.endswith(" RESTART IDENTITY CASCADE")
    for table_name in metadata.tables:
        assert f'"{table_name}"' in truncate_sql
