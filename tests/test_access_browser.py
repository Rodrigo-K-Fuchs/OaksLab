"""Local-only Chromium fault probes. Opt in with OAKSLAB_BROWSER_TESTS=1.

No game account is opened, and all network requests are aborted.
"""
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import sys

import pytest
from playwright.async_api import async_playwright

from browser.interaction import ActionPlan, InputStep, InteractionController, Outcome
from browser.pokeidle import PokeIdleUI
from browser.session import BrowserSession
from core.state import GameState
from core.timing import AccessConfig, ActionKind, PointerSample, TimingConfig

pytestmark = [pytest.mark.browser, pytest.mark.skipif(os.getenv("OAKSLAB_BROWSER_TESTS") != "1",
               reason="set OAKSLAB_BROWSER_TESTS=1 for local Chromium probes")]
FIXTURE = Path(__file__).parent / "fixtures" / "access.html"


@asynccontextmanager
async def browser_page():
    async with async_playwright() as pw:
        channel = os.getenv("OAKSLAB_BROWSER_CHANNEL", "chrome" if sys.platform == "win32" else "chromium")
        browser = await pw.chromium.launch(headless=True, **({} if channel == "chromium" else {"channel": channel}))
        context = await browser.new_context()
        await context.route("**/*", lambda route: route.abort())
        page = await context.new_page()
        await page.set_content(FIXTURE.read_text(encoding="utf-8"))
        try:
            yield page
        finally:
            await browser.close()


def config(**kwargs):
    return AccessConfig(mode="browser", timing=TimingConfig(model="none"), ready_timeout_ms=1000,
                        outcome_timeout_ms=250, **kwargs)


async def success():
    return Outcome.SUCCESS


def test_debug_probe_observes_blocking_map_without_input_or_private_page_content():
    async def scenario():
        async with browser_page() as page:
            await page.evaluate("""() => {
                const modal = document.querySelector('#modal');
                modal.classList.remove('hidden');
                modal.style = 'position:fixed;inset:0;z-index:100;background:white';
                modal.innerHTML = '<div id="mapa-tela">PRIVATE-PAGE-TEXT</div>'
                    + '<input type="password" value="PRIVATE-PASSWORD">';
            }""")
            adapter = PokeIdleUI(page, GameState)
            before = await page.evaluate("clicks")
            result = await adapter.debug_snapshot(".caido")
            assert result["modal_open"] and result["map_open"] and result["login_visible"]
            assert result["control"]["visible"] and not result["control"]["receives_pointer"]
            assert result["visible_corpse_count"] == 1 and result["visible_corpse_slots"] == [1]
            assert "PRIVATE" not in json.dumps(result) and await page.evaluate("clicks") == before
    asyncio.run(scenario())


def test_capture_uses_trusted_input_and_waits_for_visible_result(tmp_path):
    async def scenario():
        async with browser_page() as page:
            session = BrowserSession(tmp_path, "http://fixture.invalid", "chrome", lambda *args: None,
                                     lambda *args: None, access=config())
            await page.evaluate("""() => {
                const overlay = document.createElement('div');
                overlay.id = 'discord-popup';
                overlay.style = 'position:fixed;inset:0;z-index:100;background:#eee';
                overlay.innerHTML = '<button id="discord-popup-fechar">Close invitation</button>';
                overlay.firstChild.onclick = () => { overlay.classList.add('hidden'); overlay.style.display = 'none'; };
                document.body.append(overlay);
            }""")
            session.page = page
            session.ui = PokeIdleUI(page, GameState)
            session.interactions = InteractionController(page, session.access)
            async def action(msg):
                session._frame("out", json.dumps(msg))
                session._frame("in", json.dumps({"t": "batalha", "ev": [{"k": "bola", "slot": 1, "ballId": 1}]}))
                await page.evaluate("() => setTimeout(() => document.querySelector('.caido').remove(), 100)")
            await page.expose_function("action", action)
            result = await session.send({"t": "ball.throw", "ballId": 1, "slot": 1})
            assert result["ok"]
            assert await page.evaluate("lastTrusted") is True
            assert await page.locator(".caido").count() == 0
            assert await page.evaluate("clicks") == 1
    asyncio.run(scenario())


