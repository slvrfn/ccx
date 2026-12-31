// Stored context sizes and output limits, and their comparison with the inference server. Used by the OpenCode
// plugin in this directory and, as a command, by `ccx open`:
//   node sizes.mjs check MODEL
//   node sizes.mjs set MODEL SIZE [SERVER_SIZE]
//   node sizes.mjs set-output MODEL TOKENS
import { mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const TIMEOUT_MS = 10_000;
const PAGE_SIZE = 200;
const MAX_PAGES = 50;
const DEFAULT_OUTPUT = 32_000; // also OpenCode's own default
const MAXIMUM = 1_000_000_000;
// Bifrost and OpenRouter, OpenAI-format gateways, and vLLM use different names.
const FIELDS = ["max_input_tokens", "context_length", "context_window", "max_model_len"];

export const validSize = (value) => Number.isInteger(value) && value > 0 && value <= MAXIMUM;

/** An output limit that a user may choose: it must leave room for input. */
export const validOutput = (output, context) => validSize(output) && output < context;

/**
 * Limits for OpenCode; undefined if no context size is known. The stored entry comes first, then
 * the server's values, then a default. Only a limit that the user chose may exceed half the context.
 */
export function modelLimit(stored, server) {
  const context = [stored?.size, server?.context].find(validSize);
  if (!context) return undefined;
  if (validOutput(stored?.output, context)) return { context, output: stored.output };
  const output = validSize(server?.output) ? server.output : DEFAULT_OUTPUT;
  return { context, output: Math.min(output, Math.max(1, Math.floor(context / 2))) };
}

const storeFile = () =>
  process.env.CCX_CONTEXT_SIZES || join(homedir(), ".ccx", "context-sizes.json");

/**
 * Map of model ID to { size, server, output }: the context size in use, the server value it was
 * set against, and the output limit if the user chose one.
 */
export function readStore() {
  const store = new Map();
  try {
    for (const [model, entry] of Object.entries(JSON.parse(readFileSync(storeFile(), "utf8")))) {
      if (validSize(entry?.size))
        store.set(model, {
          size: entry.size,
          server: validSize(entry.server) ? entry.server : null,
          ...(validSize(entry.output) ? { output: entry.output } : {}),
        });
    }
  } catch {
    // Missing or damaged: the next check records or asks again.
  }
  return store;
}

function writeEntry(model, entry) {
  const store = readStore().set(model, entry);
  const file = storeFile();
  mkdirSync(dirname(file), { recursive: true });
  const temporary = `${file}.${process.pid}.tmp`;
  writeFileSync(temporary, JSON.stringify(Object.fromEntries(store), null, 2) + "\n", { mode: 0o600 });
  renameSync(temporary, file);
}

/** Without a server value, the one from the last confirmation stays. */
export function setSize(model, size, server = null) {
  if (!validSize(size)) throw new Error("The context size must be a positive whole number.");
  const entry = readStore().get(model);
  writeEntry(model, { ...entry, size, server: validSize(server) ? server : (entry?.server ?? null) });
}

export function setOutput(model, output) {
  const entry = readStore().get(model);
  if (!entry) throw new Error("Set the context size first.");
  if (!validOutput(output, entry.size))
    throw new Error("The output limit must be a positive whole number below the context size.");
  writeEntry(model, { ...entry, output });
}

async function modelPage(path, accept) {
  const response = await fetch(new URL(path, process.env.CCX_INFERENCE_BASE_URL), {
    headers: { Authorization: `Bearer ${process.env.CCX_INFERENCE_API_KEY}` },
    signal: AbortSignal.timeout(TIMEOUT_MS),
  });
  if (response.status >= 500) throw new Error("unreachable");
  const body = response.ok ? await response.json().catch(() => undefined) : undefined;
  return Array.isArray(body?.data) && accept(body) ? body : undefined;
}

/** The limits the server reports now, null for each it leaves out; undefined if unreachable. */
export async function serverLimits(model) {
  try {
    // As in src/ccx/network/models.py: Bifrost's own list, through its gateway route, or the generic one.
    const native = `/bifrost/v1/models?page_size=${PAGE_SIZE}`;
    const isBifrost = (body) => body.extra_fields !== null && typeof body.extra_fields === "object";
    let page = (await modelPage(native, isBifrost)) ?? (await modelPage("/v1/models", () => true));
    for (let count = 1; page; count++) {
      const entry = page.data.find((item) => item?.id === model);
      const token = isBifrost(page) && page.next_page_token;
      if (entry || !token || count >= MAX_PAGES)
        return {
          context: FIELDS.map((field) => entry?.[field]).find(validSize) ?? null,
          output: validSize(entry?.max_output_tokens) ? entry.max_output_tokens : null,
        };
      page = await modelPage(`${native}&page_token=${encodeURIComponent(token)}`, isBifrost);
    }
  } catch {
    // Unreachable.
  }
  return undefined;
}

/**
 * Compare the stored size with the server. States:
 *   ok        nothing to decide (a first server value is stored without a question)
 *   kept      the sizes differ, and the user already chose the stored one for this server value
 *   mismatch  the sizes differ, and the user must confirm one
 *   missing   neither side knows a size
 *
 * The result also has the user's output limit, the server's, and the default. askOutput is set if
 * neither the user nor the server gave one. The context size comes first: the default depends on it.
 */
export async function check(model) {
  const limits = await serverLimits(model);
  const server = limits?.context ?? null;
  let entry = readStore().get(model);
  let state = "ok";
  if (server === null) {
    if (limits && !entry) state = "missing";
  } else if (!entry) {
    setSize(model, server, server);
    entry = { size: server, server };
  } else if (entry.size !== server) {
    state = entry.server === server ? "kept" : "mismatch";
  } else if (entry.server !== server) {
    setSize(model, server, server);
  }
  const serverOutput = limits?.output ?? null;
  const outputDefault = modelLimit({ size: entry?.size })?.output ?? null;
  return {
    state,
    model,
    stored: entry?.size ?? null,
    server,
    output: entry?.output ?? null,
    serverOutput,
    outputDefault,
    askOutput:
      Boolean(limits) &&
      (state === "ok" || state === "kept") &&
      serverOutput === null &&
      entry?.output === undefined &&
      validOutput(outputDefault, entry?.size),
  };
}

if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) {
  const [command, model, size, server] = process.argv.slice(2);
  if (command === "check" && model) console.log(JSON.stringify(await check(model)));
  else if (command === "set" && model) setSize(model, Number(size), server ? Number(server) : null);
  else if (command === "set-output" && model) setOutput(model, Number(size));
  else {
    console.error("usage: sizes.mjs check MODEL | set MODEL SIZE [SERVER_SIZE] | set-output MODEL TOKENS");
    process.exit(2);
  }
}
