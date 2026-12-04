"""Motor do bot rodando numa thread própria, com o seu loop asyncio.

A interface (Qt) vive na thread principal e só conversa com o motor por aqui:
`start_instance`, `stop_instance`, `shutdown`. O Playwright é aberto uma vez e
compartilhado pelas instâncias.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from concurrent.futures import Future

from playwright.async_api import Playwright, async_playwright

from core.config import AppConfig
from core.instance import Instance, InstanceListener

log = logging.getLogger(__name__)


class BotRuntime:
    def __init__(self, cfg: AppConfig, listener: InstanceListener, headless: bool = False) -> None:
        self.cfg = cfg
        self.listener = listener
        self.headless = headless
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, name="bot-runtime", daemon=True)
        self._shutdown_future: Future | None = None
        self._pw_cm = None
        self._pw: Playwright | None = None
        self._pw_lock = asyncio.Lock()  # "Iniciar contas ativas" abre várias ao mesmo tempo
        self.instances: dict[str, Instance] = {
            ic.id: Instance(cfg, ic, listener, headless=headless) for ic in cfg.instances
        }

    # ---- thread ----
    def start(self) -> None:
        self._thread.start()
        self.submit(self._publish_initial_diagnostics(), "publicar diagnóstico inicial")

    async def _publish_initial_diagnostics(self) -> None:
        for instance in self.instances.values():
            instance._save_observation(force=True)

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def submit(self, coro, what: str = "comando do motor") -> Future:
        """Agenda no loop do motor. Um erro que escapar vai para o log (nunca some calado)."""
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        fut.add_done_callback(lambda f: _log_failure(f, what))
        return fut

    # ---- comandos (chamados pela interface) ----
    def start_instance(self, instance_id: str, host_hwnd: int | None = None) -> Future:
        return self.submit(self._start_instance(instance_id, host_hwnd), f"iniciar {instance_id}")

    def stop_instance(self, instance_id: str) -> Future:
        return self.submit(self.instances[instance_id].stop(), f"parar {instance_id}")

    def control_instance(self, instance_id: str, action: str, host_hwnd=None, config=None) -> Future:
        return self.submit(self._control_instance(instance_id, action, host_hwnd, config),
                           f"controle local {action} {instance_id}")

    async def _control_instance(self, instance_id, action, host_hwnd, config):
        inst = self.instances[instance_id]
        if action in ("pause", "resume"):
            inst.update_config(config)
            if action == "pause":
                # Disallow new input immediately, then let an already submitted
                # action reconcile before reporting a completed pause.
                async with inst._send_lock:
                    pass
        elif action == "stop":
            await inst.stop()
        elif action in ("start", "restart"):
            if action == "restart":
                zoom = inst._zoom_percent
                await inst.stop()
                # Reopening must not reuse old corpse/receipt/task queues.
                inst = Instance(self.cfg, inst.cfg, self.listener, headless=self.headless)
                inst._zoom_percent = zoom
                self.instances[instance_id] = inst
            await self._start_instance(instance_id, host_hwnd)
            if not inst.browser_open:
                raise RuntimeError("account_open_failed")
        else:
            raise ValueError("unsupported control action")
        inst._save_observation(force=True)
        return {"instance_id": instance_id, "status": inst.status.value,
                "browser_open": inst.browser_open, "actions_enabled": inst.cfg.actions_enabled,
                "halted": bool(inst.action_block_reason())}

    def set_instance_zoom(self, instance_id: str, percent: int) -> Future:
        return self.submit(self.instances[instance_id].set_zoom(percent))

    def update_instance_config(self, cfg) -> Future:
        async def apply() -> None:
            self.instances[cfg.id].update_config(cfg)
        return self.submit(apply(), f"configurar {cfg.id}")

    def request_shutdown(self) -> Future:
        """Begin closing without blocking the GUI thread hosting Chromium."""
        if self._shutdown_future is None:
            self._shutdown_future = self.submit(self._shutdown(), "encerrar o motor")
        return self._shutdown_future

    def shutdown(self, timeout: float = 15.0) -> None:
        try:
            self.request_shutdown().result(timeout=timeout)
        except Exception:
            log.exception("erro ao encerrar o motor")
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(timeout=5)

    # ---- implementação ----
    async def _playwright(self) -> Playwright:
        async with self._pw_lock:
            if self._pw is None:
                cm = async_playwright()
                self._pw = await cm.start()
                self._pw_cm = cm
            return self._pw

    async def _start_instance(self, instance_id: str, host_hwnd: int | None = None) -> None:
        inst = self.instances[instance_id]
        try:
            pw = await self._playwright()
        except Exception as exc:
            log.exception("Playwright não iniciou")
            inst.report_error(f"não iniciou o Playwright: {exc}")
            return
        await inst.start(pw, host_hwnd)

    async def _shutdown(self) -> None:
        await asyncio.gather(*(i.stop() for i in self.instances.values()), return_exceptions=True)
        if self._pw_cm is not None:
            await self._pw_cm.__aexit__(None, None, None)
            self._pw = self._pw_cm = None


def _log_failure(fut: Future, what: str) -> None:
    if fut.cancelled():
        return
    exc = fut.exception()
    if exc is not None:
        log.error("%s falhou", what, exc_info=exc)
