"""UI adapter for the public client referenced in docs/04-protocolo-websocket.md.

Selectors verified against app.js v1.503.6 and /app on 2026-12-02;
map/modal controls rechecked against the public client on 2026-12-03.
Frames are observations/acknowledgements only; all actions use BrowserInput.
"""
from __future__ import annotations

import json
import re
import time
from typing import Callable

from browser.interaction import ActionPlan, InputStep, Outcome
from core.actions import check_allowed
from core.state import GameState
from core.timing import ActionKind, CAPTURE_MIN_INTERVAL_S
from game.catalog import BALL_SPRITES, DEFAULT_ITEMS, ITEM_DB


def token(value) -> str:
    value = str(value)
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", value):
        raise ValueError("unsupported UI identifier")
    return value


class PokeIdleUI:
    def __init__(self, page, state: Callable[[], GameState]):
        self.page, self.state = page, state
        self.expected: dict | None = None
        self.sent = False
        self.error = False
        self.events: list[dict] = []
        self.capture_requests = 0
        self.capture_receipt: dict | None = None
        self.reply = False
        self.generations: dict[int, int] = {}
        self.world_generation = 0
        self.state_revision = 0
        self.state_seen_at = 0.0

    def observe(self, direction: str, raw: str | bytes) -> None:
        if not isinstance(raw, str):
            return
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        if (direction == "in" and msg.get("t") in ("welcome", "estado")
                and isinstance(msg.get("estado"), dict) and msg["estado"]):
            self.state_revision += 1
            self.state_seen_at = time.monotonic()
        battle_events = msg.get("ev")
        battle_events = battle_events if isinstance(battle_events, list) else []
        if direction == "in" and msg.get("t") == "batalha":
            for e in battle_events:
                if not isinstance(e, dict):
                    continue
                if e.get("k") in ("hunt", "centro"):
                    self.world_generation += 1
                if e.get("k") in ("spawn", "morte") and type(e.get("slot")) is int:
                    slot = e["slot"]
                    self.generations[slot] = self.generations.get(slot, 0) + 1
        if self.expected is None:
            return
        capture = self.expected.get("t") == "ball.throw"
        if (capture and direction == "out" and msg.get("t") == "ball.throw"
                and type(msg.get("slot")) is int and msg["slot"] == self.expected["slot"]):
            # A second request for this slot makes a late receipt ambiguous,
            # even if a user selected a different ball for that second request.
            self.capture_requests += 1
        if direction == "out" and all(type(msg.get(k)) is type(v) and msg.get(k) == v
                                      for k, v in self.expected.items()):
            self.sent = True
        if direction == "in" and self.sent:
            if msg.get("t") == "erro":
                self.error = True
            if msg.get("t") == "batalha":
                if capture:
                    # Retain one correlated receipt, not an unbounded battle log
                    # while a halted action waits for its delayed confirmation.
                    for e in battle_events:
                        if (self.capture_receipt is None and isinstance(e, dict)
                                and e.get("k") == "bola" and not e.get("safari")
                                and all(type(e.get(k)) is int and e[k] == self.expected[k]
                                        for k in ("slot", "ballId"))):
                            self.capture_receipt = dict(e)
                else:
                    self.events.extend(e for e in battle_events if isinstance(e, dict))
            if msg.get("t") == "passe" and msg.get("resgate"):
                self.reply = True

    async def visible(self, selector: str) -> bool:
        return await self.page.locator(selector).is_visible()

    async def absent(self, selector: str) -> bool:
        return not await self.visible(selector)

    async def capture_visible_slots(self) -> list[int]:
        """Observe cards only; menus are dismissed by the normal action plan."""
        return await self.page.locator('#caidos-lista .caido').evaluate_all("""nodes => nodes
            .filter(el => el.isConnected && el.getClientRects().length > 0 && !el.disabled
                && getComputedStyle(el).visibility !== 'hidden'
                && getComputedStyle(el).display !== 'none')
            .map(el => Number(el.dataset.slot)).filter(Number.isInteger)""")

    async def debug_snapshot(self, selector: str | None = None) -> dict:
        """Observe fixed UI signals only; no page text, form values or JS control."""
        return await self.page.evaluate("""selector => {
            const visible = el => !!el && el.getClientRects().length > 0
                && getComputedStyle(el).visibility !== 'hidden'
                && getComputedStyle(el).display !== 'none';
            const shown = q => visible(document.querySelector(q));
            const receivesPointer = el => {
                if (!visible(el)) return false;
                const r = el.getBoundingClientRect();
                const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
                return !!hit && (hit === el || el.contains(hit));
            };
            const targets = selector ? [...document.querySelectorAll(selector)] : [];
            const corpses = [...document.querySelectorAll('#caidos-lista .caido')]
                .filter(visible).map(el => Number(el.dataset.slot)).filter(Number.isInteger);
            return {
                visibility: document.visibilityState,
                modal_open: shown('#modal'),
                map_open: shown('#modal') && shown('#mapa-tela'),
                confirmation_open: shown('#confirmar'),
                community_popup_open: shown('#discord-popup'),
                login_visible: shown('input[type="password"]'),
                visible_corpse_count: corpses.length,
                visible_corpse_slots: corpses.slice(0, 32),
                control: selector ? {selector, count: targets.length,
                    visible: targets.some(visible),
                    receives_pointer: targets.some(receivesPointer),
                    enabled: targets.some(el => visible(el) && !el.disabled
                        && el.getAttribute('aria-disabled') !== 'true')} : null
            };
        }""", selector)

    async def known_location(self) -> bool:
        """Cross-check merged server state with the public client's location HUD."""
        from bot.modes import busy_elsewhere
        s = self.state()
        if not s.welcomed or busy_elsewhere(s) or s.eu.get("torre"):
            return False
        if s.in_center:
            return await self.visible("#centro-barra") and await self.visible("#centro-curar")
        hunt = s.hunt(s.hunt_slug)
        name = str((hunt or {}).get("nome") or "").strip().casefold()
        if not name or not await self.visible("#hud-hunt"):
            return False
        text = (await self.page.locator("#hud-hunt").inner_text()).strip().casefold()
        return text == name or text.startswith(name + " ")

    def close_modal(self, *, map_only=False):
        modal = "#modal:not(.hidden)" + (":has(#mapa-tela)" if map_only else "")
        return InputStep(modal + " #modal-fechar", ActionKind.MENU,
                         skip=lambda: self.absent(modal), commits=False, requires_plan=False)

    def menu(self, name: str):
        selector = "#btn-bolsa" if name == "bolsa" else f'.menu-topo button[data-modal="{name}"]'
        return [self.close_modal(), InputStep(selector, ActionKind.MENU, commits=False)]

    def bag(self, tab: str):
        return [*self.menu("bolsa"), InputStep(f'.mochila-bolso[data-aba="{tab}"]', ActionKind.MENU, commits=False)]

    def automation_changes(self, msg):
        current = self.state().automation
        return [k for k, v in msg.items() if k != "t" and
                (set(v) != set(current.get(k) or []) if isinstance(v, list) else v != current.get(k))]

    def event(self, name: str, **fields) -> bool:
        return any(e.get("k") == name and all(e.get(k) == v for k, v in fields.items()) for e in self.events)

    async def plan(self, msg: dict, valid=lambda: True) -> ActionPlan:
        check_allowed(msg)
        self.expected, self.sent, self.error, self.events, self.reply = dict(msg), False, False, [], False
        self.capture_requests, self.capture_receipt = 0, None
        s = self.state()
        t = msg["t"]
        steps = []
        predicate = None
        reconcile = None
        cleanup = []

        if t == "ball.throw":
            sprite = BALL_SPRITES.get(msg["ballId"])
            if not sprite:
                raise ValueError("no verified UI selector for this ball")
            # The image is the stable ball identity; names/titles are localized.
            ball = f'#caidos-bolas .caidos-bola:has(img[src$="{sprite.split("/")[-1]}"])'
            corpse = f'#caidos-lista .caido[data-slot="{int(msg["slot"])}"]'
            epoch = (self.world_generation, self.generations.get(msg["slot"], 0))
            original_valid = valid
            valid = lambda: (original_valid() and not self.sent and self.capture_requests == 0
                             and epoch == (self.world_generation, self.generations.get(msg["slot"], 0)))
            revision_before_click = self.state_revision
            async def before_throw():
                nonlocal revision_before_click
                revision_before_click = self.state_revision
                return await self.visible(ball + ".on")
            steps = [self.close_modal(), InputStep(ball, ActionKind.MENU,
                         skip=lambda: self.visible(ball + ".on"), commits=False),
                     InputStep(corpse, ensure=before_throw, transient=True,
                               submission_observed=lambda: self.sent or self.capture_requests > 0)]
            async def predicate():
                if not self.sent or self.capture_requests != 1 or self.capture_receipt is None:
                    return False
                # The same selector may already identify a new corpse. Its
                # generation changing also proves the original target is gone.
                return (epoch != (self.world_generation, self.generations.get(msg["slot"], 0))
                        or await self.absent(corpse))
            async def reconcile():
                # Reconcile only the original confirmed throw. Fresh state or an
                # inventory change alone cannot authorize a second attempt.
                if (self.state_revision <= revision_before_click
                        or time.monotonic() - self.state_seen_at > 5):
                    return Outcome.UNKNOWN
                return Outcome.SUCCESS if await predicate() else Outcome.UNKNOWN
        elif t == "team.active":
            target = f'#time .poke-linha[data-id="{token(msg["pokemonId"])}"]'
            # Click the name to avoid nested buttons which remove/move a pokemon.
            steps = [self.close_modal(), InputStep(target + " .pl-nome")]
            async def predicate():
                return self.state().eu.get("activeId") == msg["pokemonId"] and await self.visible(target + ".ativo")
        elif t == "hunt.select":
            hunt = s.hunt(msg["slug"])
            if not hunt:
                raise ValueError("hunt no longer exists")
            region = token(hunt.get("regiao") or hunt.get("area") or "kanto")
            target = f'#mapa-tela .marcador[data-slug="{token(msg["slug"])}"]'
            revision_before_click = self.state_revision
            async def before_navigation():
                nonlocal revision_before_click
                revision_before_click = self.state_revision
                return True
            steps = [*self.menu("mapa"), InputStep(f'#f-regiao [data-regiao="{region}"]', ActionKind.MENU, commits=False),
                     InputStep('#mapa-modo [data-modo="mapa"]', ActionKind.MENU, commits=False),
                     InputStep("#f-mapa", ActionKind.MENU, "text", "", commits=False),
                     InputStep(target, ensure=before_navigation)]
            # A combat lock can invalidate the route after opening the map.
            # Close that map on every completed/aborted route, while active.
            cleanup = [self.close_modal(map_only=True)]
            async def predicate():
                return self.state().hunt_slug == msg["slug"] and not self.state().in_center and await self.absent("#modal:not(.hidden)")
            async def reconcile():
                # A client-side combat lock can swallow the click without sending
                # hunt.select or an error. A delayed reply can also miss the deadline.
                # Only this free navigation action may recover from fresh, matching
                # state and UI. The mode task retains its normal retry backoff.
                if (self.state_revision <= revision_before_click
                        or time.monotonic() - self.state_seen_at > 5
                        or not await self.known_location()):
                    return Outcome.UNKNOWN
                if self.state().hunt_slug == msg["slug"] and not self.state().in_center:
                    return Outcome.SUCCESS
                return Outcome.REPLAN
        elif t == "centro.ir":
            steps = [self.close_modal(), InputStep("#ir-centro")]
            async def predicate():
                return self.state().in_center and await self.visible("#centro-barra")
        elif t == "centro.curar":
            steps = [self.close_modal(), InputStep("#centro-curar")]
            async def predicate():
                return (self.event("curado") or self.event("joy")) and await self.visible("#centro-curar")
        elif t == "passe.resgatar":
            steps = [*self.menu("passe"), InputStep("#ps-resgatar")]
            async def predicate():
                return self.reply and await self.absent("#ps-resgatar")
        elif t in ("prey.roletar", "prey.escolher"):
            if msg["cartela"] != 0:
                raise ValueError("only the first free Prey card has a verified route")
            card = '#pry .pry-cartela[data-cartela="0"]'
            steps = self.bag("prey")
            async def same_day():
                return await self.page.locator("#pry").get_attribute("data-dia") == msg["dia"]
            if t == "prey.roletar":
                steps.append(InputStep(card + " .pry-girar", ensure=same_day))
                async def predicate():
                    return self.event("preyRoletou") and await self.visible(card + ".rolada .pry-quad-pokemon.escolhivel")
            else:
                steps += [InputStep(card + f' .pry-c-pk[data-pk="{token(msg["pk"])}"]', commits=False),
                          InputStep("#confirmar:has(.pry-esc) #confirmar-sim", ActionKind.RESULT, ensure=same_day)]
                async def predicate():
                    return self.event("preyEscolheu") and await self.visible(card + ".completa")
        elif t == "chocadeira.colocar":
            if msg["ovo"] not in ("p2", "p3", "p4", "shiny") or type(msg["slot"]) is not int or msg["slot"] < 0:
                raise ValueError("unsupported incubator/egg")
            slot = f'.chc-grade > .chc-slot:nth-child({msg["slot"] + 1})'
            steps = [*self.bag("chocadeira"), InputStep(slot + f'.livre .chc-por.pot-{msg["ovo"]}')]
            async def predicate():
                return self.event("ovoColocado") and await self.visible(slot + ".ocupado")
        elif t == "shop.buy":
            category = "bolas" if msg["kind"] == "ball" else None
            if category is None:
                item = next((x for x in DEFAULT_ITEMS if x["id"] == msg["id"]), None)
                if not item:
                    raise ValueError("no verified NPC category for this item")
                category = "revives" if item["category"] == "revive" else "pocoes"
            # Category ordering is explicit in the verified CATEGORIAS_COMPRA array.
            index = {"bolas": 1, "pocoes": 2, "revives": 3}[category]
            key = ("b" if msg["kind"] == "ball" else "i") + str(msg["id"])
            card = f'#mk-corpo .mk-card[data-chave="{key}"]'
            before = (s.balls if msg["kind"] == "ball" else s.items).get(msg["id"], 0)
            async def quantity_matches():
                return await self.page.locator(card + " .mk-qtd input").input_value() == str(msg["qty"])
            steps = [*self.menu("market"), InputStep('#mk-modos [data-aba="compra"]', ActionKind.MENU, commits=False),
                     InputStep(f'#mk-corpo .mk-lado .mk-cat:nth-of-type({index})', ActionKind.MENU, commits=False),
                     InputStep(card + " .mk-qtd input", ActionKind.MENU, "text", str(msg["qty"]), commits=False),
                     InputStep(card + " .mk-pal-comprar", ensure=quantity_matches, refreshable=True)]
            async def predicate():
                value = await self.page.locator(card + " .mk-tem").get_attribute("data-tem")
                return value is not None and int(value) > before and self.event("compra")
        elif t == "auto.set":
            # Each control sends one complete packet. BrowserSession waits for each
            # partial change before recomputing the remaining controls.
            selectors = {"autoPotion": "#auto-potion", "autoRevive": "#auto-revive",
                         "autoVoltarHunt": "#auto-voltar-hunt"}
            changes = self.automation_changes(msg)
            if not changes:
                raise ValueError("automation already matches")
            field = changes[0]
            desired = msg[field]
            if field in selectors:
                selector = selectors[field]
                async def unchanged():
                    return await self.page.locator(selector).is_checked() != desired
                steps = [self.close_modal(), InputStep(selector, ensure=unchanged)]
                async def predicate():
                    return self.state().automation.get(field) == desired and await self.page.locator(selector).is_checked() == desired
            elif field in ("potionIds", "reviveIds"):
                current = list(s.automation.get(field) or [])
                item_id = next(iter(set(current) ^ set(desired)))
                item = ITEM_DB.items.get(item_id) or next((x for x in DEFAULT_ITEMS if x["id"] == item_id), {})
                sprite = item.get("icon_rel")
                if not sprite:
                    # The already loaded public item icon catalog is the authority.
                    sprite = ITEM_DB.icons.get(item_id) if hasattr(ITEM_DB, "icons") else None
                if not isinstance(sprite, str) or not re.fullmatch(r"[\w./-]+", sprite):
                    raise ValueError(f"no verified item icon for {item_id}")
                host = "#auto-potion-opts" if field == "potionIds" else "#auto-revive-opts"
                selector = host + f' .auto-chip:has(img[src$="{sprite.split("/")[-1]}"])'
                adding = item_id not in current
                desired = current + [item_id] if adding else [x for x in current if x != item_id]
                async def unchanged():
                    return await self.visible(selector + ".on") != adding
                steps = [self.close_modal(), InputStep(selector, ensure=unchanged)]
                async def predicate():
                    return self.state().automation.get(field) == desired and await self.visible(selector + ".on") == adding
            elif field == "hpLimiar":
                percent = round(float(desired) * 100)
                if not 10 <= percent <= 100 or percent % 10 or abs(percent / 100 - desired) > 1e-8:
                    raise ValueError("the UI HP slider only supports 10%, 20%, ... 100%")
                selector = "#auto-limiar .auto-limiar-barra"
                previous = int(await self.page.locator(selector).input_value(timeout=1000))
                if percent == previous:
                    raise ValueError("UI and server HP thresholds disagree; wait for state refresh")
                increasing = percent > previous
                desired = (previous + (10 if increasing else -10)) / 100
                async def unchanged():
                    return await self.page.locator(selector).input_value() == str(previous)
                steps = [self.close_modal(), InputStep(selector, method="press",
                                                      value="ArrowRight" if increasing else "ArrowLeft", ensure=unchanged)]
                async def predicate():
                    return self.state().automation.get(field) == desired and await self.page.locator(selector).input_value() == str(round(desired * 100))
            else:
                raise ValueError(f"automation field {field} has no verified UI route")
            self.expected = {"t": "auto.set", field: desired}
        else:
            raise ValueError(f"no verified UI route for {t}")

        async def outcome():
            if self.error:
                return Outcome.FAILURE
            if self.sent and await predicate():
                return Outcome.SUCCESS
            return Outcome.WAIT

        # This observed community invitation only hides on close; it sends no game action.
        steps.insert(0, InputStep("#discord-popup-fechar", ActionKind.MENU,
                                  skip=lambda: self.absent("#discord-popup:not(.hidden)"),
                                  commits=False, requires_plan=False))
        return ActionPlan(t, json.dumps(msg, sort_keys=True), steps, outcome, valid, reconcile, cleanup,
                          min_interval_s=CAPTURE_MIN_INTERVAL_S if t == "ball.throw" else 0)
