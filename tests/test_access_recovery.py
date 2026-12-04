"""Reproduce swallowed/late hunt clicks locally; never connect to a game account."""
import asyncio
import json
import os
import time

import pytest

from browser.interaction import InteractionController, Outcome
from browser.pokeidle import PokeIdleUI
from browser.session import BrowserSession
from core.state import GameState
from tests.test_access_browser import FIXTURE, browser_page, config

pytestmark = [pytest.mark.browser, pytest.mark.skipif(os.getenv("OAKSLAB_BROWSER_TESTS") != "1",
               reason="set OAKSLAB_BROWSER_TESTS=1 for local Chromium probes")]
HUNT = {"t": "hunt.select", "slug": "paras"}
BALL = {"t": "ball.throw", "ballId": 1, "slot": 1}


async def setup(page, tmp_path):
    await page.set_content(FIXTURE.with_name("access_routes.html").read_text(encoding="utf-8"))
    await page.evaluate("""() => {
      document.body.insertAdjacentHTML('beforeend', `
        <div id="hud-hunt">Shellder Lv 5</div>
        <div id="caidos-bolas"><button class="caidos-bola on"><img src="/ball-poke.png"></button></div>
        <div id="caidos-lista"><button class="caido" data-slot="1">Shellder</button></div>`);
      document.querySelector('.caido').onclick = async () => {
        await emit({t:'ball.throw',ballId:1,slot:1}, [{k:'bola',slot:1,ballId:1}]);
        document.querySelector('.caido').remove();
      };
      window.huntClicks = 0;
      document.addEventListener('click', ev => {
        if (!ev.target.closest('.marcador')) return;
        ev.stopImmediatePropagation();
        huntClicks++;
        window.huntAttempt();
      }, true);
    }""")
    state = GameState()
    state.apply({"t": "welcome", "hunts": [
        {"slug": "paras", "nome": "Paras", "area": "kanto", "nivel": 5},
        {"slug": "shellder", "nome": "Shellder", "area": "kanto", "nivel": 5}],
        "estado": {"cheio": True, "huntSlug": "shellder", "noCentro": False, "gold": 1000,
                   "balls": {"1": 5}, "items": {}}})
    sent = []
    def frame(direction, raw):
        packet = json.loads(raw)
        if direction == "in":
            state.apply(packet)
        else:
            sent.append(packet)
    session = BrowserSession(tmp_path, "http://fixture.invalid", "chrome", frame,
                             lambda *args: None, access=config(), state=lambda: state)
    session.page = page
    session.ui = PokeIdleUI(page, lambda: state)
    session.interactions = InteractionController(page, session.access)
    async def action(data):
        session._frame("out", json.dumps(data["packet"]))
        session._frame("in", json.dumps({"t": "estado", "estado": data["patch"]}))
        session._frame("in", json.dumps({"t": "batalha", "ev": data["events"]}))
    await page.expose_function("action", action)
    return session, state, sent


async def state_tick(session, slug="shellder", hud=None):
    session._frame("in", json.dumps({"t": "estado", "estado": {
        "huntSlug": slug, "noCentro": False, "servidorAgora": time.time() * 1000}}))
    await session.page.locator("#hud-hunt").evaluate(
        "(el, text) => el.textContent = text", hud or f"{slug.title()} Lv 5")


def test_ignored_hunt_click_keeps_capture_running(tmp_path):
    async def scenario():
        async with browser_page() as page:
            session, state, sent = await setup(page, tmp_path)
            # The public client can reject a click locally when combat locks again.
            await page.expose_function("huntAttempt", lambda: state_tick(session))
            result = await session.send(HUNT)
            assert result["erro"] == "replan" and not result["ok"]
            assert session.interactions.halted is None
            assert state.hunt_slug == "shellder" and sent == []
            assert (await session.send(BALL))["ok"]
            assert sent == [BALL] and await page.evaluate("huntClicks") == 1
    asyncio.run(scenario())


def test_hunt_confirmed_with_menu_left_open_does_not_freeze_input(tmp_path):
    async def scenario():
        async with browser_page() as page:
            session, state, sent = await setup(page, tmp_path)
            async def attempt():
                session._frame("out", json.dumps(HUNT))
                await state_tick(session, "paras")
            await page.expose_function("huntAttempt", attempt)
            assert (await session.send(HUNT))["ok"]
            assert not await page.locator("#modal").is_visible()
            assert session.interactions.halted is None and state.hunt_slug == "paras"
            assert (await session.send(BALL))["ok"]
            assert sent == [HUNT, BALL] and await page.evaluate("huntClicks") == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("destination, expected", [("paras", Outcome.SUCCESS), ("shellder", Outcome.REPLAN)])
def test_late_hunt_reply_recovers_original_observer_without_resubmission(tmp_path, destination, expected):
    async def scenario():
        async with browser_page() as page:
            session, state, sent = await setup(page, tmp_path)
            await page.expose_function("huntAttempt", lambda: session._frame("out", json.dumps(HUNT)))
            assert (await session.send(HUNT))["erro"] == "unknown"
            assert session.interactions.halted and session.interactions.halted_action == "hunt.select"
            assert not (await session.send(BALL))["ok"]
            assert session.ui.expected == HUNT  # a blocked task must not erase late-reply evidence
            await state_tick(session, destination)
            assert await session.recover() == expected
            assert session.interactions.halted is None
            assert sent == [HUNT] and state.balls[1] == 5
            assert await page.evaluate("huntClicks") == 1
            assert (await session.send(BALL))["ok"]
            assert sent == [HUNT, BALL]
    asyncio.run(scenario())


@pytest.mark.parametrize("uncertain", ["no_state", "pre_click_state", "stale", "mismatched_hud", "unknown_hunt", "special_area"])
def test_hunt_recovery_requires_fresh_matching_location(tmp_path, uncertain):
    async def scenario():
        async with browser_page() as page:
            session, state, sent = await setup(page, tmp_path)
            if uncertain == "pre_click_state":
                await state_tick(session)
            async def attempt():
                session._frame("out", json.dumps(HUNT))
                if uncertain not in ("no_state", "pre_click_state"):
                    await state_tick(session, "unmapped" if uncertain == "unknown_hunt" else "shellder",
                                     "Somewhere else" if uncertain == "mismatched_hud" else None)
                if uncertain == "stale":
                    session.ui.state_seen_at -= 10
                if uncertain == "special_area":
                    state.eu["boss"] = {"arena": {"key": "test"}}
            await page.expose_function("huntAttempt", attempt)
            assert (await session.send(HUNT))["erro"] == "unknown"
            assert await session.recover() is None
            assert session.interactions.halted and sent == [HUNT]
            assert await page.evaluate("huntClicks") == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("packet", [BALL, {"t": "shop.buy", "kind": "ball", "id": 1, "qty": 7}])
def test_unconfirmed_consumption_never_uses_navigation_recovery(tmp_path, packet):
    async def scenario():
        async with browser_page() as page:
            session, state, sent = await setup(page, tmp_path)
            # Record the outgoing request but withhold its acknowledgement.
            await page.evaluate("() => { window.action = async data => window.noReply(data.packet); }")
            await page.expose_function("noReply", lambda msg: session._frame("out", json.dumps(msg)))
            assert (await session.send(packet))["erro"] == "unknown"
            assert session.interactions.can_reconcile == (packet == BALL)
            await state_tick(session)
            assert await session.recover() is None
            assert not (await session.send(packet))["ok"]
            assert sent == [packet] and session.interactions.halted
    asyncio.run(scenario())
