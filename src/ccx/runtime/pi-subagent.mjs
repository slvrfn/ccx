import { Type } from "@earendil-works/pi-ai";
import { fileURLToPath } from "node:url";
import { join } from "node:path";

export default function registerSubagent(pi) {
  pi.registerTool({
    name: "subagent", label: "Research subagent",
    description: "Delegate a focused research or code review task to a fresh Pi session. Returns findings, not code changes.",
    parameters: Type.Object({ task: Type.String({ minLength: 1, maxLength: 16000 }) }),
    async execute(_id, { task }, signal, _update, ctx) {
      const result = await pi.exec("pi", [
        "--print", "--no-session", "--no-extensions", "-e", "builtin:mcp",
        "-e", fileURLToPath(new URL("./pi-context.mjs", import.meta.url)),
        "--model", "ccx/" + process.env.CCX_INFERENCE_MODEL,
        "--append-system-prompt", join(process.env.CCX_CONFIG_DIR || "/ccx-config", "CONTEXT.md"),
        "--tools", "read,grep,find,ls,mcp__claude_context__search_code,mcp__claude_context__get_indexing_status,mcp__graphify__*,mcp__web__web_search_exa",
        "Research task: " + task,
      ], { cwd: ctx.cwd, signal, timeout: 300000, maxBuffer: 128 * 1024 });
      if (result.code !== 0 || result.killed || !result.stdout.trim()) {
        throw new Error("Pi subagent failed: " + (result.stderr.trim().slice(-1000) || "no answer"));
      }
      return { content: [{ type: "text", text: result.stdout.trim().slice(0, 32000) }], details: {} };
    },
  });
}
