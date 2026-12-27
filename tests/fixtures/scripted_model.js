// A model endpoint for tests/test_opencode_permissions.py. The user message is a script:
// {"id": "...", "calls": [{"name": "write", "input": {...}}]}. Each request answers with the next
// call. Every request is logged with its model, the results so far, its tools, and the text the model sees.
import { appendFileSync } from "node:fs"

const text = (content) =>
  typeof content === "string" ? content : (content ?? []).map((part) => part.text ?? "").join("")

const script = (messages) => {
  for (const message of messages.filter((item) => item.role === "user").toReversed()) {
    const found = text(message.content).match(/SCRIPT(\{.*\})END/s)
    if (found) return JSON.parse(found[1])
  }
}

const chunks = (delta, reason) =>
  [
    { choices: [{ index: 0, delta: { role: "assistant", ...delta }, finish_reason: null }] },
    { choices: [{ index: 0, delta: {}, finish_reason: reason }], usage: { prompt_tokens: 1, completion_tokens: 1, total_tokens: 2 } },
  ]
    .map((part) => `data: ${JSON.stringify({ id: "x", object: "chat.completion.chunk", created: 1, model: "listed-model", ...part })}\n\n`)
    .join("") + "data: [DONE]\n\n"

Bun.serve({
  port: Number(process.env.MODEL_PORT),
  idleTimeout: 60,
  async fetch(request) {
    if (!request.url.endsWith("/chat/completions")) return Response.json({ data: [{ id: "listed-model" }] })
    const { messages, tools = [], model } = await request.json()
    const plan = script(messages)
    const results = messages.filter((item) => item.role === "tool").map((item) => text(item.content))
    const call = tools.length ? plan?.calls[results.length] : undefined
    if (plan && tools.length) {
      const said = (role) => messages.filter((item) => item.role === role).map((item) => text(item.content)).join("\n")
      const entry = { id: plan.id, model, results, tools: tools.map((tool) => tool.function.name).sort(), system: said("system"), user: said("user") }
      appendFileSync(process.env.MODEL_LOG, JSON.stringify(entry) + "\n")
    }
    const body = call
      ? chunks({ tool_calls: [{ index: 0, id: `call_${plan.id}_${results.length}`, type: "function", function: { name: call.name, arguments: JSON.stringify(call.input) } }] }, "tool_calls")
      : chunks({ content: "done" }, "stop")
    return new Response(body, { headers: { "content-type": "text/event-stream" } })
  },
})
