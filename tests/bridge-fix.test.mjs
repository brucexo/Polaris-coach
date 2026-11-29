// ============================================================================
// 晨间 V2 桥修复 · T1–T6 失败测试（TDD 红阶段草案）
// ----------------------------------------------------------------------------
// 背景（2026-10-11 实测）：MORNING_V2_CONTRACT 从 App/webchat 通道的回复里输出时
// 接账环节不处理（状态文件两次实测未入账，turnLog 为空）；同结构契约从微信轮
// 输出则当场入账成功。
//
// 修复方向（未实施，本文件编码的是【修复后的期望行为】）：
//   ① 接账判定从「输出通道是否微信」改为「该会话当天是否存在激活晨间状态
//      （state/morning 文件存在且 status 为 awaiting_*）」；
//   ② normalizer.py 增「App 按钮选项原文（含字母前缀）= 合法证据」规则。
//
// ⚠️ 本文件只写测试，不改任何生产代码。标【当前红】的用例在修复落地前必然
// 失败——失败即验收目标，不是测试写错。每条用例的红/绿基线见各 test 注释。
//
// 【写死的约定（实现者必须照此落地，或改本测试并说明理由）】
//   · mirror 标记：桥回放进会话的系统消息，prompt 以 "[mirror:morning-bridge]"
//     前缀标识（T3/T5a 的行为定义基础）。
//
// 【明示的假设（如与实测不符需回来改测试）】
//   · App 会话的 sessionKey 形态取 "agent:main:webchat:direct:app-user-001"；
//     测试只依赖「该会话不是 originSessionKeys 成员」这一点，具体形态以桥
//     实测日志为准。
//   · App 客户端与微信为同一账号，event/ctx 携带的 senderId == ownerSenderId
//     （senderIdFor 的 direct 分支）。若实测 App senderId 不是微信 id，主人
//     身份校验（normalizer.require_owner）需要另行扩展——这是修复方案必须
//     回答的缺口，本测试不替实现者定。
//
// 【已知基建缺口】
//   · hook-adapter.mjs 的 invokeLiveSafeWriter 在 live finalize 成功后会
//     spawnDetached 真实安全写入器（DEFAULT_SAFE_WRITER），没有 dispatcher
//     注入点。T5c/T6 用现有 options.safeWriterPath 指到临时目录的 stub 脚本
//     （生产从未被触碰），stub 落一个标记文件作为「写入交接已发生」的证明。
//     若未来给了注入点，建议改用 fake dispatcher 断言调用参数。
// ============================================================================

import assert from "node:assert/strict";
import { chmodSync, existsSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import test from "node:test";

import {
  registerMorningV2ShadowHooks,
  runNormalizer,
} from "../plugin/hook-adapter.mjs";

const ROOT = resolve(import.meta.dirname, "..");
const LIVE_FIXTURE = join(ROOT, "fixtures", "live-state.json");

const OWNER_ID = "example_owner_001@im.wechat";
const WECHAT_KEY =
  "agent:main:openclaw-weixin:direct:example_owner_001@im.wechat";
// App/webchat 通道会话：不在 originSessionKeys 里（提案只投递到了微信）。
const APP_KEY = "agent:main:webchat:direct:app-user-001";
// 生产 openclaw.json 里 expectedSenderId 的原始大小写（混合大小写）；而状态文件内
// ownerSenderId / originSessionKeys 是全小写。这层大小写差是 2026-10-11 演练缺口C
// 复现的一环：定时任务轮 ctx.senderId 为空时，钩子兜底填配置值（混合大小写），
// 与状态内全小写机主做【大小写敏感】比较就对不上 → owner 先拦。
const OWNER_ID_MIXED = "Example_Owner_001@im.wechat";
// 演练现场的 prompt 形态：自动化指令文本（不是用户选择，也不含任何选项原文）。
// 不能以 "[mirror:morning-bridge]"/"（选择题已超时" 开头（会被桥按系统消息丢弃）。
const AUTOMATION_PROMPT =
  "（自动化跟进）请检查晨间三件事的收尾进度并继续推进；本条由定时任务发起，不是用户输入。";

const T0 = "2026-10-11T08:00:00+08:00";

function liveContract({ turnId, baseRevision = 1, intent = "update", replyKind = "draft_update", operations, extra = {} }) {
  return {
    schemaVersion: 1,
    proposalId: "M-20261011-BRIDGE",
    baseRevision,
    turnId,
    intent,
    replyKind,
    operations,
    ...extra,
  };
}

function reply(visible, contract) {
  return `${visible}\n<!-- MORNING_V2_CONTRACT\n${JSON.stringify(contract)}\n-->`;
}

// live 模式可见回复的合规骨架（缺 📊 流程｜/Main Agent/normalizer.py 会被打回）。
const LIVE_BAR =
  "\n📊 流程｜✅生成〔⚙️morning_delivery.py〕→ ✅选择〔🤖Main Agent→⚙️hook-adapter.mjs→⚙️normalizer.py〕→ ⏳收拢（90秒反悔窗口）→ ⬜确认 → ⬜写入 → ⬜完成";

function completeUpdateOps(evidence) {
  return [
    { slot: "frog", action: "select", choice: "A", evidence },
    { slot: "p2", action: "select", choice: "B", evidence },
    { slot: "p3", action: "select", choice: "B", evidence },
  ];
}

function completeUpdateReply({ turnId, evidence, baseRevision = 1 }) {
  return reply(
    "已收到你的三件事选择：第一件完成著作权案证据目录，第二件推进 AI 商业化最小产出，第三件不安排（留缓冲）。90秒内可反悔，之后自动收拢。" +
      LIVE_BAR,
    liveContract({ turnId, baseRevision, operations: completeUpdateOps(evidence) }),
  );
}

function settleReply({ turnId, baseRevision }) {
  return reply(
    "⏰ 90秒到了，系统已收拢。请确认今天就按这版执行：🐸 完成著作权案证据目录 🥈 推进 AI 商业化最小产出 🥉 不安排。没有问题请回复\"确认定稿\"。" +
      "\n📊 流程｜✅生成 → ✅选择 → ✅收拢〔⚙️hook-adapter.mjs计时→⚙️normalizer.py冻结〕→ ⬜确认（等你）→ ⬜写入 → ⬜完成",
    liveContract({ turnId, baseRevision, intent: "settle", replyKind: "final_confirmation", operations: [] }),
  );
}

function finalizeReply({ turnId, baseRevision, draftHash }) {
  return reply(
    "✅ 已确认定稿，交给安全写入器处理，完成后发你文件。" +
      "\n📊 流程｜✅生成 → ✅选择 → ✅收拢 → ✅确认〔🤖Main Agent→⚙️hook-adapter.mjs→⚙️normalizer.py〕→ ⏳写入〔⚙️morning_pending_processor.py〕→ ⬜完成",
    liveContract({ turnId, baseRevision, intent: "finalize", replyKind: "safe_write_requested", operations: [], extra: { draftHash } }),
  );
}

// 建一个 live 模式 harness。defaults 对象被原样返回，方便逐轮改 nowIso
// （hook-adapter 每轮经 pluginConfig(ctx, defaults) 现读）。
function setupLiveHarness({
  nowIso = T0,
  settleScheduler = "off",
  safeWriterPath,
  // 默认用全小写 OWNER_ID（与既有用例基线一致）；复现生产缺口C时注入
  // OWNER_ID_MIXED，逐字复刻 openclaw.json 里的原始大小写。
  expectedSenderId = OWNER_ID,
} = {}) {
  const directory = mkdtempSync(join(tmpdir(), "morning-v2-bridge-"));
  const statePath = join(directory, "2026-10-11-morning.json");
  writeFileSync(statePath, readFileSync(LIVE_FIXTURE));
  const handlers = new Map();
  const api = { on(name, handler, options) { handlers.set(name, { handler, options }); } };
  const defaults = {
    mode: "live",
    statePath,
    auditPath: join(directory, "audit.jsonl"),
    // [六轮] 回条判定日志默认落临时目录，测试不污染 /tmp/morning-evidence-debug.jsonl
    ackDecisionLogPath: join(directory, "ack-decisions.jsonl"),
    expectedSenderId,
    settleScheduler,
    nowIso,
  };
  if (safeWriterPath) defaults.safeWriterPath = safeWriterPath;
  registerMorningV2ShadowHooks(api, defaults);
  const call = (name) => handlers.get(name).handler;
  return {
    directory,
    statePath,
    defaults,
    beforePromptBuild: (event, ctx) => call("before_prompt_build")(event, ctx),
    finalize: (event, ctx) => call("before_agent_finalize")(event, ctx),
    messageSending: (event, ctx) => call("message_sending")(event, ctx),
    readState: () => JSON.parse(readFileSync(statePath, "utf8")),
    cleanup() {
      rmSync(directory, { recursive: true, force: true });
    },
  };
}

const userCtx = (sessionKey, runId, extra = {}) => ({
  sessionKey,
  trigger: "user",
  runId,
  senderId: OWNER_ID,
  ...extra,
});

async function waitFor(predicate, timeoutMs = 3000, stepMs = 100) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (predicate()) return true;
    await new Promise((r) => setTimeout(r, stepMs));
  }
  return predicate();
}

// ----------------------------------------------------------------------------
// T1 —— 桥修复主目标：App/webchat 会话输出的合法契约必须入账
// 修复方向①：接账判定 = 当天是否存在激活晨间状态，与输出通道无关。
// 现状（红）：before_prompt_build 被 S2 originSessionKeys 白名单挡住不捕获，
// before_agent_finalize 兜底同样被白名单挡 → decision=undefined，状态不动。
// ----------------------------------------------------------------------------
test("T1 桥修复·非微信通道(App/webchat)输出的合法契约 → 应入账（当前红=修复目标）", async () => {
  const h = setupLiveHarness();
  try {
    const ctx = userCtx(APP_KEY, "turn-app-1");
    // App 会话轮：用户在面板点了 1A 2B 3B（按钮含字母前缀的形态）
    await h.beforePromptBuild({ prompt: "1A 2B 3B" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-app-1",
        turnId: "turn-app-1",
        sessionKey: APP_KEY,
        prompt: "1A 2B 3B",
        messages: [{ role: "user", content: "1A 2B 3B" }],
        lastAssistantMessage: completeUpdateReply({ turnId: "turn-app-1", evidence: "1A" }),
      },
      ctx,
    );
    // 逐条断言「入账」的可观测效果；decision 不再是 undefined 是最低门槛。
    assert.equal(decision?.action, "continue", "App 会话的合法契约轮必须得到 continue 决定（修复前是 undefined=被吞）");
    const state = h.readState();
    assert.equal(state.stateRevision, 2, "状态必须前进一版");
    assert.equal(state.status, "draft_ready");
    assert.equal(state.turnLog.length, 1, "turnLog 必须记下这一轮（实测两次为空的就是它）");
    assert.equal(state.turnLog[0].intent, "update");
    assert.ok(state.processedTurnIds.includes("turn-app-1"));
    // 注意：本测试刻意不断言 prependContext（注入）——注入范围是 S2 白名单的
    // 职责，修复可以只放宽接账（走兜底恢复路径），也可以连注入一起放宽；
    // 本测试锁定的是接账结果，不约束实现路径。
  } finally {
    h.cleanup();
  }
});

// ----------------------------------------------------------------------------
// T2 —— 回归保护：微信通道输出 → 照常入账（当前绿）
// ----------------------------------------------------------------------------
test("T2 回归·同场景微信通道输出 → 入账（当前绿）", async () => {
  const h = setupLiveHarness();
  try {
    const ctx = userCtx(WECHAT_KEY, "turn-wx-1");
    await h.beforePromptBuild({ prompt: "1A 2B 3B" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-wx-1",
        turnId: "turn-wx-1",
        sessionKey: WECHAT_KEY,
        lastAssistantMessage: completeUpdateReply({ turnId: "turn-wx-1", evidence: "1A" }),
      },
      ctx,
    );
    assert.equal(decision?.action, "continue");
    const state = h.readState();
    assert.equal(state.stateRevision, 2);
    assert.equal(state.status, "draft_ready");
    assert.equal(state.turnLog.length, 1);
    // 三件齐 → 90 秒反悔窗口武装
    assert.ok(state.debounceUntil, "草案完整后 debounceUntil 必须武装");
    assert.equal(
      Date.parse(state.debounceUntil),
      Date.parse(T0) + 90_000,
      "debounceUntil 应为 nowIso+90s",
    );
  } finally {
    h.cleanup();
  }
});

// ----------------------------------------------------------------------------
// T3 —— mirror 标记（行为定义，当前红）：桥回放的消息不得再入账/触发新轮
// 约定：prompt 以 "[mirror:morning-bridge]" 前缀标识系统回放。
// 现状（红）：微信白名单会话会把 mirror 消息当普通用户轮，注入协议+入账。
// ----------------------------------------------------------------------------
test("T3 mirror:morning-bridge 标记 → 不注入、不入账、不触发新轮（行为定义，当前红）", async () => {
  const h = setupLiveHarness();
  try {
    const mirrorPrompt = "[mirror:morning-bridge] 用户在App上选择：1A 2B 3B";
    const ctx = userCtx(WECHAT_KEY, "turn-mirror-1");
    const injected = await h.beforePromptBuild({ prompt: mirrorPrompt }, ctx);
    assert.equal(injected, undefined, "mirror 回放消息不得触发新轮（不应注入晨间协议）");
    const decision = await h.finalize(
      {
        runId: "turn-mirror-1",
        turnId: "turn-mirror-1",
        sessionKey: WECHAT_KEY,
        prompt: mirrorPrompt,
        messages: [{ role: "user", content: mirrorPrompt }],
        lastAssistantMessage: completeUpdateReply({ turnId: "turn-mirror-1", evidence: "1A" }),
      },
      ctx,
    );
    assert.equal(decision, undefined, "mirror 轮的 finalize 不得产生决定");
    const state = h.readState();
    assert.equal(state.stateRevision, 1, "mirror 消息不得推进状态");
    assert.equal(state.turnLog.length, 0, "mirror 消息不得产生入账");
    assert.deepEqual(state.processedTurnIds, []);
  } finally {
    h.cleanup();
  }
});

