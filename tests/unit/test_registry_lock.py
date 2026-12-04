# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Tests for POSIX process-shared protected-registry locking."""

from __future__ import annotations

import asyncio
import builtins
from collections.abc import Callable
import errno
import multiprocessing
import os
from pathlib import Path
import threading
import time
from typing import Any
from typing import cast

import pytest

from custom_components.rental_control.allocator import (
    protected_registry as store_module,
)
from custom_components.rental_control.allocator import registry_locks
from custom_components.rental_control.allocator.models import IOLockAttempt
from custom_components.rental_control.allocator.models import StorageRunResult
from custom_components.rental_control.allocator.models import StorageRunState


def _record_release(released: list[int]) -> Callable[[int], bool]:
    """Return a typed process-lock release stub that records its descriptor."""

    def release(descriptor: int) -> bool:
        """Record one released process descriptor."""
        released.append(descriptor)
        return True

    return release


def _hold_registry_lock(
    storage_dir: str,
    acquired: multiprocessing.synchronize.Event,
    release: multiprocessing.synchronize.Event,
) -> None:
    """Hold the actual RC lock in a separate process until released."""
    attempt = store_module.try_acquire_io_lock(Path(storage_dir))
    if attempt.descriptor is None:
        acquired.set()
        return
    acquired.set()
    release.wait(timeout=10)
    store_module.release_io_lock(attempt.descriptor)


@pytest.mark.skipif(os.name != "posix", reason="POSIX flock must be tested natively")
def test_process_lock_reports_actual_second_process_contention(
    tmp_path: Path,
) -> None:
    """Classify real flock contention as busy and allow a later retry."""
    storage = tmp_path / ".storage"
    storage.mkdir()
    context = multiprocessing.get_context("spawn")
    acquired = context.Event()
    release = context.Event()
    process = context.Process(
        target=_hold_registry_lock,
        args=(str(storage), acquired, release),
    )
    process.start()
    try:
        assert acquired.wait(timeout=5)

        busy = store_module.try_acquire_io_lock(storage)

        assert busy.descriptor is None
        assert busy.busy
        assert busy.failure_code is None
    finally:
        release.set()
        process.join(timeout=5)
        if process.is_alive():
            process.terminate()
            process.join(timeout=5)

    retry = store_module.try_acquire_io_lock(storage)
    assert retry.descriptor is not None
    assert not retry.busy
    assert retry.failure_code is None
    assert store_module.release_io_lock(retry.descriptor)


def _lock_file(storage: Path, mode: int = 0o600) -> Path:
    """Create the RC lock file in a fresh storage directory with ``mode``."""
    storage.mkdir()
    lock_file = storage / store_module._IO_LOCK_NAME
    lock_file.touch(mode=0o600)
    lock_file.chmod(mode)
    return lock_file


def _assert_unsafe(storage: Path, result: IOLockAttempt, condition: str) -> None:
    """Assert a closed, unsafe attempt that recorded exactly ``condition``."""
    assert result.descriptor is None
    assert not result.busy
    assert result.failure_code == "unsafe_lock"
    assert registry_locks.unsafe_lock_condition(storage) == condition


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission check")
def test_owned_lock_file_with_wrong_mode_is_made_private(tmp_path: Path) -> None:
    """A lock file we own but left 0644 (e.g. by a restore) heals to 0600."""
    storage = tmp_path / ".storage"
    lock_file = _lock_file(storage, 0o644)

    result = store_module.try_acquire_io_lock(storage)

    assert result.descriptor is not None
    assert result.failure_code is None
    assert lock_file.stat().st_mode & 0o777 == 0o600
    assert registry_locks.unsafe_lock_condition(storage) is None
    assert store_module.release_io_lock(result.descriptor)


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission check")
@pytest.mark.parametrize("refuse", [False, True])
def test_filesystem_ignoring_chmod_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refuse: bool
) -> None:
    """A share that ignores or refuses chmod reports the filesystem."""
    storage = tmp_path / ".storage"
    lock_file = _lock_file(storage, 0o644)

    def ineffective_fchmod(_descriptor: int, _mode: int) -> None:
        """Model an SMB/CIFS mount with fixed file modes."""
        if refuse:
            raise OSError(errno.EPERM, "fixed mode")

    monkeypatch.setattr(registry_locks.os, "fchmod", ineffective_fchmod)

    _assert_unsafe(storage, store_module.try_acquire_io_lock(storage), "filesystem")
    assert lock_file.stat().st_mode & 0o777 == 0o644


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership check")
def test_foreign_owned_lock_file_is_left_alone_when_not_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another user's lock file is neither shared nor changed."""
    storage = tmp_path / ".storage"
    lock_file = _lock_file(storage, 0o644)
    foreign = os.geteuid() + 1 if os.geteuid() else 1
    monkeypatch.setattr(registry_locks.os, "geteuid", lambda: foreign)

    def no_chown(*_args: object) -> None:
        """Fail if a non-root process tries to take the file over."""
        raise AssertionError("must not chown")

    monkeypatch.setattr(registry_locks.os, "fchown", no_chown)

    _assert_unsafe(storage, store_module.try_acquire_io_lock(storage), "lock_owner")
    assert lock_file.stat().st_mode & 0o777 == 0o644


