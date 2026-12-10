"""Settings (config.yaml) and secrets (environment variables)."""
from __future__ import annotations

import os
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


class MissingSecret(RuntimeError):
    pass


def load_config(path: Path | None = None) -> dict:
    path = path or ROOT / "config.yaml"
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_theses(path: Path | None = None) -> dict[str, str]:
    """theses.yaml maps moomoo codes to one line on why you own the stock."""
    from .tickers import normalize_code

    path = path or ROOT / "theses.yaml"
    if not path.exists():
        return {}
    with open(path, encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    return {normalize_code(str(k)): str(v).strip() for k, v in raw.items() if v}


def secret(name: str, required: bool = True) -> str | None:
    value = os.environ.get(name, "").strip()
    if required and not value:
        raise MissingSecret(
            f"Missing environment variable {name}. Add it as a GitHub Secret (see SETUP.md)."
        )
    return value or None