// ----------------------------------------------------------------------------
// T4 —— 防抖窗口内 App 答A、微信改B：两条都必须入账，最终记 B
// 现状（红）：App 那条被吞 → turnLog 只有 1 条（虽然最终槽位恰好也是B，
// 但A那条凭空消失，审计断链；且防抖计时基线错乱）。
// ----------------------------------------------------------------------------
test("T4 90秒防抖窗口内 App答A后微信改B → 两条都入账且最终记B（当前红）", async () => {
  const h = setupLiveHarness({ nowIso: T0 });
  try {
    // 第一轮：App 上完整选择（frog=A, p2=B, p3=B）→ 三件齐，防抖武装
    const t1 = Date.parse(T0);
    const appCtx = userCtx(APP_KEY, "turn-app-a");
    await h.beforePromptBuild({ prompt: "1A 2B 3B" }, appCtx);
    await h.finalize(
      {
        runId: "turn-app-a",
        turnId: "turn-app-a",
        sessionKey: APP_KEY,
        prompt: "1A 2B 3B",
        messages: [{ role: "user", content: "1A 2B 3B" }],
        lastAssistantMessage: completeUpdateReply({ turnId: "turn-app-a", evidence: "1A" }),
      },
      appCtx,
    );
    // 第二轮：30秒内微信改B（frog: A→B）。用户完整重述三件事；契约的
    // baseRevision 从状态文件现读——模拟真实链路：注入协议告诉模型的
    // 就是「当前 revision」，契约跟着它走。这样无论修复前后，第二轮本身
    // 都能过校验，红点精确落在「第一条没入账」上（turnLog 条数）。
    const now2 = new Date(t1 + 30_000).toISOString();
    h.defaults.nowIso = now2;
    const revNow = h.readState().stateRevision;
    const wxCtx = userCtx(WECHAT_KEY, "turn-wx-b");
    await h.beforePromptBuild({ prompt: "1B 2B 3B" }, wxCtx);
    const decision2 = await h.finalize(
      {
        runId: "turn-wx-b",
        turnId: "turn-wx-b",
        sessionKey: WECHAT_KEY,
        lastAssistantMessage: reply(
          "已把第一件换成：处理客户账目收尾。90秒反悔窗口重新计时。" + LIVE_BAR,
          liveContract({ turnId: "turn-wx-b", baseRevision: revNow, operations: [
            { slot: "frog", action: "select", choice: "B", evidence: "1B" },
            { slot: "p2", action: "select", choice: "B", evidence: "2B" },
            { slot: "p3", action: "select", choice: "B", evidence: "3B" },
          ] }),
        ),
      },
      wxCtx,
    );
    assert.equal(decision2?.action, "continue");
    const state = h.readState();
    assert.equal(state.turnLog.length, 2, "App答A与微信改B两条都必须入账（修复前 App 那条被吞）");
    assert.ok(state.processedTurnIds.includes("turn-app-a"), "App 轮的 turnId 必须在 processedTurnIds 里");
    assert.ok(state.processedTurnIds.includes("turn-wx-b"));
    assert.equal(state.workingDraft.frog.task, "处理客户账目收尾", "最终第一件必须是 B 选项原文");
    // 防抖窗口以第二条（改B）为基准重置
    assert.equal(
      Date.parse(state.debounceUntil),
      Date.parse(now2) + 90_000,
      "debounceUntil 必须按改B那轮重置（A轮的窗口作废）",
    );
  } finally {
    h.cleanup();
  }
});

// ----------------------------------------------------------------------------
// T5a —— ask_user 超时系统通知（行为定义，当前红）：
// 「（选择题已超时…）」是系统代发通知，不是用户意志；不得以它为 evidence
// 入账 update。识别机制建议复用 T3 的 mirror 标记或 trigger=system（由实现
// 定），本测试锁定可观测行为：状态不动、不入账。
// 现状（红）：文案逐字在 prompt 里，evidence 校验通过，被当成正常 update 入账。
// ----------------------------------------------------------------------------
test("T5a ask_user超时系统通知 → 不得作为用户证据入账（行为定义，当前红）", async () => {
  const h = setupLiveHarness();
  try {
    const notice = "（选择题已超时…）";
    const ctx = userCtx(WECHAT_KEY, "turn-timeout-1");
    await h.beforePromptBuild({ prompt: notice }, ctx);
    await h.finalize(
      {
        runId: "turn-timeout-1",
        turnId: "turn-timeout-1",
        sessionKey: WECHAT_KEY,
        prompt: notice,
        messages: [{ role: "user", content: notice }],
        lastAssistantMessage: reply(
          "已按超时通知把三件事记为默认安排。" + LIVE_BAR,
          liveContract({ turnId: "turn-timeout-1", operations: [
            { slot: "frog", action: "select", choice: "A", evidence: "选择题已超时" },
            { slot: "p2", action: "select", choice: "B", evidence: "选择题已超时" },
            { slot: "p3", action: "select", choice: "B", evidence: "选择题已超时" },
          ] }),
        ),
      },
      ctx,
    );
    const state = h.readState();
    assert.equal(state.stateRevision, 1, "超时系统通知不得推进状态");
    assert.equal(state.turnLog.length, 0, "超时系统通知不得入账");
    assert.equal(state.status, "awaiting_user");
  } finally {
    h.cleanup();
  }
});

// ----------------------------------------------------------------------------
// T5b —— App 面板自由文本自定义（当前红）：选项原文以外的自由文本是合法证据，
// 走 replace 落槽。normalizer 的 replace+evidence 规则本来就支持自由文本
// （微信轮今天就能绿），这里的红点在 App 会话接账。
// ----------------------------------------------------------------------------
test("T5b App面板自定义输入（自由文本）→ replace入账（当前红）", async () => {
  const h = setupLiveHarness();
  try {
    const freeText = "第一件换成：给公众号写晨间流程复盘";
    const ctx = userCtx(APP_KEY, "turn-app-free");
    await h.beforePromptBuild({ prompt: freeText }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-app-free",
        turnId: "turn-app-free",
        sessionKey: APP_KEY,
        prompt: freeText,
        messages: [{ role: "user", content: freeText }],
        lastAssistantMessage: reply(
          "第一件已换成：给公众号写晨间流程复盘。还差第二件、第三件，请继续选择，或回复\"第三件不排\"。" + LIVE_BAR,
          liveContract({ turnId: "turn-app-free", replyKind: "needs_input", operations: [
            { slot: "frog", action: "replace", value: "给公众号写晨间流程复盘", evidence: "给公众号写晨间流程复盘" },
          ] }),
        ),
      },
      ctx,
    );
    assert.equal(decision?.action, "continue");
    const state = h.readState();
    assert.equal(state.stateRevision, 2);
    assert.equal(state.workingDraft.frog.task, "给公众号写晨间流程复盘");
    assert.equal(state.status, "awaiting_user", "只落了一件，仍等待补齐");
    assert.equal(state.turnLog.length, 1);
  } finally {
    h.cleanup();
  }
});

// ----------------------------------------------------------------------------
// T5b2 —— 修复方向②的行为定义（当前红）：App 按钮选项原文（含字母前缀）
// 是合法证据。用户消息只有 "1A 2B 3B" 时，模型引选项全文
// "1A 完成著作权案证据目录" 应通过 evidence 校验（按 proposal 映射解析），
// 而不是被打回「操作证据不在用户原话中」。
// ----------------------------------------------------------------------------
test("T5b2 App按钮选项原文（含字母前缀）作为evidence → 合法（行为定义，当前红）", async () => {
  const h = setupLiveHarness();
  try {
    const ctx = userCtx(WECHAT_KEY, "turn-wx-label");
    await h.beforePromptBuild({ prompt: "1A 2B 3B" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-wx-label",
        turnId: "turn-wx-label",
        sessionKey: WECHAT_KEY,
        lastAssistantMessage: reply(
          "已收到你的三件事选择。" + LIVE_BAR,
          liveContract({ turnId: "turn-wx-label", operations: [
            { slot: "frog", action: "select", choice: "A", evidence: "1A 完成著作权案证据目录" },
            { slot: "p2", action: "select", choice: "B", evidence: "2B 推进 AI 商业化最小产出" },
            { slot: "p3", action: "select", choice: "B", evidence: "3B 不排第三件，留缓冲" },
          ] }),
        ),
      },
      ctx,
    );
    assert.equal(decision?.action, "continue", "按钮选项全文（含字母前缀）必须被视为合法 evidence");
    const state = h.readState();
    assert.equal(state.stateRevision, 2);
    assert.equal(state.status, "draft_ready");
  } finally {
    h.cleanup();
  }
});

// ----------------------------------------------------------------------------
// T5c —— 答完立即发定稿口令：finalize 必须 draftHash 绑定。
// 负例（当前绿，回归）：错 hash 被拒，状态停在待确认。
// ----------------------------------------------------------------------------
test("T5c-负例 回归·收拢后用错误draftHash确认 → 拒绝（当前绿）", async () => {
  const h = setupLiveHarness();
  try {
    // 准备：微信轮完成 update → 90秒后系统 settle → awaiting_final_confirmation
    const ctx1 = userCtx(WECHAT_KEY, "turn-c1");
    await h.beforePromptBuild({ prompt: "1A 2B 3B" }, ctx1);
    await h.finalize(
      { runId: "turn-c1", turnId: "turn-c1", sessionKey: WECHAT_KEY,
        lastAssistantMessage: completeUpdateReply({ turnId: "turn-c1", evidence: "1A" }) },
      ctx1,
    );
    h.defaults.nowIso = new Date(Date.parse(T0) + 120_000).toISOString();
    const settlePrompt = "MORNING_V2_SETTLE proposalId=M-20261011-BRIDGE revision=2";
    const sysCtx = { sessionKey: WECHAT_KEY, trigger: "system", runId: "turn-c1-settle", senderId: "" };
    await h.beforePromptBuild({ prompt: settlePrompt }, sysCtx);
    await h.finalize(
      { runId: "turn-c1-settle", turnId: "turn-c1-settle", sessionKey: WECHAT_KEY,
        lastAssistantMessage: settleReply({ turnId: "turn-c1-settle", baseRevision: 2 }) },
      sysCtx,
    );
    let state = h.readState();
    assert.equal(state.status, "awaiting_final_confirmation");
    assert.equal(state.draftHash.length, 64);

    // 错 hash 的 finalize 必须被打回
    h.defaults.nowIso = new Date(Date.parse(T0) + 150_000).toISOString();
    const ctx2 = userCtx(WECHAT_KEY, "turn-c1-wronghash");
    await h.beforePromptBuild({ prompt: "确认定稿" }, ctx2);
    const decision = await h.finalize(
      { runId: "turn-c1-wronghash", turnId: "turn-c1-wronghash", sessionKey: WECHAT_KEY,
        lastAssistantMessage: finalizeReply({ turnId: "turn-c1-wronghash", baseRevision: 3, draftHash: "0".repeat(64) }) },
      ctx2,
    );
    assert.equal(decision?.action, "revise");
    assert.match(decision.reason, /draftHash/);
    state = h.readState();
    assert.equal(state.status, "awaiting_final_confirmation", "错 hash 不得确认");
    assert.equal(state.stateRevision, 3);
  } finally {
    h.cleanup();
  }
});

// ----------------------------------------------------------------------------
// T5c 正例（当前红）：收拢通知发出后用户立即在 App 上确认（正确 draftHash）
// → 修复后必须确认成功。当前 App 轮接账被吞 → 红。
// 写入交接用 options.safeWriterPath 指向临时 stub（见文件头「已知基建缺口」）。
// ----------------------------------------------------------------------------
test("T5c-正例 答完立即在App发定稿口令（draftHash绑定）→ confirmed（当前红）", async () => {
  const h = setupLiveHarness();
  try {
    const stubPath = join(h.directory, "stub-safe-writer.py");
    writeFileSync(
      stubPath,
      "import sys\nfrom pathlib import Path\nPath(sys.argv[1] + '.safe-writer-invoked').write_text('ok', encoding='utf-8')\n",
    );
    h.defaults.safeWriterPath = stubPath;

    // 准备：微信轮 update → settle → 待确认
    const ctx1 = userCtx(WECHAT_KEY, "turn-c2");
    await h.beforePromptBuild({ prompt: "1A 2B 3B" }, ctx1);
    await h.finalize(
      { runId: "turn-c2", turnId: "turn-c2", sessionKey: WECHAT_KEY,
        lastAssistantMessage: completeUpdateReply({ turnId: "turn-c2", evidence: "1A" }) },
      ctx1,
    );
    h.defaults.nowIso = new Date(Date.parse(T0) + 120_000).toISOString();
    const settlePrompt = "MORNING_V2_SETTLE proposalId=M-20261011-BRIDGE revision=2";
    const sysCtx = { sessionKey: WECHAT_KEY, trigger: "system", runId: "turn-c2-settle", senderId: "" };
    await h.beforePromptBuild({ prompt: settlePrompt }, sysCtx);
    await h.finalize(
      { runId: "turn-c2-settle", turnId: "turn-c2-settle", sessionKey: WECHAT_KEY,
        lastAssistantMessage: settleReply({ turnId: "turn-c2-settle", baseRevision: 2 }) },
      sysCtx,
    );
    const frozen = h.readState();
    assert.equal(frozen.status, "awaiting_final_confirmation");

    // App 上立即确认（正确 draftHash）
    h.defaults.nowIso = new Date(Date.parse(T0) + 150_000).toISOString();
    const appCtx = userCtx(APP_KEY, "turn-c2-app");
    await h.beforePromptBuild({ prompt: "确认定稿" }, appCtx);
    const decision = await h.finalize(
      { runId: "turn-c2-app", turnId: "turn-c2-app", sessionKey: APP_KEY,
        prompt: "确认定稿",
        messages: [{ role: "user", content: "确认定稿" }],
        lastAssistantMessage: finalizeReply({ turnId: "turn-c2-app", baseRevision: 3, draftHash: frozen.draftHash }) },
      appCtx,
    );
    assert.equal(decision?.action, "continue", "App 上的合法确认（正确 draftHash）必须被接账并放行");
    const state = h.readState();
    assert.equal(state.status, "confirmed", "App 确认轮必须把状态推进到 confirmed");
    assert.equal(state.confirmedDraftHash, frozen.draftHash, "确认必须绑定冻结时的 draftHash");
    assert.equal(state.turnLog.at(-1).intent, "finalize");
    // 写入交接必须发生（stub 标记文件出现 = 安全写入器被交接）
    const handedOff = await waitFor(() => existsSync(`${h.statePath}.safe-writer-invoked`));
    assert.ok(handedOff, "finalize 通过后必须交接安全写入器（stub 标记未出现=交接没发生）");
  } finally {
    h.cleanup();
  }
});

