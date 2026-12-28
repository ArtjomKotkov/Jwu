import { indexSamples } from './index-samples.js'
function createDemo() {
  const spaces = [
    [
      'Atlas',
      'Разработка',
      'blue',
      '~/Projects/atlas',
      'mini-dev',
      'atlas-dev',
      56,
      'Commit разрешён · push по согласованию',
      'Поиск в истории',
      'Фильтры по датам',
      'Индексация писем',
      'Выдача результатов',
      'Версия схемы',
      'Страница поиска',
      'История запросов',
    ],
    [
      'Orbit',
      'Тестовый стенд',
      'purple',
      '/srv/orbit',
      'stage-02',
      'orbit-ci',
      26,
      'Commit и push по согласованию',
      'Новый клиент',
      'Обновление SDK',
      'Проверка токенов',
      'Синхронизация сессий',
      'Редактор профиля',
      'Миграция API',
      'Авторизация',
    ],
    [
      'Studio',
      'На этом компьютере',
      'green',
      '~/Studio',
      'Локально',
      'studio-user',
      12,
      'Commit разрешён · push запрещён',
      'Экспорт отчёта',
      'Обработка CSV',
      'Импорт таблиц',
      'Выбор периода',
      'Шаблоны писем',
      'Печать отчёта',
      'Формат дат',
    ],
  ]
  let w = 0,
    s = spaces[0]
  const key = (i) => s[0].slice(0, 2).toUpperCase() + '-' + (42 + w * 10 - i)
  const people = ['Анна', 'Михаил', 'Лена', 'Денис'],
    stages = [2, 1, 2, 0, 0, 3, 1, 0, 0, 2]
  spaces.forEach((space, i) => {
    space[17] = ['Сброс фильтра при возврате', 'Повторный вход после выхода', 'Пустой файл при экспорте'][i]
  })
  const queues = [
    ['Моё ревью', 'purple', [2], 'Проверить изменения и подготовить замечания к PR'],
    ['Задачи', 'blue', [3, 4], 'Разобрать задачу и подготовить план'],
    ['Конфликты и CI', 'red', [6], 'Разобрать конфликт и причину падения CI'],
    ['Сборки', 'orange', [1], 'Проверить последний коммит и подготовить запуск CI'],
    ['Правки', 'orange', [0], 'Разобрать замечания ревьюеров и подготовить исправления'],
    ['Дефекты QA', 'red', [9], 'Воспроизвести возврат QA и подготовить исправление'],
    ['Демо', 'green', [5], 'Проверить стенд и подготовить сценарий показа'],
  ]
  const queueFor = (i) => queues.find((q) => q[2].includes(i))
  const queueNote = (i) =>
    ({
      2: ['Ждёт моего ревью', '+4 −1 · 2 файла · обновлён 12 мин назад'],
      3: ['Срок сегодня', 'Завершить реализацию и подготовить PR'],
      4: ['Срок завтра', 'Уточнить формат данных перед разработкой'],
      6: ['Конфликт · 2 файла', `feature/${key(i)} → main · упали тесты Chromium`],
      1: ['Нет сборки', 'Последний коммит 4fc18b2 · в очереди CI нет запуска'],
      0: ['Needs Work · Игорь', 'Проверить границу периода. Осталось 2 замечания.'],
      9: [
        'Возврат QA · Лена',
        [
          'После возврата из диалога сбрасываются выбранные даты.',
          'После выхода старый токен остаётся активным.',
          'В загруженном CSV отсутствуют строки.',
        ][w],
      ],
      5: ['Готово к показу', `Стенд ${s[0]}-QA · показать сегодня`],
    })[i]
  const syncTimes = ['14:31', '13:48', '14:29']
  const requests = [
    {
      w: 1,
      t: 'Push · feature/client',
      body: 'Отправить 1 коммит в orbit/feature/client. Ветка main не изменится.',
      time: '14:27',
      until: '15:00',
    },
    {
      w: 0,
      t: 'Публикация ревью · PR #84',
      body: 'Отправить комментарий: «Проверил поиск по датам. Добавьте тест для пустой выдачи».',
      time: '14:21',
      until: '14:55',
    },
    {
      w: 2,
      t: 'Commit · export/csv',
      body: 'Создать локальный коммит «Добавить формат CSV».',
      time: '12:05',
      decision: 'Разрешено',
      result: 'Исполнено',
      via: 'Telegram',
    },
  ]
  const shared = [
    'Не показывать ключи и токены в журнале.',
    'Запрещён прямой push в main.',
    'Перед публикацией показать точный текст.',
  ]
  function builds(i) {
    const names = [
      'unit',
      'e2e-chromium',
      'e2e-serial-visitor',
      'e2e-serial-shared',
      'e2e-serial-rest',
      'support-gate-e2e',
      'preflight',
      'lint',
      'Нейроревью',
    ]
    return names.map((n, j) => ({
      name: j === 8 ? n : s[0].toLowerCase() + '-pr-' + n,
      ai: j === 8,
      v: ((i === 0 || i === 6) && j === 1) || (i === 8 && j === 8) ? 1 : 0,
    }))
  }
  const allJobs = [0, 2, 5, 6, 7],
    taskId = (j) => (j >= 10 ? j % 10 : j === 7 ? 0 : j),
    jobName = (j) =>
      j >= 10
        ? queueFor(taskId(j))[0] + ' · ' + s[8 + taskId(j)]
        : j === 7
          ? 'Подготовка тестовых данных'
          : s[8 + j],
    planIds = (j) => (j >= 10 ? [] : j === 0 ? [0, 1] : [j % 2])
  const jobStatus = [
      'Проверка',
      'В работе',
      'Пауза',
      'В работе',
      'В работе',
      'Завершена',
      'В работе',
      'Завершена',
    ],
    jobColor = ['orange', 'blue', 'purple', 'blue', 'blue', 'green', 'blue', 'green']
  for (let j = 10; j < 20; j++) {
    jobStatus[j] = 'В работе'
    jobColor[j] = 'blue'
  }
  const marks = spaces.map(() => [
    [true, true, false, false, false],
    [true, false, false, false, false],
  ])
  const workspaces = spaces.map(([name], i) => ({ id: name.toLowerCase(), name, index: indexSamples[i] }))
  return {
    workspaces,
    select(index) {
      w = index
      s = spaces[index]
    },
    spaces,
    people,
    stages,
    queues,
    queueFor,
    queueNote,
    syncTimes,
    requests,
    shared,
    builds,
    allJobs,
    taskId,
    jobName,
    planIds,
    jobStatus,
    jobColor,
    marks,
  }
}
export const demo = createDemo()
