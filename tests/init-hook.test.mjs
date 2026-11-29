import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, existsSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import test from "node:test";

import {
  buildInitPresentation,
  registerMorningV2ShadowHooks,
  runInitTurn,
} from "../plugin/hook-adapter.mjs";


const ROOT = resolve(import.meta.dirname, "..");
const NORMALIZER = join(ROOT, "plugin", "normalizer.py");

function setup(overrides = {}) {
  const directory = mkdtempSync(join(tmpdir(), "polaris-init-hook-"));
  const stateDir = join(directory, "state", "morning");
  mkdirSync(stateDir, { recursive: true });
  const handlers = new Map();
  const api = {
    on(name, handler, options) {
      handlers.set(name, { handler, options });
    },
  };
  const options = {
    mode: "live",
    stateRoot: stateDir,
    normalizerPath: NORMALIZER,
    nowIso: "2026-11-30T08:10:00+08:00",
    ...overrides,
  };
  registerMorningV2ShadowHooks(api, options);
  const ctx = { workspaceDir: directory, sessionKey: "agent:main:feishu:direct:test", trigger: "user" };
  return { directory, stateDir, handlers, options, ctx };
}

test("init trigger word routes through init engine and injects coach prompt", async () => {
  const { handlers, ctx } = setup();
  const before = handlers.get("before_prompt_build").handler;
  const out = await before({ prompt: "初始化" }, ctx);
  assert.ok(out?.prependContext?.includes("教练初始化"), "必须注入教练初始化提示词");
  assert.ok(out.prependContext.includes("第 1/4 步"));
});

test("init command injects step-specific coach prompt", async () => {
  const { handlers, ctx } = setup();
  const before = handlers.get("before_prompt_build").handler;
  const out = await before({ prompt: "初始化·示例目标" }, ctx);
  assert.ok(out?.prependContext?.includes("示例"), "示例目标口令应注入展示示例的教练要求");
});

test("init session mid-talk keeps coach context and stays out of morning flow", async () => {
  const { handlers, ctx, stateDir } = setup();
  const before = handlers.get("before_prompt_build").handler;
  await before({ prompt: "初始化" }, ctx);
  const out = await before({ prompt: "我最近主要想把业绩做上去" }, ctx);
  assert.ok(out?.prependContext?.includes("初始化会话中"), "自然语言轮应注入初始化教练上下文");
  // 与三件事流程互不抢话：无三件事状态文件时不产生晨间注入
  const todayPath = join(stateDir, "2026-11-30-morning.json");
  assert.ok(!existsSync(todayPath), "初始化不得创建三件事状态文件");
});

test("init decline stops the session prompts", async () => {
  const { handlers, ctx } = setup();
  const before = handlers.get("before_prompt_build").handler;
  await before({ prompt: "初始化" }, ctx);
  await before({ prompt: "初始化·暂不" }, ctx);
  const out = await before({ prompt: "今天天气怎么样" }, ctx);
  assert.equal(out?.prependContext, undefined, "拒绝后不再注入初始化上下文");
});

test("runInitTurn completes flow and writes GOALS.md under workspace", () => {
  const { directory, stateDir } = setup();
  const opts = { mode: "live", stateRoot: stateDir, normalizerPath: NORMALIZER };
  runInitTurn("初始化", opts, { workspaceDir: directory });
  runInitTurn("初始化·示例目标", opts, { workspaceDir: directory });
  runInitTurn("初始化·选模式②", opts, { workspaceDir: directory });
  runInitTurn("初始化·早晚双时段", opts, { workspaceDir: directory });
  const final = runInitTurn("确认生成", opts, { workspaceDir: directory });
  assert.equal(final.completed, true);
  const goals = join(directory, "GOALS.md");
  assert.ok(existsSync(goals), "GOALS.md 必须写在工作区根");
  assert.ok(readFileSync(goals, "utf-8").includes("# 🎯 核心目标与身份北极星"));
});

test("buildInitPresentation buttons follow command spec for every step", () => {
  for (const step of [1, 2, 3, 4]) {
    const card = buildInitPresentation(step);
    const buttons = card.blocks.flatMap((b) => (b.type === "actions" ? b.buttons : []));
    assert.ok(buttons.length >= 2 && buttons.length <= 4);
    for (const b of buttons) {
      assert.equal(b.action.type, "command");
      assert.ok(b.label.length <= 40);
    }
  }
});
