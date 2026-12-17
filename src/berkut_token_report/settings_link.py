"""Lets the Settings tab of the dashboard change settings while the tray runs.

The dashboard is a file and cannot write to disk. The tray therefore answers on 127.0.0.1, on a port the
system picks, and leaves the address and a new random key in settings-link.js beside the dashboard. A web
site can send requests to this port, but it cannot read that file: without the key, or with the address of
a web site in the request, nothing is read and nothing is changed. Only `options.OPTIONS` can be reached.
"""

from __future__ import annotations

import hmac
import json
import logging
import secrets
import socketserver
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler
from typing import Any

from berkut_token_report import options
from berkut_token_report.config import Paths, SettingsError, atomic_write_text, load_settings
from berkut_token_report.i18n import tr

LINK_FILE = "settings-link.js"
KEY_HEADER = "X-Berkut-Token-Report"
PAGE_ORIGIN = "null"  # what browsers send for a page opened from a file
MAX_BODY = 1000


class SettingsLink(socketserver.ThreadingTCPServer):
    allow_reuse_address = False  # on Windows "reuse" would let another program take the same port
    daemon_threads = True

    def __init__(self, paths: Paths, changed: Callable[[], None]) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.paths, self.changed, self.key = paths, changed, secrets.token_urlsafe(32)
        self.host = f"127.0.0.1:{self.server_address[1]}"
        self.file = paths.home / LINK_FILE

    def start(self) -> None:
        threading.Thread(target=self.serve_forever, daemon=True).start()
        link = json.dumps({"url": f"http://{self.host}/", "key": self.key})
        atomic_write_text(self.file, f"window.__TR_SET__={link};\n")

    def stop(self) -> None:
        self.shutdown()
        self.server_close()
        self.file.unlink(missing_ok=True)

    def handle_error(self, request: Any, client_address: Any) -> None:
        logging.getLogger("berkut_token_report").exception(tr("a settings link request could not be answered"))


def start(paths: Paths, changed: Callable[[], None]) -> SettingsLink | None:
    """None, with the reason in the log, when the port or the file is refused: the tray works without it."""
    link = None
    try:
        link = SettingsLink(paths, changed)
        link.start()
    except OSError as exc:
        if link:
            link.stop()
        logging.getLogger("berkut_token_report").error(tr("changing settings from the page is not available: %s"), exc)
        return None
    return link


def listing(paths: Paths) -> list[dict[str, Any]]:
    settings = load_settings(paths)
    rows = []
    for o in options.OPTIONS:
        row = {"key": o.key, "label": tr(o.label), "minutes": o.minutes, "value": options.current(settings, o)}
        if o.languages:
            row["names"] = list(options.named().items())
        if o.subscription:
            paid = options.entries(settings, o)
            row |= {"usd": True, "assumed": any(entry.get("assumed") for entry in paid), "count": len(paid)}
        rows.append(row)
    return rows


class _Handler(BaseHTTPRequestHandler):
    server: SettingsLink
    timeout = 5

    def log_message(self, format: str, *args: Any) -> None:
        """Nothing: pythonw has no console, and requests are not worth a log line."""

    def _from_the_page(self) -> bool:
        # The Host header stops a web site whose name was pointed at 127.0.0.1.
        return self.headers.get("Host") == self.server.host and self.headers.get("Origin") == PAGE_ORIGIN

    def _answer(self, code: int, body: dict[str, Any] | None = None) -> None:
        data = b"" if body is None else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        if self._from_the_page():
            self.send_header("Access-Control-Allow-Origin", PAGE_ORIGIN)
            self.send_header("Access-Control-Allow-Headers", f"Content-Type, {KEY_HEADER}")
            self.send_header("Access-Control-Allow-Methods", "POST")
            self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self) -> None:
        self._answer(204 if self._from_the_page() else 403)

    def do_POST(self) -> None:
        """An empty object asks for the settings; {"key", "value"} changes one. Both answer with all of them."""
        # A short body is read even when the request is refused: closing a connection with unread data makes
        # Windows reset it, and the answer can be lost.
        length = self.headers.get("Content-Length", "")
        fits = length.isascii() and length.isdigit() and int(length) <= MAX_BODY
        body = self.rfile.read(int(length)) if fits else b""
        key = self.headers.get(KEY_HEADER, "").encode("utf-8", "replace")
        if not self._from_the_page() or not hmac.compare_digest(key, self.server.key.encode()):
            return self._answer(403, {"error": tr("not allowed")})
        if not fits:
            return self._answer(400, {"error": tr("invalid request")})
        try:
            wanted = json.loads(body)
        except ValueError:
            wanted = None
        if not isinstance(wanted, dict):
            return self._answer(400, {"error": tr("invalid request")})
        try:
            if wanted:
                option = next((o for o in options.OPTIONS if o.key == wanted.get("key")), None)
                value: Any = wanted.get("value")
                if option is None or not options.offers(option, value):
                    return self._answer(400, {"error": tr("invalid setting or value")})
                options.change(self.server.paths, option, value)
            self._answer(200, {"settings": listing(self.server.paths)})
        except (SettingsError, OSError) as exc:
            logging.getLogger("berkut_token_report").error(
                tr("the setting could not be changed from the page: %s"), exc
            )
            return self._answer(409, {"error": str(exc)})
        if wanted:
            self.server.changed()
