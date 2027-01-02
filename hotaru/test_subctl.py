#!/usr/bin/env python3
"""Тесты парсера и рендера подписки. Запуск: python3 test_subctl.py"""

from __future__ import annotations

import base64
import json
import pathlib
import sys
import tempfile

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import subctl  # noqa: E402

CLASH = """proxies:
  - name: "ss-1"
    type: ss
    server: 198.51.100.10
    port: 8388
    cipher: aes-256-gcm
    password: "secret"
  - name: "vmess-1"
    type: vmess
    server: example.com
    port: 443
    uuid: 11111111-2222-3333-4444-555555555555
    alterId: 0
    cipher: auto
    tls: true
    servername: example.com
    network: ws
    ws-path: "/ws"
"""


def cfg() -> dict:
    return {
        "mixed_port": 7890,
        "socks_port": 7891,
        "api_port": 9090,
        "secret": "***",
        "test_url": "https://telegram.org",
    }


def b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


def test_clash_and_base64_layers() -> None:
    proxies, warnings = subctl.normalize(CLASH)
    assert len(proxies) == 2, proxies
    assert {p["name"] for p in proxies} == {"ss-1", "vmess-1"}
    assert warnings == []

    assert len(subctl.normalize(b64(CLASH))[0]) == 2
    assert len(subctl.normalize(b64(b64(CLASH)))[0]) == 2
    assert len(subctl.normalize("---\n" + CLASH)[0]) == 2


def test_vless_ws() -> None:
    line = (
        "vless://11111111-2222-3333-4444-555555555555@198.51.100.40:443"
        "?security=tls&type=ws&sni=example.com&path=/ws&host=cdn.example.com#VLESS-WS"
    )
    proxies, _ = subctl.normalize(line)
    assert len(proxies) == 1
    proxy = proxies[0]
    assert proxy["type"] == "vless"
    assert proxy["uuid"] == "11111111-2222-3333-4444-555555555555"
    assert proxy["server"] == "198.51.100.40"
    assert proxy["port"] == 443
    assert proxy["tls"] is True
    assert proxy["network"] == "ws"
    assert proxy["ws-path"] == "/ws"
    assert proxy["ws-headers"] == {"Host": "cdn.example.com"}
    assert proxy["servername"] == "example.com"


def test_vmess_link() -> None:
    payload = json.dumps(
        {
            "v": "2",
            "add": "198.51.100.30",
            "port": "443",
            "id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            "aid": "0",
            "proto": "tls",
            "net": "ws",
            "host": "cdn.example.com",
            "path": "/vmess",
            "tls": "tls",
            "sni": "cdn.example.com",
        },
        separators=(",", ":"),
    )
    proxies, _ = subctl.normalize("vmess://" + b64(payload) + "#VMESS-WS")
    assert len(proxies) == 1
    proxy = proxies[0]
    assert proxy["type"] == "vmess"
    assert proxy["uuid"] == "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    assert proxy["alterId"] == 0
    assert proxy["network"] == "ws"
    assert proxy["ws-path"] == "/vmess"
    assert proxy["ws-headers"] == {"Host": "cdn.example.com"}


def test_ss_with_plugin() -> None:
    credentials = b64("aes-256-gcm:secret@198.51.100.20:443")
    proxies, _ = subctl.normalize(
        f"ss://{credentials}?plugin=obfs;obfs-host=www.example.com#SS-1"
    )
    assert len(proxies) == 1
    proxy = proxies[0]
    assert proxy["type"] == "ss"
    assert proxy["cipher"] == "aes-256-gcm"
    assert proxy["password"] == "secret"
    assert proxy["plugin"] == "obfs"
    assert proxy["plugin-opts"] == {"obfs-host": "www.example.com"}


