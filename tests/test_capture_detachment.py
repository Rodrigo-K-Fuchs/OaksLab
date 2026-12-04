"""A final actionability failure is not an unconfirmed ball submission."""
import asyncio
import os

import pytest
from playwright.async_api import ElementHandle, Error, TimeoutError

from browser.interaction import ActionPlan, InputStep, InteractionController
from tests.test_access_browser import browser_page, config, success
from tests.test_access_recovery import BALL, state_tick
from tests.test_capture_recovery import capture_setup

pytestmark = [pytest.mark.browser, pytest.mark.skipif(os.getenv("OAKSLAB_BROWSER_TESTS") != "1",
               reason="set OAKSLAB_BROWSER_TESTS=1 for local Chromium probes")]


def test_final_click_detachment_does_not_halt_or_spend_and_next_plan_can_capture(tmp_path, monkeypatch):
    async def scenario():
        async with browser_page() as page:
            session, _, sent = await capture_setup(page, tmp_path, reply=True)
            original = ElementHandle.click
            detached = False

            async def redraw_before_final_click(handle, **options):
                nonlocal detached
                if not options.get("trial") and not detached:
                    detached = True
                    await handle.evaluate("""el => {
                        const replacement = el.cloneNode(true);
                        replacement.onclick = el.onclick;
                        el.replaceWith(replacement);
                    }""")
                return await original(handle, **options)

            monkeypatch.setattr(ElementHandle, "click", redraw_before_final_click)
            result = await session.send(BALL)
            assert not result["ok"] and not result["submitted"]
            assert not session.interactions.halted
            assert session.interactions.last_failure["reason"] == "TargetReplaced"
            assert session.interactions.last_failure["submitted"] is False
            assert not sent and await page.evaluate("captureClicks") == 0
            assert session.ui.capture_requests == 0
            assert (await session.send(BALL))["ok"]
            assert sent == [BALL] and await page.evaluate("captureClicks") == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("error", [
    Error("ElementHandle.click: Element is not attached to the DOM\nCall log:\n"
          "  - attempting click action\n  - performing click action\n"),
    Error("ElementHandle.click: Element is not attached to the DOM"),
    Error("ElementHandle.click: Target page, context or browser has been closed"),
    Error("ElementHandle.click: Element is not attached to the DOM\nCall log:\n"
          "  - attempting click action\n  - unrecognized input phase\n"),
    TimeoutError("ElementHandle.click: Timeout 1000ms exceeded.\nCall log:\n"
                 "  - attempting click action\n"),
])
def test_errors_after_real_input_or_without_proof_still_halt(tmp_path, monkeypatch, error):
    async def scenario():
        async with browser_page() as page:
            session, _, sent = await capture_setup(page, tmp_path)
            original = ElementHandle.click

            async def interrupted(handle, **options):
                result = await original(handle, **options)
                if not options.get("trial"):
                    raise error
                return result

            monkeypatch.setattr(ElementHandle, "click", interrupted)
            result = await session.send(BALL)
            assert not result["ok"] and result["submitted"]
            assert session.interactions.halted
            assert session.interactions.last_failure["submitted"] is True
            await state_tick(session)
            assert await session.recover() is None
            assert not (await session.send(BALL))["ok"]
            assert sent == [BALL] and await page.evaluate("captureClicks") == 1

    asyncio.run(scenario())


def test_pre_input_detachment_does_not_forget_an_earlier_committing_step(monkeypatch):
    async def scenario():
        async with browser_page() as page:
            await page.set_content('<button id="first">First</button><button id="second">Second</button>')
            await page.evaluate("""() => {
                window.commits = [];
                document.querySelectorAll('button').forEach(el => {
                    el.onclick = () => commits.push(el.id);
                });
            }""")
            original = ElementHandle.click

            async def detach_second(handle, **options):
                if not options.get("trial") and await handle.get_attribute("id") == "second":
                    await handle.evaluate("el => el.remove()")
                return await original(handle, **options)

            monkeypatch.setattr(ElementHandle, "click", detach_second)
            controller = InteractionController(page, config())
            result = await controller.execute(ActionPlan("test", "1",
                [InputStep("#first"), InputStep("#second")], success))
            assert not result.ok and result.submitted and controller.halted
            assert await page.evaluate("commits") == ["first"]

    asyncio.run(scenario())
