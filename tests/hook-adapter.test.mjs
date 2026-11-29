import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import test from "node:test";

import {
  buildPromptInjection,
  registerMorningV2ShadowHooks,
  stripMachineContract,
} from "../plugin/hook-adapter.mjs";


const ROOT = resolve(import.meta.dirname, "..");
const FIXTURE = join(ROOT, "fixtures", "base-state.json");


function setupHarness(overrides = {}) {
  const directory = mkdtempSync(join(tmpdir(), "morning-v2-hook-"));
  const statePath = join(directory, "2026-08-04-morning-v2-shadow.json");
  const auditPath = join(directory, "audit.jsonl");
  writeFileSync(statePath, readFileSync(FIXTURE));
  const handlers = new Map();
  const api = {
    on(name, handler, options) {
      handlers.set(name, { handler, options });
    },
  };
  registerMorningV2ShadowHooks(api, {
    mode: "shadow",
    statePath,
    auditPath,
    expectedSenderId: "owner-001",
    nowIso: "2026-08-04T08:01:00+08:00",
    ...overrides,
  });
  return {
    directory,
    statePath,
    auditPath,
    handlers,
    cleanup() {
      rmSync(directory, { recursive: true, force: true });
    },
  };
}


function contractReply({ turnId = "run-1", baseRevision = 1 } = {}) {
  const contract = {
    schemaVersion: 1,
    proposalId: "M-20260804-SHADOW",
    baseRevision,
    turnId,
    intent: "update",
    replyKind: "draft_update",
    operations: [
      { slot: "frog", action: "select", choice: "A", evidence: "1A" },
      { slot: "p2", action: "select", choice: "B", evidence: "2B" },
      { slot: "p3", action: "select", choice: "B", evidence: "3B" },
    ],
  };
  return [
    "当前版本：完成著作权案证据目录；推进 AI 商业化最小产出；不排第三件，留缓冲。连续90秒没有新内容后收拢。",
    "<!-- MORNING_V2_CONTRACT",
    JSON.stringify(contract),
    "-->",
  ].join("\n");
}


test("registers the six isolated lifecycle hooks", () => {
  const harness = setupHarness();
  try {
    // [2026-11-29 卡片接线] reply_payload_sending：出站回复挂飞书卡片
    // [2026-11-30 初始化直答] before_agent_reply：触发词/口令直接回复，跳过模型
    assert.deepEqual(
      [...harness.handlers.keys()].sort(),
      ["agent_end", "before_agent_finalize", "before_agent_reply", "before_prompt_build", "message_sending", "reply_payload_sending"].sort(),
    );
    assert.equal(harness.handlers.get("before_agent_finalize").options.priority, 100);
  } finally {
    harness.cleanup();
  }
});


test("prompt hook injects only an active shadow contract", async () => {
  const harness = setupHarness();
  try {
    const result = await harness.handlers.get("before_prompt_build").handler(
      { prompt: "1A 2B 3B" },
      { runId: "run-1", sessionId: "session-1", senderId: "owner-001", trigger: "user" },
    );
    assert.match(result.prependContext, /晨间 Main Agent V2/);
    assert.match(result.prependContext, /MORNING_V2_CONTRACT/);

    const state = JSON.parse(readFileSync(harness.statePath, "utf8"));
    state.status = "confirmed_shadow";
    writeFileSync(harness.statePath, JSON.stringify(state));
    const inactive = await harness.handlers.get("before_prompt_build").handler(
      { prompt: "普通聊天" },
      { runId: "run-2", sessionId: "session-1", senderId: "owner-001", trigger: "user" },
    );
    assert.equal(inactive, undefined);
  } finally {
    harness.cleanup();
  }
});


test("before finalize commits only shadow state", async () => {
  const harness = setupHarness();
  try {
    const ctx = { runId: "run-1", sessionId: "session-1", senderId: "owner-001", trigger: "user" };
    await harness.handlers.get("before_prompt_build").handler({ prompt: "1A 2B 3B" }, ctx);
    const decision = await harness.handlers.get("before_agent_finalize").handler(
      {
        runId: "run-1",
        turnId: "run-1",
        sessionId: "session-1",
        lastAssistantMessage: contractReply(),
      },
      ctx,
    );
    assert.equal(decision.action, "continue");
    const state = JSON.parse(readFileSync(harness.statePath, "utf8"));
    assert.equal(state.kind, "morning-v2-shadow");
    assert.equal(state.status, "draft_ready");
    assert.equal(state.stateRevision, 2);
    assert.equal(state.shadowResult, undefined);
  } finally {
    harness.cleanup();
  }
});