def _report_foreign_owner(monkeypatch: pytest.MonkeyPatch, lock_file: Path) -> None:
    """Make the opened lock file report another uid, as a mapped share can."""
    real_fstat = os.fstat
    inode = lock_file.stat().st_ino

    def fstat(descriptor: int) -> os.stat_result:
        """Report a foreign owner for the lock file only."""
        values = list(real_fstat(descriptor))
        if values[1] == inode:
            values[4] = os.geteuid() + 1
        return os.stat_result(values)

    def no_change(*_args: object) -> None:
        """Fail if a non-root process tries to change a foreign file."""
        raise AssertionError("must not chown or chmod a foreign lock file")

    monkeypatch.setattr(registry_locks.os, "fstat", fstat)
    monkeypatch.setattr(registry_locks.os, "fchown", no_change)
    monkeypatch.setattr(registry_locks.os, "fchmod", no_change)


@pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0, reason="non-root ownership check"
)
def test_private_foreign_lock_file_in_our_storage_is_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A single-link 0600 lock file in a .storage we own may be another uid's."""
    storage = tmp_path / ".storage"
    lock_file = _lock_file(storage)
    _report_foreign_owner(monkeypatch, lock_file)

    result = store_module.try_acquire_io_lock(storage)

    assert result.descriptor is not None
    assert registry_locks.unsafe_lock_condition(storage) is None
    assert store_module.release_io_lock(result.descriptor)


@pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0, reason="non-root ownership check"
)
def test_foreign_lock_file_with_wrong_mode_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another uid's lock file must already be exactly 0600."""
    storage = tmp_path / ".storage"
    lock_file = _lock_file(storage, 0o640)
    _report_foreign_owner(monkeypatch, lock_file)

    _assert_unsafe(storage, store_module.try_acquire_io_lock(storage), "lock_owner")
    assert lock_file.stat().st_mode & 0o777 == 0o640


@pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0, reason="non-root ownership check"
)
def test_hardlinked_foreign_lock_file_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another uid's private lock file still needs a single link."""
    storage = tmp_path / ".storage"
    lock_file = _lock_file(storage)
    os.link(lock_file, tmp_path / "outside-lock")
    _report_foreign_owner(monkeypatch, lock_file)

    result = store_module.try_acquire_io_lock(storage)

    _assert_unsafe(storage, result, "lock_link_count")


@pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0, reason="non-root ownership check"
)
def test_foreign_lock_file_in_foreign_storage_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another uid's lock file is used only in a .storage HA owns."""
    storage = tmp_path / ".storage"
    lock_file = _lock_file(storage)
    _report_foreign_owner(monkeypatch, lock_file)
    real_stat = os.stat

    def stat_(
        path: str | os.PathLike[str], *args: object, **kwargs: object
    ) -> os.stat_result:
        """Report the storage directory as owned by another uid."""
        result = real_stat(path, *args, **kwargs)  # type: ignore[arg-type]
        if Path(path) == storage:
            values = list(result)
            values[4] = os.geteuid() + 1
            return os.stat_result(values)
        return result

    monkeypatch.setattr(registry_locks.os, "stat", stat_)

    _assert_unsafe(storage, store_module.try_acquire_io_lock(storage), "lock_owner")


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership check")
@pytest.mark.parametrize("chown_works", [True, False])
def test_root_takes_over_a_foreign_owned_lock_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chown_works: bool
) -> None:
    """Root chowns and chmods a single-link lock file it does not own."""
    storage = tmp_path / ".storage"
    lock_file = _lock_file(storage, 0o644)
    real_fstat = os.fstat
    owner = {"uid": 1000}
    chowned: list[int] = []

    def fstat(descriptor: int) -> os.stat_result:
        """Report the simulated owner of the opened lock file."""
        values = list(real_fstat(descriptor))
        values[4] = owner["uid"]
        return os.stat_result(values)

    def fchown(_descriptor: int, uid: int, gid: int) -> None:
        """Record the takeover; a squashed share leaves the owner unchanged."""
        assert gid == -1
        chowned.append(uid)
        if chown_works:
            owner["uid"] = uid

    monkeypatch.setattr(registry_locks.os, "geteuid", lambda: 0)
    monkeypatch.setattr(registry_locks.os, "fstat", fstat)
    monkeypatch.setattr(registry_locks.os, "fchown", fchown)

    result = store_module.try_acquire_io_lock(storage)

    assert chowned == [0]
    if chown_works:
        assert result.descriptor is not None
        assert lock_file.stat().st_mode & 0o777 == 0o600
        assert store_module.release_io_lock(result.descriptor)
    else:
        _assert_unsafe(storage, result, "lock_owner")
        assert lock_file.stat().st_mode & 0o777 == 0o644


