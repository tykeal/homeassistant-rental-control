# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Private protected registry storage protocol helpers."""

from __future__ import annotations

import asyncio
import errno
import logging
import math
import os
from pathlib import Path
import stat
from time import monotonic
from typing import Any
from typing import Callable

from .models import IOLockAttempt
from .models import StorageRunResult
from .models import StorageRunState
from .registry_files import _IO_LOCK_NAME
from .registry_files import storage_directory_condition

_LOGGER = logging.getLogger(__name__)

# Why the last lock attempt for each storage directory was unsafe. The OS
# lock is process-wide, so this is too; a later safe attempt clears it.
_UNSAFE_LOCK_CONDITIONS: dict[str, str] = {}


def unsafe_lock_condition(storage_dir: Path) -> str | None:
    """Return the fixed condition that last made the lock unsafe, if any."""
    return _UNSAFE_LOCK_CONDITIONS.get(str(storage_dir))


def _unsafe_lock(storage_dir: Path, condition: str) -> IOLockAttempt:
    """Record one fixed unsafe-lock condition and fail closed."""
    _UNSAFE_LOCK_CONDITIONS[str(storage_dir)] = condition
    return IOLockAttempt(None, failure_code="unsafe_lock")


def _foreign_lock_condition(file_stat: os.stat_result, storage_dir: Path) -> str | None:
    """Accept another user's lock file only if it is private in our directory.

    Network shares (NFS root_squash, CIFS uid mapping) can report the
    file HA itself created under another uid, and a non-root process can
    neither take it back nor change its mode. A single-link 0600 file in
    a ``.storage`` owned by the HA user is still only shared with that
    one other uid, so it is used as is; anything else fails closed.
    """
    if stat.S_IMODE(file_stat.st_mode) != 0o600:
        return "lock_owner"
    try:
        storage_owner = os.stat(storage_dir).st_uid
    except OSError:
        return "lock_owner"
    if storage_owner != os.geteuid():
        return "lock_owner"
    _LOGGER.debug(
        "Using a private registry lock file owned by uid %s", file_stat.st_uid
    )
    return None


def _private_lock_condition(descriptor: int, storage_dir: Path) -> str | None:
    """Make an RC-only lock file private, or return why it cannot be.

    Only a regular file with a single link is ever changed: it is then
    RC's fixed-name file in HA's storage directory and nothing else. A
    foreign owner is taken over only by root; otherwise it is accepted
    only when already private in a storage directory HA owns. A wrong
    mode is reset by its owner. A filesystem that ignores the change
    (such as an SMB share with fixed modes) fails closed: registry
    writes need private files too, so accepting the lock would only
    defer the failure.
    """
    file_stat = os.fstat(descriptor)
    if not stat.S_ISREG(file_stat.st_mode):
        return "lock_not_regular"
    if file_stat.st_nlink != 1:
        return "lock_link_count"
    euid = os.geteuid()
    if file_stat.st_uid != euid:
        if euid != 0:
            return _foreign_lock_condition(file_stat, storage_dir)
        try:
            os.fchown(descriptor, euid, -1)
            file_stat = os.fstat(descriptor)
        except OSError:
            return "lock_owner"
        if file_stat.st_uid != euid:
            return "lock_owner"
        _LOGGER.info("Took ownership of the shared door code registry lock file")
    if stat.S_IMODE(file_stat.st_mode) != 0o600:
        try:
            os.fchmod(descriptor, 0o600)
            file_stat = os.fstat(descriptor)
        except OSError:
            return "filesystem"
        if stat.S_IMODE(file_stat.st_mode) != 0o600:
            return "filesystem"
        _LOGGER.info("Restored private permissions on the registry lock file")
    return None


# Errors a read-write open of an existing lock file can raise before its
# metadata is checked: a mode without owner read-write, a foreign owner,
# a directory or a socket.
_REFUSED_OPEN_ERRORS = frozenset({errno.EACCES, errno.EPERM, errno.EISDIR, errno.ENXIO})


def _refused_lock_condition(path: Path, storage_dir: Path) -> str | None:
    """Classify a lock file the read-write open refused, healing it if safe.

    None means its mode was made private and it may be opened again.
    """
    file_stat = os.lstat(path)
    if stat.S_ISLNK(file_stat.st_mode):
        return "lock_symlink"
    if not stat.S_ISREG(file_stat.st_mode):
        return "lock_not_regular"
    if file_stat.st_nlink != 1:
        return "lock_link_count"
    if file_stat.st_uid != os.geteuid():
        return "lock_owner"
    flags = os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    for access in (os.O_RDONLY, os.O_WRONLY):
        try:
            descriptor = os.open(path, access | flags)
        except OSError:
            continue
        try:
            return _private_lock_condition(descriptor, storage_dir)
        finally:
            os.close(descriptor)
    return "lock_permissions"


