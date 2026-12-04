"""Captura (fase 4): uma bola em cada corpo de selvagem que vale a pena.

Protocolo confirmado na gravação de 02/12/2026:
- `spawn {slot, speciesId, nome, level}` diz qual espécie está em cada slot da onda.
- `morte {quem: "selvagem", slot, nome}` deixa um corpo no campo por 30 s.
- `ball.throw {ballId, slot}` → `bola {slot, sucesso, chance, shiny}` e logo depois
  `capturado {pokemon}` ou `fugiu` (esses dois sem slot). Um arremesso por corpo: errou, o corpo some.
- Arremessos com menos de ~1,2 s entre si são ignorados pelo servidor sem resposta.
- O shiny é sorteado no arremesso (1 em 24.000), antes de saber se a bola fecha. Não existe
  corpo shiny para escolher: caçar shiny é arremessar em todo corpo.

Alvos:
- "missing": só espécies com menos de `until_count` capturas na Pokédex (no modo Hunt vale
  também o "capturas para concluir" da hunt, para a hunt poder terminar).
- "all": todo corpo (caça shiny / IV).
- "species": só as espécies escolhidas (opcional: até ter `until_count` capturas de cada).

Regras: os Termos do jogo (seção 5, Automação) permitem automação que siga as mesmas regras de
quem joga na mão. Esta tarefa respeita os limites do jogo: uma bola por corpo, um arremesso por
tique, nada com a automação VIP do jogo ligada. A captura vem desligada por padrão.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable

from bot.tasks import Ctx, Task
from core.config import CaptureConfig, InstanceConfig
from core.state import GameState

CORPSE_S = 27.0        # o corpo dura 30 s no jogo; folga para o tique de 3 s
RESULT_WAIT_S = 5.0    # sem `bola` nesse tempo, o arremesso foi ignorado
MAX_ATTEMPTS = 2       # arremessos por corpo quando o servidor não responde
CAUGHT_HOLD_S = 6.0    # depois de `capturado`, espera a Pokédex atualizar antes de decidir de novo
MAX_UNANSWERED = 3     # arremessos seguidos sem `bola` → pausa (1, 2, 4… até 30 min; Task.fail)

log = logging.getLogger(__name__)


def capture_ball(config: CaptureConfig, inventory: dict[int, int], catalog: list[dict] | None = None) -> int | None:
    """A bola permitida que está na mochila: a mais forte ou a mais barata primeiro.

    A força vem do `catchRate` do `catalogoBolas` do jogo (Poke 1, Great 2, Super 3, Ultra 4, Beast 8);
    sem catálogo, o id segue a mesma ordem.
    """
    rate = {int(b["id"]): float(b.get("catchRate") or 0) for b in catalog or [] if b.get("id") is not None}
    owned = [int(i) for i in config.ball_ids if inventory.get(int(i), 0) > 0]
    if not owned:
        return None
    strength = lambda i: (rate.get(i, float(i)), i)  # noqa: E731
    return max(owned, key=strength) if config.prefer == "strong" else min(owned, key=strength)


def dex_count(state: GameState, species_id: int) -> int:
    entry = (state.eu.get("pokedex") or {}).get(str(species_id)) or {}
    try:
        return int(entry.get("c") or 0)
    except (TypeError, ValueError):
        return 0


def species_by_name(state: GameState, name: str | None) -> int | None:
    """Plano B quando o `spawn` do slot não foi visto: a espécie da hunt atual com esse nome."""
    if not name:
        return None
    hunts = [state.hunt(state.hunt_slug)] + list(state.hunts)
    for h in hunts:
        for e in (h or {}).get("especies") or []:
            if (e.get("nome") or "").lower() == name.lower() and e.get("pokeId") is not None:
                return int(e["pokeId"])
    return None


def game_auto_ball(state: GameState) -> bool:
    """A automação VIP do jogo (bola até capturar / sem parar) já arremessa sozinha."""
    auto = state.automation
    return bool(auto.get("autoBallAteCapturar") or auto.get("autoBallSemParar"))


@dataclass
class Corpse:
    slot: int
    species_id: int | None
    name: str
    expires: float | None = None     # preenchido no primeiro tique depois da morte
    thrown_at: float | None = None
    attempts: int = 0
    retry_at: float = 0.0


class CaptureTask(Task):
    key = "capture"
    label = "Captura"

    def __init__(self) -> None:
        super().__init__()
        self.slot_species: dict[int, int] = {}
        self.corpses: dict[int, Corpse] = {}
        self._caught_hold: dict[int, float | None] = {}   # espécie → até quando esperar a Pokédex
        self._last_slot: int | None = None
        self.throws = 0
        self.caught = 0
        self.skipped = 0
        self.targets_seen = 0
        self.expired_unattempted = 0
        self.unanswered = 0        # arremessos seguidos sem `bola`; zera com qualquer resposta do jogo
        self._silence_pause = False  # pausado por falta de resposta (para avisar quando o jogo voltar)
        self.input_seconds = 3.0  # learns only from completed browser throws
        self.selection_replans = 0
        self.visible_candidates: int | None = None
        self.eligible_candidates = 0

    def enabled(self, cfg: InstanceConfig) -> bool:
        return cfg.capture.enabled

    def disabled_text(self, cfg: InstanceConfig) -> str:
        return "desligada"

    # ---- eventos de batalha ----
    def on_events(self, events: list[dict], ctx_log: Callable[[str], None]) -> None:
        for e in events or []:
            k = e.get("k")
            if k in ("hunt", "centro"):
                # outra hunt ou o Centro: os corpos e slots da onda anterior somem
                self.slot_species.clear()
                self.corpses.clear()
            elif k == "spawn":
                slot = _int(e.get("slot"))
                sp = _int(e.get("speciesId"))
                if slot is not None and sp is not None:
                    self.slot_species[slot] = sp
            elif k == "morte" and e.get("quem") == "selvagem":
                slot = _int(e.get("slot"))
                if slot is not None:
                    self.targets_seen += 1
                    seen = e.get("_oaks_observed_at")
                    self.corpses[slot] = Corpse(slot, self.slot_species.get(slot), str(e.get("nome") or ""),
                                               expires=seen + CORPSE_S if seen is not None else None)
            elif k == "bola":
                # o jogo respondeu a um arremesso: zera a contagem e a espera acumulada
                self.unanswered = 0
                self.ok()
                if self._silence_pause:
                    self._silence_pause = False
                    ctx_log("captura: o jogo voltou a responder aos arremessos")
                slot = _int(e.get("slot"))
                if slot is not None:
                    self.corpses.pop(slot, None)
            elif k == "capturado":
                p = e.get("pokemon") or {}
                sp = _int(p.get("speciesId"))
                self.caught += 1
                if sp is not None:
                    self._caught_hold[sp] = None

    def on_error(self, chave: str, texto: str, now: float) -> None:
        # o jogo recusou o arremesso (corpo sumiu, sem bola…): larga esse corpo e espera pouco
        if self._last_slot is not None:
            self.corpses.pop(self._last_slot, None)
        self.unanswered = 0  # recusa também é resposta
        self.failures += 1
        self.retry_at = now + min(60.0, 5.0 * 2 ** (self.failures - 1))
        self.status = f"o jogo recusou: {texto or chave}"

    # ---- decisão ----
    def wanted(self, ctx: Ctx, species_id: int | None) -> bool:
        cfg = ctx.cfg.capture
        if cfg.targets == "all":
            return True
        if species_id is None:
            return False
        if cfg.targets == "species" and species_id not in cfg.species_ids:
            return False
        if cfg.targets == "species" and not cfg.species_until_count:
            return True  # escolhida e sem limite: arremessa sempre
        hold = self._caught_hold.get(species_id)
        if hold is not None and hold > ctx.now:
            return False
        need = max(1, int(cfg.until_count or 1))
        if cfg.targets == "species":
            return dex_count(ctx.state, species_id) < need
        mode = ctx.cfg.mode
        if mode.mode == "hunt":
            hunt = ctx.state.hunt(ctx.state.hunt_slug) or {}
            if any(_int(e.get("pokeId")) == species_id for e in hunt.get("especies") or []):
                need = max(need, int(mode.captures_to_finish or 1))
        return dex_count(ctx.state, species_id) < need

    async def run(self, ctx: Ctx) -> None:
        self.visible_candidates = None
        self.eligible_candidates = 0
        now = ctx.now
        for sp, until in list(self._caught_hold.items()):
            if until is None:
                self._caught_hold[sp] = now + CAUGHT_HOLD_S
            elif until <= now:
                self._caught_hold.pop(sp, None)
        # arremesso sem `bola` no prazo: conta uma vez (o corpo ainda pode ter a 2ª tentativa)
        for c in self.corpses.values():
            if c.thrown_at is not None and now - c.thrown_at >= RESULT_WAIT_S:
                c.thrown_at = None
                self.unanswered += 1
                log.info("captura: arremesso no slot %s sem resposta (%d seguidos)", c.slot, self.unanswered)
        if self.unanswered >= MAX_UNANSWERED:
            n, self.unanswered = self.unanswered, 0
            self.fail(now, "")
            wait = _wait_text(self.retry_at - now)
            self.status = f"o jogo não respondeu a {n} arremessos seguidos; pausa de {wait}"
            self._silence_pause = True
            ctx.log(f"captura: {n} arremessos seguidos sem resposta do jogo; pausa de {wait}")
            log.warning("captura pausada por %s: %d arremessos sem resposta", wait, n)
            return
        for c in list(self.corpses.values()):
            if c.expires is None:
                c.expires = now + CORPSE_S
            if c.species_id is None:
                c.species_id = species_by_name(ctx.state, c.name)
            if c.expires <= now:
                if c.attempts == 0:
                    self.expired_unattempted += 1
                self.corpses.pop(c.slot, None)

        from bot.modes import busy_elsewhere  # modes importa tasks; aqui evita o ciclo
        busy = busy_elsewhere(ctx.state)
        if busy:
            self.status = f"pausada: {busy}"
            return
        if game_auto_ball(ctx.state):
            self.status = "o jogo já arremessa (automação VIP ligada)"
            return

        waiting = {c.slot for c in self.corpses.values()
                   if c.thrown_at is not None and now - c.thrown_at < RESULT_WAIT_S}
        if waiting and ctx.cfg.access.mode != "protocol":
            self.status = "aguardando resultado da bola · " + self._summary()
            return
        ready = []
        for c in sorted(self.corpses.values(), key=lambda c: c.expires or now):
            if c.slot in waiting:
                continue
            if c.attempts >= MAX_ATTEMPTS:
                self.corpses.pop(c.slot, None)
                continue
            if not self.wanted(ctx, c.species_id):
                self.corpses.pop(c.slot, None)
                self.skipped += 1
                continue
            ready.append(c)

        if not ready:
            self.status = ("aguardando resultado da bola" if waiting else "aguardando corpos") + " · " + self._summary()
            return
        ball_id = capture_ball(ctx.cfg.capture, ctx.state.balls, ctx.state.catalogs.get("catalogoBolas"))
        if ball_id is None:
            self.status = "sem nenhuma das bolas marcadas na mochila"
            return
        if ctx.cfg.capture.protect_profit and (ctx.capture_affordable is None or not ctx.capture_affordable(ball_id)):
            self.status = "aguardando loot para cobrir a bola e a reserva de poções"
            return
        if ctx.cfg.access.mode == "browser":
            # Internal death events can outlive (or precede) the visible cards.
            # Observe immediately before selecting; never use the 5 s debug cache.
            if ctx.capture_visible_slots is not None:
                visible = await ctx.capture_visible_slots()
                now = ctx.now = ctx.clock() if ctx.clock else ctx.now
                self.visible_candidates = None if visible is None else len(visible)
                if visible is None:
                    self.eligible_candidates = 0
                    self.status = "aguardando observação dos alvos visíveis · " + self._summary()
                    return
                visible = set(visible)
                ready = [c for c in ready if c.slot in visible]
            # Do not spend the last seconds of one old card while fresher cards
            # expire behind it. A failed, unsubmitted attempt yields to peers.
            window = self.input_seconds + 0.5
            ready = [c for c in ready if c.retry_at <= now
                     and c.expires is not None and c.expires > now + window]
            self.eligible_candidates = len(ready)
            if not ready:
                self.status = "aguardando alvo visível com tempo para captura · " + self._summary()
                return
        c = ready[0]
        self._last_slot = c.slot
        started = ctx.now
        if await ctx.api.throw_ball(ball_id, c.slot):
            elapsed = ctx.now - started
            if ctx.cfg.access.mode == "browser" and 0.05 <= elapsed <= CORPSE_S:
                self.input_seconds = min(10.0, max(1.3, self.input_seconds * 0.8 + elapsed * 0.2))
            c.thrown_at = ctx.now
            c.attempts += 1
            self.throws += 1
            self.status = f"bola {ball_id} em {c.name or ctx.state.species_name(c.species_id)} · {self._summary()}"
        else:
            if ctx.cfg.access.mode == "browser":
                c.retry_at = ctx.now + 2.0
                self.selection_replans += 1
            self.status = "arremesso não concluído; aguardando nova tentativa · " + self._summary()

    def _summary(self) -> str:
        bolas = "1 bola" if self.throws == 1 else f"{self.throws} bolas"
        capt = "1 captura" if self.caught == 1 else f"{self.caught} capturas"
        silent = f" · {self.unanswered} sem resposta" if self.unanswered else ""
        return f"{bolas} · {capt} nesta sessão{silent}"


def _wait_text(seconds: float) -> str:
    return f"{round(seconds / 60)} min" if seconds >= 60 else f"{round(seconds)} s"


def _int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None
