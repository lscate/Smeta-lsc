# Развёртывание v2 и Telegram Mini App

## Временный хост с 2026-10-03

Пока основной `c.nio.design` недоступен, v2 работает на `root@176.12.69.131`.
DNS `c.nio.design` направлен туда; отдельный сертификат Let's Encrypt выпущен для
этого домена. На том же сервере работают «Говори» (`/opt/govori`) и swim
(`/opt/swim`); их конфигурация при переносе Catering не менялась.

- Код и собранный Mini App: `/opt/ai-catering`, системный пользователь `catering`.
- База и состояние бота: `/opt/ai-catering/runtime/v2.sqlite3` и
  `/opt/ai-catering/runtime/v2_bot_state.sqlite3`; `.env` в корне проекта,
  права файлов `0600`. База скопирована 2026-10-03 из локального
  `runtime/v2.sqlite3` через SQLite backup вместе с содержимым WAL: 1100
  позиций каталога, 9 пресетов, 66 сохранённых смет на момент переноса.
  Основной сервер в момент переноса не отвечал по SSH.
- На временном хосте нет pm2: `catering-v2-api.service` и
  `catering-v2-bot.service` работают через systemd, API на `127.0.0.1:8900`.
  Для диагностики: `systemctl status catering-v2-api catering-v2-bot`,
  `journalctl -u catering-v2-api -u catering-v2-bot -n 100`.
- Nginx: `/etc/nginx/sites-available/ai-catering`, отдельный виртуальный хост;
  HTTPS выдаёт Mini App и проксирует `/api/`. Соседние виртуальные хосты
  не изменены. `wkhtmltopdf`, `poppler-utils` и шрифты DejaVu установлены.
- `catering-v2-backup.timer` ежедневно в 03:15 UTC создаёт согласованные
  снимки обеих SQLite-баз в `/opt/ai-catering/backups/` с SHA-256. Первый
  снимок проверен 2026-10-03. Файлы автоматически не удаляются.
- Сохраняется прежний временный режим доступа: `V2_AUTH_REQUIRED=false`,
  пустой `V2_ALLOWED_TG_IDS`. После устранения проблем с доступом восстановить
  список ID по разделу «Доступ» ниже.

**Возврат на основной сервер:** сначала остановить запись на временном хосте
(`systemctl stop catering-v2-bot catering-v2-api`), снять согласованные SQLite
backup-снимки обеих баз из `runtime/` командой
`cd /opt/ai-catering && sudo -u catering .venv/bin/python deploy/temporary_backup.py`,
проверить `PRAGMA integrity_check` и SHA-256.
На основном сервере сохранить копии его прежних баз, перенести финальные снимки,
обновить код и запустить pm2 по штатной инструкции ниже. Проверить каталог,
пресеты, сметы, Mini App и Telegram, затем вернуть DNS. Временные службы и
файлы удалять только после подтверждения, что клиенты перешли на основной
сервер и данные синхронизированы; до того временный хост остаётся источником
новых правок.

Штатный сервер — собственный VPS разработчика, домен `c.nio.design`.
На штатном сервере процессы — **pm2** (решение 2026-09-24), не systemd и не Docker. Разворачивается только v2:
API, веб-интерфейс как Mini App и бот v2. Бот v1 остаётся, где был.

## Схема

```
Telegram ── бот v2 (pm2: catering-v2-bot) ──HTTP + X-Service-Token──┐
Telegram Mini App ──HTTPS── nginx c.nio.design ── /api/* ──► uvicorn 127.0.0.1:8900 (pm2: catering-v2-api)
                                              └─ /*     ──► v2/web/dist (собранный Vue)
```

## Доступ

- **Временно с 2026-09-26 доступ открыт всем:** серверный `.env` содержит
  `V2_AUTH_REQUIRED=false` и пустой `V2_ALLOWED_TG_IDS`. Бот принимает всех пользователей,
  а сайт/API доступны без Telegram ID. После починки вернуть `V2_AUTH_REQUIRED=true` и
  заполнить `V2_ALLOWED_TG_IDS` списком разрешённых Telegram ID, затем перезапустить оба
  процесса через `pm2 restart catering-v2-api catering-v2-bot --update-env`.
