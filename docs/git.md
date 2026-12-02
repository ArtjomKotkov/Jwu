# Политика git

Агент работает с git через jwu: инструменты MCP `jwu_git_*`. Перед каждой
пишущей операцией jwu сверяется с **политикой воркспейса**, и решает код, а не инструкция:
если нельзя, git не запускается, а агент получает ответ, что делать дальше. Голый `git` из
Bash мимо jwu режет хук Claude Code `jwu-git-guard`.

## Перепривязка рабочей копии

Если чистая рабочая копия активной работы уже открыта на нужной ветке,
но Jwu по-прежнему хранит прежнюю ветку, сначала покажите превью:

    jwu --workspace work job worktree-rebind ID --path /absolute/job-copy --branch feature/target

Проверьте ID ресурса, путь, прежнюю ветку и полный HEAD. После явного согласия
повторите команду с `--apply --expected-branch OLD --expected-head FULL_SHA`.
В MCP это `jwu_job_worktree_rebind`: сначала `dry_run=true`, затем
`dry_run=false`, `user_approved=true` и значения из превью. Действует политика
`worktree`. Изменяется только запись Jwu: ветка не переключается, рабочая копия,
игнорируемые файлы, стенд и Git refs сохраняются. Пуш остаётся отдельной операцией
с собственным превью и проверками.

## Уровни

| уровень | что значит |
|---|---|
| `allow` | сразу |
| `ask` | только после «да» пользователя в меню (`user_approved=True`) |
| `grant` | «да» в чате мало: нужен **допуск** — кнопка в Telegram-боте или `jwu git grant` в терминале пользователя. Одноразовый, живёт `grant.ttl`, привязан к HEAD. Сам запрос ждёт ответа `grant.request_ttl` (15 мин), потом истекает |
| `deny` | никогда |

Запрос допуска уходит в бот сразу из сессии. Не ушёл (бот не ответил, сессия на старой версии
jwu) — ошибка пишется в журнал (`jwu git log`, `grant:notify_failed`), а демон досылает запрос
в бот в течение минуты; истёкшие запросы не досылаются. Попыток всего 3: таймаут не
значит «не дошло», Telegram иногда доставляет позже, и каждая попытка — ещё одна копия в чате.
После третьей неудачи запрос снимается (`grant:dropped`), повтор операции заводит новый.

## Операции

`commit`, `switch` (переключить/создать ветку), `sync` (подтянуть целевую ветку merge или
rebase), `stash`, `discard` (выкинуть несохранённое), `history` (amend, reset — только
незапушенное; сквош ветки), `push`, `force_push` (только `--force-with-lease`), `delete_branch`, `tag`,
`worktree` (убрать рабочую копию: remove + prune).
Чтение (`status`, `diff`, `log`, `show`, `fetch`…) политикой не ограничивается. `git apply` хук тоже пропускает: он меняет только файлы и индекс, как обычная правка, —
так основная сессия переносит дифф копии субагента в свою папку; коммит — уже через `jwu_git_commit`.

## Как решается

Два уровня: **воркспейс** задаёт общее, **репозиторий** уточняет. Репозиторий узнаётся по
`origin` (`project/repo`), а не по папке — основная папка, рабочие копии работ и любой клон
живут по одной политике. Порядок, первое совпадение выигрывает:

1. правила репозитория;
2. правила воркспейса;
3. уровень операции у репозитория;
4. уровень операции у воркспейса.

Правило совпадает по `branch` (маски), `key` (префикс задачи в имени ветки, `*` — любой
ключ) и `where` (`job` — рабочая копия работы, `main` — основная папка репозитория, `any`).

## Встроенная политика

```toml
[git]
guard = true             # хук: пишущий git — только через jwu_git_*
sync = "merge"           # как подтягивать целевую ветку: merge | rebase
backup_days = 14         # сколько хранить refs/jwu/backup/*

[git.grant]
ttl = 600                # секунд
via = ["telegram", "cli"]
bind = "head"            # допуск на конкретный HEAD
request_ttl = 900        # секунд ждёт ответа запрос; дальше истекает — агент спросит заново

[git.ops]
commit = "allow"
switch = "allow"
sync = "allow"
stash = "allow"
discard = "ask"
history = "ask"
push = "ask"
force_push = "ask"
delete_branch = "ask"
tag = "grant"
worktree = "ask"

[[git.rule]]
name = "прод-ветки"
match = { branch = ["master", "main"] }
ops = { push = "deny", force_push = "deny", commit = "deny", history = "deny", sync = "deny" }

[[git.rule]]
name = "общие ветки"
match = { branch = ["develop", "release*", "stable*"] }
ops = { push = "grant", force_push = "deny", commit = "ask", history = "deny", delete_branch = "deny" }

[[git.rule]]
name = "основная папка"
match = { where = "main" }
ops = { commit = "ask", sync = "ask", history = "deny" }
```