def _open_lock_file(storage_dir: Path, path: Path, flags: int) -> int | IOLockAttempt:
    """Open the lock file, healing an owned file whose mode refuses it."""
    try:
        return os.open(path, flags, 0o600)
    except OSError as error:
        if error.errno not in _REFUSED_OPEN_ERRORS:
            raise
        condition = _refused_lock_condition(path, storage_dir)
        if condition is not None:
            return _unsafe_lock(storage_dir, condition)
    return os.open(path, flags, 0o600)


def try_acquire_io_lock(
    storage_dir: Path, deadline: float | None = None
) -> IOLockAttempt:
    """Try the stable private POSIX lock file once without blocking."""
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW"):
        return IOLockAttempt(None, failure_code="lock_unavailable")
    directory_condition = storage_directory_condition(storage_dir)
    if directory_condition is not None:
        return _unsafe_lock(storage_dir, directory_condition)
    path = storage_dir / _IO_LOCK_NAME
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    descriptor: int | None = None
    try:
        opened = _open_lock_file(storage_dir, path, flags)
        if isinstance(opened, IOLockAttempt):
            return opened
        descriptor = opened
        condition = _private_lock_condition(descriptor, storage_dir)
        if condition is not None:
            os.close(descriptor)
            descriptor = None
            return _unsafe_lock(storage_dir, condition)
        _UNSAFE_LOCK_CONDITIONS.pop(str(storage_dir), None)
        import fcntl

        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as error:
                if (
                    error.errno == errno.EINTR
                    and deadline is not None
                    and monotonic() < deadline
                ):
                    continue
                os.close(descriptor)
                descriptor = None
                if error.errno in {errno.EAGAIN, errno.EWOULDBLOCK}:
                    return IOLockAttempt(None, busy=True)
                return IOLockAttempt(None, failure_code="lock_unavailable")
        return IOLockAttempt(descriptor)
    except OSError as error:
        if descriptor is not None:
            _close_descriptor(descriptor)
        if error.errno in {errno.ELOOP, errno.EMLINK}:
            return _unsafe_lock(storage_dir, "lock_symlink")
        return IOLockAttempt(None, failure_code="lock_unavailable")
    except ImportError:
        if descriptor is not None:
            _close_descriptor(descriptor)
        return IOLockAttempt(None, failure_code="lock_unavailable")


def _close_descriptor(descriptor: int) -> bool:
    """Close a descriptor and return a sanitized best-effort outcome."""
    try:
        os.close(descriptor)
    except OSError:
        return False
    return True


def release_io_lock(descriptor: int) -> bool:
    """Release and close a process lock without exposing an OS exception."""
    released = True
    try:
        import fcntl

        fcntl.flock(descriptor, fcntl.LOCK_UN)
    except ImportError, OSError:
        released = False
    return _close_descriptor(descriptor) and released


def _run_with_io_lock(
    descriptor: int, operation: Callable[[], Any]
) -> StorageRunResult:
    """Run one synchronous operation and always close its process lock."""
    try:
        value = operation()
    except Exception:
        result = StorageRunResult(StorageRunState.UNCERTAIN, failure_code="io_failed")
    else:
        result = StorageRunResult(StorageRunState.COMPLETED, value=value)

    try:
        released = release_io_lock(descriptor)
    except Exception:
        released = False
    if not released:
        return StorageRunResult(
            StorageRunState.UNCERTAIN,
            value=result.value,
            failure_code="lock_release_failed",
        )
    return result


async def _drain_executor_future(
    future: asyncio.Future[Any],
) -> tuple[Any, bool]:
    """Drain submitted work despite repeated cancellation requests."""
    cancelled = False
    while True:
        try:
            return await asyncio.shield(future), cancelled
        except asyncio.CancelledError:
            if future.done() and future.cancelled():
                return None, cancelled
            cancelled = True
            task = asyncio.current_task()
            if task is not None:
                task.uncancel()
        except Exception:
            return None, cancelled


async def _release_io_lock_and_drain(descriptor: int) -> tuple[bool, bool]:
    """Release a newly acquired OS lock even if its requester is cancelled."""
    loop = asyncio.get_running_loop()
    try:
        future = loop.run_in_executor(None, release_io_lock, descriptor)
    except Exception:
        return release_io_lock(descriptor), False
    released, cancelled = await _drain_executor_future(future)
    return released is True, cancelled