test("missing machine contract requests one bounded revision", async () => {
  const harness = setupHarness();
  try {
    const ctx = { runId: "run-1", sessionId: "session-1", senderId: "owner-001", trigger: "user" };
    await harness.handlers.get("before_prompt_build").handler({ prompt: "1A" }, ctx);
    const decision = await harness.handlers.get("before_agent_finalize").handler(
      { runId: "run-1", turnId: "run-1", sessionId: "session-1", lastAssistantMessage: "收到。" },
      ctx,
    );
    assert.equal(decision.action, "revise");
    assert.equal(decision.retry.maxAttempts, 2);
    const state = JSON.parse(readFileSync(harness.statePath, "utf8"));
    assert.equal(state.stateRevision, 1);
  } finally {
    harness.cleanup();
  }
});


test("message hook strips machine contract before delivery", async () => {
  const harness = setupHarness();
  try {
    const original = contractReply();
    const result = await harness.handlers.get("message_sending").handler({ content: original }, {});
    assert.equal(result.content.includes("MORNING_V2_CONTRACT"), false);
    assert.match(result.content, /当前版本/);
    assert.equal(stripMachineContract(original), result.content);
  } finally {
    harness.cleanup();
  }
});


test("message hook also strips malformed or unterminated machine blocks", async () => {
  const harness = setupHarness();
  try {
    const malformed = "用户可见内容\n<!-- MORNING_V2_CONTRACT\n{bad json";
    const result = await harness.handlers.get("message_sending").handler({ content: malformed }, {});
    assert.equal(result.content, "用户可见内容");

    const contractOnly = "<!-- MORNING_V2_CONTRACT\n{bad json";
    const cancelled = await harness.handlers.get("message_sending").handler({ content: contractOnly }, {});
    assert.equal(cancelled.cancel, true);
    assert.equal(cancelled.cancelReason, "morning_v2_machine_contract_not_safely_removed");
  } finally {
    harness.cleanup();
  }
});


test("revise retry keeps the user's original words as the evidence baseline", async () => {
  const harness = setupHarness();
  try {
    // Retry attempt: the wrapper replaced the prompt, but session history still
    // carries the verbatim user message the contract evidence must match.
    const retryCtx = { runId: "run-2", sessionId: "session-1", senderId: "owner-001", trigger: "user" };
    const wrapped =
      "Before accepting the previous final answer, apply this revision request and produce the revised final answer. Do not repeat completed work or rerun tools unless the request explicitly requires it.\n\n操作证据不在用户原话中：1A";
    await harness.handlers.get("before_prompt_build").handler(
      {
        prompt: wrapped,
        messages: [
          { role: "user", content: "1A 2B 3B" },
          { role: "assistant", content: "收到。" },
          { role: "user", content: wrapped },
        ],
      },
      retryCtx,
    );
    const decision = await harness.handlers.get("before_agent_finalize").handler(
      {
        runId: "run-2",
        turnId: "run-2",
        sessionId: "session-1",
        lastAssistantMessage: contractReply({ turnId: "run-2", baseRevision: 1 }),
      },
      retryCtx,
    );
    // Evidence "1A"/"2B"/"3B" appears verbatim in the recovered prompt, not the wrapper.
    assert.equal(decision.action, "continue");
    const state = JSON.parse(readFileSync(harness.statePath, "utf8"));
    assert.equal(state.stateRevision, 2);
  } finally {
    harness.cleanup();
  }
});


test("unauthorized sender cannot mutate shadow state", async () => {
  const harness = setupHarness();
  try {
    const ctx = { runId: "run-1", sessionId: "session-1", senderId: "intruder", trigger: "user" };
    await harness.handlers.get("before_prompt_build").handler({ prompt: "1A 2B 3B" }, ctx);
    const decision = await harness.handlers.get("before_agent_finalize").handler(
      {
        runId: "run-1",
        turnId: "run-1",
        sessionId: "session-1",
        lastAssistantMessage: contractReply(),
      },
      ctx,
    );
    assert.equal(decision.action, "revise");
    assert.match(decision.reason, /主人身份/);
    assert.equal(JSON.parse(readFileSync(harness.statePath, "utf8")).stateRevision, 1);
  } finally {
    harness.cleanup();
  }
});


