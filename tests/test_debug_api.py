"""Real loopback HTTP probes using temporary support files, never a game account."""
from contextlib import contextmanager
import json
from pathlib import Path
import time
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from core.debug_api import DebugAPI, Reports, diagnose, ensure_started, main, request
from core.fileio import write_text_atomic


def fixture(data_dir, *, updated=None, **changes):
    write_text_atomic(data_dir / "config.json", json.dumps({"instances": [{"id": "conta1"}, {"id": "conta2"}]}))
    report = {"schema_version": 2, "updated_at": time.time() if updated is None else updated,
        "status": "online", "actions_enabled": True, "mode": {"mode": "xp", "spend_for_xp": True},
        "restock": {"budget": 500, "budget_blocked": False, "rules": []},
        "access": {"pending": None, "halted": None}, "tasks": [],
        "economy": {"balls_used": 42, "current_gold": 1500},
        "diagnostics": {"pid": 123, "code_fingerprint": "test-build",
                        "recent_actions": [{"action": "ball.throw", "status": "confirmed"}]}, **changes}
    write_text_atomic(data_dir / "measure" / "conta1.session.json", json.dumps(report))
    return report


@contextmanager
def service(data_dir):
    api = DebugAPI(data_dir).start()
    try:
        yield api
    finally:
        api.stop()


def http(api, path="/v1/health", *, auth=True, method="GET", headers=None):
    fields = {"Authorization": f"Bearer {api.token}"} if auth else {}
    fields.update(headers or {})
    req = Request(api.base_url + path, method=method, headers=fields)
    try:
        response = build_opener(ProxyHandler({})).open(req, timeout=3)
    except HTTPError as exc:
        response = exc
    with response:
        return response.status, json.load(response), response.headers


def test_http_serves_live_atomic_reports_and_cli_without_browser(tmp_path, capsys):
    fixture(tmp_path)
    with service(tmp_path) as api:
        assert api.server.server_address[0] == "127.0.0.1"
        assert request(tmp_path, "/v1/health")["telemetry"] == {"accounts": 2, "fresh": 1, "stale_or_missing": 1}
        report = request(tmp_path, "/v1/instances/conta1")
        assert report["available"] and not report["stale"]
        assert report["data"]["economy"]["balls_used"] == 42
        fixture(tmp_path, economy={"balls_used": 43})
        assert request(tmp_path, "/v1/instances/conta1")["data"]["economy"]["balls_used"] == 43
        assert main(["doctor", "conta1", "--data-dir", str(tmp_path)]) == 0
        assert json.loads(capsys.readouterr().out)["instance_id"] == "conta1"
        code, _, headers = http(api)
        assert code == 200 and headers["Cache-Control"] == "no-store"
        assert "Access-Control-Allow-Origin" not in headers
        assert api.token not in json.dumps(request(tmp_path, "/v1/health"))
    assert not (tmp_path / "debug-api.json").exists()


@pytest.mark.parametrize("options,status", [
    ({"auth": False}, 401), ({"headers": {"Authorization": "Bearer wrong"}}, 401),
    ({"headers": {"Origin": "https://other.invalid"}}, 403),
    ({"headers": {"Host": "other.invalid"}}, 403),
    ({"method": "POST"}, 405), ({"method": "DELETE"}, 405),
    ({"path": "/v1/instances/../config.json"}, 404),
    ({"path": "/v1/instances/%2e%2e%2fconfig"}, 404),
    ({"path": "/v1/health?token=wrong", "auth": False}, 401),
    ({"path": "/v1/instances/unknown"}, 404),
])
def test_no_unauthorized_access_writes_or_arbitrary_files(tmp_path, options, status):
    fixture(tmp_path)
    before = (tmp_path / "config.json").read_bytes()
    with service(tmp_path) as api:
        code, _, _ = http(api, **options)
        assert code == status
    assert (tmp_path / "config.json").read_bytes() == before


def test_stale_or_missing_bot_data_does_not_make_api_unresponsive(tmp_path):
    fixture(tmp_path, updated=time.time() - 120)
    with service(tmp_path) as api:
        assert request(tmp_path, "/v1/health")["status"] == "ok"
        report = request(tmp_path, "/v1/instances/conta1/diagnosis")
        assert report["stale"] and [f["code"] for f in report["findings"]] == ["telemetry_stale"]
        assert request(tmp_path, "/v1/instances/conta2")["error"] == "no_observation"
        (tmp_path / "measure" / "conta1.session.json").write_text("{broken", encoding="utf-8")
        assert request(tmp_path, "/v1/instances/conta1")["error"] == "unreadable_observation"
        assert request(tmp_path, "/v1/health")["status"] == "ok"


def test_forward_clock_jump_is_not_fresh_telemetry(tmp_path):
    fixture(tmp_path, updated=200)
    assert Reports(tmp_path, clock=lambda: 100).report("conta1")["stale"]


