"""Uma janela de navegador por conta, com perfil próprio e persistente.

- Perfil em %LOCALAPPDATA%/OaksLab/profiles/<conta> (fora do projeto, longe do OneDrive): cookies e localStorage ficam guardados, então o
  login (manual, por causa do captcha) é feito uma vez só.
- Flags que impedem o Chromium de desacelerar a aba quando ela está em 2º plano
  ou minimizada (o jogo só caça com a aba aberta).
- Lê todas as mensagens do WebSocket do jogo pelos eventos do Playwright e envia
  ações pelo hook.js.
"""
from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import time
from pathlib import Path
from typing import Awaitable, Callable

from playwright.async_api import BrowserContext, Page, Playwright, WebSocket

from core.actions import ALLOWED_TYPES, FIELD_RULES, check_allowed
from core.behavior import BehaviorRecorder
from core.state import GameState
from core.timing import AccessConfig, ActionKind, TimingContext, TimingPolicy
from browser.interaction import InteractionController
from browser.pokeidle import PokeIdleUI

HOOK_FILE = Path(__file__).with_name("hook.js")
log = logging.getLogger(__name__)

KEEP_AWAKE_ARGS = [
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-features=CalculateNativeWinOcclusion,IntensiveWakeUpThrottling",
]

FrameHandler = Callable[[str, "str | bytes"], None]
EventHandler = Callable[[str, dict], None]


def build_hook_script() -> str:
    source = HOOK_FILE.read_text(encoding="utf-8")
    return (source
            .replace("__ALLOWED_TYPES__", json.dumps(sorted(ALLOWED_TYPES)))
            .replace("__FIELD_RULES__", json.dumps(FIELD_RULES)))


