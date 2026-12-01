# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Typed result of applying a Keymaster lock choice."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class AssociationFlowResult:
    """Association transition outcome and sanitized form errors."""

    user_input: dict[str, Any]
    errors: dict[str, str]