def test_reports_preserve_debug_data_but_exclude_credentials_and_raw_sections(tmp_path):
    fixture(tmp_path, token="TOP-SECRET", chat="PRIVATE-CHAT", cookies="COOKIE",
            raw_browser_traffic="PRIVATE-TRAFFIC", economy={"gold": 50, "accessToken": "NESTED-SECRET"},
            diagnostics={"pid": 123, "recent_actions": [
                {"action": "ball.throw", "slot": n, "status": "confirmed"} for n in range(60)]})
    with service(tmp_path):
        result = request(tmp_path, "/v1/instances/conta1")
        encoded = json.dumps(result)
        assert all(secret not in encoded for secret in ("TOP-SECRET", "PRIVATE-CHAT", "COOKIE", "NESTED-SECRET", "PRIVATE-TRAFFIC"))
        assert result["data"]["economy"]["gold"] == 50
        rows = request(tmp_path, "/v1/instances/conta1/actions")["actions"]
        assert len(rows) == 40 and rows[0]["slot"] == 20


def test_doctor_separates_observed_blockers_from_unavailable_browser_data(tmp_path):
    now = time.time()
    fixture(tmp_path, updated=now, access={"pending": "hunt.select", "pending_seconds": 90,
          "halted": "hunt.select: outcome unknown", "last_failure": {"selector": "#f-mapa"},
          "hidden_tab_policy": "pause"},
        browser={"available": True, "observed_at": now - 1, "visibility": "hidden", "map_open": True},
        restock={"budget_blocked": True, "rules": [{"key": "ball:4", "have": 0}]},
        diagnostics={"recent_actions": [{"status": "not_completed"}] * 3})
    result = diagnose(Reports(tmp_path).report("conta1"))
    codes = {f["code"] for f in result["findings"]}
    assert {"access_halted", "action_slow", "tab_hidden", "map_open", "supply_empty",
            "restock_budget_blocked", "repeated_action_failure"} <= codes
    assert result["last_failure"]["selector"] == "#f-mapa"
    fixture(tmp_path, updated=now, browser={"available": True, "observed_at": now - 60, "map_open": True})
    codes = {f["code"] for f in diagnose(Reports(tmp_path).report("conta1"))["findings"]}
    assert "map_open" not in codes and "browser_observation_unavailable" in codes


def test_startup_reuses_same_checkout_service_and_recovers_stale_descriptor(tmp_path):
    fixture(tmp_path)
    with service(tmp_path) as first:
        assert ensure_started(tmp_path) is None
        assert request(tmp_path, "/v1/health")["service_id"] == first.service_id
    write_text_atomic(tmp_path / "debug-api.json", '{"base_url": "https://remote.invalid", "token": "secret"}')
    api = ensure_started(tmp_path)
    try:
        assert api is not None and request(tmp_path, "/v1/health")["status"] == "ok"
    finally:
        api.stop()


def test_openapi_describes_authenticated_routes_and_bounded_controls(tmp_path):
    with service(tmp_path):
        schema = request(tmp_path, "/v1/openapi.json")
        assert schema["security"] == [{"localBearer": []}]
        writes = {path for path, operations in schema["paths"].items() if "post" in operations}
        assert writes == {"/v1/app/control", "/v1/instances/{instance_id}/control"}
        assert schema["paths"]["/v1/app/control"]["post"]["requestBody"]["content"]["application/json"]["schema"]["additionalProperties"] is False


def test_no_discovery_file_produces_actionable_cli_error(tmp_path, capsys):
    assert main(["health", "--data-dir", str(tmp_path)]) == 1
    assert "python -m core.debug_api serve" in capsys.readouterr().err


def test_stopped_account_publishes_support_state_without_gold(tmp_path, monkeypatch):
    from core import paths
    from core.config import AppConfig
    from core.instance import Instance
    from tests.test_economy import Listener
    monkeypatch.setattr(paths, "MEASURE_DIR", tmp_path)
    cfg = AppConfig()
    inst = Instance(cfg, cfg.instances[0], Listener())
    assert inst.economy.start_gold is None
    inst._save_observation(force=True)
    data = json.loads((tmp_path / "conta1.session.json").read_text(encoding="utf-8"))
    assert data["status"] == "parada" and not data["browser"]["available"]
    assert data["capture"]["tracked_corpses"] == 0 and "inventory" in data


def test_browser_observer_errors_are_bounded_and_do_not_stop_heartbeat(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from core import paths
    from core.config import AppConfig
    from core.instance import Instance
    from tests.test_economy import Listener
    monkeypatch.setattr(paths, "MEASURE_DIR", tmp_path)
    cfg = AppConfig()
    inst = Instance(cfg, cfg.instances[0], Listener())
    class UI:
        async def debug_snapshot(self, selector):
            raise RuntimeError("PRIVATE-ERROR-TEXT")
    async def scenario():
        inst.session = SimpleNamespace(ui=UI(), interactions=None)
        pending = asyncio.create_task(inst._observe_browser())
        await asyncio.sleep(0)
        assert inst._browser_diagnostic["reason"] == "RuntimeError"
        inst._save_observation(force=True)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    asyncio.run(scenario())
    assert "PRIVATE-ERROR-TEXT" not in (tmp_path / "conta1.session.json").read_text(encoding="utf-8")
