import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, existsSync, readFileSync, writeFileSync } from "node:fs";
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
  const directory = mkdtempSync(join(tmpdir(), "polaris-arc-"));
  const stateDir = join(directory, "state", "morning");
  mkdirSync(stateDir, { recursive: true });
  const handlers = new Map();
  const api = { on(name, handler) { handlers.set(name, { handler }); }, logger: { info() {}, warn() {}, error() {} } };
  registerMorningV2ShadowHooks(api, {
    mode: "live", stateRoot: stateDir, normalizerPath: NORMALIZER, nowIso: "2026-11-30T08:10:00+08:00", expectedSenderId: OWNER,
  });
  const ctx = { workspaceDir: directory, sessionKey: `agent:main:feishu:direct:${OWNER}`, trigger: "user", senderId: OWNER };
  const initState = join(stateDir, "polaris-init.json");
  const setState = (patch) => {
    const st = JSON.parse(readFileSync(initState, "utf-8"));
    writeFileSync(initState, JSON.stringify({ ...st, ...patch }, null, 2));
  };
  const getState = () => JSON.parse(readFileSync(initState, "utf-8"));
  return { directory, handlers, ctx, initState, setState, getState };
}

test("candidate block now carries actions (daily lever) alongside goals/identity", () => {
  const parsed = parseInitCandidates('<!-- POLARIS_INIT_CANDIDATES {"goals": ["先把尾款落袋"], "actions": ["每天上午催 1 单合同"], "identity": "先收口拿结果的人"} -->');
  assert.deepEqual(parsed, { goals: ["先把尾款落袋"], actions: ["每天上午催 1 单合同"], identity: "先收口拿结果的人" });
  // 缺 actions 时为空数组而非报错
  const bare = parseInitCandidates('<!-- POLARIS_INIT_CANDIDATES {"goals": ["x"]} -->');
  assert.deepEqual(bare.actions, []);
  // goals 超 3 个 / 为空 → 整块无效
  assert.equal(parseInitCandidates('<!-- POLARIS_INIT_CANDIDATES {"goals": []} -->'), null);
});

test("actions flow through reply_payload_sending into init state and GOALS.md", async () => {
  const { handlers, ctx, initState, directory, setState } = setup();
  const reply = handlers.get("before_agent_reply").handler;
  const before = handlers.get("before_prompt_build").handler;
  const sending = handlers.get("reply_payload_sending").handler;
  await reply({ cleanedBody: "初始化" }, ctx);
  await reply({ cleanedBody: "初始化·开始采访" }, ctx);
  await before({ prompt: "我想先把尾款落袋" }, ctx);
  const out = await sending({ payload: { text: '好——先把嘴边的果子收进来。\n<!-- POLARIS_INIT_CANDIDATES {"goals": ["先把尾款落袋"], "actions": ["每天上午催 1 单合同"], "identity": "先收口拿结果的人"} -->' } }, ctx);
  const st = JSON.parse(readFileSync(initState, "utf-8"));
  assert.deepEqual(st.actions, ["每天上午催 1 单合同"], "actions 必须存入初始化状态");
  // 确认 → 配比 → 时间 → 确认卡与 GOALS.md 都回显动作
  await reply({ cleanedBody: "初始化·确认目标" }, ctx);
  await reply({ cleanedBody: "初始化·选模式②" }, ctx);
  const s4 = await reply({ cleanedBody: "初始化·早晚双时段" }, ctx);
  assert.ok(s4.reply.text.includes("每天上午催 1 单合同"), "确认卡回显每日动作");
  assert.ok(s4.reply.text.includes("先收口拿结果"), "确认卡回显采访提炼的身份句");
  const done = await reply({ cleanedBody: "确认生成" }, ctx);
  assert.ok(done.reply.text.includes("初始化完成"), "完成文案");
  const goals = readFileSync(join(directory, "GOALS.md"), "utf-8");
  assert.ok(goals.includes("每天上午催 1 单合同"), "GOALS.md 动作栏有内容");
  assert.ok(goals.includes("先收口拿结果"), "GOALS.md 身份行来自采访");
  assert.ok(!goals.includes("言出必行"), "不得含预设人设");
});

test("interview prompt has the 3-arc script and single-question rule", async () => {
  const { handlers, ctx } = setup();
  const reply = handlers.get("before_agent_reply").handler;
  const before = handlers.get("before_prompt_build").handler;
  await reply({ cleanedBody: "初始化" }, ctx);
  await reply({ cleanedBody: "初始化·开始采访" }, ctx);
  const injected = await before({ prompt: "我想先把尾款落袋" }, ctx);
  const sp = injected?.systemPrompt || "";
  assert.ok(sp.includes("第 1 轮 · 具象破冰"), "第 1 轮任务写死");
  assert.ok(sp.includes("第 2 轮 · 焦点收敛"), "第 2 轮任务写死");
  assert.ok(sp.includes("第 3 轮 · 原词镜像确认"), "第 3 轮任务写死");
  assert.ok(sp.includes("单问号铁律"), "一次只问一个");
  assert.ok(sp.includes("台词必须根据他的回答现场组织"), "台词由模型现场组织");
  assert.ok(sp.includes("原话"), "原词神圣");
  assert.ok(sp.includes("打岔"), "打岔回拉");
  assert.ok(sp.includes("实验尺子") || sp.includes("实验"), "实验心态");
  assert.ok(sp.includes('"actions"'), "候选块带 actions");
});
