"""A blocked final click must not invent a ball submission."""
import asyncio
import json
import os
from types import SimpleNamespace

import pytest
from playwright.async_api import ElementHandle

from browser.interaction import ActionPlan, InputStep, InteractionController
from tests.test_access_browser import browser_page, config, success
from tests.test_access_recovery import BALL
from tests.test_capture_recovery import capture_setup


browser_test = pytest.mark.skipif(os.getenv("OAKSLAB_BROWSER_TESTS") != "1",
                                reason="set OAKSLAB_BROWSER_TESTS=1 for local Chromium probes")


@pytest.mark.browser
@browser_test
@pytest.mark.parametrize("blocker", ["menu", "hidden", "disabled", "moving"])
def test_final_click_timeout_without_input_replans_and_capture_continues(tmp_path, monkeypatch, blocker):
    async def scenario():
        async with browser_page() as page:
            session, _, sent = await capture_setup(page, tmp_path, reply=True)
            original = ElementHandle.click
            blocked = False

            async def block_final_click(handle, **options):
                nonlocal blocked
                if not options.get("trial") and not blocked:
                    blocked = True
                    await page.evaluate("""blocker => {
                        const target = document.querySelector('.caido');
                        if (blocker === 'menu') {
                            const modal = document.querySelector('#modal');
                            modal.classList.remove('hidden');
                            modal.style = 'position:fixed;inset:0;z-index:100;background:white';
                            modal.dataset.private = 'PRIVATE-PAGE-DATA';
                            document.querySelector('#modal-fechar').onclick = () => modal.classList.add('hidden');
                        } else if (blocker === 'hidden') target.style.display = 'none';
                        else if (blocker === 'disabled') target.disabled = true;
                        else {
                            const css = document.createElement('style');
                            css.textContent = '@keyframes moving { from {transform:translateX(0)} to {transform:translateX(100px)} }';
                            document.head.append(css);
                            target.style.animation = 'moving 100ms linear infinite alternate';
                        }
                    }""", blocker)
                return await original(handle, **options)

            monkeypatch.setattr(ElementHandle, "click", block_final_click)
            result = await session.send(BALL)
            assert not result["ok"] and not result["submitted"]
            assert not session.interactions.halted
            failure = session.interactions.last_failure
            assert failure["click_phase"] == "pre_input" and not failure["submitted"]
            assert "PRIVATE" not in json.dumps(failure)
            assert not sent and await page.evaluate("captureClicks") == 0
            assert session.ui.capture_requests == 0
            await page.evaluate("""() => {
                const target = document.querySelector('.caido');
                target.removeAttribute('style'); target.disabled = false;
            }""")
            # Menu cleanup is performed by the real next plan, not by the test.
            assert (await session.send(BALL))["ok"]
            assert sent == [BALL] and await page.evaluate("captureClicks") == 1
            assert not session.interactions.halted

    asyncio.run(scenario())


@pytest.mark.browser
@browser_test
def test_pre_input_timeout_preserves_an_earlier_committing_step(monkeypatch):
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

            async def hide_second(handle, **options):
                if not options.get("trial") and await handle.get_attribute("id") == "second":
                    await handle.evaluate("el => el.style.display = 'none'")
                return await original(handle, **options)

            monkeypatch.setattr(ElementHandle, "click", hide_second)
            controller = InteractionController(page, config())
            result = await controller.execute(ActionPlan("test", "1",
                [InputStep("#first"), InputStep("#second")], success))
            assert not result.ok and result.submitted and controller.halted
            assert controller.last_failure["click_phase"] == "pre_input"
            assert await page.evaluate("commits") == ["first"]

    asyncio.run(scenario())


def test_api_capture_evidence_does_not_export_packets_or_receipt_content():
    from core.config import AppConfig
    from core.instance import Instance
    from tests.test_economy import Listener

    cfg = AppConfig()
    instance = Instance(cfg, cfg.instances[0], Listener())
    assert instance._access_snapshot()["capture_evidence"] is None
    instance.session = SimpleNamespace(interactions=None, ui=SimpleNamespace(
        expected={**BALL, "private": "PRIVATE-PACKET"}, sent=True, capture_requests=1,
        capture_receipt={"private": "PRIVATE-RECEIPT"}))
    snapshot = instance._access_snapshot()
    assert snapshot["capture_evidence"] == {
        "requests": 1, "matching_request": True, "matching_receipt": True}
    assert "PRIVATE" not in json.dumps(snapshot)