def test_trojan() -> None:
    line = (
        "trojan://pa%2Fss%3Awrd@198.51.100.50:443"
        "?security=tls&type=ws&sni=example.com&path=/t&host=cdn.example.com#TR"
    )
    proxies, _ = subctl.normalize(line)
    assert len(proxies) == 1
    proxy = proxies[0]
    assert proxy["type"] == "trojan"
    assert proxy["password"] == "pa/ss:wrd"
    assert proxy["network"] == "ws"
    assert proxy["ws-path"] == "/t"


def test_dedupe() -> None:
    doubled = CLASH + CLASH.split("\n", 1)[1]
    proxies, _ = subctl.normalize(doubled)
    assert len(proxies) == 2, len(proxies)


def test_invalid_subscription() -> None:
    try:
        subctl.normalize("это точно не подписка")
    except subctl.SubscriptionError:
        return
    raise AssertionError("ожидалась SubscriptionError")


def test_subscription_url_quotes() -> None:
    assert (
        subctl._normalize_subscription_url('"https://example.com/sub"')
        == "https://example.com/sub"
    )
    assert (
        subctl._normalize_subscription_url("'https://example.com/sub")
        == "https://example.com/sub"
    )

    try:
        subctl._normalize_subscription_url('"https://')
    except subctl.SubscriptionError as err:
        assert "без кавычек" in str(err)
    else:
        raise AssertionError("ожидалась ошибка для неполного URL")


def test_render_config() -> None:
    proxies, _ = subctl.normalize(CLASH)
    document = yaml.safe_load(subctl.render_config(proxies, cfg()))
    group = document["proxy-groups"][0]
    assert group["name"] == "HOTARU"
    assert group["type"] == "url-test"
    assert set(group["proxies"]) == {"ss-1", "vmess-1"}
    assert document["rules"] == ["MATCH,HOTARU"]
    assert len(document["proxies"]) == 2


def test_fetch_file_uri() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "sub.txt"
        path.write_text(CLASH, encoding="utf-8")
        assert subctl.fetch(path.as_uri()).strip().startswith("proxies:")


def test_http_status() -> None:
    import json
    import threading
    from http.server import ThreadingHTTPServer
    from urllib.request import Request, urlopen

    with tempfile.TemporaryDirectory() as tmp:
        cfg = {
            "subscription_url": "file:///nonexistent/subscription",
            "workdir": pathlib.Path(tmp),
            "config_path": pathlib.Path(tmp) / "mihomo.yaml",
            "heartbeat": pathlib.Path(tmp) / "heartbeat.json",
            "session": pathlib.Path(tmp) / "session",
            "socks_port": 7891,
            "api_port": 9090,
            "secret": "test-secret",
            "control_token": "tok",
            "test_url": "https://telegram.org",
        }
        daemon = subctl.Daemon(cfg)
        subctl.LOG.disabled = True
        server = ThreadingHTTPServer(("127.0.0.1", 0), subctl._make_handler(daemon))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.server_address[1]
        try:
            with urlopen(f"http://127.0.0.1:{port}/status", timeout=5) as response:
                status = json.loads(response.read())
            assert status["vpn"]["running"] is False
            assert status["bot"]["online"] is False

            no_token = Request(f"http://127.0.0.1:{port}/refresh", method="POST")
            try:
                urlopen(no_token, timeout=5)
            except Exception as exc:  # noqa: BLE001
                assert getattr(exc, "code", None) == 401
            else:
                raise AssertionError("ожидали 401 без токена")

            request = Request(f"http://127.0.0.1:{port}/refresh?token=tok", method="POST")
            with urlopen(request, timeout=10) as response:
                result = json.loads(response.read())
            assert result["ok"] is False
            assert "error" in result
        finally:
            subctl.LOG.disabled = False
            server.shutdown()