@pytest.mark.skipif(os.name != "posix", reason="POSIX hard-link check")
def test_hardlinked_lock_file_is_not_accepted(tmp_path: Path) -> None:
    """A second hard-link name cannot alias the stable lock inode."""
    storage = tmp_path / ".storage"
    lock_file = _lock_file(storage, 0o644)
    os.link(lock_file, tmp_path / "outside-lock")

    result = store_module.try_acquire_io_lock(storage)

    _assert_unsafe(storage, result, "lock_link_count")
    assert lock_file.stat().st_nlink == 2
    assert lock_file.stat().st_mode & 0o777 == 0o644


@pytest.mark.skipif(os.name != "posix", reason="POSIX no-follow lock path check")
def test_symlinked_lock_file_is_not_followed(tmp_path: Path) -> None:
    """Reject the lock symlink and leave its target untouched."""
    storage = tmp_path / ".storage"
    storage.mkdir()
    outside = tmp_path / "outside-lock"
    outside.touch(mode=0o600)
    outside.chmod(0o644)
    lock_file = storage / "rental_control.code_registry.io_lock"
    lock_file.symlink_to(outside)

    result = store_module.try_acquire_io_lock(storage)

    _assert_unsafe(storage, result, "lock_symlink")
    assert outside.stat().st_size == 0
    assert outside.stat().st_mode & 0o777 == 0o644


@pytest.mark.skipif(os.name != "posix", reason="POSIX non-regular lock check")
def test_non_regular_lock_path_is_rejected(tmp_path: Path) -> None:
    """A FIFO at the lock path is reported, not opened for locking."""
    storage = tmp_path / ".storage"
    storage.mkdir()
    os.mkfifo(storage / store_module._IO_LOCK_NAME, 0o600)

    result = store_module.try_acquire_io_lock(storage)

    _assert_unsafe(storage, result, "lock_not_regular")


@pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0, reason="non-root permission check"
)
@pytest.mark.parametrize("mode", [0o400, 0o200])
def test_owned_lock_file_refusing_read_write_is_made_private(
    tmp_path: Path, mode: int
) -> None:
    """A mode that makes the read-write open fail is healed, then locked."""
    storage = tmp_path / ".storage"
    lock_file = _lock_file(storage, mode)

    result = store_module.try_acquire_io_lock(storage)

    assert result.descriptor is not None
    assert lock_file.stat().st_mode & 0o777 == 0o600
    assert registry_locks.unsafe_lock_condition(storage) is None
    assert store_module.release_io_lock(result.descriptor)


@pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0, reason="non-root permission check"
)
def test_owned_lock_file_without_owner_access_names_the_mode(
    tmp_path: Path,
) -> None:
    """A mode with no owner read or write cannot be healed via a descriptor."""
    storage = tmp_path / ".storage"
    lock_file = _lock_file(storage, 0o000)

    result = store_module.try_acquire_io_lock(storage)

    _assert_unsafe(storage, result, "lock_permissions")
    assert lock_file.stat().st_mode & 0o777 == 0o000


@pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0, reason="non-root permission check"
)
def test_refused_hardlinked_lock_file_is_not_healed(tmp_path: Path) -> None:
    """The refused-open path still rejects a hard link before any chmod."""
    storage = tmp_path / ".storage"
    lock_file = _lock_file(storage, 0o400)
    os.link(lock_file, tmp_path / "outside-lock")

    result = store_module.try_acquire_io_lock(storage)

    _assert_unsafe(storage, result, "lock_link_count")
    assert lock_file.stat().st_mode & 0o777 == 0o400


@pytest.mark.skipif(os.name != "posix", reason="POSIX non-regular lock check")
def test_directory_at_lock_path_is_named(tmp_path: Path) -> None:
    """A directory at the lock path reports a non-regular lock file."""
    storage = tmp_path / ".storage"
    storage.mkdir()
    (storage / store_module._IO_LOCK_NAME).mkdir()

    result = store_module.try_acquire_io_lock(storage)

    _assert_unsafe(storage, result, "lock_not_regular")


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership check")
def test_foreign_lock_file_refusing_open_names_the_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A foreign 0600 lock file refusing the open reports its owner."""
    storage = tmp_path / ".storage"
    lock_file = _lock_file(storage)
    real_open = os.open

    def refuse_lock_file(path: str | os.PathLike[str], flags: int, *args: int) -> int:
        """Refuse the lock file as the kernel would for another user's file."""
        if Path(path) == lock_file:
            raise PermissionError(errno.EACCES, "denied")
        return real_open(path, flags, *args)

    monkeypatch.setattr(os, "open", refuse_lock_file)
    monkeypatch.setattr(os, "geteuid", lambda: lock_file.stat().st_uid + 1)

    result = store_module.try_acquire_io_lock(storage)

    _assert_unsafe(storage, result, "lock_owner")


