import asyncio
import json
import logging
import math
import queue
import sqlite3
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ble_client import NODE_IDS, Vector3, main as run_ble_client

HOST = "0.0.0.0"
PORT = 8000
WEB_PAGE = Path(__file__).resolve().parent / "web" / "index.html"

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class EventHub:
    def __init__(self) -> None:
        self._subscribers: set[queue.Queue[str]] = set()
        self._lock = threading.Lock()
        self._session: dict[str, Any] | None = None

    def subscribe(self) -> queue.Queue[str]:
        subscriber: queue.Queue[str] = queue.Queue()
        with self._lock:
            self._subscribers.add(subscriber)
            subscriber.put(json.dumps(self._snapshot_locked()))
        return subscriber

    def unsubscribe(self, subscriber: queue.Queue[str]) -> None:
        with self._lock:
            self._subscribers.discard(subscriber)

    def publish(self, event: dict[str, Any]) -> None:
        with self._lock:
            self._publish_locked(event)

    def _publish_locked(self, event: dict[str, Any]) -> None:
        message = json.dumps(event)
        for subscriber in tuple(self._subscribers):
            subscriber.put(message)

    def _snapshot_locked(self, event_type: str = "snapshot") -> dict[str, Any]:
        if self._session is None:
            return {
                "type": event_type,
                "running": False,
                "nodes": {
                    node_id: {
                        "status": "Client stopped",
                        "baseline_accel": None,
                        "latest_batch": None,
                    }
                    for node_id in NODE_IDS
                },
            }

        return {
            "type": event_type,
            "running": True,
            "session_id": self._session["session_id"],
            "status": self._session["status"],
            "nodes": {
                node_id: {
                    "status": node["status"],
                    "baseline_accel": node["baseline_accel"],
                    "latest_batch": node["latest_batch"],
                }
                for node_id, node in self._session["nodes"].items()
            },
        }

    def begin_session(self, session_id: str) -> None:
        with self._lock:
            self._session = {
                "session_id": session_id,
                "status": "Starting client...",
                "nodes": {
                    node_id: {
                        "status": f"Waiting for {node_id}...",
                        "baseline": None,
                        "baseline_accel": None,
                        "latest_batch": None,
                    }
                    for node_id in NODE_IDS
                },
            }
            self._publish_locked(self._snapshot_locked("session"))

    def end_session(self, session_id: str) -> None:
        with self._lock:
            if self._session is None or self._session["session_id"] != session_id:
                return
            self._session = None
            self._publish_locked({"type": "stopped", "session_id": session_id})

    def publish_status(self, session_id: str, node_id: str, message: str) -> None:
        with self._lock:
            if (
                self._session is None
                or self._session["session_id"] != session_id
                or node_id not in self._session["nodes"]
            ):
                return
            self._session["nodes"][node_id]["status"] = message
            self._publish_locked(
                {
                    "type": "status",
                    "session_id": session_id,
                    "node_id": node_id,
                    "message": message,
                }
            )

    def publish_error(self, session_id: str, message: str) -> None:
        with self._lock:
            if self._session is None or self._session["session_id"] != session_id:
                return
            self._session["status"] = message
            self._publish_locked(
                {"type": "error", "session_id": session_id, "message": message}
            )

    def publish_session_status(self, session_id: str, message: str) -> None:
        with self._lock:
            if self._session is None or self._session["session_id"] != session_id:
                return
            self._session["status"] = message
            self._publish_locked(
                {
                    "type": "session_status",
                    "session_id": session_id,
                    "message": message,
                }
            )

    def publish_batch(
        self,
        session_id: str,
        node_id: str,
        batch_id: int,
        sample_id: int,
        accel: Vector3,
        gyro: Vector3,
        mag: Vector3,
    ) -> None:
        with self._lock:
            if (
                self._session is None
                or self._session["session_id"] != session_id
                or node_id not in self._session["nodes"]
            ):
                return

            node = self._session["nodes"][node_id]
            baseline = node["baseline"]
            baseline_captured = False
            if baseline is None and all(math.isfinite(value) for value in accel):
                magnitude = math.hypot(*accel)
                if math.isfinite(magnitude) and magnitude > 0:
                    baseline = accel
                    node["baseline"] = baseline
                    node["baseline_accel"] = {
                        "x": accel[0],
                        "y": accel[1],
                        "z": accel[2],
                    }
                    baseline_captured = True
            event = {
                "type": "batch",
                "session_id": session_id,
                "node_id": node_id,
                "batch_id": batch_id,
                "sample_id": sample_id,
                "accel": {"x": accel[0], "y": accel[1], "z": accel[2]},
                "gyro": {"x": gyro[0], "y": gyro[1], "z": gyro[2]},
                "mag": {"x": mag[0], "y": mag[1], "z": mag[2]},
                "baseline_accel": node["baseline_accel"],
                "baseline_captured": baseline_captured,
            }
            node["latest_batch"] = event
            self._publish_locked(event)