async def _acquire_io_lock_until(storage_dir: Path, deadline: float) -> IOLockAttempt:
    """Retry only process-lock contention until the shared deadline."""
    loop = asyncio.get_running_loop()
    while (remaining := deadline - monotonic()) > 0:
        try:
            future = loop.run_in_executor(
                None, try_acquire_io_lock, storage_dir, deadline
            )
        except Exception:
            return IOLockAttempt(None, failure_code="lock_unavailable")
        attempt, cancelled = await _drain_executor_future(future)
        if cancelled:
            if isinstance(attempt, IOLockAttempt) and attempt.descriptor is not None:
                await _release_io_lock_and_drain(attempt.descriptor)
            raise asyncio.CancelledError
        if not isinstance(attempt, IOLockAttempt):
            return IOLockAttempt(None, failure_code="lock_unavailable")
        if not attempt.busy:
            if attempt.descriptor is not None and monotonic() >= deadline:
                _released, cancelled = await _release_io_lock_and_drain(
                    attempt.descriptor
                )
                if cancelled:
                    raise asyncio.CancelledError from None
                return IOLockAttempt(None, busy=True)
            return attempt
        remaining = deadline - monotonic()
        if remaining > 0:
            await asyncio.sleep(min(0.025, remaining))
    return IOLockAttempt(None, busy=True)


def _apply_completion_result(
    result: StorageRunResult,
    on_completion: Callable[[StorageRunResult], None] | None,
) -> StorageRunResult:
    """Apply one sanitized operation outcome before returning or propagating cancel."""
    if on_completion is None:
        return result
    try:
        on_completion(result)
    except Exception:
        result = StorageRunResult(
            StorageRunState.UNCERTAIN,
            value=result.value,
            failure_code="completion_failed",
        )
        try:
            on_completion(result)
        except Exception:
            _LOGGER.error(
                "Protected storage completion callback failed; "
                "the operation remains uncertain"
            )
    return result


async def _run_and_apply_result(
    descriptor: int,
    operation: Callable[[], Any],
    on_completion: Callable[[StorageRunResult], None] | None,
) -> StorageRunResult:
    """Drain one submitted operation, publish its result, then cancel."""
    loop = asyncio.get_running_loop()
    try:
        future = loop.run_in_executor(None, _run_with_io_lock, descriptor, operation)
    except Exception:
        _, cancelled = await _release_io_lock_and_drain(descriptor)
        result = StorageRunResult(StorageRunState.UNAVAILABLE, failure_code="io_failed")
        result = _apply_completion_result(result, on_completion)
        if cancelled:
            raise asyncio.CancelledError from None
        return result
    result, cancelled = await _drain_executor_future(future)
    if not isinstance(result, StorageRunResult):
        result = StorageRunResult(StorageRunState.UNCERTAIN, failure_code="io_failed")
    result = _apply_completion_result(result, on_completion)
    if cancelled:
        raise asyncio.CancelledError from None
    return result


async def async_run_protected_operation(
    async_lock: asyncio.Lock,
    storage_dir: Path,
    operation: Callable[[], Any],
    *,
    deadline_seconds: float = 5.0,
    on_start: Callable[[], StorageRunResult | None] | None = None,
    on_completion: Callable[[StorageRunResult], None] | None = None,
) -> StorageRunResult:
    """Run protected I/O under ordered async/process locks and one deadline.

    Cancellation while acquiring a lock stops the waiter. Once synchronous
    I/O has been submitted, it is drained before the async lock is released;
    ``on_completion`` lets the owner apply the durable result before a pending
    cancellation is re-raised.
    """
    if (
        isinstance(deadline_seconds, bool)
        or not isinstance(deadline_seconds, (int, float))
        or not math.isfinite(deadline_seconds)
        or deadline_seconds <= 0
    ):
        return StorageRunResult(StorageRunState.BUSY)

    deadline = monotonic() + min(deadline_seconds, 5.0)
    remaining = deadline - monotonic()
    if remaining <= 0:
        return StorageRunResult(StorageRunState.BUSY)
    try:
        await asyncio.wait_for(async_lock.acquire(), timeout=remaining)
    except TimeoutError:
        return StorageRunResult(StorageRunState.BUSY)
    except Exception:
        return StorageRunResult(
            StorageRunState.UNAVAILABLE, failure_code="async_lock_failed"
        )

    try:
        attempt = await _acquire_io_lock_until(storage_dir, deadline)
        if attempt.busy:
            return StorageRunResult(StorageRunState.BUSY)
        if attempt.failure_code is not None or attempt.descriptor is None:
            return StorageRunResult(
                StorageRunState.UNAVAILABLE,
                failure_code=attempt.failure_code or "lock_unavailable",
            )
        if on_start is not None:
            try:
                start_result = on_start()
            except Exception:
                _released, cancelled = await _release_io_lock_and_drain(
                    attempt.descriptor
                )
                if cancelled:
                    raise asyncio.CancelledError from None
                return StorageRunResult(
                    StorageRunState.UNAVAILABLE,
                    failure_code="operation_failed",
                )
            if start_result is not None:
                _released, cancelled = await _release_io_lock_and_drain(
                    attempt.descriptor
                )
                if cancelled:
                    raise asyncio.CancelledError from None
                if isinstance(start_result, StorageRunResult):
                    return start_result
                return StorageRunResult(
                    StorageRunState.UNAVAILABLE,
                    failure_code="operation_failed",
                )
        return await _run_and_apply_result(attempt.descriptor, operation, on_completion)
    finally:
        async_lock.release()
