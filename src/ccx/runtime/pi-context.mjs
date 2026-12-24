// Loaded explicitly by ccx in both main and delegated Pi sessions.
import { readFileSync } from "node:fs";
import { join } from "node:path";

export default function registerContext(pi) {
  const model = process.env.CCX_INFERENCE_MODEL;
  pi.registerProvider("ccx", {
    name: "CCX inference", api: "openai-completions",
    baseUrl: process.env.CCX_INFERENCE_BASE_URL, apiKey: "$CCX_INFERENCE_API_KEY",
    models: [{
      type: "chat", id: model, name: model, reasoning: false, input: ["text"],
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
      contextWindow: 32768, maxTokens: 4096,
    }],
  });
  const dir = process.env.CCX_CONFIG_DIR || "/ccx-config";
  const servers = JSON.parse(readFileSync(join(dir, "pi-servers.json"), "utf8"));
  for (const [name, config] of Object.entries(servers)) pi.registerMcpServer(name, config);
}
