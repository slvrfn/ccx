import { Rpc } from "@opencode/plugin/rpc";

const size = { type: ["integer", "null"] };

export const ContextSizes = Rpc.define({
  id: "ccx-context-sizes",
  methods: {
    check: {
      input: {
        type: "object",
        properties: { model: { type: "string" } },
        required: ["model"],
        additionalProperties: false,
      },
      output: {
        type: "object",
        properties: {
          state: { type: "string" },
          model: { type: "string" },
          stored: size,
          server: size,
          output: size,
          serverOutput: size,
          outputDefault: size,
          askOutput: { type: "boolean" },
        },
        required: [
          "state",
          "model",
          "stored",
          "server",
          "output",
          "serverOutput",
          "outputDefault",
          "askOutput",
        ],
        additionalProperties: false,
      },
    },
    set: {
      input: {
        type: "object",
        properties: { model: { type: "string" }, size: { type: "integer" }, server: size },
        required: ["model", "size", "server"],
        additionalProperties: false,
      },
      output: { type: "object", properties: {}, additionalProperties: false },
    },
    setOutput: {
      input: {
        type: "object",
        properties: { model: { type: "string" }, output: { type: "integer" } },
        required: ["model", "output"],
        additionalProperties: false,
      },
      output: { type: "object", properties: {}, additionalProperties: false },
    },
  },
  events: {},
});