// ----------------------------------------------------------------------------
// T6 —— 假状态全链路（当前绿，回归+交接证明）：
// 生成（提案已在状态里）→ 契约 update → 90秒后收拢 settle → 确认 finalize
// → 写入交接（stub）→ 全程不产生真实日记文件。
// ----------------------------------------------------------------------------
test("T6 假状态全链路：生成→契约→收拢→确认→写入交接，全程影子外无真实写入（当前绿）", async () => {
  const h = setupLiveHarness({ nowIso: T0 });
  try {
    const stubPath = join(h.directory, "stub-safe-writer.py");
    writeFileSync(
      stubPath,
      "import sys\nfrom pathlib import Path\nPath(sys.argv[1] + '.safe-writer-invoked').write_text('ok', encoding='utf-8')\n",
    );
    h.defaults.safeWriterPath = stubPath;

    // ① 契约：完整 update（微信轮）
    const ctx1 = userCtx(WECHAT_KEY, "t6-update");
    await h.beforePromptBuild({ prompt: "1A 2B 3B" }, ctx1);
    const d1 = await h.finalize(
      { runId: "t6-update", turnId: "t6-update", sessionKey: WECHAT_KEY,
        lastAssistantMessage: completeUpdateReply({ turnId: "t6-update", evidence: "1A" }) },
      ctx1,
    );
    assert.equal(d1?.action, "continue");
    let state = h.readState();
    assert.equal(state.status, "draft_ready");
    assert.equal(state.stateRevision, 2);

    // ② 收拢：90 秒后系统 settle
    h.defaults.nowIso = new Date(Date.parse(T0) + 120_000).toISOString();
    const settlePrompt = "MORNING_V2_SETTLE proposalId=M-20261011-BRIDGE revision=2";
    const sysCtx = { sessionKey: WECHAT_KEY, trigger: "system", runId: "t6-settle", senderId: "" };
    await h.beforePromptBuild({ prompt: settlePrompt }, sysCtx);
    const d2 = await h.finalize(
      { runId: "t6-settle", turnId: "t6-settle", sessionKey: WECHAT_KEY,
        lastAssistantMessage: settleReply({ turnId: "t6-settle", baseRevision: 2 }) },
      sysCtx,
    );
    assert.equal(d2?.action, "continue");
    state = h.readState();
    assert.equal(state.status, "awaiting_final_confirmation");
    assert.equal(state.draftHash.length, 64);
    assert.ok(state.draftFinal, "冻结稿必须落盘");
    assert.ok(state.journalPreHash === null, "tmp 工作区无日记，预哈希应为空");

    // ③ 确认：finalize（正确 draftHash）
    h.defaults.nowIso = new Date(Date.parse(T0) + 150_000).toISOString();
    const ctx3 = userCtx(WECHAT_KEY, "t6-finalize");
    await h.beforePromptBuild({ prompt: "确认定稿" }, ctx3);
    const d3 = await h.finalize(
      { runId: "t6-finalize", turnId: "t6-finalize", sessionKey: WECHAT_KEY,
        lastAssistantMessage: finalizeReply({ turnId: "t6-finalize", baseRevision: 3, draftHash: state.draftHash }) },
      ctx3,
    );
    assert.equal(d3?.action, "continue");
    state = h.readState();
    assert.equal(state.status, "confirmed");
    assert.equal(state.confirmedDraftHash, state.draftHash);
    assert.equal(state.v2Pilot.safeWriter.invoked, false, "状态只登记交接请求，写入由安全写入器完成");
    assert.ok(state.v2Pilot.safeWriter.requestedAt);

    // ④ 写入交接确实发生（stub 标记），且没有真实日记文件被创建
    const handedOff = await waitFor(() => existsSync(`${h.statePath}.safe-writer-invoked`));
    assert.ok(handedOff, "确认后必须交接安全写入器");
    assert.equal(state.turnLog.length, 3, "update/settle/finalize 三轮全部入账");
    const files = readdirSync(h.directory);
    assert.ok(!files.some((f) => f.endsWith("-journal.md")), "全链路不得创建真实日记文件");
    // live 模式的三轮 normalizer 结果都是真实接账（shadowOnly=false）：
    // 由状态机特征验证——只有 live finalize 才会写 v2Pilot（上一组断言已过）。
    assert.equal(state.mode, "live");
  } finally {
    h.cleanup();
  }
});

// ============================================================================
// ACK 用例（2026-10-11 桥修复·卡片二，施工时追加）：微信抄送 ack。
// 行为定义：非白名单（非 originSessionKeys 成员）会话入账成功 → 恰调用一次
// ackSender（内容含已收到+三件清单+90秒反悔）；白名单会话入账 → 不调用；
// ackSender 抛异常 → 不影响入账。
// ============================================================================

test("ACK1 非白名单会话(App)入账成功 → 微信抄送ack恰调用一次（桥修复·卡片二）", async () => {
  const h = setupLiveHarness();
  try {
    const ackCalls = [];
    h.defaults.ackSender = async (payload) => {
      ackCalls.push(payload);
    };
    const ctx = userCtx(APP_KEY, "turn-ack-app");
    await h.beforePromptBuild({ prompt: "1A 2B 3B" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-ack-app",
        turnId: "turn-ack-app",
        sessionKey: APP_KEY,
        prompt: "1A 2B 3B",
        messages: [{ role: "user", content: "1A 2B 3B" }],
        lastAssistantMessage: completeUpdateReply({ turnId: "turn-ack-app", evidence: "1A" }),
      },
      ctx,
    );
    assert.equal(decision?.action, "continue", "入账本身必须成功");
    const state = h.readState();
    assert.equal(state.stateRevision, 2);
    assert.equal(ackCalls.length, 1, "非白名单会话入账成功后 ack 必须恰调用一次");
    assert.equal(ackCalls[0].sessionKey, APP_KEY);
    assert.match(ackCalls[0].message, /已收到/, "ack 内容必须含「已收到」");
    assert.match(ackCalls[0].message, /完成著作权案证据目录/, "ack 内容必须含三件清单");
    assert.match(ackCalls[0].message, /90秒/, "ack 内容必须含90秒反悔提示");
    assert.equal(ackCalls[0].statePath, h.statePath);
  } finally {
    h.cleanup();
  }
});

test("ACK2 白名单会话(微信)入账成功 → 不调用ack（桥修复·卡片二）", async () => {
  const h = setupLiveHarness();
  try {
    const ackCalls = [];
    h.defaults.ackSender = async (payload) => {
      ackCalls.push(payload);
    };
    const ctx = userCtx(WECHAT_KEY, "turn-ack-wx");
    await h.beforePromptBuild({ prompt: "1A 2B 3B" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-ack-wx",
        turnId: "turn-ack-wx",
        sessionKey: WECHAT_KEY,
        lastAssistantMessage: completeUpdateReply({ turnId: "turn-ack-wx", evidence: "1A" }),
      },
      ctx,
    );
    assert.equal(decision?.action, "continue", "微信入账本身必须成功");
    assert.equal(h.readState().stateRevision, 2);
    assert.equal(ackCalls.length, 0, "白名单（投递）会话入账不得触发 ack");
  } finally {
    h.cleanup();
  }
});

test("ACK3 ackSender 抛异常 → 入账不受影响（桥修复·卡片二）", async () => {
  const h = setupLiveHarness();
  try {
    h.defaults.ackSender = async () => {
      throw new Error("ack 通道炸了");
    };
    const ctx = userCtx(APP_KEY, "turn-ack-throw");
    await h.beforePromptBuild({ prompt: "1A 2B 3B" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-ack-throw",
        turnId: "turn-ack-throw",
        sessionKey: APP_KEY,
        prompt: "1A 2B 3B",
        messages: [{ role: "user", content: "1A 2B 3B" }],
        lastAssistantMessage: completeUpdateReply({ turnId: "turn-ack-throw", evidence: "1A" }),
      },
      ctx,
    );
    assert.equal(decision?.action, "continue", "ackSender 抛错不得改变入账决定");
    const state = h.readState();
    assert.equal(state.stateRevision, 2, "ackSender 抛错不得阻断状态推进");
    assert.equal(state.turnLog.length, 1, "ackSender 抛错不得影响入账记录");
    assert.ok(state.processedTurnIds.includes("turn-ack-throw"));
  } finally {
    h.cleanup();
  }
});

// ============================================================================
// ACK 五轮用例（2026-10-11 深夜，桥修复五轮）：微信回条＝面板答案必发。
// 行为定义（博哥拍板）：第一封是「今天定了啥」的微信台账记录，不是可选客套。
// 入账轮只要提取到 ask_user 面板答案（四载体任一/内嵌答案块，复用三轮
// extractAskUserAnswersForTurn 同一提取口径）→ 第一封必发，与 originSessionKeys
// 成员资格无关；纯文字轮（无面板答案）在微信(origin成员)会话维持不发
// （回复本身已在微信）。非成员会话的卡片二抄送行为不变。
// ============================================================================

test("ACK4 五轮·微信(origin成员)会话+面板答案入账 → 第一封必发（改前红=修复目标）", async () => {
  const h = setupLiveHarness();
  try {
    const ackCalls = [];
    h.defaults.ackSender = async (payload) => {
      ackCalls.push(payload);
    };
    const ctx = userCtx(WECHAT_KEY, "turn-ack5-panel");
    // 复刻今晚演练现场：用户在微信会话里答 ask_user 面板（载体①直连形态）
    const toolResult = askUserToolResult({
      "q-frog": ["A. 完成著作权案证据目录"],
      "q-p2": ["B. 推进 AI 商业化最小产出"],
      "q-p3": ["B. 不排第三件，留缓冲"],
    });
    await h.beforePromptBuild({ prompt: "回来了。" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-ack5-panel",
        turnId: "turn-ack5-panel",
        sessionKey: WECHAT_KEY,
        prompt: "回来了。",
        messages: [{ role: "user", content: "回来了。" }, toolResult],
        lastAssistantMessage: reply(
          "已收到你的三件事选择。90秒内可反悔，之后自动收拢。" + LIVE_BAR,
          liveContract({ turnId: "turn-ack5-panel", operations: [
            { slot: "frog", action: "select", choice: "A", evidence: "A. 完成著作权案证据目录" },
            { slot: "p2", action: "select", choice: "B", evidence: "B. 推进 AI 商业化最小产出" },
            { slot: "p3", action: "select", choice: "B", evidence: "B. 不排第三件，留缓冲" },
          ] }),
        ),
      },
      ctx,
    );
    assert.equal(decision?.action, "continue", "面板答案轮入账本身必须成功");
    assert.equal(h.readState().stateRevision, 2);
    assert.equal(
      ackCalls.length,
      1,
      "微信(origin成员)会话的面板答案入账也必须发第一封台账（五轮规则：面板答案必发，不看会话身份）",
    );
    assert.match(ackCalls[0].message, /已收到/, "第一封内容必须含「已收到」");
    assert.match(ackCalls[0].message, /完成著作权案证据目录/, "第一封内容必须含三件清单");
    assert.match(ackCalls[0].message, /90秒/, "第一封内容必须含90秒反悔提示");
    assert.equal(ackCalls[0].sessionKey, WECHAT_KEY);
    assert.equal(ackCalls[0].statePath, h.statePath);
  } finally {
    h.cleanup();
  }
});

test("ACK5 五轮守门·微信(origin成员)会话+纯文字无面板答案 → 仍不发第一封", async () => {
  // 与 ACK2 场景同型，但按五轮规则显式锁定边界：面板答案是「必发」的唯一
  // 新触发器；纯文字轮（无任何载体面板答案）在微信会话维持不发。
  const h = setupLiveHarness();
  try {
    const ackCalls = [];
    h.defaults.ackSender = async (payload) => {
      ackCalls.push(payload);
    };
    const ctx = userCtx(WECHAT_KEY, "turn-ack5-text");
    await h.beforePromptBuild({ prompt: "1A 2B 3B" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-ack5-text",
        turnId: "turn-ack5-text",
        sessionKey: WECHAT_KEY,
        prompt: "1A 2B 3B",
        messages: [{ role: "user", content: "1A 2B 3B" }],
        lastAssistantMessage: completeUpdateReply({ turnId: "turn-ack5-text", evidence: "1A" }),
      },
      ctx,
    );
    assert.equal(decision?.action, "continue", "纯文字轮入账本身必须成功");
    assert.equal(h.readState().stateRevision, 2);
    assert.equal(ackCalls.length, 0, "纯文字轮（无面板答案）在微信会话不得发第一封（回复本身已在微信）");
  } finally {
    h.cleanup();
  }
});