class BrowserSession:
    def __init__(
        self,
        profile_dir: Path,
        url: str,
        channel: str,
        on_frame: FrameHandler,
        on_event: EventHandler,
        headless: bool = False,
        host_hwnd: int | None = None,
        on_browser_window: Callable[[int | None], None] | None = None,
        access: AccessConfig | None = None,
        state: Callable[[], GameState] | None = None,
        can_act: Callable[[], bool] = lambda: True,
        before_input: Callable[[], Awaitable[None]] | None = None,
        behavior_folder: Path | None = None,
        behavior_mode: Callable[[], str] = lambda: "manual",
    ) -> None:
        self.profile_dir = profile_dir
        self.url = url
        self.channel = channel
        self.on_frame = on_frame
        self.on_event = on_event
        self.headless = headless
        self.host_hwnd = host_hwnd
        self.on_browser_window = on_browser_window or (lambda _hwnd: None)
        self.context: BrowserContext | None = None
        self.page: Page | None = None
        self._native_hwnd: int | None = None
        self._game_host = _host(url)
        self.access = (access or AccessConfig()).model_copy(deep=True)
        self._state = state or GameState
        self._can_act, self._before_input = can_act, before_input
        self._behavior_folder, self._behavior_mode = behavior_folder, behavior_mode
        self.behavior: BehaviorRecorder | None = None
        self.interactions: InteractionController | None = None
        self.ui: PokeIdleUI | None = None
        self._send_lock = asyncio.Lock()
        self._timing = TimingPolicy(self.access.timing)
        self._last_message: dict | None = None
        self._last_protocol_at: float | None = None
        self._last_protocol_message: dict | None = None

    async def start(self, pw: Playwright, on_closed: Callable[[], Awaitable[None] | None]) -> None:
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        kwargs = dict(
            user_data_dir=str(self.profile_dir),
            headless=self.headless,
            no_viewport=True,
            chromium_sandbox=True,
            # Keep Chromium out of app mode, but hide browser chrome so only
            # the page is visible inside the account quadrant. The app's own
            # maximize/restore control manages the pane size.
            args=[
                *KEEP_AWAKE_ARGS,
                "--window-size=1600,900",
                # A smaller device scale factor gives the game a wider CSS
                # viewport in each 2x2 tile, preventing its mobile/stacked
                # responsive breakpoint from activating.
                "--force-device-scale-factor=0.5",
                "--kiosk",
            ],
        )
        if self.channel != "chromium":
            kwargs["channel"] = self.channel
        self.context = await pw.chromium.launch_persistent_context(**kwargs)
        self.context.on("close", lambda _ctx: self._context_closed(on_closed))
        await self.context.expose_binding("__pokebotEmit", self._on_hook_event)
        await self.context.add_init_script(script=build_hook_script())
        if self.access.record_behavior and self._behavior_folder is not None:
            self.behavior = BehaviorRecorder(self._behavior_folder)
            await self.context.expose_binding("__oaksStudy", self._on_behavior)
            await self.context.add_init_script(script=Path(__file__).with_name("behavior.js").read_text(encoding="utf-8"))

        self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()
        if self.access.mode == "browser":
            self.ui = PokeIdleUI(self.page, self._state)
            self.interactions = InteractionController(self.page, self.access,
                emit=lambda row: self._record_behavior("behavior", row), before_input=self._before_input)
        self.page.on("websocket", self._on_websocket)
        # A aba do jogo é a conta: fechada (mesmo com outras abas abertas) vale como janela fechada.
        self.page.on("close", lambda _page: on_closed())
        self.page.on("crash", lambda _page: self.on_event("page-crash", {}))
        await self.page.goto(self.url, wait_until="domcontentloaded")
        if self.host_hwnd:
            await self._embed_in_host()

    async def _embed_in_host(self) -> None:
        if self.page is None:
            return
        marker = f"OaksLab-{self.profile_dir.name}"
        await self.page.evaluate("""title => {
            const pin = () => { if (document.title !== title) document.title = title; };
            if (document.head) {
              new MutationObserver(pin).observe(document.head, {subtree: true, childList: true, characterData: true});
            }
            pin();
          }""", marker)
        try:
            hwnd = await asyncio.to_thread(_find_window_by_title, marker, 12.0)
            if hwnd is None or not await asyncio.to_thread(_embed_window, hwnd, int(self.host_hwnd)):
                self.on_event("embed-failed", {"account": self.profile_dir.name})
                return
        except Exception as exc:
            self.on_event("embed-failed", {"account": self.profile_dir.name, "error": str(exc)})
            return
        self._native_hwnd = hwnd
        self.on_browser_window(hwnd)

    def _context_closed(self, on_closed: Callable[[], Awaitable[None] | None]) -> None:
        self._native_hwnd = None
        self.on_browser_window(None)
        on_closed()

    async def stop(self) -> None:
        self._native_hwnd = None
        self.on_browser_window(None)
        try:
            if self.context is not None:
                ctx, self.context = self.context, None
                await ctx.close()
        finally:
            if self.behavior is not None:
                self.behavior.close()
                self.behavior = None

    async def send(self, msg: dict, *, valid: Callable[[], bool] = lambda: True) -> dict:
        check_allowed(msg)
        async with self._send_lock:
            if self.page is None or not self._can_act() or not valid():
                return {"ok": False, "erro": "navegador fechado ou ação cancelada"}
            if self.access.mode == "browser":
                # Keep the original observer/plan intact until a late navigation
                # result is reconciled. Building another plan resets its evidence.
                await self.recover()
                if self.interactions.halted:
                    return {"ok": False, "erro": self.interactions.halted}
                for _ in range(64):
                    if msg["t"] == "auto.set" and not self.ui.automation_changes(msg):
                        return {"ok": True}
                    try:
                        plan = await self.ui.plan(msg, valid)
                    except (ValueError, KeyError, TypeError) as exc:
                        return {"ok": False, "erro": str(exc)}
                    result = await self.interactions.execute(plan, self._can_act)
                    if not result.ok or msg["t"] != "auto.set":
                        return {"ok": result.ok, "erro": result.status, "submitted": result.submitted}
                return {"ok": False, "erro": "limite de ajustes da automação atingido"}
            if self.access.mode == "timed_protocol":
                if not await self.hook_ready():
                    return {"ok": False, "erro": "conexão não está pronta"}
                kind = ActionKind.MENU if msg["t"] in ("hunt.select", "centro.ir") else ActionKind.NEW_TARGET
                delay = self._timing.delay_ms(kind, TimingContext(repeated=msg == self._last_message))
                await asyncio.sleep(delay / 1000)
                if not self._can_act() or not valid() or not await self.hook_ready():
                    return {"ok": False, "erro": "estado mudou durante a espera"}
                if self.access.hidden_tab == "pause" and not await self.page.evaluate("() => !document.hidden"):
                    return {"ok": False, "erro": "aba oculta"}
            result = await self.page.evaluate(
                "m => window.__pokebot ? window.__pokebot.send(m) : {ok: false, erro: 'hook ausente'}", msg)
            if result.get("ok"):
                self._last_message = dict(msg)
            return result

    async def recover(self):
        if self.interactions is not None:
            return await self.interactions.recover(self._can_act)
        return None

    async def hook_ready(self) -> bool:
        if self.page is None:
            return False
        return bool(await self.page.evaluate("() => !!window.__pokebot && window.__pokebot.ready()"))

    async def set_zoom(self, percent: int) -> None:
        """Applies a visual zoom to the game page without changing its window size."""
        if self.page is None or self.page.is_closed():
            return
        percent = max(50, min(200, int(percent)))
        await self.page.evaluate(
            "percent => { document.documentElement.style.zoom = `${percent}%`; }", percent
        )

    # ---- eventos ----
    def _on_websocket(self, ws: WebSocket) -> None:
        if _host(ws.url) != self._game_host:
            return
        ws.on("framereceived", lambda payload: self._frame("in", payload))
        ws.on("framesent", lambda payload: self._frame("out", payload))

    def _frame(self, direction: str, payload: str | bytes) -> None:
        if self.behavior is not None and direction == "out" and isinstance(payload, str):
            try:
                msg = json.loads(payload)
                if isinstance(msg, dict) and msg.get("t") in ALLOWED_TYPES:
                    now = time.monotonic()
                    kind = (ActionKind.REPEAT if msg == self._last_protocol_message else
                            ActionKind.MENU if msg["t"] in ("hunt.select", "centro.ir") else ActionKind.NEW_TARGET)
                    row = {"event": "protocol_action", "action_type": kind.value}
                    if self._last_protocol_at is not None:
                        row["interval_ms"] = (now - self._last_protocol_at) * 1000
                    self._record_behavior("behavior", row)
                    self._last_protocol_at, self._last_protocol_message = now, msg
            except (ValueError, TypeError):
                pass
        if self.ui is not None:
            self.ui.observe(direction, payload)
        self.on_frame(direction, payload)

    def _on_behavior(self, source, kind, data) -> None:
        if self.page is not None and source.get("frame") == self.page.main_frame and _host(self.page.url) == self._game_host:
            self._record_behavior(kind, data)

    def _record_behavior(self, kind, data) -> None:
        if self.behavior is not None:
            try:
                self.behavior.record(kind, data, self._behavior_mode())
            except (OSError, ValueError, TypeError):
                log.exception("behavior recording failed")

    def _on_hook_event(self, _source, kind: str, data: dict | None) -> None:
        self.on_event(kind, data or {})


