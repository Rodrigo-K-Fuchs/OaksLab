"""Stale browser targets must not monopolize the capture queue."""
import asyncio

import pytest

from core.config import CaptureConfig
from tests.test_phase4 import setup, spawn, death, throws


def queue():
    engine, host, clock, task = setup(CaptureConfig(enabled=True, targets="all", ball_ids=[4]))
    host.cfg.access.mode = "browser"
    engine.on_battle_events([e for slot in (1, 2) for e in (spawn(slot, 46, "Paras"), death(slot, "Paras"))])
    return engine, host, clock, task


def test_visible_target_preferred_over_missing_oldest():
    engine, host, clock, task = queue()
    async def view():
        return [2, 999]  # a card without a known death is never authorized
    host.capture_visible_slots = view
    asyncio.run(engine.tick())
    assert throws(host) == [(4, 2)]
    assert 1 in task.corpses  # rendering can lag; absence alone is not expiry


def test_nearly_expired_visible_target_yields_to_viable_target():
    engine, host, clock, task = queue()
    task.corpses[1].expires = clock.t + 1
    async def view():
        return [1, 2]
    host.capture_visible_slots = view
    asyncio.run(engine.tick())
    assert throws(host) == [(4, 2)]
    assert task.eligible_candidates == 1


@pytest.mark.parametrize("unavailable", [None, []])
def test_missing_view_never_falls_back_to_internal_events(unavailable):
    engine, host, clock, task = queue()
    async def view():
        return unavailable
    host.capture_visible_slots = view
    asyncio.run(engine.tick())
    assert throws(host) == [] and task.throws == 0


def test_probe_delay_updates_deadline_before_selecting():
    engine, host, clock, task = queue()
    task.corpses[1].expires = clock.t + 12
    async def view():
        clock.t += 10
        return [1, 2]
    host.capture_visible_slots = view
    asyncio.run(engine.tick())
    assert throws(host) == [(4, 2)]


def test_failed_target_yields_to_peer_and_can_be_reconsidered_later():
    engine, host, clock, task = queue()
    async def view():
        return [1, 2]
    host.capture_visible_slots = view
    async def send(msg):
        host.sent.append(msg)
        if msg["slot"] == 1:
            return False
        engine.on_battle_events([{"k": "bola", "slot": 2}])
        return True
    host.send = send
    async def scenario():
        await engine.tick()
        clock.t += 0.1
        await engine.tick()
        clock.t += 2.1
        await engine.tick()
    asyncio.run(scenario())
    assert throws(host) == [(4, 1), (4, 2), (4, 1)]
    assert task.selection_replans == 2 and task.throws == 1


def test_successful_duration_adjusts_budget_but_failed_waits_do_not():
    engine, host, clock, task = queue()
    async def view():
        return [1, 2]
    host.capture_visible_slots = view
    async def send(msg):
        clock.t += 5 if msg["slot"] == 1 else 8
        if msg["slot"] == 1:
            engine.on_battle_events([{"k": "bola", "slot": 1}])
            return True
        return False
    host.send = send
    async def scenario():
        await engine.tick()
        assert task.input_seconds == pytest.approx(3.4)
        await engine.tick()
        assert task.input_seconds == pytest.approx(3.4)
    asyncio.run(scenario())


def test_protocol_baseline_does_not_depend_on_visible_cards():
    engine, host, clock, task = queue()
    host.cfg.access.mode = "protocol"
    async def view():
        raise AssertionError("protocol must not query the browser")
    host.capture_visible_slots = view
    asyncio.run(engine.tick())
    assert throws(host) == [(4, 1)]
