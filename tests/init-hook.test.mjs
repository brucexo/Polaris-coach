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
    const buttons = card.blocks.flatMap((b) => (b.type === "buttons" ? b.buttons : []));
    assert.ok(buttons.length >= 2 && buttons.length <= 4);
    for (const b of buttons) {
      assert.equal(b.action.type, "command");
      assert.ok(b.label.length <= 40);
    }
  }
});

test("before_agent_reply answers init trigger directly with card, skipping the model", async () => {
  const { handlers, ownerCtx, stateDir } = setup();
  const reply = handlers.get("before_agent_reply").handler;
  const out = await reply({ cleanedBody: "初始化" }, ownerCtx);
  assert.equal(out.handled, true, "触发词必须被钩子直接接管");
  assert.ok(out.reply.text.includes("教练初始化（1/4）"), "直接文案：第 1 步");
  assert.ok(out.reply.text.includes("核心目标"));
  assert.ok(out.reply.presentation?.blocks?.length >= 1, "必须带按钮卡片");
  const buttons = out.reply.presentation.blocks.flatMap((b) => (b.type === "buttons" ? b.buttons : []));
  assert.ok(buttons.some((b) => b.action.command === "初始化·请启发我"));
  assert.ok(existsSync(join(stateDir, "polaris-init.json")), "状态机已推进到第 1 步");
});

test("before_agent_reply walks the 4 steps and finishes with GOALS.md", async () => {
  const { handlers, ownerCtx, directory } = setup();
  const reply = handlers.get("before_agent_reply").handler;
  const s1 = await reply({ cleanedBody: "初始化·示例目标" }, ownerCtx);
  assert.ok(s1.reply.text.includes("候选目标"), "第 1 步：展示候选");
  // 示例后必须先确认目标（第 1 步的 1c 子状态），才进入配比
  const s1b = await reply({ cleanedBody: "初始化·确认目标" }, ownerCtx);
  assert.ok(s1b.reply.text.includes("教练初始化（2/4）"), "确认目标后到第 2 步");
  const s2 = await reply({ cleanedBody: "初始化·选模式②" }, ownerCtx);
  assert.ok(s2.reply.text.includes("教练初始化（3/4）"), "选完配比到第 3 步");
  const s3 = await reply({ cleanedBody: "初始化·早晚双时段" }, ownerCtx);
  assert.ok(s3.reply.text.includes("教练初始化（4/4）"), "选完时间到第 4 步");
  assert.ok(s3.reply.text.includes("核心目标尺子"), "第 4 步：确认卡");
  const done = await reply({ cleanedBody: "确认生成" }, ownerCtx);
  assert.ok(done.reply.text.includes("初始化完成"), "完成文案");
  assert.ok(existsSync(join(directory, "GOALS.md")), "GOALS.md 已写入工作区根");
});

test("before_agent_reply decline has no card and is final", async () => {
  const { handlers, ownerCtx } = setup();
  const reply = handlers.get("before_agent_reply").handler;
  const out = await reply({ cleanedBody: "初始化·暂不" }, ownerCtx);
  assert.equal(out.handled, true);
  assert.ok(out.reply.text.includes("先不初始化"));
  assert.equal(out.reply.presentation, undefined);
});

test("before_agent_reply: stranger gets a refusal, no state change", async () => {
  const { handlers, strangerCtx, stateDir } = setup();
  const reply = handlers.get("before_agent_reply").handler;
  const out = await reply({ cleanedBody: "初始化·示例目标" }, strangerCtx);
  assert.equal(out.handled, true);
  assert.ok(out.reply.text.includes("不是主人会话"));
  assert.ok(!existsSync(join(stateDir, "polaris-init.json")));
  const trig = await reply({ cleanedBody: "初始化" }, strangerCtx);
  assert.equal(trig, undefined, "非主人触发词不接管");
});

// 2026-11-30 真机实锤：飞书入站正文带信封 "[message_id: om_xxx]\n名字: 初始化"，精确匹配全部落空。
test("feishu envelope is stripped before matching init trigger/commands", async () => {
  const { stripChannelEnvelope } = await import("../plugin/hook-adapter.mjs");
  assert.equal(stripChannelEnvelope("[message_id: om_x100b7ff92b1c4094ce1dbd7b09b4e04]\n博哥: 初始化"), "初始化");
  assert.equal(stripChannelEnvelope("[message_id: om_abc]\n博哥: 初始化·示例目标"), "初始化·示例目标");
  assert.equal(stripChannelEnvelope("  初始化  "), "初始化", "无信封也要 trim");
  assert.equal(stripChannelEnvelope(""), "");

  const { handlers, ownerCtx, stateDir } = setup();
  const reply = handlers.get("before_agent_reply").handler;
  const out = await reply({ cleanedBody: "[message_id: om_x100b7ff92b1c4094ce1dbd7b09b4e04]\n博哥: 初始化" }, ownerCtx);
  assert.equal(out.handled, true, "带信封的「初始化」必须被接管");
  assert.ok(out.reply.text.includes("教练初始化（1/4）"));
  assert.ok(existsSync(join(stateDir, "polaris-init.json")));
});

test("before_prompt_build also sees envelope-free prompt for init session", async () => {
  const { handlers, ownerCtx } = setup();
  const before = handlers.get("before_prompt_build").handler;
  const out = await before({ prompt: "[message_id: om_x1]\n博哥: 初始化" }, ownerCtx);
  assert.ok(out?.prependContext?.includes("教练初始化"), "带信封的触发词也应注入教练提示词（兜底路径）");
});

test("step-1 sub-states give different cards: start → inspired → chosen → confirm", async () => {
  const { handlers, ownerCtx } = setup();
  const reply = handlers.get("before_agent_reply").handler;
  const buttonsOf = (out) => (out.reply.presentation.blocks.flatMap((b) => b.buttons)).map((b) => b.action.command);
  // 1a 开始
  const a = await reply({ cleanedBody: "初始化" }, ownerCtx);
  assert.deepEqual(buttonsOf(a), ["初始化·请启发我", "初始化·示例目标", "初始化·暂不"]);
  // 1b 点启发：卡片必须变成三个支点，而不是再来一遍开始卡
  const b = await reply({ cleanedBody: "初始化·请启发我" }, ownerCtx);
  assert.ok(b.reply.text.includes("最卡的是哪一环"), "启发文案");
  assert.deepEqual(buttonsOf(b), ["初始化·支点①成交回款", "初始化·支点②AI闭环", "初始化·支点③双线", "初始化·暂不"]);
  // 1c 点支点：卡片变成「确认目标」
  const c = await reply({ cleanedBody: "初始化·支点①成交回款" }, ownerCtx);
  assert.ok(c.reply.text.includes("候选目标"), "候选文案");
  assert.equal(buttonsOf(c)[0], "初始化·确认目标");
  // 确认目标 → 第 2 步
  const d = await reply({ cleanedBody: "初始化·确认目标" }, ownerCtx);
  assert.ok(d.reply.text.includes("教练初始化（2/4）"));
  assert.ok(buttonsOf(d).includes("初始化·选模式②"));
});

test("decline from any step-1 sub-state is final and has no card", async () => {
  const { handlers, ownerCtx } = setup();
  const reply = handlers.get("before_agent_reply").handler;
  await reply({ cleanedBody: "初始化·请启发我" }, ownerCtx);
  const out = await reply({ cleanedBody: "初始化·暂不" }, ownerCtx);
  assert.ok(out.reply.text.includes("先不初始化"));
  assert.equal(out.reply.presentation, undefined);
});