test("normalizer process failure is converted to a safe revision", async () => {
  const harness = setupHarness({ normalizerPath: join(tmpdir(), "does-not-exist.py") });
  try {
    const ctx = { runId: "run-1", sessionId: "session-1", senderId: "owner-001", trigger: "user" };
    await harness.handlers.get("before_prompt_build").handler({ prompt: "1A 2B 3B" }, ctx);
    const decision = await harness.handlers.get("before_agent_finalize").handler(
      {
        runId: "run-1",
        turnId: "run-1",
        sessionId: "session-1",
        lastAssistantMessage: contractReply(),
      },
      ctx,
    );
    assert.equal(decision.action, "revise");
    assert.match(decision.reason, /规范化脚本失败/);
    assert.equal(JSON.parse(readFileSync(harness.statePath, "utf8")).stateRevision, 1);
  } finally {
    harness.cleanup();
  }
});


test("agent_end writes observation audit only", async () => {
  const harness = setupHarness();
  try {
    const ctx = { runId: "run-1", sessionId: "session-1", sessionKey: "agent:main:main", senderId: "owner-001", trigger: "user" };
    await harness.handlers.get("before_prompt_build").handler({ prompt: "1A 2B 3B" }, ctx);
    await harness.handlers.get("before_agent_finalize").handler(
      {
        runId: "run-1",
        turnId: "run-1",
        sessionId: "session-1",
        lastAssistantMessage: contractReply(),
      },
      ctx,
    );
    await harness.handlers.get("agent_end").handler(
      { runId: "run-1", messages: [], success: true, durationMs: 321 },
      ctx,
    );
    const lines = readFileSync(harness.auditPath, "utf8").trim().split("\n");
    const audit = JSON.parse(lines[0]);
    assert.equal(audit.hook, "agent_end");
    assert.equal(audit.shadowOnly, true);
    assert.equal(audit.decision.action, "continue");
  } finally {
    harness.cleanup();
  }
});


test("prompt injection contains compact state but no live-write authority", () => {
  const state = JSON.parse(readFileSync(FIXTURE, "utf8"));
  const injection = buildPromptInjection(state);
  assert.match(injection, /禁止调用真实晨间写入器/);
  assert.match(injection, /"stateRevision":1/);
  assert.doesNotMatch(injection, /Z_AI_API_KEY|context_token/);

// 2026-08-18 实测翻车回归：心跳轮（trigger=heartbeat）不得注入晨间状态，
// 否则主助手在 45 分钟心跳里"好心"重发晨间候选（用户从未批准的催办）。
test("heartbeat trigger must not inject morning state", async () => {
  const harness = setupHarness();
  try {
    const hb = await harness.handlers.get("before_prompt_build").handler(
      { prompt: "[OpenClaw heartbeat poll]", messages: [{ role: "user", content: "[OpenClaw heartbeat poll]" }] },
      { sessionKey: "agent:main:main", trigger: "heartbeat", senderId: "owner-001" },
    );
    assert.ok(!hb || !hb.prependContext || !hb.prependContext.includes("MORNING"),
      "heartbeat trigger must not inject morning state");
    // 对照组：普通用户轮仍必须注入（拦心跳不能误伤正常流程）
    const userTurn = await harness.handlers.get("before_prompt_build").handler(
      { prompt: "1A 2B 3C", messages: [{ role: "user", content: "1A 2B 3C" }] },
      { sessionKey: "agent:main:openclaw-weixin:direct:owner-001", trigger: "user", senderId: "owner-001" },
    );
    assert.ok(userTurn && userTurn.prependContext && userTurn.prependContext.includes("MORNING"),
      "user turn should still inject morning state");
  } finally {
    harness.cleanup();
  }
});

});


