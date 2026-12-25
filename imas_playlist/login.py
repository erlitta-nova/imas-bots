"""Google's permission to change the playlists of the account: asked for once, in the owner's browser.

The OAuth flow for desktop apps (https://developers.google.com/identity/protocols/oauth2/native-app): Google
sends the browser back to a port of this computer. On a server, that port is reached through ssh -L.
"""

from __future__ import annotations

import base64
import getpass
import hashlib
import json
import os
import secrets
import tempfile
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import requests

from .api import SCOPE, ApiError, token_request

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
PORT = 18765
WAIT_SEC = 900


def credentials_path() -> Path:
    return Path(os.environ.get("IMAS_BOTS_GOOGLE") or Path.home() / ".config" / "imas-bots" / "google.json")


def load_credentials(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    return {str(k): str(v) for k, v in json.loads(path.read_text(encoding="utf-8")).items()}


def save_credentials(path: Path, credentials: dict[str, str]) -> None:
    """Readable by the owner only, from the moment the file exists (mkstemp creates it so)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(credentials, fh)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def _challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


class _Server(HTTPServer):
    answer: dict[str, str] | None = None
    state = ""


class _Handler(BaseHTTPRequestHandler):
    server: _Server
    timeout = 10  # a connection that sends nothing (browsers open spare ones) must not block the real answer

    def do_GET(self) -> None:
        query = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
        ours = secrets.compare_digest(query.get("state", "").encode(), self.server.state.encode())
        if ours and ("code" in query or "error" in query):
            self.server.answer = query
            text = "許可を受け取りました。この画面を閉じて、ターミナルに戻ってください。" if "code" in query else "許可されませんでした。"
        else:
            text = "ログインの応答ではありません。"
        body = f"<!DOCTYPE html><meta charset=utf-8><p>{text}</p>".encode()
        self.send_response(200 if ours else 404)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        """Nothing: the request line holds the code."""


def login(path: Path, *, port: int = PORT, wait_sec: float = WAIT_SEC, session: requests.Session | None = None) -> None:
    try:  # (before the owner has typed anything)
        server = _Server(("127.0.0.1", port), _Handler)
    except OSError as exc:
        raise ValueError(f"ポート {port} を使えません（{exc.strerror}）。ほかの login が動いていないか確かめてください") from None
    with server:
        _login(path, server, wait_sec, session or requests.Session())


def _login(path: Path, server: _Server, wait_sec: float, session: requests.Session) -> None:
    credentials = load_credentials(path)
    if not credentials.get("client_id") or not credentials.get("client_secret"):
        print("Google Cloud で作った OAuth クライアント（デスクトップ アプリ）の値を貼り付けてください。")
        credentials = {"client_id": input("クライアント ID: ").strip(),
                       "client_secret": getpass.getpass("クライアント シークレット（画面には出ません）: ").strip()}
        if not credentials["client_id"].endswith(".apps.googleusercontent.com") or not credentials["client_secret"]:
            raise ValueError("クライアント ID は .apps.googleusercontent.com で終わります。もう一度実行してください")
    verifier, state = secrets.token_urlsafe(64), secrets.token_urlsafe(24)
    server.state = state
    server.timeout = 1
    redirect = f"http://127.0.0.1:{server.server_address[1]}"
    print("\n次の URL をブラウザで開き、再生リストを持つアカウントで許可してください"
          "（許可の期間を選ぶ画面が出たら、期限なしを選びます）:\n")
    print(AUTH_URL + "?" + urlencode({
        "client_id": credentials["client_id"], "redirect_uri": redirect, "response_type": "code", "scope": SCOPE,
        "code_challenge": _challenge(verifier), "code_challenge_method": "S256", "state": state,
        "access_type": "offline", "prompt": "consent"}), flush=True)
    until = time.monotonic() + wait_sec
    while server.answer is None:
        if time.monotonic() >= until:
            raise TimeoutError("時間内に許可されませんでした。もう一度実行してください")
        server.handle_request()
    answer = server.answer
    if "code" not in answer:
        raise PermissionError(f"許可されませんでした（{answer.get('error')}）")
    token = token_request(session, {
        "client_id": credentials["client_id"], "client_secret": credentials["client_secret"], "code": answer["code"],
        "code_verifier": verifier, "grant_type": "authorization_code", "redirect_uri": redirect})
    if SCOPE not in str(token.get("scope", "")).split() or not token.get("refresh_token"):
        raise ApiError(200, "incomplete", "YouTube の権限が許可されていません。もう一度実行し、確認欄をすべて選んでください")
    credentials["refresh_token"] = str(token["refresh_token"])
    save_credentials(path, credentials)
    print(f"\n許可を保存しました: {path}")
    lasts = token.get("refresh_token_expires_in")
    if lasts:
        print(f"⚠️ この許可は {int(lasts) // 86400} 日で切れます。Google Cloud のプロジェクトが「テスト」の状態だと 7 日で切れるので、"
              f"アプリを公開するか、個人用（Personal）のプロジェクトで作り直し、{path} を消してからもう一度実行してください。")
