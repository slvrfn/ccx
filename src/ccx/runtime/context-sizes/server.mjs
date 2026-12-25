// Applies stored and server-reported context sizes to the models of the ccx inference endpoint.
import { Plugin } from "@opencode/plugin";
import { ContextSizes } from "./rpc.mjs";
import { check, modelLimit, readStore, setOutput, setSize } from "./sizes.mjs";

const PROVIDER = "ccx";

export default Plugin.define({
  id: "ccx-context-sizes",
  async setup(ctx) {
    let store = readStore();
    const reload = async () => {
      store = readStore();
      await ctx.model.reload();
    };
    await ctx.model.transform((editor) => {
      for (const { id } of [...editor.list(PROVIDER)]) {
        const limit = modelLimit(store.get(id), ctx.options?.limits?.[id]);
        if (limit) editor.update(PROVIDER, id, (model) => Object.assign(model.limit, limit));
      }
    });
    await ctx.rpc.register(ContextSizes, {
      check: async ({ model }) => {
        const before = store.get(model);
        const result = await check(model);
        // ccx open writes the same file from another process.
        const { stored, output } = result;
        if (stored !== (before?.size ?? null) || output !== (before?.output ?? null)) await reload();
        if (ctx.options?.ask) return result;
        // Many generic servers never report limits, so only Bifrost users are asked for them.
        return { ...result, state: result.state === "missing" ? "ok" : result.state, askOutput: false };
      },
      set: async ({ model, size, server }) => {
        setSize(model, size, server);
        await reload();
        return {};
      },
      setOutput: async ({ model, output }) => {
        setOutput(model, output);
        await reload();
        return {};
      },
    });
  },
});
