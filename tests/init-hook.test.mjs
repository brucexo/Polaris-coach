import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, existsSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import test from "node:test";

import {
  buildInitPresentation,
  registerMorningV2ShadowHooks,
  runInitTurn,
  stripChannelEnvelope,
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
    on(name, handler, options) { handlers.set(name, { handler, options }); },
    logger: { info() {}, warn() {}, error() {} },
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
  const ownerCtx = { workspaceDir: directory, sessionKey: `agent:main:feishu:direct:${OWNER}`, trigger: "user", senderId: OWNER };
  const strangerCtx = { workspaceDir: directory, sessionKey: "agent:main:feishu:direct:stranger-9", trigger: "user", senderId: "stranger-9" };
  return { directory, stateDir, handlers, options, ownerCtx, strangerCtx };
}

const buttonsOf = (out) => (out?.reply?.presentation?.blocks || []).flatMap((b) => b.buttons || []).map((b) => b.action.command);

// 采访流程（模型参与追问/归纳）的细节见 init-interview.test.mjs；这里验证骨架。

test("「初始化」 opens directly with no preset content and skips the model", async () => {
  const { handlers, ownerCtx, stateDir } = setup();
  const out = await handlers.get("before_agent_reply").handler({ cleanedBody: "初始化" }, ownerCtx);
  assert.equal(out.handled, true);
  assert.ok(out.reply.text.includes("教练初始化（1/4）"));
  assert.deepEqual(buttonsOf(out), ["初始化·开始采访", "初始化·暂不"]);
  for (const forbidden of ["成交回款", "AI", "主业", "言出必行", "支点"]) {
    assert.ok(!out.reply.text.includes(forbidden), `开场不得预设：${forbidden}`);
  }
  assert.ok(existsSync(join(stateDir, "polaris-init.json")));
});

test("decline is final, has no card, and stops further prompts", async () => {
  const { handlers, ownerCtx } = setup();
  const reply = handlers.get("before_agent_reply").handler;
  const before = handlers.get("before_prompt_build").handler;
  await reply({ cleanedBody: "初始化" }, ownerCtx);
  const out = await reply({ cleanedBody: "初始化·暂不" }, ownerCtx);
  assert.ok(out.reply.text.includes("先不初始化"));
  assert.equal(out.reply.presentation, undefined);
  const after = await before({ prompt: "今天天气怎么样" }, ownerCtx);
  assert.equal(after?.prependContext, undefined);
  assert.equal(after?.systemPrompt, undefined);
});

test("stranger session cannot trigger or steer initialization", async () => {
  const { handlers, strangerCtx, stateDir } = setup();
  const reply = handlers.get("before_agent_reply").handler;
  assert.equal(await reply({ cleanedBody: "初始化" }, strangerCtx), undefined, "非主人触发词不接管");
  const cmd = await reply({ cleanedBody: "初始化·开始采访" }, strangerCtx);
  assert.ok(cmd.reply.text.includes("不是主人会话"));
  assert.ok(!existsSync(join(stateDir, "polaris-init.json")));
});

test("feishu envelope is stripped before matching init trigger/commands", async () => {
  assert.equal(stripChannelEnvelope("[message_id: om_x100b7ff92b1c4094ce1dbd7b09b4e04]\n博哥: 初始化"), "初始化");
  const { handlers, ownerCtx, stateDir } = setup();
  const out = await handlers.get("before_agent_reply").handler(
    { cleanedBody: "[message_id: om_x100b7ff92b1c4094ce1dbd7b09b4e04]\n博哥: 初始化" }, ownerCtx);
  assert.equal(out.handled, true);
  assert.ok(existsSync(join(stateDir, "polaris-init.json")));
});

test("steps 2–4 stay deterministic: methodology → schedule → GOALS.md with the user's own goals", async () => {
  const { handlers, ownerCtx, directory, stateDir } = setup();
  const reply = handlers.get("before_agent_reply").handler;
  await reply({ cleanedBody: "初始化" }, ownerCtx);
  await reply({ cleanedBody: "初始化·开始采访" }, ownerCtx);
  // 模拟采访产出：候选已由 reply_payload_sending 存入（细节见 interview 测试）；这里直接确认
  const st = JSON.parse(readFileSync(join(stateDir, "polaris-init.json"), "utf-8"));
  st.goals = ["把身体搞好", "工作上升一级"];
  writeFileSync(join(stateDir, "polaris-init.json"), JSON.stringify(st));
  const s2 = await reply({ cleanedBody: "初始化·确认目标" }, ownerCtx);
  assert.ok(s2.reply.text.includes("教练初始化（2/4）"));
  assert.ok(s2.reply.text.includes("把身体搞好"), "第 2 步文案带用户自己的目标");
  const s3 = await reply({ cleanedBody: "初始化·选模式②" }, ownerCtx);
  assert.ok(s3.reply.text.includes("教练初始化（3/4）"));
  const s4 = await reply({ cleanedBody: "初始化·早晚双时段" }, ownerCtx);
  assert.ok(s4.reply.text.includes("核心目标尺子"));
  const done = await reply({ cleanedBody: "确认生成" }, ownerCtx);
  assert.ok(done.reply.text.includes("初始化完成"));
  const goals = readFileSync(join(directory, "GOALS.md"), "utf-8");
  assert.ok(goals.includes("把身体搞好") && goals.includes("工作上升一级"));
  assert.ok(!goals.includes("言出必行"), "GOALS.md 不含预设身份句");
});

test("runInitTurn still drives the engine and writes GOALS.md under workspace", () => {
  const { directory, stateDir } = setup();
  const opts = { mode: "live", stateRoot: stateDir, normalizerPath: NORMALIZER };
  runInitTurn("初始化", opts, { workspaceDir: directory });
  runInitTurn("初始化·开始采访", opts, { workspaceDir: directory });
  const p = join(stateDir, "polaris-init.json");
  const st = JSON.parse(readFileSync(p, "utf-8"));
  st.goals = ["测试目标甲"];
  writeFileSync(p, JSON.stringify(st));
  runInitTurn("初始化·确认目标", opts, { workspaceDir: directory });
  runInitTurn("初始化·选模式②", opts, { workspaceDir: directory });
  runInitTurn("初始化·早晚双时段", opts, { workspaceDir: directory });
  const final = runInitTurn("确认生成", opts, { workspaceDir: directory });
  assert.equal(final.completed, true);
  assert.ok(readFileSync(join(directory, "GOALS.md"), "utf-8").includes("测试目标甲"));
});

test("buildInitPresentation: every step's buttons follow the command spec and carry no preset content", () => {
  for (const step of [1, 2, 3, 4]) {
    for (const state of [{}, { goals: ["a"], goalConfirmed: false }]) {
      const card = buildInitPresentation(step, state);
      const text = JSON.stringify(card);
      for (const forbidden of ["成交回款", "AI 商业化", "主业", "言出必行", "支点", "示例"]) {
        assert.ok(!text.includes(forbidden), `step ${step} 含预设内容：${forbidden}`);
      }
      const buttons = card.blocks.flatMap((b) => (b.type === "buttons" ? b.buttons : []));
      assert.ok(buttons.length >= 2 && buttons.length <= 4);
      for (const b of buttons) {
        assert.equal(b.action.type, "command");
        assert.ok(b.label.length <= 40);
      }
    }
  }
});
