import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import test from "node:test";

import { buildInitPresentation } from "../plugin/hook-adapter.mjs";

// 2026-11-30 真机实锤：块类型写成 "actions"，OpenClaw 规范是 "buttons"；
// normalizeMessagePresentation 直接丢弃未知块 → presentation 为空 → 降级纯文本。
// 旧测试只查「按钮数/标签长度」，没拿真规范验，所以一直是绿的。
//
// 这里用 OpenClaw 自带的校验器（若本机有安装）做真实校验；没有安装时退回结构断言。
const candidates = [
  join(homedir(), ".openclaw/tools/node-v24.21.0/lib/node_modules/openclaw/dist/payload-DD64v4IB.mjs"),
];
let normalize;
for (const p of candidates) {
  try {
    const mod = await import(p);
    normalize = mod.normalizeMessagePresentation ?? Object.values(mod).find((v) => typeof v === "function" && v.name === "normalizeMessagePresentation");
    if (normalize) break;
  } catch {}
}

const ALLOWED_BLOCK_TYPES = new Set(["text", "context", "divider", "buttons", "select", "chart", "table"]);

function checkPresentation(presentation, label) {
  assert.ok(presentation?.blocks?.length, `${label}: presentation 必须有块`);
  for (const block of presentation.blocks) {
    assert.ok(ALLOWED_BLOCK_TYPES.has(block.type), `${label}: 块类型 "${block.type}" 不在 OpenClaw 规范内`);
    if (block.type === "buttons") {
      assert.ok(Array.isArray(block.buttons) && block.buttons.length > 0, `${label}: buttons 块必须有按钮`);
      for (const b of block.buttons) {
        assert.equal(typeof b.label, "string");
        assert.ok(b.label.length > 0 && b.label.length <= 40, `${label}: 标签 1~40 字`);
        assert.equal(b.action?.type, "command", `${label}: 按钮必须是 command 动作`);
        assert.ok(b.action.command?.trim(), `${label}: command 不能为空`);
      }
    }
  }
  if (normalize) {
    const normalized = normalize(presentation);
    assert.ok(normalized && normalized.blocks.length > 0, `${label}: OpenClaw normalizeMessagePresentation 判定为空（会被降级成纯文本）`);
    const btnBlocks = normalized.blocks.filter((b) => b.type === "buttons");
    assert.ok(btnBlocks.length >= 1, `${label}: 规范化后没有 buttons 块`);
    for (const b of btnBlocks.flatMap((x) => x.buttons)) {
      assert.equal(b.action?.type, "command");
      assert.ok(b.action.command, `${label}: 规范化后按钮的 command 丢失`);
    }
  }
}

test("init card blocks follow OpenClaw MessagePresentation spec (every step)", () => {
  for (const step of [1, 2, 3, 4]) {
    checkPresentation(buildInitPresentation(step), `init step ${step}`);
  }
});

test("morning three-things card blocks follow OpenClaw MessagePresentation spec", async () => {
  const { spawnSync } = await import("node:child_process");
  const { mkdtempSync, writeFileSync } = await import("node:fs");
  const { tmpdir } = await import("node:os");
  const ROOT = join(import.meta.dirname, "..");
  const state = JSON.parse(readFileSync(join(ROOT, "fixtures", "live-state.json"), "utf8"));
  for (const status of ["awaiting_user", "draft_ready", "awaiting_final_confirmation"]) {
    const s = { ...state, status };
    const dir = mkdtempSync(join(tmpdir(), "card-"));
    const sp = join(dir, "2026-11-30-morning.json");
    writeFileSync(sp, JSON.stringify(s));
    const r = spawnSync("python3", [join(ROOT, "plugin", "normalizer.py"), "--action", "feishu-card", "--input", "-"], {
      input: JSON.stringify({ mode: "live", statePath: sp }),
      encoding: "utf8",
      env: { ...process.env, PYTHONDONTWRITEBYTECODE: "1" },
    });
    const out = JSON.parse(r.stdout);
    if (!out.active) continue; // 该 fixture 不支持的状态跳过
    checkPresentation(out.presentation, `morning card ${status}`);
  }
});