Старая настройка `push.protected` при первом обращении превращается в правило «общие ветки».

## Пример: свои ветки без вопросов, чужие — нельзя, у одного репозитория rebase

```toml
[[git.repo]]
remote = "proj/app"
target = "develop"
sync = "rebase"
  [[git.repo.rule]]
  match = { key = ["APP"], where = "job" }
  ops = { push = "allow" }
  [[git.repo.rule]]
  match = { key = ["*"] }
  ops = { push = "deny" }

[[git.repo]]
remote = "proj/legacy"
ops = { push = "deny", commit = "deny" }   # только читать
```

## Инструменты агента (MCP)

| что | инструмент |
|---|---|
| состояние, дифф, история | `jwu_git_status(path)`, `jwu_git_diff(path, staged, ref, stat)`, `jwu_git_log(path, n)` — только чтение |
| коммит | `jwu_git_commit(message, path, files)` |
| ветка | `jwu_git_switch(branch, path, create, base)` |
| подтянуть целевую ветку | `jwu_git_sync(path, action=start\|continue\|abort, target, mode)` |
| stash | `jwu_git_stash(path, action=push\|pop\|apply\|list)` |
| выкинуть правки | `jwu_git_discard(path, files, untracked)` |
| amend, reset незапушенного | `jwu_git_history(action=amend\|reset, path, message, ref)` |
| сквош ветки в один коммит | `jwu_git_squash(message, path, onto, dry_run)` — сначала `dry_run`, потом «да» |
| пуш | `jwu_git_push(path, force, dry_run)`; ветка работы — `jwu_git_push(job_id=…)` (старое `jwu_job_push` — алиас) |
| удалить ветку, тег | `jwu_git_branch_delete(branch, path, remote)`, `jwu_git_tag(name, path, push)` |
| убрать рабочую копию | `jwu_git_worktree_remove(path, delete_branch)` |
| откат к бэкапу | `jwu_git_undo(path, ref)` — без `ref` список |
| что можно здесь | `jwu_git_policy(path)` — уровни операций и ждущие допуски |

У пишущих — `user_approved`: его ставят только после «да» пользователя (уровень `ask`).
Для `grant` его мало, для `deny` ничего не поможет.

## Команды

| что | команда |
|---|---|
| итоговая политика | `jwu git policy show [--toml]` |
| записать встроенную и найти репозитории папок | `jwu git policy init` |
| править целиком в редакторе | `jwu git policy edit` |
| перенос, бэкап | `jwu git policy export [файл]`, `jwu git policy import <файл>` |
| что сработает | `jwu git policy check push --branch release-5.2 [--repo proj/app]` |
| репозитории | `jwu git repo list`, `jwu git repo set proj/app --target develop --sync rebase --op push=grant`, `jwu git repo rm proj/app` |
| правила | `jwu git rule add [--repo proj/app] --branch 'release*' --key APP --where job --op push=grant [--at 1]`, `jwu git rule rm <N>`, `jwu git rule move <N> <куда>` |
| допуск | `jwu git grants` — ждущие запросы; `jwu git grant [N] [--deny]`, или заранее `jwu git grant --repo proj/app --branch develop --op push` |
| журнал | `jwu git log` — разрешено, заблокировано, допуски |
| хук | `jwu git hook install\|uninstall\|status` (ставится `jwu install`; не нужен — `jwu install --no-git-guard`) |

Политика и правила лежат в базе jwu (`git_policy`, `git_repos`, `git_rules`) и переезжают с
памятью (`jwu memory export/import`; при импорте чужая копия не заменяет уже настроенную).
Допуски и журнал — только на этой машине.

## Рабочие копии (worktree)

Субагенты Claude Code с `isolation: "worktree"` работают в копиях `<репо>/.claude/worktrees/agent-<id>`
на ветках `worktree-agent-<id>` и оставляют правки в индексе. Убрать такую копию (и копию в
каталоге работ jwu) — `jwu_git_worktree_remove(path)`:

