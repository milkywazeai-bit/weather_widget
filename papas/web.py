"""읽기 전용 웹 대시보드 (표준 라이브러리 http.server, 기본 인증).

/            페이지
/api/state   state.json + 최근 기록 (JSON)
"""
from __future__ import annotations

import base64
import hmac
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

log = logging.getLogger("web")
USER = "papas"
PAGE = Path(__file__).with_name("dashboard.html")


def snapshot(data_dir: Path, events: int = 400) -> dict:
    data_dir = Path(data_dir)
    st = json.loads((data_dir / "state.json").read_text(encoding="utf-8")) if (data_dir / "state.json").exists() else {}
    ev_path = data_dir / "events.jsonl"
    ev = [json.loads(x) for x in ev_path.read_text(encoding="utf-8").splitlines()[-events:]] if ev_path.exists() else []
    for a in st.get("accounts", {}).values():
        a["engine"].pop("log", None)
        a.pop("synced", None)
    return {"state": st, "events": ev[::-1]}


def make_handler(data_dir: Path, password: str):
    token = base64.b64encode(f"{USER}:{password}".encode()).decode()

    class H(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            log.info("%s %s", self.address_string(), fmt % args)

        def _auth(self) -> bool:
            got = (self.headers.get("Authorization") or "").removeprefix("Basic ").strip()
            if password and hmac.compare_digest(got, token):
                return True
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="papas"')
            self.end_headers()
            return False

        def _send(self, body: bytes, ctype: str) -> None:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if not self._auth():
                return
            if self.path.split("?")[0] == "/api/state":
                self._send(json.dumps(snapshot(data_dir), ensure_ascii=False).encode(), "application/json; charset=utf-8")
            elif self.path.split("?")[0] in ("/", "/index.html"):
                self._send(PAGE.read_bytes(), "text/html; charset=utf-8")
            else:
                self.send_error(404)

    return H


def start_dashboard(data_dir: Path, bind: str, port: int, password: str) -> ThreadingHTTPServer | None:
    if not password:
        log.warning("DASH_PASSWORD 가 없어 대시보드를 켜지 않습니다")
        return None
    srv = ThreadingHTTPServer((bind, port), make_handler(data_dir, password))
    threading.Thread(target=srv.serve_forever, daemon=True, name="dashboard").start()
    log.info("dashboard on %s:%s", bind, port)
    return srv
