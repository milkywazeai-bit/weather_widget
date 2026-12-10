"""테스트용 가짜 구글 (OAuth 기기 코드 로그인 + 드라이브 v3). 실제 네트워크 없이 httpx.MockTransport 로 동작."""

from __future__ import annotations

import itertools
import json
import re
from dataclasses import dataclass, field
from urllib.parse import parse_qs

import httpx

FOLDER = "application/vnd.google-apps.folder"


@dataclass
class DriveFile:
    id: str
    name: str
    parents: list[str]
    mime: str
    content: bytes = b""


@dataclass
class FakeGoogle:
    account: str = "me@example.com"
    # 기기 로그인 폴링 응답 순서 (예: ["authorization_pending", "ok"])
    device_script: list[str] = field(default_factory=lambda: ["authorization_pending", "ok"])
    device_code_error: str | None = None
    refresh_error: str | None = None
    files: dict[str, DriveFile] = field(default_factory=dict)
    fail_uploads: dict[str, int] = field(default_factory=dict)  # 파일 이름 → 몇 번 실패시킬지 (500)
    quota_full: bool = False
    requests: list[httpx.Request] = field(default_factory=list)

    def __post_init__(self):
        self._ids = itertools.count(1)
        self._tokens = itertools.count(1)
        self.valid_tokens: set[str] = set()
        self.refresh_tokens: set[str] = set()
        self.revoked: list[str] = []
        self.sessions: dict[str, dict] = {}

    # ── 도우미 ──────────────────────────────────

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    def expire_access_tokens(self) -> None:
        self.valid_tokens.clear()

    def tree(self) -> dict[str, bytes | dict]:
        """{'Memex 백업': {'DB': {'memex_...db': b'...'}}} 처럼 보기 쉬운 모양."""
        def children(pid):
            out = {}
            for f in self.files.values():
                if pid in f.parents:
                    out[f.name] = children(f.id) if f.mime == FOLDER else f.content
            return out
        return children("root")

    def _new_access(self) -> dict:
        token = f"at-{next(self._tokens)}"
        self.valid_tokens.add(token)
        return {"access_token": token, "expires_in": 3599, "token_type": "Bearer"}

    # ── 요청 처리 ───────────────────────────────

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = request.url
        if url.host == "oauth2.googleapis.com":
            return self._oauth(request)
        auth = request.headers.get("Authorization", "")
        if auth.removeprefix("Bearer ") not in self.valid_tokens:
            return httpx.Response(401, json={"error": {"code": 401, "status": "UNAUTHENTICATED"}})
        path = url.path
        if path == "/drive/v3/about":
            return httpx.Response(200, json={"user": {"emailAddress": self.account}})
        if path == "/drive/v3/files" and request.method == "GET":
            return self._search(url.params.get("q", ""))
        if path == "/drive/v3/files" and request.method == "POST":
            meta = json.loads(request.content)
            f = DriveFile(f"id{next(self._ids)}", meta["name"], meta.get("parents", ["root"]), meta["mimeType"])
            self.files[f.id] = f
            return httpx.Response(200, json={"id": f.id})
        if m := re.fullmatch(r"/drive/v3/files/(\w+)", path):
            if request.method == "DELETE":
                return httpx.Response(204) if self.files.pop(m.group(1), None) else httpx.Response(404, json={})
        if path.startswith("/upload/drive/v3/files"):
            return self._upload(request)
        return httpx.Response(404, json={"error": {"message": f"unknown {request.method} {path}"}})

    def _oauth(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if request.url.path == "/device/code":
            if self.device_code_error:
                return httpx.Response(401, json={"error": self.device_code_error})
            assert form["scope"] == "https://www.googleapis.com/auth/drive.file"
            return httpx.Response(200, json={
                "device_code": "dev-1", "user_code": "ABCD-EFGH", "verification_url": "https://www.google.com/device",
                "expires_in": 1800, "interval": 5,
            })
        if request.url.path == "/revoke":
            self.revoked.append(form["token"])
            self.refresh_tokens.discard(form["token"])
            return httpx.Response(200, json={})
        if form.get("grant_type") == "urn:ietf:params:oauth:grant-type:device_code":
            step = self.device_script.pop(0) if self.device_script else "expired_token"
            if step != "ok":
                return httpx.Response(428 if step == "authorization_pending" else 400, json={"error": step})
            self.refresh_tokens.add("rt-1")
            return httpx.Response(200, json={**self._new_access(), "refresh_token": "rt-1",
                                             "scope": "https://www.googleapis.com/auth/drive.file"})
        if form.get("grant_type") == "refresh_token":
            if self.refresh_error or form["refresh_token"] not in self.refresh_tokens:
                return httpx.Response(400, json={"error": self.refresh_error or "invalid_grant"})
            return httpx.Response(200, json=self._new_access())
        return httpx.Response(400, json={"error": "unsupported_grant_type"})

    def _search(self, q: str) -> httpx.Response:
        name = re.search(r"name = '((?:\\.|[^'])*)'", q)
        parent = re.search(r"'([^']+)' in parents", q)
        is_folder = "mimeType = " in q
        found = [
            {"id": f.id, "name": f.name, "size": str(len(f.content))}
            for f in self.files.values()
            if (not parent or parent.group(1) in f.parents)
            and (not name or f.name == name.group(1).replace("\\'", "'").replace("\\\\", "\\"))
            and ((f.mime == FOLDER) == is_folder)
        ]
        return httpx.Response(200, json={"files": found})

    def _upload(self, request: httpx.Request) -> httpx.Response:
        if "upload_id" in request.url.params:  # 2단계: 내용 보내기
            session = self.sessions.pop(request.url.params["upload_id"])
            name = session["name"]
            if self.quota_full:
                return httpx.Response(403, json={"error": {"errors": [{"reason": "storageQuotaExceeded"}]}})
            if self.fail_uploads.get(name):
                self.fail_uploads[name] -= 1
                self.sessions[request.url.params["upload_id"]] = session
                return httpx.Response(500, json={"error": {"message": "backend"}})
            if session["file_id"]:
                f = self.files[session["file_id"]]
                f.content = request.content
            else:
                f = DriveFile(f"id{next(self._ids)}", name, session["parents"], session["mime"], request.content)
                self.files[f.id] = f
            return httpx.Response(200, json={"id": f.id})
        # 1단계: 업로드 세션 만들기
        meta = json.loads(request.content)
        file_id = None
        if m := re.fullmatch(r"/upload/drive/v3/files/(\w+)", request.url.path):
            file_id = m.group(1)
            if file_id not in self.files:
                return httpx.Response(404, json={"error": {"message": "File not found"}})
        sid = f"s{len(self.sessions) + len(self.requests)}"
        self.sessions[sid] = {"name": meta["name"], "parents": meta.get("parents", []), "file_id": file_id,
                              "mime": request.headers.get("X-Upload-Content-Type", "")}
        return httpx.Response(200, headers={"Location": f"https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id={sid}"})
