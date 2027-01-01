#!/usr/bin/env python3
"""hotaru — Telegram userbot (Telethon) через локальный SOCKS mihomo.

  hotaru.py login   # интерактивный вход (телефон/код/2FA), сохраняет сессию
  hotaru.py run     # постоянная работа (её поднимает subctl.py)

Окружение:
  API_ID, API_HASH     из my.telegram.org → API development tools
  SESSION              путь к файлу сессии (по умолчанию hotaru.session)
  SOCKS_PORT           локальный SOCKS5 mihomo (по умолчанию 7891)
  ALLOWED_USER_IDS     список Telegram user id, которым можно писать команды
  HEARTBEAT_FILE       куда писать heartbeat (по умолчанию heartbeat.json)
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any
from urllib.request import urlopen

START = time.time()


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def make_client():
    try:
        from telethon import TelegramClient
    except ImportError:
        print("Нет telethon. Установи: pip install telethon pysocks", file=sys.stderr)
        raise SystemExit(2)

    api_id = env("API_ID").strip()
    api_hash = env("API_HASH").strip()
    if not api_id or not api_hash:
        print(
            "Не заданы API_ID/API_HASH. Получи их на my.telegram.org → "
            "API development tools.",
            file=sys.stderr,
        )
        raise SystemExit(2)

    session = env("SESSION", "hotaru.session")
    socks_port = env_int("SOCKS_PORT", 7891)
    direct = env("HOTARI_DIRECT", "0").strip().lower() in ("1", "true", "yes", "on")
    # Telethon умеет принимать кортеж для PySocks: (тип, хост, порт)
    proxy = None if direct else ("socks5", "127.0.0.1", socks_port)
    return TelegramClient(
        session,
        int(api_id),
        api_hash,
        proxy=proxy,
        connection_retries=10,
        retry_delay=5,
        request_retries=5,
    )


def env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def write_heartbeat(path: Path, me: Any) -> None:
    payload = {
        "ts": time.time(),
        "pid": os.getpid(),
        "uptime": int(time.time() - START),
        "user_id": getattr(me, "id", None),
        "username": getattr(me, "username", None),
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        print(f"heartbeat: {exc}", file=sys.stderr)


def control_status() -> dict[str, Any] | None:
    port = env_int("CONTROL_PORT", 8081)
    try:
        with urlopen(f"http://127.0.0.1:{port}/status", timeout=3) as response:
            return json.loads(response.read())
    except Exception:  # noqa: BLE001 - статус не должен ломать ответ
        return None


def status_text(me: Any) -> str:
    lines = [
        f"hotaru: online (аккаунт {me.id})",
        f"в работе: {int(time.time() - START)} с",
    ]
    data = control_status()
    if not data:
        lines.append("VPN: статус недоступен (control server не отвечает)")
        return "\n".join(lines)
    vpn = data.get("vpn") or {}
    bot = data.get("bot") or {}
    lines.append(f"VPN: {'up' if vpn.get('running') else 'down'}")
    lines.append(f"узел: {vpn.get('current') or 'не определён'}")
    lines.append(f"сервис: {'bot online' if bot.get('online') else 'bot offline'}")
    return "\n".join(lines)


async def run_bot() -> int:
    client = make_client()
    from telethon import events
    await client.connect()
    if not await client.is_user_authorized():
        print("Сессия не авторизована. Запусти: subctl.py login", file=sys.stderr)
        return 2

    me = await client.get_me()
    if me is None:
        print("Не удалось получить данные аккаунта", file=sys.stderr)
        return 2

    allowed = {
        int(part)
        for part in env("ALLOWED_USER_IDS").replace(" ", "").split(",")
        if part
    }
    if not allowed:
        print(
            "WARNING: ALLOWED_USER_IDS пуст — бот не будет отвечать никому",
            file=sys.stderr,
        )

    heartbeat_file = Path(env("HEARTBEAT_FILE", "heartbeat.json"))
    stop = asyncio.Event()

    async def heartbeat_loop() -> None:
        while not stop.is_set():
            write_heartbeat(heartbeat_file, me)
            try:
                await asyncio.wait_for(stop.wait(), timeout=30)
            except asyncio.TimeoutError:
                pass

    task = asyncio.create_task(heartbeat_loop())

    def is_allowed(sender_id: int | None) -> bool:
        return not allowed or (sender_id is not None and sender_id in allowed)

    @client.on(events.NewMessage(incoming=True))
    async def handler(event) -> None:
        if not is_allowed(event.sender_id):
            return
        text = (event.raw_text or "").strip()
        if not text.startswith("/"):
            return
        command = text.split()[0].split("@")[0].lower()
        try:
            if command == "/ping":
                await event.reply("pong")
            elif command == "/status":
                await event.reply(status_text(me))
            elif command == "/help":
                await event.reply("/ping — проверка\n/status — состояние бота и VPN")
        except Exception as exc:  # noqa: BLE001 - не роняем бота из-за одного ответа
            print("handler error:", exc, file=sys.stderr)

    print(
        f"hotaru as {me.id} (@{me.username}) connected, "
        f"socks 127.0.0.1:{env('SOCKS_PORT', '7891')}"
    )
    try:
        await client.run_until_disconnected()
    finally:
        stop.set()
        task.cancel()
        await client.disconnect()
    return 0


async def do_login() -> int:
    client = make_client()
    try:
        await client.start()  # интерактивно: телефон, код, 2FA
        me = await client.get_me()
        if me is None:
            print("Не удалось получить аккаунт", file=sys.stderr)
            return 1
        print(f"OK: {me.id}" + (f" @{me.username}" if me.username else ""))
        print(f"сессия: {env('SESSION', 'hotaru.session')}")
        return 0
    finally:
        await client.disconnect()


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] not in ("login", "run"):
        print("usage: hotaru.py login|run", file=sys.stderr)
        return 2
    action = sys.argv[1]
    try:
        if action == "login":
            return asyncio.run(do_login())
        return asyncio.run(run_bot())
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())