// ============================================================================
// ACK 六轮用例（2026-10-11 23:18 生产实锤）：回条触发器双路判定修复。
// 现场：入账成功（自定义「The」经 MORNING_V2_ANSWERS 内嵌答案块兜底通过）但
// 第一封回条未发（无发送记录、无队列、无日志）。录像实证（runId 2a6fbcfc，
// /tmp/morning-finalize-event.json + morning-request-debug.jsonl）：载体②嵌套
// 工具活动在场、evidenceCorpusLen=35 → 判定层 hasPanelAnswers=true 并非断点；
// 真断点在发送层：live 配置无 ackEnabled 键（index.ts 默认 true 与
// openclaw.plugin.json schema default:false 两处打架）→ resolveAckSender 可解
// 析为空 → 静默 return；即便解析成功，旧默认发送器走 gateway_send.mjs
// detached + stdio ignore 的 fire-and-forget，失败零痕迹（20:11 revise 同型
// 病，三轮已收口 revise，六轮补齐 ack）。修复三件套：面板答案轮必发
// （mustSend 绕过 ackEnabled 门控）+ 默认发送器改走 send_or_queue（失败
// 入队、重放哨兵兜底、投递事件落盘）+ 每次判定一行 ack_decision 日志。
// ============================================================================

test("ACK6 六轮·复刻23:18现场(微信origin会话+无工具载体+仅内嵌答案块+不注入ackSender/ackEnabled) → 第一封必发且判定可见（改前红=修复目标）", async () => {
  const h = setupLiveHarness();
  try {
    // 复刻 live 配置形态：不注入 ackSender、不设 ackEnabled/ackTarget
    // （openclaw.json 生产配置里就没有这些键）。ackPython stub 观测
    // send_or_queue 派发；ackSenderScript 吸收器是改前代码的安全网
    // （改前若意外走到旧默认发送器，会被它无害吞掉不真发），改后已退役。
    const markerPath = join(h.directory, "ack6-dispatch.txt");
    const stubPython = join(h.directory, "stub-ack-python.sh");
    writeFileSync(stubPython, `#!/bin/bash\nprintf '%s' "$2" > ${JSON.stringify(markerPath)}\n`);
    chmodSync(stubPython, 0o755);
    const absorber = join(h.directory, "absorb-ack-script.mjs");
    writeFileSync(
      absorber,
      `import { writeFileSync } from "node:fs";\nwriteFileSync(${JSON.stringify(join(h.directory, "absorbed.txt"))}, process.argv.slice(2).join("\\n"));\n`,
    );
    h.defaults.ackPython = stubPython;
    h.defaults.ackSenderScript = absorber; // 改前安全网；改后惰性

    const ctx = userCtx(WECHAT_KEY, "turn-ack6");
    // 现场复刻：messages 无任何 ask_user 工具载体，答案只在回复内嵌块；
    // 第一件自定义「The」，二、三件按钮（今晚真实形态）。
    const answersPayload = { answers: { answers: {
      "q-frog": ["The"],
      "q-p2": ["B. 推进 AI 商业化最小产出"],
      "q-p3": ["B. 不排第三件，留缓冲"],
    } } };
    const visible = "已收到你的三件事选择：The、推进 AI 商业化最小产出、不排第三件（留缓冲）。90秒内可反悔，之后自动收拢。" + LIVE_BAR;
    const contract = liveContract({ turnId: "turn-ack6", operations: [
      { slot: "frog", action: "replace", value: "The", evidence: "The" },
      { slot: "p2", action: "select", choice: "B", evidence: "B. 推进 AI 商业化最小产出" },
      { slot: "p3", action: "select", choice: "B", evidence: "B. 不排第三件，留缓冲" },
    ] });
    const fullReply =
      visible +
      "\n<!-- MORNING_V2_ANSWERS\n" + JSON.stringify(answersPayload) + "\n-->\n" +
      "<!-- MORNING_V2_CONTRACT\n" + JSON.stringify(contract) + "\n-->";
    await h.beforePromptBuild({ prompt: "考" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-ack6",
        turnId: "turn-ack6",
        sessionKey: WECHAT_KEY,
        prompt: "考",
        messages: [{ role: "user", content: "考" }], // 无工具载体（现场实锤）
        lastAssistantMessage: fullReply,
      },
      ctx,
    );
    assert.equal(
      decision?.action,
      "continue",
      `入账必须成功（现场已成功）；实际=${decision?.action}，原因=${decision?.reason}`,
    );
    const state = h.readState();
    assert.equal(state.workingDraft.frog.task, "The", "自定义第一件「The」必须入账");
    assert.equal(state.status, "draft_ready");
    // 第一封必发：默认管线真实派发到 send_or_queue
    const dispatched = await waitFor(() => existsSync(markerPath));
    assert.ok(dispatched, "面板答案轮（仅内嵌答案块）必须经默认管线派发第一封（23:18 现场三无的病根）");
    const code = readFileSync(markerPath, "utf8");
    assert.match(code, /send_or_queue/, "默认发送器必须走 send_or_queue（失败入队+重放哨兵，消灭 fire-and-forget 零痕迹）");
    assert.ok(code.includes(h.statePath), "派发必须绑定当天状态文件");
    assert.match(code, /已收到/, "第一封内容必须含「已收到」");
    assert.match(code, /The/, "第一封内容必须含第一件「The」");
    assert.match(code, /90秒/, "第一封内容必须含90秒反悔提示");
    // 判定可见：每次判定一行 ack_decision
    const decisionLines = readFileSync(join(h.directory, "ack-decisions.jsonl"), "utf8")
      .trim().split("\n").map((l) => JSON.parse(l));
    const ackLine = decisionLines.find((l) => l.kind === "ack_decision");
    assert.ok(ackLine, "回条判定必须留下 ack_decision 日志行（23:18 三无=判定不可见本身是病）");
    assert.equal(ackLine.outcome, "dispatched");
    assert.equal(ackLine.hasPanelAnswers, true, "内嵌答案块必须计入面板答案（合并语料口径）");
    assert.equal(ackLine.sessionKey, WECHAT_KEY);
  } finally {
    h.cleanup();
  }
});

test("ACK7 六轮守门·纯文字轮无面板答案(默认管线) → 仍不发第一封", async () => {
  // 与 ACK5 同场景，但走默认管线（无注入 ackSender）：纯文字轮合并语料为空
  // → 微信(origin成员)会话不派发；改前改后都必须绿。
  const h = setupLiveHarness();
  try {
    const markerPath = join(h.directory, "ack7-dispatch.txt");
    const stubPython = join(h.directory, "stub-ack-python.sh");
    writeFileSync(stubPython, `#!/bin/bash\nprintf '%s' "$2" > ${JSON.stringify(markerPath)}\n`);
    chmodSync(stubPython, 0o755);
    h.defaults.ackPython = stubPython;

    const ctx = userCtx(WECHAT_KEY, "turn-ack7");
    await h.beforePromptBuild({ prompt: "1A 2B 3B" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-ack7",
        turnId: "turn-ack7",
        sessionKey: WECHAT_KEY,
        prompt: "1A 2B 3B",
        messages: [{ role: "user", content: "1A 2B 3B" }],
        lastAssistantMessage: completeUpdateReply({ turnId: "turn-ack7", evidence: "1A" }),
      },
      ctx,
    );
    assert.equal(decision?.action, "continue", "纯文字轮入账必须成功");
    await new Promise((r) => setTimeout(r, 200)); // 默认管线为 detached，给潜在误发留观察窗口
    assert.ok(!existsSync(markerPath), "纯文字轮（合并语料空）在微信会话不得派发第一封（回复本身已在微信）");
    // 判定行守门：改前代码不写判定日志（文件不存在=无 dispatched，天然过）；
    // 改后必须写了也不得出现 dispatched。
    const ackLogPath = join(h.directory, "ack-decisions.jsonl");
    if (existsSync(ackLogPath)) {
      const decisionLines = readFileSync(ackLogPath, "utf8")
        .trim().split("\n").map((l) => JSON.parse(l));
      assert.equal(
        decisionLines.find((l) => l.kind === "ack_decision" && l.outcome === "dispatched"),
        undefined,
        "纯文字轮不得出现 dispatched 判定行",
      );
    }
  } finally {
    h.cleanup();
  }
});

// ============================================================================
// 二轮返工用例（2026-10-11 晚，真实环境演练打出三个缺口 + 博哥拍板的三档证据）：
//   缺口A 证据盲区：按钮答案真实标签是「B. 处理客户账目收尾」（字母+点+空格），
//         旧规则只认「序号+字母+空格」→ 打回。
//   缺口C owner 疑拦：定时任务轮 ctx.senderId 可能为空 + 生产 expectedSenderId
//         是混合大小写、状态内全小写 → require_owner 可能先拦。
//   缺口B 静默丢失：revise 遇到不可回炉轮（弹过 ask_user 等副作用）被运行时
//         丢弃，账未入、无任何用户可见痕迹。
//   三档证据（博哥拍板）：字面直接入账；语义先问后记（match=semantic → 只出
//         确认问题、状态不推进）；都对不上拒。
// ============================================================================

// ---------------------------------------------------------------- RC1/RC2 复现
test("RC1 复现·定时任务轮(senderId空+生产混合大小写)在App会话引用「B. 处理客户账目收尾」→ 修复后应入账", async () => {
  // 逐字复刻演练现场：expectedSenderId 用生产原始大小写；ctx.senderId 不传
  // （定时任务轮拿不到发送者）；prompt 是自动化指令文本；模型引用按钮答案
  // 「B. 处理客户账目收尾」。修复前实际拒绝原因见施工报告复现结论。
  const h = setupLiveHarness({ expectedSenderId: OWNER_ID_MIXED });
  try {
    const ctx = { sessionKey: APP_KEY, trigger: "user", runId: "turn-rc1" };
    await h.beforePromptBuild({ prompt: AUTOMATION_PROMPT }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-rc1",
        turnId: "turn-rc1",
        sessionKey: APP_KEY,
        prompt: AUTOMATION_PROMPT,
        messages: [{ role: "user", content: AUTOMATION_PROMPT }],
        lastAssistantMessage: reply(
          "已收到你的三件事选择：第一件处理客户账目收尾，第二件推进 AI 商业化最小产出，第三件不安排（留缓冲）。90秒内可反悔。" + LIVE_BAR,
          liveContract({ turnId: "turn-rc1", operations: [
            { slot: "frog", action: "select", choice: "B", evidence: "B. 处理客户账目收尾" },
            { slot: "p2", action: "select", choice: "B", evidence: "2B 推进 AI 商业化最小产出" },
            { slot: "p3", action: "select", choice: "B", evidence: "3B 不排第三件，留缓冲" },
          ] }),
        ),
      },
      ctx,
    );
    assert.equal(
      decision?.action,
      "continue",
      `演练轮应入账；实际=${decision?.action}，拒绝原因=${decision?.reason}`,
    );
    const state = h.readState();
    assert.equal(state.stateRevision, 2, "演练轮必须推进状态");
    assert.equal(state.workingDraft.frog.task, "处理客户账目收尾", "第一件必须落 B 选项原文");
    assert.equal(state.turnLog.length, 1);
  } finally {
    h.cleanup();
  }
});

test("RC2 复现·同现场 ctx.senderId=机主(测试基线全小写) → 引用「B. 正文」应入账", async () => {
  // 与 RC1 同现场但 senderId 是全小写机主：owner 被大小写一致掩盖，修复前
  // 实际拒绝原因是 evidence（证明缺口A在 owner 之后才拦，两缺口叠加）。
  const h = setupLiveHarness();
  try {
    const ctx = userCtx(APP_KEY, "turn-rc2");
    await h.beforePromptBuild({ prompt: AUTOMATION_PROMPT }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-rc2",
        turnId: "turn-rc2",
        sessionKey: APP_KEY,
        prompt: AUTOMATION_PROMPT,
        messages: [{ role: "user", content: AUTOMATION_PROMPT }],
        lastAssistantMessage: reply(
          "已收到你的三件事选择：第一件处理客户账目收尾，第二件推进 AI 商业化最小产出，第三件不安排（留缓冲）。90秒内可反悔。" + LIVE_BAR,
          liveContract({ turnId: "turn-rc2", operations: [
            { slot: "frog", action: "select", choice: "B", evidence: "B. 处理客户账目收尾" },
            { slot: "p2", action: "select", choice: "B", evidence: "2B 推进 AI 商业化最小产出" },
            { slot: "p3", action: "select", choice: "B", evidence: "3B 不排第三件，留缓冲" },
          ] }),
        ),
      },
      ctx,
    );
    assert.equal(
      decision?.action,
      "continue",
      `带按钮答案的轮应入账；实际=${decision?.action}，拒绝原因=${decision?.reason}`,
    );
    const state = h.readState();
    assert.equal(state.stateRevision, 2);
    assert.equal(state.workingDraft.frog.task, "处理客户账目收尾");
  } finally {
    h.cleanup();
  }
});

// ------------------------------------------------- EV 证据标签变体（字面档）
test("EV1 证据变体·字母+点+空格「B. 处理客户账目收尾」→ 直接入账", async () => {
  const h = setupLiveHarness();
  try {
    const ctx = userCtx(WECHAT_KEY, "turn-ev1");
    await h.beforePromptBuild({ prompt: "1A 2B 3B" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-ev1", turnId: "turn-ev1", sessionKey: WECHAT_KEY,
        lastAssistantMessage: reply(
          "已收到你的三件事选择。" + LIVE_BAR,
          liveContract({ turnId: "turn-ev1", operations: [
            { slot: "frog", action: "select", choice: "B", evidence: "B. 处理客户账目收尾" },
            { slot: "p2", action: "select", choice: "B", evidence: "2B" },
            { slot: "p3", action: "select", choice: "B", evidence: "3B" },
          ] }),
        ),
      },
      ctx,
    );
    assert.equal(
      decision?.action,
      "continue",
      `字母+点形态应直接入账；实际=${decision?.action}，原因=${decision?.reason}`,
    );
    const state = h.readState();
    assert.equal(state.stateRevision, 2);
    assert.equal(state.workingDraft.frog.task, "处理客户账目收尾");
  } finally {
    h.cleanup();
  }
});

