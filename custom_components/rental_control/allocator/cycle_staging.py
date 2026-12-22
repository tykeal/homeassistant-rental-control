# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Stage protected cycles so a refused owner transition need not withhold the rest.

The protected commit re-runs the release guard on every staged owner
removal and refuses the whole snapshot if any one fails. A stale owner the
guard will not release would then also discard the cycle's adoptions and
issuance on every refresh (#1054). The cycle is therefore re-staged with
each refused owner retained during sweep and unresolved same-code adoption
moves deferred (#1059), so the remaining changes can commit.
"""

from __future__ import annotations

from collections.abc import Callable
import copy
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
import logging
from typing import Any

from .models import CycleRequest
from .models import CycleResult
from .models import ProtectionLoadResult
from .owner_transitions import OwnerRefusal
from .owner_transitions import owner_transition_authorizer
from .owner_transitions import owner_transition_refusals
from .registry import AllocationRegistry
from .registry_mutation import clone_allocator

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class StagedCycle:
    """One staged cycle, the guard its commit runs, and the refusals met."""

    staged: Any
    result: CycleResult
    authorizer: Callable[[AllocationRegistry, AllocationRegistry], bool]
    retained: dict[str, OwnerRefusal] = field(default_factory=dict)
    unresolved: dict[str, OwnerRefusal] = field(default_factory=dict)

    def failure_detail(self, committed: ProtectionLoadResult) -> str:
        """Describe why the staged cycle failed to commit, without codes."""
        detail = committed.failure_code or committed.state.value
        if self.unresolved:
            first = min(self.unresolved.values(), key=OwnerRefusal.describe)
            detail = f"{detail}: {first.describe()}"
        return detail


def stage_protected_cycle(
    allocator: Any,
    request: CycleRequest,
    resolve: Callable[..., CycleResult],
) -> StagedCycle:
    """Stage a cycle, re-staging it with each refused owner release retained.

    Refusals left ``unresolved`` are transitions the restaging could not
    avoid; the commit is then expected to refuse it.
    """
    observations = [request.observation]
    options: dict[str, Any] = {
        "rekeys": tuple(request.rekeys),
        "forced_release_identities": frozenset(
            directive.identity_key
            for directive in request.forced_reissues
            if directive.identity_key is not None
        ),
    }
    retained: dict[str, OwnerRefusal] = {}
    while True:
        staged = clone_allocator(allocator)
        attempt = (
            replace(
                request,
                refused_releases={key: item.reason for key, item in retained.items()},
            )
            if retained
            else request
        )
        result = resolve(staged, attempt, persist=False)
        found = owner_transition_refusals(
            allocator,
            observations,
            copy.deepcopy(allocator._registry),
            copy.deepcopy(staged._registry),
            **options,
        )
        if found.keys() <= retained.keys():
            break
        retained.update(found)
    if retained and not found:
        _LOGGER.debug(
            "Shared code allocator retained %d owner(s) of entry %s whose "
            "release was refused, for a later refresh: %s",
            len(retained),
            request.observation.entry_id,
            "; ".join(sorted(item.describe() for item in retained.values())),
        )
    return StagedCycle(
        staged,
        result,
        owner_transition_authorizer(allocator, observations, **options),
        retained,
        found,
    )
