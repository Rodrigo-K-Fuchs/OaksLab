"""Timing, recordings and regression cases introduced by delayed browser input."""
import asyncio
import json
import math

import pytest

from core.behavior import BehaviorRecorder, calibrate, compare, ks_distance, read_rows, scores
from core.config import InstanceConfig
from core.timing import AccessConfig, ActionKind, TimingConfig, TimingContext, TimingPolicy
from browser.pokeidle import PokeIdleUI
from core.state import GameState
from tests import test_phase4 as p4
from tests import test_fixes as fx
from tests.test_fixes import make_instance


def test_menu_cleanup_cannot_opt_out_of_submission_guards():
    from browser.interaction import ActionPlan, InputStep, Outcome
    with pytest.raises(ValueError, match="validate the current plan"):
        InputStep("#buy", requires_plan=False)
    async def outcome():
        return Outcome.SUCCESS
    with pytest.raises(ValueError, match="cleanup cannot submit"):
        ActionPlan("buy", "1", [], outcome, cleanup=[InputStep("#buy")])


def test_capture_failure_updates_status_without_counting_an_unsent_ball():
    engine, host, clock, task = p4.setup()
    async def failed(_msg):
        return False
    host.send = failed
    engine.on_battle_events([p4.spawn(1, 46, "Paras"), p4.death(1, "Paras")])
    p4.tick(engine, clock)
    assert "arremesso não concluído" in task.status
    assert task.throws == 0 and task.corpses[1].attempts == 0 and task.unanswered == 0


def test_old_configs_keep_the_protocol_baseline():
    cfg = InstanceConfig(id="c", name="C")
    assert cfg.access.mode == "protocol" and not cfg.access.record_behavior
    assert cfg.access.hidden_tab == "pause"


def test_halted_access_stops_task_retries_and_exposes_the_real_reason():
    from ui.economy import economy_text
    engine, host, clock, task = p4.setup()
    reason = "hunt.select: outcome unknown"
    host.action_block_reason = lambda: reason
    engine.on_battle_events([p4.spawn(1, 46, "Paras"), p4.death(1, "Paras")])
    p4.tick(engine, clock)
    p4.tick(engine, clock)
    assert not p4.throws(host)
    assert reason in next(row for row in engine.statuses() if row["key"] == "capture")["status"]
    text = economy_text({"access": {"halted": reason, "halted_action": "hunt.select", "recoverable": True}})
    assert "AÇÕES BLOQUEADAS" in text and "hunt.select" in text
    async def recover():
        nonlocal reason
        reason = None
    host.recover_access = recover
    p4.tick(engine, clock)
    assert p4.throws(host) == [(4, 1)]


def test_ui_observer_ignores_malformed_battle_payloads():
    ui = PokeIdleUI(None, GameState)
    ui.expected = {"t": "ball.throw", "ballId": 1, "slot": 1}
    ui.sent = True
    for events in (None, 5, "not events", [None, 5]):
        ui.observe("in", json.dumps({"t": "batalha", "ev": events}))
    assert ui.events == [] and ui.generations == {}


def test_timing_uses_distinct_profiles_repetition_and_bounded_recovery():
    config = TimingConfig(samples={kind: [i * 100] for i, kind in enumerate(ActionKind, 1)})
    policy = TimingPolicy(config)
    assert policy.delay_ms(ActionKind.NEW_TARGET) == 100
    assert policy.delay_ms(ActionKind.NEW_TARGET, TimingContext(repeated=True)) == 200
    assert policy.delay_ms(ActionKind.MENU) == 400
    assert policy.delay_ms(ActionKind.RECOVERY, TimingContext(failures=100000)) == 30000
    assert TimingPolicy(TimingConfig(model="none")).delay_ms(ActionKind.MENU) == 0


def test_seed_replays_samples_and_uniform_is_an_explicit_baseline():
    a = TimingPolicy(TimingConfig(model="uniform", seed=5))
    b = TimingPolicy(TimingConfig(model="uniform", seed=5))
    x = [a.delay_ms(ActionKind.MENU) for _ in range(10)]
    assert x == [b.delay_ms(ActionKind.MENU) for _ in range(10)]
    assert all(100 <= value <= 500 for value in x)


@pytest.mark.parametrize("value", [-1, math.inf, math.nan, 30001])
def test_bad_timing_samples_cannot_create_unbounded_sleeps(value):
    config = TimingConfig().model_dump()
    config["samples"][ActionKind.NEW_TARGET] = [value]
    with pytest.raises(ValueError):
        TimingConfig.model_validate(config)


def test_partial_profiles_are_rejected():
    with pytest.raises(ValueError):
        TimingConfig(samples={ActionKind.NEW_TARGET: [1]})


def test_recordings_allow_only_measurements_and_separate_browser_metadata(tmp_path):
    recorder = BehaviorRecorder(tmp_path)
    recorder.record("behavior", {"event": "sample", "action_type": "new_target", "visible": True,
        "reaction_ms": 350, "password": "secret", "text": "chat", "key": "a", "x": math.nan}, "manual")
    recorder.record("metadata", {"webdriver": True, "visibility": "visible", "url": "secret", "width": 800}, "manual")
    recorder.close()
    data = recorder.path.read_text(encoding="utf-8")
    assert all(word not in data for word in ("password", "secret", "chat", '"key"', "NaN", "webdriver"))
    assert read_rows(recorder.metadata_path)[0]["webdriver"] is True
    assert read_rows(recorder.path)[0]["reaction_ms"] == 350


