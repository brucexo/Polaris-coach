import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, existsSync, readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import test from "node:test";

import {
  buildInitPresentation,
  parseInitCandidates,
  registerMorningV2ShadowHooks,
  stripInitCandidates,
} from "../plugin/hook-adapter.mjs";

const ROOT = resolve(import.meta.dirname, "..");
const NORMALIZER = join(ROOT, "plugin", "normalizer.py");
const OWNER = "owner-interview-001";

function setup() {
  const directory = mkdtempSync(join(tmpdir(), "polaris-interview-"));
  const stateDir = join(directory, "state", "morning");
  mkdirSync(stateDir, { recursive: true });
  const handlers = new Map();
  const api = { on(name, handler, opts) { handlers.set(name, { handler, opts }); }, logger: { info() {}, warn() {}, error() {} } };
  registerMorningV2ShadowHooks(api, {
    mode: "live", stateRoot: stateDir, normalizerPath: NORMALIZER, nowIso: "2026-11-30T08:10:00+08:00", expectedSenderId: OWNER,
  });
  const ctx = { workspaceDir: directory, sessionKey: `agent:main:feishu:direct:${OWNER}`, trigger: "user", senderId: OWNER };
  const initState = join(stateDir, "polaris-init.json");
  return { directory, handlers, ctx, initState };
}

test("interview: start → user talks → model proposes candidates → card to confirm → confirm → step 2", async () => {
  const { handlers, ctx, initState } = setup();
  const reply = handlers.get("before_agent_reply").handler;
  const before = handlers.get("before_prompt_build").handler;
  const sending = handlers.get("reply_payload_sending").handler;
  const msg = handlers.get("message_sending").handler;

  // 1) 说「初始化」→ 直答开场卡（无预设内容，只有「开始聊 / 暂不」）
  const open = await reply({ cleanedBody: "初始化" }, ctx);
  assert.ok(open.reply.text.includes("开始聊我的目标"));
  const openButtons = open.reply.presentation.blocks.flatMap((b) => b.buttons).map((b) => b.action.command);
  assert.deepEqual(openButtons, ["初始化·开始采访", "初始化·暂不"]);
  for (const forbidden of ["成交回款", "AI", "言出必行", "主业"]) assert.ok(!open.reply.text.includes(forbidden), `开场不得预设：${forbidden}`);

  // 2) 点「开始采访」→ 进入采访态
  const start = await reply({ cleanedBody: "初始化·开始采访" }, ctx);
  const st1 = JSON.parse(readFileSync(initState, "utf-8"));
  assert.equal(st1.awaitingInterview, true);

  // 3) 用户自然语言回答 → before_prompt_build 必须替换 system prompt 并禁用全部工具
  const injected = await before({ prompt: "我最近想把身体搞好，同时工作上也想升一级" }, ctx);
  assert.ok(injected?.systemPrompt?.includes("目标教练"), "必须替换为教练 system prompt");
  assert.ok(injected.systemPrompt.includes("没有任何关于他的预设"));
  assert.deepEqual(injected.toolsAllow, [], "采访轮必须禁用全部工具");

  // 4) 模型回复（带候选块）→ 出站：剥离候选、存状态、挂确认卡
  const modelText = '听起来有两件事：健康和晋升。我想先确认——哪一个是这一阶段更想先立起来的？\n<!-- POLARIS_INIT_CANDIDATES {"goals": ["把身体搞好", "工作上升一级"], "identity": "一个把健康和事业都握在手里的人"} -->';
  assert.ok(parseInitCandidates(modelText), "候选块可解析");
  const out = await sending({ payload: { text: modelText }, sessionKey: ctx.sessionKey }, ctx);
  assert.ok(!out.payload.text.includes("POLARIS_INIT_CANDIDATES"), "候选块对用户不可见");
  assert.ok(out.payload.text.includes("健康和晋升"));
  const st2 = JSON.parse(readFileSync(initState, "utf-8"));
  assert.deepEqual(st2.goals, ["把身体搞好", "工作上升一级"], "候选来自模型对用户原话的归纳");
  assert.equal(st2.goalConfirmed, false, "未经用户确认不得推进");
  assert.equal(st2.identity, "一个把健康和事业都握在手里的人");
  const confirmButtons = out.payload.presentation.blocks.flatMap((b) => b.buttons).map((b) => b.action.command);
  assert.equal(confirmButtons[0], "初始化·确认目标");

  // message_sending 也要剥离（双保险）
  const m = await msg({ content: modelText });
  assert.ok(!m.content.includes("POLARIS_INIT_CANDIDATES"));

  // 5) 用户点「✅ 就是这个目标」→ 第 2 步
  const confirmed = await reply({ cleanedBody: "初始化·确认目标" }, ctx);
  assert.ok(confirmed.reply.text.includes("教练初始化（2/4）"));
  const st3 = JSON.parse(readFileSync(initState, "utf-8"));
  assert.equal(st3.step, 2);
  assert.equal(st3.goalConfirmed, true);
  assert.ok(confirmed.reply.text.includes("把身体搞好"), "第 2 步文案带上用户自己的目标");
});

test("interview: model reply without candidates passes through with no confirm card", async () => {
  const { handlers, ctx, initState } = setup();
  const reply = handlers.get("before_agent_reply").handler;
  const sending = handlers.get("reply_payload_sending").handler;
  await reply({ cleanedBody: "初始化" }, ctx);
  await reply({ cleanedBody: "初始化·开始采访" }, ctx);
  const out = await sending({ payload: { text: "好，能多说一点吗——这件事对你为什么重要？" } }, ctx);
  const st = JSON.parse(readFileSync(initState, "utf-8"));
  assert.deepEqual(st.goals, [], "无候选时不得写入目标");
  assert.equal(out, undefined, "无候选块：钩子不介入，模型回复原样发出");
});

test("interview: 再聊聊 clears old candidates and re-enters interview", async () => {
  const { handlers, ctx, initState } = setup();
  const reply = handlers.get("before_agent_reply").handler;
  const sending = handlers.get("reply_payload_sending").handler;
  await reply({ cleanedBody: "初始化" }, ctx);
  await reply({ cleanedBody: "初始化·开始采访" }, ctx);
  await sending({ payload: { text: 'x\n<!-- POLARIS_INIT_CANDIDATES {"goals": ["旧候选"]} -->' } }, ctx);
  assert.deepEqual(JSON.parse(readFileSync(initState, "utf-8")).goals, ["旧候选"]);
  await reply({ cleanedBody: "初始化·再聊聊" }, ctx);
  const st = JSON.parse(readFileSync(initState, "utf-8"));
  assert.deepEqual(st.goals, [], "再聊聊必须清掉旧候选");
  assert.equal(st.awaitingInterview, true);
});

test("no hardcoded persona/goals anywhere in init cards and prompts", () => {
  for (const step of [1, 2, 3, 4]) {
    const card = JSON.stringify(buildInitPresentation(step, {}));
    for (const forbidden of ["成交回款", "AI 商业化", "主业", "言出必行", "支点"]) {
      assert.ok(!card.includes(forbidden), `step ${step} 卡片含预设内容：${forbidden}`);
    }
  }
  assert.equal(stripInitCandidates("a\n<!-- POLARIS_INIT_CANDIDATES {\"goals\":[\"x\"]} -->"), "a");
});
