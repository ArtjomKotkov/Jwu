import { Plugin } from "@opencode/plugin"

const name = "set_session_goal"
const maximum = 4000

export default Plugin.define({
  id: "jwu.session-goal",
  async setup(ctx) {
    await ctx.tool.transform(editor => {
      editor.add({
        name,
        description: "Replace the current Build goal only at the user's explicit request. Confirm the exact plan and objective.",
        options: { codemode: false },
        input: {
          type: "object", additionalProperties: false, required: ["objective"],
          properties: { objective: { type: "string", minLength: 1, maxLength: maximum } },
        },
        async execute(input, { sessionID, agent, messageID, id, signal }) {
          if (agent !== "build") return { content: "Цель доступна только исполнителю Build." }
          const objective = (input as {objective: string}).objective.trim()
          if (!objective || objective.length > maximum || /^(pause|resume|clear)$/i.test(objective) ||
              /^(?:"[^]*"|'[^]*'|“[^]*”|‘[^]*’)$/.test(objective)) {
            return { content: "Укажите цель без внешних кавычек и управляющих команд." }
          }
          await ctx.permission.assert({
            sessionID, agent, source: { type: "tool", messageID, id }, action: name, resources: ["*"], save: [],
          })
          signal.throwIfAborted()
          const stop = new AbortController()
          const waiting = AbortSignal.any([signal, AbortSignal.timeout(300000), stop.signal])
          const form = await ctx.session.form.create({
            sessionID, title: "Согласовать план и цель Build?", metadata: { tool: { messageID, id } },
            fields: [{
              key: "decision", title: "Новая цель", description: objective, type: "string", required: true,
              options: [
                { value: "replace", label: "Согласовать и установить цель" },
                { value: "keep", label: "Не менять цель" },
              ],
            }],
          })
          let settled = false
          try {
            const events = ctx.event.subscribe({
              types: ["form.replied", "form.cancelled"], signal: waiting,
            })[Symbol.asyncIterator]()
            const next = () => events.next().catch(() => undefined)
            let pending = next()
            const state = async () => (await ctx.session.form.get({sessionID, formID: form.id})).state
            let decision = await state()
            while (decision.status === "pending" && !waiting.aborted) {
              const event = await pending
              if (!event || event.done) break
              pending = next()
              if (event.value.data.id === form.id && event.value.data.sessionID === sessionID) decision = await state()
            }
            settled = decision.status !== "pending"
            if (waiting.aborted || decision.status !== "answered" || decision.answer.decision !== "replace") {
              return { content: "Цель не изменена." }
            }
            await ctx.session.command({ sessionID, name: "goal", text: objective, delivery: "queue" }, {signal})
            return { content: "Команда установки цели передана в очередь. Проверьте результат перед повтором." }
          } finally {
            stop.abort()
            if (!settled) await ctx.session.form.cancel({sessionID, formID: form.id}).catch(() => {})
          }
        },
      })
    })
  },
})
