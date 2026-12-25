// Checks the selected model's limits at startup and whenever the model changes, and adds /limits.
import { Plugin } from "@opencode/plugin/tui";
import { createEffect, createRoot } from "solid-js";
import { ContextSizes } from "./rpc.mjs";
import { modelLimit, validOutput, validSize } from "./sizes.mjs";

const PROVIDER = "ccx";
const TITLE = "Context size";
const tokens = (size) => `${size.toLocaleString("en-US")} tokens`;

export default Plugin.define({
  id: "ccx-context-sizes.tui",
  setup(context) {
    const rpc = context.client.rpc(ContextSizes);
    const at = () =>
      context.location ? { location: { directory: context.location.directory } } : undefined;
    const toast = (message, variant) => context.ui.toast.show({ title: TITLE, message, variant });

    async function save(model, size, server) {
      await rpc.set({ model, size, server }, at());
      toast(`${model} now uses ${tokens(size)}.`, "success");
    }

    async function confirm({ model, stored, server }) {
      toast(`${model}: the stored size differs from the server's.`, "warning");
      const risk = stored > server ? " Long requests may fail if you keep the stored size." : "";
      const useServer = await context.ui.dialog.confirm({
        title: "Context size differs",
        message: `${model}: ccx stored ${tokens(stored)}, but the server reports ${tokens(server)}.${risk}`,
        label: { confirm: `Use server (${server})`, cancel: `Keep stored (${stored})` },
      });
      // Dismissed: keep the stored size, and ask again at the next check.
      if (useServer !== undefined) await save(model, useServer ? server : stored, server);
    }

    /** Ask for a number until it is valid; undefined if dismissed. */
    async function askNumber(title, description, value, valid, hint) {
      let text = description;
      let current = value ? String(value) : undefined;
      for (;;) {
        const answer = await context.ui.dialog.prompt({ title, description: text, value: current });
        if (answer === undefined) return undefined;
        const number = Number(answer.trim().replaceAll(",", ""));
        if (valid(number)) return number;
        text = `${hint} ${description}`;
        current = answer;
      }
    }

    const askContext = (description, value) =>
      askNumber(TITLE, description, value, validSize, "Enter a positive whole number.");

    async function askOutput(model, size, description, value) {
      const output = await askNumber(
        "Output limit",
        description,
        value,
        (number) => validOutput(number, size),
        `Enter a positive whole number below the context size (${size}).`,
      );
      if (output === undefined) return;
      await rpc.setOutput({ model, output }, at());
      toast(`${model} now writes up to ${tokens(output)}.`, "success");
    }

    async function check(model) {
      let result = await rpc.check({ model }, at());
      if (result.state === "kept")
        toast(
          `${model} uses the stored ${tokens(result.stored)}; the server reports ${tokens(result.server)}.`,
          "info",
        );
      if (result.state === "mismatch" || result.state === "missing") {
        if (result.state === "mismatch") await confirm(result);
        else {
          const size = await askContext(
            `The server reports no context size for ${model}. Enter its size in tokens.`,
          );
          if (size !== undefined) await save(model, size, null);
        }
        result = await rpc.check({ model }, at());
      }
      if (result.askOutput)
        await askOutput(
          model,
          result.stored,
          `The server reports no output limit for ${model}. Accept or change the default, in tokens.`,
          result.outputDefault,
        );
    }

    async function edit(model) {
      const { stored, server, output, serverOutput } = await rpc.check({ model }, at());
      const reported = (value) =>
        value ? `The server reports ${tokens(value)}.` : "The server reports none.";
      const size = await askContext(
        `Context size for ${model}, in tokens. ${reported(server)}`,
        stored ?? server,
      );
      if (size === undefined) return;
      await save(model, size, server);
      await askOutput(
        model,
        size,
        `Output limit for ${model}, in tokens. ${reported(serverOutput)}`,
        modelLimit({ size, output }, { output: serverOutput }).output,
      );
    }

    let last;
    let queue = Promise.resolve();
    // One at a time, so that dialogs never replace each other.
    const enqueue = (action, model) => {
      queue = queue
        .then(() => action(model))
        .catch((error) => toast(`Limits of ${model}: ${error?.message ?? error}`, "error"));
    };

    // Called in setup itself: OpenCode needs that owner. Typing a slash command leaves the base mode.
    context.keymap.layer(() => ({
      mode: "global",
      commands: [
        {
          id: "ccx.limits",
          title: "Set model limits",
          description: "Change the context size and output limit of the selected model",
          group: "ccx",
          palette: true,
          slash: { name: "limits" },
          run: () => {
            const selected = context.ui.model.current();
            if (selected?.providerID === PROVIDER) enqueue(edit, selected.modelID);
            else toast("Select a model of the ccx inference endpoint first.", "warning");
          },
        },
      ],
    }));

    return createRoot((dispose) => {
      createEffect(() => {
        const selected = context.ui.model.current();
        const key = selected && `${selected.providerID}/${selected.modelID}`;
        if (!key || key === last) return;
        last = key;
        if (selected.providerID !== PROVIDER) return;
        enqueue(check, selected.modelID);
      });
      return dispose;
    });
  },
});
