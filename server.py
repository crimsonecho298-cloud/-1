"""Local web server: serves the reader UI and synthesizes speech with edge-tts.

    python server.py          # opens the page in your browser
    run_web.pyw               # opens it as its own window (no console)
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from core.lang_detect import detect_language  # noqa: E402
from core.segments import chunk_sentences, split_by_script  # noqa: E402

HOST, PORT = "127.0.0.1", 8777  # 8765 is AnkiConnect's port
URL = f"http://{HOST}:{PORT}/"
CLOUD = bool(os.environ.get("PORT"))  # hosted mode: public server, password required
PASSWORD = os.environ.get("TTS_PASSWORD", "")
_last_ping = 0.0
_port = PORT
_voices: dict | None = None


def make_plan(text: str, start: int, mode: str, sr_voice: str, ja_voice: str) -> list[dict]:
    """Split text[start:] into voice-tagged, sentence-sized chunks (global char offsets)."""
    tail = text[start:]
    default = {"sr": "sr-RS", "ja": "ja-JP"}.get(mode) or detect_language(tail)
    plan: list[dict] = []
    for a, b, lang in split_by_script(tail, default=default):  # type: ignore[arg-type]
        voice = ja_voice if lang == "ja-JP" else sr_voice
        for c, d in chunk_sentences(tail, a, b, first_is_short=not plan):
            if tail[c:d].strip():
                plan.append({"s": start + c, "e": start + d, "v": voice})
    return plan


async def _synth(text: str, voice: str) -> tuple[bytes, list[list]]:
    import edge_tts

    com = edge_tts.Communicate(text, voice=voice, boundary="WordBoundary")
    audio, words = bytearray(), []
    async for ch in com.stream():
        kind = ch.get("type")
        if kind == "audio":
            audio.extend(ch.get("data") or b"")
        elif kind == "WordBoundary":
            words.append([int(ch.get("offset", 0)) // 10_000, str(ch.get("text", ""))])
    return bytes(audio), words


def synth(text: str, voice: str) -> dict:
    audio, words = asyncio.run(asyncio.wait_for(_synth(text, voice), timeout=30))
    if not audio:
        raise RuntimeError(f"Празан звук ({voice})")
    return {"audio": base64.b64encode(audio).decode("ascii"), "words": words}


def voices() -> dict:
    """All Edge voices usable for Serbian and Japanese text (multilingual ones read Japanese too)."""
    global _voices
    if _voices is None:
        import edge_tts

        out: dict[str, list] = {"sr": [], "ja": []}
        for v in asyncio.run(edge_tts.list_voices()):
            name, loc = v["ShortName"], v["Locale"]
            who = name.split("-", 2)[2].replace("Neural", "")
            label = f"{who} ({'женски' if v.get('Gender') == 'Female' else 'мушки'})"
            if loc == "sr-RS":
                out["sr"].append([name, label])
            elif loc == "ja-JP":
                out["ja"].insert(0, [name, label])
            elif "Multilingual" in name:
                out["ja"].append([name, label + " · " + loc])
        _voices = out
    return _voices


def lan_ip() -> str:
    """This PC's address on the local network (no packets are sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("10.255.255.255", 1))
            return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"


# ---- public link (Cloudflare quick tunnel) -------------------------------------------------
CF_URL = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"
CF_EXE = ROOT / "cloudflared.exe"
_tunnel: dict = {"state": "idle", "url": "", "msg": ""}  # idle | starting | ready | error
_tunnel_proc: subprocess.Popen | None = None
_tunnel_lock = threading.Lock()
_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _find_cloudflared() -> str | None:
    if CF_EXE.exists():
        return str(CF_EXE)
    found = shutil.which("cloudflared")
    if found:
        return found
    if os.name != "nt":
        return None
    _tunnel["msg"] = "Преузимам cloudflared (једном, ~30 MB)…"
    tmp = CF_EXE.with_suffix(".part")
    with urllib.request.urlopen(CF_URL, timeout=60) as r, open(tmp, "wb") as f:
        shutil.copyfileobj(r, f)
    tmp.replace(CF_EXE)
    return str(CF_EXE)


