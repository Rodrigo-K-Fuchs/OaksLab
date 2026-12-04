"""Authenticated lifecycle commands use durable receipts, never desktop clicks."""
from concurrent.futures import Future, ThreadPoolExecutor
import json
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
import uuid

import pytest
from PySide6.QtWidgets import QApplication, QWidget

from app.control import AppControl
from core.config import AppConfig
from core.control import ControlError, ControlStore
from core.debug_api import DebugAPI, request
from core.runtime import BotRuntime


def setup_store(tmp_path, clock=None):
    store = ControlStore(tmp_path, **({"clock": clock} if clock else {}))
    session = uuid.uuid4().hex
    store.publish(session, pid=123, status="ready", instance_ids=["conta1"])
    payload = {"request_id": uuid.uuid4().hex, "app_session": session, "action": "pause"}
    return store, payload


def test_concurrent_duplicate_delivery_and_claim_execute_once(tmp_path):
    store, payload = setup_store(tmp_path)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: store.submit(payload, "conta1"), range(4)))
        claims = list(pool.map(lambda _: store.claim(payload["app_session"]), range(4)))
    assert len({r["command_id"] for r in results}) == 1
    assert sum(c is not None for c in claims) == 1
    store.finish(payload["request_id"], "completed", {"actions_enabled": False})
    assert store.submit(payload, "conta1")["status"] == "completed"
    with pytest.raises(ControlError, match="request_id_conflict"):
        store.submit({**payload, "action": "resume"}, "conta1")


def test_stale_generation_and_expiry_never_execute(tmp_path):
    now = [100.0]
    store, payload = setup_store(tmp_path, lambda: now[0])
    row = store.submit(payload, "conta1")
    now[0] += 31
    assert store.claim(payload["app_session"]) is None
    assert store.get(row["command_id"])["status"] == "expired"
    with pytest.raises(ControlError, match="runtime_unavailable"):
        store.submit({**payload, "request_id": uuid.uuid4().hex}, "conta1")
    store.publish(uuid.uuid4().hex, pid=234, status="ready", instance_ids=["conta1"])
    with pytest.raises(ControlError, match="runtime_changed"):
        store.submit({**payload, "request_id": uuid.uuid4().hex}, "conta1")


def test_queue_is_bounded_and_prior_process_work_is_not_replayed(tmp_path):
    store, payload = setup_store(tmp_path)
    for _ in range(16):
        store.submit({**payload, "request_id": uuid.uuid4().hex}, "conta1")
    with pytest.raises(ControlError, match="control_queue_full"):
        store.submit(payload, "conta1")
    claimed = store.claim(payload["app_session"])
    new_session = uuid.uuid4().hex
    store.abandon_previous(new_session)
    assert store.claim(new_session) is None
    assert store.get(claimed["command_id"])["status"] == "interrupted"


def test_http_control_rejects_browser_origins_wrong_tokens_and_extra_fields(tmp_path):
    store, payload = setup_store(tmp_path)
    api = DebugAPI(tmp_path).start()
    try:
        def post(body, headers=None):
            fields = {"Authorization": "Bearer " + api.token, "Content-Type": "application/json", **(headers or {})}
            req = Request(api.base_url + "/v1/instances/conta1/control", data=json.dumps(body).encode(), headers=fields)
            try:
                response = build_opener(ProxyHandler({})).open(req, timeout=3)
            except HTTPError as exc:
                response = exc
            with response:
                return response.status, json.load(response)
        for headers, expected in (({"Authorization": "Bearer wrong"}, 401),
                                  ({"Origin": "https://example.invalid"}, 403), ({"Host": "example.invalid"}, 403)):
            assert post(payload, headers)[0] == expected
        assert post({**payload, "action": "eval"})[0] == 400
        assert post({**payload, "python": "print('no')"})[0] == 400
        assert store.claim(payload["app_session"]) is None
        status, receipt = post(payload)
        assert status == 202 and receipt["status"] == "queued"
        assert request(tmp_path, "/v1/commands/" + receipt["command_id"])["status"] == "queued"
        assert request(tmp_path, "/v1/runtime")["app_session"] == payload["app_session"]
    finally:
        api.stop()