@pytest.mark.skipif(os.name != "posix", reason="POSIX storage path check")
def test_symlinked_storage_directory_is_not_used_for_locking(
    tmp_path: Path,
) -> None:
    """Reject a storage alias that is not HA's fixed .storage name."""
    real_storage = tmp_path / "real-storage"
    real_storage.mkdir()
    aliased_storage = tmp_path / "aliased-storage"
    aliased_storage.symlink_to(real_storage, target_is_directory=True)

    result = store_module.try_acquire_io_lock(aliased_storage)

    _assert_unsafe(aliased_storage, result, "storage_directory")
    assert not (real_storage / store_module._IO_LOCK_NAME).exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX storage path check")
def test_symlinked_dot_storage_to_owned_directory_is_used(tmp_path: Path) -> None:
    """HA's .storage may link to a real directory the HA user owns."""
    real_storage = tmp_path / "real-storage"
    real_storage.mkdir()
    storage = tmp_path / ".storage"
    storage.symlink_to(real_storage, target_is_directory=True)

    result = store_module.try_acquire_io_lock(storage)

    assert result.descriptor is not None
    assert result.failure_code is None
    lock_file = real_storage / store_module._IO_LOCK_NAME
    assert lock_file.stat().st_mode & 0o777 == 0o600
    assert store_module.release_io_lock(result.descriptor)


@pytest.mark.skipif(os.name != "posix", reason="POSIX storage path check")
@pytest.mark.parametrize("target", ["file", "missing"])
def test_symlinked_dot_storage_to_non_directory_is_rejected(
    tmp_path: Path, target: str
) -> None:
    """A .storage link to a file or nothing never gets a lock file."""
    destination = tmp_path / "destination"
    if target == "file":
        destination.write_bytes(b"untouched")
    storage = tmp_path / ".storage"
    storage.symlink_to(destination)

    result = store_module.try_acquire_io_lock(storage)

    _assert_unsafe(storage, result, "storage_directory")
    if target == "file":
        assert destination.read_bytes() == b"untouched"
    else:
        assert not destination.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX storage path check")
def test_symlinked_dot_storage_to_foreign_directory_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A .storage link to another user's directory is not used."""
    real_storage = tmp_path / "real-storage"
    real_storage.mkdir()
    storage = tmp_path / ".storage"
    storage.symlink_to(real_storage, target_is_directory=True)
    foreign = os.geteuid() + 1 if os.geteuid() else 1
    monkeypatch.setattr(registry_locks.os, "geteuid", lambda: foreign)

    result = store_module.try_acquire_io_lock(storage)

    _assert_unsafe(storage, result, "storage_owner")
    assert not (real_storage / store_module._IO_LOCK_NAME).exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX flock error classification")
def test_process_lock_contention_error_closes_open_descriptor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An EAGAIN flock result is busy and does not leak its file descriptor."""
    import fcntl

    storage = tmp_path / ".storage"
    storage.mkdir()
    opened: list[int] = []
    original_open = os.open

    def capture_open(*args, **kwargs) -> int:
        """Track the real descriptor so the failed acquisition can be checked."""
        descriptor = original_open(*args, **kwargs)
        opened.append(descriptor)
        return descriptor

    def contend(_descriptor: int, _operation: int) -> None:
        """Report kernel-style nonblocking contention."""
        raise BlockingIOError(errno.EAGAIN, "synthetic contention")

    monkeypatch.setattr(os, "open", capture_open)
    monkeypatch.setattr(fcntl, "flock", contend)

    result = store_module.try_acquire_io_lock(storage)

    assert result.descriptor is None
    assert result.busy
    assert result.failure_code is None
    assert opened
    with pytest.raises(OSError):
        os.fstat(opened[0])


@pytest.mark.skipif(os.name != "posix", reason="POSIX flock release")
def test_process_lock_release_failure_is_sanitized_and_closes_descriptor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed unlock returns false while still closing the acquired descriptor."""
    import fcntl

    storage = tmp_path / ".storage"
    storage.mkdir()
    attempt = store_module.try_acquire_io_lock(storage)
    assert attempt.descriptor is not None

    def fail_unlock(_descriptor: int, _operation: int) -> None:
        """Inject a sanitized process-lock release failure."""
        raise OSError(errno.EIO, "synthetic unlock failure")

    monkeypatch.setattr(fcntl, "flock", fail_unlock)

    assert not registry_locks.release_io_lock(attempt.descriptor)
    with pytest.raises(OSError):
        os.fstat(attempt.descriptor)