def test_target_replaced_during_reaction_is_not_clicked():
    async def scenario():
        async with browser_page() as page:
            cfg = config()
            cfg.timing = TimingConfig(samples={kind: [120] for kind in ActionKind})
            seen = []
            def emit(row):
                seen.append(row)
                if row["event"] == "ready":
                    asyncio.create_task(page.evaluate("() => document.querySelector('.caido').replaceWith(document.querySelector('.caido').cloneNode(true))"))
            ctl = InteractionController(page, cfg, emit=emit)
            result = await ctl.execute(ActionPlan("capture", "1", [InputStep(".caido")], success))
            assert not result.ok and not result.submitted
            assert await page.evaluate("clicks") == 0
    asyncio.run(scenario())


def test_same_slot_generation_change_cancels_even_when_dom_node_is_reused():
    async def scenario():
        async with browser_page() as page:
            cfg = config()
            cfg.timing = TimingConfig(samples={kind: [30] for kind in ActionKind})
            adapter = PokeIdleUI(page, GameState)
            def emit(row):
                if row["event"] == "ready":
                    adapter.observe("in", json.dumps({"t": "batalha", "ev": [{"k": "spawn", "slot": 1}]}))
            ctl = InteractionController(page, cfg, emit=emit)
            result = await ctl.execute(await adapter.plan({"t": "ball.throw", "ballId": 1, "slot": 1}))
            assert not result.ok and await page.evaluate("clicks") == 0
    asyncio.run(scenario())


def test_missing_outcome_halts_and_prevents_duplicate_submission():
    async def scenario():
        async with browser_page() as page:
            ctl = InteractionController(page, config())
            async def unknown():
                return Outcome.WAIT
            plan = ActionPlan("capture", "1", [InputStep(".caido")], unknown)
            first, second = await asyncio.gather(ctl.execute(plan), ctl.execute(plan))
            assert first.status == "unknown" and not second.ok and ctl.halted
            assert await page.evaluate("clicks") == 1
    asyncio.run(scenario())


def test_internal_death_does_not_start_reaction_until_the_button_is_visible():
    async def scenario():
        async with browser_page() as page:
            await page.locator(".caido").evaluate("el => el.style.display = 'none'")
            ctl = InteractionController(page, config())
            pending = asyncio.create_task(ctl.execute(ActionPlan("capture", "1", [InputStep(".caido")], success)))
            await page.wait_for_timeout(60)
            assert await page.evaluate("clicks") == 0 and not pending.done()
            await page.locator(".caido").evaluate("el => el.style.display = ''")
            assert (await pending).ok
    asyncio.run(scenario())


def test_cancelling_a_key_hold_releases_the_key_and_clears_pending():
    async def scenario():
        async with browser_page() as page:
            cfg = config()
            cfg.timing = TimingConfig(samples={kind: [0] for kind in ActionKind},
                                      pointer_samples=[PointerSample(hold_ms=500)])
            pressed = asyncio.Event()
            await page.expose_function("keyPressed", lambda: pressed.set())
            await page.evaluate("""() => {
                window.keyUps = 0;
                document.querySelector('#quantity').addEventListener('keydown', () => window.keyPressed());
                document.querySelector('#quantity').addEventListener('keyup', () => keyUps++);
            }""")
            ctl = InteractionController(page, cfg)
            pending = asyncio.create_task(ctl.execute(ActionPlan("key", "1",
                [InputStep("#quantity", method="press", value="ArrowRight")], success)))
            await asyncio.wait_for(pressed.wait(), 3)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert ctl.pending is None and ctl.halted
            assert await page.evaluate("keyUps") >= 1
    asyncio.run(scenario())


def test_slow_outcome_probe_is_bounded_by_the_action_deadline():
    async def scenario():
        async with browser_page() as page:
            ctl = InteractionController(page, config())
            async def slow():
                await asyncio.sleep(10)
                return Outcome.SUCCESS
            result = await asyncio.wait_for(ctl.execute(ActionPlan("capture", "1", [InputStep(".caido")], slow)), 3)
            assert result.status == "unknown" and ctl.halted
    asyncio.run(scenario())


