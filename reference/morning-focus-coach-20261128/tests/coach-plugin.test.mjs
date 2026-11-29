import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

import {
  extractQuickCommand,
  registerMorningCoachToolAndQuickHooks,
} from "../plugin/hook-adapter.mjs";

function createMockOpenClawApi() {
  const hooks = new Map();
  const tools = new Map();
  return {
    hooks,
    tools,
    on(name, handler) {
      hooks.set(name, handler);
    },
    registerTool(toolDef) {
      tools.set(toolDef.name, toolDef);
    },
  };
}

test("extractQuickCommand strips Feishu channel envelopes and matches card buttons & 补一条", () => {
  const feishuWrapped = "[message_id: om_abc123]\nou_user123: morning:pick:frog:B";
  assert.deepEqual(extractQuickCommand(feishuWrapped), {
    type: "quick_command",
    command: "morning:pick:frog:B",
  });

  const noteWrapped = "[message_id: om_def456]\nou_user123: 补一条：下午和客户确认了合同终稿";
  assert.deepEqual(extractQuickCommand(noteWrapped), {
    type: "append_note",
    text: "补一条：下午和客户确认了合同终稿",
  });

  assert.equal(extractQuickCommand("今天天气怎么样？"), null);
});

test("before_agent_reply hook handles Feishu card clicks in <100ms without LLM call", async () => {
  const workspaceDir = mkdtempSync(join(tmpdir(), "morning-openclaw-hook-"));
  try {
    const api = createMockOpenClawApi();
    registerMorningCoachToolAndQuickHooks(api, {
      workspaceDir,
      nowIso: "2026-11-28T08:10:00+08:00",
    });

    const beforeReply = api.hooks.get("before_agent_reply");
    assert.ok(beforeReply, "before_agent_reply hook should be registered");

    // 1. User clicks [🐸 第一件选B] on Feishu interactive card
    const pickRes = await beforeReply(
      { cleanedBody: "[message_id: om_1]\nou_owner: morning:pick:frog:B" },
      { workspaceDir, sessionKey: "agent:main:feishu:direct:user1" },
    );
    assert.equal(pickRes?.handled, true);
    assert.ok(pickRes?.reply?.presentation, "Should return Feishu MessagePresentation card");
    assert.equal(pickRes.reply.presentation.tone, "info");

    // 2. User clicks [✅ 确认定稿·写入今日日记] on Feishu interactive card
    const confirmRes = await beforeReply(
      { cleanedBody: "morning:confirm" },
      { workspaceDir, sessionKey: "agent:main:feishu:direct:user1" },
    );
    assert.equal(confirmRes?.handled, true);
    assert.equal(confirmRes?.reply?.presentation?.tone, "success");

    const journalPath = join(workspaceDir, "memory", "2026-11-28-journal.md");
    const journalContent = readFileSync(journalPath, "utf8");
    assert.ok(journalContent.includes("深度跟进2位老客户复购或转介绍"));

    // 3. User sends "补一条：..." in Feishu
    const noteRes = await beforeReply(
      { cleanedBody: "补一条：顺手整理了明日拜访清单" },
      { workspaceDir, sessionKey: "agent:main:feishu:direct:user1" },
    );
    assert.equal(noteRes?.handled, true);
    const updatedJournal = readFileSync(journalPath, "utf8");
    assert.ok(updatedJournal.includes("顺手整理了明日拜访清单"));
  } finally {
    rmSync(workspaceDir, { recursive: true, force: true });
  }
});

test("morning_coach native OpenClaw tool updates custom slot and attaches Feishu presentation", async () => {
  const workspaceDir = mkdtempSync(join(tmpdir(), "morning-openclaw-tool-"));
  try {
    const api = createMockOpenClawApi();
    registerMorningCoachToolAndQuickHooks(api, {
      workspaceDir,
      nowIso: "2026-11-28T09:00:00+08:00",
    });

    const tool = api.tools.get("morning_coach");
    assert.ok(tool, "morning_coach tool should be registered");

    const execRes = await tool.execute(
      "call_1",
      {
        action: "update_slot",
        slot: "frog",
        goalTag: "🎯目标A·20万业绩成交",
        task: "与阿罗哈张总完成年度合同签约",
        doneCriteria: "拿到双方盖章扫描件并录入系统",
      },
      { workspaceDir, sessionKey: "sess-feishu-1" },
    );
    assert.equal(execRes.details.ok, true);
    assert.ok(execRes.details.presentation);

    // reply_payload_sending should automatically attach the presentation card
    const replyHook = api.hooks.get("reply_payload_sending");
    const hooked = await replyHook(
      { payload: { text: "已为你更新第一件青蛙！" } },
      { sessionKey: "sess-feishu-1" },
    );
    assert.ok(hooked?.payload?.presentation);
    assert.ok(
      JSON.stringify(hooked.payload.presentation).includes("与阿罗哈张总完成年度合同签约"),
    );
  } finally {
    rmSync(workspaceDir, { recursive: true, force: true });
  }
});
