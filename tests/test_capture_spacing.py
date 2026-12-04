"""Local browser probes for the spacing guard used by event-driven capture."""
import asyncio
import os

import pytest

from browser.interaction import ActionPlan, InputStep, InteractionController, Outcome
from browser.pokeidle import PokeIdleUI
from core.state import GameState
from core.timing import CAPTURE_MIN_INTERVAL_S
from tests.test_access_browser import browser_page, config

pytestmark = [pytest.mark.browser, pytest.mark.skipif(os.getenv("OAKSLAB_BROWSER_TESTS") != "1",
               reason="set OAKSLAB_BROWSER_TESTS=1 for local Chromium probes")]


async def success():
    return Outcome.SUCCESS


def test_back_to_back_confirmed_clicks_keep_minimum_submission_spacing():
    async def scenario():
        async with browser_page() as page:
            await page.evaluate("""() => {
                window.clickTimes = [];
                document.querySelector('.caido').onclick = () => clickTimes.push(performance.now());
            }""")
            ctl = InteractionController(page, config())
            plan = ActionPlan("ball.throw", "test", [InputStep(".caido")], success, min_interval_s=0.25)
            assert (await ctl.execute(plan)).ok
            assert (await ctl.execute(plan)).ok
            timestamps = await page.evaluate("clickTimes")
            assert len(timestamps) == 2 and timestamps[1] - timestamps[0] >= 250
            real = await PokeIdleUI(page, GameState).plan({"t": "ball.throw", "ballId": 1, "slot": 1})
            assert real.min_interval_s == CAPTURE_MIN_INTERVAL_S == 1.3
    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["paused", "target_expired"])
def test_waiting_for_capture_spacing_rechecks_pause_and_target(change):
    async def scenario():
        async with browser_page() as page:
            ctl = InteractionController(page, config())
            allowed = True
            plan = ActionPlan("ball.throw", "test", [InputStep(".caido")], success,
                              valid=lambda: allowed if change == "target_expired" else True,
                              min_interval_s=0.25)
            active = lambda: allowed if change == "paused" else True
            assert (await ctl.execute(plan, active)).ok
            waiting = asyncio.create_task(ctl.execute(plan, active))
            await asyncio.sleep(0.03)
            allowed = False
            result = await waiting
            assert not result.ok and not result.submitted
            assert await page.evaluate("clicks") == 1 and ctl.halted is None
    asyncio.run(scenario())
