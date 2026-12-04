"""Serialized, observable browser actions with a separate readiness/reaction/outcome loop."""
from __future__ import annotations

import asyncio
import math
import re
import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Awaitable, Callable, Literal

from playwright.async_api import Error as BrowserError, TimeoutError as BrowserTimeout

from core.timing import AccessConfig, ActionKind, TimingContext, TimingPolicy

Guard = Callable[[], bool]
Probe = Callable[[], Awaitable["Outcome"]]
Emit = Callable[[dict], None]


class Outcome(StrEnum):
    WAIT = "wait"
    SUCCESS = "success"
    FAILURE = "failure"
    UNKNOWN = "unknown"
    REPLAN = "replan"


class ActionStopped(Exception):
    """The current plan is no longer valid; it must be recomputed, never replayed."""


class TargetReplaced(ActionStopped):
    """A UI refresh removed the pinned node before submitting an action."""


def _click_failure_phase(exc: BrowserError) -> str:
    """Classify a click error without keeping page text from its call log.

    Playwright logs 'performing click action' before issuing pointer input.
    Both detachment and timeout can happen before input or after it. Only a
    complete, recognized preflight trace proves that no input was attempted.
    Missing/unrecognized traces remain ambiguous, including on future versions.
    """
    message, separator, trace = str(exc).partition("\nCall log:\n")
    if not separator:
        return "unknown"
    stages = [re.sub(r"^\d+ × ", "", line.lstrip(" -"))
              for line in trace.splitlines() if line.strip()]
    if any(line in ("performing click action", "click action done") for line in stages):
        return "input_started"
    if (message != "ElementHandle.click: Element is not attached to the DOM"
            and not (isinstance(exc, BrowserTimeout)
                     and re.fullmatch(r"ElementHandle\.click: Timeout \d+(?:\.\d+)?ms exceeded\.", message))):
        return "unknown"
    attempts = ("attempting click action", "retrying click action")
    preflight = (*attempts, "waiting for element to be visible, enabled and stable",
                 "waiting for element to be visible and stable",
                 "element is visible, enabled and stable", "element is visible and stable",
                 "element is not visible", "element is not enabled", "element is not stable",
                 "element is inert", "element is outside of the viewport",
                 "scrolling into view if needed", "done scrolling")
    before_input = (any(line in attempts for line in stages)
                    and all(line in preflight or re.fullmatch(r"waiting \d+ms", line)
                            or (line.startswith("<") and line.endswith(" intercepts pointer events"))
                            for line in stages))
    return "pre_input" if before_input else "unknown"


@dataclass
class InputStep:
    selector: str
    kind: ActionKind = ActionKind.NEW_TARGET
    method: Literal["click", "press", "text"] = "click"
    value: str = ""
    # Optional UI state already achieved (e.g. the chosen ball is selected).
    skip: Callable[[], Awaitable[bool]] | None = None
    ensure: Callable[[], Awaitable[bool]] | None = None
    # Menu navigation/selection is reversible; only the final action submits.
    commits: bool = True
    # Opt in only for controls with stable semantic identity and a fresh ensure
    # guard (e.g. the same NPC item/quantity). Never for a reused corpse slot.
    refreshable: bool = False
    # Dismissing a blocking menu remains safe if the selected corpse expires or
    # combat locks again. The session/pause/visibility guard still applies.
    requires_plan: bool = True
    # Observed server-bound submissions veto any claim that input did not occur.
    submission_observed: Guard = lambda: False
    # Short-lived targets must be replanned instead of waited/retried in place.
    transient: bool = False

    def __post_init__(self):
        if self.commits and not self.requires_plan:
            raise ValueError("submitting input must validate the current plan")


@dataclass
class ActionPlan:
    name: str
    key: str
    steps: list[InputStep]
    outcome: Probe
    valid: Guard = lambda: True
    # Observe-only recovery, explicitly supplied by each action. Never replay
    # an input here; consumed items still require their original confirmation.
    reconcile: Probe | None = None
    # Only reversible UI dismissal, never a retry of the requested action.
    cleanup: list[InputStep] = field(default_factory=list)
    min_interval_s: float = 0.0

    def __post_init__(self):
        if any(step.commits for step in self.cleanup):
            raise ValueError("cleanup cannot submit a game action")
        if not math.isfinite(self.min_interval_s) or not 0 <= self.min_interval_s <= 60:
            raise ValueError("invalid minimum input interval")


