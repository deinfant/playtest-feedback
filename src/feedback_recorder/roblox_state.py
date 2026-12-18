"""Roblox Studio live state & event telemetry receiver + bidirectional pause/resume bridge.

IMPORTANT (learned the hard way): Roblox Studio refuses HTTP requests to 127.0.0.1.
Studio plugins/scripts MUST connect to http://localhost:<port> (this server binds 127.0.0.1).
"""

from __future__ import annotations

import collections
import json
import logging
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional

from .config import RobloxConfig
from .window_router import RoutedProject

log = logging.getLogger(__name__)


class RobloxTelemetryStore:
    """Thread-safe store for Studio snapshots, 60s events, and pause/resume commands."""

    def __init__(self, event_window_sec: float = 60.0) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._latest_state: dict[str, Any] = {}
        self._latest_at: float = 0.0
        self._events: collections.deque[dict[str, Any]] = collections.deque(maxlen=400)
        self._event_window_sec = event_window_sec
        self._seen_studio_event_keys: collections.deque[tuple] = collections.deque(maxlen=250)
        self.on_studio_event: Optional[Callable[[dict[str, Any]], None]] = None

        # Bidirectional pause/resume coordination with FeedbackBridge.lua Studio plugin
        self._desired_paused: bool = False
        self._command_id: int = 0
        self._plugin_state: str = "running"  # "running" | "paused"
        self._last_plugin_ping: float = 0.0

    def touch_plugin(self) -> None:
        with self._lock:
            self._last_plugin_ping = time.time()

    def is_studio_connected(self, max_age_sec: float = 6.0) -> bool:
        with self._lock:
            last = max(self._latest_at, self._last_plugin_ping)
            return last > 0 and (time.time() - last) <= max_age_sec

    def update_state(self, payload: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        new_events: list[dict[str, Any]] = []
        with self._lock:
            self._latest_state = payload
            self._latest_at = now
            self._last_plugin_ping = now
            if isinstance(payload.get("event"), dict):
                ev = dict(payload["event"])
                ev.setdefault("received_at", now)
                self._events.append(ev)
                new_events.append(ev)
            if isinstance(payload.get("recent_events"), list):
                for raw_ev in payload["recent_events"]:
                    if not isinstance(raw_ev, dict):
                        continue
                    key = (raw_ev.get("t"), raw_ev.get("kind"), raw_ev.get("detail"))
                    if key not in self._seen_studio_event_keys:
                        self._seen_studio_event_keys.append(key)
                        new_events.append(dict(raw_ev))
            cb = self.on_studio_event
            resp = {
                "ok": True,
                "paused": self._desired_paused,
                "command_id": self._command_id,
            }
        if cb is not None:
            for ev in new_events:
                try:
                    cb(ev)
                except Exception:
                    pass
        return resp

    def push_event(self, event: dict[str, Any]) -> None:
        now = time.time()
        ev = dict(event)
        ev.setdefault("received_at", now)
        with self._lock:
            self._events.append(ev)
            self._last_plugin_ping = now
            self._prune_locked(now)

    def get_command(self) -> dict[str, Any]:
        with self._lock:
            self._last_plugin_ping = time.time()
            return {
                "paused": self._desired_paused,
                "command_id": self._command_id,
            }

    def wait_for_resume(self, timeout_sec: float = 20.0) -> dict[str, Any]:
        """Long-poll helper used by the Studio plugin while paused to wake immediately on resume."""
        with self._cond:
            self._last_plugin_ping = time.time()
            if self._desired_paused:
                self._cond.wait(timeout=timeout_sec)
            self._last_plugin_ping = time.time()
            return {
                "paused": self._desired_paused,
                "command_id": self._command_id,
            }

    def record_ack(self, state: str) -> None:
        with self._cond:
            self._plugin_state = state
            self._last_plugin_ping = time.time()
            self._cond.notify_all()

    def request_pause(self, wait_ack_sec: float = 0.8) -> bool:
        """Ask the connected Studio plugin to pause simulation. Returns True if acked."""
        with self._cond:
            self._desired_paused = True
            self._command_id += 1
            self._cond.notify_all()
            if not self._is_connected_locked():
                return False
            deadline = time.time() + wait_ack_sec
            while self._plugin_state != "paused":
                rem = deadline - time.time()
                if rem <= 0:
                    break
                self._cond.wait(timeout=rem)
            return self._plugin_state == "paused"

    def request_resume(self, wait_ack_sec: float = 0.8) -> bool:
        """Ask the connected Studio plugin to resume simulation. Returns True if acked."""
        with self._cond:
            self._desired_paused = False
            self._command_id += 1
            self._cond.notify_all()
            if not self._is_connected_locked():
                return False
            deadline = time.time() + wait_ack_sec
            while self._plugin_state != "running":
                rem = deadline - time.time()
                if rem <= 0:
                    break
                self._cond.wait(timeout=rem)
            return self._plugin_state == "running"

    def _is_connected_locked(self, max_age_sec: float = 6.0) -> bool:
        last = max(self._latest_at, self._last_plugin_ping)
        return last > 0 and (time.time() - last) <= max_age_sec

    def _prune_locked(self, now: float) -> None:
        cutoff = now - self._event_window_sec
        while self._events and float(self._events[0].get("received_at", now)) < cutoff:
            self._events.popleft()

    def snapshot(self, max_age_sec: float = 10.0) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            if not self._latest_state or (now - self._latest_at) > max_age_sec:
                return {}
            snap = dict(self._latest_state)
            snap["_telemetry_age_sec"] = round(now - self._latest_at, 2)
            if self._events and "recent_events" not in snap:
                snap["recent_events"] = list(self._events)
            return snap


class _DualStackHTTPServer(ThreadingHTTPServer):
    """Listens on both IPv6 (::1) and IPv4 (127.0.0.1) so http://localhost:<port> is instant."""

    address_family = socket.AF_INET6

    def server_bind(self) -> None:
        try:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        except OSError:
            pass
        super().server_bind()


class RobloxTelemetryServer:
    """Lightweight localhost HTTP bridge for Studio snapshots, events, and pause/resume."""

    def __init__(self, cfg: RobloxConfig) -> None:
        self.cfg = cfg
        self.store = RobloxTelemetryStore()
        self._servers: list[ThreadingHTTPServer] = []
        self._threads: list[threading.Thread] = []

    @property
    def is_studio_connected(self) -> bool:
        return self.store.is_studio_connected()

    def request_pause(self, wait_ack_sec: float = 0.8) -> bool:
        return self.store.request_pause(wait_ack_sec=wait_ack_sec)

    def request_resume(self, wait_ack_sec: float = 0.8) -> bool:
        return self.store.request_resume(wait_ack_sec=wait_ack_sec)

    def start(self) -> None:
        if not self.cfg.telemetry_enabled or self._servers:
            return
        store = self.store

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                return  # keep console quiet

            def _send_json(self, code: int, obj: dict[str, Any]) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):  # noqa: N802
                if self.path == "/ping":
                    store.touch_plugin()
                    self._send_json(200, {"ok": True, "service": "feedback-recorder"})
                    return
                if self.path == "/state":
                    self._send_json(200, store.snapshot(max_age_sec=60.0))
                    return
                if self.path == "/command":
                    self._send_json(200, store.get_command())
                    return
                if self.path == "/wait-resume":
                    self._send_json(200, store.wait_for_resume(timeout_sec=15.0))
                    return
                self._send_json(404, {"error": "not_found"})

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(min(length, 512 * 1024))
                try:
                    data = json.loads(raw.decode("utf-8")) if raw else {}
                except Exception:
                    self._send_json(400, {"error": "invalid_json"})
                    return

                if self.path == "/telemetry":
                    resp = store.update_state(data) if isinstance(data, dict) else {"ok": False}
                    self._send_json(200, resp)
                    return
                if self.path == "/event":
                    if isinstance(data, dict):
                        store.push_event(data)
                    self._send_json(200, {"ok": True})
                    return
                if self.path == "/ack":
                    if isinstance(data, dict) and data.get("state") in ("paused", "running"):
                        store.record_ack(str(data["state"]))
                    self._send_json(200, {"ok": True})
                    return
                self._send_json(404, {"error": "not_found"})

        # Bind both IPv4 127.0.0.1 and IPv6 ::1 so http://localhost:<port> never hits a 2s IPv6 fallback delay on Windows
        bound_any = False
        for srv_cls, addr, label in [
            (ThreadingHTTPServer, ("127.0.0.1", self.cfg.telemetry_port), "127.0.0.1"),
            (_DualStackHTTPServer, ("::1", self.cfg.telemetry_port), "::1"),
        ]:
            try:
                srv = srv_cls(addr, Handler)
                th = threading.Thread(target=srv.serve_forever, name=f"roblox-telemetry-{label}", daemon=True)
                th.start()
                self._servers.append(srv)
                self._threads.append(th)
                bound_any = True
            except OSError as exc:
                log.debug("Telemetry bind skipped on %s:%d (%s)", label, self.cfg.telemetry_port, exc)

        if bound_any:
            log.info("Roblox Studio bridge running at http://localhost:%d", self.cfg.telemetry_port)
        else:
            log.warning("Could not bind telemetry port %d; continuing without Studio HTTP bridge.", self.cfg.telemetry_port)

    def stop(self) -> None:
        # Release any waiting Studio long-poll before shutting down
        self.store.request_resume(wait_ack_sec=0.05)
        for srv in self._servers:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
        self._servers.clear()
        for th in self._threads:
            th.join(timeout=2.0)
        self._threads.clear()


