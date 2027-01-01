#!/usr/bin/env python3
"""Веб-вход Telegram по QR (и 2FA) для аддона hotaru.

Запускается в процессе subctl: страница на UI_PORT, QR генерируется из
Telethon QRLogin, после входа сессия пишется в session_path, а subctl
подхватывает её и запускает бота.
"""

from __future__ import annotations

import asyncio
import hmac
import io
import json
import logging
import threading
import time
from typing import Any
from urllib.request import urlopen

LOG = logging.getLogger("weblogin")

PAGE = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>hotaru — вход Telegram</title>
<style>
:root { color-scheme: light dark; }
body { font: 16px/1.4 system-ui, sans-serif; margin: 0; min-height: 100vh;
       display: grid; place-items: center; background: #f5f6fa; color: #1f2430; }
.card { width: min(92vw, 420px); background: #fff; padding: 24px; border-radius: 16px;
        box-shadow: 0 10px 30px rgba(0,0,0,.12); text-align: center; }
h1 { font-size: 20px; margin: 0 0 8px; }
p { margin: 8px 0; }
img.qr { width: 260px; height: 260px; background: #fff; padding: 8px;
         border-radius: 8px; }
button, input { font: inherit; padding: 10px 14px; border-radius: 10px;
                border: 1px solid #c9cedb; box-sizing: border-box; }
button { background: #2563eb; color: #fff; border: 0; cursor: pointer; }
button.secondary { background: #eef1f8; color: #1f2430; }
input { margin: 6px 0 12px; width: 100%; }
.small { font-size: 14px; color: #5b6273; }
.error { color: #b42318; }
.ok { color: #17663a; }
.hidden { display: none; }
pre { text-align: left; font-size: 13px; white-space: pre-wrap; margin-top: 16px; }
</style>
</head>
<body>
<div class="card">
  <h1>Вход в Telegram</h1>
  <p id="msg">Готовим QR-код…</p>
  <div id="qr-wrap" class="hidden"><img id="qr" class="qr" alt="QR-код Telegram"></div>
  <p id="hint" class="small"></p>
  <form id="pwform" class="hidden">
    <input id="pw" type="password" placeholder="Пароль 2FA" autocomplete="current-password">
    <button type="submit">Войти</button>
  </form>
  <div><button id="restart" class="secondary hidden" type="button">Новый QR-код</button></div>
  <p id="status" class="small"></p>
  <pre id="vpn"></pre>
</div>
<script>
const token = new URLSearchParams(location.search).get("token") || "";
const $ = (id) => document.getElementById(id);
function setMsg(text, cls) { $("msg").textContent = text; $("msg").className = cls || ""; }
function show(el) { el.classList.remove("hidden"); }
function hide(el) { el.classList.add("hidden"); }
async function status() {
  const r = await fetch("/api/status?token=" + encodeURIComponent(token), {cache: "no-store"});
  if (!r.ok) throw new Error("HTTP " + r.status);
  return r.json();
}
function render(j) {
  const l = j.login || {}, v = j.vpn || {};
  if (l.status === "ready") {
    setMsg("Готово: сессия создана. Бот должен стартовать.", "ok");
    hide($("qr-wrap")); hide($("pwform")); hide($("restart"));
    $("hint").textContent = l.me ? ("Аккаунт: " + (l.me.username || l.me.id)) : "";
  } else if (l.status === "awaiting_scan") {
    setMsg("Сканируй QR-код в Telegram", "");
    show($("qr-wrap"));
    $("qr").src = "/qr.svg?token=" + encodeURIComponent(token) + "&t=" + Date.now();
    $("hint").textContent = "Telegram → Настройки → Устройства → Сканировать QR-код";
    hide($("pwform")); hide($("restart"));
  } else if (l.status === "awaiting_password") {
    setMsg("Нужен пароль 2FA", "");
    hide($("qr-wrap")); show($("pwform")); hide($("restart"));
    $("hint").textContent = "Введи пароль двухфакторной аутентификации аккаунта.";
  } else if (l.status === "error") {
    setMsg("Ошибка: " + (l.error || "неизвестно"), "error");
    hide($("qr-wrap")); hide($("pwform")); show($("restart"));
  } else {
    setMsg("Готовим QR-код…", "");
  }
  $("status").textContent = "Статус: " + (l.status || "idle");
  $("vpn").textContent = v
    ? ("VPN: " + (v.vpn && v.vpn.running ? "up" : "down") +
       "\\nУзел: " + (v.vpn && v.vpn.current ? v.vpn.current : "—") +
       "\\nБот: " + (v.bot && v.bot.online ? "online" : "offline"))
    : "VPN: статус недоступен";
}
async function poll() {
  try { render(await status()); }
  catch (e) { setMsg("Нет доступа к UI: " + e.message, "error"); }
}
poll();
setInterval(poll, 2000);
$("pwform").addEventListener("submit", async (e) => {
  e.preventDefault();
  const pw = $("pw").value;
  if (!pw) return;
  setMsg("Проверяю пароль…", "");
  const r = await fetch("/api/password?token=" + encodeURIComponent(token), {
    method: "POST",
    headers: {"Content-Type": "application/x-www-form-urlencoded"},
    body: "password=" + encodeURIComponent(pw)
  });
  const j = await r.json().catch(() => ({}));
  if (!j.ok) setMsg("Ошибка: " + (j.error || "не удалось войти"), "error");
  $("pw").value = "";
  poll();
});
$("restart").addEventListener("click", async () => {
  setMsg("Готов новый QR-код…", "");
  await fetch("/api/restart?token=" + encodeURIComponent(token), {method: "POST"});
  poll();
});
</script>
</body>
</html>
"""


def start_webui(
    ui_port: int,
    session_path: str,
    api_id: str,
    api_hash: str,
    socks_port: int,
    direct: bool,
    control_port: int,
    token: str,
) -> bool:
    try:
        from flask import Flask, Response, jsonify, request
        import qrcode
        from qrcode.image.svg import SvgPathImage
    except ImportError as exc:
        LOG.warning("web UI unavailable: %s", exc)
        return False

    class Login:
        def __init__(self) -> None:
            self.client = None
            self.qr = None
            self.wait_task = None
            self.status = "idle"
            self.error = None
            self.me = None
            self.qr_url = None

        def snapshot(self) -> dict:
            return {
                "status": self.status,
                "error": self.error,
                "me": self.me,
                "qr": self.status == "awaiting_scan",
            }

        def _make_client(self):
            from telethon import TelegramClient

            proxy = None if direct else ("socks5", "127.0.0.1", socks_port)
            return TelegramClient(
                session_path,
                int(api_id),
                api_hash,
                proxy=proxy,
                connection_retries=3,
                retry_delay=2,
                request_retries=3,
            )

        async def start_qr(self) -> None:
            if self.status == "ready":
                return
            try:
                if self.client is None:
                    self.client = self._make_client()
                    await self.client.connect()
                if await self.client.is_user_authorized():
                    me = await self.client.get_me()
                    self.status = "ready"
                    self.me = {"id": me.id, "username": me.username}
                    self.qr_url = None
                    self.error = None
                    return
                if self.wait_task and not self.wait_task.done():
                    self.wait_task.cancel()
                self.qr = await self.client.qr_login()
                self.qr_url = self.qr.url
                self.error = None
                self.status = "awaiting_scan"
                self.wait_task = asyncio.create_task(self.wait_qr())
            except Exception as exc:  # noqa: BLE001
                LOG.exception("QR login failed")
                self.status = "error"
                self.error = str(exc)
                self.qr_url = None

        async def wait_qr(self) -> None:
            from telethon.errors import SessionPasswordNeededError

            try:
                await self.qr.wait()
                me = await self.client.get_me()
                self.status = "ready"
                self.me = {"id": me.id, "username": me.username}
                self.qr_url = None
                self.error = None
                try:
                    await self.client.disconnect()
                except Exception:  # noqa: BLE001
                    pass
                self.client = None
            except SessionPasswordNeededError:
                self.status = "awaiting_password"
                self.qr_url = None
            except Exception as exc:  # noqa: BLE001
                LOG.warning("QR wait failed: %s", exc)
                self.status = "error"
                self.error = str(exc)
                self.qr_url = None

        async def restart(self) -> None:
            if self.status == "ready":
                return
            if self.wait_task and not self.wait_task.done():
                self.wait_task.cancel()
            if self.client is not None:
                try:
                    await self.client.disconnect()
                except Exception:  # noqa: BLE001
                    pass
                self.client = None
            self.qr = None
            self.qr_url = None
            self.error = None
            await self.start_qr()

        async def do_password(self, password: str) -> None:
            from telethon.errors import PasswordInvalidError, SessionPasswordNeededError

            try:
                await self.client.sign_in(password=password)
                me = await self.client.get_me()
                self.status = "ready"
                self.me = {"id": me.id, "username": me.username}
                self.qr_url = None
                self.error = None
                try:
                    await self.client.disconnect()
                except Exception:  # noqa: BLE001
                    pass
                self.client = None
            except SessionPasswordNeededError:
                self.status = "awaiting_password"
            except PasswordInvalidError:
                self.status = "awaiting_password"
                self.error = "Неверный пароль"
            except Exception as exc:  # noqa: BLE001
                self.status = "error"
                self.error = str(exc)

    login = Login()
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True, name="telethon-loop").start()

    def run_coro(coro, timeout: float = 20):
        return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=timeout)

    app = Flask(__name__)
    app.config["SERVER_NAME"] = None

    def _authorized() -> bool:
        if not token:
            return False
        supplied = ""
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            supplied = auth[7:]
        if not supplied:
            supplied = request.args.get("token", "")
        return hmac.compare_digest(supplied, token)

    @app.before_request
    def _check_auth():
        if request.path == "/favicon.ico":
            return Response("", 404)
        if not _authorized():
            return Response(
                '<!doctype html><meta charset="utf-8">'
                "<p>Открой страницу с токеном: <code>/?token=ВАШ_TOKEN</code></p>",
                401,
                {"Content-Type": "text/html; charset=utf-8"},
            )
        return None

    @app.get("/")
    def index():
        if login.status in ("idle", "error"):
            asyncio.run_coroutine_threadsafe(login.start_qr(), loop)
        return Response(PAGE, mimetype="text/html; charset=utf-8")

    @app.get("/qr.svg")
    def qr_svg():
        if not login.qr_url:
            return Response("no qr", 404)
        qr = qrcode.QRCode(border=2, error_correction=qrcode.constants.ERROR_CORRECT_M)
        qr.add_data(login.qr_url)
        image = qr.make_image(image_factory=SvgPathImage)
        buf = io.BytesIO()
        image.save(buf)
        return Response(buf.getvalue(), mimetype="image/svg+xml")

    @app.get("/api/status")
    def api_status():
        vpn = None
        try:
            with urlopen(f"http://127.0.0.1:{control_port}/status", timeout=2) as response:
                vpn = json.loads(response.read())
        except Exception:  # noqa: BLE001
            vpn = None
        return jsonify({"login": login.snapshot(), "vpn": vpn})

    @app.post("/api/password")
    def password():
        value = request.form.get("password", "")
        if not value:
            return jsonify({"ok": False, "error": "empty"}), 400
        try:
            run_coro(login.do_password(value), timeout=30)
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "error": str(exc)}), 500
        return jsonify({"ok": login.status == "ready", "status": login.status})

    @app.post("/api/restart")
    def restart():
        try:
            run_coro(login.restart(), timeout=20)
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "error": str(exc)}), 500
        return jsonify({"ok": True, "status": login.status})

    thread = threading.Thread(
        target=lambda: app.run(host="0.0.0.0", port=ui_port, threaded=True, debug=False),
        daemon=True,
        name="webui",
    )
    thread.start()
    time.sleep(0.5)
    if not thread.is_alive():
        return False
    LOG.info("web UI на порту %s (открывай с ?token=...)", ui_port)
    return True