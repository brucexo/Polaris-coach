import { readFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { definePluginEntry } from "openclaw/plugin-sdk/plugin-entry";
import { registerMorningV2ShadowHooks } from "./hook-adapter.mjs";


const MODULE_DIR = dirname(fileURLToPath(import.meta.url));
const MANIFEST = JSON.parse(readFileSync(join(MODULE_DIR, "openclaw.plugin.json"), "utf8"));
const OPENCLAW_CONFIG_PATH = process.env.OPENCLAW_CONFIG_PATH || join(homedir(), ".openclaw", "openclaw.json");
const PLUGIN_ID = MANIFEST.id || "morning-main-agent-v2";

function readFallbackPluginConfig(configPath = OPENCLAW_CONFIG_PATH): Record<string, unknown> {
  try {
    const cfg = JSON.parse(readFileSync(configPath, "utf8"));
    return cfg?.plugins?.entries?.[PLUGIN_ID]?.config ?? {};
  } catch {
    return {};
  }
}

export function resolvePluginConfig(api?: {
  pluginConfig?: Record<string, unknown>;
  config?: Record<string, any>;
}): Record<string, unknown> {
  if (api?.pluginConfig && typeof api.pluginConfig === "object") {
    if (Object.keys(api.pluginConfig).length > 0 || !process.env.OPENCLAW_CONFIG_PATH) {
      return api.pluginConfig;
    }
    return { ...readFallbackPluginConfig(process.env.OPENCLAW_CONFIG_PATH), ...api.pluginConfig };
  }
  const fromHostConfig = api?.config?.plugins?.entries?.[PLUGIN_ID]?.config;
  if (fromHostConfig && typeof fromHostConfig === "object") {
    return fromHostConfig;
  }
  return readFallbackPluginConfig();
}


export default definePluginEntry({
  id: PLUGIN_ID,
  name: MANIFEST.name,
  description: MANIFEST.description,
  configSchema: MANIFEST.configSchema,
  register(api) {
    const config = resolvePluginConfig(api);
    // 2026-08-24 修复④：默认值与 openclaw.plugin.json configSchema 单一真相源对齐。
    registerMorningV2ShadowHooks(api, {
      mode: MANIFEST.configSchema?.properties?.mode?.default ?? "shadow",
      settleScheduler: MANIFEST.configSchema?.properties?.settleScheduler?.default ?? "cron",
      ackEnabled: MANIFEST.configSchema?.properties?.ackEnabled?.default ?? true,
      ...config,
    });
  },
});
