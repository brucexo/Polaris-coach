// [2026-10-10 注入范围修复 S2/S3] 注入白名单与过期冷却的行为测试。
// 覆盖验收标准 ①③④：
//   ① 提案活跃期间，非投递会话（telegram）不被注入协议
//   ③ 大小写两种拼写（cron 记录全小写 / 运行时混合大小写）都过白名单
//   ④ expiresAt 已过即停注入；存量状态无 originSessionKeys 时放行（过渡策略）
import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { registerMorningV2ShadowHooks } from "../plugin/hook-adapter.mjs";

const WEIXIN_KEY_MIXED =
  "agent:main:openclaw-weixin:direct:Example_Owner_001@im.wechat";
const WEIXIN_KEY_LOWER =
  "agent:main:openclaw-weixin:direct:example_owner_001@im.wechat";
const TELEGRAM_KEY = "agent:main:telegram:direct:100000001";

function makeStateFile(dir, overrides = {}) {
  const path = join(dir, "2026-10-10-morning.json");
  const base = {
    kind: "morning",
    mode: "live",
    proposalId: "M-TEST0001",
    status: "awaiting_user",
    stateRevision: 1,
    expiresAt: null,
    originSessionKeys: [WEIXIN_KEY_LOWER],
    ...overrides,
  };
  writeFileSync(path, JSON.stringify(base));
  return path;
}

async function runHook(statePath, sessionKey, extra = {}) {
  const hooks = {};
  const api = { on: (name, fn) => { hooks[name] = fn; } };
  registerMorningV2ShadowHooks(api, {
    mode: "live",
    statePathResolver: () => statePath,
    expectedSenderId: "Example_Owner_001@im.wechat",
    ...extra,
  });
  return hooks["before_prompt_build"](
    { prompt: "在吗", sessionId: sessionKey },
    { sessionKey, trigger: "user" },
  );
}

test("微信发起会话（运行时混合大小写拼写）→ 注入协议", async () => {
  const dir = mkdtempSync(join(tmpdir(), "mv2-inject-"));
  try {
    const statePath = makeStateFile(dir); // originSessionKeys 存的是小写拼写
    const result = await runHook(statePath, WEIXIN_KEY_MIXED);
    assert.ok(result?.prependContext, "发起会话应收到 prependContext 注入");
    assert.match(result.prependContext, /晨间 Main Agent V2/);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("大小写回归：cron 记录的全小写拼写同样放行", async () => {
  const dir = mkdtempSync(join(tmpdir(), "mv2-inject-"));
  try {
    const statePath = makeStateFile(dir);
    const result = await runHook(statePath, WEIXIN_KEY_LOWER);
    assert.ok(result?.prependContext, "全小写拼写的发起会话也应被注入");
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("非投递会话（telegram）→ 不注入", async () => {
  const dir = mkdtempSync(join(tmpdir(), "mv2-inject-"));
  try {
    const statePath = makeStateFile(dir);
    const result = await runHook(statePath, TELEGRAM_KEY);
    assert.equal(result, undefined, "无关渠道会话不应收到任何注入");
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("存量状态无 originSessionKeys → 放行注入（过渡策略）", async () => {
  const dir = mkdtempSync(join(tmpdir(), "mv2-inject-"));
  try {
    const statePath = makeStateFile(dir, { originSessionKeys: null });
    const result = await runHook(statePath, TELEGRAM_KEY);
    assert.ok(result?.prependContext, "字段缺失时放行，避免把活跃提案卡死");
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("过期即停：expiresAt 已过 → 不注入（不等 watchdog）", async () => {
  const dir = mkdtempSync(join(tmpdir(), "mv2-inject-"));
  try {
    const statePath = makeStateFile(dir, {
      expiresAt: "2026-10-10T08:00:00+08:00",
    });
    const result = await runHook(statePath, WEIXIN_KEY_MIXED, {
      nowIso: "2026-10-10T18:00:00+08:00",
    });
    assert.equal(result, undefined, "过期提案不应再注入");
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("未过期 → 正常注入", async () => {
  const dir = mkdtempSync(join(tmpdir(), "mv2-inject-"));
  try {
    const statePath = makeStateFile(dir, {
      expiresAt: "2026-10-10T18:47:32+08:00",
    });
    const result = await runHook(statePath, WEIXIN_KEY_MIXED, {
      nowIso: "2026-10-10T09:00:00+08:00",
    });
    assert.ok(result?.prependContext, "有效期内发起会话正常注入");
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