def collect_project_state(
    project: RoutedProject,
    telemetry: Optional[RobloxTelemetryServer],
    stale_sec: float = 10.0,
) -> dict[str, Any]:
    """Collect state.json payload: Studio telemetry + optional per-project state_script."""
    state: dict[str, Any] = {}

    is_roblox = (
        "roblox" in project.window.process_name.lower()
        or "roblox" in project.window.title.lower()
        or project.matched_by.startswith("open_studio:")
    )

    if telemetry is not None:
        studio_snap = telemetry.store.snapshot(max_age_sec=stale_sec)
        if studio_snap:
            state["roblox"] = studio_snap

    if is_roblox or state:
        state["window"] = {
            "title": project.window.title,
            "process": project.window.process_name,
            "matched_by": project.matched_by,
        }

    # Optional per-project custom state collector script (outputs JSON on stdout)
    if project.state_script:
        script_path = Path(project.state_script)
        if not script_path.is_absolute() and project.root_path is not None:
            script_path = project.root_path / script_path
        if script_path.exists():
            try:
                cmd = [sys.executable, str(script_path)] if script_path.suffix == ".py" else [str(script_path)]
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=4.0)
                if res.returncode == 0 and res.stdout.strip():
                    extra = json.loads(res.stdout)
                    if isinstance(extra, dict):
                        state["custom"] = extra
            except Exception as exc:
                log.warning("state_script %s failed: %s", script_path, exc)

    return state