- API закрыт при `V2_AUTH_REQUIRED=true`, кроме `/api/health` (`v2/api/auth.py`).
- Mini App присылает `X-Telegram-Init-Data`. Подпись проверяется токеном бота
  (`V2_BOT_TOKEN`), пользователь должен быть в `V2_ALLOWED_TG_IDS`, срок действия подписи
  `V2_INIT_DATA_MAX_AGE` (по умолчанию 7 дней).
- Бот ходит в API с `X-Service-Token` = `V2_SERVICE_TOKEN`: за nginx все запросы идут с
  127.0.0.1, поэтому адрес ничего не доказывает.
- Бот отвечает только пользователям из `V2_ALLOWED_TG_IDS`, остальным пишет их ID,
  чтобы его можно было добавить в список.
- Открыть в обычном браузере без Telegram нельзя: API вернёт 401.

## `.env` на сервере (в Git не попадает, права 600)

```
V2_BOT_TOKEN=…                 # тот же бот v2; локально его после выкладки не запускать
YANDEX_API_KEY=…
YANDEX_FOLDER_ID=…
V2_AUTH_REQUIRED=true
V2_ALLOWED_TG_IDS=111,222      # ID разработчика и менеджера
V2_SERVICE_TOKEN=…             # openssl rand -hex 32
V2_BOT_WEB_URL=https://c.nio.design
V2_WEB_ORIGIN=https://c.nio.design
V2_BOT_AUTO_APPLY=true
TG_PROXY_URL=http://…          # api.telegram.org с сервера напрямую недоступен
LLM_VISION_MODEL=qwen3.6-35b-a3b  # по умолчанию; aliceai-llm на фото паспорта отвечает 500
```

С `https://` в `V2_BOT_WEB_URL` бот ставит кнопку меню «Сметы» (открывает `/presets`), а
кнопка «Открыть в приложении» на панели сметы открывает Mini App на `/estimates/:id`.

## Первая установка

0. Для договора и паспорта в PDF нужны `wkhtmltopdf` и `poppler-utils` (поставлены через apt
   2026-09-24). Шрифты DejaVu уже есть.
1. На сервере есть Node.js, `pm2`, nginx и certbot. Системный Python там 3.8, поэтому
   `remote.sh` ставит `uv` в `~/.local/bin` и создаёт `.venv` на Python 3.11 из `uv`,
   ничего не меняя в системе. Сервер общий, на нём в pm2 работают и другие проекты.
2. `DEPLOY_HOST=user@c.nio.design deploy/deploy.sh`: собирает веб локально и копирует код
   rsync-ом. Без `.env` скрипт остановится.
3. Положить `.env` и **один раз** скопировать базу `runtime/v2.sqlite3` (каталог, правила,
   типовые сметы). Можно вместо этого выполнить на сервере `import-catalog`,
   `seed-rules` и `seed-presets`.
4. `bash deploy/remote.sh`: создаёт venv, ставит пакеты и запускает `pm2 startOrReload`.
   `pm2 save` скрипт не делает: список процессов общий, сохранять его — решение владельца.
5. Подставить `__ROOT__` в `deploy/nginx.conf.template` и положить результат как
   `/etc/nginx/sites-available/ai-catering` со ссылкой в `sites-enabled`. Старый конфиг
   `captcha` на этот же домен не подключён, его не трогаем.
   выполнить `certbot --nginx -d c.nio.design`.
6. Чтобы процессы поднимались после перезагрузки, нужен `pm2 save`. Его выполняет владелец
   сервера, когда список процессов в порядке.

## Обновление

`DEPLOY_HOST=user@c.nio.design deploy/deploy.sh`. `.env` и `runtime/` на сервере скрипт
не трогает, база не перезаписывается. На сервер копируется только белый список из
`deploy/rsync-filter`: `v2/`, `deploy/`, `pyproject.toml`, два файла каталога, модули
`catering_bot/*.py` (генераторы документов v1) и их шаблоны: `data/doc/LSC.html`, XLSX из
`data/calculates/`, картинки `data/kp/`. Паспорта,
договоры, записи звонков и v1 остаются на локальной машине.
Логи: `pm2 logs catering-v2-api`, `pm2 logs catering-v2-bot`.