def open_normal_browser(channel_exe: Path, profile_dir: Path, url: str) -> subprocess.Popen:
    """Abre o navegador SEM automação, no mesmo perfil, para fazer o login à mão.

    Útil se o captcha do login não passar na janela controlada pelo bot.
    Feche essa janela antes de iniciar o bot nesta conta.
    """
    profile_dir.mkdir(parents=True, exist_ok=True)
    return subprocess.Popen([
        str(channel_exe), f"--user-data-dir={profile_dir}", "--no-first-run",
        "--disable-background-mode", "--new-window", url,
    ])


def find_browser_exe(channel: str) -> Path | None:
    import os

    candidates = {
        "chrome": [r"Google\Chrome\Application\chrome.exe"],
        "msedge": [r"Microsoft\Edge\Application\msedge.exe"],
    }.get(channel, [])
    roots = [os.environ.get(k) for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
    for root in filter(None, roots):
        for rel in candidates:
            p = Path(root) / rel
            if p.exists():
                return p
    return None


def _host(url: str) -> str:
    from urllib.parse import urlparse

    return urlparse(url.replace("wss://", "https://").replace("ws://", "http://")).netloc


def _find_window_by_title(marker: str, timeout: float) -> int | None:
    """Localiza a janela Chromium pelo título temporário único da conta (Windows)."""
    import ctypes
    import time

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    is_visible = user32.IsWindowVisible
    is_visible.argtypes = [ctypes.c_void_p]
    is_visible.restype = ctypes.c_bool
    get_text = user32.GetWindowTextW
    get_text.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    get_text.restype = ctypes.c_int
    enum_windows = user32.EnumWindows
    enum_windows.argtypes = [enum_proc, ctypes.c_void_p]
    enum_windows.restype = ctypes.c_bool
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found: list[int] = []

        def visit(hwnd, _):
            if is_visible(hwnd):
                title = ctypes.create_unicode_buffer(512)
                get_text(hwnd, title, len(title))
                if marker in title.value:
                    found.append(int(hwnd.value if isinstance(hwnd, ctypes.c_void_p) else hwnd))
                    return False
            return True

        enum_windows(enum_proc(visit), None)
        if found:
            return found[0]
        time.sleep(0.1)
    return None


def _embed_window(hwnd: int, parent_hwnd: int) -> bool:
    """Reparenta a janela Chromium para um painel Qt nativo."""
    import ctypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    hwnd_ptr, parent_ptr = ctypes.c_void_p(hwnd), ctypes.c_void_p(parent_hwnd)
    get_style = user32.GetWindowLongPtrW
    get_style.argtypes = [ctypes.c_void_p, ctypes.c_int]
    get_style.restype = ctypes.c_ssize_t
    set_style = user32.SetWindowLongPtrW
    set_style.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
    set_style.restype = ctypes.c_ssize_t
    set_parent = user32.SetParent
    set_parent.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    set_parent.restype = ctypes.c_void_p
    ctypes.set_last_error(0)
    old_parent = set_parent(hwnd_ptr, parent_ptr)
    if not old_parent and ctypes.get_last_error():
        return False
    style = get_style(hwnd_ptr, -16)
    remove = 0x80000000 | 0x00C00000 | 0x00040000 | 0x00020000 | 0x00010000 | 0x00080000
    child_style = (style & ~remove) | 0x40000000 | 0x10000000
    set_style(hwnd_ptr, -16, child_style)
    rect = (ctypes.c_long * 4)()
    get_client_rect = user32.GetClientRect
    get_client_rect.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    get_client_rect.restype = ctypes.c_bool
    get_client_rect(parent_ptr, ctypes.byref(rect))
    width, height = max(1, rect[2]), max(1, rect[3])
    set_pos = user32.SetWindowPos
    set_pos.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                        ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    set_pos.restype = ctypes.c_bool
    return bool(set_pos(hwnd_ptr, None, 0, 0, width, height, 0x0004 | 0x0020 | 0x0040))