test("EV2 证据变体·无序号「A 完成著作权案证据目录」→ 直接入账（兼容回归守卫）", async () => {
  const h = setupLiveHarness();
  try {
    const ctx = userCtx(WECHAT_KEY, "turn-ev2");
    await h.beforePromptBuild({ prompt: "1A 2B 3B" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-ev2", turnId: "turn-ev2", sessionKey: WECHAT_KEY,
        lastAssistantMessage: reply(
          "已收到你的三件事选择。" + LIVE_BAR,
          liveContract({ turnId: "turn-ev2", operations: [
            { slot: "frog", action: "select", choice: "A", evidence: "A 完成著作权案证据目录" },
            { slot: "p2", action: "select", choice: "B", evidence: "2B" },
            { slot: "p3", action: "select", choice: "B", evidence: "3B" },
          ] }),
        ),
      },
      ctx,
    );
    assert.equal(decision?.action, "continue");
    const state = h.readState();
    assert.equal(state.stateRevision, 2);
    assert.equal(state.workingDraft.frog.task, "完成著作权案证据目录");
  } finally {
    h.cleanup();
  }
});

test("EV3 证据变体·全角空格「1A　完成著作权案证据目录」→ 直接入账（兼容回归守卫）", async () => {
  const h = setupLiveHarness();
  try {
    const ctx = userCtx(WECHAT_KEY, "turn-ev3");
    await h.beforePromptBuild({ prompt: "1A 2B 3B" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-ev3", turnId: "turn-ev3", sessionKey: WECHAT_KEY,
        lastAssistantMessage: reply(
          "已收到你的三件事选择。" + LIVE_BAR,
          liveContract({ turnId: "turn-ev3", operations: [
            { slot: "frog", action: "select", choice: "A", evidence: "1A\u3000完成著作权案证据目录" },
            { slot: "p2", action: "select", choice: "B", evidence: "2B" },
            { slot: "p3", action: "select", choice: "B", evidence: "3B" },
          ] }),
        ),
      },
      ctx,
    );
    assert.equal(decision?.action, "continue");
    const state = h.readState();
    assert.equal(state.stateRevision, 2);
    assert.equal(state.workingDraft.frog.task, "完成著作权案证据目录");
  } finally {
    h.cleanup();
  }
});

test("EVX 反例·「B. 编造的跟选项对不上的正文」→ 正文对不上选项照样拒", async () => {
  const h = setupLiveHarness();
  try {
    const ctx = userCtx(WECHAT_KEY, "turn-evx");
    await h.beforePromptBuild({ prompt: "1A 2B 3B" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-evx", turnId: "turn-evx", sessionKey: WECHAT_KEY,
        lastAssistantMessage: reply(
          "已收到你的三件事选择。" + LIVE_BAR,
          liveContract({ turnId: "turn-evx", operations: [
            { slot: "frog", action: "select", choice: "B", evidence: "B. 编造的跟选项对不上的正文" },
            { slot: "p2", action: "select", choice: "B", evidence: "2B" },
            { slot: "p3", action: "select", choice: "B", evidence: "3B" },
          ] }),
        ),
      },
      ctx,
    );
    assert.equal(decision?.action, "revise", "前缀合规但正文对不上选项，必须拒");
    assert.match(decision.reason, /操作证据不在用户原话中/);
    const state = h.readState();
    assert.equal(state.stateRevision, 1, "反例不得推进状态");
    assert.equal(state.turnLog.length, 0);
  } finally {
    h.cleanup();
  }
});

// ------------------------------------------------ OC 缺口C：require_owner 语义补丁
test("OC1 缺口C·origin会话+senderId为空 → 视同机主，入账（修复前红=owner拒）", async () => {
  const h = setupLiveHarness();
  try {
    const result = await runNormalizer({
      statePath: h.statePath,
      userPrompt: "1A 2B 3B",
      assistantText: completeUpdateReply({ turnId: "oc1", evidence: "1A" }),
      senderId: "",
      senderIsOwner: false,
      sessionKey: WECHAT_KEY,
      trigger: "user",
      runId: "oc1",
      turnId: "oc1",
      now: T0,
      commit: true,
    });
    assert.equal(
      result.decision.action,
      "continue",
      `提案投递会话（originSessionKeys成员）senderId为空应视同机主；实际原因=${result.decision.reason}`,
    );
    assert.equal(h.readState().stateRevision, 2);
  } finally {
    h.cleanup();
  }
});

test("OC2 缺口C·origin会话+senderId非空但不是机主 → 照样拒", async () => {
  const h = setupLiveHarness();
  try {
    const result = await runNormalizer({
      statePath: h.statePath,
      userPrompt: "1A 2B 3B",
      assistantText: completeUpdateReply({ turnId: "oc2", evidence: "1A" }),
      senderId: "other-person@im.wechat",
      senderIsOwner: false,
      sessionKey: WECHAT_KEY,
      trigger: "user",
      runId: "oc2",
      turnId: "oc2",
      now: T0,
      commit: true,
    });
    assert.equal(result.decision.action, "revise", "会话再正统，senderId 非空且非机主就必须拒");
    assert.match(result.decision.reason, /主人身份/);
    assert.equal(h.readState().stateRevision, 1);
  } finally {
    h.cleanup();
  }
});

test("OC3 缺口C守门·非origin会话+senderId为空 → 仍拒（补丁不得给陌生会话开门）", async () => {
  const h = setupLiveHarness();
  try {
    const result = await runNormalizer({
      statePath: h.statePath,
      userPrompt: "1A 2B 3B",
      assistantText: completeUpdateReply({ turnId: "oc3", evidence: "1A" }),
      senderId: "",
      senderIsOwner: false,
      sessionKey: APP_KEY,
      trigger: "user",
      runId: "oc3",
      turnId: "oc3",
      now: T0,
      commit: true,
    });
    assert.equal(result.decision.action, "revise", "不在 originSessionKeys 的会话空 senderId 不得视同机主");
    assert.match(result.decision.reason, /主人身份/);
    assert.equal(h.readState().stateRevision, 1);
  } finally {
    h.cleanup();
  }
});

// ------------------------------------------------ RB 缺口B：不可回炉 revise 的用户可见提示
test("RB1 缺口B·revise且该轮有副作用不可回炉 → ackSender发人话提示且状态不动", async () => {
  const h = setupLiveHarness();
  try {
    const ackCalls = [];
    h.defaults.ackSender = async (payload) => {
      ackCalls.push(payload);
    };
    const ctx = userCtx(APP_KEY, "turn-rb1");
    await h.beforePromptBuild({ prompt: "1A 2B 3B" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-rb1", turnId: "turn-rb1", sessionKey: APP_KEY,
        prompt: "1A 2B 3B",
        messages: [{ role: "user", content: "1A 2B 3B" }],
        // 运行时约定（dist 源码实锤）：该字段为 true 时 revise 不倒带，
        // 修正机会被静默丢弃——正是缺口B场景（演练轮弹过 ask_user）。
        hadDeterministicSideEffect: true,
        lastAssistantMessage: reply(
          "已记下你的选择。" + LIVE_BAR,
          liveContract({ turnId: "turn-rb1", operations: [
            { slot: "frog", action: "select", choice: "B", evidence: "用户没说过的选项正文" },
            { slot: "p2", action: "select", choice: "B", evidence: "2B" },
            { slot: "p3", action: "select", choice: "B", evidence: "3B" },
          ] }),
        ),
      },
      ctx,
    );
    assert.equal(decision?.action, "revise", "证据不合法必须打回");
    assert.equal(ackCalls.length, 1, "不可回炉的 revise 必须发一条用户可见提示");
    assert.match(ackCalls[0].message, /记账被拦/, "提示必须说明记账被拦");
    assert.match(ackCalls[0].message, /人工补记/, "提示必须说明会人工补记");
    assert.match(ackCalls[0].message, /原因/, "提示必须带一句原因");
    assert.equal(ackCalls[0].sessionKey, APP_KEY);
    assert.equal(ackCalls[0].statePath, h.statePath);
    const state = h.readState();
    assert.equal(state.stateRevision, 1, "revise 不得推进状态");
    assert.equal(state.turnLog.length, 0, "revise 不得入账");
  } finally {
    h.cleanup();
  }
});

test("RB2 缺口B·提示发送抛错 → 决定与状态完全不受影响", async () => {
  const h = setupLiveHarness();
  try {
    let attempts = 0;
    h.defaults.ackSender = async () => {
      attempts += 1;
      throw new Error("提示通道炸了");
    };
    const ctx = userCtx(APP_KEY, "turn-rb2");
    await h.beforePromptBuild({ prompt: "1A 2B 3B" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-rb2", turnId: "turn-rb2", sessionKey: APP_KEY,
        prompt: "1A 2B 3B",
        messages: [{ role: "user", content: "1A 2B 3B" }],
        hadDeterministicSideEffect: true,
        lastAssistantMessage: reply(
          "已记下你的选择。" + LIVE_BAR,
          liveContract({ turnId: "turn-rb2", operations: [
            { slot: "frog", action: "select", choice: "B", evidence: "用户没说过的选项正文" },
            { slot: "p2", action: "select", choice: "B", evidence: "2B" },
            { slot: "p3", action: "select", choice: "B", evidence: "3B" },
          ] }),
        ),
      },
      ctx,
    );
    assert.equal(decision?.action, "revise", "发送失败不得改变打回决定");
    assert.equal(attempts, 1, "应尝试过恰好一次发送");
    const state = h.readState();
    assert.equal(state.stateRevision, 1);
    assert.equal(state.turnLog.length, 0);
  } finally {
    h.cleanup();
  }
});

test("RB0 干等修复·可回炉的 revise（无副作用）→ 发一条重写提示（2026-11-05 博哥拍板：静默重试=干等）", async () => {
  const h = setupLiveHarness();
  try {
    const ackCalls = [];
    h.defaults.ackSender = async (payload) => {
      ackCalls.push(payload);
    };
    const ctx = userCtx(APP_KEY, "turn-rb0");
    await h.beforePromptBuild({ prompt: "1A 2B 3B" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-rb0", turnId: "turn-rb0", sessionKey: APP_KEY,
        prompt: "1A 2B 3B",
        messages: [{ role: "user", content: "1A 2B 3B" }],
        // 注意：不设 hadDeterministicSideEffect——运行时会正常倒带重试，
        // 但用户端也要知道「在重写、稍等」（2026-11-05 实战博哥干等连问）。
        lastAssistantMessage: reply(
          "已记下你的选择。" + LIVE_BAR,
          liveContract({ turnId: "turn-rb0", operations: [
            { slot: "frog", action: "select", choice: "B", evidence: "用户没说过的选项正文" },
            { slot: "p2", action: "select", choice: "B", evidence: "2B" },
            { slot: "p3", action: "select", choice: "B", evidence: "3B" },
          ] }),
        ),
      },
      ctx,
    );
    assert.equal(decision?.action, "revise");
    assert.equal(ackCalls.length, 1, "可回炉的 revise 也必须发一条提示，防用户干等（2026-11-05 干等修复）");
    assert.match(ackCalls[0].message, /没过校验/, "提示必须说明没过校验");
    assert.match(ackCalls[0].message, /正在自动重写/, "提示必须说明正在自动重写");
    assert.match(ackCalls[0].message, /原因/, "提示必须带一句原因");
  } finally {
    h.cleanup();
  }
});

test("RB3 干等修复·同一轮连续两次打回 → 只发第一条提示（防轰炸）", async () => {
  const h = setupLiveHarness();
  try {
    const ackCalls = [];
    h.defaults.ackSender = async (payload) => {
      ackCalls.push(payload);
    };
    const ctx = userCtx(APP_KEY, "turn-rb3");
    await h.beforePromptBuild({ prompt: "1A 2B 3B" }, ctx);
    const event = {
      runId: "turn-rb3", turnId: "turn-rb3", sessionKey: APP_KEY,
      prompt: "1A 2B 3B",
      messages: [{ role: "user", content: "1A 2B 3B" }],
      // 不设 hadDeterministicSideEffect——可回炉路径；revise 不入账，
      // 两次 finalize 都会走到证据校验，靠 rejectNotifiedSet 去重。
      lastAssistantMessage: reply(
        "已记下你的选择。" + LIVE_BAR,
        liveContract({ turnId: "turn-rb3", operations: [
          { slot: "frog", action: "select", choice: "B", evidence: "用户没说过的选项正文" },
          { slot: "p2", action: "select", choice: "B", evidence: "2B" },
          { slot: "p3", action: "select", choice: "B", evidence: "3B" },
        ] }),
      ),
    };
    const first = await h.finalize(event, ctx);
    assert.equal(first?.action, "revise");
    const second = await h.finalize(event, ctx);
    assert.equal(second?.action, "revise");
    assert.equal(ackCalls.length, 1, "同一轮第二次打回不得重复发提示（rejectNotifiedSet 去重）");
  } finally {
    h.cleanup();
  }
});

// ------------------------------------------------ SM 三档证据：语义档先问后记
function semanticConfirmReply(turnId) {
  return reply(
    "先跟你对一下：你说的「搞定客户账目」是指第一件的选项「处理客户账目收尾」吗？确认请回复\"是\"，不是就直接告诉我想换成什么。" + LIVE_BAR,
    liveContract({ turnId, replyKind: "needs_input", operations: [
      { slot: "frog", action: "select", choice: "B", evidence: "搞定客户账目", match: "semantic" },
    ] }),
  );
}

