# Команды

У большинства команд есть `--json`; у всех пишущих наружу — превью без `--yes`.
Воркспейс по умолчанию — по текущей папке (привязанной или папке копий работ `jobs.dir`), явно — `jwu -W <имя> <команда>`.

| Группа | Команды |
|---|---|
| установка | `install [--for claude\|cursor\|both]`, `install-claude-skills`, `doctor`, `addons list\|enable\|disable` ([addons.md](addons.md)), `update [--check]`, `configure [export\|import]`, `auth check`, `statusline [install\|uninstall\|preview]` |
| проект | `init`, `workspace jobs-dir`, `workspace list\|create\|use\|current\|show\|provider\|add-path\|remove-path\|tag\|paths\|rename\|delete\|migrate\|thresholds`, `rule add\|list\|show\|edit\|rm`, `guide [show\|add\|rm]` |
| чтение | `todo [номера] [-g simple\|fixes\|todo\|review] [-s сессия]`, `tasks`, `task`, `attachments`, `prs`, `pr [--diff [--numbered]\|--download]`, `video-frames`, `builds`, `build`, `branches`, `mentions list`, `changes`, `sync`, `action day-analyze`, `review queue\|agents\|history\|compare\|misses` |
| память | `job start\|add\|link\|status\|done [--summary] (--lifecycle-token TOKEN \| --cleanup-preview TOKEN)\|reopen --lifecycle-token TOKEN\|cancel\|delete\|show\|handoff\|worktree\|push\|ports\|resource\|resources\|cleanup`, `disk`, `sweep [--only] [--force]`, `jobs`, `note`, `notes`, `feature …`, `features`, `plan list\|show\|now\|next\|create\|edit\|add\|step`, `stats tools`, `mentions read\|archive`, `memory export\|import\|sync` |
| задачи Jira | `issue create\|edit\|link\|transition\|transitions\|attach\|similar\|link-types`, `comment`, `comment-edit`, `comment-delete` |
| время | `worklog`, `worklog-chain`, `worklog-tz`, `worklog-edit`, `worklog-delete`, `worklogs` |
| PR | `pr-create`, `pr-edit`, `pr-review`, `pr-comment`, `pr-comment-edit`, `pr-comment-delete`, `pr-task list\|add\|done\|reopen\|edit\|delete` |
| интеграции | `confluence setup\|page\|children\|search\|create\|update`, `zephyr setup\|projects\|fields\|folders\|case\|search\|for-issue\|create\|update\|link\|folder-create\|rules`, `ssh add\|list\|rm\|config\|install\|uninstall`, `voice show\|collect\|examples\|agent\|analysis\|feedback` |
| git | `git local-merge` ([предпросмотр и применение](git.md#слияние-двух-локальных-веток)), `git policy show\|init\|edit\|export\|import\|check`, `git repo list\|set\|rm`, `git rule add\|rm\|move`, `git grant [N] [--deny]`, `git grants`, `git log`, `git hook install\|uninstall\|status` — [git.md](git.md) |
| воркеры | `worker orchestrator [--name] [--off]`, `worker start <имя> --task\|--task-file [--cwd] [--job]`, `worker list`, `worker report working\|waiting\|stuck\|done [--note]`, `worker stop <имя> [--force]` |
| фон и данные | `daemon run\|install\|uninstall\|status\|kick`, `notify status\|settings\|test\|poll`, `backup`, `restore`, `db stats\|prune\|vacuum`, `dashboard` |

Для `job report-start`, `job report-ready` и уборки по точному ID см. [Временные отчёты работы](job-reports.md).

`git local-merge` по умолчанию показывает план. Для применения передайте
`--apply --expected-source <SHA> --expected-target <SHA> --expected-plan <plan_id>`
со значениями из одного предпросмотра. Для простых текстовых конфликтов передайте
`--resolutions` (JSON: путь → полный текст) и в новом превью, и при применении. Уровень `local_merge` проверяется для цели;
при `ask` добавьте `--yes` только после согласия на этот план. [Пример и правила допуска](git.md#слияние-двух-локальных-веток).

Подробнее по каждой — `jwu <команда> --help`.
