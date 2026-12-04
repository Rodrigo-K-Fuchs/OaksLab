"""Local Chromium regressions for the map left open during a hunt change."""
import asyncio
import os

import pytest

from tests.test_access_browser import browser_page
from tests.test_access_recovery import BALL, HUNT, setup

pytestmark = [pytest.mark.browser, pytest.mark.skipif(os.getenv("OAKSLAB_BROWSER_TESTS") != "1",
               reason="set OAKSLAB_BROWSER_TESTS=1 for local Chromium probes")]


def test_combat_lock_after_opening_map_closes_it_before_returning(tmp_path):
    async def scenario():
        async with browser_page() as page:
            session, state, sent = await setup(page, tmp_path)
            valid = True
            async def combat_restarts():
                nonlocal valid
                if await page.locator("#modal").is_visible():
                    valid = False
            session.interactions.before_input = combat_restarts
            result = await session.send(HUNT, valid=lambda: valid)
            assert not result["ok"] and not result["submitted"]
            assert not await page.locator("#modal").is_visible()
            assert sent == [] and state.hunt_slug == "shellder"
            assert session.interactions.halted is None
            assert (await session.send(BALL))["ok"]
            assert sent == [BALL]
    asyncio.run(scenario())


def test_expiring_capture_does_not_cancel_safe_modal_dismissal(tmp_path):
    async def scenario():
        async with browser_page() as page:
            session, state, sent = await setup(page, tmp_path)
            await page.locator('[data-modal="mapa"]').click()
            valid = True
            async def corpse_expires():
                nonlocal valid
                valid = False
            session.interactions.before_input = corpse_expires
            result = await session.send(BALL, valid=lambda: valid)
            assert not result["ok"] and not result["submitted"]
            assert not await page.locator("#modal").is_visible()
            assert sent == [] and state.balls[1] == 5
            assert (await session.send(BALL))["ok"]
            assert sent == [BALL]
    asyncio.run(scenario())


def test_pause_after_map_opens_stops_cleanup_until_resumed(tmp_path):
    async def scenario():
        async with browser_page() as page:
            session, state, sent = await setup(page, tmp_path)
            active = True
            session._can_act = lambda: active
            async def pause():
                nonlocal active
                if await page.locator("#modal").is_visible():
                    active = False
            session.interactions.before_input = pause
            assert not (await session.send(HUNT))["ok"]
            assert await page.locator("#modal").is_visible() and sent == []
            active = True
            session.interactions.before_input = None
            assert (await session.send(BALL))["ok"]
            assert not await page.locator("#modal").is_visible() and sent == [BALL]
    asyncio.run(scenario())


def test_cancelling_navigation_does_not_send_cleanup_input(tmp_path):
    async def scenario():
        async with browser_page() as page:
            session, state, sent = await setup(page, tmp_path)
            opened = asyncio.Event()
            async def wait_on_map():
                if await page.locator("#modal").is_visible():
                    opened.set()
                    await asyncio.Event().wait()
            session.interactions.before_input = wait_on_map
            pending = asyncio.create_task(session.send(HUNT))
            await asyncio.wait_for(opened.wait(), 4)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert await page.locator("#modal").is_visible() and sent == []
            assert session.interactions.pending is None and session.interactions.halted is None
    asyncio.run(scenario())


def test_blocked_map_cleanup_records_control_and_preserves_no_submission(tmp_path):
    async def scenario():
        async with browser_page() as page:
            session, state, sent = await setup(page, tmp_path)
            valid = True
            async def disable_close():
                nonlocal valid
                if await page.locator("#modal").is_visible():
                    valid = False
                    await page.locator("#modal-fechar").evaluate("el => el.disabled = true")
            session.interactions.before_input = disable_close
            result = await session.send(HUNT, valid=lambda: valid)
            assert not result["ok"] and not result["submitted"] and sent == []
            failure = session.interactions.last_failure
            assert failure["action"] == "hunt.select" and failure["stage"] == "cleanup"
            assert "#modal-fechar" in failure["selector"] and failure["reason"] == "TimeoutError"
            assert session.interactions.pending is None and session.interactions.halted is None
    asyncio.run(scenario())