def test_hidden_tab_or_paused_plan_cannot_dispatch():
    async def scenario():
        async with browser_page() as page:
            await page.evaluate("() => Object.defineProperty(document, 'visibilityState', {get: () => 'hidden'})")
            ctl = InteractionController(page, config())
            result = await ctl.execute(ActionPlan("capture", "1", [InputStep(".caido")], success))
            assert not result.ok and not result.submitted
            assert await page.evaluate("clicks") == 0
    asyncio.run(scenario())


def test_readiness_timeout_has_bounded_retries_and_no_click():
    async def scenario():
        async with browser_page() as page:
            ctl = InteractionController(page, config(max_ready_attempts=2))
            ctl.config.ready_timeout_ms = 100
            result = await ctl.execute(ActionPlan("capture", "1", [InputStep("#missing")], success))
            assert not result.ok and not ctl.halted and not ctl.pending
            assert await page.evaluate("clicks") == 0
    asyncio.run(scenario())


def test_text_entry_and_keyboard_release_use_browser_input():
    async def scenario():
        async with browser_page() as page:
            ctl = InteractionController(page, config())
            plan = ActionPlan("quantity", "1", [InputStep("#quantity", method="text", value="57")], success)
            assert (await ctl.execute(plan)).ok
            assert await page.locator("#quantity").input_value() == "57"
            plan.steps[0].value = ""
            assert (await ctl.execute(plan)).ok
            assert await page.locator("#quantity").input_value() == ""
    asyncio.run(scenario())


def test_behavior_script_records_game_inputs_but_not_password_keys():
    async def scenario():
        async with browser_page() as page:
            rows = []
            await page.expose_function("__oaksStudy", lambda kind, data: rows.append((kind, data)))
            await page.add_script_tag(path=str(Path(__file__).parents[1] / "browser" / "behavior.js"))
            await page.locator("#private-login").press_sequentially("private password")
            await page.locator(".caido").click(delay=20)
            await page.wait_for_timeout(60)
            behavior = [data for kind, data in rows if kind == "behavior"]
            assert any(row.get("event") == "sample" and row.get("hold_ms", 0) >= 15 for row in behavior)
            assert not any(row.get("event") == "key" for row in behavior)
            assert "private password" not in json.dumps(rows)
            assert any(data.get("webdriver") is True for kind, data in rows if kind == "metadata")
    asyncio.run(scenario())


@pytest.mark.parametrize("packet", [
    {"t": "team.active", "pokemonId": 2},
    {"t": "hunt.select", "slug": "paras"},
    {"t": "centro.ir"}, {"t": "centro.curar"}, {"t": "passe.resgatar"},
    {"t": "prey.roletar", "cartela": 0, "categoria": "tudo", "dia": "2026-12-02", "n": 0},
    {"t": "prey.escolher", "cartela": 0, "dia": "2026-12-02", "pk": 46},
    {"t": "chocadeira.colocar", "slot": 0, "ovo": "p2"},
    {"t": "shop.buy", "kind": "ball", "id": 1, "qty": 7},
    {"t": "shop.buy", "kind": "item", "id": 200, "qty": 12},
    {"t": "shop.buy", "kind": "item", "id": 205, "qty": 3},
    {"t": "auto.set", "autoPotion": True, "autoRevive": True, "potionIds": [200], "hpLimiar": 0.5},
])
def test_verified_routes_emit_the_requested_packet_via_ui(packet, tmp_path):
    async def scenario():
        async with browser_page() as page:
            await page.set_content(FIXTURE.with_name("access_routes.html").read_text(encoding="utf-8"))
            state = GameState(eu={"level": 50, "balls": {}, "items": {}, "huntSlug": "shellder",
                "automation": {"autoPotion": False, "autoRevive": False, "autoVoltarHunt": False,
                               "potionIds": [], "reviveIds": [], "hpLimiar": 0.3}},
                hunts=[{"slug": "paras", "area": "kanto", "nivel": 1}])
            session = BrowserSession(tmp_path, "http://fixture.invalid", "chrome", lambda *args: None,
                                     lambda *args: None, access=config(), state=lambda: state)
            session.page = page
            session.ui = PokeIdleUI(page, lambda: state)
            session.interactions = InteractionController(page, session.access)
            async def action(data):
                session._frame("out", json.dumps(data["packet"]))
                state.eu.update(data["patch"])
                session._frame("in", json.dumps({"t": "batalha", "ev": data["events"]}))
                if data["packet"]["t"] == "passe.resgatar":
                    session._frame("in", json.dumps({"t": "passe", "resgate": True}))
            await page.expose_function("action", action)
            result = await session.send(packet)
            assert result["ok"], result
            emitted = await page.evaluate("packets")
            if packet["t"] == "auto.set":
                assert len(emitted) == 5  # two checks, one item, two slider increments
                assert all(state.automation.get(k) == v for k, v in packet.items() if k != "t")
            else:
                assert emitted == [packet]
    asyncio.run(scenario())