@dataclass(frozen=True)
class ActionResult:
    ok: bool
    status: str
    submitted: bool = False


class BrowserInput:
    """Only this helper operates mouse/keyboard. Evaluations only observe the DOM."""
    def __init__(self, page, config: AccessConfig, timing: TimingPolicy, emit: Emit,
                 sleep=asyncio.sleep, clock=time.monotonic):
        self.page, self.config, self.timing = page, config, timing
        self.emit, self.sleep, self.clock = emit, sleep, clock
        self.position: tuple[float, float] | None = None
        self.dispatched = False
        self.failure_phase: str | None = None
        self.input_phase: str | None = None

    async def check(self, valid: Guard) -> None:
        if not valid() or self.page.is_closed():
            raise ActionStopped("state changed or actions paused")
        if self.config.hidden_tab == "pause":
            visible = await self.page.evaluate("() => document.visibilityState === 'visible'")
            if not visible:
                raise ActionStopped("tab hidden")

    async def move(self, x: float, y: float, duration_ms: float, valid: Guard) -> None:
        origin = self.position or (x, y)
        steps = max(1, min(120, math.ceil(duration_ms / 16)))
        for i in range(1, steps + 1):
            await self.check(valid)
            f = i / steps
            await self.page.mouse.move(origin[0] + (x - origin[0]) * f,
                                       origin[1] + (y - origin[1]) * f)
            if duration_ms:
                await self.sleep(duration_ms / steps / 1000)
        self.position = (x, y)

    async def perform(self, step: InputStep, valid: Guard, context: TimingContext, before_input=None) -> bool:
        self.failure_phase = None
        self.input_phase = "precheck"
        await self.check(valid)
        if step.skip and await step.skip():
            return False
        if before_input is not None:
            await before_input()
            await self.check(valid)
        target = self.page.locator(step.selector)
        # An ElementHandle deliberately pins this exact node: a replacement with the
        # same slot/selector during reaction must not receive the old decision.
        ready_timeout = min(1000, self.config.ready_timeout_ms) if step.transient else self.config.ready_timeout_ms
        self.input_phase = "locate"
        if step.transient:
            handles = await target.element_handles()
            if len(handles) != 1:
                for candidate in handles:
                    await candidate.dispose()
                raise TargetReplaced("transient target missing or ambiguous")
            handle = handles[0]
        else:
            handle = await target.element_handle(timeout=ready_timeout)
        if handle is None:
            raise ActionStopped("target missing")
        try:
            self.input_phase = "readiness"
            await handle.click(trial=True, timeout=ready_timeout)
            await self.check(valid)
            ready_at = self.clock()
            delay = self.timing.delay_ms(step.kind, context)
            self.emit({"event": "ready", "action_type": step.kind.value, "delay_ms": delay})
            self.input_phase = "reaction"
            await self.sleep(delay / 1000)
            await self.check(valid)
            if not await handle.evaluate("el => el.isConnected"):
                raise TargetReplaced("target replaced during reaction")
            # A transient card gets one readiness wait, then the real native
            # click rechecks actionability. Repeated trial clicks cost frames
            # while the game is rebuilding these short-lived nodes.
            if not step.transient:
                await handle.click(trial=True, timeout=ready_timeout)
            self.input_phase = "pointer"
            box = await handle.bounding_box()
            if not box:
                raise TargetReplaced("target no longer visible")
            center = (box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            distance = math.dist(self.position, center) if self.position else 0
            sample = self.timing.pointer(distance)
            point = {"x": box["width"] * sample.x, "y": box["height"] * sample.y}
            await self.move(box["x"] + point["x"], box["y"] + point["y"], sample.movement_ms, valid)
            if not step.transient:
                await handle.click(trial=True, position=point, timeout=ready_timeout)
            self.input_phase = "validity"
            await self.check(valid)
            if step.ensure and not await step.ensure():
                raise ActionStopped("control value changed during reaction")
            if not await handle.evaluate("el => el.isConnected"):
                raise TargetReplaced("target replaced before input")
            # From this point a timeout/cancellation may have occurred after input.
            # The controller will stop instead of blindly duplicating it.
            previously_dispatched = self.dispatched
            self.input_phase = "native_input"
            self.dispatched = self.dispatched or step.commits
            self.emit({"event": "dispatch", "action_type": step.kind.value,
                       "reaction_ms": (self.clock() - ready_at) * 1000})
            if step.method == "click":
                try:
                    await handle.click(position=point, delay=sample.hold_ms,
                                       timeout=self.config.ready_timeout_ms)
                except BaseException as exc:
                    if isinstance(exc, BrowserError):
                        self.failure_phase = _click_failure_phase(exc)
                        if step.submission_observed():
                            self.failure_phase = "submission_observed"
                    if self.failure_phase == "pre_input":
                        # The final click repeats actionability checks. A corpse
                        # can disappear there after our last validity check,
                        # before any pointer input. Do not invent a submission
                        # or release a mouse button we never pressed.
                        self.dispatched = previously_dispatched
                        if isinstance(exc, BrowserTimeout):
                            raise ActionStopped("target blocked before click input; replan") from exc
                        raise TargetReplaced("target detached before click input") from exc
                    await self.page.mouse.up()
                    raise
            elif step.method == "press":
                try:
                    await handle.press(step.value, delay=sample.hold_ms,
                                       timeout=self.config.ready_timeout_ms)
                except BaseException:
                    await self.page.keyboard.up(step.value)
                    raise
            else:
                await handle.click(position=point, timeout=self.config.ready_timeout_ms)
                await self.check(valid)
                await handle.press("ControlOrMeta+A", timeout=self.config.ready_timeout_ms)
                if step.value:
                    await self.page.keyboard.type(step.value)
                else:
                    await handle.press("Backspace", timeout=self.config.ready_timeout_ms)
        finally:
            await handle.dispose()
        return True


class InteractionController:
    def __init__(self, page, config: AccessConfig, *, emit: Emit = lambda row: None,
                 before_input=None, sleep=asyncio.sleep, clock=time.monotonic):
        self.config, self.emit, self.sleep, self.clock = config, emit, sleep, clock
        self.timing = TimingPolicy(config.timing)
        self.input = BrowserInput(page, config, self.timing, emit, sleep, clock)
        self._lock = asyncio.Lock()
        self.pending: str | None = None
        self.pending_started_at: float | None = None
        self.current_step: str | None = None
        self.last_failure: dict | None = None
        self.halted: str | None = None
        self._halted_plan: ActionPlan | None = None
        self._last_key: str | None = None
        self._burst = 0
        self.before_input = before_input
        self._last_submission: dict[str, float] = {}

    async def _before_step(self, plan: ActionPlan, step: InputStep) -> None:
        if self.before_input is not None:
            await self.before_input()
        previous = self._last_submission.get(plan.name)
        if step.commits and previous is not None and plan.min_interval_s:
            wait = previous + plan.min_interval_s - self.clock()
            if wait > 0:
                await self.sleep(wait)
        # BrowserInput rechecks pause, visibility and the target after this wait.

    @property
    def halted_action(self) -> str | None:
        return self._halted_plan.name if self._halted_plan else None

    @property
    def can_reconcile(self) -> bool:
        return bool(self._halted_plan and self._halted_plan.reconcile)

    def _halt(self, plan: ActionPlan, reason: str) -> None:
        self._halted_plan = plan
        self.halted = f"{plan.name}: {reason}"

    def _record_failure(self, plan: ActionPlan, exc: Exception, stage: str) -> None:
        # Code-owned selector and exception class only; no page text/traffic.
        self.last_failure = {"at": time.time(), "action": plan.name, "stage": stage,
                             "selector": self.current_step, "reason": type(exc).__name__,
                             "submitted": self.input.dispatched,
                             "input_phase": self.input.input_phase,
                             "click_phase": self.input.failure_phase}
        self.emit({"event": "stopped", **self.last_failure})

    async def _cleanup(self, plan: ActionPlan, active: Guard) -> None:
        for step in plan.cleanup:
            if not active() or self.input.page.is_closed():
                break
            self.current_step = step.selector
            try:
                # One bounded attempt. Never bypass a pause or replay a purchase/
                # throw, even if the original navigation has an unknown outcome.
                await self.input.perform(step, active, TimingContext(), self.before_input)
            except (ActionStopped, BrowserError) as exc:
                if active():
                    self._record_failure(plan, exc, "cleanup")
                break

    async def _reconcile(self, plan: ActionPlan, active: Guard) -> Outcome:
        if plan.reconcile is None:
            return Outcome.UNKNOWN
        try:
            async with asyncio.timeout(self.config.ready_timeout_ms / 1000):
                await self.input.check(active)
                result = await plan.reconcile()
                await self.input.check(active)
                if result in (Outcome.SUCCESS, Outcome.FAILURE, Outcome.REPLAN):
                    return result
        except (TimeoutError, ActionStopped, BrowserError):
            pass
        return Outcome.UNKNOWN

    async def recover(self, active: Guard = lambda: True) -> Outcome | None:
        """Reconcile a confirmed late result without sending another input."""
        async with self._lock:
            if not self.halted or not self.can_reconcile:
                return None
            plan = self._halted_plan
            outcome = await self._reconcile(plan, active)
            if outcome == Outcome.UNKNOWN:
                return None
            self.halted = None
            self._halted_plan = None
            self.emit({"event": "outcome", "action": plan.name, "outcome": outcome.value})
            return outcome

    async def execute(self, plan: ActionPlan, active: Guard = lambda: True) -> ActionResult:
        async with self._lock:
            if self.halted:
                return ActionResult(False, self.halted)
            self.pending = plan.name
            self.pending_started_at = time.time()
            self.input.dispatched = False
            cancelled = False
            try:
                for step in plan.steps:
                    self.current_step = step.selector
                    for attempt in range(self.config.max_ready_attempts):
                        try:
                            performed = await self.input.perform(step,
                                lambda: active() and (not step.requires_plan or plan.valid()),
                                TimingContext(plan.key == self._last_key, attempt, self._burst),
                                lambda: self._before_step(plan, step))
                            if performed and step.commits:
                                # The click/key has finished, so this timestamp
                                # is never earlier than its actual submission.
                                self._last_submission[plan.name] = self.clock()
                            if performed and self.config.timing.burst_size and self._burst >= self.config.timing.burst_size:
                                self._burst = 0
                            break
                        except (BrowserError, TargetReplaced) as exc:
                            # The live market rebuilds its controls when loot or stock
                            # changes. Reacquire reversible preparation or an explicitly
                            # guarded stable control, and only before any submission.
                            retryable = isinstance(exc, BrowserTimeout) or (
                                (not step.commits or step.refreshable) and (isinstance(exc, TargetReplaced)
                                    or "not attached to the DOM" in str(exc)))
                            if step.transient or not retryable or self.input.dispatched or attempt + 1 >= self.config.max_ready_attempts:
                                raise
                            await self.sleep(self.timing.delay_ms(ActionKind.RECOVERY,
                                TimingContext(failures=attempt)) / 1000)
                self.current_step = None
                deadline = self.clock() + self.config.outcome_timeout_ms / 1000
                while True:
                    await self.input.check(active)
                    try:
                        async with asyncio.timeout(max(0.001, deadline - self.clock())):
                            outcome = await plan.outcome()
                    except TimeoutError:
                        outcome = Outcome.UNKNOWN
                    if outcome != Outcome.WAIT:
                        break
                    if self.clock() >= deadline:
                        outcome = Outcome.UNKNOWN
                        break
                    await self.sleep(0.05)
                if outcome == Outcome.UNKNOWN:
                    outcome = await self._reconcile(plan, active)
                self.emit({"event": "outcome", "action": plan.name, "outcome": outcome.value})
                if outcome == Outcome.UNKNOWN:
                    self._halt(plan, "outcome unknown; inspect the game and reopen the account")
                if outcome == Outcome.SUCCESS:
                    await self.sleep(self.timing.delay_ms(ActionKind.RESULT) / 1000)
                    self._last_key = plan.key
                    self._burst += 1
                    if self.config.timing.burst_size and self._burst > self.config.timing.burst_size:
                        self._burst = 1
                return ActionResult(outcome == Outcome.SUCCESS, outcome.value, self.input.dispatched)
            except asyncio.CancelledError:
                cancelled = True
                if self.input.dispatched:
                    self._halt(plan, "cancelled after input; inspect before reopening")
                raise
            except (ActionStopped, BrowserError) as exc:
                reason = str(exc).splitlines()[0]
                if self.input.dispatched:
                    self._halt(plan, "interrupted after input; inspect the game and reopen the account")
                self._record_failure(plan, exc, "input" if self.current_step else "outcome")
                return ActionResult(False, self.halted or reason, self.input.dispatched)
            finally:
                try:
                    if not cancelled:
                        await self._cleanup(plan, active)
                finally:
                    self.current_step = None
                    self.pending = None
                    self.pending_started_at = None
