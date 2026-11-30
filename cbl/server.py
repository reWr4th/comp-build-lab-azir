"""Local web server: the UI in web/ plus a small JSON API (standard library only)."""
from __future__ import annotations

import json
import mimetypes
import socket
import sys
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import live
from .config import ROLE_LABELS, ROLES, WEB_DIR, Paths, Settings
from .ddragon import DDragon
from .recommend import POSITION_WEIGHTS, Recommender

STATIC_TYPES = {
    ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8", ".woff2": "font/woff2", ".svg": "image/svg+xml",
    ".png": "image/png", ".txt": "text/plain; charset=utf-8", ".json": "application/json",
}


class App:
    def __init__(self, dd: DDragon, paths: Paths, settings: Settings, demo: bool = False,
                 web_dir: Path = WEB_DIR, live_fetch=None):
        self.dd = dd
        self.paths = paths
        self.settings = settings
        self.demo = demo
        self.web_dir = Path(web_dir)
        self.rec = Recommender(paths.stats_dir, dd, paths.db)
        self.live_fetch = live_fetch or (lambda: live.fetch(paths.riot_cert, settings.live_insecure))
        self._meta = None
        self._lock = threading.Lock()

    def meta(self) -> dict:
        with self._lock:
            if self._meta is None:
                self._meta = self.dd.meta()
            m = dict(self._meta)
        idx = self.rec.index()
        focus = idx.get("focus") or self.settings.focus_champ
        m["focus"] = ({"key": int(focus), "name": self.dd.champ_name(int(focus))}
                      if focus and int(focus) in self.dd.champions else None)
        m.update({"demo": self.demo, "roles": [{"id": r, "label": ROLE_LABELS[r]} for r in ROLES],
                  "coverage": idx.get("coverage", {}), "files": idx.get("files", {}),
                  "patches": idx.get("patches", []), "games": idx.get("games", 0),
                  "built": idx.get("built"), "min_games": idx.get("min_games", 150),
                  "position_weights": POSITION_WEIGHTS})
        return m

    def live(self) -> dict:
        try:
            raw = self.live_fetch()
        except live.LiveError as err:
            return {"in_game": False, "error": str(err)}
        if not raw:
            return {"in_game": False}
        try:
            return live.snapshot(raw, self.dd)
        except Exception as err:
            return {"in_game": False, "error": f"Could not read the game data: {err}"}


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "CompBuildLab/0.1"

        def log_message(self, fmt, *args):  # keep the console quiet
            pass

        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, status: int = 200) -> None:
            self._send(status, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8")

        def do_GET(self):
            url = urlparse(self.path)
            try:
                if url.path == "/api/meta":
                    return self._json(app.meta())
                if url.path == "/api/live":
                    return self._json(app.live())
                if url.path == "/api/coverage":
                    q = parse_qs(url.query)
                    champ = (q.get("champ") or [""])[0]
                    return self._json(app.rec.index().get("coverage", {}).get(champ, {}))
                return self._static(url.path)
            except Exception as err:
                return self._json({"ok": False, "error": str(err)}, 500)

        def do_POST(self):
            url = urlparse(self.path)
            if url.path != "/api/recommend":
                return self._json({"ok": False, "error": "not found"}, 404)
            try:
                length = int(self.headers.get("Content-Length", "0") or 0)
                if length > 100_000:
                    return self._json({"ok": False, "error": "request too large"}, 413)
                req = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                return self._json(app.rec.recommend(req))
            except (KeyError, ValueError, TypeError) as err:
                return self._json({"ok": False, "error": f"bad request: {err}"}, 400)
            except Exception as err:
                return self._json({"ok": False, "error": str(err)}, 500)

        def _static(self, path: str):
            if path in ("", "/"):
                path = "/index.html"
            target = (app.web_dir / path.lstrip("/")).resolve()
            if app.web_dir.resolve() not in target.parents or not target.is_file():
                return self._send(HTTPStatus.NOT_FOUND, b"Not found", "text/plain")
            # Fixed types: on Windows, mimetypes can read wrong ones from the registry.
            ctype = STATIC_TYPES.get(target.suffix.lower()) or mimetypes.guess_type(str(target))[0] \
                or "application/octet-stream"
            return self._send(200, target.read_bytes(), ctype)

    return Handler


def lan_address() -> str | None:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))  # no packet is sent; just picks the LAN interface
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return None


def serve(app: App, port: int = 8000, lan: bool = False) -> None:
    host = "0.0.0.0" if lan else "127.0.0.1"
    httpd = ThreadingHTTPServer((host, port), make_handler(app))
    print(f"Comp Build Lab is running: http://localhost:{port}", flush=True)
    if lan:
        ip = lan_address()
        if ip:
            print(f"On your phone (same Wi-Fi): http://{ip}:{port}", flush=True)
    if app.demo:
        print("DEMO MODE: the numbers are made up, only for trying the interface.", flush=True)
    print("Press Ctrl+C to stop.", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
    finally:
        httpd.server_close()