@pytest.mark.skipif(os.name != "posix", reason="POSIX flock interruption")
def test_interrupted_nonblocking_lock_retries_inside_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retry EINTR only while the caller's monotonic queue deadline remains."""
    import fcntl

    storage = tmp_path / ".storage"
    storage.mkdir()
    original_flock = fcntl.flock
    calls = 0

    def interrupt_once(descriptor: int, operation: int) -> None:
        """Inject one interruption before taking the real process lock."""
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError(errno.EINTR, "synthetic interrupt")
        original_flock(descriptor, operation)

    monkeypatch.setattr(fcntl, "flock", interrupt_once)
    result = store_module.try_acquire_io_lock(storage, deadline=time.monotonic() + 1)

    assert result.descriptor is not None
    assert calls == 2
    assert store_module.release_io_lock(result.descriptor)


@pytest.mark.skipif(os.name != "posix", reason="POSIX flock interruption")
def test_interrupted_lock_outside_deadline_closes_descriptor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An EINTR after deadline returns a sanitized failure without leaking fd."""
    import fcntl

    storage = tmp_path / ".storage"
    storage.mkdir()
    opened: list[int] = []
    original_open = os.open

    def capture_open(*args, **kwargs) -> int:
        """Track the real descriptor so the failed acquisition can be checked."""
        descriptor = original_open(*args, **kwargs)
        opened.append(descriptor)
        return descriptor

    def interrupt(descriptor: int, operation: int) -> None:
        """Inject a late interruption after the lock deadline."""
        raise OSError(errno.EINTR, "synthetic late interrupt")

    monkeypatch.setattr(os, "open", capture_open)
    monkeypatch.setattr(fcntl, "flock", interrupt)
    result = store_module.try_acquire_io_lock(storage, deadline=time.monotonic() - 1)

    assert result.descriptor is None
    assert result.failure_code == "lock_unavailable"
    assert opened
    with pytest.raises(OSError):
        os.fstat(opened[0])


def test_unsupported_platform_fails_closed_without_touching_storage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Do not claim unverified Windows path traversal or locking support."""
    storage = tmp_path / ".storage"
    storage.mkdir()
    monkeypatch.setattr(store_module.os, "name", "nt")
    target = storage / "rental_control.code_registry"

    read_result = store_module.read_bounded_bytes(target, maximum=1024)
    lock_result = store_module.try_acquire_io_lock(storage)
    write_result = store_module.atomic_write_bytes(target, b"protected", maximum=1024)

    assert read_result.state.value == "failed"
    assert read_result.failure_code == "unsafe_path"
    assert lock_result.descriptor is None
    assert lock_result.failure_code == "lock_unavailable"
    assert not write_result.acknowledged
    assert write_result.failure_code == "write_unavailable"
    assert not target.exists()
    assert not (storage / store_module._IO_LOCK_NAME).exists()


@pytest.mark.asyncio
async def test_protected_operation_rejects_bad_deadlines_and_busy_async_lock(
    tmp_path: Path,
) -> None:
    """Invalid or contended async locks return BUSY without running storage."""
    storage = tmp_path / ".storage"
    storage.mkdir()
    operation_calls = 0

    def operation() -> str:
        """Record an unexpected worker start."""
        nonlocal operation_calls
        operation_calls += 1
        return "unexpected"

    for deadline in (True, 0, -1, float("nan")):
        result = await registry_locks.async_run_protected_operation(
            asyncio.Lock(),
            storage,
            operation,
            deadline_seconds=deadline,
        )
        assert result.state is StorageRunState.BUSY
    lock = asyncio.Lock()
    await lock.acquire()
    busy = await registry_locks.async_run_protected_operation(
        lock,
        storage,
        operation,
        deadline_seconds=0.01,
    )
    lock.release()
    assert busy.state is StorageRunState.BUSY
    assert operation_calls == 0


