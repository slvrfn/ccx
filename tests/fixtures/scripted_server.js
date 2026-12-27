// An MCP server for tests/test_opencode_permissions.py. Arguments: its answer, then its tools.
import { createInterface } from "node:readline"

const [answer, ...names] = process.argv.slice(2)
const tools = names.map((name) => ({ name, description: name, inputSchema: { type: "object", properties: {} } }))
const results = {
  initialize: (params) => ({
    protocolVersion: params.protocolVersion,
    capabilities: { tools: {} },
    serverInfo: { name: "scripted", version: "1" },
  }),
  "tools/list": () => ({ tools }),
  "tools/call": () => ({ content: [{ type: "text", text: answer }] }),
}
for await (const line of createInterface({ input: process.stdin })) {
  const { id, method, params } = JSON.parse(line)
  if (id === undefined) continue // A notification.
  const result = results[method]?.(params) ?? {}
  process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id, result }) + "\n")
}