1. только копии в `.claude/worktrees/` репозитория и в каталоге работ jwu, другие — отказ;
2. решение политики по операции `worktree` (по умолчанию `ask`);
3. бэкап несохранённого — норма, а не повод отказать: патч (staged, unstaged и
   неотслеживаемое) в `<данные jwu>/git-backups/<репо>/` и ссылка
   `refs/jwu/backup/<время>-worktree-<имя>`, хранятся `backup_days`; вернуть —
   `git apply --index <патч>` или `git stash apply <ссылка>`;
4. замок копии: Claude Code вешает на копию субагента замок «claude agent … (pid …)» и не
   снимает его, пока жива сессия, — jwu снимает его (`git worktree unlock`, в ответе — `unlocked`).
   Замок без причины на копии в `.claude/worktrees/` снимается так же. Чужой замок (с другой
   причиной) — отказ с причиной, копия и бэкап не трогаются. Так же — `jwu_sweep` и `jwu_job_cleanup`;
5. `git worktree remove --force`, `git worktree prune`;
6. ветка копии: служебная `worktree-*` уходит вместе с копией; другая (ветка работы) — только
   по решению `delete_branch` для неё самой (не пустили — копия убрана, ветка осталась).

`path` = корень репозитория — только `prune`. `jwu_sweep` находит копии субагентов, не
менявшиеся больше 2 часов, в группе `orphan_worktrees` и убирает их так же.

Пример: в своём `main` разрешить агенту убирать копии без вопроса:

```
jwu git rule add --repo proj/app --branch main --at 1 --name "main владельца" --op worktree=allow
```

## Что видит агент

Агент не ждёт, пока пользователь напишет «дал»: сказав про допуск, он зовёт
`jwu_git_grant_wait(grant_id)` — тот смотрит раз в несколько секунд и возвращается, как только
пользователь ответил (`granted` — агент повторяет операцию; `denied`, `expired`, `dropped` —
говорит и не повторяет). Одним вызовом — до 4 минут, дальше `pending`, и агент зовёт снова,
пока запрос жив (`request_ttl`).

Отказ — ответ, а не ошибка:

```json
{"ok": false, "blocked": "grant", "op": "push", "rule": "воркспейс · общие ветки",
 "reason": "пуш в proj/app:release-5.2 — нужен допуск пользователя, «да» в чате не хватает",
 "ask_user": "Нужен допуск: кнопка в Telegram-боте (запрос отправлен) или в своём терминале: `! jwu git grant 7`. … жди ответа: jwu_git_grant_wait(7) …",
 "retry": "granted — повтори тот же вызов; denied, expired, dropped — скажи пользователю и не повторяй",
 "grant_id": 7}
```

Каждое разрешение и отказ — в `jwu git log` и в журнале работы, если папка — её рабочая копия.

## Страховки

- Перед `sync`, `discard`, `history`, удалением ветки и откатом jwu снимает backup-ссылку
  `refs/jwu/backup/<время>-<операция>` (вместе с несохранёнными правками); `jwu_git_undo`
  возвращает к ней.
- Сквош (`jwu_git_squash`) вдобавок оставляет видимую ветку `backup/<ветка>-<время>` со старой
  историей — её видно в IDE и `git branch`, сама не чистится. База по умолчанию — точка
  ответвления от целевой ветки (после мержей целевой сдвигается, чужие коммиты не склеятся).
  После сквоша jwu сверяет дерево с исходным; разошлось — возвращает ветку и падает с ошибкой.
  Если коммиты уже были на origin, пуш — только `jwu_git_push(force=True)` после отдельного «да».
- Агент не может поменять политику и выдать себе допуск: у MCP таких инструментов нет, а хук
  режет из Bash агента `jwu git policy edit/init/import`, `jwu git grant`, `jwu git repo/rule …`,
  `jwu workspace setting git.*`, `jwu job push` и `sqlite3` по базе jwu. `jwu git grant`
  работает только в терминале (TTY).
- Хук разбирает команду целиком: цепочки, `$(…)`, `sh -c`, `eval`, `env`/`VAR=…`/`timeout`,
  `git -C`, `-c`. Тело heredoc (`cat > f <<'EOF' … EOF`) — данные и не проверяется, кроме
  случаев, когда его читает shell (`bash <<EOF`) или в нём есть `$(…)` без кавычек у
  разделителя. Хук смотрит только Bash: копии субагентов harness создаёт сам (Agent
  isolation, EnterWorktree/ExitWorktree) — это не затрагивается. Вне папок воркспейсов jwu
  хук git не трогает.

Это страховка от случайности и самодеятельности агента, а не песочница: окончательный замок —
права веток на сервере git.
