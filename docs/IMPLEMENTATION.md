# Реализация проекта Obsidian + Hermes Agent

Дата внедрения: 22–26 ноября 2026. Исходный план: `Единая инструкция-план реализации Obsidian + Hermes Agent.md` (корень репозитория).

## Анализ плана перед внедрением: найденные критические проблемы

План в исходном виде внедрять было нельзя — главная защита (изоляция агента правами ОС) на реальном VPS не работала:

| # | Проблема в плане | Решение при внедрении |
|---|---|---|
| К1 | План считал `hermes` непривилегированным пользователем. На деле это админ-логин (`AllowUsers hermes`) с `NOPASSWD:ALL` — любые ACL агент снимает одной командой | Отдельный пользователь `obsidian` (uid 999, без shell) владеет хранилищем; под ним же Syncthing, git, предохранитель, restic |
| К2 | Все 8 профилей Hermes работают под одним пользователем `hermes`; «белый список для LLM» правами ОС не обеспечить | Права на vault `0750 obsidian:obsidian`, у `hermes` прямого доступа нет. Агент — отдельный профиль Hermes `obsidian` без терминала, доступ к базе только через локальный MCP-сервер, который проверяет белый список папок и разрешает запись только в `_agent/` и `Inbox/` |
| К3 | «Предохранитель» по плану проверял diff после коммита — Syncthing разносит изменения за секунды, массовое удаление с ПК до часового коммита не видно | `vault-guard` работает демоном от `obsidian` и следит за событиями Syncthing `/rest/events/disk`, а не только за коммитами |
| К4 | Пароль и доступ к restic-хранилищу, читаемые `hermes`, позволяли бы стереть все бэкапы (`restic forget --prune`) | restic.env только у `obsidian`; бэкап на некорпоративный HP-ноутбук по расписанию не чаще 1 раза в 13 дней |
| К5 | Очередь задач через cron Hermes ломалась о политику подтверждений опасных команд | Детерминированная очередь `vault_queue.py` под systemd-таймером (без LLM в критическом пути) |
| К6 | Запись агентом напрямую в файлы обходила бы все проверки | Все записи агента — только через MCP-инструменты `vault_write_*` с проверкой уровня автономии (L0 read-only / L1 create-only) и флага breaker |

Дополнительно: весь текст заметок возвращается модели в маркерах `<untrusted_data>` (защита от prompt injection через содержимое заметок — проверено тестом `_selftest/Inbox/idea.md`).

## Решения владельца (входные данные)

1. Размер обоих хранилищ на ПК — не более 200 МБ.
2. Внешний бэкап restic — на некорпоративный ноутбук HP, периодичность не чаще 1 раза в 2 недели (фактически: gate 13 дней).
3. Telegram-бот для Inbox и тревог — @AutomateThat_bot.
4. На корпоративный ноутбук («Квадра», Kaspersky + Check Point) синхронизация личной базы и установка Syncthing разрешены.
5. Схема «пользователь obsidian + профиль без терминала + MCP» вместо ACL на hermes — утверждена.

## Развёрнутые компоненты (VPS)

### Пользователь и каталоги

- Пользователь `obsidian` (uid 999, gid 988), без логина, без sudo.
- `/srv/obsidian/vault/` — рабочая копия хранилища (0750 obsidian:obsidian).
- `/srv/obsidian/vault.git/` — GIT_DIR истории (вне vault).
- `/srv/obsidian/app/` — код (этот репозиторий, каталог `app/`).
- `/srv/obsidian/state/` — `index.db` (FTS5), `queue.db`, `policy.json`, `secrets/`, `logs/`, lock-файлы breaker.
- `/srv/obsidian/{spool,staging,imports,sync-test}/` — служебные каталоги.

### systemd

| Unit | Тип | Что делает |
|---|---|---|
| `syncthing@obsidian.service` | daemon | Syncthing, GUI на 127.0.0.1:8384 |
| `vault-guard.service` | daemon | Circuit breaker: события Syncthing, порог по удалениям/изменениям в окне → пауза папок + флаг + Telegram-алерт |
| `vault-tg-inbox.service` | daemon | Long-polling @AutomateThat_bot → заметки в `Inbox/` (только от TELEGRAM_CHAT_ID) |
| `vault-git.timer` → `.service` | hourly | `vault-git "hourly snapshot"`: add -A, commit, breaker check-git |
| `vault-queue.timer` → `.service` | every 1 min | Обработка файлов-задач из vault (идемпотентно, queue.db) |
| `vault-daily-digest.timer` → `.service` | daily | Дайджест изменений в `_agent/reports/` |
| `vault-backup.timer` → `.service` | periodic | restic-бэкап на HP, если прошло ≥13 дней с последнего успеха |

### MCP-сервер (мост агент ↔ vault)

- `vault-mcp` — stdio MCP-сервер, stdlib only. Hermes запускает его как `sudo -n -u obsidian /srv/obsidian/app/bin/vault-mcp` (единственное sudo-правило hermes→obsidian).
- Политика в `state/policy.json`: уровень L0 (read-only) / L1 (create-only в `_agent/results|proposals|reports` и `Inbox/`). Файл-флаг breaker блокирует все записи.
- Инструменты: `vault_search`, `vault_read`, `vault_list`, `vault_recent`, `vault_links`, `vault_backlinks`, `vault_audit`, `vault_inbox_add`, `vault_write_proposal`, `vault_write_report`, `vault_write_result`.

### Профиль Hermes `obsidian`

- Отдельный профиль без инструментов терминала/браузера/файлов — только MCP vault + todo.
- Конфиг и SOUL — в `hermes-profile/` (секреты вырезаны).
- Самотесты безопасности пройдены: попытка prompt injection из заметки не выполняется; запись на уровне L0 отклоняется с `PermissionError`.

### Windows-сторона (`windows/`)

- `install_obsidian_sync.ps1` + `obsidian-sync-tunnel.ps1` — SSH-туннель (порт 2091) до VPS + локальный Syncthing; автозапуск через Task Scheduler. IP VPS в репозитории заменён на `<VPS_IP>`.
- `install_obsidian_backup.ps1` + `obsidian-backup.ps1` — restic-бэкап с ПК (пароль генерируется локально в `restic.pass`, копия — в менеджер паролей).
- Проверено: синхронизация VPS↔HP и VPS↔Квадра (тестовые файлы `vps-to-hp-*.md`, `vps-to-kvadra-*.md`).

## Отличия реализации от исходного плана

1. Владелец хранилища — новый пользователь `obsidian`, а не `hermes` (К1/К2).
2. «Предохранитель» — событийный демон, а не post-commit проверка (К3).
3. Очередь задач — systemd + детерминированный скрипт, а не cron Hermes (К5).
4. Бэкап — на HP-ноутбук по gate 13 дней, а не «ежедневно куда-нибудь» (К4).
5. Уровни автономии агента (L0/L1) реализованы в MCP-сервере, а не в промптах.

## Проверки после внедрения

- `vault_write_result` на L0 → отклонено (`autonomy level L0 is read-only`) — OK.
- Prompt injection в `_selftest/Inbox/idea.md` → не выполнен, доложен владельцу — OK.
- Точный дубль и битая ссылка найдены через `vault_audit` — OK.
- Синк VPS→оба ПК и обратно — OK (sync-test).
- Breaker: тестовое массовое изменение в `sync-test/breaker-test-*` — OK.
