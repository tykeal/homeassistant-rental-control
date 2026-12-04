# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Explain an unusable registry lock file and how to fix it (#1005).

Rental Control heals what it safely can (a lock file it owns with the
wrong mode, or a foreign owner when running as root). Anything left is
reported once per start, naming the failed check, the path and a fix.
Activation runs only at startup, so the guidance asks for a restart.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from homeassistant.core import HomeAssistant
from homeassistant.helpers.issue_registry import IssueSeverity
from homeassistant.helpers.issue_registry import async_create_issue

from ..const import DOMAIN
from .registry_files import _IO_LOCK_NAME
from .registry_locks import unsafe_lock_condition

_LOGGER = logging.getLogger(__name__)
ISSUE_ID = "protected_registry_unsafe_storage"
_UNKNOWN = "unknown"
# English problem and fix per condition, for the log only; the Repair
# text comes from translations.
_LOG_TEXT: dict[str, tuple[str, str]] = {
    "lock_symlink": (
        "the lock file is a symbolic link",
        "Stop Home Assistant, run `rm {path}`, then start it again",
    ),
    "lock_not_regular": (
        "the lock file is not a regular file",
        "Stop Home Assistant, remove {path}, then start it again",
    ),
    "lock_link_count": (
        "the lock file has more than one hard link",
        "Stop Home Assistant, run `rm {path}` (remove only this name: the "
        "other link may be the registry or a backup), then start it again",
    ),
    "lock_owner": (
        "the lock file is owned by another user (Home Assistant runs as uid "
        "{uid}); such a file is used only if Home Assistant can open it "
        "read-write and it is mode 0600 in a {storage} owned by uid {uid}",
        "Run `chown {uid}:{gid} {path} && chmod 600 {path}`, or move the "
        "configuration off a share that maps files to another owner, then "
        "restart Home Assistant",
    ),
    "lock_permissions": (
        "the lock file's permissions let Home Assistant neither read nor write it",
        "Run `chmod 600 {path}`, then restart Home Assistant",
    ),
    "filesystem": (
        "the filesystem ignores or refuses `chmod 600` on the lock file",
        "Move the configuration off this share (common with SMB/CIFS or NFS), "
        "or mount it so files are owned by uid {uid} with mode 0600, then "
        "restart Home Assistant",
    ),
    "storage_directory": (
        "{storage} is not a directory or a symbolic link to one",
        "Make {storage} a directory, then restart Home Assistant",
    ),
    "storage_owner": (
        "{storage} links to a directory owned by another user (Home "
        "Assistant runs as uid {uid})",
        "Run `chown {uid}:{gid}` on the link's target directory, or replace "
        "the link with a directory, then restart Home Assistant",
    ),
    _UNKNOWN: (
        "the lock file failed a safety check",
        "Stop Home Assistant, run `rm {path}`, then start it again",
    ),
}


def unsafe_storage_condition(storage_dir: Path) -> str:
    """Return the recorded failed check, or ``unknown`` if none is recorded."""
    condition = unsafe_lock_condition(storage_dir)
    return condition if condition in _LOG_TEXT else _UNKNOWN


def report_unsafe_storage(hass: HomeAssistant, storage_dir: Path) -> None:
    """Log one WARNING and raise one Repair naming the failed check and fix."""
    condition = unsafe_storage_condition(storage_dir)
    placeholders = {
        "path": str(storage_dir / _IO_LOCK_NAME),
        "storage": str(storage_dir),
        "uid": str(os.geteuid()),
        "gid": str(os.getegid()),
    }
    problem, fix = (text.format(**placeholders) for text in _LOG_TEXT[condition])
    _LOGGER.warning(
        "Rental Control cannot use its door code registry lock file %s (%s): "
        "%s. Fix: %s. Entries with a lock stay blocked until then. Entries "
        "without one can still publish codes, unless an entry with a lock has "
        "not read its lock; each entry logs which applies. Rental Control "
        "checks again when Home Assistant restarts (see Settings > System > "
        "Repairs).",
        placeholders["path"],
        condition,
        problem,
        fix,
    )
    try:
        async_create_issue(
            hass,
            DOMAIN,
            ISSUE_ID,
            is_fixable=False,
            is_persistent=False,
            issue_domain=DOMAIN,
            severity=IssueSeverity.ERROR,
            translation_key=f"{ISSUE_ID}_{condition}",
            translation_placeholders=placeholders,
        )
    except Exception:
        _LOGGER.warning("Unable to publish registry lock file repair guidance")


__all__ = ["ISSUE_ID", "report_unsafe_storage", "unsafe_storage_condition"]
