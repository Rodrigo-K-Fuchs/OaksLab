"""Local, authenticated support API with bounded lifecycle controls.

python -m core.debug_api serve
python -m core.debug_api health|instances|snapshot|actions|doctor [conta1]
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import sys
import threading
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from core import paths
from core.control import ControlError, ControlStore
from core.fileio import write_text_atomic
from core.recorder import redact

log = logging.getLogger(__name__)
MAX_FILE_BYTES = 2 * 1024 * 1024
STALE_SECONDS = 30
INSTANCE_ID = re.compile(r"[a-zA-Z0-9_-]{1,64}\Z")
SECTIONS = frozenset(("schema_version", "updated_at", "status", "actions_enabled", "mode",
    "economy", "hunt_economy", "restock", "access", "tasks", "automation", "capture_policy",
    "diagnostics", "browser", "capture", "game", "inventory", "planner"))


def read_json(path: Path) -> dict:
    with path.open("rb") as stream:
        raw = stream.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise ValueError("file too large")
    data = json.loads(raw, parse_constant=lambda _value: None)
    if not isinstance(data, dict):
        raise ValueError("expected an object")
    return data


def support_data(raw: dict) -> dict:
    """Keep the existing support schema and its redaction boundary explicit."""
    data = {k: raw[k] for k in SECTIONS if k in raw}
    for key in SECTIONS - {"schema_version", "updated_at", "status", "actions_enabled", "tasks"}:
        if key in data and not isinstance(data[key], dict):
            data.pop(key)
    if "tasks" in data:
        data["tasks"] = [r for r in data["tasks"] if isinstance(r, dict)][:32] if isinstance(data["tasks"], list) else []
    diagnostics = dict(data.get("diagnostics") or {})
    recent = diagnostics.get("recent_actions")
    if recent is not None:
        diagnostics["recent_actions"] = [r for r in recent if isinstance(r, dict)][-40:] if isinstance(recent, list) else []
    data["diagnostics"] = diagnostics
    return redact(data)


class Reports:
    def __init__(self, data_dir: Path, clock=time.time):
        self.data_dir = data_dir.resolve()
        self.measure_dir = self.data_dir / "measure"
        self.clock = clock

    def ids(self) -> list[str]:
        ids = set()
        try:
            for row in read_json(self.data_dir / "config.json").get("instances", []):
                if isinstance(row, dict) and isinstance(row.get("id"), str):
                    ids.add(row["id"])
        except (OSError, ValueError, TypeError):
            pass
        ids.update(p.name.removesuffix(".session.json") for p in self.measure_dir.glob("*.session.json"))
        return sorted(i for i in ids if INSTANCE_ID.fullmatch(i))[:64]

    def report(self, instance_id: str) -> dict:
        if not INSTANCE_ID.fullmatch(instance_id) or instance_id not in self.ids():
            raise KeyError(instance_id)
        result = {"instance_id": instance_id, "available": False, "observed_at": None,
                  "age_seconds": None, "stale": True, "data": {}}
        path = self.measure_dir / f"{instance_id}.session.json"
        try:
            # Do not follow a support-file symlink out of the measurement folder.
            if path.resolve().parent != self.measure_dir.resolve():
                raise ValueError("invalid report path")
            raw = read_json(path)
        except FileNotFoundError:
            return {**result, "error": "no_observation"}
        except (OSError, ValueError, TypeError):
            return {**result, "error": "unreadable_observation"}
        observed = raw.get("updated_at")
        if type(observed) not in (int, float) or not math.isfinite(observed):
            return {**result, "error": "invalid_observation_time"}
        age = self.clock() - observed
        # A future timestamp is also untrustworthy, not an eternally fresh sample.
        result.update(available=True, observed_at=observed, age_seconds=round(max(0, age), 1),
                      stale=age > STALE_SECONDS or age < -5,
                      data=support_data(raw))
        return result

    def summaries(self) -> list[dict]:
        rows = []
        for instance_id in self.ids():
            report = self.report(instance_id)
            data = report.pop("data")
            report.update(status=data.get("status"), actions_enabled=data.get("actions_enabled"),
                          pending=(data.get("access") or {}).get("pending"),
                          halted=(data.get("access") or {}).get("halted"),
                          bot_pid=(data.get("diagnostics") or {}).get("pid"))
            rows.append(report)
        return rows


def diagnose(report: dict) -> dict:
    findings = []
    def add(code, severity, message):
        findings.append({"code": code, "severity": severity, "message": message})
    data = report["data"]
    if not report["available"]:
        add("no_observation", "warning", "No readable observation for this account yet.")
    elif report["stale"]:
        add("telemetry_stale", "warning", "Bot telemetry is stale; its current state is unknown.")
    else:
        access, stock = data.get("access") or {}, data.get("restock") or {}
        if data.get("status") != "online":
            add("account_offline", "warning", "The account is not online.")
        if data.get("actions_enabled") is False:
            add("actions_paused", "info", "Bot actions are paused.")
        if access.get("halted"):
            add("access_halted", "error", access["halted"])
        if (access.get("pending_seconds") or 0) > 30:
            add("action_slow", "warning", "The current browser action has been pending for over 30 seconds.")
        if stock.get("budget_blocked"):
            add("restock_budget_blocked", "warning", stock.get("plan_note") or "The gold reserve blocks restocking.")
        for rule in stock.get("rules") or []:
            if rule.get("have") == 0:
                add("supply_empty", "warning", f"A configured supply is empty: {rule.get('key', rule.get('name', 'unknown'))}.")
        browser = data.get("browser") or {}
        browser_at = browser.get("observed_at")
        browser_fresh = (browser.get("available") and type(browser_at) in (int, float)
                         and 0 <= data["updated_at"] - browser_at <= 15)
        if browser_fresh:
            if browser.get("visibility") == "hidden" and access.get("hidden_tab_policy") == "pause":
                add("tab_hidden", "warning", "The game tab is hidden and input is configured to pause.")
            if browser.get("map_open"):
                add("map_open", "info", "The map is open; check the pending navigation and last failed control.")
            elif browser.get("modal_open"):
                add("modal_open", "info", "A game menu is open.")
            if browser.get("confirmation_open"):
                add("confirmation_open", "warning", "A game confirmation dialog is open.")
            if browser.get("login_visible"):
                add("login_required", "warning", "The game is displaying a login form.")
        else:
            add("browser_observation_unavailable", "info", "No fresh browser observation; use the task and access records.")
        recent = (data.get("diagnostics") or {}).get("recent_actions") or []
        failures = [r for r in recent[-5:] if r.get("status") in ("not_completed", "submitted_unconfirmed", "interrupted")]
        if len(failures) >= 3:
            add("repeated_action_failure", "warning", "At least three of the last five actions did not complete.")
    return {k: v for k, v in report.items() if k != "data"} | {
        "findings": findings, "last_failure": (data.get("access") or {}).get("last_failure"),
        "tasks": data.get("tasks", []), "task_state": (data.get("diagnostics") or {}).get("task_state", [])}


def openapi() -> dict:
    routes = {"/v1/health": "API health and telemetry freshness", "/v1/instances": "Account summaries",
              "/v1/instances/{instance_id}": "Latest support snapshot",
              "/v1/instances/{instance_id}/actions": "Last 40 action attempts",
              "/v1/instances/{instance_id}/diagnosis": "Observed blockers and missing evidence",
              "/v1/runtime": "App identity, readiness and heartbeat",
              "/v1/commands/{command_id}": "Control command receipt and outcome",
              "/v1/openapi.json": "This API description"}
    schema = {"openapi": "3.0.3", "info": {"title": "OaksLab Debug API", "version": "1.1.0"},
        "security": [{"localBearer": []}],
        "components": {"securitySchemes": {"localBearer": {"type": "http", "scheme": "bearer"}}},
        "paths": {path: {"get": {"summary": title,
            **({"parameters": [{"name": "instance_id", "in": "path", "required": True,
                                "schema": {"type": "string", "pattern": "^[a-zA-Z0-9_-]{1,64}$"}}]}
               if "{instance_id}" in path else
               {"parameters": [{"name": "command_id", "in": "path", "required": True,
                                 "schema": {"type": "string", "pattern": "^[a-f0-9]{32}$"}}]}
               if "{command_id}" in path else {}),
            "responses": {"200": {"description": "JSON support data"},
                          "401": {"description": "Bearer token required"}}}} for path, title in routes.items()}}
    for path, actions in (("/v1/instances/{instance_id}/control", ["pause", "resume", "start", "stop", "restart"]),
                          ("/v1/app/control", ["restart"])):
        operation = {"summary": "Queue an authenticated local lifecycle command",
            "requestBody": {"required": True, "content": {"application/json": {"schema": {
                "type": "object", "additionalProperties": False,
                "required": ["request_id", "app_session", "action"], "properties": {
                    "request_id": {"type": "string", "pattern": "^[a-f0-9]{32}$"},
                    "app_session": {"type": "string", "pattern": "^[a-f0-9]{32}$"},
                    "action": {"type": "string", "enum": actions}}}}}},
            "responses": {"202": {"description": "Queued or previously accepted; poll the receipt"},
                          "400": {"description": "Invalid command"}, "401": {"description": "Bearer required"},
                          "409": {"description": "Runtime changed, offline or request ID conflict"},
                          "429": {"description": "Control queue full"}}}
        if "{instance_id}" in path:
            operation["parameters"] = schema["paths"]["/v1/instances/{instance_id}"]["get"]["parameters"]
        schema["paths"][path] = {"post": operation}
    return schema


class DebugAPI:
    """Serves atomic support records; never calls the game or accesses Qt objects."""
    def __init__(self, data_dir: Path = paths.DATA_DIR, port: int = 0):
        self.reports = Reports(data_dir)
        self.controls = ControlStore(data_dir)
        self.discovery_file = data_dir / "debug-api.json"
        self.token = secrets.token_urlsafe(32)
        self.started_at = time.time()
        self.service_id = secrets.token_hex(12)
        self.project_id = hashlib.sha256(str(data_dir.resolve()).encode()).hexdigest()[:16]
        api = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "OaksLabDebug/1"
            sys_version = ""

            def setup(self):
                super().setup()
                self.connection.settimeout(3)

            def log_message(self, *_args):
                pass  # never log Authorization, arbitrary URL text or query strings

            def reply(self, status, value):
                body = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def authorized(self):
                if self.headers.get("Host") != f"127.0.0.1:{api.port}" or self.headers.get("Origin"):
                    self.reply(403, {"error": "local_clients_only"})
                    return False
                supplied = self.headers.get("Authorization", "")
                if not hmac.compare_digest(supplied.encode(), f"Bearer {api.token}".encode()):
                    self.reply(401, {"error": "unauthorized"})
                    return False
                return True

            def do_GET(self):
                if not self.authorized():
                    return
                try:
                    self.reply(200, api.route(self.path))
                except KeyError:
                    self.reply(404, {"error": "not_found"})
                except (BrokenPipeError, ConnectionResetError):
                    pass
                except Exception:
                    log.exception("debug API request failed")
                    self.reply(503, {"error": "diagnostics_unavailable"})

            def do_POST(self):
                if not self.authorized():
                    return
                match = re.fullmatch(r"/v1/instances/([a-zA-Z0-9_-]{1,64})/control", self.path)
                if not match and self.path != "/v1/app/control":
                    self.reply(405, {"error": "unsupported_write_route"})
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if (not 0 < length <= 2048 or self.headers.get("Transfer-Encoding")
                            or self.headers.get_content_type() != "application/json"):
                        raise ControlError("invalid_body", 400)
                    payload = json.loads(self.rfile.read(length))
                    receipt = api.controls.submit(payload, match[1] if match else None)
                    self.reply(202, receipt)
                except ControlError as exc:
                    self.reply(exc.status, {"error": exc.code})
                except (ValueError, UnicodeError):
                    self.reply(400, {"error": "invalid_json"})
                except (BrokenPipeError, ConnectionResetError):
                    pass
                except Exception:
                    log.exception("local control request failed")
                    self.reply(503, {"error": "control_unavailable"})

            def reject_write(self):
                if self.authorized():
                    self.reply(405, {"error": "unsupported_method"})

            do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_HEAD = reject_write

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.1}, name="debug-api", daemon=True)

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.port}"

    def start(self):
        self.thread.start()
        descriptor = {"version": 1, "base_url": self.base_url, "token": self.token,
                      "pid": os.getpid(), "service_id": self.service_id, "project_id": self.project_id}
        try:
            write_text_atomic(self.discovery_file, json.dumps(descriptor, indent=2))
            os.chmod(self.discovery_file, 0o600)
        except OSError:
            self.stop()
            raise
        return self

    def stop(self):
        if self.thread.is_alive():
            self.server.shutdown()
            self.thread.join(timeout=3)
        self.server.server_close()
        try:
            if read_json(self.discovery_file).get("service_id") == self.service_id:
                self.discovery_file.unlink()
        except (OSError, ValueError):
            pass

    def route(self, path):
        if path == "/v1/health":
            rows = self.reports.summaries()
            return {"api_version": 1, "status": "ok", "read_only": False, "pid": os.getpid(),
                    "capabilities": ["diagnostics", "lifecycle_control"],
                    "service_id": self.service_id, "project_id": self.project_id,
                    "uptime_seconds": round(time.time() - self.started_at, 1),
                    "source": "local_support_records", "stale_after_seconds": STALE_SECONDS,
                    "telemetry": {"accounts": len(rows), "fresh": sum(not r["stale"] for r in rows),
                                  "stale_or_missing": sum(r["stale"] for r in rows)}}
        if path == "/v1/openapi.json":
            return openapi()
        if path == "/v1/runtime":
            return self.controls.runtime()
        command = re.fullmatch(r"/v1/commands/([a-f0-9]{32})", path)
        if command:
            return self.controls.get(command[1])
        if path == "/v1/instances":
            return {"instances": self.reports.summaries()}
        match = re.fullmatch(r"/v1/instances/([a-zA-Z0-9_-]{1,64})(?:/(actions|diagnosis))?", path)
        if not match:
            raise KeyError(path)
        report = self.reports.report(match[1])
        if match[2] == "diagnosis":
            return diagnose(report)
        if match[2] == "actions":
            actions = (report["data"].get("diagnostics") or {}).get("recent_actions", [])
            return {k: v for k, v in report.items() if k != "data"} | {"actions": actions[-40:]}
        return report


def request(data_dir: Path, route: str, timeout: float = 3, *, payload: dict | None = None) -> dict:
    descriptor = read_json(data_dir / "debug-api.json")
    if not isinstance(descriptor.get("base_url"), str) or not isinstance(descriptor.get("token"), str):
        raise ValueError("invalid local API discovery file")
    endpoint = urlsplit(descriptor["base_url"])
    if (endpoint.scheme != "http" or endpoint.hostname != "127.0.0.1" or not endpoint.port
            or endpoint.username or endpoint.password or endpoint.path or endpoint.query or endpoint.fragment
            or not route.startswith("/v1/") or "?" in route or "#" in route):
        raise ValueError("invalid local API endpoint")
    req = Request(descriptor["base_url"] + route,
                  data=None if payload is None else json.dumps(payload).encode("utf-8"),
                  headers={"Authorization": "Bearer " + descriptor["token"], "Content-Type": "application/json"})
    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, *_args, **_kwargs):
            return None
    # A local support request must never be forwarded to an environment HTTP proxy.
    with build_opener(ProxyHandler({}), NoRedirect()).open(req, timeout=timeout) as response:
        return json.load(response)


def ensure_started(data_dir: Path = paths.DATA_DIR) -> DebugAPI | None:
    """Reuse a standalone service for this checkout, or start a GUI-owned one."""
    try:
        descriptor = read_json(data_dir / "debug-api.json")
        health = request(data_dir, "/v1/health")
        expected = hashlib.sha256(str(data_dir.resolve()).encode()).hexdigest()[:16]
        if (health.get("service_id") == descriptor.get("service_id")
                and health.get("project_id") == expected and health.get("api_version") == 1
                and "lifecycle_control" in health.get("capabilities", [])):
            return None
    except (OSError, ValueError, KeyError, URLError):
        pass
    return DebugAPI(data_dir).start()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("serve", "health", "instances", "snapshot", "actions", "doctor", "schema",
                                           "runtime", "command", "pause", "resume", "start", "stop", "reopen", "restart"))
    parser.add_argument("instance_id", nargs="?", default="conta1")
    parser.add_argument("--data-dir", type=Path, default=paths.DATA_DIR)
    args = parser.parse_args(argv)
    try:
        if args.command == "serve":
            api = ensure_started(args.data_dir)
            if api is None:
                print("OaksLab Debug API is already running.")
                return 0
            print(f"OaksLab Debug API: {api.base_url} (local bearer authentication)", flush=True)
            try:
                while api.thread.is_alive():
                    api.thread.join(1)
            except KeyboardInterrupt:
                pass
            finally:
                api.stop()
            return 0
        if not INSTANCE_ID.fullmatch(args.instance_id):
            raise ValueError("invalid account id")
        if args.command in ("pause", "resume", "start", "stop", "reopen", "restart"):
            runtime = request(args.data_dir, "/v1/runtime")
            route = "/v1/app/control" if args.command == "restart" else f"/v1/instances/{args.instance_id}/control"
            action = "restart" if args.command in ("reopen", "restart") else args.command
            result = request(args.data_dir, route, payload={"request_id": uuid.uuid4().hex,
                             "app_session": runtime.get("app_session", ""), "action": action})
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        route = {"health": "/v1/health", "instances": "/v1/instances", "schema": "/v1/openapi.json",
                 "runtime": "/v1/runtime", "command": f"/v1/commands/{args.instance_id}",
                 "snapshot": f"/v1/instances/{args.instance_id}",
                 "actions": f"/v1/instances/{args.instance_id}/actions",
                 "doctor": f"/v1/instances/{args.instance_id}/diagnosis"}[args.command]
        print(json.dumps(request(args.data_dir, route), indent=2, ensure_ascii=False))
        return 0
    except (OSError, ValueError, KeyError, URLError, HTTPError):
        print("Debug API unavailable. Start it with: python -m core.debug_api serve", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
