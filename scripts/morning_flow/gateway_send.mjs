// gateway_send.mjs — 通过 Gateway WS RPC 直发渠道消息（晨间投递专用，最小实现）
// 协议来源：docs.openclaw.ai/gateway/protocol（connect 握手 + req/res 帧）
// 用法：node gateway_send.mjs --to <target> --channel <channel> --account <id> --message <text> [--media <path>] [--gateway <ws-url>]
// 输出：单行 JSON {ok, messageId?, status?, error?}；token 永不打印。

import fs from "node:fs";
import path from "node:path";
import os from "node:os";

function parseArgs(argv) {
  const out = {};
  for (let i = 2; i < argv.length; i++) {
    const k = argv[i];
    if (k === "--to") out.to = argv[++i];
    else if (k === "--channel") out.channel = argv[++i];
    else if (k === "--account") out.account = argv[++i];
    else if (k === "--agent") out.agent = argv[++i];
    else if (k === "--message") out.message = argv[++i];
    else if (k === "--media") out.media = argv[++i];
    else if (k === "--gateway") out.gateway = argv[++i];
    else if (k === "--list-methods") out.listMethods = true;
    else if (k === "--timeout") out.timeoutMs = Number(argv[++i]);
  }
  return out;
}

const args = parseArgs(process.argv);
const OPENCLAW_DIR = path.join(os.homedir(), ".openclaw");
const CONFIG = path.join(OPENCLAW_DIR, "openclaw.json");

function readGatewayToken() {
  // 优先级：环境变量 → ~/.openclaw/.env 的 OPENCLAW_GATEWAY_TOKEN → openclaw.json gateway.auth.token
  const envTok = process.env.OPENCLAW_GATEWAY_TOKEN?.trim();
  if (envTok) return envTok;
  const envFile = path.join(OPENCLAW_DIR, ".env");
  try {
    for (const line of fs.readFileSync(envFile, "utf8").split(/\r?\n/)) {
      const m = line.match(/^OPENCLAW_GATEWAY_TOKEN\s*=\s*\"?([^\"#]+?)\"?\s*$/);
      if (m && m[1].trim()) return m[1].trim();
    }
  } catch {}
  const raw = fs.readFileSync(CONFIG, "utf8");
  const m = raw.match(/"mode"\s*:\s*"token"\s*,\s*"token"\s*:\s*"([^"]+)"/);
  if (!m) throw new Error("gateway auth token not found (env/.env/openclaw.json)");
  return m[1];
}

function fail(msg, extra) {
  console.log(JSON.stringify({ ok: false, error: msg, ...extra }));
  process.exit(1);
}

const wsBase = args.gateway || "ws://127.0.0.1:18789";
const timeoutMs = args.timeoutMs || 30000;

let token;
try {
  token = readGatewayToken();
} catch (e) {
  fail("config: " + e.message);
}
if (!args.listMethods && !args.to) fail("missing --to");
if (!args.listMethods && !args.message && !args.media) fail("missing --message/--media");

const ws = new WebSocket(wsBase);
const pending = new Map();
let nextId = 1;

function request(method, params) {
  return new Promise((resolve, reject) => {
    const id = "r" + nextId++;
    pending.set(id, { resolve, reject, method });
    ws.send(JSON.stringify({ type: "req", id, method, params }));
    setTimeout(() => {
      if (pending.has(id)) {
        pending.delete(id);
        reject(new Error(`rpc timeout: ${method}`));
      }
    }, timeoutMs);
  });
}

ws.onerror = (e) => fail("ws error: " + (e.message || e.type || "unknown"));

ws.onopen = async () => {
  try {
    // 第一帧必须是 connect
    const hello = await request("connect", {
      minProtocol: 4,
      maxProtocol: 4,
      client: {
        id: "cli",
        version: "2026.8.2",
        platform: "linux",
        mode: "cli",
      },
      role: "operator",
      scopes: ["operator.read", "operator.write"],
      caps: [],
      commands: [],
      permissions: {},
      auth: { token },
      locale: "zh-CN",
      userAgent: "morning-delivery/1.0",
    });
    const methods = hello?.features?.methods || [];
    if (args.listMethods) {
      console.log(JSON.stringify({ ok: true, methods }));
      ws.close();
      process.exit(0);
    }

    // 找 send 类方法：优先裸 send，其次 *.send 中带渠道参数的
    const sendMethod = methods.includes("send")
      ? "send"
      : methods.find((m) => m === "message.send" || m === "channel.send");
    if (!sendMethod) fail("no send method in gateway features.methods", { methods });

    const params = {
      to: args.to,
      channel: args.channel,
      accountId: args.account,
      agentId: args.agent || "main",
      idempotencyKey: (globalThis.crypto?.randomUUID?.() || `md-${Date.now()}-${Math.random().toString(36).slice(2)}`),
    };
    if (args.message) params.message = args.message;
    if (args.media) {
      // 本地文件先不传 URL：gateway 在本机，直接给绝对路径由其物化
      params.mediaUrl = args.media;
    }
    const res = await request(sendMethod, params);
    console.log(
      JSON.stringify({
        ok: true,
        method: sendMethod,
        status: res?.status,
        messageId: res?.messageId,
        raw: typeof res === "object" ? undefined : res,
      }),
    );
    ws.close();
    process.exit(0);
  } catch (e) {
    fail(e.message);
  }
};

ws.onmessage = (ev) => {
  let frame;
  try {
    frame = JSON.parse(typeof ev.data === "string" ? ev.data : String(ev.data));
  } catch {
    return;
  }
  if (frame.type === "res" && pending.has(frame.id)) {
    const p = pending.get(frame.id);
    pending.delete(frame.id);
    if (frame.ok === false) {
      p.reject(new Error(`rpc ${p.method} failed: ${frame.error?.code || ""} ${frame.error?.message || ""}`.trim()));
    } else {
      p.resolve(frame.payload);
    }
  }
};

setTimeout(() => fail("overall timeout"), timeoutMs + 5000);