test("SM1 语义档·同义改写「搞定客户账目」→ 只出确认问题，状态不推进，不得静默入账", async () => {
  const h = setupLiveHarness();
  try {
    const ctx = userCtx(WECHAT_KEY, "turn-sm1");
    await h.beforePromptBuild({ prompt: "第一件搞定客户账目" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-sm1", turnId: "turn-sm1", sessionKey: WECHAT_KEY,
        lastAssistantMessage: semanticConfirmReply("turn-sm1"),
      },
      ctx,
    );
    assert.equal(
      decision?.action,
      "continue",
      `语义档确认轮（回复即确认问题）应放行给用户看；实际=${decision?.action}，原因=${decision?.reason}`,
    );
    const state = h.readState();
    assert.equal(state.stateRevision, 1, "语义档确认轮不得推进状态");
    assert.equal(state.workingDraft.frog.task, null, "语义档确认轮不得静默落槽");
    assert.equal(state.turnLog.length, 0, "语义档确认轮不得入账");
  } finally {
    h.cleanup();
  }
});

test("SM2 语义档·用户回「是」→ 入账", async () => {
  const h = setupLiveHarness();
  try {
    // 第一轮：语义改写 → 确认问题（状态不动）
    const ctx1 = userCtx(WECHAT_KEY, "turn-sm2-q");
    await h.beforePromptBuild({ prompt: "第一件搞定客户账目" }, ctx1);
    const d1 = await h.finalize(
      { runId: "turn-sm2-q", turnId: "turn-sm2-q", sessionKey: WECHAT_KEY,
        lastAssistantMessage: semanticConfirmReply("turn-sm2-q") },
      ctx1,
    );
    assert.equal(d1?.action, "continue", `前置确认轮应放行；实际=${d1?.action}，原因=${d1?.reason}`);
    assert.equal(h.readState().stateRevision, 1);

    // 第二轮：用户回「是」→ 落账
    const ctx2 = userCtx(WECHAT_KEY, "turn-sm2-y");
    await h.beforePromptBuild({ prompt: "是" }, ctx2);
    const d2 = await h.finalize(
      {
        runId: "turn-sm2-y", turnId: "turn-sm2-y", sessionKey: WECHAT_KEY,
        lastAssistantMessage: reply(
          "好，第一件定为：处理客户账目收尾。还差第二件、第三件，请继续选择。" + LIVE_BAR,
          liveContract({ turnId: "turn-sm2-y", replyKind: "needs_input", operations: [
            { slot: "frog", action: "select", choice: "B", evidence: "是" },
          ] }),
        ),
      },
      ctx2,
    );
    assert.equal(d2?.action, "continue", `用户确认后应入账；实际=${d2?.action}，原因=${d2?.reason}`);
    const state = h.readState();
    assert.equal(state.stateRevision, 2, "用户确认后必须推进状态");
    assert.equal(state.workingDraft.frog.task, "处理客户账目收尾");
    assert.equal(state.turnLog.length, 1);
    assert.equal(state.status, "awaiting_user", "只落了一件，仍等补齐");
  } finally {
    h.cleanup();
  }
});

test("SM3 语义档·声明语义却想直接落账（回复不是确认问题）→ 拒且状态不动", async () => {
  const h = setupLiveHarness();
  try {
    const ctx = userCtx(WECHAT_KEY, "turn-sm3");
    await h.beforePromptBuild({ prompt: "第一件搞定客户账目" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-sm3", turnId: "turn-sm3", sessionKey: WECHAT_KEY,
        lastAssistantMessage: reply(
          "已记下第一件：搞定客户账目。" + LIVE_BAR,
          liveContract({ turnId: "turn-sm3", operations: [
            { slot: "frog", action: "select", choice: "B", evidence: "搞定客户账目", match: "semantic" },
          ] }),
        ),
      },
      ctx,
    );
    assert.equal(decision?.action, "revise", "语义匹配不得静默入账");
    assert.match(decision.reason, /语义/, "打回原因必须点名语义档违规");
    const state = h.readState();
    assert.equal(state.stateRevision, 1);
    assert.equal(state.turnLog.length, 0);
  } finally {
    h.cleanup();
  }
});

test("SM4 语义档守门·match 字段非法值 → 拒（契约字段收紧防漂移）", async () => {
  const h = setupLiveHarness();
  try {
    const ctx = userCtx(WECHAT_KEY, "turn-sm4");
    await h.beforePromptBuild({ prompt: "1A 2B 3B" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-sm4", turnId: "turn-sm4", sessionKey: WECHAT_KEY,
        lastAssistantMessage: reply(
          "已收到你的三件事选择。" + LIVE_BAR,
          liveContract({ turnId: "turn-sm4", operations: [
            { slot: "frog", action: "select", choice: "A", evidence: "1A", match: "侧写" },
            { slot: "p2", action: "select", choice: "B", evidence: "2B" },
            { slot: "p3", action: "select", choice: "B", evidence: "3B" },
          ] }),
        ),
      },
      ctx,
    );
    assert.equal(decision?.action, "revise");
    assert.match(decision.reason, /match/);
    assert.equal(h.readState().stateRevision, 1);
  } finally {
    h.cleanup();
  }
});

// ============================================================================
// 三轮用例（2026-10-11 晚，20:11:52 实锤链）：ask_user 面板答案纳入证据取证。
//   病根：面板答案以工具结果（role=toolResult, toolName=ask_user）形态回到模型，
//   不在 event.prompt 里；旧语料只认「prompt 逐字」与「选项标签」两条路，
//   面板自定义文字两头够不着 → 整份契约被拒且不可回炉（20:11:52 实况）。
//   修法：钩子把本轮面板答案并入 request.userEvidenceCorpus（独立字段，
//   口令精确匹配仍用纯净 userPrompt），normalizer 的 evidence 比对优先用它。
//   工具结果结构按 dist 源码实锤：details={status:"answered",
//   answers:{answers:{<qid>:[答案,...]}}}；文本=「header: 值」行+空行+JSON payload。
// ============================================================================

function askUserToolResult(answersById, { isError = false, toolCallId = "toolu_au" } = {}) {
  const payload = { status: "answered", answers: { answers: answersById } };
  const text = [
    ...Object.entries(answersById).map(([qid, values]) => `${qid}: ${values.join(", ")}`),
    "",
    JSON.stringify(payload, null, 2),
  ].join("\n");
  return {
    role: "toolResult",
    toolCallId,
    toolName: "ask_user",
    content: [{ type: "text", text }],
    details: payload,
    isError,
  };
}

// ---------------------------------------------------------------- AU1 今晚现场
test("AU1 复刻今晚现场·prompt=「回来了。」+面板答案(标签+自定义「测试」)作evidence → 必须入账（当前红=修复目标）", async () => {
  const h = setupLiveHarness();
  try {
    const ctx = userCtx(WECHAT_KEY, "turn-au1");
    const toolResult = askUserToolResult({
      "q-frog": ["A. 完成著作权案证据目录"],
      "q-p2": ["B. 推进 AI 商业化最小产出"],
      "q-p3": ["测试"], // 用户在面板自定义输入框打的字
    });
    await h.beforePromptBuild({ prompt: "回来了。" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-au1",
        turnId: "turn-au1",
        sessionKey: WECHAT_KEY,
        prompt: "回来了。",
        messages: [
          { role: "user", content: "回来了。" },
          toolResult,
        ],
        hadDeterministicSideEffect: true, // 今晚实况：弹过面板副作用使 revise 不可回炉
        lastAssistantMessage: reply(
          "已收到你的三件事选择：第一件完成著作权案证据目录，第二件推进 AI 商业化最小产出，第三件测试。90秒内可反悔，之后自动收拢。" + LIVE_BAR,
          liveContract({ turnId: "turn-au1", operations: [
            { slot: "frog", action: "select", choice: "A", evidence: "A. 完成著作权案证据目录" },
            { slot: "p2", action: "select", choice: "B", evidence: "B. 推进 AI 商业化最小产出" },
            { slot: "p3", action: "replace", value: "测试", evidence: "测试" },
          ] }),
        ),
      },
      ctx,
    );
    assert.equal(
      decision?.action,
      "continue",
      `今晚现场必须入账；实际=${decision?.action}，拒绝原因=${decision?.reason}`,
    );
    const state = h.readState();
    assert.equal(state.stateRevision, 2, "面板答案轮必须推进状态");
    assert.equal(state.workingDraft.frog.task, "完成著作权案证据目录");
    assert.equal(state.workingDraft.p2.task, "推进 AI 商业化最小产出");
    assert.equal(state.workingDraft.p3.task, "测试", "面板自定义「测试」必须经 replace 落槽");
    assert.equal(state.status, "draft_ready", "三件齐 → 收拢窗口武装");
    assert.ok(state.debounceUntil);
    assert.equal(state.turnLog.length, 1);
  } finally {
    h.cleanup();
  }
});

// ---------------------------------------------------------------- AU2 标签档
test("AU2 面板答案里的标签文本作evidence → 入账", async () => {
  const h = setupLiveHarness();
  try {
    const ctx = userCtx(WECHAT_KEY, "turn-au2");
    const toolResult = askUserToolResult({
      "q-frog": ["A. 完成著作权案证据目录"],
      "q-p2": ["B. 推进 AI 商业化最小产出"],
      "q-p3": ["B. 不排第三件，留缓冲"],
    });
    await h.beforePromptBuild({ prompt: "好。" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-au2",
        turnId: "turn-au2",
        sessionKey: WECHAT_KEY,
        prompt: "好。",
        messages: [{ role: "user", content: "好。" }, toolResult],
        lastAssistantMessage: reply(
          "已收到你的三件事选择。90秒内可反悔。" + LIVE_BAR,
          liveContract({ turnId: "turn-au2", operations: [
            { slot: "frog", action: "select", choice: "A", evidence: "A. 完成著作权案证据目录" },
            { slot: "p2", action: "select", choice: "B", evidence: "B. 推进 AI 商业化最小产出" },
            { slot: "p3", action: "select", choice: "B", evidence: "B. 不排第三件，留缓冲" },
          ] }),
        ),
      },
      ctx,
    );
    assert.equal(
      decision?.action,
      "continue",
      `面板标签文本必须可作 evidence；实际=${decision?.action}，原因=${decision?.reason}`,
    );
    const state = h.readState();
    assert.equal(state.stateRevision, 2);
    assert.equal(state.status, "draft_ready");
    assert.equal(state.workingDraft.p3.mode, "buffer");
  } finally {
    h.cleanup();
  }
});

// ---------------------------------------------------------------- AU3 拒绝档
test("AU3 守门·evidence不在prompt也不在面板答案也不是选项标签 → 仍拒", async () => {
  const h = setupLiveHarness();
  try {
    const ctx = userCtx(WECHAT_KEY, "turn-au3");
    const toolResult = askUserToolResult({
      "q-frog": ["A. 完成著作权案证据目录"],
      "q-p2": ["B. 推进 AI 商业化最小产出"],
      "q-p3": ["测试"],
    });
    await h.beforePromptBuild({ prompt: "回来了。" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-au3",
        turnId: "turn-au3",
        sessionKey: WECHAT_KEY,
        prompt: "回来了。",
        messages: [{ role: "user", content: "回来了。" }, toolResult],
        lastAssistantMessage: reply(
          "已记下你的选择。" + LIVE_BAR,
          liveContract({ turnId: "turn-au3", operations: [
            { slot: "frog", action: "select", choice: "A", evidence: "面板和原话里都没有这句话" },
            { slot: "p2", action: "select", choice: "B", evidence: "2B" },
            { slot: "p3", action: "select", choice: "B", evidence: "3B" },
          ] }),
        ),
      },
      ctx,
    );
    assert.equal(decision?.action, "revise", "语料扩展不得给编造证据开门");
    assert.match(decision.reason, /操作证据不在用户原话中/);
    const state = h.readState();
    assert.equal(state.stateRevision, 1, "反例不得推进状态");
    assert.equal(state.turnLog.length, 0);
  } finally {
    h.cleanup();
  }
});

// ---------------------------------------------------------------- AU4 提示链路
test("AU4 今晚提示链路·revise+副作用不可回炉 → 默认管线必须派发send_or_queue提示（无注入路径）", async () => {
  const h = setupLiveHarness();
  try {
    // 复刻生产条件：不注入 ackSender/reviseNoticeSender；默认发送器经
    // reviseNoticePython 起子进程——用 stub 观测派发参数（不碰真 python 发送）。
    const markerPath = join(h.directory, "revise-notice-args.txt");
    const stubPath = join(h.directory, "stub-python.sh");
    writeFileSync(
      stubPath,
      `#!/bin/sh\nprintf '%s\\n' "$@" > ${JSON.stringify(markerPath)}\n`,
    );
    chmodSync(stubPath, 0o755);
    h.defaults.reviseNoticePython = stubPath;

    const ctx = userCtx(APP_KEY, "turn-au4");
    await h.beforePromptBuild({ prompt: "回来了。" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-au4",
        turnId: "turn-au4",
        sessionKey: APP_KEY,
        prompt: "回来了。",
        messages: [{ role: "user", content: "回来了。" }],
        hadDeterministicSideEffect: true,
        lastAssistantMessage: reply(
          "已记下你的选择。" + LIVE_BAR,
          liveContract({ turnId: "turn-au4", operations: [
            { slot: "frog", action: "select", choice: "B", evidence: "用户没说过的选项正文" },
            { slot: "p2", action: "select", choice: "B", evidence: "2B" },
            { slot: "p3", action: "select", choice: "B", evidence: "3B" },
          ] }),
        ),
      },
      ctx,
    );
    assert.equal(decision?.action, "revise", "证据不合法必须打回");
    assert.match(decision.reason, /操作证据不在用户原话中/);
    const dispatched = await waitFor(() => existsSync(markerPath));
    assert.ok(dispatched, "不可回炉的 revise 必须经默认管线派发提示（20:11:52 用户未收到=旧路fire-and-forget）");
    const args = readFileSync(markerPath, "utf8");
    assert.match(args, /send_or_queue/, "默认管线必须走 send_or_queue（失败入队、重放哨兵兜底）");
    assert.match(args, /记账被拦/, "提示必须说明记账被拦");
    assert.match(args, /人工补记/, "提示必须说明会人工补记");
    assert.ok(args.includes(h.statePath), "提示必须绑定当天状态文件");
    const state = h.readState();
    assert.equal(state.stateRevision, 1, "revise 不得推进状态");
    assert.equal(state.turnLog.length, 0, "revise 不得入账");
  } finally {
    h.cleanup();
  }
});

