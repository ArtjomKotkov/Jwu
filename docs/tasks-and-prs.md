# Задачи, PR и заметки

[Руководства](README.md) · [Работа над задачей](workflow.md) · [История ревью](review-history.md)

Начните с карточки задачи и связанных PR. Решения можно сохранить локально,
а комментарий, новый PR или запись времени отправить после проверки.
В примерах `demo` — воркспейс, `DEMO` — проект, `app` — репозиторий.
Доступные операции зависят от провайдера и [аддонов](addons.md).

## Найти задачу и проверить PR

```sh
jwu -W demo tasks --view mine
jwu -W demo task DEMO-12
jwu -W demo branches DEMO-12
jwu -W demo prs --view review
jwu -W demo pr 42 --project DEMO --repo app
jwu -W demo pr 42 --project DEMO --repo app --diff --numbered
```

`tasks --view mentions` показывает задачи с упоминаниями, `prs --view mine` —
ваши PR. Для непрочитанных упоминаний есть `mentions list --unseen`.
`mentions read --all` отмечает все прочитанными, `mentions archive --older-than 30`
убирает старые. Для разбора дня `action day-analyze --brief` запускает
синхронизацию и собирает события, требующие внимания.

В OpenCode `jwu_task` с `brief=true` вернёт основные поля. Для описания и
обсуждения запросите полную карточку. Проверьте `comments_incomplete`;
для чтения по страницам начните с `comments_offset=0` и передавайте `next`
как новое смещение до `next=null`. Для PR укажите проект, репозиторий и номер:
в разных репозиториях номера совпадают.

### Вложения и записи экрана

```sh
jwu -W demo attachments DEMO-12
jwu -W demo attachments DEMO-12 --download
jwu -W demo attachments DEMO-12 --download -k video
jwu -W demo video-frames recording.mp4 --every 3 --from 0:30 --to 1:10
```

Вторая команда скачивает вложения, кроме видео. Для видео нужен явный выбор.
В последней команде подставьте путь к скачанной записи. Нужен `ffmpeg`:
сначала посмотрите сетку миниатюр 4×4, затем отдельные кадры. Если `drawtext`
недоступен, время кадра есть в `frames.json`. Для списка без скачивания в
MCP используйте `jwu_attachments_list` или `jwu_pr_attachments_list`.

### Сборки

```sh
jwu -W demo builds 42 --project DEMO --repo app
jwu -W demo build 42 --project DEMO --repo app
```

`builds` показывает статусы на текущем HEAD, очередь CI и доступные через
аддон сведения об автотестах. `build` помогает разобрать падение; подробности
Jenkins требуют доступа к нему. При `ci_unavailable` или `queue_unavailable`
статус неизвестен. Дождитесь связи и сверьте очередь и HEAD перед запуском.
Для настройки масок `builds.not_tests` см. [Dashboard](dashboard.md).

`pr-autotests-run` запускает тесты через аддон. Согласуйте запуск, PR, полный
SHA для `--expected-head` и параметры, например `-o maxfail=10`. Изменился
HEAD — проверьте новую ревизию перед запуском.

## Сохранить контекст локально

