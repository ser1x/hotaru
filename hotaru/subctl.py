#!/usr/bin/env python3
"""Управление подпиской VPN + запуск userbot'а hotaru.

Что делает:
  * скачивает подписку (Clash YAML, base64 от неё, ссылки v2ray/ss/trojan/hy2),
  * рендерит конфиг mihomo с авто-выбором самого быстрого рабочего узла,
  * запускает/перезапускает mihomo и userbot'а (Telethon),
  * отдаёт статус и приём POST-/refresh по HTTP (для Home Assistant).

Запуск:
  subctl.py login           # поднять VPN и интерактивный вход (Linux/CLI)
  subctl.py check            # проверить подписку и сгенерировать конфиг, ничего не стартуя
  subctl.py daemon           # постоянный процесс (systemd)

В аддоне есть веб-вход QR/2FA на UI_PORT (weblogin.py); subctl.py login —
для обычного Linux/CLI.

Переменные окружения (см. config.example.env):
  SUBSCRIPTION_URL   ссылка на подписку (обязательно)
  MIHOMO_BIN         путь к бинарнику mihomo (по умолчанию /usr/local/bin/mihomo)
  WORK_DIR           каталог для конфигов/сессий (по умолчанию /var/lib/hotaru)
  MIXED_PORT         порт mixed-инбаунда mihomo (по умолчанию 7890)
  SOCKS_PORT         порт SOCKS5 для бота (по умолчанию 7891)
  API_PORT           порт API mihomo на 127.0.0.1 (по умолчанию 9090)
  DNS_PORT           порт DNS mihomo (по умолчанию 1053)
  MIHOMO_SECRET      секрет API mihomo (генерируется, если не задан)
  CONTROL_HOST       слушать на (по умолчанию 0.0.0.0)
  CONTROL_PORT       порт status-сервера (по умолчанию 8081)
  CONTROL_TOKEN      токен для POST /refresh, /test
  REFRESH_HOURS      как часто обновлять подписку (по умолчанию 6)
  TEST_URL           URL проверки скорости узла (по умолчанию https://telegram.org)
"""

from __future__ import annotations

import argparse
import base64
import binascii
import gzip
import hmac
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse
from urllib.request import Request, urlopen

import yaml

__version__ = "1.0"
GROUP = "HOTARU"
DEFAULT_TEST_URL = "https://telegram.org"
LOG = logging.getLogger("subctl")


class SubscriptionError(RuntimeError):
    pass


# --------------------------------------------------------------------------- utils


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def load_env_file(path: str) -> None:
    """Минимальный парсер KEY=VALUE (без export, с простыми кавычками)."""
    p = Path(path).expanduser()
    if not p.is_file():
        raise SubscriptionError(f"файл окружения не найден: {p}")
    for lineno, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)


_ADDON_OPTION_ENV = {
    "subscription_url": "SUBSCRIPTION_URL",
    "api_id": "API_ID",
    "api_hash": "API_HASH",
    "allowed_user_ids": "ALLOWED_USER_IDS",
    "session_file": "SESSION",
    "control_token": "CONTROL_TOKEN",
    "refresh_hours": "REFRESH_HOURS",
    "test_url": "TEST_URL",
    "socks_port": "SOCKS_PORT",
    "mixed_port": "MIXED_PORT",
    "api_port": "API_PORT",
    "dns_port": "DNS_PORT",
    "control_port": "CONTROL_PORT",
    "ui_port": "UI_PORT",
    "log_level": "LOG_LEVEL",
}


