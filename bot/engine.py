"""Motor de tarefas de uma conta: a cada tique roda as tarefas ligadas, na ordem.

Só age com a conta online, o jogo já carregado (welcome) e a chave geral
`actions_enabled` ligada. Um erro do jogo que chega logo depois de uma ação é
atribuído à tarefa que a enviou, que então espera mais antes de tentar de novo.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Awaitable, Callable, Protocol

from bot.api import GameApi
from bot.tasks import Ctx, Task, default_tasks
from core.config import InstanceConfig
from core.state import GameState
from game.catalog import ShopEntry

log = logging.getLogger(__name__)


class EngineHost(Protocol):
    state: GameState
    cfg: InstanceConfig

    def is_online(self) -> bool: ...
    async def send(self, msg: dict) -> bool: ...
    def shop(self) -> list[ShopEntry]: ...
    def _log(self, text: str) -> None: ...


class BotEngine:
    TICK_S = 3.0
    ERROR_WINDOW_S = 5.0

    def __init__(self, host: EngineHost, tasks: list[Task] | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.host = host
        self.tasks = tasks if tasks is not None else default_tasks()
        self.clock = clock
        self.api = GameApi(self._send)
        self._current: Task | None = None
        self._recent: list[tuple[Task, str, float]] = []   # (tarefa, tipo enviado, quando)
        self._sending = False
        self._deferred: list[tuple[str, tuple]] = []
        self._ctx: Ctx | None = None
        self._capture_wake = asyncio.Event()

    async def run(self) -> None:
        next_regular = self.clock() + self.TICK_S
        while True:
            # A death/confirmed ball can wake capture immediately. Other tasks
            # retain their normal cadence and cannot be starved by a busy hunt.
            wait = max(0, next_regular - self.clock())
            if wait:
                try:
                    await asyncio.wait_for(self._capture_wake.wait(), timeout=wait)
                except TimeoutError:
                    pass
            self._capture_wake.clear()
            capture_only = self.clock() < next_regular
            try:
                await self.tick(capture_only=capture_only)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("erro no motor de tarefas")
            if not capture_only:
                next_regular = self.clock() + self.TICK_S

    def active(self) -> bool:
        h = self.host
        return h.is_online() and h.cfg.actions_enabled and h.state.welcomed and not self.blocked_reason()

    def blocked_reason(self) -> str | None:
        return getattr(self.host, "action_block_reason", lambda: None)()

    async def tick(self, *, capture_only: bool = False) -> None:
        h = self.host
        if h.is_online() and h.cfg.actions_enabled and h.state.welcomed and hasattr(h, "recover_access"):
            await h.recover_access()
        cfg = (self.host.effective_config() if hasattr(self.host, "effective_config")
               else self.host.cfg)
        for task in self.tasks:
            if not task.enabled(cfg):
                task.status = task.disabled_text(cfg)
        if not self.active():
            return
        now = self.clock()
        ctx = Ctx(
            state=self.host.state, cfg=cfg, api=self.api, shop=self.host.shop(),
            now=now, server_ms=self.host.state.server_now_ms(), log=self.host._log,
            capture_affordable=getattr(self.host, "capture_affordable", None),
            stock_demands=self.host.restock_demands() if hasattr(self.host, "restock_demands") else {},
            ranking=list(getattr(self.host, "ranking", None) or []),
            ranking_age_s=self.host.ranking_age_s() if hasattr(self.host, "ranking_age_s") else 0.0,
            capture_visible_slots=getattr(self.host, "capture_visible_slots", None),
            clock=self.clock,
        )
        for task in self.tasks:
            if not self.active():
                break
            if capture_only and task.key != "capture":
                continue
            now = ctx.now = self.clock()
            if not task.enabled(cfg) or now < task.retry_at:
                continue
            self._current = task
            self._ctx = ctx
            try:
                await task.run(ctx)
            except Exception:
                log.exception("tarefa %s falhou", task.key)
                task.fail(now, "erro interno (detalhes em data/logs/bot.log)")
            finally:
                # Native input may receive a response before the task stores its
                # pending order/throw. Deliver those callbacks after that assignment.
                deferred, self._deferred = self._deferred, []
                try:
                    for method, args in deferred:
                        getattr(self, method)(*args)
                finally:
                    self._current = None
                    self._ctx = None

    async def _send(self, msg: dict) -> bool:
        self._sending = True
        try:
            ok = await self.host.send(msg)
            if self._ctx is not None:
                self._ctx.now = self.clock()
            if ok and self._current is not None:
                now = self.clock()
                self._recent = [r for r in self._recent if now - r[2] <= self.ERROR_WINDOW_S]
                self._recent.append((self._current, str(msg.get("t") or ""), now))
            return ok
        finally:
            self._sending = False

    # ---- respostas do jogo (chamadas pela instância) ----
    def on_server_error(self, chave: str, texto: str) -> None:
        """Culpa a tarefa certa: a que enviou uma ação do mesmo grupo da chave do erro
        (shop.* → shop.buy, prey.* → prey.roletar...). Sem grupo que bata, só culpa alguém
        se uma única tarefa enviou na janela; senão cada uma espera a própria confirmação."""
        if self._sending:
            self._deferred.append(("on_server_error", (chave, texto)))
            return
        now = self.clock()
        recent = [r for r in self._recent if now - r[2] <= self.ERROR_WINDOW_S]
        if not recent:
            return
        group = (chave or "").split(".", 1)[0]
        same_group = [r for r in recent if group and r[1].split(".", 1)[0] == group]
        if same_group:
            task = same_group[-1][0]
        elif len({id(r[0]) for r in recent}) == 1:
            task = recent[-1][0]
        else:
            return
        task.on_error(chave, texto, now)
        self._recent = [r for r in recent if r[0] is not task]

    def on_battle_events(self, events: list[dict], observed_at: float | None = None) -> None:
        observed_at = self.clock() if observed_at is None else observed_at
        if self._sending:
            self._deferred.append(("on_battle_events", (events, observed_at)))
            return
        events = [dict(e, _oaks_observed_at=observed_at) for e in events if isinstance(e, dict)]
        for task in self.tasks:
            task.on_events(events, self.host._log)
        cfg = self.host.cfg
        if (cfg.access.mode == "browser" and cfg.actions_enabled and cfg.capture.enabled
                and any(e.get("k") == "bola" or
                        (e.get("k") == "morte" and e.get("quem") == "selvagem") for e in events)):
            # Coalesce many deaths into one wakeup. Deferred receipts reach here
            # only after the task stores its pending throw, avoiding replay.
            self._capture_wake.set()

    def on_message(self, msg: dict) -> None:
        if self._sending:
            self._deferred.append(("on_message", (msg,)))
            return
        for task in self.tasks:
            task.on_message(msg, self.host._log)

    def statuses(self) -> list[dict]:
        cfg = self.host.cfg
        blocked = self.blocked_reason() if cfg.actions_enabled else None
        return [
            {"key": t.key, "label": t.label,
             "status": f"acesso interrompido: {blocked}" if blocked and t.enabled(cfg) else t.status,
             "enabled": t.enabled(cfg)}
            for t in self.tasks
        ]
