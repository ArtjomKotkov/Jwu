# Установка и настройка

## Установка

Нужны Python 3.10+ и [pipx](https://pipx.pypa.io).

```bash
pipx install git+<адрес этого репозитория>   # или из клона: pipx install .
jwu install                                  # скиллы, субагенты и MCP-сервер для Claude Code
jwu init ~/code/my-project --provider jira    # подключить проект: воркспейс + папка
```

`jwu install` ставит:

- скиллы в `~/.claude/skills`, субагентов в `~/.claude/agents`;
- MCP-сервер `jwu` в Claude Code (`claude mcp add --scope user jwu -- jwu-mcp`), если CLI
  `claude` есть в PATH; иначе подсказывает команду.

Первый раз после `pipx install` может понадобиться `pipx ensurepath` и перезапуск шелла.

### Проверка установки в OpenCode

Одну установку Jwu подключайте к харнессу один раз: в OpenCode запись `jwu`
запускает штатный `jwu-mcp`. После смены версии или конфигурации запустите из
репозитория Jwu:

```bash
python3 scripts/check_opencode_jwu.py ~/work --baseline /path/to/approved-opencode.json
```

Проверка читает рабочий API OpenCode для указанного каталога. Она выявляет
лишнюю запись `jwu-mcp` (даже под другим именем), старый `jwulive` в загруженных
скиллах, агентах, настройках и проверяемых локальных исходниках, а также любое
расхождение с утверждённым набором: правила конфигурации, политики подтверждения
и shell, эффективные права агентов, сохранённые разрешения проекта. Порядок
правил учитывается. Ошибка даёт ненулевой код возврата.

Снимок готовьте командой `--print-baseline` **только после сверки прав с
утверждённым набором**, затем храните отдельно в локальном резерве. Для проверки
следующих изменений не заменяйте его новым выводом автоматически. Снимок
привязан к конкретному проекту и хранит только SHA-256 разделов. Повторите
проверку для других рабочих каталогов, если у них есть свои настройки. Скрипт
не запускает сценарии MCP и не проверяет внутренний код пакетных плагинов или
удалённые инструкции.

Для правил, которые должны сработать до правок, отдельно включите [входную
инструкцию и маршрутизацию OpenCode](agents.md#передача-в-существующий-чат-opencode).
Она работает с тем же MCP `jwu`.

### Cursor и Codex

```bash
jwu install --for cursor     # только Cursor
jwu install --for codex      # только Codex
jwu install --for both       # Claude Code и Cursor
jwu install --for all        # Claude Code, Cursor и Codex
```

Для Cursor (2.4+) jwu кладёт комплект Cursor в `~/.cursor/skills`, субагентов — в
`~/.cursor/agents` (без поля `tools`: там имена инструментов Claude Code) и добавляет сервер
`jwu` в `~/.cursor/mcp.json` — остальные серверы в файле не трогаются. После установки
перезапусти Cursor.

Для Codex скиллы ложатся в `~/.codex/skills` (или `$CODEX_HOME/skills`), сервер — секцией
`[mcp_servers.jwu]` в `~/.codex/config.toml` с путём до `jwu-mcp`; остальные секции файла
не меняются. Субагенты — TOML-файлами в `~/.codex/agents` (имя, описание, инструкции); поля
Claude Code вроде списка инструментов Codex не знает, их там нет. Codex зовёт субагента, когда
скилл или ты просите его по имени. `jwu doctor` проверяет все три: скиллы и субагентов (нет или
устарели), запись MCP и что путь до `jwu-mcp` существует.

### Обновление

```bash
jwu update --check             # есть ли новый релиз и что в нём
jwu update                     # обновиться
```

`jwu update` делает всё по порядку: копия БД (`state.db.pre-update-…` в каталоге бэкапов) →
`pipx install --force` из тега последнего релиза (а если jwu стоит из папки — из неё же) →
аддоны, вколотые через `pipx inject`, обратно с теми же источниками и `-e` → `jwu install` →
перезапуск демона с прежним интервалом. Шаг упал — дальше не идёт.

Демон раз в день смотрит релизы. Вышла новая версия — в бот приходит «что нового» с кнопками
**⬆️ Обновить** (запускает `jwu update` отдельным процессом, итог пришлёт в чат) и
**⏰ Отложить на 3 дня**. Сам, без кнопки, не обновляется.

MCP-сервер живёт процессом сессии агента: новые инструменты появятся после её перезапуска
(`jwu_version` покажет `version_warning`, пока сессия на старом коде) — `/mcp`.
Вручную то же: `pipx install --force <источник>`, `pipx inject` аддонов, `jwu install`,
`jwu daemon install`. Скилл `/jwu-update` знает оба пути.

### Строка статуса Claude Code

`jwu statusline install` прописывает `jwu statusline` в `~/.claude/settings.json` →
`statusLine`: под строкой ввода появляются воркспейс, активная работа с последней фазой,
план (в фокусе или первый активный: x/y, что идёт, что ждёт тебя) и живость демона. Если строка статуса уже была (например, плагин claude-hud),
прежняя команда запоминается и печатается первой строкой, jwu — второй (`--no-chain` —
только своя). Только локальная БД, без сети. Вернуть как было — `jwu statusline uninstall`;
посмотреть без Claude Code — `jwu statusline preview`.

### Разработка

`poetry install`, тесты — `poetry run pytest -q`. Скрины для README —
`python scripts/screenshots.py` (на выдуманных данных).

## Воркспейсы

Воркспейс — отдельный контур работы (рабочий, личный): свои папки с тегами, свой провайдер
задач и PR, свои данные. Выбирается так: флаг `-W/--workspace` (идёт **до** подкоманды) →
`JWU_WORKSPACE` → **текущая папка** (самая глубокая привязка) → `jwu workspace use` →
единственный.

```bash
jwu init . --provider jira --bitbucket --yes   # подключить проект: контур + папки + теги
jwu workspace current                          # что резолвится здесь и почему
jwu workspace add-path ~/code/shop-api --tag backend
jwu workspace paths --tag backend
jwu workspace provider github                  # сменить провайдера, память остаётся
```

| provider | задачи | PR | сборки | ключ |
|---|---|---|---|---|
| `local` | локальные фичи | — | — | `HOME-1` |
| `jira` | Jira (+ второй инстанс Support) | Bitbucket | Jenkins | `ACME-123` |
| `github` | Issues | PR | Actions | `shop#42` |

**Правила контура** — то, что знает о проекте человек, но не код: запреты (`constraint`),
инструкции (`howto`), тестовое окружение (`testenv`), соглашения (`convention`), грабли (`gotcha`),
справка (`info`). Общие
или привязанные к тегу папки. Сами приезжают агенту при старте сессии и работы; запреты
скиллы обязаны соблюдать.

```bash
jwu rule add "Не пушить в develop напрямую" --kind constraint
jwu rule add "Стенд — по инструкции backend-stand" --kind testenv --tag backend
jwu guide add backend-stand --title "Локальный стенд backend" --file stand.md --tag backend
jwu guide add playwright --title "Playwright" --file pw.md --global   # общая для всех воркспейсов
jwu ssh add dev-stand --host … --user root --key ~/.ssh/… --desc "логи, что можно"   # удалённые серверы
jwu rules --tag backend
```

**Рабочие копии и место.** Для работы разрешена **одна активная копия на все репозитории**;
для анализа без правок копия не нужна. Копия лежит в общей папке воркспейса, с внутренним id работы в имени.
Стенд работы поднимается
по правилу `testenv`, всё созданное помечается меткой работы (compose — её проектом; имена отдают
`jwu_job_start` и `jwu_job_resources`).
При закрытии уберите точную чистую копию штатным Git с действующим допуском, затем сверьте запись. Ветка, история и PR сохраняются. Если пропадут локальные данные, требуется отдельное явное согласие на их точный перечень из неизменного снимка; если проверка не пройдена или согласия нет, копия остаётся по исходному пути с указанием причины (см. [закрытие](workflow.md#закрытие)). Освобождение записей свободных портов — часть точной сверки. Перед копией и стендом проверяется свободное место; мало —
работа стоп, демон предупреждает в Telegram, `doctor` и строка статуса — красным.

```bash
jwu workspace jobs-dir ~/jwu-jobs/work       # где лежат рабочие копии работ
jwu disk [--min 20] [--hard 14]              # свободно, docker, неубранное; пороги: мягкий (обход с «да») и жёсткий
jwu job worktree <id> <репозиторий>          # копия для работы (обычно делает скилл)
jwu job ports <id> db redis web             # свободные порты стенду работы (не пересекутся)
jwu --workspace SLUG job reconcile ID --resource-id RID # проверить записи после обычной уборки
jwu --workspace SLUG job show ID --json    # возьмите lifecycle_token до согласования
jwu --workspace SLUG job done ID --summary "что сделано" --lifecycle-token TOKEN
```

**Пороги «давно»** для дневного анализа:
`jwu workspace thresholds --stale-pr 14 --approval-wait 7 --review-wait 3 --testing 5`.

## Доступы

```bash
jwu configure                    # визард: хосты, логины, токены, Telegram, путь до БД
jwu configure --non-interactive --jira-host … --jira-user … --jira-token "$JIRA_TOKEN" \
  --bitbucket-host … --bitbucket-token "$BITBUCKET_TOKEN"
jwu auth check                   # Jira, Support, Bitbucket/GitHub, Jenkins, Confluence и Zephyr — что настроено
jwu doctor [--offline]           # всё разом: БД, папки, конфиг, доступы, демон, MCP, скиллы, версия
```

Настройки и секреты лежат в БД (`~/.local/share/jwu/state.db`, права 600). **Не держи БД в
облачной папке** — `configure --db-path` туда откажет без `--force`, `doctor` считает это ошибкой.

**Пароли — не значением аргумента**: он виден в `ps` и истории шелла, так что
`--jira-password`, `--gate-password`, `--support-password` и `--support-gate-password` принимают только
`-` (прочитать из stdin) или `?` (спросить скрыто). Без флага `--non-interactive` берёт пароль из
переменной окружения, а визард спрашивает сам.

```bash
printf '%s\n' "$PW" | jwu configure --non-interactive --jira-password -
```

**Bitbucket Server/Data Center.** По умолчанию используется PAT. Если сервер разрешает
HTTP Basic по HTTPS, задай отдельные логин и пароль Bitbucket. Пароль Jira не используется.

```bash
jwu -W work configure --non-interactive --bitbucket-host https://git.company.test \
  --bitbucket-user alice --bitbucket-password '?'
jwu -W work auth check
```

`?` — скрытый ввод, `-` — чтение из stdin. При смене адреса или логина введи пароль заново.
При отказе сервера повторной попытки с PAT нет. Вернуться к сохранённому PAT для того же
сервера: `jwu -W work configure --non-interactive --bitbucket-user ''`. Без сохранения в БД
для уже подключённого Bitbucket задай вместе `JWU_BITBUCKET_URL`, `JWU_BITBUCKET_USER`
и `BITBUCKET_PASSWORD` в окружении процесса. Не передавай пароль как аргумент команды.

**Переменные окружения перекрывают БД** — так контур поднимается без визарда: секреты
`JIRA_TOKEN`, `JIRA_PASSWORD`, `JIRA_GATE_PASSWORD`, `SUPPORT_*`, `BITBUCKET_TOKEN`,
`GITHUB_TOKEN`, `JENKINS_TOKEN`, `TELEGRAM_BOT_TOKEN`; настройки `JWU_JIRA_URL/USER/PROJECT/GATE_USER`,
`JWU_SUPPORT_URL/PROJECT/USER`, `JWU_BITBUCKET_URL/PROJECT/REPO`, `JWU_GITHUB_API/WEB/OWNER/REPOS/USER`,
`JWU_JENKINS_URL/USER`, `JWU_TELEGRAM_CHAT`; сеть — `JWU_HTTP_TIMEOUT` (30 с на ответ),
`JWU_HTTP_CONNECT_TIMEOUT` (5 с на соединение — недоступный хост не держит минутами),
`JWU_HTTP_RETRIES` (2 повтора GET при таймауте и 5xx).

GitHub: PAT classic со scope `repo` (или fine-grained с чтением Metadata, Issues, Pull requests,
Actions; для репозиториев организации Resource owner — организация). Без `--github-owner`
выборка `assignee:@me` уедет на весь GitHub.

## Данные: БД, бэкап, память

БД раз в день бэкапится в `~/.local/share/jwu/backups/` и, если файл больше 64 МБ, чистит
снапшоты старше 3 дней (`jwu db stats|prune [--apply] [--vacuum]|vacuum`). Читаются только
последний снапшот каждой задачи и PR и прогоны, на которых держатся дельты, — их чистка не трогает.

```bash
jwu backup [--out ~/Desktop] [--no-secrets]  # tar.gz: БД, config, проектные скиллы/агенты, RESTORE.md;
                                             # без --out — в <данные jwu>/backups/ (не в текущую папку)
jwu restore jwu-backup-<дата>.tar.gz [--force] [--db-only] [--dry-run]
jwu memory export|import [--dry-run]         # память как JSON без секретов и снапшотов
jwu memory sync --repo ~/jwu-memory          # pull → импорт → экспорт → commit → push в СВОЙ приватный git
```

`restore` проверяет контрольные суммы, существующую БД не трогает без `--force`, путь до БД
переписывает под эту машину. Слить две базы без потерь — `memory import`, не `restore`.
