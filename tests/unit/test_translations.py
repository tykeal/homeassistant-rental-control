# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Keep the shipped translation files aligned and free of retired text."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).parents[2] / "custom_components" / "rental_control"
_FILES = (
    _ROOT / "strings.json",
    _ROOT / "translations" / "en.json",
    _ROOT / "translations" / "fr.json",
)
_RETIRED = (
    "attest",
    "Verified Keymaster configuration",
    "Keymaster configuration to manage",
    "keymaster_selector_repair",
    "Configuration Keymaster vérifiée",
    "Configuration du Keymaster à gérer",
)


def _flatten(value: Any, prefix: str = "") -> dict[str, str]:
    """Return every leaf string keyed by its dotted path."""
    if not isinstance(value, dict):
        return {prefix: str(value)}
    leaves: dict[str, str] = {}
    for key, item in value.items():
        leaves.update(_flatten(item, f"{prefix}.{key}" if prefix else key))
    return leaves


def _load(path: Path) -> dict[str, str]:
    """Load one translation file as dotted-path leaves."""
    return _flatten(json.loads(path.read_text(encoding="utf-8")))


@pytest.mark.parametrize("path", _FILES[1:], ids=lambda path: path.name)
def test_translations_match_strings_key_set(path: Path) -> None:
    """Every translation ships exactly the keys strings.json defines."""
    assert set(_load(path)) == set(_load(_FILES[0]))


@pytest.mark.parametrize("path", _FILES, ids=lambda path: path.name)
def test_no_shipped_string_names_a_retired_lock_setting(path: Path) -> None:
    """No key or text mentions the attestation or the two old lock settings."""
    for key, text in _load(path).items():
        for retired in _RETIRED:
            assert retired.lower() not in f"{key} {text}".lower(), key
