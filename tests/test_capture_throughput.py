"""Capture scheduling must drain confirmed targets without a fixed tick penalty."""
import asyncio
import time

import pytest

from bot.capture import CaptureTask, CORPSE_S
from bot.engine import BotEngine
from bot.tasks import Task
from core.config import InstanceConfig, CaptureConfig
from tests.test_phase4 import Host, make_state, spawn, death


def setup(*, send_delay=0, reply=True):
    cfg = InstanceConfig(id="test", name="Test", capture=CaptureConfig(enabled=True, targets="all", ball_ids=[1]))
    cfg.access.mode = "browser"
    host = Host(make_state(), cfg)
    capture = CaptureTask()
    class Maintenance(Task):
        key = "stock"
        calls = 0
        async def run(self, ctx):
            self.calls += 1
    maintenance = Maintenance()
    engine = BotEngine(host, tasks=[capture, maintenance])
    completed = asyncio.Event()
    async def send(msg):
        host.sent.append(msg)
        await asyncio.sleep(send_delay)
        if reply:
            engine.on_battle_events([{"k": "bola", "slot": msg["slot"], "sucesso": False}])
        completed.set()
        return True
    host.send = send
    return engine, host, capture, maintenance, completed


async def stop(runner):
    runner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await runner


def test_new_death_wakes_capture_without_waiting_for_regular_tick():
    async def scenario():
        engine, host, task, maintenance, completed = setup()
        runner = asyncio.create_task(engine.run())
        try:
            await asyncio.sleep(0)
            engine.on_battle_events([spawn(1, 46, "Paras"), death(1, "Paras")])
            await asyncio.wait_for(completed.wait(), timeout=0.5)
            assert len(host.sent) == 1 and maintenance.calls == 0
        finally:
            await stop(runner)
    asyncio.run(scenario())


def test_confirmed_backlog_drains_without_three_seconds_between_targets():
    async def scenario():
        engine, host, task, maintenance, completed = setup(send_delay=0.01)
        engine.on_battle_events([event for slot in range(1, 5) for event in (spawn(slot, 46, "Paras"), death(slot, "Paras"))])
        runner = asyncio.create_task(engine.run())
        try:
            deadline = time.monotonic() + 0.6
            while task.throws < 4 and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert task.throws == 4 and len(host.sent) == 4
            assert len({msg["slot"] for msg in host.sent}) == 4
            assert maintenance.calls == 0 and task.targets_seen == 4
        finally:
            await stop(runner)
    asyncio.run(scenario())


def test_continuous_capture_does_not_starve_regular_tasks():
    async def scenario():
        engine, host, task, maintenance, completed = setup(send_delay=0.02)
        engine.TICK_S = 0.05
        engine.on_battle_events([event for slot in range(1, 15) for event in (spawn(slot, 46, "Paras"), death(slot, "Paras"))])
        runner = asyncio.create_task(engine.run())
        try:
            deadline = time.monotonic() + 1
            while task.throws < 14 and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert task.throws == 14 and maintenance.calls >= 2
        finally:
            await stop(runner)
    asyncio.run(scenario())


@pytest.mark.parametrize("blocked", ["paused", "halted", "awaiting_result"])
def test_wakeups_never_bypass_pause_halt_or_pending_throw(blocked):
    async def scenario():
        engine, host, task, maintenance, completed = setup(reply=False)
        if blocked == "paused":
            host.cfg.actions_enabled = False
        elif blocked == "halted":
            host.action_block_reason = lambda: "ball.throw: outcome unknown"
        runner = asyncio.create_task(engine.run())
        try:
            for slot in range(1, 4):
                engine.on_battle_events([spawn(slot, 46, "Paras"), death(slot, "Paras")])
                await asyncio.sleep(0.02)
            assert len(host.sent) == (1 if blocked == "awaiting_result" else 0)
            assert maintenance.calls == 0
        finally:
            await stop(runner)
    asyncio.run(scenario())


def test_protocol_baseline_keeps_regular_cadence():
    engine, host, *_ = setup()
    host.cfg.access.mode = "protocol"
    engine.on_battle_events([spawn(1, 46, "Paras"), death(1, "Paras")])
    assert not engine._capture_wake.is_set()


def test_capture_exposes_unattempted_expirations_without_counting_filtered_targets():
    from tests import test_phase4 as p4
    engine, host, clock, task = p4.setup(CaptureConfig(enabled=True, targets="species", species_ids=[46], ball_ids=[4]))
    host.state.eu["balls"] = {}
    engine.on_battle_events([spawn(1, 46, "Paras"), death(1, "Paras"), spawn(2, 90, "Shellder"), death(2, "Shellder")])
    p4.tick(engine, clock)
    p4.tick(engine, clock, dt=CORPSE_S + 1)
    assert task.targets_seen == 2 and task.expired_unattempted == 1 and task.skipped == 1
