import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, existsSync, readFileSync } from "node:fs";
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
const OWNER = "owner-init-001";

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
    expectedSenderId: OWNER,
    ...overrides,
  };
  registerMorningV2ShadowHooks(api, options);
  // 主人：senderId 命中 expectedSenderId；非主人：陌生 senderId
  const ownerCtx = { workspaceDir: directory, sessionKey: `agent:main:feishu:direct:${OWNER}`, trigger: "user", senderId: OWNER };
  const strangerCtx = { workspaceDir: directory, sessionKey: "agent:main:feishu:direct:stranger-9", trigger: "user", senderId: "stranger-9" };
  return { directory, stateDir, handlers, options, ownerCtx, strangerCtx };
}

test("init trigger word routes through init engine and injects coach prompt", async () => {
  const { handlers, ownerCtx } = setup();
  const before = handlers.get("before_prompt_build").handler;
  const out = await before({ prompt: "初始化" }, ownerCtx);
  assert.ok(out?.prependContext?.includes("教练初始化"), "必须注入教练初始化提示词");
  assert.ok(out.prependContext.includes("第 1/4 步"));
});

test("init command injects step-specific coach prompt", async () => {
  const { handlers, ownerCtx } = setup();
  const before = handlers.get("before_prompt_build").handler;
  const out = await before({ prompt: "初始化·示例目标" }, ownerCtx);
  assert.ok(out?.prependContext?.includes("示例"), "示例目标口令应注入展示示例的教练要求");
});

test("init session mid-talk keeps coach context and stays out of morning flow", async () => {
  const { handlers, ownerCtx, stateDir } = setup();
  const before = handlers.get("before_prompt_build").handler;
  await before({ prompt: "初始化" }, ownerCtx);
  const out = await before({ prompt: "我最近主要想把业绩做上去" }, ownerCtx);
  assert.ok(out?.prependContext?.includes("初始化会话中"), "自然语言轮应注入初始化教练上下文");
  // 与三件事流程互不抢话：无三件事状态文件时不产生晨间注入
  const todayPath = join(stateDir, "2026-11-30-morning.json");
  assert.ok(!existsSync(todayPath), "初始化不得创建三件事状态文件");
});

test("init decline stops the session prompts", async () => {
  const { handlers, ownerCtx } = setup();
  const before = handlers.get("before_prompt_build").handler;
  await before({ prompt: "初始化" }, ownerCtx);
  await before({ prompt: "初始化·暂不" }, ownerCtx);
  const out = await before({ prompt: "今天天气怎么样" }, ownerCtx);
  assert.equal(out?.prependContext, undefined, "拒绝后不再注入初始化上下文");
});

test("stranger session cannot trigger or steer initialization", async () => {
  const { handlers, strangerCtx, stateDir } = setup();
  const before = handlers.get("before_prompt_build").handler;
  // 非主人说触发词：不推进状态机（不产生初始化状态文件）
  const trig = await before({ prompt: "初始化" }, strangerCtx);
  assert.equal(trig?.prependContext, undefined, "非主人触发词不应注入教练提示词");
  assert.ok(!existsSync(join(stateDir, "polaris-init.json")), "非主人触发不得创建初始化状态");
  // 非主人发口令：明确拒绝、不落入三件事证据
  const cmd = await before({ prompt: "初始化·示例目标" }, strangerCtx);
  assert.ok(cmd?.prependContext?.includes("不是主人会话"), "非主人口令应被明确拒绝");
  assert.ok(!existsSync(join(stateDir, "polaris-init.json")), "非主人口令不得创建初始化状态");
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
  assert.ok(readGoals(goals).includes("# 🎯 核心目标与身份北极星"));
});

function readGoals(path) { return readFileSync(path, "utf-8"); }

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