// ---------------------------------------------------------------- AU5 陈旧语料守门
test("AU5 守门·更早轮的ask_user答案不得授权本轮evidence（语料只认本轮）", async () => {
  const h = setupLiveHarness();
  try {
    const ctx = userCtx(WECHAT_KEY, "turn-au5");
    // 旧轮的面板答案（在本轮用户消息之前），本轮 prompt 与它无关
    const staleToolResult = askUserToolResult(
      { "q-old": ["旧面板自定义内容XYZ"] },
      { toolCallId: "toolu_stale" },
    );
    await h.beforePromptBuild({ prompt: "回来了。" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-au5",
        turnId: "turn-au5",
        sessionKey: WECHAT_KEY,
        prompt: "回来了。",
        messages: [
          { role: "user", content: "昨天聊过的事" },
          staleToolResult,
          { role: "user", content: "回来了。" },
        ],
        lastAssistantMessage: reply(
          "已记下第三件：旧面板自定义内容XYZ。" + LIVE_BAR,
          liveContract({ turnId: "turn-au5", replyKind: "needs_input", operations: [
            { slot: "p3", action: "replace", value: "旧面板自定义内容XYZ", evidence: "旧面板自定义内容XYZ" },
          ] }),
        ),
      },
      ctx,
    );
    assert.equal(decision?.action, "revise", "陈旧面板答案不得混入本轮语料");
    assert.match(decision.reason, /操作证据不在用户原话中/);
    assert.equal(h.readState().stateRevision, 1);
  } finally {
    h.cleanup();
  }
});

// ---------------------------------------------------------------- AU6 卡片二默认ack
test("AU6 顺手修·卡片二默认ack路径(无注入ackSender) → 参数不错位、真实派发（stub观测）", async () => {
  // 旧 bug：resolveAckSender 直接返回 defaultWechatAckSender（签名 options,payload），
  // 调用处单参 (payload) → options=undefined → TypeError 被吞 → 卡片二默认 ack
  // 从未真正发出（与 AU4 踩中的同型参数错位）。修复后闭包绑定 options。
  // [六轮] 默认管线从 gateway_send.mjs（node 直发、fire-and-forget 零痕迹）
  // 收口到 send_or_queue（python，失败入队+重放哨兵兜底），观测缝相应从
  // ackSenderScript 迁到 ackPython（与 reviseNoticePython 同型）；收件人由
  // send_or_queue 从状态文件解析，不再有 --to/--channel 参数。
  const h = setupLiveHarness();
  try {
    const markerPath = join(h.directory, "default-ack-args.txt");
    const stubPython = join(h.directory, "stub-ack-python.sh");
    writeFileSync(stubPython, `#!/bin/bash\nprintf '%s' "$2" > ${JSON.stringify(markerPath)}\n`);
    chmodSync(stubPython, 0o755);
    // 改前代码安全网：旧默认发送器会把派发打到 ackSenderScript（未设则真发
    // gateway_send.mjs）——吸收器无害吞掉，保证改前红而不真发。
    const absorber = join(h.directory, "absorb-ack-script.mjs");
    writeFileSync(
      absorber,
      `import { writeFileSync } from "node:fs";\n` +
        `writeFileSync(${JSON.stringify(join(h.directory, "absorbed.txt"))}, process.argv.slice(2).join("\\n") + "\\n");\n`,
    );
    h.defaults.ackEnabled = true;
    h.defaults.ackPython = stubPython;
    h.defaults.ackSenderScript = absorber;

    const ctx = userCtx(APP_KEY, "turn-au6");
    await h.beforePromptBuild({ prompt: "1A 2B 3B" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-au6",
        turnId: "turn-au6",
        sessionKey: APP_KEY,
        prompt: "1A 2B 3B",
        messages: [{ role: "user", content: "1A 2B 3B" }],
        lastAssistantMessage: completeUpdateReply({ turnId: "turn-au6", evidence: "1A" }),
      },
      ctx,
    );
    assert.equal(decision?.action, "continue", "入账本身必须成功");
    const dispatched = await waitFor(() => existsSync(markerPath));
    assert.ok(dispatched, "默认 ack 管线必须真实派发（旧 bug 是 TypeError 被吞、从未发出）");
    const code = readFileSync(markerPath, "utf8");
    assert.match(code, /send_or_queue/, "默认管线必须走 send_or_queue（失败入队、重放哨兵兜底）");
    assert.ok(code.includes(h.statePath), "派发必须绑定状态文件（send_or_queue 从状态解析微信收件人）");
    assert.match(code, /已收到/, "ack 内容必须含「已收到」");
  } finally {
    h.cleanup();
  }
});

// ============================================================================
// 四轮用例（2026-10-11 深夜，20:43 生产实锤链）：finalize 事件真实载体形态。
//   病根：三轮假设 ask_user 答案是 role="toolResult"+toolName="ask_user"，
//   生产拿到空（evidenceCorpusLen=0 实锤）。按 dist 源码+今晚微信会话
//   transcript（seq 1697-1703）钉死真相：生产 ask_user 走 tool_call（工具检索
//   包装）执行，答案以两种形态进入 finalize 事件的 messages——
//   ② 嵌套工具活动 role="custom"+customType="openclaw.nested-tool.v1"
//     +details.toolName="ask_user"（会话内 + projectNestedToolActivityForHooks
//     尾部投影副本）；
//   ③ tool_call 包装 role="toolResult"+toolName="tool_call"，ask_user 嵌在
//     content 文本 JSON 的 {"tool":{"name":"ask_user"},"result":{...}} 里。
//   另加④兑底通道：回复内嵌答案块 MORNING_V2_ANSWERS（工具载体优先，
//   内嵌块只在工具载体全空时兑底；发送时与契约同点剥离）。
// ============================================================================

// 演练现场的媒体占位 prompt 形态（缩短版，不含任何面板答案文字）。
const MEDIA_PLACEHOLDER_PROMPT = [
  "[media attached: 3 files]",
  '[media attached 1/3: media://inbound/selection-comment---2c72c6ed-ab95-44c3-903a-decd4009be83.txt (text/plain) "selection-comment.txt"]',
  '[media attached 2/3: media://inbound/selection-comment---f10a1683-460d-4a62-8f14-27a7d28ce8f0.txt (text/plain) "selection-comment.txt"]',
  '[media attached 3/3: media://inbound/selection-comment---e84fa190-1820-4466-885b-f0635fcb829b.txt (text/plain) "selection-comment.txt"]',
].join("\n");

// 载体②：嵌套工具活动消息（nested-tool-activity-CZ2vfpFG.mjs schema 逐字段复刻）。
// trailing=true 时 content 为投影副本形态（JSON.stringify({scopeId,toolCallId,toolName,isError})）。
function nestedAskUserActivity(answersById, { isError = false, trailing = false } = {}) {
  const payload = { status: "answered", answers: { answers: answersById } };
  const text = [
    ...Object.entries(answersById).map(([qid, values]) => `${qid}: ${values.join(", ")}`),
    "",
    JSON.stringify(payload, null, 2),
  ].join("\n");
  const details = {
    runId: "run-au7",
    scopeId: "scope-au7",
    afterEntryId: null,
    startOrder: 0,
    parentToolCallId: "toolu_wrap_au7",
    toolCallId: "toolu_ask_au7",
    toolName: "ask_user",
    input: { questions: [] },
    result: { content: [{ type: "text", text }], details: payload },
    isError,
    startedAt: 1789728000000,
    timestamp: 1789728000000,
  };
  return {
    role: "custom",
    customType: "openclaw.nested-tool.v1",
    display: true,
    excludeFromContext: true,
    content: trailing
      ? JSON.stringify({ scopeId: details.scopeId, toolCallId: details.toolCallId, toolName: details.toolName, isError: details.isError })
      : "",
    details,
  };
}

// 载体③：tool_call 包装的 toolResult（生产 seq 1701 形态）。withResultDetails=false
// 时剥掉 result.details，强迫提取器走 content 文本块解析路径。
function toolCallWrapperResult(activity, { isError = false, withResultDetails = true } = {}) {
  const result = withResultDetails
    ? activity.details.result
    : { content: activity.details.result.content };
  const wrapper = {
    tool: { id: "openclaw:core:ask_user", name: "ask_user", source: "openclaw" },
    result,
  };
  return {
    role: "toolResult",
    toolCallId: activity.details.parentToolCallId,
    toolName: "tool_call",
    content: [{ type: "text", text: JSON.stringify(wrapper, null, 2) }],
    isError,
  };
}

function customAnswersOps(values) {
  return [
    { slot: "frog", action: "replace", value: values.frog, evidence: values.frog },
    { slot: "p2", action: "replace", value: values.p2, evidence: values.p2 },
    { slot: "p3", action: "replace", value: values.p3, evidence: values.p3 },
  ];
}

const CUSTOM_ANSWERS = { "q-frog": ["自定义甲"], "q-p2": ["自定义乙"], "q-p3": ["测试"] };

// ---------------------------------------------------------------- AU7 生产现场复刻
test("AU7 四轮·复刻20:43生产现场（媒体占位prompt+嵌套活动+tool_call包装双载体）→ 自定义「测试」必须入账", async () => {
  const h = setupLiveHarness();
  try {
    const ctx = userCtx(WECHAT_KEY, "turn-au7");
    const answers = {
      "q-frog": ["A. 完成著作权案证据目录"],
      "q-p2": ["A. 整理 Planka 看板"],
      "q-p3": ["测试"], // 面板自定义输入（20:43 被拒的那一个）
    };
    const activity = nestedAskUserActivity(answers);
    await h.beforePromptBuild({ prompt: MEDIA_PLACEHOLDER_PROMPT }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-au7",
        turnId: "turn-au7",
        sessionKey: WECHAT_KEY,
        prompt: MEDIA_PLACEHOLDER_PROMPT,
        messages: [
          { role: "user", content: MEDIA_PLACEHOLDER_PROMPT },
          { role: "assistant", content: [{ type: "toolCall", id: "toolu_wrap_au7", name: "tool_call", arguments: {} }] },
          activity,
          toolCallWrapperResult(activity),
          { role: "assistant", content: [{ type: "text", text: "已收到" }] },
          // finalize 事件尾部追加的嵌套活动投影副本（projectNestedToolActivityForHooks）
          nestedAskUserActivity(answers, { trailing: true }),
        ],
        hadDeterministicSideEffect: true,
        lastAssistantMessage: reply(
          "已收到你的三件事选择：第一件完成著作权案证据目录，第二件整理 Planka 看板，第三件测试。90秒内可反悔，之后自动收拢。" + LIVE_BAR,
          liveContract({ turnId: "turn-au7", operations: [
            { slot: "frog", action: "select", choice: "A", evidence: "A. 完成著作权案证据目录" },
            { slot: "p2", action: "select", choice: "A", evidence: "A. 整理 Planka 看板" },
            { slot: "p3", action: "replace", value: "测试", evidence: "测试" },
          ] }),
        ),
      },
      ctx,
    );
    assert.equal(
      decision?.action,
      "continue",
      `20:43 现场必须入账；实际=${decision?.action}，拒绝原因=${decision?.reason}`,
    );
    const state = h.readState();
    assert.equal(state.stateRevision, 2, "双载体现场轮必须推进状态");
    assert.equal(state.workingDraft.frog.task, "完成著作权案证据目录");
    assert.equal(state.workingDraft.p2.task, "整理 Planka 看板");
    assert.equal(state.workingDraft.p3.task, "测试", "面板自定义「测试」必须经 replace 落槽（20:43 被拒的缺口）");
    assert.equal(state.status, "draft_ready");
    assert.equal(state.turnLog.length, 1);
    // 现场录像：finalize 事件形态已落盘至 stateRoot/diagnostics/（覆盖式，保留最新一次）
    const finalizeRecordingPath = join(h.directory, "diagnostics", "morning-finalize-event.json");
    assert.ok(existsSync(finalizeRecordingPath), "finalize 现场录像文件必须存在");
    const recorded = JSON.parse(readFileSync(finalizeRecordingPath, "utf8"));
    assert.equal(recorded.hook, "before_agent_finalize");
    assert.ok(Array.isArray(recorded.messages) && recorded.messages.length >= 5, "录像必须含 messages 形态");
    const customRecorded = recorded.messages.filter((m) => m.role === "custom");
    assert.ok(customRecorded.length > 0 && customRecorded.every((m) => m.customType), "custom 消息必须带 customType");
  } finally {
    h.cleanup();
  }
});

// ---------------------------------------------------------------- AU8 变体①
test("AU8 四轮变体·仅tool_call包装载体（无result.details，纯content文本解析）→ 入账", async () => {
  const h = setupLiveHarness();
  try {
    const ctx = userCtx(WECHAT_KEY, "turn-au8");
    const activity = nestedAskUserActivity(CUSTOM_ANSWERS);
    // 剥掉嵌套活动消息，只留 wrapper；且 wrapper 不带 result.details →
    // 提取器必须从 content 文本块尾部的 JSON payload 拿到答案。
    const wrapper = toolCallWrapperResult(activity, { withResultDetails: false });
    await h.beforePromptBuild({ prompt: "回来了。" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-au8",
        turnId: "turn-au8",
        sessionKey: WECHAT_KEY,
        prompt: "回来了。",
        messages: [
          { role: "user", content: "回来了。" },
          { role: "assistant", content: [{ type: "toolCall", id: "toolu_wrap_au7", name: "tool_call", arguments: {} }] },
          wrapper,
        ],
        lastAssistantMessage: reply(
          "已收到你的三件事选择：自定义甲、自定义乙、测试。90秒内可反悔。" + LIVE_BAR,
          liveContract({ turnId: "turn-au8", operations: customAnswersOps({ frog: "自定义甲", p2: "自定义乙", p3: "测试" }) }),
        ),
      },
      ctx,
    );
    assert.equal(
      decision?.action,
      "continue",
      `tool_call 包装载体（纯文本解析）必须入账；实际=${decision?.action}，原因=${decision?.reason}`,
    );
    const state = h.readState();
    assert.equal(state.workingDraft.frog.task, "自定义甲");
    assert.equal(state.workingDraft.p3.task, "测试");
    assert.equal(state.status, "draft_ready");
  } finally {
    h.cleanup();
  }
});

