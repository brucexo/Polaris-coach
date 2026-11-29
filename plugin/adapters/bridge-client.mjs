import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { runNormalizer } from "../hook-adapter.mjs";

const ADAPTERS_DIR = dirname(fileURLToPath(import.meta.url));
export const CORE_NORMALIZER_PATH = resolve(ADAPTERS_DIR, "..", "normalizer.py");

export async function callCoreEngine(action, payload = {}, options = {}) {
  return runNormalizer(
    {
      ...payload,
      action,
    },
    {
      normalizerPath: CORE_NORMALIZER_PATH,
      ...options,
    },
  );
}

export function prepareTurn(payload, options) {
  return callCoreEngine("prepare", payload, options);
}

export function processTurn(payload, options) {
  return callCoreEngine("process", payload, options);
}

export function commitToolCall(payload, options) {
  return callCoreEngine("commit_tool", payload, options);
}

export function stripOutboundContract(content, options) {
  return callCoreEngine("strip", { content }, options);
}