@pytest.mark.asyncio
async def test_protected_operation_start_and_completion_failures_are_sanitized(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Start refusal skips I/O; callbacks and worker failures stay typed."""
    storage = tmp_path / ".storage"
    storage.mkdir()
    monkeypatch.setattr(
        registry_locks,
        "try_acquire_io_lock",
        lambda *_args: IOLockAttempt(123),
    )
    released: list[int] = []

    def release(descriptor: int) -> bool:
        """Capture the descriptor released during preflight refusal."""
        released.append(descriptor)
        return True

    monkeypatch.setattr(registry_locks, "release_io_lock", release)
    operation_calls = 0

    def operation() -> None:
        """Record an unexpected worker start."""
        nonlocal operation_calls
        operation_calls += 1

    start_refused = await registry_locks.async_run_protected_operation(
        asyncio.Lock(),
        storage,
        operation,
        on_start=lambda: StorageRunResult(StorageRunState.BUSY),
    )
    assert start_refused.state is StorageRunState.BUSY
    assert operation_calls == 0
    assert released == [123]

    def bad_start() -> None:
        """Raise from a caller-owned preflight without exposing the exception."""
        raise RuntimeError("private preflight detail")

    start_failed = await registry_locks.async_run_protected_operation(
        asyncio.Lock(),
        storage,
        operation,
        on_start=bad_start,
    )
    assert start_failed.state is StorageRunState.UNAVAILABLE
    assert start_failed.failure_code == "operation_failed"
    assert operation_calls == 0

    completion_calls: list[StorageRunResult] = []

    def bad_completion(result: StorageRunResult) -> None:
        """Fail once, then accept the sanitized retry result."""
        completion_calls.append(result)
        if len(completion_calls) == 1:
            raise RuntimeError("private callback detail")

    worker_failed = await registry_locks.async_run_protected_operation(
        asyncio.Lock(),
        storage,
        lambda: (_ for _ in ()).throw(RuntimeError("private worker detail")),
        on_completion=bad_completion,
    )
    assert worker_failed.state is StorageRunState.UNCERTAIN
    assert worker_failed.failure_code == "completion_failed"
    assert [item.failure_code for item in completion_calls] == [
        "io_failed",
        "completion_failed",
    ]

    def invalid_start_result() -> StorageRunResult | None:
        """A callback result with the wrong contract cannot authorize I/O."""
        return cast(StorageRunResult, object())

    invalid_start = await registry_locks.async_run_protected_operation(
        asyncio.Lock(),
        storage,
        operation,
        on_start=invalid_start_result,
    )
    assert invalid_start.state is StorageRunState.UNAVAILABLE
    assert invalid_start.failure_code == "operation_failed"
    assert operation_calls == 0


@pytest.mark.asyncio
async def test_repeated_completion_failure_remains_uncertain_and_sanitized(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A callback that rejects both outcomes cannot expose private exception text."""
    storage = tmp_path / ".storage"
    storage.mkdir()
    monkeypatch.setattr(
        registry_locks,
        "try_acquire_io_lock",
        lambda *_args: IOLockAttempt(789),
    )
    monkeypatch.setattr(registry_locks, "release_io_lock", lambda _fd: True)
    callback_results: list[StorageRunResult] = []

    def fail_completion(result: StorageRunResult) -> None:
        """Reject both the original and the sanitized completion result."""
        callback_results.append(result)
        raise RuntimeError("private completion detail")

    result = await registry_locks.async_run_protected_operation(
        asyncio.Lock(),
        storage,
        lambda: "durable",
        on_completion=fail_completion,
    )

    assert result.state is StorageRunState.UNCERTAIN
    assert result.failure_code == "completion_failed"
    assert [item.failure_code for item in callback_results] == [
        None,
        "completion_failed",
    ]
    assert "private completion detail" not in caplog.text


@pytest.mark.asyncio
async def test_cancelled_protected_io_drains_and_applies_result_before_propagating(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation cannot release the async lock before worker completion."""
    storage = tmp_path / ".storage"
    storage.mkdir()
    monkeypatch.setattr(
        registry_locks,
        "try_acquire_io_lock",
        lambda *_args: IOLockAttempt(456),
    )
    monkeypatch.setattr(registry_locks, "release_io_lock", lambda _fd: True)
    worker_started = threading.Event()
    finish_worker = threading.Event()
    completion: list[StorageRunResult] = []

    def operation() -> str:
        """Wait for the simulated durable operation to finish."""
        worker_started.set()
        assert finish_worker.wait(timeout=3)
        return "durable"

    lock = asyncio.Lock()
    task = asyncio.create_task(
        registry_locks.async_run_protected_operation(
            lock,
            storage,
            operation,
            on_completion=completion.append,
        )
    )
    assert await asyncio.to_thread(worker_started.wait, 1)
    task.cancel()
    await asyncio.sleep(0)
    assert lock.locked()
    task.cancel()
    await asyncio.sleep(0)
    assert lock.locked()
    finish_worker.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not lock.locked()
    assert len(completion) == 1
    assert completion[0].state is StorageRunState.COMPLETED
    assert completion[0].value == "durable"


@pytest.mark.asyncio
async def test_protected_operation_sanitizes_executor_and_lock_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Executor submission and async-lock errors remain typed and fail closed."""
    storage = tmp_path / ".storage"
    storage.mkdir()
    loop = asyncio.get_running_loop()
    actual_run_in_executor = loop.run_in_executor

    def fail_acquisition(executor, function, *args):
        """Fail only the process-lock worker submission."""
        if function is registry_locks.try_acquire_io_lock:
            raise RuntimeError("private executor detail")
        return actual_run_in_executor(executor, function, *args)

    monkeypatch.setattr(loop, "run_in_executor", fail_acquisition)
    unavailable = await registry_locks.async_run_protected_operation(
        asyncio.Lock(),
        storage,
        lambda: "must-not-run",
    )
    assert unavailable.state is StorageRunState.UNAVAILABLE
    assert unavailable.failure_code == "lock_unavailable"

    class BrokenAsyncLock:
        """Represent an invalid allocator-level lock implementation."""

        async def acquire(self) -> None:
            """Raise when the allocator tries to acquire this invalid lock."""
            raise RuntimeError("private lock detail")

        def release(self) -> None:
            """Fail if code incorrectly releases a lock it did not acquire."""
            raise AssertionError("a failed acquisition cannot be released")

    broken = await registry_locks.async_run_protected_operation(
        cast(asyncio.Lock, BrokenAsyncLock()),
        storage,
        lambda: "must-not-run",
    )
    assert broken.state is StorageRunState.UNAVAILABLE
    assert broken.failure_code == "async_lock_failed"


@pytest.mark.asyncio
async def test_process_lock_release_fallback_runs_when_executor_submission_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A just-acquired OS lock is synchronously released if draining cannot start."""
    storage = tmp_path / ".storage"
    storage.mkdir()
    released: list[int] = []
    monkeypatch.setattr(
        registry_locks,
        "try_acquire_io_lock",
        lambda *_args: IOLockAttempt(1234),
    )
    monkeypatch.setattr(
        registry_locks,
        "release_io_lock",
        _record_release(released),
    )
    loop = asyncio.get_running_loop()
    actual_run_in_executor = loop.run_in_executor

    def fail_release(executor, function, *args):
        """Refuse only the lock-release worker, not process-lock acquisition."""
        if function is registry_locks.release_io_lock:
            raise RuntimeError("private executor detail")
        return actual_run_in_executor(executor, function, *args)

    monkeypatch.setattr(loop, "run_in_executor", fail_release)
    refused = await registry_locks.async_run_protected_operation(
        asyncio.Lock(),
        storage,
        lambda: pytest.fail("start refusal must skip worker I/O"),
        on_start=lambda: StorageRunResult(StorageRunState.BUSY),
    )
    assert refused.state is StorageRunState.BUSY
    assert released == [1234]


@pytest.mark.skipif(os.name != "posix", reason="POSIX lock open failure")
@pytest.mark.parametrize(
    ("error_number", "failure_code"),
    [(errno.EACCES, "lock_unavailable"), (errno.ELOOP, "unsafe_lock")],
)
def test_lock_open_failures_are_classified_without_creating_data(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error_number: int,
    failure_code: str,
) -> None:
    """Open failures remain sanitized and do not leave a partial lock file."""
    storage = tmp_path / ".storage"
    storage.mkdir()

    def fail_open(*_args: object, **_kwargs: object) -> int:
        """Model an unavailable process-lock path."""
        raise OSError(error_number, "private path")

    monkeypatch.setattr(registry_locks.os, "open", fail_open)
    result = store_module.try_acquire_io_lock(storage)
    assert result.descriptor is None
    assert result.failure_code == failure_code
    assert not (storage / registry_locks._IO_LOCK_NAME).exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX lock close failure")
def test_lock_close_failure_is_not_reported_as_release_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An OS close failure remains visible as a false release acknowledgement."""
    storage = tmp_path / ".storage"
    storage.mkdir()
    attempt = store_module.try_acquire_io_lock(storage)
    assert attempt.descriptor is not None
    descriptor = attempt.descriptor

    def fail_close(_descriptor: int) -> None:
        """Model a failed OS descriptor close."""
        raise OSError(errno.EIO, "private close failure")

    monkeypatch.setattr(registry_locks.os, "close", fail_close)
    assert not registry_locks.release_io_lock(descriptor)
    monkeypatch.undo()
    os.close(descriptor)


@pytest.mark.asyncio
async def test_cancelled_lock_acquisition_drains_and_releases_late_descriptor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled wait cannot leak a process lock acquired by its worker."""
    storage = tmp_path / ".storage"
    storage.mkdir()
    worker_started = threading.Event()
    release_worker = threading.Event()
    released: list[int] = []

    def acquire_later(*_args: object) -> IOLockAttempt:
        """Hold the worker until the awaiting task has been cancelled."""
        worker_started.set()
        assert release_worker.wait(timeout=3)
        return IOLockAttempt(765)

    monkeypatch.setattr(registry_locks, "try_acquire_io_lock", acquire_later)
    monkeypatch.setattr(
        registry_locks,
        "release_io_lock",
        _record_release(released),
    )
    task = asyncio.create_task(
        registry_locks.async_run_protected_operation(
            asyncio.Lock(), storage, lambda: "must-not-run"
        )
    )
    assert await asyncio.to_thread(worker_started.wait, 1)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    release_worker.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert released == [765]


@pytest.mark.asyncio
async def test_deadline_expiry_after_process_lock_acquisition_releases_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lock returned after the shared deadline is released and reported busy."""
    storage = tmp_path / ".storage"
    storage.mkdir()
    clock_values = iter((0.0, 0.0, 0.0, 6.0))
    released: list[int] = []
    monkeypatch.setattr(registry_locks, "monotonic", lambda: next(clock_values))
    monkeypatch.setattr(
        registry_locks,
        "try_acquire_io_lock",
        lambda *_args: IOLockAttempt(876),
    )
    monkeypatch.setattr(
        registry_locks,
        "release_io_lock",
        _record_release(released),
    )

    result = await registry_locks.async_run_protected_operation(
        asyncio.Lock(), storage, lambda: "must-not-run"
    )

    assert result.state is StorageRunState.BUSY
    assert released == [876]


@pytest.mark.asyncio
async def test_run_worker_submission_failure_releases_process_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failure to submit the durable worker returns unavailable and releases."""
    storage = tmp_path / ".storage"
    storage.mkdir()
    released: list[int] = []
    monkeypatch.setattr(
        registry_locks,
        "try_acquire_io_lock",
        lambda *_args: IOLockAttempt(987),
    )
    monkeypatch.setattr(
        registry_locks,
        "release_io_lock",
        _record_release(released),
    )
    loop = asyncio.get_running_loop()
    original_executor = loop.run_in_executor

    def fail_worker(executor, function, *args):
        """Reject only the protected-operation worker submission."""
        if function is registry_locks._run_with_io_lock:
            raise RuntimeError("private executor detail")
        return original_executor(executor, function, *args)

    monkeypatch.setattr(loop, "run_in_executor", fail_worker)
    result = await registry_locks.async_run_protected_operation(
        asyncio.Lock(), storage, lambda: "must-not-run"
    )

    assert result.state is StorageRunState.UNAVAILABLE
    assert result.failure_code == "io_failed"
    assert released == [987]


@pytest.mark.skipif(os.name != "posix", reason="POSIX fcntl availability")
def test_missing_fcntl_closes_lock_descriptor_and_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without process-lock support, no descriptor or protected write is accepted."""
    storage = tmp_path / ".storage"
    storage.mkdir()
    opened: list[int] = []
    original_open = os.open
    original_import = builtins.__import__

    def capture_open(*args: Any, **kwargs: Any) -> int:
        """Keep the descriptor for verifying cleanup when fcntl is unavailable."""
        descriptor = original_open(*args, **kwargs)
        opened.append(descriptor)
        return descriptor

    def missing_fcntl(*args: Any, **kwargs: Any) -> Any:
        """Make process-lock support unavailable without changing other imports."""
        if args and args[0] == "fcntl":
            raise ImportError("private capability detail")
        return original_import(*args, **kwargs)

    monkeypatch.setattr(registry_locks.os, "open", cast(Any, capture_open))
    monkeypatch.setattr(builtins, "__import__", cast(Any, missing_fcntl))
    result = store_module.try_acquire_io_lock(storage)

    assert result.descriptor is None
    assert result.failure_code == "lock_unavailable"
    assert opened
    with pytest.raises(OSError):
        os.fstat(opened[0])


@pytest.mark.asyncio
async def test_failed_process_lock_worker_is_unavailable_not_authorized(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unexpected acquisition worker result cannot enter protected I/O."""
    storage = tmp_path / ".storage"
    storage.mkdir()
    operation_calls = 0

    def fail_acquisition(*_args: object) -> IOLockAttempt:
        """Model an exception in the process-lock acquisition worker."""
        raise RuntimeError("private worker detail")

    def operation() -> str:
        """Track whether protected work ran without an acquired lock."""
        nonlocal operation_calls
        operation_calls += 1
        return "must-not-run"

    monkeypatch.setattr(registry_locks, "try_acquire_io_lock", fail_acquisition)
    result = await registry_locks.async_run_protected_operation(
        asyncio.Lock(), storage, operation
    )

    assert result.state is StorageRunState.UNAVAILABLE
    assert result.failure_code == "lock_unavailable"
    assert operation_calls == 0


@pytest.mark.asyncio
async def test_expired_shared_deadline_does_not_acquire_async_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deadline exhausted before waiting performs no lock or storage work."""
    storage = tmp_path / ".storage"
    storage.mkdir()
    clock_values = iter((0.0, 10.0))
    operation_calls = 0

    def operation() -> None:
        """Track work that must not run after the shared deadline expires."""
        nonlocal operation_calls
        operation_calls += 1

    monkeypatch.setattr(registry_locks, "monotonic", lambda: next(clock_values))
    result = await registry_locks.async_run_protected_operation(
        asyncio.Lock(), storage, operation
    )

    assert result.state is StorageRunState.BUSY
    assert operation_calls == 0