test("OpenClaw SDK compliance: api.pluginConfig, api.logger, api.registerService, uiHints, and diagnostics dir", async () => {
  const directory = mkdtempSync(join(tmpdir(), "morning-v2-sdk-"));
  const statePath = join(directory, "2026-08-04-morning-v2-shadow.json");
  writeFileSync(statePath, readFileSync(FIXTURE));

  const manifest = JSON.parse(readFileSync(join(ROOT, "plugin", "openclaw.plugin.json"), "utf8"));
  assert.equal(manifest.configSchema.properties.ackEnabled.default, true, "ackEnabled default must align with index.ts (true)");
  assert.ok(manifest.uiHints && manifest.uiHints.mode && manifest.uiHints.ackEnabled, "manifest must provide uiHints");

  const logs = { info: [], warn: [], error: [] };
  const services = [];
  const handlers = new Map();
  const api = {
    pluginConfig: {
      mode: "shadow",
      statePath,
      stateRoot: directory,
      expectedSenderId: "owner-from-api-config",
      nowIso: "2026-08-04T08:01:00+08:00",
    },
    logger: {
      info: (...args) => logs.info.push(args.join(" ")),
      warn: (...args) => logs.warn.push(args.join(" ")),
      error: (...args) => logs.error.push(args.join(" ")),
    },
    registerService(svc) {
      services.push(svc);
    },
    on(name, handler, options) {
      handlers.set(name, { handler, options });
    },
  };

  const reg = registerMorningV2ShadowHooks(api, {});
  try {
    assert.equal(services.length, 1, "must register background scheduler service via api.registerService");
    assert.equal(services[0].id, "morning-main-agent-v2-scheduler");
    services[0].start();
    assert.ok(logs.info.some((line) => line.includes("background scheduler service started")));

    const ctx = { runId: "sdk-1", sessionId: "session-1", senderId: "owner-from-api-config", trigger: "user" };
    await handlers.get("before_prompt_build").handler({ prompt: "1A 2B 3B" }, ctx);
    assert.ok(logs.warn.some((line) => line.includes("inject allowed without originSessionKeys")), "warnings must route through api.logger.warn");

    const decision = await handlers.get("before_agent_finalize").handler(
      {
        runId: "sdk-1",
        turnId: "sdk-1",
        sessionId: "session-1",
        lastAssistantMessage: contractReply({ turnId: "sdk-1" }),
      },
      ctx,
    );
    assert.equal(decision.action, "continue");

    const diagFinalize = join(directory, "diagnostics", "morning-finalize-event.json");
    const diagReq = join(directory, "diagnostics", "morning-request-debug.jsonl");
    assert.equal(JSON.parse(readFileSync(diagFinalize, "utf8")).runId, "sdk-1");
    assert.match(readFileSync(diagReq, "utf8"), /"key":"sdk-1"/);

    const dummyTimer = setTimeout(() => {}, 60_000);
    reg.settleTimers.set("test-timer", dummyTimer);
    services[0].stop();
    assert.equal(reg.settleTimers.size, 0, "service.stop() must clear pending settle timers");
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});


test("Thin adapter bridge-client: prepareTurn, commitToolCall, and stripOutboundContract delegate to normalizer.py", async () => {
  const { commitToolCall, prepareTurn, stripOutboundContract } = await import("../plugin/adapters/bridge-client.mjs");
  const directory = mkdtempSync(join(tmpdir(), "morning-v2-thin-bridge-"));
  const statePath = join(directory, "2026-08-04-morning-v2-shadow.json");
  writeFileSync(statePath, readFileSync(FIXTURE));
  try {
    const prepared = await prepareTurn({
      mode: "shadow",
      statePath,
      sessionKey: "pi-session-1",
      senderId: "owner-001",
      expectedSenderId: "owner-001",
      turnId: "thin-1",
      prompt: "1A 2B 3B",
    });
    assert.equal(prepared.active, true);
    assert.equal(prepared.injectAllowed, true);
    assert.equal(prepared.senderIsOwner, true);
    assert.match(prepared.prependContext, /MORNING_V2_CONTRACT/);

    const committed = await commitToolCall({
      mode: "shadow",
      statePath,
      userPrompt: "1A 2B 3B",
      visibleText: "当前版本：完成著作权案证据目录；推进 AI 商业化最小产出；不排第三件，留缓冲。",
      contract: {
        turnId: "thin-1",
        intent: "update",
        replyKind: "draft_update",
        operations: [
          { slot: "frog", action: "select", choice: "A", evidence: "1A" },
          { slot: "p2", action: "select", choice: "B", evidence: "2B" },
          { slot: "p3", action: "select", choice: "B", evidence: "3B" },
        ],
      },
    });
    assert.equal(committed.decision.action, "continue");
    const updated = JSON.parse(readFileSync(statePath, "utf8"));
    assert.equal(updated.status, "draft_ready");
    assert.equal(updated.stateRevision, 2);

    const stripped = await stripOutboundContract("可见正文\n<!-- MORNING_V2_CONTRACT\n{\"a\":1}\n-->");
    assert.equal(stripped.content, "可见正文");
    assert.equal(stripped.changed, true);
    assert.equal(stripped.cancel, false);
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});