@pytest.fixture
def app_control(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    cfg = AppConfig()
    monkeypatch.setattr(AppConfig, "save", lambda self: None)
    class Window(QWidget):
        _shutdown_future = None
        closed = 0
        def __init__(self):
            super().__init__()
            self.deck = SimpleNamespace(_focus_id="conta1", browser_host_handle=lambda _: 42,
                                        focus_instance=lambda iid: setattr(self.deck, '_focus_id', iid))
        def close(self):
            self.closed += 1
    class Runtime:
        def __init__(self):
            self.instances = {"conta1": SimpleNamespace(browser_open=True)}
            self.calls = []
        def control_instance(self, iid, action, handle=None, config=None):
            future = Future()
            self.calls.append((iid, action, handle, config, future))
            return future
    runtime, window = Runtime(), Window()
    control = AppControl(window, cfg, runtime, data_dir=tmp_path)
    control.timer.stop()
    yield control, runtime, window, cfg
    control.close()
    window.deleteLater()
    app.processEvents()


def enqueue(control, action, instance_id="conta1"):
    return control.store.submit({"request_id": uuid.uuid4().hex, "app_session": control.session,
                                 "action": action}, instance_id)


def test_pause_receipt_waits_for_runtime_and_does_not_clear_halt(app_control):
    control, runtime, window, cfg = app_control
    job = enqueue(control, "pause")
    control.tick()
    assert cfg.instance("conta1").actions_enabled is False
    assert runtime.calls[0][1] == "pause" and window.closed == 0
    assert control.store.get(job["command_id"])["status"] == "running"
    runtime.calls[0][-1].set_result({"actions_enabled": False, "halted": True})
    control.tick()
    assert control.store.get(job["command_id"])["result"]["halted"] is True
    assert control.store.get(job["command_id"])["status"] == "completed"


def test_command_failure_is_reported_without_private_error_text(app_control):
    control, runtime, _, _ = app_control
    job = enqueue(control, "restart")
    control.tick()
    assert runtime.calls[0][1:3] == ("restart", 42)
    runtime.calls[0][-1].set_exception(RuntimeError("PRIVATE TOKEN ERROR"))
    control.tick()
    receipt = control.store.get(job["command_id"])
    assert receipt["status"] == "failed" and receipt["result"] == {"error": "RuntimeError"}


def test_runtime_pause_waits_for_inflight_action_without_clearing_halt(tmp_path):
    import asyncio
    from core.instance import Status
    cfg = AppConfig()
    class Instance:
        status, browser_open = Status.ONLINE, True
        def __init__(self):
            self.cfg = cfg.instances[0]
            self._send_lock = asyncio.Lock()
        def update_config(self, config):
            self.cfg = config
        def _save_observation(self, **_):
            pass
        def action_block_reason(self):
            return "unknown submitted action"
    async def scenario():
        inst = Instance()
        runtime = SimpleNamespace(instances={"conta1": inst})
        await inst._send_lock.acquire()
        pending = asyncio.create_task(BotRuntime._control_instance(runtime, "conta1", "pause", None,
                                     inst.cfg.model_copy(update={"actions_enabled": False})))
        await asyncio.sleep(0)
        assert not inst.cfg.actions_enabled and not pending.done()
        inst._send_lock.release()
        result = await pending
        assert result["halted"] and not result["actions_enabled"]
    asyncio.run(scenario())


def test_runtime_reopen_replaces_old_capture_queue_before_opening(monkeypatch):
    import asyncio
    from core.instance import Status
    cfg = AppConfig()
    events = []
    class Instance:
        status, browser_open, _zoom_percent = Status.ONLINE, True, 175
        def __init__(self, *_args, **_kwargs):
            self.cfg = cfg.instances[0]
            self.queue = []
        async def stop(self):
            self.browser_open = False
            events.append("closed")
        def _save_observation(self, **_):
            pass
        def action_block_reason(self):
            return None
    old = Instance()
    old.queue = ["old pending corpse"]
    runtime = SimpleNamespace(instances={"conta1": old}, cfg=cfg, listener=None, headless=True)
    async def open_account(iid, handle):
        assert runtime.instances[iid] is not old and runtime.instances[iid].queue == []
        assert events == ["closed"] and handle == 42
        events.append("opened")
    runtime._start_instance = open_account
    monkeypatch.setattr('core.runtime.Instance', Instance)
    result = asyncio.run(BotRuntime._control_instance(runtime, "conta1", "restart", 42, None))
    assert result["browser_open"] and events == ["closed", "opened"]
    assert runtime.instances["conta1"]._zoom_percent == 175


def test_app_restart_uses_fixed_entrypoint_and_restores_only_open_accounts(app_control, tmp_path, monkeypatch):
    control, runtime, window, cfg = app_control
    runtime.instances["conta2"] = SimpleNamespace(browser_open=False)
    job = enqueue(control, "restart", None)
    control.tick()
    assert window.closed == 1 and control.state == "restarting"
    receipt = control.store.get(job["command_id"])
    assert receipt["status"] == "restarting" and receipt["result"]["resume_instances"] == ["conta1"]
    launches = []
    monkeypatch.setattr('app.control.subprocess.Popen', lambda args, **kw: launches.append((args, kw)))
    control.relaunch()
    assert launches[0][0][1:] == ["-m", "app.main", "--resume-command", job["command_id"]]
    assert not launches[0][1].get("shell")
    restored = AppControl(window, cfg, runtime, data_dir=tmp_path, resume_command=job["command_id"])
    restored.timer.stop()
    assert runtime.calls[-1][0:3] == ("conta1", "start", 42)
    assert restored.session != control.session
    assert restored.store.get(job["command_id"])["status"] == "resuming"
    runtime.calls[-1][-1].set_result({"instance_id": "conta1", "browser_open": True})
    restored.tick()
    receipt = restored.store.get(job["command_id"])
    assert receipt["status"] == "completed" and receipt["result"]["app_session"] == restored.session
    with pytest.raises(ControlError, match="invalid_restart_receipt"):
        restored.store.resume_restart(job["command_id"])
    restored.close()
