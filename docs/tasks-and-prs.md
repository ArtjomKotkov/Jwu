# Задачи, PR и память

## Чтение

```bash
jwu tasks --view mine|mentions · jwu task ACME-1 · jwu attachments ACME-1 --download
jwu prs --view mine|review · jwu pr 42 --project ACME --repo shop-api [--diff [--numbered]] [--download]
jwu attachments ACME-1 --download -k video  # видео — только явно, оно тяжёлое
jwu video-frames <видео> --every 3 [--from 0:30 --to 1:10]   # кадры + контактный лист 4×4
jwu builds 42 · jwu build 42            # CI PR (сборки, очередь, автотесты) и разбор падения
jwu pr-autotests-run 42 [-o maxfail=10]   # запустить автотесты PR (если источник умеет) — после «да»
jwu branches [ACME-1]                       # локальные ветки по задаче во всех репозиториях
jwu mentions list --unseen · jwu mentions read --all · jwu mentions archive --older-than 30
jwu action day-analyze --brief              # контекст + промпт для дневной сводки (изменения — с прошлого анализа)
```

**Сборки и автотесты.** `jwu builds` показывает сборки на последнем коммите PR, стоит ли сборка
ветки в очереди Jenkins и автотесты PR, если их состояние сообщает аддон: «в очереди 10 ч ·
обычно ~2 ч 52 мин», «идут», «не запускали», «упали». Сборки, которые не тесты (ИИ-ревью,
боты), задаются маской — `jwu workspace setting builds.not_tests "*ai-review*"`: они видны, но не
красят PR. Очередь Jenkins без прав у токена — предупреждение в `jwu builds` и `jwu doctor`.

**Запись экрана в задаче.** Агент видео не смотрит, а кадры — да: `jwu video-frames` режет
видео на кадры через заданный шаг на нужном отрезке и собирает **контактный лист** — сетку
миниатюр на одной картинке. Сначала лист (что происходит и где), потом нужные кадры целиком,
при необходимости — второй проход с мелким шагом вокруг интересного момента. Нужен системный
ffmpeg (`brew install ffmpeg`); если он собран с `drawtext`, время подписано прямо на кадре,
иначе — в `frames.json` рядом с кадрами.

## Память

**Работы (jobs)** — журнал одного цикла правок: фазы, баги, прогоны тестов, решения, ревью.
`jwu job add` прикладывает ветку и коммит HEAD (читает `.git`, в git ничего не пишет).
`jwu job handoff <id>` собирает самодостаточный промпт для следующей сессии; `jwu job done`
кладёт выжимку в контекст задачи и PR.

**Заметки-контекст** живут на любом ключе — задаче, PR (`ACME/shop-api#42`), ветке — и
всплывают там, где сущность открывают: карточка задачи и PR, дашборд, дневной анализ,
handoff. Вид `status` — одна закреплённая строка «почему висит».

```bash
jwu note ACME/shop-api#42 "ждём ответа по таймауту" --kind status
jwu notes ACME-1 · jwu note ACME-1 "порт делаем в 2.4" --kind decision
```

**Локальные фичи** — мини-трекер для контуров без Jira: `jwu feature add|list|status|edit`.

## Запись наружу

Всё, что уходит в Jira, Bitbucket, GitHub или Confluence, — только по явному
подтверждению: в CLI без `--yes` команда показывает превью и ничего не пишет.

| Что | Команды |
|---|---|
| задачи Jira | `issue create\|link\|transition\|attach`, `issue edit` (поля; **удаления задач нет**) |
| комменты в задачах | `comment`, `comment-edit`, `comment-delete` (Support — только с `--to-client`) |
| время | `worklog`, `worklog-chain`, `worklog-edit`, `worklog-delete`, `worklog-tz` |
| PR | `pr-create`, `pr-edit` (заголовок/описание), `pr-review approve\|needs-work\|unapprove` |
| комменты в PR | `pr-comment` (общий, ответ в тред, на строку), `pr-comment-edit`, `pr-comment-delete` |
| задачи на комментах PR | `pr-task list\|add\|done\|reopen\|edit\|delete` (до 10 слов) |

Править и удалять jwu даёт **только своё** — на чужое отказ ещё до запроса на запись.

### Трекинг времени цепочкой

```bash
jwu worklog-tz МСК                                   # один раз: пояс воркспейса
jwu worklog-chain --start 10:00 \
  --item "DEMO-1|1h|обновил пример" \
  --item "DEMO-2|30m|Ревью"
```

Каждый ворклог начинается там, где закончился предыдущий, — время дня идёт сплошным
отрезком. Без `--yes` — план «с · по · длительность» и пересечения с уже затреканным; при
ошибке запись останавливается, чтобы цепочка не порвалась молча.

### Коммент на строку

`--line` — номер строки новой версии файла (правый номер в `jwu pr <id> --diff --numbered`),
тип строки (ADDED/CONTEXT/REMOVED) jwu берёт из диффа PR. Строки нет в диффе — ошибка до
отправки; удалённая строка — `--side FROM` и номер старой версии. Не привязался — jwu скажет
сразу после отправки.