def test_replan_after_menu_state_change_without_submitting_purchase():
    async def scenario():
        async with browser_page() as page:
            await page.set_content('<button id="menu">Menu</button><button id="buy">Buy</button>')
            allowed = [True]
            await page.expose_function('changed', lambda: allowed.__setitem__(0, False))
            await page.locator('#menu').evaluate("el => el.onclick = () => changed()")
            controller = InteractionController(page, config())
            plan = ActionPlan('shop.buy', 'shop', [InputStep('#menu', commits=False), InputStep('#buy')],
                              success, valid=lambda: allowed[0])
            result = await controller.execute(plan)
            assert not result.ok and not result.submitted and controller.halted is None
            allowed[0] = True
            result = await controller.execute(ActionPlan('shop.buy', 'shop', [InputStep('#buy')], success))
            assert result.ok and result.submitted
    asyncio.run(scenario())


@pytest.mark.parametrize("refresh_stage", ["quantity", "purchase"])
def test_shop_reacquires_refreshed_quantity_before_purchase(tmp_path, refresh_stage):
    async def scenario():
        async with browser_page() as page:
            await page.set_content(FIXTURE.with_name("access_routes.html").read_text(encoding="utf-8"))
            state = GameState(eu={"balls": {}, "items": {}})
            cfg = config()
            cfg.timing = TimingConfig(samples={kind: [80] for kind in ActionKind})
            session = BrowserSession(tmp_path, "http://fixture.invalid", "chrome", lambda *args: None,
                                     lambda *args: None, access=cfg, state=lambda: state)
            session.page = page
            session.ui = PokeIdleUI(page, lambda: state)
            refreshed = []
            refresh_tasks = []
            async def refresh():
                selector = '.mk-qtd input' if refresh_stage == 'quantity' else '.mk-pal-comprar'
                await page.locator(selector).evaluate("""el => {
                    const copy = el.cloneNode(true); copy.onclick = el.onclick; el.replaceWith(copy);
                }""")
            def observe(row):
                if row['event'] == 'ready' and row['action_type'] == 'menu':
                    refreshed.append(row)
                    if len(refreshed) == 4 and refresh_stage == 'quantity':
                        refresh_tasks.append(asyncio.create_task(refresh()))
                if (row['event'] == 'ready' and row['action_type'] == 'new_target'
                        and refresh_stage == 'purchase' and not refresh_tasks):
                    refresh_tasks.append(asyncio.create_task(refresh()))
            session.interactions = InteractionController(page, cfg, emit=observe)
            async def action(data):
                session._frame('out', json.dumps(data['packet']))
                state.eu.update(data['patch'])
                session._frame('in', json.dumps({'t': 'batalha', 'ev': data['events']}))
            await page.expose_function('action', action)
            packet = {'t': 'shop.buy', 'kind': 'ball', 'id': 1, 'qty': 7}
            result = await session.send(packet)
            await asyncio.gather(*refresh_tasks)
            assert result['ok'], result
            assert len(refreshed) == (5 if refresh_stage == 'quantity' else 4)
            assert await page.evaluate('packets') == [packet]
            assert session.interactions.halted is None
    asyncio.run(scenario())
