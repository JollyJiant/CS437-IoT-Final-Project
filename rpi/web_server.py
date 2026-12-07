import asyncio
import json
import logging
import queue
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ble_client import (
    BatchCallback,
    SessionCallback,
    StatusCallback,
    Vector3,
    main as run_ble_client,
)

HOST = "0.0.0.0"
PORT = 8000
WEB_PAGE = Path(__file__).resolve().parent / "web" / "index.html"

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class EventHub:
    def __init__(self) -> None:
        self._subscribers: set[queue.Queue[str]] = set()
        self._lock = threading.Lock()

    def subscribe(self) -> queue.Queue[str]:
        subscriber: queue.Queue[str] = queue.Queue()
        with self._lock:
            self._subscribers.add(subscriber)
        return subscriber

    def unsubscribe(self, subscriber: queue.Queue[str]) -> None:
        with self._lock:
            self._subscribers.discard(subscriber)

    def publish(self, event: dict[str, Any]) -> None:
        message = json.dumps(event)
        with self._lock:
            subscribers = tuple(self._subscribers)
        for subscriber in subscribers:
            subscriber.put(message)


events = EventHub()
client_lock = threading.Lock()
client_thread: threading.Thread | None = None
client_stop_event: threading.Event | None = None


def publish_session(session_id: str) -> None:
    events.publish({"type": "session", "session_id": session_id})


def publish_status(message: str) -> None:
    events.publish({"type": "status", "message": message})


def publish_batch(
    session_id: str,
    batch_id: int,
    sample_id: int,
    accel: Vector3,
    gyro: Vector3,
    mag: Vector3,
) -> None:
    events.publish(
        {
            "type": "batch",
            "session_id": session_id,
            "batch_id": batch_id,
            "sample_id": sample_id,
            "accel": {"x": accel[0], "y": accel[1], "z": accel[2]},
            "gyro": {"x": gyro[0], "y": gyro[1], "z": gyro[2]},
            "mag": {"x": mag[0], "y": mag[1], "z": mag[2]},
        }
    )


def run_client(stop_event: threading.Event) -> None:
    global client_thread, client_stop_event

    try:
        asyncio.run(
            run_ble_client(
                on_session=publish_session,
                on_status=publish_status,
                on_batch=publish_batch,
                stop_event=stop_event,
            )
        )
    except sqlite3.Error as error:
        logger.exception("BLE client stopped because SQLite failed")
        events.publish({"type": "error", "message": f"SQLite error: {error}"})
    finally:
        with client_lock:
            if client_thread is threading.current_thread():
                client_thread = None
                client_stop_event = None
        events.publish({"type": "stopped"})


def start_client() -> bool:
    global client_thread, client_stop_event

    with client_lock:
        if client_thread is not None and client_thread.is_alive():
            return False
        client_stop_event = threading.Event()
        client_thread = threading.Thread(
            target=run_client,
            args=(client_stop_event,),
            name="ble-client",
            daemon=True,
        )
        client_thread.start()
    return True


def stop_client() -> bool:
    with client_lock:
        if (
            client_thread is None
            or client_stop_event is None
            or not client_thread.is_alive()
        ):
            return False
        publish_status("Stopping client...")
        client_stop_event.set()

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
