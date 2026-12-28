import { existsSync } from "node:fs"

const enabled = name => !existsSync(new URL(`../${name}.disabled`, import.meta.url))
const tasks = {
  "start-job": "impact", "continue-job": "impact", "review-pr": "callers",
  "review-queue": "callers", "job-review": "callers", "qa-triage": "tests",
  "build-failure": "tests", "task-branches": "impact", "close-job": "status",
  orchestrator: "delegate"
}

function guidance(task) {
  const mode = tasks[task]
  const exact = "Для точного поиска по исходникам используй grep и read без графа."
  const catalog = "В execute через search проверь пути и сигнатуры в каталоге: tools.jwu.jwu_resolve_workspace({directory:path}) для текущей папки, затем tools.jwu.jwu_graph с полученным workspace и абсолютным path. Если явно задан другой namespace, найди оба инструмента через search в нём и используй точные пути и сигнатуры из каталога."
  if (mode === "delegate") return `Передай исполнителю: ${exact} Для анализа зависимостей используй граф, сверь исходники. ${catalog} Сам не строй индекс.`
  if (mode === "status") return `При закрытии проверяй актуальность индекса только с mode:'status', без перестройки. ${catalog}`
  const revision = ["review-pr","review-queue"].includes(task)
    ? " Для каждого PR отдельно передай expected_head (полный точный SHA); без него пропусти граф." : ""
  return `${exact} Для анализа зависимостей и связанных тестов используй локальный граф. ${catalog} Передай mode:'${mode}', query — имя функции без модуля либо путь файла.${revision} Это локальный анализ без сети. Проверь результат по исходникам; при недоступности или неполноте используй обычный поиск. Для административных вопросов пропусти.`
}

// The upstream plugin owns mode selection and rendering. Only forward its
// instruction hooks. Never install competing PR, review or orchestration commands.
function codeRequest(event) {
  if (!["build", "plan"].includes(event.agent)) return false
  const last = event.messages?.findLast(m => m.role === "user")?.content
  const text = typeof last === "string" ? last : (last || []).map(p => p.text || "").join(" ")
  const coding = /jwu-(start-job|continue-job|review-pr|review-queue|job-review|qa-triage|build-failure|task-branches|close-job|orchestrator)|\b(code|bug|fix|test|tests|implement|implementation|debug|review|refactor|callers|dependencies|diff|PR)\b|реализ|исправ|доработ|разработ|код[аеуыом]?\b|тест|ошибк|зависимост|вызыв|вызов|ревью|сборк|регресс|метод|функци|класс|репозитор|архитектур|баг|рефактор|\.([jt]sx?|py|go|rs|java|kt|swift|sh)\b/iu
  if (/jwu-(todo|track-time|reportbot|duty|session-init)\b/i.test(text) && !/jwu-(start-job|continue-job|review-pr)/i.test(text)) return false
  return coding.test(text) || /(?:^|\s)код(?:а|е|у|ом)?(?:\s|[,.?!]|$)/iu.test(text)
}

export default {
  id: "jwu-local-code-context",
  async setup(ctx) {
    if (ctx.options?.ponytail !== false && !existsSync(new URL("./.adapter-only", import.meta.url))) {
      const ignore = { transform: async () => {} }
      try {
        const {default: ponytail} = await import("@dietrichgebert/ponytail")
        if (ponytail.id !== "ponytail") throw Error("Ponytail incompatible")
        const session = {hook: async (name, fn) => {
          if (name === "context") await ctx.session.hook(name, event => {
            if (enabled("ponytail") && !existsSync(new URL("./.adapter-only", import.meta.url)) && codeRequest(event)) return fn(event)
          })
        }}
        await ponytail.setup({ skill:ignore, command:ignore, session })
      } catch {
        console.warn("Jwu: Ponytail unavailable; using standard instructions")
      }
    }
    await ctx.session.hook("context", event => {
      if (!codeRequest(event)) return
      const content = event.messages.findLast(m=>m.role==="user").content
      const parts = Array.isArray(content) ? content.map(p=>p.text || "") : [content]
      const task = parts.map(t=>t.match(/^(?:<skill_content name="|@)jwu-([\w-]+)/)?.[1])
        .find(k=>Object.hasOwn(tasks,k))
      const graph = ctx.options?.graph !== false && enabled("graphify")
        ? guidance(task || "start-job") + " Для PR нужен полный expected_head, иначе только исходники и diff."
        : ""
      event.system.push({type:"text",text:`${graph} Jwu policies, user requirements, safety, tests and existing architecture take priority over brevity. Review unnecessary complexity as well as defects. Never automate PRs or delegation through Ponytail. Use Jwu for Git.`})
    })
  }
}