def _run_tunnel() -> None:
    global _tunnel_proc
    try:
        exe = _find_cloudflared()
        if not exe:
            raise RuntimeError("cloudflared није инсталиран")
        _tunnel["msg"] = "Правим јавну адресу…"
        proc = subprocess.Popen(
            [exe, "tunnel", "--url", f"http://127.0.0.1:{_port}", "--no-autoupdate"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
            creationflags=_NOWIN,
        )
        _tunnel_proc = proc
        for line in proc.stdout:  # type: ignore[union-attr]
            m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
            if m and _tunnel["state"] != "ready":
                _tunnel.update(state="ready", url=m.group(0) + "/", msg="")
        raise RuntimeError("Веза је прекинута")  # stdout closed: process ended
    except Exception as exc:  # noqa: BLE001
        _tunnel.update(state="error", url="", msg=str(exc) or exc.__class__.__name__)


def start_tunnel() -> None:
    with _tunnel_lock:
        if _tunnel["state"] in ("starting", "ready"):
            return
        _tunnel.update(state="starting", url="", msg="Покрећем…")
    threading.Thread(target=_run_tunnel, daemon=True).start()


def stop_tunnel() -> None:
    if _tunnel_proc and _tunnel_proc.poll() is None:
        _tunnel_proc.terminate()


LOGIN_PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Пријава</title><body style="font:18px system-ui;background:#111;color:#eee;display:grid;place-items:center;height:100vh;margin:0">
<form method=post action=/login style="display:grid;gap:12px;width:min(320px,86vw)">
<b>Лозинка</b><input type=password name=p autofocus style="font:inherit;padding:10px">
<button style="font:inherit;padding:10px">Уђи</button>__ERR__</form>"""


def _token() -> str:
    return hmac.new(PASSWORD.encode(), b"tts-session", hashlib.sha256).hexdigest()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args) -> None:  # no console under pythonw
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj: object) -> None:
        self._send(code, json.dumps(obj).encode(), "application/json")

    def _authed(self) -> bool:
        if not CLOUD or not PASSWORD:  # no TTS_PASSWORD set: open access
            return True
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "tts_auth" and hmac.compare_digest(v, _token()):
                return True
        return False

    def _login_page(self, err: str = "") -> None:
        page = LOGIN_PAGE.replace("__ERR__", f"<span style=color:#f66>{err}</span>" if err else "")
        self._send(200, page.encode(), "text/html; charset=utf-8")

    def _remote(self) -> bool:
        """True when the request came through the Cloudflare tunnel (not from this PC / LAN)."""
        return "Cf-Connecting-Ip" in self.headers or "Cf-Ray" in self.headers

    def do_GET(self) -> None:  # noqa: N802
        global _last_ping
        if not self._authed():
            if self.path.startswith("/api/"):
                self._json(401, {"error": "Потребна је пријава"})
            else:
                self._login_page()
            return
        if self.path.startswith("/api/ping"):
            _last_ping = time.time()
            self._json(200, {"ok": True})
        elif self.path.startswith("/api/info"):
            if CLOUD:
                self._json(200, {"cloud": True})
            elif self._remote():  # the public link must not reveal or control itself
                self._json(403, {"error": "local only"})
            else:
                self._json(200, {"url": f"http://{lan_ip()}:{_port}/", "tunnel": _tunnel})
        elif self.path.startswith("/api/voices"):
            try:
                self._json(200, voices())
            except Exception as exc:  # noqa: BLE001
                self._json(500, {"error": str(exc)})
        elif self.path in ("/", "/index.html"):
            self._send(200, (ROOT / "web" / "index.html").read_bytes(), "text/html; charset=utf-8")
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self) -> None:  # noqa: N802
        if self.path == "/login":
            body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
            given = urllib.parse.parse_qs(body).get("p", [""])[0]
            if CLOUD and hmac.compare_digest(given.encode(), PASSWORD.encode()):
                self.send_response(303)
                self.send_header("Location", "/")
                self.send_header("Set-Cookie", f"tts_auth={_token()}; Max-Age=31536000; Path=/; HttpOnly; Secure; SameSite=Lax")
                self.end_headers()
            else:
                time.sleep(1.5)  # slow down guessing
                self._login_page("Погрешна лозинка")
            return
        if not self._authed():
            self._json(401, {"error": "Потребна је пријава"})
            return
        try:
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            if self.path == "/api/plan":
                self._json(200, make_plan(req["text"], int(req.get("from", 0)),
                                          req.get("mode", "auto"), req["sr"], req["ja"]))
            elif self.path == "/api/tunnel":
                if self._remote():
                    self._json(403, {"error": "local only"})
                else:
                    start_tunnel()
                    self._json(200, _tunnel)
            elif self.path == "/api/chunk":
                self._json(200, synth(req["text"], req["voice"]))
            else:
                self._send(404, b"not found", "text/plain")
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"error": str(exc) or exc.__class__.__name__})


def open_window(as_app: bool) -> None:
    """Open the UI as a standalone Brave/Chrome/Edge app window, else a normal browser tab."""
    if as_app:
        env = os.environ
        for base in (env.get("ProgramFiles", ""), env.get("ProgramFiles(x86)", ""), env.get("LocalAppData", "")):
            for rel in (
                r"BraveSoftware\Brave-Browser\Application\brave.exe",
                r"Google\Chrome\Application\chrome.exe",
                r"Microsoft\Edge\Application\msedge.exe",
            ):
                exe = os.path.join(base, rel)
                if base and os.path.exists(exe):
                    subprocess.Popen([exe, f"--app={URL}", "--window-size=1180,860"])
                    return
    webbrowser.open(URL)


def _watchdog() -> None:
    """Exit shortly after the last page is closed (the page pings every few seconds)."""
    while True:
        time.sleep(3)
        if _last_ping and time.time() - _last_ping > 90:  # background tabs throttle timers
            stop_tunnel()
            os._exit(0)


def _is_ours(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://{HOST}:{port}/api/ping", timeout=1) as r:
            return json.load(r).get("ok") is True
    except Exception:  # noqa: BLE001
        return False


def _is_free(port: int) -> bool:
    with socket.socket() as sock:
        return sock.connect_ex((HOST, port)) != 0


def main(as_app: bool = False) -> None:
    global URL, _port
    if CLOUD:
        _port = int(os.environ["PORT"])
        ThreadingHTTPServer.allow_reuse_address = True
        ThreadingHTTPServer(("0.0.0.0", _port), Handler).serve_forever()
        return
    for port in range(PORT, PORT + 20):
        if _is_ours(port):  # our server is already running: just open a window
            URL = f"http://{HOST}:{port}/"
            open_window(as_app)
            return
        if _is_free(port):
            break  # busy ports belong to other programs (e.g. Anki)
    else:
        raise SystemExit("Nema slobodnog porta")
    URL = f"http://{HOST}:{port}/"
    _port = port
    ThreadingHTTPServer.allow_reuse_address = True
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)  # reachable from the phone (same Wi-Fi)
    threading.Thread(target=_watchdog, daemon=True).start()
    threading.Timer(0.4, open_window, args=(as_app,)).start()
    server.serve_forever()


if __name__ == "__main__":
    main(as_app="--app" in sys.argv)

