"""Use native browser input without waiting on vanished capture cards."""
import asyncio
import os

import pytest
from playwright.async_api import ElementHandle, Locator

from browser.interaction import ActionPlan, InputStep, InteractionController
from browser.pokeidle import PokeIdleUI
from core.state import GameState
from core.timing import ActionKind
from tests.test_access_browser import browser_page, config, success
from tests.test_access_recovery import BALL
from tests.test_capture_recovery import capture_setup

pytestmark = [pytest.mark.browser, pytest.mark.skipif(os.getenv("OAKSLAB_BROWSER_TESTS") != "1",
               reason="set OAKSLAB_BROWSER_TESTS=1 for local Chromium probes")]


def test_missing_transient_target_does_not_enter_locator_wait(monkeypatch):
    async def scenario():
        async with browser_page() as page:
            await page.locator('.caido').evaluate('el => el.remove()')
            async def forbidden(*args, **kwargs):
                raise AssertionError("a vanished capture card must not enter a locator wait")
            monkeypatch.setattr(Locator, 'element_handle', forbidden)
            ctl = InteractionController(page, config())
            result = await ctl.execute(ActionPlan('capture', '1', [InputStep('.caido', transient=True)], success))
            assert not result.ok and not result.submitted and not ctl.halted
            assert await page.evaluate('clicks') == 0
    asyncio.run(scenario())


def test_blocked_transient_target_has_one_short_readiness_attempt(monkeypatch):
    async def scenario():
        async with browser_page() as page:
            await page.locator('.caido').evaluate("el => el.style.display = 'none'")
            calls = []
            original = ElementHandle.click
            async def track(handle, **options):
                calls.append(options)
                return await original(handle, **options)
            monkeypatch.setattr(ElementHandle, 'click', track)
            cfg = config()
            cfg.ready_timeout_ms = 4000
            ctl = InteractionController(page, cfg)
            result = await ctl.execute(ActionPlan('capture', '1', [InputStep('.caido', transient=True)], success))
            assert len(calls) == 1 and calls[0]['trial'] and calls[0]['timeout'] <= 1000
            assert not result.ok and not result.submitted and not ctl.halted
            assert await page.evaluate('clicks') == 0
    asyncio.run(scenario())


def test_brief_animation_yields_safely_then_throws_once(tmp_path):
    async def scenario():
        async with browser_page() as page:
            session, _, sent = await capture_setup(page, tmp_path, reply=True)
            session.interactions.config.ready_timeout_ms = 2000
            await page.locator('.caido').evaluate("""el => {
                el.animate([{transform:'translateX(0)'}, {transform:'translateX(100px)'}],
                           {duration:650, iterations:1});
            }""")
            result = await session.send(BALL)
            if not result['ok']:
                # Frame delivery varies on loaded desktops. A readiness timeout
                # must yield without a spend, then allow a fresh decision.
                assert not result['submitted'] and not session.interactions.halted
                await page.locator('.caido').evaluate('async el => await Promise.all(el.getAnimations().map(a => a.finished))')
                result = await session.send(BALL)
            assert result['ok'] and sent == [BALL]
            assert await page.evaluate('captureClicks') == 1
            assert not session.interactions.halted
    asyncio.run(scenario())


def test_external_throw_during_reaction_cancels_bot_input(tmp_path):
    async def scenario():
        async with browser_page() as page:
            session, _, sent = await capture_setup(page, tmp_path, remove=False, reply=True)
            session.access.timing.model = 'empirical'
            session.access.timing.samples = {kind: [700 if kind == ActionKind.NEW_TARGET else 0]
                                             for kind in ActionKind}
            ready = asyncio.Event()
            session.interactions.emit = lambda row: ready.set() if row.get('event') == 'ready' else None
            session.interactions.input.emit = session.interactions.emit
            pending = asyncio.create_task(session.send(BALL))
            await asyncio.wait_for(ready.wait(), 3)
            # A separate normal browser click models a manual throw while the
            # bot is deciding. The target remains visible during its animation.
            await page.locator('.caido').click()
            result = await pending
            assert sent == [BALL] and await page.evaluate('captureClicks') == 1
            assert not result['submitted'] and not session.interactions.halted
    asyncio.run(scenario())


def test_fresh_capture_view_excludes_hidden_disabled_and_invalid_cards():
    async def scenario():
        async with browser_page() as page:
            await page.evaluate("""() => {
                document.querySelector('#caidos-lista').insertAdjacentHTML('beforeend',
                    '<button class="caido" data-slot="2" style="display:none">PRIVATE</button>' +
                    '<button class="caido" data-slot="3" disabled>PRIVATE</button>' +
                    '<button class="caido" data-slot="invalid">PRIVATE</button>');
            }""")
            ui = PokeIdleUI(page, GameState)
            assert await ui.capture_visible_slots() == [1]
            await page.locator('.caido[data-slot="2"]').evaluate("el => el.style.display = ''")
            assert await ui.capture_visible_slots() == [1, 2]
            assert await page.evaluate('clicks') == 0
    asyncio.run(scenario())