В [журнале работы](workflow.md#проверки-и-журнал) удобно хранить проверки
и решения одного цикла. Заметка по задаче, PR или ветке доступна и в следующих
циклах. `status` закрепляет короткое объяснение задержки.

```sh
jwu -W demo note 'DEMO/app#42' "Ждём ответа о формате даты" --kind status
jwu -W demo note DEMO-12 "В CSV сохраняем часовой пояс" --kind decision
jwu -W demo notes DEMO-12
```

Без Jira можно вести локальные фичи: `feature add`, `feature list`,
`feature edit`, `feature status`. При создании работы укажите `--feature`.

## Публикация

В OpenCode проверьте воркспейс, адресата, видимость, точный текст или список
файлов и подтвердите действие. В CLI часть команд запрашивает подтверждение
интерактивно. Для просмотра используйте явное превью, где оно доступно.
`--yes` разрешает запись без дополнительного вопроса. После отправки сверьте
результат по ID. При таймауте или частичном успехе сначала перечитайте объект.

### Jira и Support

```sh
jwu -W demo issue create --project DEMO --summary "Добавить экспорт CSV" --dry-run --json
jwu -W demo comment DEMO-12 --text "Проверен экспорт с фильтрами." --dry-run
```

- **Создание.** `jwu_issue_create_meta` показывает типы и обязательность полей.
  Для `--custom-fields` подставьте ID своего проекта, например
  `{"customfield_101":"reviewer","customfield_102":"DEMO-12"}`.
  В `jwu_issue_create_preview` или CLI сверьте `check.server`, `fields`
  и `check.problems`. Jira может применять дополнительные правила.
  После согласия используйте `--yes --expected-plan PLAN_ID` без `--dry-run`
  или `jwu_issue_create` с `dry_run=false` и `expected_plan` из `check.plan_id`.
- **Комментарий.** В `jwu_comment_preview` проверьте `client_facing`.
  В Support текст увидит клиент. Для отправки ему нужны `--to-client` в CLI
  или `client_facing=true` в `jwu_comment` с `dry_run=false`.
- **Вложения.** Удалите секреты, cookies и личные данные из логов, HAR и снимков.
  В `jwu_issue_attach_preview` сверьте имена, размеры, SHA-256 и аудиторию.
  Для `jwu_issue_attach` после согласия нужны `dry_run=false` и `expected_plan`
  из `plan_id`. Файлы увидят все с доступом к задаче, включая клиента в Support.
  Удалить задачу или вложение через Jwu нельзя.
- **Изменения.** Для полей, связей и переходов есть `issue edit`, `issue link`,
  `issue transition`. Сначала проверьте доступные переходы и условия проекта.
  Править и удалять можно свои комментарии: `comment-edit`, `comment-delete`.

### Создать PR и назначить ревьюеров

Для уже отправленной ветки можно подготовить PR по журналу работы:

```sh
jwu -W demo pr-create --project DEMO --repo app --from export-csv --to main --from-job 7 --dry-run
```

В `jwu_pr_create_preview` явно укажите `source` и `target`. Проверьте заголовок,
описание и ревьюеров. После согласия передайте `plan_id` как `expected_plan`
в `jwu_pr_create`. Для назначенной работы с `from_job` нужен исходный
`lifecycle_token`. При `job_linked=false` **PR уже создан**. Проверьте ссылку
и привязку работы, не повторяйте создание. Для правки заголовка и описания
есть `pr-edit`.

Превью смены ревьюеров своего открытого PR в Bitbucket:

```sh
jwu -W demo pr-reviewers 42 --project DEMO --repo app --add alice --remove bob --json
```

Сверьте логины, состав до и после, HEAD и версию PR. Для применения добавьте
`--yes --expected-plan PLAN_ID`. В MCP используйте `jwu_pr_reviewers_preview`,
затем `jwu_pr_reviewers` с теми же списками, `dry_run=false`, `user_approved=true`
и `expected_plan` из `plan_id`. При изменениях повторите превью.
`response_uncertain` означает, что результат отправки неизвестен, даже если
при повторном чтении состав совпал. Не повторяйте запрос автоматически.

### Комментарии и статус ревью

Для комментария на строку возьмите правый номер из `pr --diff --numbered`.
Для удалённой строки укажите `--side FROM` и левый номер. Пример превью:

```sh
jwu -W demo pr-comment 42 --project DEMO --repo app --path src/export.py --line 18 \
  --text "Как обрабатывается пустая таблица?" --dry-run
```

При отправке Jwu сверяет строку с diff. Если `anchored=false`, проверьте,
где появился комментарий. Для ответа в обсуждении используйте `--reply-to ID`.
В Bitbucket `pr-task` позволяет вести задачи на комментариях: `list`, `add`,
`done`, `reopen`, `edit`, `delete`. Текст задачи — до 10 слов. Без `--comment`
при создании задачи появится и новый комментарий.

В MCP перед согласованием комментария или статуса (`approve`, `needs-work`,
`unapprove`) получите HEAD через `jwu_pr_head`. Передайте `expected_head`,
`user_approved=true` и точный адрес PR в `jwu_pr_comment` или `jwu_pr_review`.
Для правки и удаления своего комментария дополнительно нужны `jwu_pr_comment_preview`
и `expected_plan` из `plan_id`. При смене ревизии проверьте выводы заново.
Решения по находкам можно сохранить в [истории ревью](review-history.md).

## Записать время в Jira

Проверьте дату, часовой пояс и уже записанное время. Для просмотра цепочки
без отправки используйте `--json` без `--yes`:

```sh
jwu -W demo worklogs --on 2026-04-15 --json
jwu -W demo worklog-chain --on 2026-04-15 --tz UTC --start 10:00 \
  --item "DEMO-12|1h|Проверка экспорта" \
  --item "DEMO-15|30m|Ревью" --json
```

Второй интервал начнётся в 11:00. Для перерыва начните отдельную цепочку.
`worklog-tz` задаёт пояс воркспейса. В MCP для чтения пояса есть `jwu_worklog_zone`,
для проверки плана — `jwu_worklog_preview`. Сверьте пересечения, тексты и итог.
Перед согласованной записью перечитайте день. После неё проверьте `written`,
`checks` и записи в Jira. Jwu сам дочитывает страницы ворклогов каждой задачи
и принимает полный список, если сервер вернул его сразу. Сводка дня показывает
пропуски в `_warnings`. Цепочка проверяет только задействованные трекеры
(`checked_sources`). При ошибке любого из них запись не начинается.
Перед подтверждением проверьте `failed` и `checks` для всех строк.
При ошибке цепочка останавливается. Если соединение не установлено (`not_sent`)
или Jira отклонила запись (`rejected`), исправьте причину и заново согласуйте
оставшиеся интервалы. При потере ответа сначала
сверьте результат в Jira. `--reconcile-id`
позволяет подтвердить локально ID одной неоднозначной записи без новой отправки.
Правка или удаление своего ворклога (`worklog-edit`, `worklog-delete`)
не сдвигает соседние интервалы.