def test_refresh_writes_config() -> None:
    class DummyProc:
        def poll(self) -> int | None:
            return None

        def terminate(self) -> None:
            pass

        def wait(self, timeout=None) -> int:
            return 0

    old_fetch = subctl.fetch
    old_test = subctl._mihomo_test
    old_start = subctl.Daemon._start_mihomo
    old_restart = subctl.Daemon._restart_mihomo
    subctl.fetch = lambda url, timeout=25: CLASH
    subctl._mihomo_test = lambda cfg, path: (True, "ok")
    subctl.Daemon._start_mihomo = lambda self: setattr(self, "mihomo_proc", DummyProc())

    def fake_restart(self):
        self._start_mihomo()

    subctl.Daemon._restart_mihomo = fake_restart
    try:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {
                "subscription_url": "ignored",
                "mihomo_bin": "ignored",
                "workdir": pathlib.Path(tmp),
                "config_path": pathlib.Path(tmp) / "mihomo.yaml",
                "heartbeat": pathlib.Path(tmp) / "heartbeat.json",
                "session": pathlib.Path(tmp) / "session",
                "mixed_port": 7890,
                "socks_port": 7891,
                "api_port": 9090,
                "secret": "test-secret",
                "refresh_hours": 6,
                "test_url": "https://telegram.org",
            }
            daemon = subctl.Daemon(cfg)
            result = daemon.refresh()
            assert result["ok"] is True, result
            assert result["nodes"] == 2
            assert daemon.node_count == 2
            assert daemon.last_error is None
            assert daemon.status()["vpn"]["running"] is True
            document = (pathlib.Path(tmp) / "mihomo.yaml").read_text()
            assert "name: HOTARU" in document
            assert "ss-1" in document and "vmess-1" in document
    finally:
        subctl.fetch = old_fetch
        subctl._mihomo_test = old_test
        subctl.Daemon._start_mihomo = old_start
        subctl.Daemon._restart_mihomo = old_restart


def test_addon_options() -> None:
    import os

    keys = [
        "SUBSCRIPTION_URL",
        "API_ID",
        "API_HASH",
        "ALLOWED_USER_IDS",
        "SESSION",
        "CONTROL_TOKEN",
        "REFRESH_HOURS",
        "TEST_URL",
        "SOCKS_PORT",
        "MIXED_PORT",
        "API_PORT",
        "DNS_PORT",
        "CONTROL_PORT",
        "UI_PORT",
        "LOG_LEVEL",
    ]
    saved = {key: os.environ.get(key) for key in keys}
    try:
        for key in keys:
            os.environ.pop(key, None)
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "options.json"
            path.write_text(
                json.dumps(
                    {
                        "subscription_url": "https://example.com/sub",
                        "api_id": 12345,
                        "api_hash": "hash",
                        "allowed_user_ids": [111, 222],
                        "session_file": "/share/hotaru/hotaru.session",
                        "control_token": "tok",
                        "refresh_hours": 3,
                        "test_url": "https://example.com/health",
                        "socks_port": 7891,
                        "mixed_port": 7890,
                        "api_port": 9090,
                        "dns_port": 1053,
                        "control_port": 8081,
                        "ui_port": 8080,
                        "log_level": "DEBUG",
                    }
                ),
                encoding="utf-8",
            )
            subctl._load_addon_options(path)
            assert os.environ["SUBSCRIPTION_URL"] == "https://example.com/sub"
            assert os.environ["API_ID"] == "12345"
            assert os.environ["ALLOWED_USER_IDS"] == "111,222"
            assert os.environ["SESSION"] == "/share/hotaru/hotaru.session"
            assert os.environ["REFRESH_HOURS"] == "3"
            assert os.environ["UI_PORT"] == "8080"
            assert os.environ["LOG_LEVEL"] == "DEBUG"
    finally:
        for key in keys:
            if saved[key] is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = saved[key]


def main() -> int:
    tests = [
        value
        for name, value in sorted(globals().items())
        if name.startswith("test_") and callable(value)
    ]
    for test in tests:
        test()
        print(f"ok  {test.__name__}")
    print(f"\nвсего тестов: {len(tests)}, все прошли")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())