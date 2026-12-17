"""One case, end to end: reset, invoke, capture, evaluate, confirm."""

from __future__ import annotations

import dataclasses
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from backstep.cases import Case
from backstep.compare import CaseResult, Observation, State, Verdict, evaluate_case
from backstep.config import Settings
from backstep.errors import InfraError, ResetError
from backstep.invoker import Invoker, InvokeResult
from backstep.state import StateStore
from backstep.typed import item_to_jsonable

LOG = logging.getLogger("backstep.experiment")


@dataclass
class CaseRun:
    case: Case
    observation: Observation
    result: CaseResult
    invocations: list[dict[str, Any]] = field(default_factory=list)
    states: dict[str, Any] = field(default_factory=dict)  # JSON-safe states for the report
    duration_s: float = 0.0
    cleanup: dict[str, Any] = field(default_factory=dict)


def _state_json(state: Optional[State]) -> Any:
    if state is None:
        return None
    return {key: (None if item is None else item_to_jsonable(item)) for key, item in state.items()}


def _align(state: State, keys: tuple[str, ...]) -> State:
    return {key: state.get(key) for key in keys}


class Experiment:
    def __init__(
        self,
        settings: Settings,
        store: StateStore,
        invoker: Invoker,
        old_version: str,
        new_version: str,
        sleep: Callable[[float], None] = time.sleep,
        guard: Callable[[], None] = lambda: None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._invoker = invoker
        self._old = old_version
        self._new = new_version
        self._sleep = sleep
        self._guard = guard  # called before every step; raises LockLostError if we no longer own the table

    def run(self, case: Case) -> CaseRun:
        started = time.monotonic()
        keys = case.keys
        obs = Observation(case_id=case.id, footprint=keys, initial={key: item for key, item in case.seeds.items()})
        invocations: list[dict[str, Any]] = []

        def call(step: str, version: str, event: dict[str, Any]) -> InvokeResult:
            self._guard()
            result = self._invoker.invoke(version, event)
            entry = result.to_dict()
            entry["step"] = step
            invocations.append(entry)
            return result

        try:
            footprint = self._collect(case, obs, call)
        except ResetError as exc:
            obs.reset_error = str(exc)
        except InfraError as exc:
            obs.infra_error = str(exc)
            self._quarantine(case)
        else:
            obs.footprint = footprint

        result = evaluate_case(obs, case.declarations)

        # Confirm any finding by repeating the old version's run on the new version's data.
        if result.needs_confirmation() and obs.rollback is not None and obs.new_state is not None:
            try:
                self._guard()
                self._store.reset(obs.new_state)
                repeat = call("rollback_confirm", self._old, case.old_event)
                if repeat.ok:
                    obs.rollback_confirm = _align(self._store.capture(obs.footprint), obs.footprint)
                else:
                    obs.rollback_error = repeat.error_message or "function error"
                    obs.rollback_error_confirmed = False
            except ResetError as exc:
                obs.reset_error = str(exc)
            except InfraError as exc:
                obs.infra_error = str(exc)
                self._quarantine(case)
            result = evaluate_case(obs, case.declarations)

        cleanup = self._cleanup(case)
        if not cleanup["ok"] and result.verdict is Verdict.PRESERVED:
            # a dirty table is never a pass
            result = dataclasses.replace(
                result, verdict=Verdict.INCONCLUSIVE, cause="CLEANUP_FAILED",
                notes=[*result.notes, "The scratch table could not be verified empty after this case."],
            )
        states = {
            "I": _state_json(obs.initial),
            "baselines": [_state_json(state) for state in obs.baselines],
            "W": _state_json(obs.new_state),
            "R": _state_json(obs.rollback),
            "R_confirm": _state_json(obs.rollback_confirm),
        }
        return CaseRun(case, obs, result, invocations, states, time.monotonic() - started, cleanup)

    # ---- steps

    def _collect(self, case: Case, obs: Observation, call: Callable[[str, str, dict[str, Any]], InvokeResult]) -> tuple[str, ...]:
        keys = case.keys
        initial = obs.initial
        extra: list[str] = []

        def capture() -> State:
            state = self._store.capture(keys)
            for key in state:
                if key not in keys and key not in extra:
                    extra.append(key)
            return state

        # B and B': the old version on the seed, repeated
        for run in range(self._settings.baseline_runs):
            self._guard()
            self._store.reset(initial)
            outcome = call(f"baseline_{run + 1}", self._old, case.old_event)
            if not outcome.ok:
                obs.baseline_error = outcome.error_message or "function error"
                return keys
            obs.baselines.append(capture())

        # W: the new version on the seed
        self._guard()
        self._store.reset(initial)
        outcome = call("new_write", self._new, case.new_event)
        if not outcome.ok:
            obs.new_error = outcome.error_message or "function error"
            return keys
        new_state = capture()

        # R: the old version on W
        self._guard()
        self._store.reset(new_state)
        outcome = call("rollback", self._old, case.old_event)
        if not outcome.ok:
            obs.rollback_error = outcome.error_message or "function error"
            # confirm the crash with one repeat from the same state
            self._guard()
            self._store.reset(new_state)
            repeat = call("rollback_repeat", self._old, case.old_event)
            obs.rollback_error_confirmed = not repeat.ok
            full = (*keys, *extra)
            obs.new_state = _align(new_state, full)
            obs.baselines = [_align(state, full) for state in obs.baselines]
            return full
        rollback_state = capture()

        full = (*keys, *extra)
        obs.baselines = [_align(state, full) for state in obs.baselines]
        obs.new_state = _align(new_state, full)
        obs.rollback = _align(rollback_state, full)
        obs.initial = {key: initial.get(key) for key in full}
        return full

    def _quarantine(self, case: Case) -> None:
        """After an unknown outcome the function may still be running: wait it out, then reset."""
        wait = self._settings.invoke_timeout_seconds + self._settings.quarantine_margin_seconds
        LOG.warning("quarantine for %ss after an unknown invocation outcome (case %s)", wait, case.id)
        self._sleep(wait)

    def _cleanup(self, case: Case) -> dict[str, Any]:
        """Empty the case's keys and prove the whole table is empty (apart from the lease item)."""
        try:
            self._guard()
            self._store.reset({key: None for key in case.keys})
            leftovers = self._store.leftovers()
        except (ResetError, InfraError) as exc:
            LOG.warning("cleanup of case %s failed: %s", case.id, exc)
            return {"ok": False, "verified_empty": False, "leftovers": [], "error": str(exc)}
        if leftovers:
            LOG.warning("cleanup of case %s left %d item(s)", case.id, len(leftovers))
        return {"ok": not leftovers, "verified_empty": not leftovers, "leftovers": leftovers[:20], "error": None if not leftovers else f"{len(leftovers)} item(s) remain"}
