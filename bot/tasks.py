"""Tarefas da fase 2 (estoque, automações do jogo e bônus diários) e a base de todas as tarefas.

Os modos de objetivo (fase 3) ficam em bot/modes.py.

Cada tarefa roda a cada tique do motor (bot/engine.py) e faz no máximo uma ação por tique.
Depois de agir, espera a confirmação no estado do jogo antes de agir de novo; se o jogo
recusar ou não confirmar, espera cada vez mais antes de tentar outra vez.
As decisões ficam em funções puras (plan_purchases, automation_patch, choose_prey_species...)
para serem testadas sem o jogo.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Awaitable, Callable

from bot.api import GameApi
from bot.restock import SupplyDemand, adaptive_demands
from core.config import GameAutomationConfig, InstanceConfig, StockConfig
from core.fileio import write_text_atomic
from core.state import GameState
from game import calendar
from game.catalog import EGGS, MAX_PER_ORDER, ShopEntry

log = logging.getLogger(__name__)

CONFIRM_TIMEOUT_S = 20.0
MAX_BACKOFF_S = 30 * 60.0


@dataclass
class Ctx:
    state: GameState
    cfg: InstanceConfig
    api: GameApi
    shop: list[ShopEntry]
    now: float          # relógio monotônico (s)
    server_ms: float    # hora do servidor (ms)
    log: Callable[[str], None]
    ranking: list = field(default_factory=list)   # bot.planner.Choice, a melhor primeiro
    capture_affordable: Callable[[int], bool] | None = None
    ranking_age_s: float = 0.0
    stock_demands: dict[str, SupplyDemand] = field(default_factory=dict)
    capture_visible_slots: Callable[[], Awaitable[list[int] | None]] | None = None
    clock: Callable[[], float] | None = None


def fmt(n: float | int | None) -> str:
    return f"{int(n or 0):,}".replace(",", ".")


class Task:
    key = ""
    label = ""

    def __init__(self) -> None:
        self.status = "aguardando o jogo"
        self.retry_at = 0.0
        self.failures = 0
        self.pending_until = 0.0

    def enabled(self, cfg: InstanceConfig) -> bool:
        return True

    def disabled_text(self, cfg: InstanceConfig) -> str:
        return "desligado"

    async def run(self, ctx: Ctx) -> None:
        raise NotImplementedError

    # ---- respostas do jogo ----
    def on_events(self, events: list[dict], ctx_log: Callable[[str], None]) -> None:
        pass

    def on_message(self, msg: dict, ctx_log: Callable[[str], None]) -> None:
        pass

    def on_error(self, chave: str, texto: str, now: float) -> None:
        self.pending_until = 0.0
        self.fail(now, f"o jogo recusou: {texto or chave}")

    # ---- utilidades ----
    def fail(self, now: float, status: str) -> None:
        self.failures += 1
        self.retry_at = now + min(MAX_BACKOFF_S, 60.0 * 2 ** (self.failures - 1))
        self.status = status

    def ok(self) -> None:
        self.failures = 0
        self.pending_until = 0.0

    def waiting_confirmation(self, now: float) -> bool:
        return self.pending_until > now


# =====================================================================================
# Estoque
# =====================================================================================
@dataclass
class Order:
    entry: ShopEntry
    qty: int
    cost: int


def plan_purchases(shop: list[ShopEntry], stock: StockConfig, balls: dict[int, int], items: dict[int, int],
                   gold: int, spent_last_hour: int = 0, filling: set[str] | None = None,
                   skip: set[str] | None = None, demands: dict[str, SupplyDemand] | None = None,
                   last_buy: dict[str, float] | None = None, now: float = 0.0) -> tuple[list[Order], list[str]]:
    """Compras que as regras pedem agora, cabendo no ouro (menos a reserva) e no teto por hora.

    Uma regra dispara quando a quantidade fica abaixo de `below` e compra até chegar em
    `target` (pode levar mais de um pedido, cada um com no máximo 9.999). `filling` guarda
    as regras que já dispararam e ainda não chegaram no alvo.
    Devolve (pedidos, avisos).
    """
    if not stock.enabled:
        return [], ["reposição desligada"]
    filling = filling if filling is not None else set()
    skip = skip or set()
    demands = adaptive_demands(stock, {}) if demands is None else demands
    last_buy = last_buy or {}
    if stock.adaptive.enabled:
        def priority(entry):
            d = demands.get(entry.key)
            have = (balls if entry.kind == "ball" else items).get(entry.id, 0)
            urgent = bool(d and have <= d.emergency_below)
            runway = (have * 60 / d.rate_h if d and d.rate_h else
                      have / max(1, d.below) * stock.adaptive.reorder_minutes if d else float('inf'))
            return (0 if urgent else 1, 0 if urgent and entry.category in ("heal", "revive") else 1, runway)
        shop = sorted(shop, key=priority)
    budget = max(0, int(gold or 0) - stock.gold_reserve)
    if stock.max_spend_per_hour:
        budget = min(budget, max(0, stock.max_spend_per_hour - spent_last_hour))
    orders: list[Order] = []
    notes: list[str] = []
    for entry in shop:
        rule = stock.rule(entry.kind, entry.id)
        if rule is None or not rule.enabled or entry.key in skip:
            filling.discard(entry.key)
            continue
        have = (balls if entry.kind == "ball" else items).get(entry.id, 0)
        demand = demands.get(entry.key)
        below = demand.below if demand else rule.below
        target = demand.target if demand else max(rule.target, rule.below)
        if demand and have >= below:
            # A partial but useful batch ends this trip. Reopen only when the
            # trigger is crossed again, rather than topping up after every use.
            filling.discard(entry.key)
            continue
        if have < below:
            filling.add(entry.key)
        if entry.key not in filling:
            continue
        if have >= target:
            filling.discard(entry.key)
            continue
        urgent = bool(demand and have <= demand.emergency_below)
        if demand and not urgent and now - last_buy.get(entry.key, -1e12) < stock.adaptive.cooldown_minutes * 60:
            notes.append(f"aguardando intervalo de reposição de {entry.name}")
            continue
        if budget <= 0 and not orders:
            if int(gold or 0) <= stock.gold_reserve:
                notes.append(f"reserva bloqueia reposição de {entry.name}: saldo {fmt(gold)}, "
                             f"reserva {fmt(stock.gold_reserve)}")
            else:
                notes.append(f"teto de {fmt(stock.max_spend_per_hour)} ouro/h atingido")
            break
        qty = min(target - have, MAX_PER_ORDER, budget // entry.price if entry.price > 0 else 0)
        batch = min(target - have, MAX_PER_ORDER, demand.minimum_batch) if demand else 1
        if demand and not urgent and qty < batch:
            notes.append(f"aguardando lote de {fmt(batch)} {entry.name} ({fmt(batch * entry.price)} ouro)")
            break  # save the surplus for the most urgent supply instead of starving it
        if qty <= 0:
            notes.append(f"sem ouro para {entry.name}")
            continue
        cost = qty * entry.price
        orders.append(Order(entry, qty, cost))
        budget -= cost
    return orders, notes


@dataclass
class PendingBuy:
    entry: ShopEntry
    before: int       # quantidade na mochila quando a compra saiu
    qty: int
    cost: int         # custo estimado (preço da loja × qtd)
    sent_at: float
    deadline: float


def _int(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


class StockTask(Task):
    key = "stock"
    label = "Estoque"
    MAX_FAILS_PER_ITEM = 3

    def __init__(self, spend_path: Path | None = None, wall_clock: Callable[[], float] = time.time) -> None:
        super().__init__()
        self.filling: set[str] = set()
        self.spend_log: list[tuple[float, int]] = []    # (relógio do motor, ouro gasto)
        self._pending: PendingBuy | None = None
        self._item_fails: dict[str, int] = {}
        self._skip_until: dict[str, float] = {}
        self._last_buy: dict[str, float] = {}
        self._unit_price: dict[str, int] = {}           # maior preço por unidade que o jogo já cobrou
        # o gasto da última hora vai para o disco: reiniciar o app não zera o teto por hora
        self._spend_path = spend_path
        self._wall = wall_clock
        self._spend_loaded = spend_path is None
        self._last_now: float | None = None

    def enabled(self, cfg: InstanceConfig) -> bool:
        return cfg.stock.enabled and any(r.enabled for r in cfg.stock.rules)

    def disabled_text(self, cfg: InstanceConfig) -> str:
        return "nenhuma regra ativa" if cfg.stock.enabled else "desligado"

    def spent_last_hour(self, now: float) -> int:
        self.spend_log = [(t, c) for t, c in self.spend_log if now - t < 3600]
        return sum(c for _, c in self.spend_log)

    def priced_shop(self, shop: list[ShopEntry]) -> list[ShopEntry]:
        """A loja com o preço real quando o jogo já cobrou mais do que a tabela diz."""
        return [replace(e, price=self._unit_price[e.key]) if self._unit_price.get(e.key, 0) > e.price else e
                for e in shop]

    def plan(self, shop, stock, balls, items, gold, now, demands=None, *, mutate=True):
        if not self._spend_loaded:
            self._load_spend(now)
        return plan_purchases(self.priced_shop(shop), stock, balls, items, gold,
            self.spent_last_hour(now), self.filling if mutate else set(self.filling),
            {k for k, t in self._skip_until.items() if t > now}, demands, self._last_buy, now)

    @staticmethod
    def _rose_enough(p: PendingBuy, balls: dict[int, int], items: dict[int, int]) -> bool:
        # Só a quantidade "mudou" não basta: usar poção ou jogar bola também muda.
        # A compra entrou quando subiu pelo menos metade do pedido.
        have = (balls if p.entry.kind == "ball" else items).get(p.entry.id, 0)
        return have - p.before >= max(1, (p.qty + 1) // 2)

    async def run(self, ctx: Ctx) -> None:
        self._last_now = ctx.now
        if not self._spend_loaded:
            self._load_spend(ctx.now)
        balls, items = ctx.state.balls, ctx.state.items
        p = self._pending
        if p is not None:
            if self._rose_enough(p, balls, items):
                self._confirm(p, None, ctx.log)
            elif ctx.now < p.deadline:
                return
            else:
                self._pending = None
                key = p.entry.key
                fails = self._item_fails[key] = self._item_fails.get(key, 0) + 1
                if fails >= self.MAX_FAILS_PER_ITEM:
                    self._skip_until[key] = ctx.now + MAX_BACKOFF_S
                    ctx.log(f"estoque: a compra de {p.entry.name} não confirmou {fails} vezes; pausando este item por 30 min")
                self.fail(ctx.now, f"a compra de {p.entry.name} não confirmou; tento de novo mais tarde")
                return
        orders, notes = self.plan(ctx.shop, ctx.cfg.stock, balls, items,
                                  ctx.state.gold or 0, ctx.now, ctx.stock_demands or None)
        if not orders:
            hour_cap = ctx.cfg.stock.max_spend_per_hour
            if hour_cap and self.spent_last_hour(ctx.now) >= hour_cap:
                self.status = f"teto de {fmt(hour_cap)} ouro/h atingido"
            elif notes:
                self.status = notes[0] + (f" (reserva {fmt(ctx.cfg.stock.gold_reserve)})"
                                         if ctx.cfg.stock.gold_reserve and 'reserva' not in notes[0] else "")
            else:
                self.status = "em dia"
            return
        o = orders[0]
        have = (balls if o.entry.kind == "ball" else items).get(o.entry.id, 0)
        if await ctx.api.buy(o.entry.kind, o.entry.id, o.qty):
            self._pending = PendingBuy(o.entry, have, o.qty, o.cost, ctx.now, ctx.now + CONFIRM_TIMEOUT_S)
            self._last_buy[o.entry.key] = ctx.now
            self.spend_log.append((ctx.now, o.cost))
            self._save_spend(ctx.now)
            self.status = f"comprando {fmt(o.qty)} {o.entry.name} ({fmt(o.cost)} ouro)"
            ctx.log(f"estoque: {o.entry.name} {fmt(have)} → comprando {fmt(o.qty)} por {fmt(o.cost)} ouro")
        else:
            self.fail(ctx.now, f"não consegui enviar a compra de {o.entry.name}; tento de novo mais tarde")

    def on_events(self, events: list[dict], ctx_log: Callable[[str], None]) -> None:
        for e in events:
            p = self._pending
            if p is None or not isinstance(e, dict) or e.get("k") != "compra":
                continue
            nome = str(e.get("nome") or "").strip().lower()
            if nome == p.entry.name.lower() or _int(e.get("qtd")) == p.qty:
                self._confirm(p, e, ctx_log)

    def _confirm(self, p: PendingBuy, event: dict | None, log_fn: Callable[[str], None]) -> None:
        self._pending = None
        self._item_fails.pop(p.entry.key, None)
        self.ok()
        if event is None:
            return
        qtd, gasto = _int(event.get("qtd")), _int(event.get("gasto"))
        if qtd <= 0 or gasto <= 0:
            return
        # o teto por hora passa a contar o que o jogo cobrou de verdade, não a estimativa
        for i, (t, c) in enumerate(self.spend_log):
            if t == p.sent_at and c == p.cost:
                self.spend_log[i] = (t, gasto)
                break
        unit = -(-gasto // qtd)
        if unit > p.entry.price:
            self._unit_price[p.entry.key] = max(unit, self._unit_price.get(p.entry.key, 0))
            log_fn(f"estoque: {p.entry.name} custou {fmt(unit)} por unidade (a tabela dizia {fmt(p.entry.price)}); "
                   "usando o preço real daqui em diante")
        if self._last_now is not None:
            self._save_spend(self._last_now)

    def on_error(self, chave: str, texto: str, now: float) -> None:
        self._pending = None
        super().on_error(chave, texto, now)

    # ---- gasto da última hora no disco ----
    def _load_spend(self, now: float) -> None:
        self._spend_loaded = True
        try:
            raw = json.loads(self._spend_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            log.warning("gasto da última hora ilegível %s: %s", self._spend_path, exc)
            return
        offset = self._wall() - now
        for key, stamp in ((raw.get("last_buy") or {}) if isinstance(raw, dict) else {}).items():
            try:
                self._last_buy[key] = min(float(stamp) - offset, now)
            except (ValueError, TypeError):
                continue
        for item in (raw.get("gastos") if isinstance(raw, dict) else None) or []:
            try:
                t, c = float(item[0]) - offset, int(item[1])
            except (TypeError, ValueError, IndexError):
                continue
            if now - t < 3600:
                self.spend_log.append((min(t, now), c))

    def _save_spend(self, now: float) -> None:
        if self._spend_path is None:
            return
        self.spent_last_hour(now)  # tira o que já passou de 1 h
        offset = self._wall() - now
        data = {"gastos": [[round(t + offset, 3), c] for t, c in self.spend_log],
                "last_buy": {k: round(t + offset, 3) for k, t in self._last_buy.items()}}
        try:
            write_text_atomic(self._spend_path, json.dumps(data))
        except OSError as exc:
            log.warning("não salvou o gasto da última hora: %s", exc)


# =====================================================================================
# Automações do próprio jogo (auto.set)
# =====================================================================================
def _merge_ids(wanted: list[int], current: list | None, known: set[int]) -> list[int]:
    """Lista nova para o jogo: mantém a ordem atual, tira os conhecidos desmarcados,
    acrescenta os marcados que faltam e preserva ids que o bot não conhece."""
    cur = [int(x) for x in (current or []) if isinstance(x, (int, float, str)) and str(x).lstrip("-").isdigit()]
    want = set(int(x) for x in wanted)
    out = [x for x in cur if x in want or x not in known]
    out += [x for x in wanted if x not in out]
    return out


def automation_patch(desired: GameAutomationConfig, current: dict | None,
                     known_potions: set[int], known_revives: set[int]) -> dict:
    cur = current or {}
    patch: dict = {}
    if bool(cur.get("autoPotion")) != desired.auto_potion:
        patch["autoPotion"] = desired.auto_potion
    potions = _merge_ids(desired.potion_ids, cur.get("potionIds"), known_potions)
    if set(potions) != set(cur.get("potionIds") or []):
        patch["potionIds"] = potions
    hp = cur.get("hpLimiar")
    if not isinstance(hp, (int, float)) or abs(hp - desired.hp_threshold) > 0.005:
        patch["hpLimiar"] = round(desired.hp_threshold, 2)
    if bool(cur.get("autoRevive")) != desired.auto_revive:
        patch["autoRevive"] = desired.auto_revive
    revives = _merge_ids(desired.revive_ids, cur.get("reviveIds"), known_revives)
    if set(revives) != set(cur.get("reviveIds") or []):
        patch["reviveIds"] = revives
    if bool(cur.get("autoVoltarHunt")) != desired.auto_return_hunt:
        patch["autoVoltarHunt"] = desired.auto_return_hunt
    return patch


class AutomationTask(Task):
    key = "automation"
    label = "Automações do jogo"

    def enabled(self, cfg: InstanceConfig) -> bool:
        return cfg.automation.manage

    def disabled_text(self, cfg: InstanceConfig) -> str:
        return "o bot não mexe (fica como está no jogo)"

    async def run(self, ctx: Ctx) -> None:
        current = ctx.state.automation
        if not current:
            return
        known_p = {e.id for e in ctx.shop if e.category == "heal"}
        known_r = {e.id for e in ctx.shop if e.category == "revive"}
        patch = automation_patch(ctx.cfg.automation, current, known_p, known_r)
        if not patch:
            self.ok()
            self.status = "em dia"
            return
        if self.waiting_confirmation(ctx.now):
            return
        if self.pending_until:  # já enviou e o jogo não mudou
            self.pending_until = 0.0
            self.fail(ctx.now, "o jogo não aplicou a mudança; tentando de novo mais tarde")
            ctx.log(f"automações: o jogo não aplicou {sorted(patch)}")
            return
        if await ctx.api.set_automation(current, patch):
            self.pending_until = ctx.now + CONFIRM_TIMEOUT_S
            self.status = "ajustando " + ", ".join(sorted(patch))
            ctx.log(f"automações: ajustando {patch}")
        else:
            self.fail(ctx.now, "não consegui enviar o ajuste; tento de novo mais tarde")


# =====================================================================================
# Passe de Batalha
# =====================================================================================
class PasseTask(Task):
    key = "passe"
    label = "Passe de Batalha"

    def enabled(self, cfg: InstanceConfig) -> bool:
        return cfg.bonuses.passe

    async def run(self, ctx: Ctx) -> None:
        if (ctx.state.level or 0) < calendar.PASSE_NIVEL_MIN:
            self.status = f"libera no Nv {calendar.PASSE_NIVEL_MIN}"
            self.retry_at = ctx.now + 600
            return
        st = calendar.passe_status(ctx.state.eu.get("passe"), ctx.server_ms)
        if st["claimed_today"] and not st["vip_pending"]:
            self.ok()
            self.status = f"resgatado hoje (dia {st['degrau']}/{calendar.PASSE_DIAS})"
            return
        if self.waiting_confirmation(ctx.now):
            return
        if self.pending_until:
            self.pending_until = 0.0
            self.fail(ctx.now, "o resgate não confirmou; tentando de novo mais tarde")
            return
        if await ctx.api.claim_passe():
            self.pending_until = ctx.now + CONFIRM_TIMEOUT_S
            self.status = f"resgatando o dia {st['degrau']}"
            ctx.log(f"Passe: resgatando o dia {st['degrau']}")
        else:
            self.fail(ctx.now, "não consegui enviar o resgate; tento de novo mais tarde")

    def on_message(self, msg: dict, ctx_log) -> None:
        if msg.get("t") == "passe" and isinstance(msg.get("resgate"), dict):
            r = msg["resgate"]
            ctx_log(f"Passe: dia {r.get('degrau', '?')} resgatado")


# =====================================================================================
# Prey
# =====================================================================================
PREY_VALUES = {"dano": (10, 20, 30, 40, 50), "defesa": (10, 20, 30, 40, 50),
               "captura": (2, 4, 6, 8, 10), "spawn": (1, 2, 3, 4, 5)}
PREY_LABELS = {"dano": "dano", "defesa": "defesa", "captura": "captura", "spawn": "spawn extra"}


def prey_card(automation: dict | None, day_key: str, index: int = 0) -> dict | None:
    """A cartela de hoje (None se o dia virou ou ainda não rolou)."""
    prey = (automation or {}).get("prey") or {}
    if prey.get("dia") != day_key:
        return None
    cards = prey.get("cartelas") or []
    c = cards[index] if index < len(cards) else None
    return c if isinstance(c, dict) else None


def prey_effect_text(card: dict, species_name: Callable[[int], str]) -> str:
    bonus, est = card.get("bonus"), int(card.get("est") or 0)
    vals = PREY_VALUES.get(bonus, ())
    v = vals[est - 1] if 1 <= est <= len(vals) else 0
    unit = "" if bonus == "spawn" else "%"
    return f"+{v}{unit} {PREY_LABELS.get(bonus, bonus)} em {species_name(card.get('pk'))} ({est}★)"


def choose_prey_species(options: list[int], state: GameState) -> int | None:
    """Prioridade: espécie da hunt atual → a que aparece na hunt de nível mais alto
    que o time já aguenta → a primeira da lista."""
    if not options:
        return None
    opts = [int(x) for x in options]
    hunt = state.hunt(state.hunt_slug)
    here = {int(e["pokeId"]) for e in (hunt or {}).get("especies") or [] if e.get("pokeId") is not None}
    for pk in opts:
        if pk in here:
            return pk
    team_levels = [p.get("level") or 0 for p in state.team] or [state.level or 0]
    reach = max(team_levels)
    best: tuple[int, int] | None = None   # (nível da hunt, pk)
    for h in state.hunts:
        lvl = h.get("nivel")
        if not isinstance(lvl, (int, float)) or lvl > reach:
            continue
        for e in h.get("especies") or []:
            pk = e.get("pokeId")
            if pk in opts and (best is None or lvl > best[0]):
                best = (int(lvl), int(pk))
    return best[1] if best else opts[0]


class PreyTask(Task):
    key = "prey"
    label = "Prey"

    def __init__(self) -> None:
        super().__init__()
        self._sent_stage: str | None = None

    def enabled(self, cfg: InstanceConfig) -> bool:
        return cfg.bonuses.prey_free

    def ok(self) -> None:
        super().ok()
        self._sent_stage = None

    async def run(self, ctx: Ctx) -> None:
        day = calendar.prey_day_key(ctx.server_ms)
        card = prey_card(ctx.state.automation, day)
        if card and card.get("bonus") and card.get("pk") is not None:
            stage = "done"
        elif card and card.get("bonus"):
            stage = "choose"
        else:
            stage = "roll"
        if self._sent_stage and stage != self._sent_stage:
            self.ok()  # o jogo confirmou a etapa enviada
        if stage == "done":
            self.status = "ativo: " + prey_effect_text(card, ctx.state.species_name)
            return
        if self.waiting_confirmation(ctx.now):
            return
        if self.pending_until:
            self.pending_until = 0.0
            self._sent_stage = None
            self.fail(ctx.now, "o Prey não confirmou; tentando de novo mais tarde")
            return
        if stage == "roll":
            if await ctx.api.prey_roll_free(0, day):
                self.pending_until = ctx.now + CONFIRM_TIMEOUT_S
                self._sent_stage = stage
                self.status = "roletada grátis"
                ctx.log("Prey: roletada grátis do dia")
            else:
                self.fail(ctx.now, "não consegui enviar a roletada; tento de novo mais tarde")
            return
        pk = choose_prey_species(card.get("lista") or [], ctx.state)
        if pk is None:
            self.status = "sem opções na cartela"
            return
        if await ctx.api.prey_choose(0, day, pk):
            self.pending_until = ctx.now + CONFIRM_TIMEOUT_S
            self._sent_stage = stage
            self.status = f"escolhendo {ctx.state.species_name(pk)}"
            ctx.log(f"Prey: escolhendo {ctx.state.species_name(pk)} ({PREY_LABELS.get(card.get('bonus'), '')})")
        else:
            self.fail(ctx.now, "não consegui enviar a escolha; tento de novo mais tarde")


# =====================================================================================
# Chocadeira
# =====================================================================================
def incubator_slots(eu: dict) -> tuple[int, set[int]]:
    """(chocadeiras liberadas, slots ocupados)."""
    choc = eu.get("chocadeira") or (eu.get("automation") or {}).get("chocadeira") or {}
    total = int(choc.get("total") or 1)
    used = {int(o.get("slot")) for o in choc.get("ovos") or [] if isinstance(o, dict) and o.get("slot") is not None}
    return total, used


def incubator_plan(eu: dict, shiny_item_id: int | None = None) -> tuple[int, str, str] | str:
    """(slot, ovo, nome) para colocar agora, ou o motivo de não colocar."""
    total, used = incubator_slots(eu)
    free = next((s for s in range(total) if s not in used), None)
    items = eu.get("items") or {}
    egg = None
    for e in EGGS:
        item_id = shiny_item_id if (e["ovo"] == "shiny" and shiny_item_id) else e["item"]
        if int(items.get(str(item_id), items.get(item_id, 0)) or 0) > 0:
            egg = e
            break
    if egg is None:
        return f"sem ovos na mochila ({len(used)}/{total} chocando)"
    if free is None:
        return f"chocadeiras cheias ({len(used)}/{total})"
    return free, egg["ovo"], egg["nome"]


class IncubatorTask(Task):
    key = "incubator"
    label = "Chocadeira"

    def __init__(self) -> None:
        super().__init__()
        self._used_before = 0

    def enabled(self, cfg: InstanceConfig) -> bool:
        return cfg.bonuses.incubator

    async def run(self, ctx: Ctx) -> None:
        shiny_id = (ctx.state.catalogs.get("ovoShiny") or {}).get("ovoItemId")
        _, used = incubator_slots(ctx.state.eu)
        if self.pending_until and len(used) > self._used_before:
            self.ok()  # o ovo entrou
        plan = incubator_plan(ctx.state.eu, shiny_id)
        if self.waiting_confirmation(ctx.now):
            return
        if isinstance(plan, str):
            self.ok()
            self.status = plan
            return
        if self.pending_until:
            self.pending_until = 0.0
            self.fail(ctx.now, "o ovo não entrou; tentando de novo mais tarde")
            return
        slot, ovo, nome = plan
        if await ctx.api.place_egg(slot, ovo):
            self._used_before = len(used)
            self.pending_until = ctx.now + CONFIRM_TIMEOUT_S
            self.status = f"colocando {nome}"
            ctx.log(f"Chocadeira: colocando {nome} na chocadeira {slot + 1}")
        else:
            self.fail(ctx.now, "não consegui enviar o ovo; tento de novo mais tarde")

    def on_events(self, events: list[dict], ctx_log) -> None:
        for e in events:
            if e.get("k") == "ovoColocado":
                self.ok()
            elif e.get("k") == "ovoChocou":
                p = e.get("pokemon") or {}
                ctx_log(f"Chocadeira: chocou {'✨ ' if p.get('shiny') else ''}{p.get('nome') or 'um ovo'}")


def default_tasks(spend_path: Path | None = None) -> list[Task]:
    # Ordem de prioridade dentro de um tique.
    # importa aqui: capture e modes usam Task e Ctx deste módulo
    from bot.capture import CaptureTask
    from bot.modes import ModeTask
    return [CaptureTask(), AutomationTask(), ModeTask(), PasseTask(), PreyTask(), IncubatorTask(),
            StockTask(spend_path)]
