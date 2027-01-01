# hotaru + VPN-подписка: аддон для Home Assistant

Аддон для Home Assistant OS: поднимает mihomo (выбор рабочего узла из подписки)
и Telegram userbot `hotaru` (Telethon) через локальный SOCKS5, отдаёт статус и
может обновлять подписку. Home Assistant только смотрит на статус/кнопку.

Это прокси только для бота, а не для всей домашней сети.

## Структура репозитория

```text
repository.yaml                 # метаданные репозитория
hotaru/
  config.yaml                   # опции/схема аддона
  Dockerfile                    # base HA + Python + зависимости
  run.sh                        # entrypoint: подготовка mihomo, запуск subctl.py
  subctl.py                     # подписка → mihomo, запуск/статус/HTTP
  hotaru.py                     # Telethon userbot (login/run)
  weblogin.py                   # веб-вход по QR/2FA (Flask)
  requirements.txt
  test_subctl.py                # 12 тестов
  README.md                     # опции, логи, ограничения
config.example.env              # пример для обычного Linux (не аддон)
hotaru.service                  # systemd-юнит для обычного Linux (не аддон)
```

## 1. Проверьте доступность репозитория

Для стандартной установки аддона Home Assistant репозиторий должен быть
публичным. Убедитесь, что GitHub показывает его как Public.

Картинка/иконка не обязательны.

## 2. Добавьте репозиторий в HA

Настройки → Apps (в старых версиях — Add-ons) → Add-on Store → ⋮ →
Repositories → вставьте URL репозитория, например
`https://github.com/ser1x/hotaru` → Add → обновите список аддонов.

Дальше: Install у приложения **hotaru VPN + userbot**. Первая сборка образа
может занять время (HA собирает Docker-образ).

Если аддон не виден: проверьте, что репозиторий публичный, `repository.yaml`
в корне, `hotaru/config.yaml` существует и валиден; посмотрите логи
Supervisor/предпредупреждения при добавлении репозитория.

## 3. Вход в Telegram через веб-окно QR

Аддон сам поднимает страницу входа: `http://<IP-HA>:8080/?token=<CONTROL_TOKEN>`
(порт 8080, токен — опция `control_token`). На странице QR; в Telegram:
**Настройки → Устройства → Сканировать QR-код**, при 2FA — пароль. После
входа сессия пишется в `/data/hotaru.session`, и аддон сам запускает бота.
Внешний компьютер/перенос сессии не нужен. Если 8080 занят — поменяй
`ui_port`. Подробности — в `hotaru/README.md`.

## 4. Настройте и запустите аддон

В конфигурации аддона:

- `subscription_url` — ваша ссылка на подписку;
- `api_id`, `api_hash` — с my.telegram.org (API development tools);
- `allowed_user_ids` — ваш Telegram id (можно узнать у @userinfobot), через
  запятую если несколько; пусто = бот не отвечает никому;
- `session_file` — по умолчанию `/data/hotaru.session`;
- `ui_port` — порт веб-входа (по умолчанию 8080);
- `control_token` — сгенерируйте, например: `openssl rand -hex 32` (он же
  токен для веб-входа в URL);
- `refresh_hours`, `test_url`, порты — по умолчанию обычно хватает.

Save → Start. В логах должно быть что-то вроде обновления подписки, запуска
mihomo и бота. Проверка: `http://<IP-HA>:8081/status` (без токена) — там
`vpn.running`, `vpn.current`, `bot.online`, `subscription.last_error`.

Если бот не запущен, в логах будет причина: вход не завершён/нет сессии,
не заданы API_ID/HASH или mihomo не принял конфиг (экзотический узел
подписки).

## 5. Датчики/кнопка в Home Assistant

HA должна достать `http://<IP-HA>:8081/status` (аддон на host network).
Если 8081 занят — поменяйте `control_port` и аддон, и примеры.

```yaml
rest_sensor:
  - platform: rest
    name: "hotaru VPN"
    resource: "http://192.168.1.50:8081/status"
    value_template: "{{ value_json.vpn.running | ternary('up','down') }}"
    scan_interval: 30

  - platform: rest
    name: "hotaru bot"
    resource: "http://192.168.1.50:8081/status"
    value_template: "{{ value_json.bot.online | ternary('online','offline') }}"
    scan_interval: 30

rest_command:
  hotaru_refresh:
    url: "http://192.168.1.50:8081/refresh"
    method: POST
    headers:
      Authorization: "Bearer ВАШ_TOKEN"
```

Если ваша версия HA не принимает `headers` в `rest_command`, используйте
`http://192.168.1.50:8081/refresh?token=ВАШ_TOKEN`.

Кнопка:

```yaml
type: button
name: Обновить подписку
icon: mdi:refresh
tap_action:
  action: call-service
  service: rest_command.hotaru_refresh
```

`/status` отдаёт ещё `vpn.current`, `bot.heartbeat_age_s`, `last_refresh`,
`subscription.last_error` — можно делать автоматизации.

## Обновления

1. Поменяйте `version` в `hotaru/config.yaml` (и код/комментарии при нужде).
2. Запушьте на GitHub.
3. В HA обновите список репозитория/аддон и установите новую версию.
   HA собирает образ заново; старый образ/сессия в `/data` сохраняются.

## Безопасность

- Репозиторий должен быть публичным; в него не попадают `hotaru.session`,
  `api_hash`, `control_token` (добавьте их в `.gitignore`, если будете
  вести свой copy).
- Опции аддона хранятся в HA; не показывайте скриншоты с токеном/hash.
- `control_token` защищает `POST /refresh` и `/test`; `/status` без токена,
  но там только статус/имя узла. Веб-вход требует тот же токен в URL
  (`?token=...`), поэтому ссылку не публикуй.
- Не публикуй порты 8080/8081 в интернет; для удалённого доступа используй
  VPN/SSH-туннель.

## Обычный Linux/VPS (если HA OS не обязателен)

Код в `hotaru/` тоже работает вне аддона (systemd): скопируйте `subctl.py` и
`hotaru.py` в `/opt/hotaru`, поставьте mihomo/venv, используйте
`config.example.env` и `hotaru.service`, затем `subctl.py login` и
`systemctl enable --now hotaru`. Тогда сессию можно создать прямо на этом
хосте. Для HA OS это не нужно — аддон выше.

## Что проверено и что нет

Проверено: 12 тестов (форматы подписки, base64-слои, дубли, рендер конфига,
HTTP `/status`/401/refresh, опции аддона, включая `ui_port`) и компиляция
Python. Веб-страница/401/JSON статуса проверены на Flask; QR-логин с Telegram
— нет (нет Telethon/сети в этой среде). Не проверено: Docker-сборка и
установка в твой HA. После установки открой веб-вход и посмотри логи/`/status`;
если mihomo отказывает конфиг, в ошибке будет конкретный узел/поле.

## Ограничения

- Архитектуры: `amd64`, `aarch64` (старые 32-битные не поддерживаются).
- mihomo скачивается при первом запуске из GitHub; при недоступности —
  перезапуск/ошибка в логах.
- Вход в Telegram — веб-окном QR/2FA (п. 3); для обычного Linux — `subctl.py login`.
- Парсер закрывает типичные форматы; экзотические узлы могут не пройти тест
  mihomo — тогда уберите/поправьте узел.
- Userbot-аккаунт может быть ограничен Telegram за спам/массовые сообщения.