def _load_addon_options(path: str | Path = "/data/options.json") -> None:
    """Прочитать /data/options.json аддона (не затирает уже заданные env)."""
    options_path = Path(path)
    if not options_path.is_file():
        return
    try:
        options = json.loads(options_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        LOG.warning("не удалось прочитать %s", options_path)
        return
    if not isinstance(options, dict):
        return
    for key, env_name in _ADDON_OPTION_ENV.items():
        if os.environ.get(env_name):
            continue
        if key not in options or options[key] is None:
            continue
        value = options[key]
        if isinstance(value, (list, tuple)):
            value = ",".join(str(item) for item in value)
        os.environ.setdefault(env_name, str(value))


def _resolve_session(workdir: Path) -> Path:
    raw = os.environ.get("SESSION", "").strip()
    configured: Path | None = None
    if raw:
        path = Path(raw).expanduser()
        configured = path if path.is_absolute() else workdir / path
    candidates = ([configured] if configured else []) + [
        Path("/share/hotaru/hotaru.session"),
        workdir / "hotaru.session",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return configured or (workdir / "hotaru.session")


def _normalize_subscription_url(raw: str) -> str:
    url = raw.strip().strip("\"'").strip()
    if not url:
        raise SubscriptionError("не задана SUBSCRIPTION_URL")
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise SubscriptionError(
            "SUBSCRIPTION_URL некорректен: укажите полный http(s) URL без "
            "кавычек (например, https://example.com/sub)"
        )
    return url


def load_config() -> dict[str, Any]:
    _load_addon_options()
    workdir = Path(os.environ.get("WORK_DIR", "/var/lib/hotaru")).expanduser()
    subscription_url = _normalize_subscription_url(
        os.environ.get("SUBSCRIPTION_URL", "")
    )
    cfg: dict[str, Any] = {
        "subscription_url": subscription_url,
        "mihomo_bin": os.environ.get("MIHOMO_BIN", "/usr/local/bin/mihomo").strip(),
        "workdir": workdir,
        "config_path": workdir / "mihomo.yaml",
        "heartbeat": workdir / "heartbeat.json",
        "session": _resolve_session(workdir),
        "mixed_port": env_int("MIXED_PORT", 7890),
        "socks_port": env_int("SOCKS_PORT", 7891),
        "api_port": env_int("API_PORT", 9090),
        "dns_port": env_int("DNS_PORT", 1053),
        "secret": os.environ.get("MIHOMO_SECRET", "").strip() or os.urandom(16).hex(),
        "control_host": os.environ.get("CONTROL_HOST", "0.0.0.0"),
        "control_port": env_int("CONTROL_PORT", 8081),
        "ui_port": env_int("UI_PORT", 8080),
        "control_token": os.environ.get("CONTROL_TOKEN", "").strip(),
        "refresh_hours": env_int("REFRESH_HOURS", 6),
        "test_url": os.environ.get("TEST_URL", DEFAULT_TEST_URL),
        "bot_script": Path(__file__).resolve().with_name("hotaru.py"),
        "python": sys.executable,
    }
    return cfg


# ------------------------------------------------------------------- subscription


def fetch(url: str, timeout: int = 25) -> str:
    req = Request(url, headers={"User-Agent": f"hotaru-subctl/{__version__}"})
    with urlopen(req, timeout=timeout) as resp:  # noqa: S310 - URL задаётся пользователем
        raw = resp.read()
        headers = resp.headers or {}
        encoding = (headers.get("Content-Encoding") or "").lower()
    if encoding == "gzip":
        raw = gzip.decompress(raw)
    elif encoding == "br":
        raise SubscriptionError("сервер отдаёт br, а биндинг не умеет его распаковать")
    return raw.decode("utf-8", "replace")


_B64_ALPHABET = set(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=-_"
)


def _maybe_b64(text: str) -> str | None:
    """Если текст похож на base64 — вернуть декодированный UTF-8, иначе None."""
    compact = "".join(text.split())
    if len(compact) < 16:
        return None
    if not set(compact) <= _B64_ALPHABET:
        return None
    padded = compact + "=" * (-len(compact) % 4)
    try:
        raw = base64.b64decode(padded, validate=True)
    except binascii.Error:
        try:
            raw = base64.urlsafe_b64decode(padded)
        except (binascii.Error, ValueError):
            return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _looks_yaml(text: str) -> bool:
    head = text.lstrip()
    while head.startswith("---"):
        head = head[3:].lstrip()
    if head.startswith("{"):
        return "proxies" in head.lower()
    return head.startswith(
        ("proxies:", "proxy-groups:", "payload:", "proxy-providers:")
    )


def _looks_links(text: str) -> bool:
    schemes = ("vmess://", "vless://", "trojan://", "ss://", "hy2://", "hysteria2://")
    return any(line.strip().startswith(schemes) for line in text.splitlines() if line.strip())


def _fingerprint(proxy: dict[str, Any]) -> tuple:
    return (
        proxy.get("type"),
        proxy.get("server"),
        proxy.get("port"),
        proxy.get("uuid") or proxy.get("password") or proxy.get("name"),
    )


def parse_clash(text: str) -> list[dict[str, Any]]:
    data = yaml.safe_load(text)
    if not isinstance(data, dict):
        raise SubscriptionError("Clash: ожидался mapping в начале документа")
    raw_proxies = data.get("proxies") or []
    if not isinstance(raw_proxies, list):
        raise SubscriptionError("Clash: поле proxies не список")
    proxies = []
    for item in raw_proxies:
        if isinstance(item, dict) and item.get("name") and item.get("type"):
            proxies.append(dict(item))
    return proxies


def _split_link(line: str) -> tuple[str, str, str]:
    if "://" not in line:
        raise ValueError("нет схемы")
    scheme, rest = line.split("://", 1)
    name = ""
    if "#" in rest:
        rest, fragment = rest.split("#", 1)
        name = unquote(fragment)
    return scheme.lower(), rest, name


def _host_port_query(rest: str) -> tuple[str, int, dict[str, list[str]]]:
    if "?" in rest:
        hostinfo, query = rest.split("?", 1)
    else:
        hostinfo, query = rest, ""
    if ":" not in hostinfo:
        raise ValueError(f"нет порта в {hostinfo!r}")
    host, port = hostinfo.rsplit(":", 1)
    try:
        port_int = int(port)
    except ValueError as exc:
        raise ValueError(f"некорректный порт {port!r}") from exc
    return host, port_int, parse_qs(query)


def _first(query: dict[str, list[str]], key: str, default: str = "") -> str:
    values = query.get(key)
    return unquote(values[0]) if values else default


def _base_link(
    name: str,
    ptype: str,
    host: str,
    port: int,
    *,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    proxy: dict[str, Any] = {
        "name": name,
        "type": ptype,
        "server": host,
        "port": port,
    }
    if extra:
        proxy.update({k: v for k, v in extra.items() if v not in (None, "", [], {})})
    return proxy


def _add_transport(
    proxy: dict[str, Any], *, tls: bool, network: str, sni: str = ""
) -> dict[str, Any]:
    proxy["tls"] = bool(tls)
    proxy["network"] = network or "tcp"
    if sni:
        proxy["servername"] = sni
    return proxy


def _b64_bytes(text: str) -> bytes:
    padded = text + "=" * (-len(text) % 4)
    try:
        return base64.b64decode(padded, validate=True)
    except binascii.Error:
        return base64.urlsafe_b64decode(padded)


def parse_vmess(line: str) -> dict[str, Any]:
    scheme, rest, name = _split_link(line)
    if scheme != "vmess":
        raise ValueError("not vmess")
    try:
        data = json.loads(_b64_bytes(rest).decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"vmess: не удалось декодировать ({exc})") from exc
    if not isinstance(data, dict):
        raise ValueError("vmess: payload не объект")

    network = (data.get("net") or data.get("network") or "tcp").lower()
    sni = data.get("sni") or data.get("host") or ""
    proxy = _base_link(
        name or f"vmess-{data.get('add')}-{data.get('port')}",
        "vmess",
        str(data.get("add")),
        int(data.get("port")),
        extra={
            "uuid": data.get("id"),
            "alterId": int(data.get("aid") or 0),
            "cipher": data.get("cipher") or "auto",
            "flow": data.get("flow"),
        },
    )
    _add_transport(
        proxy,
        tls=(data.get("tls") or "").lower() in ("tls", "tls1.2", "tls1.3"),
        network=network,
        sni=sni,
    )
    if network == "ws":
        proxy["ws-path"] = data.get("path") or "/"
        if data.get("host"):
            proxy["ws-headers"] = {"Host": data.get("host")}
    elif network == "grpc":
        if data.get("serviceName"):
            proxy["serviceName"] = data.get("serviceName")
    elif network == "httpupgrade":
        if data.get("path"):
            proxy["httpupgrade-path"] = data.get("path")
        if data.get("host"):
            proxy["httpupgrade-headers"] = {"Host": data.get("host")}
    if data.get("fp"):
        proxy["fingerprint"] = data.get("fp")
    if data.get("alpn"):
        proxy["alpn"] = [a for a in str(data.get("alpn")).split(",") if a]
    return proxy


def parse_vless(line: str) -> dict[str, Any]:
    scheme, rest, name = _split_link(line)
    if scheme != "vless":
        raise ValueError("not vless")
    if "@" not in rest:
        raise ValueError("vless: нет uuid@host")
    uuid, hostinfo = rest.rsplit("@", 1)
    host, port, query = _host_port_query(hostinfo)
    security = _first(query, "security", _first(query, "tls", "none")).lower()
    network = _first(query, "type", _first(query, "network", "tcp")).lower()
    sni = _first(query, "sni") or _first(query, "host") or ""
    proxy = _base_link(
        name or f"vless-{host}-{port}",
        "vless",
        host,
        port,
        extra={
            "uuid": unquote(uuid),
            "flow": _first(query, "flow") or None,
        },
    )
    _add_transport(
        proxy,
        tls=security in ("tls", "reality", "tls1.2", "tls1.3"),
        network=network,
        sni=sni,
    )
    if security == "reality":
        proxy["publicKey"] = _first(query, "pbk") or None
        proxy["shortId"] = _first(query, "sid") or None
        proxy["fingerprint"] = _first(query, "fp") or None
        proxy["servername"] = sni
    if network == "ws":
        proxy["ws-path"] = _first(query, "path") or "/"
        host_header = _first(query, "host")
        if host_header:
            proxy["ws-headers"] = {"Host": host_header}
    elif network == "grpc":
        if _first(query, "serviceName"):
            proxy["serviceName"] = _first(query, "serviceName")
    elif network == "httpupgrade":
        proxy["httpupgrade-path"] = _first(query, "path") or "/"
        host_header = _first(query, "host")
        if host_header:
            proxy["httpupgrade-headers"] = {"Host": host_header}
    if _first(query, "fp"):
        proxy["fingerprint"] = _first(query, "fp")
    if _first(query, "alpn"):
        proxy["alpn"] = [a for a in _first(query, "alpn").split(",") if a]
    return proxy


def parse_trojan(line: str) -> dict[str, Any]:
    scheme, rest, name = _split_link(line)
    if scheme != "trojan":
        raise ValueError("not trojan")
    if "@" not in rest:
        raise ValueError("trojan: нет password@host")
    password, hostinfo = rest.rsplit("@", 1)
    host, port, query = _host_port_query(hostinfo)
    network = _first(query, "type", "tcp").lower()
    proxy = _base_link(
        name or f"trojan-{host}-{port}",
        "trojan",
        host,
        port,
        extra={"password": unquote(password)},
    )
    _add_transport(
        proxy,
        tls=_first(query, "security", "tls").lower() in ("tls", "1.2", "1.3"),
        network=network,
        sni=_first(query, "sni") or "",
    )
    if network == "ws":
        proxy["ws-path"] = _first(query, "path") or "/"
        host_header = _first(query, "host")
        if host_header:
            proxy["ws-headers"] = {"Host": host_header}
    elif network == "grpc":
        if _first(query, "serviceName"):
            proxy["serviceName"] = _first(query, "serviceName")
    if _first(query, "insecure") in ("1", "true", "yes"):
        proxy["allow-insecure"] = True
    return proxy


def _plugin_params(query: str) -> dict[str, str]:
    raw = query.replace("&", ";")
    result: dict[str, str] = {}
    for part in raw.split(";"):
        if "=" in part:
            key, value = part.split("=", 1)
            result[key] = unquote(value)
    return result


def parse_ss(line: str) -> dict[str, Any]:
    scheme, rest, name = _split_link(line)
    if scheme != "ss":
        raise ValueError("not ss")
    # SIP002: ss://base64(method:password@host:port)[?plugin=obfs;obfs-host=...]#name
    body = rest
    plugin_query = ""
    if "?" in body:
        body, plugin_query = body.split("?", 1)
    params = _plugin_params(plugin_query)
    plugin = params.get("plugin", "")
    candidate = body
    decoded = _maybe_b64(body)
    if decoded and "@" in decoded:
        candidate = decoded
    if "@" not in candidate:
        raise ValueError("ss: не найден userinfo")
    credentials, hostinfo = candidate.rsplit("@", 1)
    if ":" not in credentials:
        raise ValueError("ss: нет method:password")
    method, password = credentials.split(":", 1)
    host, port, _ = _host_port_query(hostinfo)
    proxy: dict[str, Any] = {
        "name": name or f"ss-{host}-{port}",
        "type": "ss",
        "server": host,
        "port": port,
        "cipher": method,
        "password": password,
        "udp": True,
    }
    if plugin:
        proxy["plugin"] = plugin
        opts = {k: v for k, v in params.items() if k != "plugin"}
        if opts:
            proxy["plugin-opts"] = opts
    return proxy


def parse_hy2(line: str) -> dict[str, Any]:
    scheme, rest, name = _split_link(line)
    if scheme not in ("hy2", "hysteria2"):
        raise ValueError("not hy2")
    if "@" not in rest:
        raise ValueError("hy2: нет password@host")
    password, hostinfo = rest.rsplit("@", 1)
    host, port, query = _host_port_query(hostinfo)
    proxy = _base_link(
        name or f"hy2-{host}-{port}",
        "hysteria2",
        host,
        port,
        extra={
            "password": unquote(password),
            "sni": _first(query, "sni") or None,
            "obfs": _first(query, "obfs") or None,
            "obfs-password": _first(query, "obfs-password") or None,
            "up": _first(query, "up") or None,
            "down": _first(query, "down") or None,
        },
    )
    return proxy


def parse_links(text: str) -> list[dict[str, Any]]:
    proxies: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("!"):
            continue
        if "://" not in line:
            continue
        try:
            if line.startswith(("vmess://", "vless://", "trojan://", "ss://", "hy2://", "hysteria2://")):
                lowered = line.lower()
                if lowered.startswith("vmess://"):
                    proxies.append(parse_vmess(line))
                elif lowered.startswith("vless://"):
                    proxies.append(parse_vless(line))
                elif lowered.startswith("trojan://"):
                    proxies.append(parse_trojan(line))
                elif lowered.startswith("ss://"):
                    proxies.append(parse_ss(line))
                else:
                    proxies.append(parse_hy2(line))
            else:
                LOG.warning("unknown link: %s", line[:60])
        except Exception as exc:  # noqa: BLE001 - один битый узел не должен ронять всё
            LOG.warning("skip link %s: %s", line[:60], exc)
    return proxies


def normalize(text: str) -> tuple[list[dict[str, Any]], list[str]]:
    """Привести подписку к списку узлов mihomo. Учитывает base64 слои."""
    warnings: list[str] = []
    candidates = [text.strip()]
    seen = {candidates[0].lower()}
    for _ in range(3):
        current = candidates[-1]
        if _looks_yaml(current) or _looks_links(current):
            break
        decoded = _maybe_b64(current)
        if decoded is None:
            break
        lowered = decoded.lower()
        if lowered in seen:
            break
        seen.add(lowered)
        candidates.append(decoded)

    last_error: Exception | None = None
    for candidate in candidates:
        if _looks_yaml(candidate):
            try:
                proxies = parse_clash(candidate)
                if proxies:
                    return _dedupe(proxies), warnings
                last_error = SubscriptionError("Clash: нет узлов в поле proxies")
            except Exception as exc:  # noqa: BLE001
                last_error = exc
        if _looks_links(candidate):
            proxies = parse_links(candidate)
            if proxies:
                return _dedupe(proxies), warnings
            last_error = SubscriptionError("ссылки: не распознано ни одной ссылки")

    raise SubscriptionError(
        "не удалось разобрать подписку: это не Clash YAML и не ссылки "
        f"(последняя ошибка: {last_error})"
    )


def _dedupe(proxies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[tuple] = set()
    for proxy in proxies:
        key = _fingerprint(proxy)
        if key in seen:
            continue
        seen.add(key)
        result.append(proxy)
    return result


# ------------------------------------------------------------------------- config


def render_config(proxies: list[dict[str, Any]], cfg: dict[str, Any]) -> str:
    doc: dict[str, Any] = {
        "mixed-port": cfg["mixed_port"],
        "socks-port": cfg["socks_port"],
        "allow-lan": False,
        "mode": "rule",
        "log-level": "info",
        "external-controller": f"127.0.0.1:{cfg['api_port']}",
        "secret": cfg["secret"],
        "unified-delay": True,
        "dns": {
            "enable": True,
            "listen": f"127.0.0.1:{cfg.get('dns_port', 1053)}",
            "nameserver": ["1.1.1.1", "8.8.8.8"],
        },
        "proxies": proxies,
        "proxy-groups": [
            {
                "name": GROUP,
                "type": "url-test",
                "proxies": [str(p["name"]) for p in proxies],
                "url": cfg["test_url"],
                "interval": 120,
                "tolerance": 100,
                "lazy": True,
            }
        ],
        "rules": [f"MATCH,{GROUP}"],
    }
    return yaml.safe_dump(doc, allow_unicode=True, sort_keys=False, width=120)


def _mihomo_test(cfg: dict[str, Any], config_path: Path) -> tuple[bool, str]:
    binary = cfg["mihomo_bin"]
    if not binary or not Path(binary).exists():
        return False, f"не найден mihomo ({binary})"
    try:
        proc = subprocess.run(
            [binary, "-t", "-d", str(cfg["workdir"]), "-f", str(config_path)],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"не удалось запустить mihomo: {exc}"
    output = (proc.stderr or "") + (proc.stdout or "")
    return proc.returncode == 0, output.strip()


# ------------------------------------------------------------------------- daemon


class Daemon:
    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self.lock = threading.RLock()
        self.mihomo_proc: subprocess.Popen | None = None
        self.bot_proc: subprocess.Popen | None = None
        self.fetched_at: str | None = None
        self.last_refresh: str | None = None
        self.last_error: str | None = None
        self.node_count = 0
        self.bot_started_at: float | None = None
        self._next_retry = 0.0
        self._bot_warned = False
        self._session_warned = False
        self.ui_started = False
        self.stop_event = threading.Event()

    # -- mihomo ----------------------------------------------------------------

    def _mihomo_cmd(self) -> list[str]:
        return [
            self.cfg["mihomo_bin"],
            "-d",
            str(self.cfg["workdir"]),
            "-f",
            str(self.cfg["config_path"]),
        ]

    def _start_mihomo(self) -> None:
        if self.mihomo_proc and self.mihomo_proc.poll() is None:
            return
        LOG.info("запускаю mihomo: %s", " ".join(self._mihomo_cmd()))
        self.mihomo_proc = subprocess.Popen(self._mihomo_cmd())

    def _restart_mihomo(self) -> None:
        if self.mihomo_proc and self.mihomo_proc.poll() is None:
            self.mihomo_proc.terminate()
            try:
                self.mihomo_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.mihomo_proc.kill()
                self.mihomo_proc.wait(timeout=5)
        self._start_mihomo()
        time.sleep(1.5)
        if self.mihomo_proc and self.mihomo_proc.poll() is not None:
            raise SubscriptionError("mihomo завершился сразу после запуска (посмотри лог)")

    # -- bot -------------------------------------------------------------------

    def _start_bot(self) -> None:
        if self.bot_proc and self.bot_proc.poll() is None:
            return
        if (
            not os.environ.get("API_ID")
            or os.environ.get("API_ID") == "0"
            or not os.environ.get("API_HASH")
        ):
            if not self._bot_warned:
                LOG.error("API_ID/API_HASH не заданы — бот не запущен")
                self._bot_warned = True
            return
        session = Path(self.cfg["session"])
        if not session.exists():
            if not self._session_warned:
                LOG.error(
                    "нет сессии %s — войдите где-то ещё и перенесите hotaru.session",
                    session,
                )
                self._session_warned = True
            return
        env = os.environ.copy()
        env.setdefault("HEARTBEAT_FILE", str(self.cfg["heartbeat"]))
        env.setdefault("SOCKS_PORT", str(self.cfg["socks_port"]))
        env.setdefault("CONTROL_PORT", str(self.cfg["control_port"]))
        env["SESSION"] = str(self.cfg["session"])
        LOG.info("запускаю hotaru bot")
        self.bot_proc = subprocess.Popen(
            [self.cfg["python"], str(self.cfg["bot_script"]), "run"],
            cwd=str(self.cfg["workdir"]),
            env=env,
        )
        self.bot_started_at = time.time()

    # -- subscription ----------------------------------------------------------

    def refresh(self) -> dict[str, Any]:
        with self.lock:
            started = time.time()
            try:
                text = fetch(self.cfg["subscription_url"])
                proxies, warnings = normalize(text)
                if not proxies:
                    raise SubscriptionError("в подписке нет рабочих узлов")
                document = render_config(proxies, self.cfg)
                tmp = self.cfg["config_path"].with_suffix(".yaml.tmp")
                tmp.write_text(document, encoding="utf-8")
                ok, output = _mihomo_test(self.cfg, tmp)
                if not ok:
                    tmp.unlink(missing_ok=True)
                    raise SubscriptionError(f"mihomo не принял конфиг:\n{output[:2000]}")
                os.replace(tmp, self.cfg["config_path"])
                self._restart_mihomo()
                self.fetched_at = now_iso()
                self.last_refresh = now_iso()
                self.node_count = len(proxies)
                self.last_error = None
                if warnings:
                    LOG.warning("предупреждения: %s", "; ".join(warnings))
                LOG.info("подписка обновлена: узлов %d", len(proxies))
                return {
                    "ok": True,
                    "nodes": len(proxies),
                    "fetched_at": self.fetched_at,
                    "elapsed_s": round(time.time() - started, 1),
                    "warnings": warnings,
                }
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc)
                LOG.exception("обновление подписки не удалось")
                return {"ok": False, "error": str(exc), "elapsed_s": round(time.time() - started, 1)}

    # -- status -----------------------------------------------------------------

    def _current_node(self) -> str | None:
        if not self.mihomo_proc or self.mihomo_proc.poll() is not None:
            return None
        url = f"http://127.0.0.1:{self.cfg['api_port']}/proxies/{GROUP}"
        request = Request(url, headers={"Authorization": f"Bearer {self.cfg['secret']}"})
        try:
            with urlopen(request, timeout=3) as response:  # noqa: S310
                return json.loads(response.read()).get("now")
        except Exception:  # noqa: BLE001 - API не обязан быть доступен
            return None

    def _heartbeat(self) -> tuple[dict[str, Any] | None, float | None]:
        try:
            data = json.loads(self.cfg["heartbeat"].read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None, None
        ts = data.get("ts")
        return data if isinstance(data, dict) else None, (time.time() - float(ts) if ts else None)

    def status(self) -> dict[str, Any]:
        heartbeat, age = self._heartbeat()
        bot_running = bool(self.bot_proc and self.bot_proc.poll() is None)
        bot_online = bool(
            bot_running
            and heartbeat
            and self.bot_proc
            and heartbeat.get("pid") == self.bot_proc.pid
            and age is not None
            and age < 90
        )
        mihomo_running = bool(self.mihomo_proc and self.mihomo_proc.poll() is None)
        return {
            "service": "hotaru-subctl",
            "version": __version__,
            "updated_at": now_iso(),
            "subscription": {
                "host": urlparse(self.cfg["subscription_url"]).netloc,
                "fetched_at": self.fetched_at,
                "nodes": self.node_count,
                "last_error": self.last_error,
            },
            "vpn": {
                "running": mihomo_running,
                "current": self._current_node(),
                "socks_port": self.cfg["socks_port"],
            },
            "bot": {
                "running": bot_running,
                "online": bot_online,
                "pid": self.bot_proc.pid if bot_running else None,
                "uptime_s": int(time.time() - self.bot_started_at)
                if bot_running and self.bot_started_at
                else None,
                "heartbeat_age_s": int(age) if age is not None else None,
            },
            "last_refresh": self.last_refresh,
        }

    def test_current(self) -> dict[str, Any]:
        if not self.mihomo_proc or self.mihomo_proc.poll() is not None:
            return {"ok": False, "error": "mihomo не запущен"}
        url = (
            f"http://127.0.0.1:{self.cfg['api_port']}/proxies/{GROUP}/delay"
            f"?url={quote(self.cfg['test_url'], safe='')}&timeout=3000"
        )
        request = Request(url, headers={"Authorization": f"Bearer {self.cfg['secret']}"})
        try:
            with urlopen(request, timeout=10) as response:  # noqa: S310
                data = json.loads(response.read())
            return {"ok": True, "delay_ms": data.get("delay"), "url": data.get("url")}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    # -- lifecycle ---------------------------------------------------------------

    def startup(self) -> None:
        self.cfg["workdir"].mkdir(parents=True, exist_ok=True)
        for attempt in range(1, 4):
            result = self.refresh()
            if result.get("ok"):
                break
            LOG.error("первичное обновление не удалось (попытка %s/3): %s", attempt, result.get("error"))
            if attempt < 3:
                time.sleep(5)
        if self.mihomo_proc and self.mihomo_proc.poll() is None:
            self._start_bot()
            self.ensure_ui()

    def run_loop(self) -> None:
        next_refresh = time.time() + max(300, self.cfg["refresh_hours"] * 3600)
        while not self.stop_event.is_set():
            try:
                if self.mihomo_proc is None or self.mihomo_proc.poll() is not None:
                    if self.cfg["config_path"].exists():
                        LOG.warning("mihomo не запущен, перезапускаю")
                        self._start_mihomo()
                    elif time.time() >= self._next_retry:
                        LOG.warning("нет рабочего конфига, повторяю обновление")
                        self.refresh()
                        self._next_retry = time.time() + 120
                if self.bot_proc is None or self.bot_proc.poll() is not None:
                    if self.mihomo_proc and self.mihomo_proc.poll() is None:
                        LOG.warning("bot не запущен/упал, перезапускаю")
                        self._start_bot()
                self.ensure_ui()
                if time.time() >= next_refresh:
                    self.refresh()
                    next_refresh = time.time() + max(300, self.cfg["refresh_hours"] * 3600)
            except Exception:  # noqa: BLE001 - цикл не должен умирать
                LOG.exception("ошибка в цикле")
            self.stop_event.wait(15)

    def ensure_ui(self) -> None:
        if self.ui_started:
            return
        if not (self.mihomo_proc and self.mihomo_proc.poll() is None):
            return
        if (
            not os.environ.get("API_ID")
            or os.environ.get("API_ID") == "0"
            or not os.environ.get("API_HASH")
        ):
            return
        try:
            import weblogin
        except ImportError:
            LOG.warning("web UI недоступен: не установлены flask/qrcode")
            self.ui_started = True
            return
        ok = weblogin.start_webui(
            ui_port=self.cfg["ui_port"],
            session_path=str(self.cfg["session"]),
            api_id=os.environ["API_ID"],
            api_hash=os.environ["API_HASH"],
            socks_port=self.cfg["socks_port"],
            direct=os.environ.get("HOTARI_DIRECT", "0").strip().lower()
            in ("1", "true", "yes"),
            control_port=self.cfg["control_port"],
            token=os.environ.get("CONTROL_TOKEN", ""),
        )
        self.ui_started = True
        if ok:
            LOG.info(
                "web UI: http://<HA-IP>:%s/?token=<CONTROL_TOKEN>",
                self.cfg["ui_port"],
            )
        else:
            LOG.warning("web UI не запустился")

    def shutdown(self) -> None:
        for proc in (self.bot_proc, self.mihomo_proc):
            if proc and proc.poll() is None:
                proc.terminate()
        for proc in (self.bot_proc, self.mihomo_proc):
            if proc:
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()


# -------------------------------------------------------------------------- HTTP


def _make_handler(daemon: Daemon):
    cfg = daemon.cfg

    class Handler(BaseHTTPRequestHandler):
        server_version = f"hotaru-subctl/{__version__}"

        def _send(self, code: int, payload: Any, ctype: str = "application/json; charset=utf-8") -> None:
            body = payload.encode() if isinstance(payload, str) else json.dumps(
                payload, ensure_ascii=False
            ).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _token_ok(self) -> bool:
            expected = cfg["control_token"]
            if not expected:
                return False
            supplied = ""
            auth = self.headers.get("Authorization", "")
            if auth.lower().startswith("bearer "):
                supplied = auth[7:]
            if not supplied:
                supplied = parse_qs(urlparse(self.path).query).get("token", [""])[0]
            return hmac.compare_digest(supplied, expected)

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path == "/status":
                self._send(200, daemon.status())
            elif path == "/healthz":
                self._send(200, "ok", "text/plain; charset=utf-8")
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if not self._token_ok():
                self._send(401, {"error": "unauthorized"})
                return
            if path == "/refresh":
                self._send(200, daemon.refresh())
            elif path == "/test":
                self._send(200, daemon.test_current())
            else:
                self._send(404, {"error": "not found"})

        def log_message(self, fmt: str, *args: Any) -> None:
            LOG.info("%s - %s", self.address_string(), fmt % args)

    return Handler


def _port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    import socket

    with socket.socket() as sock:
        sock.settimeout(timeout)
        return sock.connect_ex((host, port)) == 0


def login(cfg: dict[str, Any]) -> int:
    """Поднять mihomo (если ещё не поднят) и прогнать интерактивный вход Telethon."""
    daemon = Daemon(cfg)
    cfg["workdir"].mkdir(parents=True, exist_ok=True)
    own_proxy = not _port_open("127.0.0.1", cfg["socks_port"])
    if own_proxy:
        result = daemon.refresh()
        if not result.get("ok"):
            print("Не удалось поднять VPN:\n" + str(result.get("error")), file=sys.stderr)
            return 1
    print("VPN поднят, выполняю вход в Telegram (телефон/код/2FA)...")
    env = os.environ.copy()
    env["SESSION"] = str(cfg["session"])
    env.setdefault("SOCKS_PORT", str(cfg["socks_port"]))
    env.setdefault("HEARTBEAT_FILE", str(cfg["heartbeat"]))
    try:
        proc = subprocess.run(
            [cfg["python"], str(cfg["bot_script"]), "login"],
            cwd=str(cfg["workdir"]),
            env=env,
        )
        if proc.returncode != 0:
            print("Вход не завершился успешно", file=sys.stderr)
            return proc.returncode or 1
        print("Сессия готова. Запусти сервис: systemctl start hotaru")
        return 0
    finally:
        if own_proxy:
            daemon.shutdown()


# -------------------------------------------------------------------------- CLI


def check(cfg: dict[str, Any], as_json: bool) -> int:
    try:
        text = fetch(cfg["subscription_url"])
        proxies, warnings = normalize(text)
        document = render_config(proxies, cfg)
        cfg["workdir"].mkdir(parents=True, exist_ok=True)
        target = cfg["workdir"] / "mihomo.check.yaml"
        target.write_text(document, encoding="utf-8")
        ok, output = _mihomo_test(cfg, target)
        result = {
            "ok": ok,
            "nodes": len(proxies),
            "mihomo_config": str(target),
            "warnings": warnings,
            "mihomo_test": "ok" if ok else output[:2000],
        }
        if as_json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(f"узлов: {len(proxies)}")
            if warnings:
                print(f"предупреждения: {'; '.join(warnings)}")
            print(f"конфиг: {target}")
            print("mihomo test: " + ("ok" if ok else output[:2000]))
        return 0 if ok else 1
    except Exception as exc:  # noqa: BLE001
        print(f"ОШИБКА: {exc}", file=sys.stderr)
        return 1


def run_daemon(cfg: dict[str, Any]) -> int:
    if not cfg["control_token"]:
        LOG.warning("CONTROL_TOKEN не задан: POST /refresh и /test будут отклоняться")
    daemon = Daemon(cfg)
    server = ThreadingHTTPServer((cfg["control_host"], cfg["control_port"]), _make_handler(daemon))

    def stop(_signum, _frame):
        LOG.info("останавливаюсь")
        daemon.stop_event.set()
        server.shutdown()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    LOG.info("status/http на http://%s:%s/status", cfg["control_host"], cfg["control_port"])

    daemon.startup()
    daemon.run_loop()
    daemon.shutdown()
    server.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Подписка VPN + hotaru userbot")
    parser.add_argument(
        "action",
        choices=["daemon", "check", "login"],
        nargs="?",
        default="daemon",
    )
    parser.add_argument("--env", help="файл KEY=VALUE с настройками")
    parser.add_argument("--json", action="store_true", help="JSON в выводе check")
    args = parser.parse_args(argv)

    level_name = os.environ.get("LOG_LEVEL", "INFO").strip().upper()
    logging.basicConfig(
        level=getattr(logging, level_name, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if args.env:
        load_env_file(args.env)
    try:
        cfg = load_config()
    except SubscriptionError as exc:
        print(f"ОШИБКА: {exc}", file=sys.stderr)
        return 2

    if args.action == "login":
        return login(cfg)
    if args.action == "check":
        return check(cfg, args.json)
    return run_daemon(cfg)


if __name__ == "__main__":
    raise SystemExit(main())