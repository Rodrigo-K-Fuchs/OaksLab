"""Qt-side dispatcher for local API jobs; all UI ownership stays on Qt's thread."""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import uuid

from PySide6.QtCore import QObject, QTimer

from core import paths
from core.control import ControlStore
from core.diagnostics import Diagnostics

log = logging.getLogger(__name__)


class AppControl(QObject):
    def __init__(self, window, cfg, runtime, *, data_dir=paths.DATA_DIR, resume_command=None):
        super().__init__(window)
        self.window, self.cfg, self.runtime = window, cfg, runtime
        self.store = ControlStore(data_dir)
        self.session = uuid.uuid4().hex
        self.fingerprint = Diagnostics(paths.ROOT).code_fingerprint
        self.pending = None
        self.restart_command = None
        self.restoring = []
        self.restore_command = resume_command
        self.state = "starting" if resume_command else "ready"
        if resume_command:
            receipt = self.store.resume_restart(resume_command)
            ids = receipt.get("resume_instances", [])
            for iid in ids:
                if iid in runtime.instances:
                    future = runtime.control_instance(iid, "start", window.deck.browser_host_handle(iid))
                    self.restoring.append((iid, future))
            focus = receipt.get("focus_instance")
            if focus in runtime.instances:
                window.deck.focus_instance(focus)
        self.store.abandon_previous(self.session, keep=resume_command)
        self.timer = QTimer(self)
        self.timer.setInterval(250)
        self.timer.timeout.connect(self.tick)
        self._last_publish = 0.0
        self.publish()
        self.timer.start()

    def publish(self):
        self.store.publish(self.session, pid=os.getpid(), code_fingerprint=self.fingerprint,
                           status=self.state, instance_ids=list(self.runtime.instances))
        self._last_publish = self.store.clock()

    def tick(self):
        try:
            if self.store.clock() - self._last_publish >= 1:
                self.publish()
            if self.restore_command:
                if any(not future.done() for _, future in self.restoring):
                    return
                result = {"pid": os.getpid(), "app_session": self.session,
                          "code_fingerprint": self.fingerprint, "instances": []}
                errors = False
                for iid, future in self.restoring:
                    try:
                        result["instances"].append(future.result())
                    except Exception as exc:
                        errors = True
                        result["instances"].append({"instance_id": iid, "error": type(exc).__name__})
                self.store.finish(self.restore_command, "failed" if errors else "completed", result)
                self.restore_command = None
                self.state = "ready"
                self.publish()
            if self.pending:
                command, future = self.pending
                if not future.done():
                    return
                try:
                    self.store.finish(command["command_id"], "completed", future.result())
                except Exception as exc:
                    self.store.finish(command["command_id"], "failed", {"error": type(exc).__name__})
                self.pending = None
            if self.state != "ready" or self.window._shutdown_future is not None:
                return
            command = self.store.claim(self.session)
            if command:
                try:
                    self.dispatch(command)
                except Exception as exc:
                    self.store.finish(command["command_id"], "failed", {"error": type(exc).__name__})
        except Exception:
            log.exception("local control dispatcher failed")

    def dispatch(self, command):
        iid, action = command["instance_id"], command["action"]
        if iid is None:
            if action != "restart":
                raise ValueError("unsupported app action")
            receipt = {"resume_instances": [iid for iid, inst in self.runtime.instances.items() if inst.browser_open],
                       "focus_instance": self.window.deck._focus_id, "previous_pid": os.getpid()}
            self.store.finish(command["command_id"], "restarting", receipt)
            self.restart_command = command["command_id"]
            self.state = "restarting"
            self.publish()
            self.window.close()  # existing asynchronous browser shutdown
            return
        config = None
        if action in ("pause", "resume"):
            config = self.cfg.instance(iid).model_copy(update={"actions_enabled": action == "resume"})
            self.cfg.replace_instance(config)
            self.cfg.save()
        handle = self.window.deck.browser_host_handle(iid) if action in ("start", "restart") else None
        self.pending = (command, self.runtime.control_instance(iid, action, handle, config))

    def close(self):
        self.timer.stop()
        if self.pending:
            self.store.finish(self.pending[0]["command_id"], "interrupted", {"error": "application_closed"})
        if self.restore_command:
            self.store.finish(self.restore_command, "interrupted", {"error": "application_closed"})
        self.state = "stopped"
        self.publish()

    def relaunch(self):
        if not self.restart_command:
            return
        # Fixed project entrypoint and receipt only; requests cannot supply a
        # path, executable, shell command, Python, JavaScript or game packet.
        try:
            subprocess.Popen([sys.executable, "-m", "app.main", "--resume-command", self.restart_command],
                             cwd=paths.ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, close_fds=True,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as exc:
            self.store.finish(self.restart_command, "failed", {"error": type(exc).__name__})
            log.exception("could not restart OaksLab")
