import { readFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { definePluginEntry } from "openclaw/plugin-sdk/plugin-entry";
import { registerMorningV2ShadowHooks } from "./hook-adapter.mjs";


const OPENCLAW_CONFIG_PATH = process.env.OPENCLAW_CONFIG_PATH || join(homedir(), ".openclaw", "openclaw.json");
const PLUGIN_ID = "morning-main-agent-v2";

function readPluginConfig(): Record<string, unknown> {
  try {
    const cfg = JSON.parse(readFileSync(OPENCLAW_CONFIG_PATH, "utf8"));
    return cfg?.plugins?.entries?.[PLUGIN_ID]?.config ?? {};
  } catch {
    return {};
  }
}


export default definePluginEntry({
  id: PLUGIN_ID,
  name: "Morning Main Agent V2",
  description: "Main-Agent-owned morning loop with shadow and explicit live-pilot modes",
  configSchema: {
    type: "object",
    additionalProperties: false,
    properties: {
      mode: { type: "string", enum: ["shadow", "live"], default: "shadow" },
      stateRoot: { type: "string" },
      expectedSenderId: { type: "string" },
      settleScheduler: { type: "string", enum: ["cron", "off"], default: "cron" },
      safeWriterPath: { type: "string" },
      openclawCli: { type: "string" },
      normalizerTimeoutMs: { type: "integer", minimum: 100, maximum: 12000 },
      missingSlotReminderMs: { type: "integer", minimum: 1000, maximum: 3600000, default: 60000 },
      ackEnabled: { type: "boolean", default: true },
    },
  },
  register(api) {
    const config = readPluginConfig();
    // 2026-08-24 修复④：默认值与 configSchema 对齐为 "shadow"。
    // 旧版硬编码 mode:"live"，配置丢失时安全网（影子模式）静默消失。
    registerMorningV2ShadowHooks(api, {
      mode: "shadow",
      settleScheduler: "cron",
      ackEnabled: true,
      ...config,
    });
  },
});
