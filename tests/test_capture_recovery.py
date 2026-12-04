"""Late throw acknowledgements must unlock capture without replaying a spend."""
import asyncio
import json
import os

import pytest

from browser.interaction import Outcome
from tests.test_access_browser import browser_page
from tests.test_access_recovery import BALL, setup, state_tick

pytestmark = [pytest.mark.browser, pytest.mark.skipif(os.getenv("OAKSLAB_BROWSER_TESTS") != "1",
               reason="set OAKSLAB_BROWSER_TESTS=1 for local Chromium probes")]
RECEIPT = {"k": "bola", "slot": 1, "ballId": 1, "sucesso": False}


def battle(session, *events):
    session._frame("in", json.dumps({"t": "batalha", "ev": list(events)}))


async def capture_setup(page, tmp_path, *, remove=True, reply=False):
    session, state, sent = await setup(page, tmp_path)
    async def attempt():
        session._frame("out", json.dumps(BALL))
        if reply:
            battle(session, RECEIPT)
    await page.expose_function("captureAttempt", attempt)
    await page.evaluate("""remove => {
      window.captureClicks = 0;
      window.captureHandler = async ev => {
        captureClicks++;
        const target = ev.currentTarget;
        await window.captureAttempt();
        if (remove) target.remove();
      };
      document.querySelector('.caido').onclick = captureHandler;
    }""", remove)
    return session, state, sent


@pytest.mark.parametrize("caught", [False, True])
def test_late_throw_confirmation_unlocks_without_replay(tmp_path, caught):
    async def scenario():
        async with browser_page() as page:
            session, state, sent = await capture_setup(page, tmp_path)
            result = await session.send(BALL)
            assert result["erro"] == "unknown" and result["submitted"]
            assert session.interactions.halted_action == "ball.throw"
            await state_tick(session)
            assert not (await session.send(BALL))["ok"]
            assert session.ui.expected == BALL and await session.recover() is None
            battle(session, dict(RECEIPT, sucesso=caught))
            assert await session.recover() == Outcome.SUCCESS
            assert session.interactions.halted is None
            assert await session.recover() is None
            assert sent == [BALL] and await page.evaluate("captureClicks") == 1
            assert state.balls[1] == 5  # recovery itself neither spends nor accounts twice
    asyncio.run(scenario())


@pytest.mark.parametrize("event", [
    dict(RECEIPT, slot=2), dict(RECEIPT, ballId=4), dict(RECEIPT, safari=True),
    dict(RECEIPT, slot=True), dict(RECEIPT, ballId="1"),
    {"k": "bola", "slot": 1}, {"k": "capturado", "pokemon": {"speciesId": 92}},
])
def test_uncorrelated_receipts_and_inventory_changes_cannot_unlock(tmp_path, event):
    async def scenario():
        async with browser_page() as page:
            session, state, sent = await capture_setup(page, tmp_path)
            assert (await session.send(BALL))["erro"] == "unknown"
            await state_tick(session)
            session._frame("in", json.dumps({"t": "estado", "estado": {"balls": {"1": 4}}}))
            battle(session, event)
            assert await session.recover() is None
            assert session.interactions.halted and session.ui.capture_receipt is None
            assert sent == [BALL] and state.balls[1] == 4
            battle(session, RECEIPT)
            assert await session.recover() == Outcome.SUCCESS
            assert sent == [BALL] and await page.evaluate("captureClicks") == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("freshness", ["no_state", "pre_click_state", "stale"])
def test_late_receipt_waits_for_fresh_post_click_state(tmp_path, freshness):
    async def scenario():
        async with browser_page() as page:
            session, _, sent = await capture_setup(page, tmp_path)
            if freshness == "pre_click_state":
                await state_tick(session)
            assert (await session.send(BALL))["erro"] == "unknown"
            battle(session, RECEIPT)
            if freshness == "stale":
                await state_tick(session)
                session.ui.state_seen_at -= 10
            assert await session.recover() is None
            await state_tick(session)
            assert await session.recover() == Outcome.SUCCESS
            assert sent == [BALL]
    asyncio.run(scenario())


@pytest.mark.parametrize("second_ball", [1, 4])
def test_multiple_requests_to_the_same_slot_keep_result_ambiguous(tmp_path, second_ball):
    async def scenario():
        async with browser_page() as page:
            session, _, sent = await capture_setup(page, tmp_path)
            assert (await session.send(BALL))["erro"] == "unknown"
            session._frame("out", json.dumps(dict(BALL, ballId=second_ball)))
            battle(session, RECEIPT)
            await state_tick(session)
            assert await session.recover() is None
            assert session.interactions.halted and len(sent) == 2
            assert await page.evaluate("captureClicks") == 1
    asyncio.run(scenario())


def test_visual_completion_can_arrive_after_the_receipt(tmp_path):
    async def scenario():
        async with browser_page() as page:
            session, _, sent = await capture_setup(page, tmp_path, remove=False, reply=True)
            assert (await session.send(BALL))["erro"] == "unknown"
            await state_tick(session)
            assert await session.recover() is None
            await page.locator(".caido").evaluate("el => el.remove()")
            assert await session.recover() == Outcome.SUCCESS
            assert sent == [BALL] and await page.evaluate("captureClicks") == 1
    asyncio.run(scenario())


def test_reused_slot_confirms_old_throw_but_does_not_confirm_the_next_one(tmp_path):
    async def scenario():
        async with browser_page() as page:
            session, _, sent = await capture_setup(page, tmp_path, remove=False)
            assert (await session.send(BALL))["erro"] == "unknown"
            battle(session, RECEIPT, {"k": "spawn", "slot": 1})
            await state_tick(session)
            assert await page.locator(".caido").is_visible()
            assert await session.recover() == Outcome.SUCCESS
            assert sent == [BALL] and await page.evaluate("captureClicks") == 1
            # The new target still needs its own receipt; the old one is discarded.
            assert (await session.send(BALL))["erro"] == "unknown"
            assert session.ui.capture_receipt is None and session.ui.capture_requests == 1
            battle(session, RECEIPT)
            await page.locator(".caido").evaluate("el => el.remove()")
            await state_tick(session)
            assert await session.recover() == Outcome.SUCCESS
            assert sent == [BALL, BALL] and await page.evaluate("captureClicks") == 2
    asyncio.run(scenario())


def test_halted_capture_retains_only_its_receipt(tmp_path):
    async def scenario():
        async with browser_page() as page:
            session, _, _ = await capture_setup(page, tmp_path)
            assert (await session.send(BALL))["erro"] == "unknown"
            battle(session, *[{"k": "ataque", "slot": 2}] * 1000, RECEIPT)
            assert session.ui.events == [] and session.ui.capture_receipt == RECEIPT
    asyncio.run(scenario())