// ---------------------------------------------------------------- AU9 变体②
test("AU9 四轮变体·仅尾部投影嵌套活动载体（trailing形态，content=JSON串）→ 入账", async () => {
  const h = setupLiveHarness();
  try {
    const ctx = userCtx(WECHAT_KEY, "turn-au9");
    // 只用 finalize 事件尾部追加的投影副本形态：content 是
    // JSON.stringify({scopeId,toolCallId,toolName,isError})，答案只在 details.result。
    const trailing = nestedAskUserActivity(CUSTOM_ANSWERS, { trailing: true });
    await h.beforePromptBuild({ prompt: "回来了。" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-au9",
        turnId: "turn-au9",
        sessionKey: WECHAT_KEY,
        prompt: "回来了。",
        messages: [
          { role: "user", content: "回来了。" },
          { role: "assistant", content: [{ type: "text", text: "已收到" }] },
          trailing,
        ],
        lastAssistantMessage: reply(
          "已收到你的三件事选择：自定义甲、自定义乙、测试。90秒内可反悔。" + LIVE_BAR,
          liveContract({ turnId: "turn-au9", operations: customAnswersOps({ frog: "自定义甲", p2: "自定义乙", p3: "测试" }) }),
        ),
      },
      ctx,
    );
    assert.equal(
      decision?.action,
      "continue",
      `尾部投影载体必须入账；实际=${decision?.action}，原因=${decision?.reason}`,
    );
    const state = h.readState();
    assert.equal(state.workingDraft.p2.task, "自定义乙");
    assert.equal(state.workingDraft.p3.task, "测试");
    assert.equal(state.status, "draft_ready");
  } finally {
    h.cleanup();
  }
});

// ---------------------------------------------------------------- AU10 兑底通道
// ---------------------------------------------------------------- 兼发剥离
test("AU10 四轮·工具载体全空时内嵌答案块兑底入账 + 发送时与契约同点剥离", async () => {
  const h = setupLiveHarness();
  try {
    const ctx = userCtx(WECHAT_KEY, "turn-au10");
    await h.beforePromptBuild({ prompt: "回来了。" }, ctx);
    const answersPayload = { answers: { answers: { "q-frog": ["自定义甲"], "q-p2": ["自定义乙"], "q-p3": ["测试"] } } };
    const visible = "已收到你的三件事选择：自定义甲、自定义乙、测试。90秒内可反悔。" + LIVE_BAR;
    const contract = liveContract({ turnId: "turn-au10", operations: customAnswersOps({ frog: "自定义甲", p2: "自定义乙", p3: "测试" }) });
    const fullReply =
      visible +
      "\n<!-- MORNING_V2_ANSWERS\n" + JSON.stringify(answersPayload) + "\n-->\n" +
      "<!-- MORNING_V2_CONTRACT\n" + JSON.stringify(contract) + "\n-->";
    const decision = await h.finalize(
      {
        runId: "turn-au10",
        turnId: "turn-au10",
        sessionKey: WECHAT_KEY,
        prompt: "回来了。",
        messages: [{ role: "user", content: "回来了。" }], // 无任何工具载体
        lastAssistantMessage: fullReply,
      },
      ctx,
    );
    assert.equal(
      decision?.action,
      "continue",
      `内嵌答案块兑底必须入账；实际=${decision?.action}，原因=${decision?.reason}`,
    );
    const state = h.readState();
    assert.equal(state.workingDraft.p3.task, "测试");
    assert.equal(state.status, "draft_ready");
    // 发送剥离：答案块与契约在同一处理点剥离，用户看不到任何机器块
    const sendResult = await h.messageSending({ content: fullReply });
    assert.ok(sendResult?.content, "剥离后必须有可见内容");
    assert.ok(!sendResult.content.includes("MORNING_V2_ANSWERS"), "答案块必须剥离");
    assert.ok(!sendResult.content.includes("MORNING_V2_CONTRACT"), "契约必须剥离");
    assert.ok(sendResult.content.includes("自定义甲"), "可见正文必须保留");
  } finally {
    h.cleanup();
  }
});

// ---------------------------------------------------------------- AU11 守门
test("AU11 四轮守门·新载体在场但evidence不在prompt也不在任何载体/答案块 → 仍拒", async () => {
  const h = setupLiveHarness();
  try {
    const ctx = userCtx(WECHAT_KEY, "turn-au11");
    const activity = nestedAskUserActivity({
      "q-frog": ["A. 完成著作权案证据目录"],
      "q-p2": ["A. 整理 Planka 看板"],
      "q-p3": ["测试"],
    });
    await h.beforePromptBuild({ prompt: "回来了。" }, ctx);
    const decision = await h.finalize(
      {
        runId: "turn-au11",
        turnId: "turn-au11",
        sessionKey: WECHAT_KEY,
        prompt: "回来了。",
        messages: [
          { role: "user", content: "回来了。" },
          activity,
          toolCallWrapperResult(activity),
        ],
        lastAssistantMessage: reply(
          "已记下你的选择。" + LIVE_BAR,
          liveContract({ turnId: "turn-au11", operations: [
            { slot: "frog", action: "select", choice: "A", evidence: "A. 完成著作权案证据目录" },
            { slot: "p2", action: "select", choice: "A", evidence: "A. 整理 Planka 看板" },
            { slot: "p3", action: "replace", value: "编造的第三件", evidence: "载体里没有这句编造话" },
          ] }),
        ),
      },
      ctx,
    );
    assert.equal(decision?.action, "revise", "多载体扩展不得给编造证据开门");
    assert.match(decision.reason, /操作证据不在用户原话中/);
    assert.equal(h.readState().stateRevision, 1, "反例不得推进状态");
    assert.equal(h.readState().turnLog.length, 0, "反例不得入账");
  } finally {
    h.cleanup();
  }
});

// ============================================================================
// 七轮用例（2026-10-12 凌晨 00:44-52 实锤链）：零点翻页盲区。
//   病根：statePathFor 只解析「今天」的 YYYY-MM-DD-morning.json。跨零点后
//   昨晚还激活的账本（draft_ready / awaiting_final_confirmation 等）瞬间
//   隐形——注入不发生、捕获不存在、finalize 在 !captured 前静默丢契约
//   （当晚三份调试流零痕迹）；watchdog 的 today_state_path() 同病。
//   修法：① statePathFor 48h（今天+昨天）回看兜底，取最近一份激活账；
//   ② finalize 检出契约但无账/无 captured → console.warn 一行 +
//   ack_decision skipped:no_captured_turn；③ 注入 compact 带 statePath。
// ============================================================================

// 跨零点 harness：不走显式 statePath（那会绕开日期解析分支），改用
// stateRoot + 固定 now，让 statePathFor 走真实的「今天→回看」路径。
// files 的键是 stateRoot 下的文件名（YYYY-MM-DD-morning.json）。
function setupMidnightHarness({
  now = new Date("2026-10-12T00:30:00+08:00"),
  nowIso = "2026-10-12T00:30:00+08:00",
  files = {},
} = {}) {
  const directory = mkdtempSync(join(tmpdir(), "morning-v2-midnight-"));
  for (const [name, content] of Object.entries(files)) {
    writeFileSync(join(directory, name), typeof content === "string" ? content : JSON.stringify(content));
  }
  const handlers = new Map();
  const api = { on(name, handler, options) { handlers.set(name, { handler, options }); } };
  const defaults = {
    mode: "live",
    stateRoot: directory,
    auditPath: join(directory, "audit.jsonl"),
    ackDecisionLogPath: join(directory, "ack-decisions.jsonl"),
    expectedSenderId: OWNER_ID,
    settleScheduler: "off",
    nowIso,
    now: () => now,
  };
  registerMorningV2ShadowHooks(api, defaults);
  const call = (name) => handlers.get(name).handler;
  return {
    directory,
    stateRoot: directory,
    defaults,
    beforePromptBuild: (event, ctx) => call("before_prompt_build")(event, ctx),
    finalize: (event, ctx) => call("before_agent_finalize")(event, ctx),
    readStateFile: (name) => JSON.parse(readFileSync(join(directory, name), "utf8")),
    cleanup() {
      rmSync(directory, { recursive: true, force: true });
    },
  };
}

test("MID1 七轮·昨天激活账+今天无账（跨零点）→ 钩子按昨天账接契约入账（改前红=修复目标）", async () => {
  const h = setupMidnightHarness({
    files: { "2026-10-11-morning.json": readFileSync(LIVE_FIXTURE, "utf8") },
  });
  try {
    const ctx = userCtx(WECHAT_KEY, "turn-mid-1");
    const injected = await h.beforePromptBuild({ prompt: "1A 2B 3B" }, ctx);
    assert.ok(injected?.prependContext, "跨零点后昨天的激活账必须照常注入（改前：今天无账→账本隐形）");
    assert.match(injected.prependContext, /2026-10-11-morning\.json/, "注入 compact 必须带 statePath（一眼可见注入来自哪个文件）");
    const decision = await h.finalize(
      {
        runId: "turn-mid-1",
        turnId: "turn-mid-1",
        sessionKey: WECHAT_KEY,
        prompt: "1A 2B 3B",
        messages: [{ role: "user", content: "1A 2B 3B" }],
        lastAssistantMessage: completeUpdateReply({ turnId: "turn-mid-1", evidence: "1A" }),
      },
      ctx,
    );
    assert.equal(decision?.action, "continue", `昨天账本必须接契约入账；实际=${decision?.action}`);
    const state = h.readStateFile("2026-10-11-morning.json");
    assert.equal(state.stateRevision, 2, "入账必须推进昨天账本的 revision");
    assert.equal(state.status, "draft_ready");
    assert.equal(state.turnLog.length, 1);
    assert.ok(state.processedTurnIds.includes("turn-mid-1"));
    assert.ok(!existsSync(join(h.stateRoot, "2026-10-12-morning.json")), "不得凭空创建今天的状态文件");
  } finally {
    h.cleanup();
  }
});

test("MID2 七轮守门·窗口外（>48h）老账不接（改前改后都必须绿）", async () => {
  const h = setupMidnightHarness({
    files: { "2026-10-09-morning.json": readFileSync(LIVE_FIXTURE, "utf8") },
  });
  try {
    const ctx = userCtx(WECHAT_KEY, "turn-mid-2");
    const injected = await h.beforePromptBuild({ prompt: "1A 2B 3B" }, ctx);
    assert.equal(injected, undefined, "三天前的老账不得注入（回看窗口 48h）");
    const decision = await h.finalize(
      {
        runId: "turn-mid-2",
        turnId: "turn-mid-2",
        sessionKey: WECHAT_KEY,
        prompt: "1A 2B 3B",
        messages: [{ role: "user", content: "1A 2B 3B" }],
        lastAssistantMessage: completeUpdateReply({ turnId: "turn-mid-2", evidence: "1A" }),
      },
      ctx,
    );
    assert.equal(decision, undefined, "老账不得接契约入账");
    const state = h.readStateFile("2026-10-09-morning.json");
    assert.equal(state.stateRevision, 1, "老账不得被动");
    assert.equal(state.turnLog.length, 0);
  } finally {
    h.cleanup();
  }
});

test("MID3 七轮·回复含契约但无账可接 → console.warn + ack_decision skipped:no_captured_turn 留痕（改前红=修复目标）", async (t) => {
  const h = setupMidnightHarness({ files: {} }); // 今天无账、回看窗口内也无账
  try {
    const warns = [];
    t.mock.method(console, "warn", (...args) => {
      warns.push(args.map(String).join(" "));
    });
    const ctx = userCtx(WECHAT_KEY, "turn-mid-3");
    const decision = await h.finalize(
      {
        runId: "turn-mid-3",
        turnId: "turn-mid-3",
        sessionKey: WECHAT_KEY,
        prompt: "确认定稿",
        messages: [{ role: "user", content: "确认定稿" }],
        lastAssistantMessage: completeUpdateReply({ turnId: "turn-mid-3", evidence: "1A" }),
      },
      ctx,
    );
    assert.equal(decision, undefined, "无账可接时决定仍为空（留痕不打断原行为）");
    const warn = warns.find((w) => w.includes("MORNING_V2_CONTRACT") && w.includes("no capturable turn"));
    assert.ok(warn, "必须 console.warn 一行丢弃痕迹（改前零痕迹）");
    assert.ok(warn.includes("turn-mid-3"), "warn 必须含 turnKey");
    assert.ok(warn.includes("2026-10-12-morning.json"), "warn 必须含解析到的 statePath");
    const lines = readFileSync(join(h.directory, "ack-decisions.jsonl"), "utf8")
      .trim().split("\n").map((l) => JSON.parse(l));
    const dropped = lines.find((l) => l.kind === "ack_decision" && l.outcome === "skipped:no_captured_turn");
    assert.ok(dropped, "必须落一条 ack_decision skipped:no_captured_turn 记录");
    assert.equal(dropped.turnKey, "turn-mid-3");
    assert.equal(dropped.sessionKey, WECHAT_KEY);
    assert.ok(String(dropped.statePath || "").includes("2026-10-12-morning.json"), "记录必须含解析到的 statePath");
  } finally {
    h.cleanup();
  }
});
