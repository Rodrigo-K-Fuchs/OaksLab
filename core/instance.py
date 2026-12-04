"""Uma instância = uma conta rodando: navegador + estado + estatísticas + gravador + envio de ações.

Não conhece a interface: avisa mudanças por callbacks (`listener`), que a camada de
interface converte em sinais Qt.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from enum import Enum
from typing import Callable, Protocol
from types import SimpleNamespace

from playwright.async_api import Playwright

from bot.engine import BotEngine
from bot.meter import HuntMeter
from bot.modes import ModeTask, ranking_request
from bot.planner import Choice, Planner, potions_available
from bot.tasks import default_tasks
from browser.session import BrowserSession
from core import paths
from core.actions import ActionRejected, RateLimiter, check_allowed
from core.config import AppConfig, InstanceConfig
from core.diagnostics import Diagnostics
from core.recorder import TrafficRecorder
from core.session_stats import SessionStats
from core.economy import SessionEconomy
from core.hunt_economy import HuntEconomy
from bot.restock import adaptive_demands
from core.fileio import write_text_atomic
from core.state import GameState
from game.catalog import ITEM_DB, ShopEntry, build_shop
from game.species import SPECIES_DB

log = logging.getLogger(__name__)

# Códigos de fechamento e chaves de erro vistos no cliente do jogo (app.js v1.503.6).
WS_CLOSE_REPLACED = 4001  # a conta abriu em outro lugar
FATAL_ERROR_KEYS = {
    "auth.contaBanida": "conta banida",
    "auth.ipBanido": "rede banida",
    "auth.provedorBanido": "rede banida",
    "auth.contaExcluida": "conta excluída",
    "login.limiteOnlineIp": "limite de contas online nesta rede",
}
LOGIN_ERROR_KEYS = {"auth.sessaoInvalida", "auth.precisaLogin", "conta.saiuDeTodos"}
SLOW_DOWN_HINTS = ("devagar", "muitas mensagens")


class Status(str, Enum):
    STOPPED = "parada"
    STARTING = "abrindo"
    WAITING_LOGIN = "aguardando login"
    ONLINE = "online"
    RECONNECTING = "reconectando"
    SESSION_ELSEWHERE = "aberta em outro lugar"
    ERROR = "erro"


class InstanceListener(Protocol):
    def on_status(self, instance_id: str, status: Status, detail: str) -> None: ...
    def on_snapshot(self, instance_id: str, snapshot: dict) -> None: ...
    def on_log(self, instance_id: str, text: str) -> None: ...
    def on_browser_window(self, instance_id: str, hwnd: int | None) -> None: ...


def _npc_price(item_id: int) -> int:
    return int((ITEM_DB.items.get(int(item_id)) or {}).get("npcPrice") or 0)


def _open_error(exc: Exception) -> str:
    error = str(exc)
    if "target page, context or browser has been closed" in error.lower():
        return ("o perfil do Chrome desta conta parece aberto em outra janela. Feche todas as janelas "
                "do Login normal e tente Abrir novamente.")
    return f"não abriu o navegador: {error}"


class Instance:
    SNAPSHOT_INTERVAL = 0.5  # s — a interface não precisa de mais que 2 atualizações por segundo
    RANKING_EVERY_S = 60.0   # recalcula o ranking de hunts (antes, se o time/nível/modo mudar)
    RANKING_ROWS = 80        # linhas do ranking mandadas para a tela

    def __init__(self, app_cfg: AppConfig, cfg: InstanceConfig, listener: InstanceListener,
                 headless: bool = False) -> None:
        self.app_cfg = app_cfg
        self.cfg = cfg
        self.listener = listener
        self.headless = headless
        self.status = Status.STOPPED
        self.status_detail = ""
        self.state = GameState()
        self.stats = SessionStats()
        self.economy = SessionEconomy(self._replacement_price)
        self._economy_saved_at = 0.0
        self._demand_cache = None
        self.diagnostics = Diagnostics(paths.ROOT)
        self._browser_diagnostic = {"available": False, "reason": "browser_closed"}
        self.limiter = RateLimiter(cfg.actions_per_second, cfg.actions_burst)
        self.recorder: TrafficRecorder | None = None
        self.session: BrowserSession | None = None
        self._zoom_percent = 100
        self._last_snapshot = 0.0
        self._snapshot_pending = False
        self._started_at: float | None = None
        self._tasks: set[asyncio.Task] = set()
        self._background: set[asyncio.Task] = set()
        self._lock = asyncio.Lock()
        self._send_lock = asyncio.Lock()
        self._shop_cache: tuple[int, list[ShopEntry]] | None = None
        self.engine = BotEngine(self, default_tasks(spend_path=paths.MEASURE_DIR / f"{cfg.id}.spend.json"))
        # fase 3: medição real por hunt × pokemon e ranking de hunts
        self.meter = HuntMeter(paths.MEASURE_DIR / f"{cfg.id}.json", price_of=_npc_price)
        self.hunt_economy = HuntEconomy(paths.MEASURE_DIR / f"{cfg.id}.hunts.json", self._replacement_price)
        self.planner = Planner()
        self.ranking: list[Choice] = []
        self.ranking_metric = "xp"
        self._ranking_at = -1e9
        self._ranking_sig: tuple | None = None

    @property
    def id(self) -> str:
        return self.cfg.id

    # ---------------- ciclo de vida ----------------
    # - "navegador aberto" é `self.session is not None`; a interface mostra Parar/Iniciar por isso
    #   (em "erro" ou "aberta em outro lugar" o navegador pode continuar aberto).
    # - start() só abre se não houver sessão; stop() fecha a sessão em qualquer estado.
    # - Callbacks de uma sessão que já não é a atual são ignorados.
    # - self._lock serializa abrir e fechar o navegador: o perfil aceita um Chrome por vez.
    @property
    def browser_open(self) -> bool:
        return self.session is not None

    async def start(self, pw: Playwright, host_hwnd: int | None = None) -> None:
        if self.session is not None or self.status not in (Status.STOPPED, Status.ERROR, Status.SESSION_ELSEWHERE):
            return
        self.state = GameState()
        self.stats = SessionStats()
        self.economy = SessionEconomy(self._replacement_price)
        self._economy_saved_at = 0.0
        self.stats.reset()
        self.meter.pause()
        self._started_at = time.time()
        session = BrowserSession(
            profile_dir=paths.profile_dir(self.id),
            url=self.app_cfg.game_url,
            channel=self.app_cfg.browser_channel,
            on_frame=lambda direction, payload: self._on_frame(session, direction, payload),
            on_event=lambda kind, data: self._on_hook_event(session, kind, data),
            headless=self.headless,
            host_hwnd=host_hwnd,
            on_browser_window=lambda hwnd: getattr(
                self.listener, "on_browser_window", lambda *_args: None
            )(self.id, hwnd),
            access=self.cfg.access,
            state=lambda: self.state,
            can_act=lambda: (self.session is session and self.is_online() and self.cfg.actions_enabled
                             and self.state.welcomed and self.cfg.access == session.access),
            before_input=self.limiter.acquire,
            behavior_folder=paths.recordings_dir(self.id) / "behavior",
            behavior_mode=lambda: "manual" if not self.cfg.actions_enabled else self.cfg.access.mode,
        )
        self.session = session
        self._set_status(Status.STARTING)
        async with self._lock:  # espera um fechamento anterior terminar
            if self.session is not session:
                return  # pediram para parar enquanto esperava
            try:
                if self.cfg.record_traffic:
                    self._close_recorder()
                    self.recorder = TrafficRecorder(paths.recordings_dir(self.id), self.cfg.record_max_per_type)
                    path = self.recorder.open()
                    self._log(f"gravando tráfego em {path.name}")
                await session.start(pw, on_closed=lambda: self._on_browser_closed(session))
                await session.set_zoom(self._zoom_percent)
            except Exception as exc:  # navegador não abriu (ou abriu e a página não carregou)
                log.exception("falha ao abrir navegador")
                await self._close_session(session)
                if self.session is session:
                    self.session = None
                    self._close_recorder()
                    self._set_status(Status.ERROR, _open_error(exc))
                return
            if self.session is not session:
                await self._close_session(session)  # stop() chegou durante a abertura
                return
        self._set_status(Status.WAITING_LOGIN, "faça login na janela do jogo, se pedir")
        self._spawn(self._heartbeat())
        self._spawn(self._observe_browser())
        self._spawn(asyncio.to_thread(ITEM_DB.ensure_loaded))
        self._spawn(self.engine.run())
        self._spawn(self._planner_loop())

    async def stop(self) -> None:
        session, self.session = self.session, None
        await self._teardown(session, Status.STOPPED)

    def report_error(self, detail: str) -> None:
        """Erro antes de existir navegador (ex.: o Playwright não iniciou)."""
        if self.session is None:
            self._set_status(Status.ERROR, detail)

    async def _teardown(self, session: BrowserSession | None, status: Status, detail: str = "") -> None:
        """Fecha `session` (já tirada de self.session por quem chamou) e tudo que dependia dela."""
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:  # espera terminarem: nada da sessão velha pode estar no meio de um envio
            await asyncio.gather(*tasks, return_exceptions=True)
        self.meter.save(force=True)
        self.meter.pause()
        self.hunt_economy.pause()
        self.hunt_economy.save(force=True)
        self.economy.tick()
        self._save_observation(force=True)
        async with self._lock:
            if session is not None:
                await self._close_session(session)
            self._close_recorder()
        if self.session is None:  # ninguém abriu de novo enquanto fechava
            self._browser_diagnostic = {"available": False, "reason": "browser_closed"}
            self._set_status(status, detail)
            self._request_snapshot(force=True)
            self._save_observation(force=True)

    @staticmethod
    async def _close_session(session: BrowserSession) -> None:
        try:
            await session.stop()
        except Exception:
            log.exception("erro ao fechar navegador")

    def _on_browser_closed(self, session: BrowserSession) -> None:
        if self.session is not session:
            return  # fechamento pedido por nós, ou de uma sessão antiga
        self.session = None  # já: os avisos de "fechou" da aba e do contexto chegam juntos
        self._log("janela do jogo foi fechada")
        self._detach(self._teardown(session, Status.STOPPED))

    # ---------------- configuração e dados para o motor ----------------
    def update_config(self, cfg: InstanceConfig) -> None:
        """Troca a configuração com a conta rodando (vale a partir do próximo tique)."""
        if cfg.mode != self.cfg.mode:
            self._ranking_sig = None  # modo mudou: refaz o ranking no próximo ciclo
        if cfg.access != self.cfg.access and self.session is not None:
            self._log("acesso: configuração alterada; feche e reabra a conta para aplicar")
        self.cfg = cfg
        if self.is_online():
            self.hunt_economy.observe(self.state, self.cfg)
        self.limiter.rate = max(cfg.actions_per_second, 0.05)
        self.limiter.burst = max(cfg.actions_burst, 1)
        self._request_snapshot(force=True)

    def is_online(self) -> bool:
        return self.session is not None and self.status == Status.ONLINE

    def action_block_reason(self) -> str | None:
        controller = getattr(self.session, "interactions", None)
        return getattr(controller, "halted", None)

    async def recover_access(self) -> None:
        session = self.session
        if not self.action_block_reason() or session is None:
            return
        action = session.interactions.halted_action
        result = await session.recover()
        if self.session is session and result is not None:
            self._log(f"acesso: {action} reconciliado ({result.value}); ações liberadas sem repetir a entrada")
            self._request_snapshot(force=True)

    async def set_zoom(self, percent: int) -> None:
        self._zoom_percent = max(50, min(200, int(percent)))
        if self.session is not None:
            await self.session.set_zoom(self._zoom_percent)

    def shop(self) -> list[ShopEntry]:
        """O que o Market do NPC vende para esta conta (refeito quando o catálogo muda)."""
        bolas = self.state.catalogs.get("catalogoBolas")
        key = hash((id(bolas), len(ITEM_DB.items)))
        if self._shop_cache is None or self._shop_cache[0] != key:
            self._shop_cache = (key, build_shop(bolas, ITEM_DB))
        return self._shop_cache[1]

    # ---------------- envio de ações ----------------
    async def send(self, msg: dict) -> bool:
        """Envia uma ação ao jogo respeitando a lista de permitidas e o ritmo."""
        try:
            check_allowed(msg)
        except ActionRejected as exc:
            self._log(f"bloqueado: {exc}")
            return False
        async with self._send_lock:
            session, cfg = self.session, self.cfg
            if session is None or not self.is_online() or not cfg.actions_enabled or not self.state.welcomed:
                self._log(f"não enviado (instância {self.status.value}): {msg.get('t')}")
                return False
            capture = next((t for t in self.engine.tasks if t.key == "capture"), None)
            corpse = capture.corpses.get(msg.get("slot")) if capture and msg["t"] == "ball.throw" else None
            hunt = self.state.hunt_slug

            def valid():
                if self.session is not session or not self.is_online() or self.cfg is not cfg or not cfg.actions_enabled:
                    return False
                from bot.capture import game_auto_ball
                from bot.modes import busy_elsewhere, hunt_switch_free
                if msg["t"] in ("hunt.select", "team.active", "centro.ir"):
                    if self.state.hunt_slug != hunt or busy_elsewhere(self.state):
                        return False
                    if msg["t"] == "hunt.select":
                        target = self.state.hunt(msg["slug"])
                        return bool(target and (self.state.level or 0) >= target.get("nivel", 0) and hunt_switch_free(self.state)[0])
                    if msg["t"] == "team.active":
                        from bot.planner import can_use_pokemon
                        pokemon = self.state.pokemon(msg["pokemonId"])
                        return bool(pokemon and pokemon.get("slot") is not None and can_use_pokemon(pokemon, self.state.level))
                if msg["t"] == "shop.buy":
                    if cfg.stock.adaptive.enabled and self.state.hunt_slug != hunt:
                        return False
                    stock = next(t for t in self.engine.tasks if t.key == "stock")
                    orders, _ = stock.plan(self.shop(), self.effective_config().stock, self.state.balls,
                        self.state.items, self.state.gold or 0, time.monotonic(), self.restock_demands(), mutate=False)
                    return any(o.entry.kind == msg["kind"] and o.entry.id == msg["id"] and 0 < msg["qty"] <= o.qty for o in orders)
                if msg["t"] != "ball.throw":
                    return True
                return (cfg.capture.enabled and (not self.effective_config().capture.protect_profit or self.capture_affordable(msg["ballId"]))
                        and corpse is not None and capture.corpses.get(msg["slot"]) is corpse
                        and self.state.hunt_slug == hunt and self.state.balls.get(msg["ballId"], 0) > 0
                        and not game_auto_ball(self.state) and not busy_elsewhere(self.state)
                        and (corpse.expires is None or corpse.expires > time.monotonic())
                        and capture.wanted(SimpleNamespace(cfg=cfg, state=self.state, now=time.monotonic()), corpse.species_id))

            if cfg.access.mode != "browser":
                await self.limiter.acquire()
            if not valid():
                self.diagnostics.action(msg, "state_changed_before_input")
                return False
            attempt = self.diagnostics.action(msg, "awaiting_result")
            try:
                result = await session.send(msg, valid=valid)
            except BaseException:
                attempt['status'] = 'interrupted'
                raise
            attempt['status'] = ('confirmed' if result.get('ok') else
                                 'submitted_unconfirmed' if result.get('submitted') else 'not_completed')
            attempt['finished_at'] = time.time()
            if not result.get("ok"):
                self._log(f"falhou {msg.get('t')}: {result.get('erro')}")
                # A server refusal still confirms that input was submitted. The
                # engine delivers the buffered error after pending state is stored.
                if result.get("submitted") and result.get("erro") == "failure":
                    return True
                return False
            return True

    # ---------------- mensagens do jogo ----------------
    def _on_frame(self, session: BrowserSession, direction: str, payload: str | bytes) -> None:
        # Chamado pelo Playwright: um erro aqui não pode escapar (o Playwright guarda a exceção
        # do listener e a levanta na próxima chamada, inclusive de outra conta).
        if self.session is not session:
            return
        try:
            if self.recorder is not None:
                self.recorder.record(direction, payload)
            if direction != "in" or isinstance(payload, bytes):
                return
            try:
                msg = json.loads(payload)
            except json.JSONDecodeError:
                return
            if isinstance(msg, dict):
                self._handle(msg)
        except Exception:
            log.exception("[%s] mensagem do jogo ignorada", self.id)

    def _handle(self, msg: dict) -> None:
        t = msg.get("t")
        if t == "welcome":
            self.state.apply(msg)
            self._set_status(Status.ONLINE, f"logado como {self.state.nick or '?'}")
            self._log(f"conectado: {self.state.nick} · Nv {self.state.level} · {len(self.state.hunts)} hunts")
            self._location_changed()
        elif t == "estado":
            if self.state.apply(msg):
                self._location_changed()
        elif t == "batalha":
            events = msg.get("ev") or []
            self.economy.on_events(events)
            self.hunt_economy.on_events(events)
            self.stats.on_battle_events(events)
            self.meter.on_battle_events(events)
            self._notable_events(events)
            self.engine.on_battle_events(events)
            self._request_snapshot()
        elif t == "erro":
            self._on_server_error(msg)
        elif t == "passe":
            self.engine.on_message(msg)

    def _location_changed(self) -> None:
        self.economy.observe_balance(self.state.gold)
        self.hunt_economy.observe(self.state, self.cfg)
        self.stats.set_location(self.state.hunt_slug, self.state.in_center)
        self.meter.observe(self.state)
        self._request_snapshot()

    def _notable_events(self, events: list[dict]) -> None:
        for e in events:
            k = e.get("k")
            if k == "capturado":
                p = e.get("pokemon") or {}
                shiny = "✨ SHINY " if p.get("shiny") else ""
                self._log(f"capturou {shiny}{p.get('nome')} Nv {p.get('level')} q{p.get('quality')}")
            elif k == "levelup":
                self._log(f"subiu de nível: {e.get('nome') or ''} {e.get('level') or ''}".strip())
            elif k == "morte" and e.get("quem") == "jogador":
                p = self.state.pokemon(e.get("id")) or {}
                self._log(f"pokemon desmaiou: {p.get('nome') or e.get('nome') or '?'}")
            elif k == "morte" and e.get("quem") == "treinador":
                self._log("treinador nocauteado: foi para o Centro")
            elif k == "xpPerdido":
                self._log(f"perdeu {e.get('qtd')} XP no nocaute")
            elif k == "compra":
                self._log(f"compra: {e.get('qtd')} {e.get('nome')} por {e.get('gasto')} ouro")

    def _on_server_error(self, msg: dict) -> None:
        chave = msg.get("chave")
        chave = chave if isinstance(chave, str) else ""
        texto = str(msg.get("msg") or chave)
        if chave in FATAL_ERROR_KEYS:
            self._set_status(Status.ERROR, FATAL_ERROR_KEYS[chave])
        elif chave in LOGIN_ERROR_KEYS:
            self._set_status(Status.WAITING_LOGIN, "sessão expirada: faça login de novo")
        if any(h in texto.lower() for h in SLOW_DOWN_HINTS) or "devagar" in chave.lower():
            self.limiter.slow_down(5.0)
            self._log("servidor pediu calma: segurando ações por 5 s")
        self._log(f"aviso do jogo: {texto}")
        self.engine.on_server_error(chave, texto)

    def _on_hook_event(self, session: BrowserSession, kind: str, data: dict) -> None:
        if self.session is not session:
            return
        try:
            data = data if isinstance(data, dict) else {}
            if kind == "embed-failed":
                self._log("não foi possível embutir a janela do jogo; ela pode ter aberto fora do deck")
            elif kind == "ws-close":
                code = data.get("code")
                if code == WS_CLOSE_REPLACED:
                    self._set_status(Status.SESSION_ELSEWHERE,
                                     "a conta foi aberta em outro lugar; o bot não retoma sozinho")
                elif self.status == Status.ONLINE:
                    self._set_status(Status.RECONNECTING, f"conexão caiu (código {code}); o jogo reconecta sozinho")
            elif kind == "ws-open" and self.status == Status.RECONNECTING:
                self._log("conexão reaberta, aguardando estado")
            elif kind == "page-crash":
                self._set_status(Status.ERROR, "a aba do jogo travou; clique em Parar e depois em Iniciar")
        except Exception:
            log.exception("[%s] evento do navegador ignorado", self.id)

    # ---------------- interface ----------------
    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            try:
                self._pulse()
            except Exception:
                log.exception("[%s] erro no pulso da instância", self.id)

    async def capture_visible_slots(self) -> list[int] | None:
        """Fresh selection evidence; an unavailable probe never authorizes input."""
        session = self.session
        ui = getattr(session, "ui", None)
        if ui is None:
            return None
        try:
            async with asyncio.timeout(1):
                slots = await ui.capture_visible_slots()
            return slots if self.session is session else None
        except Exception:
            return None

    async def _observe_browser(self) -> None:
        """Bounded, observe-only support probe, independent of the action lock."""
        while self.session is not None:
            session = self.session
            ui = getattr(session, "ui", None)
            controller = getattr(session, "interactions", None)
            selector = (getattr(controller, "current_step", None)
                        or (getattr(controller, "last_failure", None) or {}).get("selector"))
            if ui is None:
                record = {"available": False, "reason": "browser_not_ready"}
            else:
                try:
                    async with asyncio.timeout(2):
                        record = {"available": True, **await ui.debug_snapshot(selector)}
                except Exception as exc:
                    record = {"available": False, "reason": type(exc).__name__}
            if self.session is session:
                self._browser_diagnostic = {"observed_at": time.time(), **record}
            await asyncio.sleep(5)

    def _pulse(self) -> None:
        # Tempo de hunt e medição só contam com a conta online: desconectada (ou jogando
        # em outro lugar), o estado guardado é velho e somaria horas sem abates.
        if self.status == Status.ONLINE and self.state.welcomed:
            self.stats.tick()
            self.economy.tick()
            self.hunt_economy.observe(self.state, self.cfg)
            self.hunt_economy.save()
            self.meter.observe(self.state)
            self.meter.save()
        else:
            self.stats.pause()
            self.meter.pause()
            self.economy.pause()
            self.hunt_economy.pause()
        self._save_observation()
        self._request_snapshot()

    # ---------------- ranking de hunts (fase 3) ----------------
    async def _planner_loop(self) -> None:
        loaded = await asyncio.to_thread(SPECIES_DB.ensure_loaded)
        if not loaded:
            self._log("não carregou o catálogo de espécies; os modos XP/Ouro/Hunt ficam parados")
        while True:
            try:
                await self.refresh_ranking()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("falha no ranking de hunts")
            await asyncio.sleep(5.0)

    async def refresh_ranking(self, force: bool = False) -> None:
        s = self.state
        if not s.welcomed or not SPECIES_DB.loaded:
            return
        mode = self.cfg.mode
        metric, ids, include = ranking_request(mode, s)
        sig = (
            metric, tuple(sorted(ids)) if ids else None, tuple(sorted(include)),
            tuple((p.get("id"), p.get("level"), p.get("maxHp"), p.get("slot")) for p in s.team),
            s.level, (s.eu.get("diaSazonal") or {}).get("chave"), mode.model_dump_json(),
            potions_available(s),
            self.meter.reward_multipliers((s.active_pokemon or {}).get("id")),
        )
        now = time.monotonic()
        if not force and sig == self._ranking_sig and now - self._ranking_at < self.RANKING_EVERY_S:
            return
        ranking = await asyncio.to_thread(self.planner.rank, s, mode, self.meter, metric, include, ids)
        self.ranking, self.ranking_metric = ranking, metric
        self._ranking_sig, self._ranking_at = sig, now
        self._request_snapshot(force=True)

    def ranking_age_s(self) -> float:
        return time.monotonic() - self._ranking_at

    def _request_snapshot(self, force: bool = False) -> None:
        now = time.monotonic()
        if force or now - self._last_snapshot >= self.SNAPSHOT_INTERVAL:
            self._last_snapshot = now
            self.listener.on_snapshot(self.id, self.snapshot())

    def snapshot(self) -> dict:
        s = self.state
        active = s.active_pokemon or {}
        rates = self.stats.total.rates()
        return {
            "status": self.status.value,
            "detail": self.status_detail,
            "browser_open": self.browser_open,
            "nick": s.nick,
            "level": s.level,
            "gold": s.gold,
            "diamonds": s.diamonds,
            "gems": s.gems,
            "hunt": s.hunt_name(s.hunt_slug) if s.hunt_slug else None,
            "hunt_level": s.hunt_level(s.hunt_slug),
            "in_center": s.in_center,
            "active": {
                "nome": active.get("nome"),
                "level": active.get("level"),
                "hp": active.get("hp"),
                "maxHp": active.get("maxHp"),
                "shiny": bool(active.get("shiny")),
            } if active else None,
            "team_size": len(s.team),
            # espécies das hunts e o que já foi capturado (a aba Captura mostra para escolher)
            "species": [{"id": sid, "nome": nome, "caught": s.caught(sid) > 0} for sid, nome in s.species_list()],
            "pokemons": len(s.pokemons),
            "hunting_seconds": self.stats.total.seconds,
            "kills": self.stats.total.kills,
            "captures": self.stats.total.captures,
            "shinies": self.stats.total.shinies,
            "faints": self.stats.total.faints,
            "knockouts": self.stats.total.knockouts,
            "xp_lost": self.stats.total.xp_lost,
            "actions_enabled": self.cfg.actions_enabled,
            "economy": self.economy.snapshot(),
            "hunt_economy": self.hunt_economy.snapshot(),
            "restock": self._restock_snapshot(),
            "access": self._access_snapshot(),
            "tasks": self.engine.statuses(),
            "mode": {
                "mode": self.cfg.mode.mode,
                "summary": self._mode_summary(),
                "metric": self.ranking_metric,
                "team": [
                    {"id": p.get("id"), "nome": p.get("nome"), "level": p.get("level"),
                     "tipos": p.get("tipos"), "starter": bool(p.get("starter"))}
                    for p in s.team
                ],
                "hunts": [
                    {"slug": h.get("slug"), "nome": h.get("nome"), "nivel": h.get("nivel"), "area": h.get("area")}
                    for h in s.hunts if int(s.level or 0) >= int(h.get("nivel") or 0)
                ],
                "ranking": [c.as_row() for c in self.ranking[: self.RANKING_ROWS]],
            },
            # o que está valendo no jogo agora (a tela de configuração mostra e pode copiar)
            "automation": self._automation_snapshot(),
            "inventory": {
                **{f"ball:{k}": v for k, v in s.balls.items()},
                **{f"item:{k}": v for k, v in s.items.items()},
            },
            **{k: round(v) for k, v in rates.items()},
            "recording": self.recorder.path.name if self.recorder and self.recorder.path else None,
        }

    def effective_config(self) -> InstanceConfig:
        if self.cfg.xp_spending_enabled:
            return self.cfg.model_copy(update={
                "stock": self.cfg.stock.model_copy(update={"protect_starting_gold": False}),
                "capture": self.cfg.capture.model_copy(update={"protect_profit": False}),
            })
        stock = self.cfg.stock
        if not stock.protect_starting_gold:
            return self.cfg
        opening = self.economy.start_gold
        floor = max(stock.gold_reserve, opening if opening is not None else self.state.gold or 0)
        return self.cfg.model_copy(update={"stock": stock.model_copy(update={"gold_reserve": floor})})

    def capture_affordable(self, ball_id: int) -> bool:
        economy = self.economy.snapshot()
        price = self._replacement_price("ball", ball_id)
        profit = economy["operating_profit"]
        if price is None or profit is None or economy["observation_gaps"]:
            return False
        healing_prices = []
        auto = self.state.automation
        if auto.get("autoPotion"):
            for item_id in auto.get("potionIds") or []:
                if self.state.items.get(int(item_id), 0) > 0:
                    healing_price = self._replacement_price("item", int(item_id))
                    if healing_price is None:
                        return False
                    healing_prices.append(healing_price)
        return profit >= price + 2 * max(healing_prices, default=0)

    def _replacement_price(self, kind: str, item_id: int) -> int | None:
        stock = next(t for t in self.engine.tasks if t.key == "stock")
        return next((e.price for e in stock.priced_shop(self.shop())
                     if e.kind == kind and e.id == item_id), None)

    def restock_demands(self):
        context = self.hunt_economy.context(self.state, self.cfg, allow_center=True)
        sample = self.hunt_economy.samples.get(context[0]) if context else None
        key = (context, sample.level if sample else None, self.cfg.stock.model_dump_json())
        now = time.monotonic()
        cached = self._demand_cache
        if cached is None or cached[0] != key or now - cached[1] >= 60:
            demands = adaptive_demands(self.cfg.stock, self.hunt_economy.supply_rates(self.state, self.cfg))
            self._demand_cache = (key, now, demands)
        return self._demand_cache[2]

    def _restock_snapshot(self) -> dict:
        task = next(t for t in self.engine.tasks if t.key == "stock")
        stock = self.effective_config().stock
        if not task._spend_loaded:
            task._load_spend(time.monotonic())
        spent = task.spent_last_hour(time.monotonic())
        budget = max(0, (self.state.gold or 0) - stock.gold_reserve)
        if stock.max_spend_per_hour:
            budget = min(budget, max(0, stock.max_spend_per_hour - spent))
        entries = {e.key: e for e in task.priced_shop(self.shop())}
        demands = self.restock_demands()
        orders, notes = task.plan(self.shop(), stock, self.state.balls, self.state.items,
                                 self.state.gold or 0, time.monotonic(), demands, mutate=False)
        planned = {o.entry.key: o for o in orders}
        rules = []
        for rule in stock.rules:
            if not rule.enabled:
                continue
            key = f"{rule.kind}:{rule.id}"
            entry = entries.get(key)
            have = (self.state.balls if rule.kind == "ball" else self.state.items).get(rule.id, 0)
            demand = demands.get(key)
            rate = demand.rate_h if demand else None
            order = planned.get(key)
            rules.append({"key": key, "name": entry.name if entry else key, "have": have,
                          "below": demand.below if demand else rule.below,
                          "target": demand.target if demand else max(rule.target, rule.below),
                          "rate_h": round(rate, 1) if rate else None,
                          "coverage_minutes": round(have * 60 / rate, 1) if rate else None,
                          "source": demand.source if demand else "manual",
                          "minimum_batch": demand.minimum_batch if demand else 1,
                          "emergency": bool(demand and have <= demand.emergency_below),
                          "next_qty": order.qty if order else 0, "next_cost": order.cost if order else 0})
        needs_stock = any(r['have'] < r['below'] for r in rules)
        return {"enabled": task.enabled(self.cfg), "status": task.status, "rules": rules,
                "policy": "xp_investment" if self.cfg.xp_spending_enabled else "protected",
                "configured_gold_reserve": self.cfg.stock.gold_reserve,
                "protect_starting_gold": stock.protect_starting_gold,
                "current_gold": self.state.gold,
                "budget_blocked": task.enabled(self.cfg) and needs_stock and budget <= 0,
                "gold_reserve": stock.gold_reserve, "max_spend_per_hour": stock.max_spend_per_hour,
                "spent_last_hour": spent, "budget": budget, "adaptive": stock.adaptive.model_dump(),
                "plan_note": notes[0] if notes else "estoque suficiente" if not orders else "lote pronto para reposição"}

    def _access_snapshot(self) -> dict:
        controller = getattr(self.session, "interactions", None)
        ui = getattr(self.session, "ui", None)
        capture_evidence = None
        if (getattr(ui, "expected", None) or {}).get("t") == "ball.throw":
            capture_evidence = {"requests": ui.capture_requests,
                                "matching_request": ui.sent,
                                "matching_receipt": ui.capture_receipt is not None}
        started = getattr(controller, "pending_started_at", None)
        return {"mode": self.cfg.access.mode, "pending": getattr(controller, "pending", None),
                "pending_seconds": round(max(0, time.time() - started), 1) if started else None,
                "hidden_tab_policy": self.cfg.access.hidden_tab,
                "step": getattr(controller, "current_step", None),
                "last_failure": getattr(controller, "last_failure", None),
                "halted": getattr(controller, "halted", None),
                "halted_action": getattr(controller, "halted_action", None),
                "capture_evidence": capture_evidence,
                "recoverable": getattr(controller, "can_reconcile", False)}

    def _save_observation(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._economy_saved_at < 5:
            return
        self._economy_saved_at = now
        report = {"updated_at": time.time(), "status": self.status.value,
                  "schema_version": 2,
                  "actions_enabled": self.cfg.actions_enabled, "economy": self.economy.snapshot(),
                  "mode": {"mode": self.cfg.mode.mode, "spend_for_xp": self.cfg.mode.spend_for_xp},
                  "planner": {"metric": self.ranking_metric, "settings": self.cfg.mode.model_dump(),
                              "age_seconds": round(self.ranking_age_s(), 1) if self._ranking_at >= 0 else None,
                              "reward_calibration": self.meter.reward_snapshot(),
                              "ranking": [c.as_row() for c in self.ranking[:self.RANKING_ROWS]]},
                  "hunt_economy": self.hunt_economy.snapshot(),
                  "restock": self._restock_snapshot(), "access": self._access_snapshot(),
                  "tasks": self.engine.statuses(),
                  "automation": self._automation_snapshot(),
                  "capture_policy": self.effective_config().capture.model_dump(),
                  "diagnostics": self.diagnostics.snapshot(self.engine.tasks, now),
                  "browser": dict(self._browser_diagnostic),
                  "game": {"hunt_slug": self.state.hunt_slug, "in_center": self.state.in_center,
                           "trainer_level": self.state.level,
                           "active_pokemon": {k: v for k, v in (self.state.active_pokemon or {}).items()
                                              if k in ("id", "speciesId", "level", "hp", "maxHp")}},
                  "inventory": {**{f"ball:{k}": v for k, v in self.state.balls.items()},
                                **{f"item:{k}": v for k, v in self.state.items.items()}}}
        capture = next((task for task in self.engine.tasks if task.key == "capture"), None)
        if capture is not None:
            report["capture"] = {"tracked_corpses": len(capture.corpses),
                "targets_seen": capture.targets_seen, "expired_unattempted": capture.expired_unattempted,
                "awaiting_result": sum(c.thrown_at is not None for c in capture.corpses.values()),
                "throws": capture.throws, "caught": capture.caught, "unanswered": capture.unanswered,
                "visible_candidates": capture.visible_candidates,
                "eligible_candidates": capture.eligible_candidates,
                "estimated_input_seconds": round(capture.input_seconds, 2),
                "selection_replans": capture.selection_replans}
        try:
            write_text_atomic(paths.MEASURE_DIR / f"{self.id}.session.json",
                              json.dumps(report, ensure_ascii=False, indent=2))
        except OSError as exc:
            log.warning("não salvou a observação econômica: %s", exc)

    def _mode_summary(self) -> dict:
        task = next((t for t in self.engine.tasks if isinstance(t, ModeTask)), None)
        return dict(task.summary) if task else {}

    def _automation_snapshot(self) -> dict | None:
        auto = self.state.automation
        if not auto:
            return None
        out = {k: auto.get(k) for k in (
            "autoPotion", "potionIds", "hpLimiar", "autoRevive", "reviveIds", "autoVoltarHunt") if k in auto}
        ids = [*(auto.get("potionIds") or []), *(auto.get("reviveIds") or [])]
        out["nomes"] = {i: self.item_name(i) for i in ids}
        return out

    def item_name(self, item_id) -> str:
        """Nome do item: catálogo comum do jogo ou os itens próprios (itensNossos) do welcome."""
        try:
            item_id = int(item_id)
        except (TypeError, ValueError):
            return str(item_id)
        if item_id in ITEM_DB.items:
            return ITEM_DB.name(item_id)
        for it in self.state.catalogs.get("itensNossos") or []:
            if it.get("id") == item_id:
                return it.get("name") or f"Item {item_id}"
        return f"Item {item_id}"

    def _set_status(self, status: Status, detail: str = "") -> None:
        if self.status == Status.ONLINE and status != Status.ONLINE:
            self.economy.pause(count_gap=status != Status.STOPPED)
            self.hunt_economy.pause()
            self.hunt_economy.save(force=True)
        changed = (status, detail) != (self.status, self.status_detail)
        self.status, self.status_detail = status, detail
        if changed:
            self.listener.on_status(self.id, status, detail)
            if detail:
                self._log(f"{status.value}: {detail}")
            self.listener.on_snapshot(self.id, self.snapshot())

    def _log(self, text: str) -> None:
        log.info("[%s] %s", self.id, text)
        self.listener.on_log(self.id, text)

    def _close_recorder(self) -> None:
        if self.recorder is not None:
            self.recorder.close()
            self._log(f"gravação salva: {self.recorder.path.name if self.recorder.path else '?'}")
            self.recorder = None

    def _spawn(self, coro) -> None:
        """Tarefa da sessão atual: cancelada no stop()."""
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _detach(self, coro) -> None:
        """Tarefa que precisa sobreviver ao cancelamento das tarefas da sessão (ex.: o próprio fechamento)."""
        task = asyncio.ensure_future(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        task.add_done_callback(_log_task_error)


def _log_task_error(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is not None:
        log.error("tarefa de fundo falhou", exc_info=task.exception())
