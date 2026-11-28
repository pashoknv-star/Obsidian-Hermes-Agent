# Obsidian + Hermes Agent

Связка локального Obsidian (2 Windows-ПК) с Hermes-агентом (Nous Research) на VPS: файлы синхронизируются через Syncthing по SSH-туннелю, агент работает с базой знаний 24/7 через изолированный MCP-сервер, каждый шаг фиксируется в Git, бэкапы — restic на ноутбук HP.

> Реализация плана из [`Единая инструкция-план реализации Obsidian + Hermes Agent.md`](Единая%20инструкция-план%20реализации%20Obsidian%20%2B%20Hermes%20Agent.md). Анализ плана и ход внедрения — в [`docs/IMPLEMENTATION.md`](docs/IMPLEMENTATION.md).

## Архитектура (топология «Звезда»)

```
┌───────────────────────────── VPS (Ubuntu) ─────────────────────────────┐
│ /srv/obsidian/vault/       ← эталонная рабочая копия (.md + вложения)  │
│ /srv/obsidian/vault.git/   ← Git-история (GIT_DIR вне vault)           │
│ /srv/obsidian/app/         ← весь код (Python 3, stdlib only)          │
│ /srv/obsidian/state/       ← index.db (FTS5), queue.db, secrets, locks │
│ пользователь `obsidian`    ← владеет хранилищем, без логина в систему  │
│ профиль Hermes `obsidian`  ← без терминала, работает только через MCP  │
│ Syncthing (GUI 127.0.0.1)  ← транспорт файлов, systemd: syncthing@obsidian │
└──────────────────┬──────────────────────────────────┬──────────────────┘
                   │ Syncthing через SSH-туннель (порт 2091)
        ┌──────────┴───────────┐           ┌──────────┴───────────┐
        │   Windows 10 ПК №1   │           │   Windows 10 ПК №2   │
        │   (некорпоративный)  │           │   (корпоративный)    │
        └──────────────────────┘           └──────────────────────┘
```

## Принципы безопасности

1. **Изоляция через ОС, а не ACL на админа.** Владелец хранилища — отдельный пользователь `obsidian` без shell. Пользователь `hermes` (админ-логин с NOPASSWD sudo) не имеет прямого доступа к vault.
2. **Агент пишет только через MCP.** Профиль Hermes `obsidian` запускается без терминала; MCP-сервер `vault-mcp` (запущен от `obsidian`) проверяет белый список папок и разрешает запись только в `_agent/results|proposals|reports` и `Inbox` (уровень L1). L0 — read-only.
3. **Prompt-injection защита.** Весь текст заметок возвращается модели в маркерах `<untrusted_data>`.
4. **«Предохранитель» (circuit breaker).** `vault-guard` следит за событиями Syncthing: массовое удаление/изменение файлов → пауза всех папок Syncthing + флаг breaker + алерт в Telegram. Пока флаг стоит, MCP блокирует все записи.
5. **Секреты только в `/srv/obsidian/state/secrets/`** (права obsidian:obsidian), в коде и репозитории их нет.

## Компоненты

| Компонент | Файл | Запуск | Назначение |
|---|---|---|---|
| MCP-сервер vault | `app/vault_mcp.py` | stdio, от `obsidian` (через `sudo -n -u obsidian`) | Инструменты vault_search/read/list/backlinks/audit/write_* с политикой L0/L1 |
| FTS5-индекс | `app/vault_index.py` | CLI / из MCP | SQLite FTS5 индекс текста, тегов, wikilinks (`state/index.db`) |
| Очередь задач | `app/vault_queue.py` | `vault-queue.timer` (1 мин) | Детерминированная идемпотентная очередь файлов-задач из vault |
| Предохранитель | `app/vault_guard.py` | `vault-guard.service` (daemon) | Circuit breaker по событиям Syncthing + post-commit check |
| Git-снапшоты | `app/bin/vault-git` | `vault-git.timer` (1 час) | `git add -A && commit` + breaker check; GIT_DIR=`vault.git` |
| Telegram Inbox | `app/vault_tg_inbox.py` | `vault-tg-inbox.service` | Сообщения боту @AutomateThat_bot → заметки в `Inbox/` (только от TELEGRAM_CHAT_ID) |
| Бэкап restic | `app/vault_backup.py` | `vault-backup.timer` | restic на HP-ноутбук (rest-server), не чаще 1 раза в 13 дней |
| Дайджест | `app/vault_daily_digest.py` | `vault-daily-digest.timer` | Ежедневный детерминированный Git-дайджест в `_agent/reports` |
| Общая библиотека | `app/vaultlib.py` | — | secrets(), tg_send(), логирование |
| Syncthing API | `app/bin/st-api` | CLI | Обёртка над REST API Syncthing (ключ из config.xml) |
| Windows-скрипты | `windows/*.ps1` | Task Scheduler на ПК | SSH-туннель + Syncthing, restic-бэкап с ПК |
| Профиль Hermes | `hermes-profile/` | `hermes --profile obsidian` | SOUL.md, config.yaml (sanitized), skill `obsidian` |

## Структура репозитория

```
app/            весь серверный код (Python 3, только stdlib + опц. PyYAML)
systemd/        unit-файлы vault-*.{service,timer}
windows/        PowerShell-скрипты для обоих ПК (туннель, синк, бэкап)
hermes-profile/ профиль Hermes `obsidian` (SOUL.md, config.yaml без секретов, skill)
docs/           IMPLEMENTATION.md — что и как развёрнуто, отличия от плана
```

## Что НЕ в репозитории (и не должно быть)

- содержимое vault (личные заметки) — `/srv/obsidian/vault/`;
- секреты: токен Telegram-бота, TELEGRAM_CHAT_ID, restic.env, ключи Syncthing — `/srv/obsidian/state/secrets/`;
- state (index.db, queue.db, locks, логи) — `/srv/obsidian/state/`;
- IP VPS в windows-скриптах заменён на `<VPS_IP>`.
