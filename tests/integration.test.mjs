import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import test from "node:test";

import { registerMorningV2ShadowHooks } from "../plugin/hook-adapter.mjs";


const ROOT = resolve(import.meta.dirname, "..");
const FIXTURE = join(ROOT, "fixtures", "base-state.json");


function reply(visible, contract) {
  return `${visible}\n<!-- MORNING_V2_CONTRACT\n${JSON.stringify(contract)}\n-->`;
}


test("complete update, 90-second settle, and explicit confirmation remain entirely shadowed", async () => {
  const directory = mkdtempSync(join(tmpdir(), "morning-v2-integration-"));
  const statePath = join(directory, "2026-08-04-morning-v2-shadow.json");
  const auditPath = join(directory, "audit.jsonl");
  writeFileSync(statePath, readFileSync(FIXTURE));
  const handlers = new Map();
  const api = { on(name, handler) { handlers.set(name, handler); } };
  const defaults = {
    mode: "shadow",
    statePath,
    auditPath,
    expectedSenderId: "owner-001",
  };
  registerMorningV2ShadowHooks(api, defaults);

  try {
    const userCtx = {
      sessionId: "session-main",
      sessionKey: "agent:main:main",
      senderId: "owner-001",
      trigger: "user",
    };

    defaults.nowIso = "2026-08-04T08:01:00+08:00";
    await handlers.get("before_prompt_build")(
      { prompt: "1A 2B 3B" },
      { ...userCtx, runId: "update-1" },
    );
    const updateContract = {
      schemaVersion: 1,
      proposalId: "M-20260804-SHADOW",
      baseRevision: 1,
      turnId: "update-1",
      intent: "update",
      replyKind: "draft_update",
      operations: [
        { slot: "frog", action: "select", choice: "A", evidence: "1A" },
        { slot: "p2", action: "select", choice: "B", evidence: "2B" },
        { slot: "p3", action: "select", choice: "B", evidence: "3B" },
      ],
    };
    const updateText = reply(
      "当前版本：完成著作权案证据目录；推进 AI 商业化最小产出；不排第三件，留缓冲。连续90秒没有新内容后收拢。",
      updateContract,
    );
    const updateDecision = await handlers.get("before_agent_finalize")(
      {
        runId: "update-1",
        turnId: "update-1",
        sessionId: "session-main",
        lastAssistantMessage: updateText,
      },
      { ...userCtx, runId: "update-1" },
    );
    assert.equal(updateDecision.action, "continue");
    let state = JSON.parse(readFileSync(statePath, "utf8"));
    assert.equal(state.status, "draft_ready");
    assert.equal(state.stateRevision, 2);

    defaults.nowIso = "2026-08-04T08:02:31+08:00";
    const settlePrompt = `MORNING_V2_SETTLE proposalId=${state.proposalId} revision=${state.stateRevision}`;
    const systemCtx = {
      runId: "settle-1",
      sessionId: "session-main",
      sessionKey: "agent:main:main",
      senderId: "",
      trigger: "system",
    };
    await handlers.get("before_prompt_build")({ prompt: settlePrompt }, systemCtx);
    const settleContract = {
      schemaVersion: 1,
      proposalId: state.proposalId,
      baseRevision: 2,
      turnId: "settle-1",
      intent: "settle",
      replyKind: "final_confirmation",
      operations: [],
    };
    const settleText = reply(
      // 2026-10-11 对齐现行 display_task 口径：buffer 槽显示为「不安排」
      // （钩子 performSystemSettle 自动文案即「不安排（留缓冲）」），
      // 旧手写文案「不排第三件，留缓冲」不含该字样，settle 必被拒。
      "请确认：完成著作权案证据目录；推进 AI 商业化最小产出；不安排（留缓冲）。没有问题请回复确认定稿。",
      settleContract,
    );
    const settleDecision = await handlers.get("before_agent_finalize")(
      {
        runId: "settle-1",
        turnId: "settle-1",
        sessionId: "session-main",
        lastAssistantMessage: settleText,
      },
      systemCtx,
    );
    assert.equal(settleDecision.action, "continue");
    state = JSON.parse(readFileSync(statePath, "utf8"));
    assert.equal(state.status, "awaiting_final_confirmation");
    assert.equal(state.stateRevision, 3);
    assert.equal(state.draftHash.length, 64);

    defaults.nowIso = "2026-08-04T08:03:00+08:00";
    await handlers.get("before_prompt_build")(
      { prompt: "确认定稿" },
      { ...userCtx, runId: "final-1" },
    );
    const finalContract = {
      schemaVersion: 1,
      proposalId: state.proposalId,
      baseRevision: 3,
      turnId: "final-1",
      intent: "finalize",
      replyKind: "shadow_finalized",
      operations: [],
      draftHash: state.draftHash,
    };
    const finalText = reply(
      "影子测试确认通过：本轮没有真实写入日记，也没有发送文件。",
      finalContract,
    );
    const finalDecision = await handlers.get("before_agent_finalize")(
      {
        runId: "final-1",
        turnId: "final-1",
        sessionId: "session-main",
        lastAssistantMessage: finalText,
      },
      { ...userCtx, runId: "final-1" },
    );
    assert.equal(finalDecision.action, "continue");
    state = JSON.parse(readFileSync(statePath, "utf8"));
    assert.equal(state.status, "confirmed_shadow");
    assert.equal(state.shadowResult.invoked, false);
    assert.equal(state.confirmedDraftHash, state.draftHash);

    const outbound = await handlers.get("message_sending")({ content: finalText }, userCtx);
    assert.equal(outbound.content.includes("MORNING_V2_CONTRACT"), false);
    assert.match(outbound.content, /没有真实写入/);

    const created = readdirSync(directory);
    assert.equal(created.some((name) => name.endsWith("-journal.md")), false);
    assert.equal(created.some((name) => name.includes("morning.json") && !name.includes("v2-shadow")), false);
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});