def test_calibration_uses_visible_manual_observations_and_reports_missing_profiles():
    rows = [dict(event="sample", visible=True, action_type="new_target", reaction_ms=123, mode="manual"),
            dict(event="sample", visible=True, action_type="new_target", reaction_ms=999, mode="browser"),
            dict(event="sample", visible=False, action_type="new_target", reaction_ms=888, mode="manual")]
    config, missing = calibrate(rows)
    assert config.samples[ActionKind.NEW_TARGET] == [123]
    assert "menu" in missing
    with pytest.raises(ValueError):
        calibrate(rows[1:])


def test_comparison_keeps_action_types_and_missing_data_separate():
    sample = dict(event="sample", visible=True, action_type="new_target", reaction_ms=100)
    report = compare([{**sample, "mode": "manual"}], [{**sample, "mode": "browser", "reaction_ms": 500}])
    assert report["new_target"]["reaction_ms"]["ks"] == 1
    assert report["menu"]["reaction_ms"]["ks"] is None
    assert ks_distance([1, 1, 2], [1, 1, 2]) == 0


def test_detector_false_positives_are_scored_separately_by_feature_set():
    report = scores([
        dict(features="behavior", label="manual", flagged=False),
        dict(features="behavior", label="manual", flagged=True),
        dict(features="behavior", label="bot", flagged=True),
        dict(features="behavior+metadata", label="manual", flagged=True),
    ])
    assert report["behavior"]["false_positive_rate"] == 0.5
    assert report["behavior+metadata"]["false_positive_rate"] == 1


def test_timed_capture_waits_for_the_current_result_before_another_body():
    engine, host, clock, task = p4.setup()
    host.cfg.access.mode = "timed_protocol"
    engine.on_battle_events([p4.spawn(1, 46, "Paras"), p4.death(1, "Paras"),
                             p4.spawn(2, 46, "Paras"), p4.death(2, "Paras")])
    p4.tick(engine, clock)
    p4.tick(engine, clock, dt=1)
    assert p4.throws(host) == [(4, 1)]
    engine.on_battle_events([{"k": "bola", "slot": 1, "sucesso": False}])
    p4.tick(engine, clock)
    assert p4.throws(host) == [(4, 1), (4, 2)]


def test_immediate_purchase_response_is_delivered_after_pending_order_is_registered():
    engine, host, clock, task = fx.stock_engine()
    original = host.send
    async def send(msg):
        ok = await original(msg)
        clock.t += 10
        engine.on_battle_events([{"k": "compra", "nome": "Small Potion", "qtd": msg["qty"], "gasto": 777}])
        return ok
    host.send = send
    asyncio.run(engine.tick())
    assert task._pending is None
    assert task.spend_log[-1][1] == 777


def test_corpses_do_not_get_a_new_lifetime_when_delivered_after_a_long_action():
    engine, host, clock, task = p4.setup()
    engine._sending = True
    engine.on_battle_events([p4.spawn(1, 46, "Paras"), p4.death(1, "Paras")])
    clock.t += 40
    engine._sending = False
    for name, args in engine._deferred:
        getattr(engine, name)(*args)
    engine._deferred.clear()
    p4.tick(engine, clock)
    assert not p4.throws(host) and not task.corpses


def test_instance_rechecks_pause_after_rate_limit_wait(make_instance):
    async def scenario():
        instance = make_instance()
        await instance.start(None)
        session = fx.FakeSession.made[0]
        session.on_frame("in", fx.welcome_frame())
        sent = []
        async def send(msg):
            sent.append(msg)
            return {"ok": True}
        async def acquire():
            instance.cfg.actions_enabled = False
        session.send = send
        instance.limiter.acquire = acquire
        assert not await instance.send({"t": "passe.resgatar"})
        assert sent == []
        await instance.stop()
    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["unchanged", "hunt_changed", "target_replaced"])
def test_protocol_capture_rechecks_target_after_session_queue(make_instance, tmp_path, change):
    from dataclasses import replace
    from browser.session import BrowserSession
    from core.instance import Status

    async def scenario():
        instance = make_instance()
        instance.cfg.capture.enabled = True
        instance.cfg.capture.targets = "all"
        instance.cfg.capture.ball_ids = [1]
        instance.state = p4.make_state()
        instance.status = Status.ONLINE
        sent = []

        class Page:
            async def evaluate(self, _expression, message):
                sent.append(message)
                return {"ok": True}

        class QueuedInput:
            def __init__(self):
                self.entered = asyncio.Event()
                self.release = asyncio.Event()

            async def __aenter__(self):
                self.entered.set()
                await self.release.wait()

            async def __aexit__(self, *_exc):
                pass

        session = BrowserSession(tmp_path, "https://game.invalid/app", "chrome",
            lambda *_args: None, lambda *_args: None,
            access=instance.cfg.access, state=lambda: instance.state,
            can_act=lambda: instance.is_online() and instance.cfg.actions_enabled)
        session.page = Page()
        session._send_lock = queue = QueuedInput()
        instance.session = session
        instance.engine.on_battle_events([p4.spawn(1, 46, "Paras"), p4.death(1, "Paras")])
        capture = next(task for task in instance.engine.tasks if task.key == "capture")
        message = {"t": "ball.throw", "ballId": 1, "slot": 1}
        pending = asyncio.create_task(instance.send(message))
        await asyncio.wait_for(queue.entered.wait(), timeout=1)
        if change == "hunt_changed":
            instance.state.eu["huntSlug"] = "shellder"
        elif change == "target_replaced":
            capture.corpses[1] = replace(capture.corpses[1])
        queue.release.set()
        assert await asyncio.wait_for(pending, timeout=1) is (change == "unchanged")
        assert sent == ([message] if change == "unchanged" else [])

    asyncio.run(scenario())