events = EventHub()
client_lock = threading.Lock()
client_thread: threading.Thread | None = None
client_stop_event: threading.Event | None = None
active_session_id: str | None = None


def publish_status(session_id: str, node_id: str, message: str) -> None:
    events.publish_status(session_id, node_id, message)


def publish_batch(
    node_id: str,
    session_id: str,
    batch_id: int,
    sample_id: int,
    accel: Vector3,
    gyro: Vector3,
    mag: Vector3,
) -> None:
    events.publish_batch(session_id, node_id, batch_id, sample_id, accel, gyro, mag)


def run_client(session_id: str, stop_event: threading.Event) -> None:
    global active_session_id, client_thread, client_stop_event

    try:
        asyncio.run(
            run_ble_client(
                on_status=lambda node_id, message: publish_status(
                    session_id, node_id, message
                ),
                on_batch=publish_batch,
                stop_event=stop_event,
                session_id=session_id,
            )
        )
    except sqlite3.Error as error:
        logger.exception("BLE client stopped because SQLite failed")
        events.publish_error(session_id, f"SQLite error: {error}")
    finally:
        with client_lock:
            if client_thread is threading.current_thread():
                client_thread = None
                client_stop_event = None
                active_session_id = None
        events.end_session(session_id)


def start_client() -> bool:
    global active_session_id, client_thread, client_stop_event

    with client_lock:
        if client_thread is not None and client_thread.is_alive():
            return False
        active_session_id = str(uuid.uuid4())
        client_stop_event = threading.Event()
        events.begin_session(active_session_id)
        client_thread = threading.Thread(
            target=run_client,
            args=(active_session_id, client_stop_event),
            name="ble-client",
            daemon=True,
        )
        client_thread.start()
    return True


def stop_client() -> bool:
    session_id: str | None
    with client_lock:
        if (
            client_thread is None
            or client_stop_event is None
            or not client_thread.is_alive()
        ):
            return False
        session_id = active_session_id
        client_stop_event.set()

    if session_id is not None:
        events.publish_session_status(session_id, "Stopping client...")
    return True


class RequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/api/events":
            self._serve_events()
            return
        if path not in ("/", "/index.html"):
            self.send_error(404)
            return

        try:
            body = WEB_PAGE.read_bytes()
        except FileNotFoundError:
            logger.exception("Web interface file is missing: %s", WEB_PAGE)
            self.send_error(500, "Web interface file is unavailable")
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path == "/api/stop":
            if stop_client():
                self._send_json(202, {"status": "stopping"})
            else:
                self._send_json(409, {"error": "The BLE client is not running"})
            return
        if path != "/api/start":
            self.send_error(404)
            return

        if start_client():
            self._send_json(202, {"status": "starting"})
        else:
            self._send_json(409, {"error": "The BLE client is already running"})

    def _serve_events(self) -> None:
        subscriber = events.subscribe()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        try:
            while True:
                try:
                    message = subscriber.get(timeout=15)
                    payload = f"data: {message}\n\n".encode("utf-8")
                except queue.Empty:
                    payload = b": keep-alive\n\n"

                chunk = f"{len(payload):X}\r\n".encode("ascii") + payload + b"\r\n"
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            events.unsubscribe(subscriber)

    def log_message(self, format: str, *args: Any) -> None:
        logger.info("%s - %s", self.address_string(), format % args)


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), RequestHandler)
    logger.info(f"Serving the IMU interface: PORT = {PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down the IMU interface")
        stop_client()
        with client_lock:
            running_client = client_thread
        if running_client is not None:
            running_client.join(timeout=6)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
