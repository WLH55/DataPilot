"""Unified multi-environment `.env` loader with strict stdlib-only dependencies.

Precedence (low -> high):
- `dev` / `prod`: `.env` -> `.env.<env>` -> `.env.local` -> `.env.<env>.local` -> `os.environ`
- `test`: `.env` -> `.env.test` -> `.env.test.local` -> `os.environ` (skips `.env.local`)
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Literal, cast

from datapilot.core.errors import ConfigurationError

APP_ENV_VAR = "DATAPILOT_ENV"
ENV_FILE_OVERRIDE_VAR = "DATAPILOT_ENV_FILE"

AppEnv = Literal["dev", "test", "prod"]
DEFAULT_APP_ENV: AppEnv = "dev"
VALID_APP_ENVS: frozenset[str] = frozenset({"dev", "test", "prod"})
_DISABLE_ENV_FILE_VALUES: frozenset[str] = frozenset({"none", "false", "0", "off"})

__all__ = [
    "APP_ENV_VAR",
    "AppEnv",
    "DEFAULT_APP_ENV",
    "ENV_FILE_OVERRIDE_VAR",
    "VALID_APP_ENVS",
    "apply_env_defaults",
    "load_env_mapping",
    "normalize_app_env",
    "parse_dotenv_file",
    "resolve_env_files",
]


def normalize_app_env(raw: str | None) -> AppEnv:
    """Validate and normalize DATAPILOT_ENV to one of dev / test / prod."""
    if raw is None or not raw.strip():
        return DEFAULT_APP_ENV
    cleaned = raw.strip().lower()
    if cleaned not in VALID_APP_ENVS:
        raise ConfigurationError(
            f"环境变量 {APP_ENV_VAR} 必须为 dev / test / prod 之一，当前值: {raw!r}"
        )
    return cast(AppEnv, cleaned)


def _parse_dotenv_value(raw_value: str) -> str:
    value = raw_value.strip()
    if not value:
        return ""
    quote = value[0]
    if quote in ("'", '"'):
        idx = 1
        out: list[str] = []
        while idx < len(value):
            ch = value[idx]
            if ch == "\\" and quote == '"' and idx + 1 < len(value):
                nxt = value[idx + 1]
                if nxt in ('"', "\\", "n", "r", "t"):
                    out.append({"n": "\n", "r": "\r", "t": "\t"}.get(nxt, nxt))
                    idx += 2
                    continue
            if ch == quote:
                return "".join(out)
            out.append(ch)
            idx += 1
        return value[1:]

    # Unquoted value: strip inline comment preceded by whitespace.
    for idx, ch in enumerate(value):
        if ch == "#" and idx > 0 and value[idx - 1].isspace():
            return value[:idx].rstrip()
    return value


def parse_dotenv_file(path: Path) -> dict[str, str]:
    """Parse a single `.env` file into a key/value dictionary (UTF-8 / BOM safe)."""
    parsed: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") or line.startswith("export\t"):
            line = line[6:].lstrip()
        if "=" not in line:
            continue
        raw_key, raw_value = line.split("=", 1)
        key = raw_key.strip()
        if not key:
            continue
        parsed[key] = _parse_dotenv_value(raw_value)
    return parsed


def _resolve_effective_app_env(
    *,
    app_env: str | None,
    root: Path,
    live_env: Mapping[str, str],
) -> AppEnv:
    if app_env is not None:
        return normalize_app_env(app_env)
    live_raw = live_env.get(APP_ENV_VAR)
    if live_raw is not None and live_raw.strip():
        return normalize_app_env(live_raw)
    base_file = root / ".env"
    if base_file.is_file():
        base_values = parse_dotenv_file(base_file)
        if APP_ENV_VAR in base_values and base_values[APP_ENV_VAR].strip():
            return normalize_app_env(base_values[APP_ENV_VAR])
    return DEFAULT_APP_ENV


def resolve_env_files(
    *,
    app_env: str | None = None,
    base_dir: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[Path, ...]:
    """Return existing layered `.env*` files ordered from lowest to highest precedence."""
    live_env = os.environ if environ is None else environ
    root = Path.cwd() if base_dir is None else base_dir

    override = live_env.get(ENV_FILE_OVERRIDE_VAR, "").strip()
    if override:
        if override.lower() in _DISABLE_ENV_FILE_VALUES:
            return ()
        override_path = Path(override)
        if not override_path.is_absolute():
            override_path = root / override_path
        if not override_path.is_file():
            raise ConfigurationError(
                f"环境变量 {ENV_FILE_OVERRIDE_VAR} 指定的文件不存在: {override_path}"
            )
        return (override_path,)

    resolved_env = _resolve_effective_app_env(
        app_env=app_env,
        root=root,
        live_env=live_env,
    )
    candidates: tuple[Path, ...]
    if resolved_env == "test":
        candidates = (
            root / ".env",
            root / ".env.test",
            root / ".env.test.local",
        )
    else:
        candidates = (
            root / ".env",
            root / f".env.{resolved_env}",
            root / ".env.local",
            root / f".env.{resolved_env}.local",
        )
    return tuple(path for path in candidates if path.is_file())


def load_env_mapping(
    *,
    app_env: str | None = None,
    base_dir: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Merge layered `.env*` defaults underneath live process environment variables."""
    live_env = os.environ if environ is None else environ
    files = resolve_env_files(app_env=app_env, base_dir=base_dir, environ=live_env)
    merged: dict[str, str] = {}
    for env_file in files:
        merged.update(parse_dotenv_file(env_file))
    merged.update({str(k): str(v) for k, v in live_env.items()})
    resolved_env = normalize_app_env(app_env if app_env is not None else merged.get(APP_ENV_VAR))
    merged[APP_ENV_VAR] = resolved_env
    return merged


def apply_env_defaults(
    *,
    app_env: str | None = None,
    base_dir: Path | None = None,
) -> dict[str, str]:
    """Populate missing process environment variables from layered `.env*` files."""
    merged = load_env_mapping(app_env=app_env, base_dir=base_dir)
    for key, value in merged.items():
        os.environ.setdefault(key, value)
    return merged
