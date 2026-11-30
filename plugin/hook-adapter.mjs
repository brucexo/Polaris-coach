import { appendFileSync, existsSync, mkdirSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { spawn, spawnSync } from "node:child_process";
import { homedir, tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";


const MODULE_DIR = dirname(fileURLToPath(import.meta.url));
const FLOW_SCRIPTS_DIR = process.env.MORNING_FLOW_SCRIPTS_DIR || join(homedir(), ".openclaw", "workspace", "scripts", "morning_flow");
const DEFAULT_NORMALIZER = resolve(MODULE_DIR, "normalizer.py");
const DEFAULT_SAFE_WRITER = join(FLOW_SCRIPTS_DIR, "morning_pending_processor.py");
const DEFAULT_OPENCLAW_CLI = process.env.OPENCLAW_CLI || "openclaw";

function resolveFlowScriptsDir(options) {
  return resolve(options?.flowScriptsDir || FLOW_SCRIPTS_DIR);
}

function resolveLogger(api, options) {
  const hostLogger = options?.logger || api?.logger;
  return {
    info(...args) {
      if (typeof hostLogger?.info === "function") hostLogger.info(...args);
      else console.log(...args);
    },
    warn(...args) {
      if (typeof hostLogger?.warn === "function") hostLogger.warn(...args);
      else console.warn(...args);
    },
    error(...args) {
      if (typeof hostLogger?.error === "function") hostLogger.error(...args);
      else console.error(...args);
    },
  };
}

function resolveDiagnosticPath(options, statePath, filename, explicitKey) {
  if (explicitKey && options?.[explicitKey]) {
    return resolve(String(options[explicitKey]));
  }
  const baseDir = options?.stateRoot || (statePath ? dirname(String(statePath)) : "") || tmpdir();
  return resolve(baseDir, "diagnostics", filename);
}
const ACTIVE_STATUSES = new Set([
  "awaiting_user",
  "collecting", // 旧名，兼容收拢中遗留的状态文件
  "draft_ready",
  "awaiting_final_confirmation",
]);
const CONTRACT_RE = /<!--\s*MORNING_V2_CONTRACT\b[\s\S]*?(?:-->|$)/g;
// [2026-10-11 桥修复四轮] 回复内嵌答案块（ask_user 答案兜底通道）：模型在契约
// 注释之前附 <!-- MORNING_V2_ANSWERS {answers JSON} -->，发送时与契约一并剥离。
const ANSWERS_RE = /<!--\s*MORNING_V2_ANSWERS\b[\s\S]*?(?:-->|$)/g;
// OpenClaw wraps the retry prompt when before_agent_finalize returns "revise".
// The wrapper REPLACES the user's original message in the model prompt, so the
// turn's captured prompt (used as the evidence-check baseline) must instead be
// recovered from the session history in event.messages.
const RETRY_PROMPT_RE =
  /^Before accepting the previous final answer, apply this revision request and produce the revised final answer\./;


function recoverOriginalUserPrompt(event) {
  const messages = Array.isArray(event?.messages) ? event.messages : [];
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const message = messages[i];
    if (!message || message.role !== "user") continue;
    const content = typeof message.content === "string"
      ? message.content
      : Array.isArray(message.content)
        ? message.content.map((part) => part?.text ?? "").join("")
        : "";
    const text = content.trim();
    if (!text || RETRY_PROMPT_RE.test(text)) continue;
    return text;
  }
  return String(event?.prompt || "");
}

// [2026-10-11 桥修复] 桥回放/系统代发轮的识别：这类 prompt 不是用户意志，
// 必须在注入/白名单/捕获之前短路——不注入、不捕获、不入账。
const BRIDGE_SYSTEM_PROMPT_PREFIXES = ["[mirror:morning-bridge]", "（选择题已超时"];

// 飞书入站消息信封："[message_id: om_xxx]\n<发送者名>: <正文>"（与 normalizer.CHANNEL_ENVELOPE_RE 同构）。
// 2026-11-30 实锤：钩子拿到的 cleanedBody 带信封，精确匹配「初始化」等口令全部落空。
const CHANNEL_ENVELOPE_PREFIX_RE = /^\[message_id:\s*[^\]]+\]\s*\n[^\n:]*:\s?/;

export function stripChannelEnvelope(text) {
  return String(text ?? "").replace(CHANNEL_ENVELOPE_PREFIX_RE, "").trim();
}

function isBridgeSystemPrompt(text) {
  const raw = String(text || "");
  return BRIDGE_SYSTEM_PROMPT_PREFIXES.some((prefix) => raw.startsWith(prefix));
}


// ============================================================================
// [2026-10-11 桥修复三轮] ask_user 面板答案纳入 evidence 语料。
// 面板答案以工具结果（role=toolResult, toolName=ask_user）形态回到模型，不在
// event.prompt 里——旧 captureUserPrompt 只捕 prompt，模型引用面板文字
// （选项标签/自定义输入框文字）作 evidence 时两头够不着，整份契约被打回
// （20:11:52 实锤：prompt=「回来了。」，p3 replace value/evidence=「测试」被拒）。
// ============================================================================

function messageText(message) {
  if (typeof message?.content === "string") return message.content;
  if (Array.isArray(message?.content)) {
    return message.content.map((part) => part?.text ?? "").join("");
  }
  return "";
}

// ask_user 工具结果（dist ask-user-tool answeredResult 的实锤结构）：
// details = {status:"answered", answers:{answers:{<questionId>:[答案,...]}}}；
// 文本 = 「header: 值, 值」行 + 空行 + JSON payload。details 优先，文本兜底。
function askUserAnswerValuesFromPayload(payload) {
  const out = [];
  const collect = (byId) => {
    if (!byId || typeof byId !== "object") return;
    for (const key of Object.keys(byId)) {
      const values = byId[key];
      if (Array.isArray(values)) {
        for (const value of values) out.push(String(value ?? ""));
      } else if (values !== undefined && values !== null) {
        out.push(String(values));
      }
    }
  };
  const answers = payload?.answers;
  if (answers && typeof answers === "object") {
    // 规范形态：answers.answers.<questionId> = [...]（answeredResult 包装层）
    collect(answers.answers);
    // 防御形态：answers 直接就是 <questionId> → [...] 的映射
    if (!answers.answers) collect(answers);
  } else {
    collect(payload);
  }
  return out.filter((value) => value.trim());
}

function askUserAnswerValues(toolResultMessage) {
  // ① 结构化 details（最可靠；toolResult 消息经 noteToolEvent 透传 result.details）
  const fromDetails = askUserAnswerValuesFromPayload(toolResultMessage?.details);
  if (fromDetails.length) return fromDetails;
  // ② 文本尾部 JSON payload 兜底（answeredResult 以 JSON.stringify 附加，块间空行分隔）
  const blocks = String(messageText(toolResultMessage) || "").split("\n\n");
  for (let i = blocks.length - 1; i >= 0; i -= 1) {
    const candidate = blocks[i].trim();
    if (!candidate.startsWith("{")) continue;
    try {
      const parsed = JSON.parse(candidate);
      if (parsed && typeof parsed === "object" && parsed.status === "answered") {
        const values = askUserAnswerValuesFromPayload(parsed);
        if (values.length) return values;
      }
    } catch {
      // 尝试更早的块
    }
  }
  return [];
}

// [2026-10-11 桥修复四轮·按源码真相] ask_user 答案在生产 finalize 事件里的
// 真实载体（今晚 20:43 微信会话 transcript 实锤，seq 1697-1703）：
// ① 直连形态（旧假设，保留兼容）：role="toolResult", toolName="ask_user"；
// ② 嵌套工具活动形态：role="custom", customType="openclaw.nested-tool.v1",
//    details.toolName="ask_user"，答案在 details.result（content 文本 + details
//    payload）——ask_user 在生产走 tool_call（工具检索包装）执行，结果以
//    nested-tool 活动落会话历史，finalize 事件又经
//    projectNestedToolActivityForHooks 把它以同形态追加到 messages 末尾；
// ③ tool_call 包装形态：role="toolResult", toolName="tool_call"，content 文本
//    = {"tool":{"name":"ask_user",...},"result":{"content":[...],...}}；
// ④ 兜底：回复内嵌答案块 MORNING_V2_ANSWERS（lastAssistantMessage 必在事件
//    里，源码 builtin-openclaw-DEib7rq9.mjs L12854-12877 实锤）。工具载体
//    优先，内嵌块只在工具载体全空时兜底。

// result 形态（{content, details}）→ 答案值列表：结构化 details 优先，
// content 文本块尾部 JSON payload 兜底（与 answeredResult 输出格式对齐）。
function askUserAnswerValuesFromResult(result) {
  const fromDetails = askUserAnswerValuesFromPayload(result?.details);
  if (fromDetails.length) return fromDetails;
  const texts = Array.isArray(result?.content)
    ? result.content.map((part) => String(part?.text ?? ""))
    : typeof result?.content === "string"
      ? [result.content]
      : [];
  const values = [];
  for (const text of texts) {
    const blocks = String(text || "").split("\n\n");
    for (let i = blocks.length - 1; i >= 0; i -= 1) {
      const candidate = blocks[i].trim();
      if (!candidate.startsWith("{")) continue;
      try {
        const parsed = JSON.parse(candidate);
        if (parsed && typeof parsed === "object" && parsed.status === "answered") {
          const fromText = askUserAnswerValuesFromPayload(parsed);
          if (fromText.length) {
            values.push(...fromText);
            break;
          }
        }
      } catch {
        // 尝试更早的块
      }
    }
  }
  return values.filter((value) => value.trim());
}

// 载体③：tool_call 包装的 toolResult——content 文本整体是 JSON，
// {"tool":{"name":"ask_user"},"result":{...}}。
function askUserAnswersFromToolCallWrapper(toolResultMessage) {
  const texts = Array.isArray(toolResultMessage?.content)
    ? toolResultMessage.content.map((part) => String(part?.text ?? ""))
    : typeof toolResultMessage?.content === "string"
      ? [toolResultMessage.content]
      : [];
  const values = [];
  for (const text of texts) {
    const candidate = String(text || "").trim();
    if (!candidate.startsWith("{") || !candidate.includes('"ask_user"')) continue;
    try {
      const parsed = JSON.parse(candidate);
      if (parsed && typeof parsed === "object" && String(parsed?.tool?.name || "") === "ask_user") {
        values.push(...askUserAnswerValuesFromResult(parsed.result));
      }
    } catch {
      // 非 ask_user 包装或其他工具的大 JSON，跳过
    }
  }
  return values.filter((value) => value.trim());
}

// 载体④：回复内嵌答案块 <!-- MORNING_V2_ANSWERS {answers JSON} -->。
function embeddedAnswerValues(assistantText) {
  const match = /<!--\s*MORNING_V2_ANSWERS\b([\s\S]*?)(?:-->|$)/.exec(String(assistantText || ""));
  if (!match) return [];
  try {
    return askUserAnswerValuesFromPayload(JSON.parse(match[1].trim()));
  } catch {
    return [];
  }
}

// 本轮 ask_user 答案：只认「本轮用户消息之后」的工具结果——面板答案只在出题
// 那一轮回到模型；更早轮的答案不授权本轮 evidence（防陈旧语料混入）。
// 用户消息定位与 recoverOriginalUserPrompt 同规则（跳过 revision wrapper）。
function extractAskUserAnswersForTurn(event) {
  const messages = Array.isArray(event?.messages) ? event.messages : [];
  let userIndex = -1;
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const message = messages[i];
    if (!message || message.role !== "user") continue;
    const text = messageText(message).trim();
    if (!text || RETRY_PROMPT_RE.test(text)) continue;
    userIndex = i;
    break;
  }
  const start = userIndex >= 0 ? userIndex + 1 : 0;
  const values = [];
  const seen = new Set();
  const push = (list) => {
    for (const value of list) {
      const trimmed = String(value ?? "").trim();
      if (!trimmed || seen.has(trimmed)) continue;
      seen.add(trimmed);
      values.push(trimmed);
    }
  };
  for (let i = start; i < messages.length; i += 1) {
    const message = messages[i];
    if (!message) continue;
    if (message.role === "toolResult") {
      if (message.isError === true) continue;
      const name = String(message.toolName || message.name || "");
      // 载体①：直连 ask_user
      if (name === "ask_user") {
        push(askUserAnswerValues(message));
        continue;
      }
      // 载体③：tool_call 包装（toolName 是包装名，ask_user 嵌在 content JSON 里）
      push(askUserAnswersFromToolCallWrapper(message));
      continue;
    }
    // 载体②：嵌套工具活动（含 finalize 事件尾部追加的投影副本）
    if (
      message.role === "custom" &&
      String(message.customType || "") === "openclaw.nested-tool.v1" &&
      String(message.details?.toolName || "") === "ask_user"
    ) {
      if (message.details?.isError === true) continue;
      push(askUserAnswerValuesFromResult(message.details?.result));
    }
  }
  // 载体④兜底：工具载体全空时才信内嵌块（模型自报，可信度低于工具结果）。
  if (!values.length) {
    push(embeddedAnswerValues(event?.lastAssistantMessage));
  }
  return values.join("\n");
}


// 捕获本轮用户消息作为 evidence 校验基线。
// 2026-08-20 实测修复：before_prompt_build 阶段 event.messages 里最后一条
// user 消息是"上一条"（当前消息还没进历史），旧逻辑 recoverOriginalUserPrompt
// 总拿到上一条 → evidence 校验必失败、首次回复必被打回。
// 现在正常轮直接用 event.prompt（就是本轮用户消息）；只有重试轮
// （prompt 被 revision wrapper 替换）才回退到从会话历史恢复。
function captureUserPrompt(event) {
  const prompt = String(event?.prompt || "").trim();
  if (RETRY_PROMPT_RE.test(prompt)) {
    return recoverOriginalUserPrompt(event);
  }
  return prompt || recoverOriginalUserPrompt(event);
}


export function stripMachineContract(content) {
  return String(content ?? "").replace(CONTRACT_RE, "").replace(ANSWERS_RE, "").trim();
}


export function todayShanghai(now = new Date()) {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Shanghai",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).formatToParts(now);
  const get = (type) => parts.find((part) => part.type === type)?.value ?? "";
  return `${get("year")}-${get("month")}-${get("day")}`;
}


function turnCachePath(statePath, key) {
  const safe = String(key).replace(/[^a-zA-Z0-9_.-]/g, "_").slice(0, 120);
  return join(dirname(statePath), "turns", `${safe}.json`);
}


function persistTurn(statePath, key, captured, logger = console) {
  try {
    const p = turnCachePath(statePath, key);
    mkdirSync(dirname(p), { recursive: true });
    writeFileSync(p, `${JSON.stringify(captured)}\n`, "utf8");
  } catch (error) {
    (logger?.error || console.error)("[morning-main-agent-v2] Failed to persist turn cache:", error);
  }
}


function loadTurn(statePath, key) {
  try {
    const p = turnCachePath(statePath, key);
    if (!existsSync(p)) return null;
    const parsed = JSON.parse(readFileSync(p, "utf8"));
    return parsed && typeof parsed === "object" ? parsed : null;
  } catch {
    return null;
  }
}


function clearTurn(statePath, key) {
  try {
    const p = turnCachePath(statePath, key);
    if (existsSync(p)) rmSync(p, { force: true });
  } catch {
    // 清理失败不致命
  }
}


function turnKey(event, ctx) {
  const run = String(event?.runId || ctx?.runId || "");
  const turn = String(event?.turnId || "");
  if (run && turn && run !== turn) return `${run}:${turn}`;
  if (run || turn) return run || turn;
  // Fallback chain must include the inbound prompt fingerprint so concurrent
  // writers on the same session (debug consoles sharing the WeChat session)
  // cannot overwrite each other's captured turn data.
  const prompt = String(event?.prompt || "");
  const session = String(
    ctx?.sessionId ||
      event?.sessionId ||
      ctx?.sessionKey ||
      event?.sessionKey ||
      "",
  );
  return `${session}:${prompt.slice(0, 64)}`;
}


function senderIdFor(event, ctx) {
  const metadata = event?.metadata || event?.context?.metadata || ctx?.metadata || {};
  const direct = String(
    ctx?.senderId ||
      ctx?.from ||
      event?.senderId ||
      event?.from ||
      event?.context?.from ||
      metadata.senderId ||
      metadata.sender_id ||
      metadata.from ||
      metadata.chatId ||
      metadata.chat_id ||
      "",
  );
  if (direct) return direct;
  const sessionKey = String(ctx?.sessionKey || event?.sessionKey || "");
  const parts = sessionKey.split(":");
  const lastPart = parts[parts.length - 1];
  if (lastPart && lastPart.includes("@")) return lastPart;
  return "";
}


function readJson(path) {
  return JSON.parse(readFileSync(path, "utf8"));
}


function stateMode(value) {
  if (
    value &&
    typeof value === "object" &&
    value.kind === "morning-v2-shadow" &&
    value.mode === "shadow"
  ) {
    return "shadow";
  }
  const pilot = value?.v2Pilot && typeof value.v2Pilot === "object" ? value.v2Pilot : {};
  if (
    value &&
    typeof value === "object" &&
    value.kind === "morning" &&
    (value.mode === "live" || value.replyOwner === "main_agent_v2" || pilot.mode === "live")
  ) {
    return "live";
  }
  return null;
}


function isActiveMorningV2State(value) {
  return Boolean(value && stateMode(value) && ACTIVE_STATUSES.has(value.status));
}

// [2026-11-29 初始化] 初始化问卷口令（飞书卡片 command 按钮回传的就是这些字面量）。
// "确认生成" 是受控写入口令，单独列出；其余以「初始化·」前缀开头。
const INIT_COMMANDS = [
  "初始化·开始采访",
  "初始化·再聊聊",
  "初始化·确认目标",
  "初始化·选模式①",
  "初始化·选模式②",
  "初始化·选模式③",
  "初始化·选模式④",
  "初始化·早晚双时段",
  "初始化·仅早间",
  "初始化·返回",
  "初始化·重新开始",
  "初始化·暂不",
  "确认生成",
];
// 触发/重新进入初始化的自然语入口（配合 startsWith 判定，避免误伤普通对话）
const INIT_TRIGGER_RES = [
  /^(?:初始化|重新校准目标|目标初始化)[。！!，,\s]*$/,
  /^\/morning-init[。！!\s]*$/i,
];

function isInitCommand(text) {
  const t = String(text || "").trim();
  return INIT_COMMANDS.includes(t);
}

function isInitTrigger(text) {
  const t = String(text || "").trim();
  return INIT_TRIGGER_RES.some((re) => re.test(t));
}

// 采访轮：模型在回复末尾嵌的候选目标块（用户看不到）
const INIT_CANDIDATES_RE = /<!--\s*POLARIS_INIT_CANDIDATES\s*(\{.*?\})\s*-->/s;
const MAX_INTERVIEW_TURNS = 6;

export function parseInitCandidates(text) {
  const m = String(text ?? "").match(INIT_CANDIDATES_RE);
  if (!m) return null;
  try {
    const data = JSON.parse(m[1]);
    const goals = (Array.isArray(data.goals) ? data.goals : [])
      .map((g) => String(g ?? "").trim())
      .filter(Boolean);
    if (!goals.length || goals.length > 3) return null;
    const actions = (Array.isArray(data.actions) ? data.actions : [])
      .map((a) => String(a ?? "").trim())
      .filter(Boolean);
    return { goals: goals.slice(0, 2), actions: actions.slice(0, 3), identity: String(data.identity ?? "").trim() };
  } catch {
    return null;
  }
}

export function stripInitCandidates(text) {
  return String(text ?? "").replace(INIT_CANDIDATES_RE, "").trim();
}

// 初始化状态文件与三件事状态同目录（stateRoot 根），与 normalizer.INIT_STATE_SUFFIX 一致
function resolveInitStatePathFor(options, event, ctx) {
  if (typeof options.initStatePath === "string") {
    return resolve(options.initStatePath);
  }
  const mode = options.mode || "shadow";
  const root = resolve(
    options.stateRoot ||
      join(ctx?.workspaceDir || process.cwd(), "state", mode === "live" ? "morning" : "morning-v2-shadow"),
  );
  return join(root, "polaris-init.json");
}

function readInitSession(path) {
  if (!path || !existsSync(path)) return null;
  try {
    const value = JSON.parse(readFileSync(path, "utf-8"));
    return value && typeof value === "object" && value.startedAt ? value : null;
  } catch {
    return null;
  }
}

function writeInitSession(path, state) {
  try {
    state.updatedAt = new Date().toISOString();
    writeFileSync(path, JSON.stringify(state, null, 2) + "\n", "utf-8");
    return true;
  } catch {
    return false;
  }
}

function step1Number(session) {
  return Number(session?.step || 1);
}

// 与 normalizer.INIT_INTERVIEW_SYSTEM_PROMPT 同文（钩子侧需要本地持有，注入用）
const INIT_INTERVIEW_SYSTEM_PROMPT_JS = `你是 Polaris-coach 的目标教练，正在为**这一个具体的人**做首次初始化采访。
你对他没有任何预设——他是谁、做什么、在乎什么，只能从他的回答里得知。不要套用任何别人的目标、职业或人设。

【三步采访弧线（每一轮的任务是确定的，但台词必须根据他的回答现场组织）】
- 第 1 轮 · 具象破冰：自然接住他，问具象画面——「如果 4 周后回头看，哪 1~2 件事彻底打通了，会让你觉得这一阶段过得特别踏实？（也可以直接说最近最卡你、最想拿下的那件事）」
- 第 2 轮 · 焦点收敛 + 每日动作：先用他的原词接一句共情。若他说的事太多太散，用焦点问题做减法——「如果只抓其中一环就能盘活全局，是哪一环？」；若目标已经清晰，追问落地动作——「每天第一段黄金时间，雷打不动做哪一个具体动作？」
- 第 3 轮 · 原词镜像确认：用他的原话复述 1~2 个目标 + 每日动作（严禁拔高成公文腔，例如他说的「催尾款」不得写成「优化回款闭环」），再用一句话折射他这一阶段想成为什么样的人，最后只问：「你看这把尺子准吗？」

【铁律】
1. 单问号铁律：每次回复最多 1 个问号（一次只问一个问题，问两个他必漏答一个）。
2. 每次回复 ≤130 字。不用标题、列表符号、感叹号。
3. 去客服腔：禁用「太棒了」「非常理解」「很有意义」「感谢分享」「加油」等套话，不夸奖、不奉承。语气像好酒店前台或靠谱的朋友：平实、好奇、有分寸。
4. 原词神圣：复述只用他的措辞，不美化、不升级、不概括成大词。
5. 打岔处理：他中途问别的事或聊偏了，先用一两句认真答清楚，再一句话拉回刚才聊到一半的目标；绝不提「初始化流程」「状态机」「步骤」这些词。
6. 实验心态：明确让他知道这把尺子是「未来两周的实验尺子」，随时可调，不是军令状。
7. 绝对禁止：调用任何工具、读写文件、提供预设选项、替他编造目标、声称已保存任何东西。

【进度】目标是在 3 轮内完成弧线。第 3 轮结束后如果他确认「准」，就不要再输出问题。
从第 2 轮起，一旦你能归纳出目标与每日动作，在回复最末尾附单行机器块（用户不可见，程序用），格式严格如下（JSON 单行，字符串内部引用用中文引号）：
<!-- POLARIS_INIT_CANDIDATES {"goals": ["他原话的目标1"], "actions": ["每天雷打不动的具体动作"], "identity": "用他的话概括这一阶段想成为什么样的人"} -->
goals 最多 2 个、每个 ≤30 字；actions 至少 1 条、必须是「每天可执行的具体动作」；归纳不出来就不要附这个块。`;

function initSessionPrompt(session) {
  // 初始化会话中段：用户在自然语言回答目标/确认。提示 AI 继续教练对话；
  // 具体推进仍由口令触发（卡片按钮），AI 不得自行声称已保存。
  const step = Number(session.step || 1);
  const goals = Array.isArray(session.goals) ? session.goals.filter(Boolean) : [];
  const lines = [
    `【Polaris-coach 教练初始化会话中·第 ${Math.min(step, 4)}/4 步】`,
    goals.length ? `用户当前目标：${goals.join("；")}` : "用户还没给出明确目标。",
    "要求：你是目标教练，继续围绕当前步骤对齐与确认；语气正向；",
    "把用户的话归纳成 1~2 条简短目标复述并请求确认（确认后引导用户点按钮或回复对应口令推进）；",
    "不要写文件、不要声称已保存；回复末尾带一条 📊 流程｜ 状态条（初始化）。",
  ];
  return lines.join("\n");
}

// 初始化按钮卡（与 normalizer.build_init_card 同规范：command 按钮 <=4、标签 <=40）。
// 出站挂卡时按会话中的初始化步骤本地生成，不再为挂卡再起一次 normalizer 进程。
export function buildInitPresentation(step, state = null) {
  const btn = (label, command, style = "default") => ({
    label: String(label).slice(0, 40),
    style,
    action: { type: "command", command: String(command).slice(0, 120) },
  });
  const s = Number(step || 1);
  let buttons;
  if (s <= 1) {
    // 采访态：模型负责追问与提炼；卡片只给「确认 / 再聊 / 暂不」
    if (state?.goals?.length && !state.goalConfirmed) {
      buttons = [
        btn("✅ 就是这个目标，下一步", "初始化·确认目标", "primary"),
        btn("✏️ 不太对，继续聊", "初始化·再聊聊"),
        btn("⏭️ 先不初始化", "初始化·暂不"),
      ];
    } else {
      buttons = [
        btn("💬 开始聊我的目标", "初始化·开始采访", "primary"),
        btn("⏭️ 先不初始化", "初始化·暂不"),
      ];
    }
  } else if (s === 2) {
    buttons = [
      btn("🚀 双飞轮复利（推荐）", "初始化·选模式②", "primary"),
      btn("🐸 单点突破+缓冲", "初始化·选模式①"),
      btn("🪨 大岩石+杂事盒", "初始化·选模式③"),
      btn("✅ 极简三要事", "初始化·选模式④"),
    ];
  } else if (s === 3) {
    buttons = [
      btn("🌙 晚 21:30 预演 + ☀️ 早 08:00 唤醒（推荐）", "初始化·早晚双时段", "primary"),
      btn("☀️ 仅早 08:00", "初始化·仅早间"),
      btn("⬅️ 返回上一步", "初始化·返回"),
    ];
  } else {
    buttons = [
      btn("✅ 完成初始化，生成 GOALS.md", "确认生成", "primary"),
      btn("⬅️ 返回改目标", "初始化·返回"),
    ];
  }
  return { blocks: [{ type: "buttons", buttons }] };
}

export function runInitTurn(prompt, options = {}, ctx = {}) {
  // 初始化引擎直通：确定性状态机在 normalizer.py（唯一主机），这里只传话。
  const log = resolveLogger(undefined, options);
  const python = options.python || "python3";
  const normalizerPath = resolve(options.normalizerPath || DEFAULT_NORMALIZER);
  try {
    const result = spawnSync(
      python,
      [normalizerPath, "--action", "init", "--input", "-"],
      {
        input: JSON.stringify({
          mode: options.mode || "shadow",
          stateRoot: options.stateRoot || undefined,
          workspaceDir: ctx?.workspaceDir || process.cwd(),
          now: options.nowIso || new Date().toISOString(),
          prompt: String(prompt || "").trim(),
        }),
        encoding: "utf8",
        timeout: options.normalizerTimeoutMs || 10_000,
        env: { ...process.env, PYTHONDONTWRITEBYTECODE: "1" },
      },
    );
    if (result.status !== 0 || !result.stdout) {
      log.warn(
        `[morning-main-agent-v2] init turn failed: status=${result.status} stderr=${(result.stderr || "").slice(0, 200)}`,
      );
      return null;
    }
    return JSON.parse(result.stdout);
  } catch (error) {
    log.warn(`[morning-main-agent-v2] init turn error: ${error.message}`);
    return null;
  }
}


// [2026-10-12 桥修复七轮] 零点翻页盲区：跨零点后今天文件不存在或不激活时，
// 昨晚还激活的账本（draft_ready / awaiting_final_confirmation 等）会瞬间
// 隐形——注入不发生、捕获不存在、finalize 在 !captured 前静默丢契约
// （00:44-52 实况三份调试流零痕迹）。回看兜底：扫 stateRoot 下
// YYYY-MM-DD-<suffix>.json，取日期最近的一份激活账；窗口 48 小时
// （日期位=今天+昨天，最老也超不过 48h），避免翻到老账。激活判定走
// loadActiveState 同一出口；显式 statePath / statePathResolver 注入不走
// 回看（显式指定即权威）。
function lookbackActiveStatePath(root, suffix, today) {
  let entries = [];
  try {
    entries = readdirSync(root);
  } catch {
    return null;
  }
  const dateRe = new RegExp(`^(\\d{4}-\\d{2}-\\d{2})-${suffix}\\.json$`);
  // 上海无夏令时，锚定今天 00:00 减 24h 即昨天日期位。
  const yesterday = todayShanghai(new Date(new Date(`${today}T00:00:00+08:00`).getTime() - 24 * 3600_000));
  const dates = new Set();
  for (const name of entries) {
    const match = dateRe.exec(name);
    if (match) dates.add(match[1]);
  }
  const candidates = [...dates]
    .filter((date) => date <= today && date >= yesterday)
    .sort()
    .reverse();
  for (const date of candidates) {
    const candidatePath = join(root, `${date}-${suffix}.json`);
    if (loadActiveState(candidatePath)) return candidatePath;
  }
  return null;
}

function statePathFor(options, event, ctx) {
  if (typeof options.statePathResolver === "function") {
    return options.statePathResolver(event, ctx);
  }
  if (options.statePath) {
    return resolve(options.statePath);
  }
  const mode = options.mode || "shadow";
  const root = resolve(
    options.stateRoot ||
      join(ctx?.workspaceDir || process.cwd(), "state", mode === "live" ? "morning" : "morning-v2-shadow"),
  );
  const current = typeof options.now === "function" ? options.now() : new Date();
  const suffix = mode === "live" ? "morning" : "morning-v2-shadow";
  const today = todayShanghai(current);
  const todayPath = join(root, `${today}-${suffix}.json`);
  // [桥修复七轮] 今天激活则用今天；否则 48h 窗口内最近一份激活账；
  // 全无激活维持今天路径（下游按无状态原行为处理，不改变旧语义）。
  if (loadActiveState(todayPath)) return todayPath;
  return lookbackActiveStatePath(root, suffix, today) || todayPath;
}


function loadActiveState(path) {
  if (!path || !existsSync(path)) {
    return null;
  }
  try {
    const state = readJson(path);
    return isActiveMorningV2State(state) ? state : null;
  } catch {
    return null;
  }
}


export function buildPromptInjection(state, turnId, statePath) {
  const mode = stateMode(state) || "shadow";
  const compact = {
    // [2026-10-12 桥修复七轮] 注入自带 statePath：排障时一眼可见注入来自哪个
    // 状态文件（零点回看轮注入的是昨天的账，不看这个字段会误判成今天）。
    statePath: statePath || state.statePath || null,
    proposalId: state.proposalId,
    status: state.status,
    stateRevision: state.stateRevision,
    draftVersion: state.draftVersion,
    proposal: state.proposal,
    workingDraft: state.workingDraft,
    draftHash: state.draftHash,
    debounceUntil: state.debounceUntil,
    expiresAt: state.expiresAt,
  };
  const tid = turnId || "unknown";
  const modeLine =
    mode === "live"
      ? "当前是晨间 V2 实战模式：你负责和用户自然对话；不得输出 NO_REPLY；确认后只说交给安全写入器，不能提前声称已写入日记。"
      : "当前只运行影子状态，禁止声称已写入真实日记，禁止调用真实晨间写入器或投递器。";
  const title = mode === "live" ? "【晨间 Main Agent V2｜实战协议】" : "【晨间 Main Agent V2｜影子测试协议】";
  return [
    title,
    modeLine,
    mode === "live"
      ? "每条可见回复末尾必须带一条『📊 流程｜』状态条：融合进度与执行者，格式为 📊 流程｜✅生成〔⚙️morning_delivery.py〕→ ✅选择〔🤖Main Agent→⚙️hook-adapter.mjs→⚙️normalizer.py〕→ ✅收拢→ ⬜确认（等你）→ ⬜写入 → ⬜完成。每步在〔〕里标注背后实际发挥作用的脚本/钩子/AI，当前停靠步骤要能一眼看出走到哪了、谁在干活。"
      : "影子测试回复也可以说明进度，但不得声称真实写入。",
    mode === "live"
      ? "📊 流程示例（三件齐）：📊 流程｜✅生成〔⚙️morning_delivery.py〕→ ✅选择〔🤖Main Agent→⚙️hook-adapter.mjs→⚙️normalizer.py〕→ ✅收拢〔⚙️hook-adapter.mjs计时→⚙️normalizer.py冻结〕→ ⬜确认（等你）→ ⬜写入 → ⬜完成"
      : "影子流程示例：📊 流程｜✅生成 → ☑️影子选择 → ⬜影子收拢 → ⬜影子确认",
    ...(mode === "live"
      ? [
          "📊 流程示例（确认后写入前）：📊 流程｜✅生成 → ✅选择 → ✅收拢 → ✅确认〔🤖Main Agent→⚙️hook-adapter.mjs→⚙️normalizer.py〕→ ⏳写入〔⚙️morning_pending_processor.py〕→ ⬜完成",
          "📊 流程示例（收拢通知，由钩子自动生成）：📊 流程｜✅生成 → ✅选择 → ✅收拢〔⚙️hook-adapter.mjs计时→⚙️normalizer.py冻结〕→ ⬜确认（等你）→ ⬜写入 → ⬜完成",
          "finalize 轮 AI 只回复一句话 + 📊 流程条，不重复三件事：✅ 已确认定稿，正在写入日记，完成后发你文件。",
        ]
      : ["影子流程示例：📊 流程｜✅生成 → ☑️影子选择 → ⬜影子收拢 → ⬜影子确认"]),
    "最终回复末尾必须附加且只能附加一个机器契约；发送前系统会剥离，用户看不到：",
    "<!-- MORNING_V2_CONTRACT",
    `{"schemaVersion":1,"proposalId":"${compact.proposalId || "..."}","baseRevision":${compact.stateRevision || 1},"turnId":"${tid}","intent":"update","replyKind":"draft_update","operations":[{"slot":"frog","action":"select","choice":"A","evidence":"用户原话"}]}`,
    "-->",
    "若本轮你调用了 ask_user 并拿到了面板答案：在契约注释之前另起一行附机器答案块（同样会被系统剥离，用户看不到）：",
    "<!-- MORNING_V2_ANSWERS",
    `{"answers":{"<问题id>":["<用户答案原文>"]}}`,
    "-->",
    "答案块 JSON 必须是 ask_user 返回的 answers 对象原文（逐字照抄，不改写不翻译）；没调用 ask_user 或没拿到答案时不要加这一行。",
    `你的契约中 turnId 必须恰好等于 "${tid}"，proposalId 必须恰好等于 "${compact.proposalId || "..."}"，baseRevision 必须恰好等于 ${compact.stateRevision || 1}。`,
    "intent 和 replyKind 的允许组合（只能从以下选择，不可编造其他值）：",
    '- 用户选择了选项或修改了计划 → intent="update", replyKind="draft_update"（操作里带 slot 和 evidence）；草案还不完整时 replyKind 必须改为 "needs_input"',
    '- 用户问了问题、需要补充信息 → intent="clarify", replyKind="clarification"（契约必须带 clarificationQuestion 字段=你要问的问题原文，可见回复必须逐字包含这句话）',
    '- 用户说了与晨间计划无关的话 → intent="unrelated", replyKind="normal_chat"',
    '- 系统发出 MORNING_V2_SETTLE 事件后确认收拢 → intent="settle", replyKind="final_confirmation"',
    '- 用户明确说定稿口令（只认：确认定稿/定稿/按这个定稿/就这样定/可以定稿）→ intent="finalize", replyKind="safe_write_requested"（契约必须带 draftHash 字段，值=状态快照里的 draftHash；可见回复必须包含"安全写入器"或"morning_pending_processor.py"字样）',
    "每个 update 操作必须同时带：slot、action、evidence（用户原话）。action 只能取以下值：select（选选项，附 choice 字母）；replace（自定义内容，附 value 原文——字段名必须是 value，不是 task）；buffer（第三件留缓冲）；set（设置青蛙完成标准，附 expected）。缺 action 字段会被拒。确认必须绑定当前 draftHash；settle 只能回应系统 MORNING_V2_SETTLE 事件。",
    "evidence 铁律：必须是用户本轮原话的逐字片段（严格照抄，不加括号注释、不改写、不翻译、不总结）。写“1A”就填 \"1A\"；用户说“把P2跟P1交换一下”就原样照抄这九个字。加了任何注释（如“（原P2内容上移为青蛙）”）都会被拒。",
    "选项 A-D 全部是真实任务（名称为看板卡片名或日记原文）。用户想要选项之外的内容时，直接用 replace（value=用户原话内容，evidence=触发这次补充的原话）落槽；用户只说“我要自定义”但内容没给时，该槽位仍算缺失，replyKind 必须是 \"needs_input\"，先追问再落槽。",
    "多轮调整的表达方式：用户说“把P2跟P1交换一下”这类对调/改写指令，用多个 replace 操作分别写出对调后的两件事，每个 replace 的 evidence 都从用户原话中照抄（整句对调指令可作两个操作的共同 evidence）。",
    "第三件“不排”的表达：用户说“第三件不排/今天只排两件/不安排第三件”这类话 → 用 {\"slot\":\"p3\",\"action\":\"buffer\",\"evidence\":用户原话} 落定，之后草案即完整、回复说明第三件留缓冲，正常进入90秒收拢。",
    "重试修正轮：如果收到的指令以 “Before accepting the previous final answer” 开头，那是系统打回重写的包装说明；你的 operations 的 evidence 仍必须取自用户在本轮的原始消息（会话里最后一条真实用户消息），不能拿包装说明里的文字当 evidence。",
    "实战硬性要求（不符必被打回）：①每条可见回复末尾必须带『📊 流程｜』状态条，且运行机制相关步骤要在〔〕里标注脚本/钩子/AI 名；②📊 流程条中必须同时出现 Main Agent 和 normalizer.py 相关标注；③update 回复不要求复述三件事原文——原文由收拢通知（钩子自动生成）逐字呈现，回复说明90秒收拢即可；若自愿复述，发送前必须先与契约 value 逐字比对一致（自查 diff），不一致就不复述；④草案不完整的 update 回复必须指出至少一个缺失项（如『第三件』）；⑤finalize 轮可见回复只写一句话确认 + 📊 流程条，不重复三件事。",
    `当前晨间 V2 状态：${JSON.stringify(compact)}`,
  ].join("\n");
}


export function runNormalizer(request, options = {}, { action } = {}) {
  const python = options.python || "python3";
  const normalizerPath = resolve(options.normalizerPath || DEFAULT_NORMALIZER);
  const timeoutMs = options.normalizerTimeoutMs || 10_000;
  return new Promise((resolvePromise, rejectPromise) => {
    const child = spawn(python, [normalizerPath, "--input", "-", ...(action ? ["--action", action] : [])], {
      stdio: ["pipe", "pipe", "pipe"],
      env: { ...process.env, PYTHONDONTWRITEBYTECODE: "1" },
    });
    let stdout = "";
    let stderr = "";
    let settled = false;
    const timer = setTimeout(() => {
      if (settled) return;
      settled = true;
      child.kill("SIGKILL");
      rejectPromise(new Error(`normalizer timed out after ${timeoutMs}ms`));
    }, timeoutMs);
    child.stdout.setEncoding("utf8");
    child.stderr.setEncoding("utf8");
    child.stdout.on("data", (chunk) => {
      stdout += chunk;
    });
    child.stderr.on("data", (chunk) => {
      stderr += chunk;
    });
    child.on("error", (error) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      rejectPromise(error);
    });
    child.on("close", (code) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (code !== 0) {
        rejectPromise(new Error(`normalizer exited ${code}: ${stderr.trim()}`));
        return;
      }
      try {
        resolvePromise(JSON.parse(stdout));
      } catch (error) {
        rejectPromise(new Error(`normalizer returned invalid JSON: ${error.message}`));
      }
    });
    child.stdin.end(JSON.stringify(request));
  });
}


function pluginConfig(ctx, options, api, logger, backgroundChildren) {
  const apiCfg = api?.pluginConfig && typeof api.pluginConfig === "object" ? api.pluginConfig : {};
  const runtime = ctx?.pluginConfig && typeof ctx.pluginConfig === "object" ? ctx.pluginConfig : {};
  const merged = { ...options, ...apiCfg, ...runtime };
  if (!merged.logger && logger) merged.logger = logger;
  if (!merged.backgroundChildren && backgroundChildren) merged.backgroundChildren = backgroundChildren;
  return merged;
}


function appendAudit(options, entry) {
  const auditPath = resolve(
    options.auditPath ||
      join(
        options.stateRoot || dirname(entry.statePath) || process.cwd(),
        "morning-v2-shadow-agent-end.jsonl",
      ),
  );
  mkdirSync(dirname(auditPath), { recursive: true });
  appendFileSync(auditPath, `${JSON.stringify(entry)}\n`, "utf8");
}

// [2026-10-11 桥修复四轮·现场录像] finalize 事件入口把 messages 形态落盘
// stateRoot/diagnostics/morning-finalize-event.json（覆盖式，保留最新一次），仅当天有激活
// 晨间状态时写。录像只作排障对照，失败绝不影响决定。
function writeFinalizeEventRecording(event, ctx, options = {}, statePath = "") {
  const log = options?.logger || console;
  try {
    const messages = Array.isArray(event?.messages) ? event.messages : [];
    const record = {
      at: new Date().toISOString(),
      hook: "before_agent_finalize",
      sessionKey: String(ctx?.sessionKey || event?.sessionKey || ""),
      runId: String(event?.runId || ctx?.runId || ""),
      promptHead: String(event?.prompt || "").slice(0, 200),
      lastAssistantMessageHead: String(event?.lastAssistantMessage || "").slice(0, 200),
      messages: messages.map((message, index) => ({
        i: index,
        role: message?.role ?? null,
        ...(message?.customType ? { customType: message.customType } : {}),
        ...(message?.toolName ? { toolName: message.toolName } : {}),
        head: messageText(message).slice(0, 200),
        ...(message?.details ? { detailsHead: JSON.stringify(message.details).slice(0, 200) } : {}),
      })),
    };
    const payload = `${JSON.stringify(record, null, 2)}\n`;
    const primaryPath = resolveDiagnosticPath(
      options,
      statePath,
      "morning-finalize-event.json",
      "finalizeEventLogPath",
    );
    mkdirSync(dirname(primaryPath), { recursive: true });
    writeFileSync(primaryPath, payload, "utf8");
  } catch (error) {
    (log.error || console.error)(
      "[morning-main-agent-v2] finalize event recording failed:",
      error?.message || error,
    );
  }
}


// [2026-10-12 桥修复七轮] 静默丢弃留痕：finalize 回复里检出 MORNING_V2_CONTRACT
// 却无可接账/无 captured 时，此前直接 return 零痕迹（00:44-52 三份调试流
// 无记录，契约被吞后无从归因）。一行 logger.warn（含解析到的 statePath
// 与 turnKey）+ 一条 ack_decision 风格日志（outcome=skipped:no_captured_turn）。
// 只为排障留痕，绝不影响决定本身；写失败同样不影响。
function logDroppedContractTurn(options, event, ctx, key, statePath) {
  const log = options?.logger || console;
  try {
    (log.warn || console.warn)(
      `[morning-main-agent-v2] finalize dropped MORNING_V2_CONTRACT: no capturable turn (statePath=${statePath} turnKey=${key})`,
    );
  } catch {}
  try {
    const ackLogPath = resolveDiagnosticPath(
      options,
      statePath,
      "morning-evidence-debug.jsonl",
      "ackDecisionLogPath",
    );
    mkdirSync(dirname(ackLogPath), { recursive: true });
    appendFileSync(
      ackLogPath,
      `${JSON.stringify({
        at: new Date().toISOString(),
        kind: "ack_decision",
        sessionKey: String(ctx?.sessionKey || event?.sessionKey || ""),
        outcome: "skipped:no_captured_turn",
        turnKey: String(key || ""),
        statePath: String(statePath || ""),
      })}\n`,
      "utf8",
    );
  } catch {
    // 排障日志，失败不影响决定
  }
}

function spawnDetached(command, args, cwd, childrenSet) {
  const child = spawn(command, args, {
    cwd,
    detached: true,
    stdio: "ignore",
  });
  if (childrenSet && typeof childrenSet.add === "function") {
    childrenSet.add(child);
    const cleanup = () => childrenSet.delete(child);
    child.on("close", cleanup);
    child.on("error", cleanup);
  }
  child.unref();
  return child;
}


// 2026-08-24 抽取：90秒计时器与重启恢复共用的系统收拢动作。
// 重新读取最新状态取 proposalId/revision（旧版用闭包里的旧值，竞态下会过期）。
// 校验未通过时不再发送“已收拢”消息（旧毛病：settle 被拒照样通知用户，
// 提示语与真实状态不符）。
async function performSystemSettle(options, statePath, captured) {
  const preSettleState = loadActiveState(statePath);
  if (!preSettleState) return null;
  const proposalId = String(preSettleState.proposalId || "");
  const revision = Number(preSettleState.stateRevision || 0);
  if (!proposalId || !revision) return null;
  const preDraft = preSettleState.workingDraft || {};
  const draftLine = (slot, label) => {
    const v = preDraft[slot];
    // p3 缓冲模式 task 为空，必须显示“留缓冲”，否则 settle 校验必挂。
    if (slot === "p3" && typeof v === "object" && v?.mode === "buffer") {
      return `${label} 不安排（留缓冲）`;
    }
    const task = typeof v === "string" ? v : v?.task || "";
    return task ? `${label} ${task}` : "";
  };
  const settleVisible = [
    "⏰ 90秒到了，系统已收拢。",
    "",
    draftLine("frog", "🐸"),
    draftLine("p2", "🥈"),
    draftLine("p3", "🥉"),
    "",
    "请确认今天就按这版执行，没有问题请回复\"确认定稿\"。",
    "📊 流程｜✅生成〔⚙️morning_delivery.py〕→ ✅选择〔🤖Main Agent→⚙️hook-adapter.mjs→⚙️normalizer.py〕→ ✅收拢〔⚙️hook-adapter.mjs计时→⚙️normalizer.py冻结〕→ ⬜确认（等你）→ ⬜写入 → ⬜完成",
  ].filter(Boolean).join("\n");
  const turnId = `debounce-settle-${Date.now()}`;
  const settleRequest = {
    statePath,
    userPrompt: `MORNING_V2_SETTLE proposalId=${proposalId} revision=${revision}`,
    assistantText: settleVisible,
    senderId: "system-debounce",
    senderIsOwner: false,
    trigger: "system",
    runId: turnId,
    turnId,
    now: new Date().toISOString(),
    workspaceDir: captured?.workspaceDir,
    commit: true,
  };
  settleRequest.assistantText += `\n<!-- MORNING_V2_CONTRACT\n${JSON.stringify({
    schemaVersion: 1,
    proposalId,
    baseRevision: revision,
    turnId,
    intent: "settle",
    replyKind: "final_confirmation",
    operations: [],
  })}\n-->`;
  const settleResult = await runNormalizer(settleRequest, options);
  if (settleResult?.decision?.action !== "continue") {
    // settle 未通过（状态已变/草案不完整等）：不发通知，保持真实。
    return settleResult;
  }
  const sa = settleResult.stateAfter || {};
  const draft = sa.draftFinal || sa.workingDraft || {};
  const lines = [];
  if (draft.frog) lines.push(`🐸 ${typeof draft.frog === "string" ? draft.frog : draft.frog.task || ""}`);
  if (draft.p2) lines.push(`🥈 ${typeof draft.p2 === "string" ? draft.p2 : draft.p2.task || ""}`);
  if (draft.p3) {
    const v = draft.p3;
    const text = typeof v === "string" ? v : v?.mode === "buffer" ? "不排第三件，留缓冲" : v?.task || "";
    if (text) lines.push(`🥉 ${text}`);
  }
  const msg = [
    "⏰ 90秒到了，系统已收拢。",
    "",
    "请确认今天就按这版执行：",
    ...lines,
    "",
    '没有问题请回复"确认定稿"',
    "",
    "📊 流程｜✅生成〔⚙️morning_delivery.py〕→ ✅选择〔🤖Main Agent→⚙️hook-adapter.mjs→⚙️normalizer.py〕→ ✅收拢〔⚙️hook-adapter.mjs计时→⚙️normalizer.py冻结〕→ ⬜确认（等你）→ ⬜写入 → ⬜完成",
  ].join("\n");
  const cwd = captured?.workspaceDir || process.cwd();
  const scriptsDir = resolveFlowScriptsDir(options);
  spawnDetached("python3", [
    "-c",
    `import sys;sys.path.insert(0,${JSON.stringify(scriptsDir)});from morning_delivery import send_or_queue;from pathlib import Path;send_or_queue(Path(${JSON.stringify(statePath)}),${JSON.stringify(msg)},"晨间收拢通知")`,
  ], cwd, options?.backgroundChildren);
  return settleResult;
}


function scheduleLiveSettle(options, captured, result, ctx, settleTimers) {
  const log = options?.logger || console;
  if (options.settleScheduler === "off") return;
  const state = result.stateAfter || {};
  const normalized = result.normalized || {};
  if (normalized.intent !== "update" || normalized.status !== "draft_ready") return;
  if (!normalized.stateChanged) return;
  const proposalId = String(state.proposalId || "");
  const revision = Number(state.stateRevision || normalized.stateRevision || 0);
  if (!proposalId || !revision) return;
  const sessionKey = String(ctx?.sessionKey || captured.sessionKey || "");
  if (!sessionKey) return;

  const timerKey = `${proposalId}:${sessionKey}`;
  const existing = settleTimers.get(timerKey);
  if (existing) clearTimeout(existing);

  const scriptsDir = resolveFlowScriptsDir(options);
  // 2026-08-20：三件齐、90秒反悔窗口启动时，主动告知用户“我在等你，可反悔”。
  // 只发一次（落盘标记），防抖重置不重复轰炸；收拢后状态流转，次日新状态文件天然隔离。
  try {
    // 2026-08-24 修复①：改用旁路标记文件。旧版直接 writeFileSync 状态 JSON，
    // 非原子且不持锁，与 normalizer 的 flock 写入并发时会互相覆盖或损坏状态。
    const noticeMarker = `${captured.statePath}.debounce-notice`;
    if (!existsSync(noticeMarker)) {
      const notice = [
        "✅ 三件收到啦！90 秒内想改随时说，不改的话我会自动锁死这版。",
        "",
        "📊 流程｜✅生成 → ✅选择 → ✅收拢〔⏳90秒反悔窗口已开启〕→ ⬜确认 → ⬜写入 → ⬜完成",
      ].join("\n");
      // 先落标记再发送：宁可少发一次，不可重复轰炸（同缺件提醒策略）。
      writeFileSync(noticeMarker, `${new Date().toISOString()}\n`, "utf8");
      const cwd = captured.workspaceDir || process.cwd();
      spawnDetached("python3", [
        "-c",
        `import sys;sys.path.insert(0,${JSON.stringify(scriptsDir)});from morning_delivery import send_or_queue;from pathlib import Path;send_or_queue(Path(${JSON.stringify(captured.statePath)}),${JSON.stringify(notice)},"晨间反悔窗口提示")`,
      ], cwd, options?.backgroundChildren);
    }
  } catch (error) {
    (log.error || console.error)("[morning-main-agent-v2] Failed to send debounce notice:", error);
  }

  const timer = setTimeout(async () => {
    settleTimers.delete(timerKey);
    try {
      await performSystemSettle(options, captured.statePath, captured);
    } catch (error) {
      (log.error || console.error)("[morning-main-agent-v2] Debounce settle failed:", error);
    }
  }, 90_000);

  settleTimers.set(timerKey, timer);

  // [2026-11-02 计时器出进程修复] 网关插件宿主内的 setTimeout 到点不触发
  // （实锤：13:03:11 武装、13:04:41 到点无声，靠恢复路径 13:05:31 兜底），
  // 另 spawn 脱离进程的 python 计时器：睡到 debounceUntil 后直接调
  // normalizer 提交 settle 并发 ⏰ 通知（与 performSystemSettle 同构同管线）。
  // 双触发竞态由 normalizer 状态锁仲裁，落败方不发通知、不重复轰炸。
  spawnDetached(
    "python3",
    [join(scriptsDir, "morning_settle_timer.py"), captured.statePath],
    captured.workspaceDir || process.cwd(),
    options?.backgroundChildren,
  );
}


// 用户选了 C（或漏选）但一直没补内容：草案永远不完整，90 秒收拢也永远不会
// 武装。安静 3 分钟后主动提醒一次——告诉用户缺什么、怎么补、以及不想要第三件
// 时怎么说"不排"，让流程始终有出路。每轮用户发言都重置计时，每个提案只提醒
// 一次（remindedMissing 标记写进状态文件，Gateway 重启也不重复轰炸）。
function scheduleMissingSlotReminder(options, captured, result, ctx, timers, remindedSet) {
  const log = options?.logger || console;
  if (options.settleScheduler === "off") return;
  const reminderDelayMs = options.missingSlotReminderMs ?? 60_000;
  const state = result.stateAfter || {};
  const normalized = result.normalized || {};
  if (normalized.intent !== "update" || normalized.status !== "awaiting_user") return;
  if (!normalized.stateChanged) return;
  const missing = Array.isArray(normalized.missing) ? normalized.missing : [];
  if (!missing.length) return;
  const proposalId = String(state.proposalId || "");
  const sessionKey = String(ctx?.sessionKey || captured.sessionKey || "");
  if (!proposalId || !sessionKey) return;
  // 2026-08-24 修复②：标记改旁路文件，不再写状态 JSON（同修复①）。
  const reminderMarker = `${captured.statePath}.missing-reminder`;
  if (existsSync(reminderMarker) || state.missingSlotReminderSent || remindedSet.has(proposalId)) return;

  const timerKey = `missing:${proposalId}:${sessionKey}`;
  const existing = timers.get(timerKey);
  if (existing) clearTimeout(existing);

  const scriptsDir = resolveFlowScriptsDir(options);
  const timer = setTimeout(async () => {
    timers.delete(timerKey);
    try {
      // 用户可能在计时期间又说话了（哪怕没补齐）——只要还活跃就不打扰。
      const current = loadActiveState(captured.statePath);
      if (!current || current.proposalId !== proposalId) return;
      if (current.status !== "awaiting_user" || existsSync(reminderMarker)) return;
      const stillMissing = (normalized.missing || []).filter((slot) => {
        const v = current.workingDraft?.[slot];
        return !(typeof v === "string" ? v : v?.task);
      });
      if (!stillMissing.length) return;
      const msg = [
        "### 【晨间计划｜还差一步】",
        "",
        `第三件事还没定下来：${stillMissing.join("、")}。只有三件事都确定（或明确不排）才能收拢定稿。`,
        "",
        "接下来你可以任选其一：",
        "- 直接回复这件事想做什么（一句话就行），系统会记入并继续；",
        '- 今天不想排第三件，就回复"第三件不排"，流程会按两件事继续往下走。',
        "",
        "进度｜✅生成 → ✅选择 → ⏳第三件待补 → ⬜收拢90秒 → ⬜确认 → ⬜写入 → ⬜完成",
        "运行机制｜钩子内缺件提醒计时器：1分钟无新消息提醒一次；normalizer.py：补齐或声明不排后继续正常收拢流程。",
      ].join("\n");
      // 先落标记再发送：宁可少发一次提醒，不可重复轰炸。
      writeFileSync(reminderMarker, `${new Date().toISOString()}\n`, "utf8");
      remindedSet.add(proposalId);
      const cwd = captured.workspaceDir || process.cwd();
      spawnDetached("python3", [
        "-c",
        `import sys;sys.path.insert(0,${JSON.stringify(scriptsDir)});from morning_delivery import send_or_queue;from pathlib import Path;send_or_queue(Path(${JSON.stringify(captured.statePath)}),${JSON.stringify(msg)},"晨间缺件提醒")`,
      ], cwd, options?.backgroundChildren);
    } catch (error) {
      (log.error || console.error)("[morning-main-agent-v2] Missing-slot reminder failed:", error);
    }
  }, reminderDelayMs);

  timers.set(timerKey, timer);
}


function invokeLiveSafeWriter(options, captured, result, ctx) {
  const normalized = result.normalized || {};
  if (!normalized.wouldInvokeSafeWriter || result.shadowOnly !== false) return;
  if (normalized.intent !== "finalize" || !normalized.stateChanged) return;
  const safeWriter = resolve(options.safeWriterPath || join(resolveFlowScriptsDir(options), "morning_pending_processor.py") || DEFAULT_SAFE_WRITER);
  const cwd = ctx?.workspaceDir || process.cwd();
  spawnDetached(options.python || "python3", [safeWriter, captured.statePath], cwd, options?.backgroundChildren);
}


function runLiveSideEffects(options, captured, result, ctx, settleTimers, reminderTimers, remindedSet) {
  const log = options?.logger || console;
  if (result.shadowOnly !== false) return;
  try {
    scheduleLiveSettle(options, captured, result, ctx, settleTimers);
  } catch (error) {
    (log.error || console.error)("[morning-main-agent-v2] Failed to schedule settle:", error);
  }
  try {
    scheduleMissingSlotReminder(options, captured, result, ctx, reminderTimers, remindedSet);
  } catch (error) {
    (log.error || console.error)("[morning-main-agent-v2] Failed to schedule missing-slot reminder:", error);
  }
  try {
    invokeLiveSafeWriter(options, captured, result, ctx);
  } catch (error) {
    (log.error || console.error)("[morning-main-agent-v2] Failed to invoke safe writer:", error);
  }
}


// ============================================================================
// [2026-10-11 桥修复·卡片二] 微信抄送 ack
// App 等非投递会话入账成功后，给微信补一条「已收到+三件清单+90秒可反悔」，
// 让只看微信的主人不会错过 App 侧操作。ackSender 抛错/缺配置只记日志，
// 绝不影响入账决定。
// [2026-10-11 桥修复六轮] 发送机制从 gateway_send.mjs（node 直发、
// detached+stdio ignore 的 fire-and-forget，失败零痕迹）收口到
// morning_delivery.send_or_queue（与收拢/缺件/revise 同一投递管线：
// 失败自动入恢复队列、微信重放哨兵兜底、投递事件落 weixin-delivery-events）。
// 面板答案轮必发（resolveAckSender mustSend，不看 ackEnabled——live 配置
// 无该键，index.ts 默认 true 与 openclaw.plugin.json schema default:false
// 两处打架，23:18 三无实锤）；ackEnabled 只保留给非面板轮的卡片二抄送。
// 测试缝：options.ackSender 注入 / options.ackPython 指向 stub 观测派发。
// ============================================================================

// [2026-10-11 桥修复六轮] 回条收件人解析链：显式 ackTarget → 状态里的
// ownerSenderId → 配置 expectedSenderId（openclaw.json live 配置必有）。
// 23:18 现场状态文件 ownerSenderId 在场，此链为防御性兜底。
function resolveAckTarget(options, state) {
  return String(options.ackTarget || state?.ownerSenderId || options.expectedSenderId || "").trim();
}

function buildWechatAckMessage(state) {
  const draft = state?.workingDraft || {};
  const line = (slot, label) => {
    const v = draft[slot];
    if (slot === "p3" && v && typeof v === "object" && v.mode === "buffer") {
      return `${label} 不安排（留缓冲）`;
    }
    const task = typeof v === "string" ? v : v?.task || "";
    return task ? `${label} ${task}` : `${label} 待定`;
  };
  const lines = [
    "✅ 已收到你的晨间三件事（本轮已入账）：",
    line("frog", "🐸"),
    line("p2", "🥈"),
    line("p3", "🥉"),
  ];
  const status = String(state?.status || "");
  if (status === "draft_ready") {
    lines.push("⏳ 90秒内可反悔（手机/App 都可以改），之后自动收拢定稿。");
  } else if (status === "awaiting_user") {
    lines.push("还差的部分请继续补齐；定稿前都可以改。");
  } else if (status === "awaiting_final_confirmation") {
    lines.push("已收拢冻结，回复\"确认定稿\"即可写入。");
  } else if (status === "confirmed") {
    lines.push("✅ 已确认定稿，写入完成后你会收到日记文件。");
  }
  return lines.join("\n");
}

function defaultWechatAckSender(options, payload) {
  const log = options?.logger || console;
  const target = resolveAckTarget(options, payload.state);
  if (!target) {
    (log.warn || console.warn)("[morning-main-agent-v2] ack skipped: no ackTarget/ownerSenderId/expectedSenderId");
    return;
  }
  // [2026-10-11 桥修复六轮] 传输改走 send_or_queue（与收拢/缺件/revise 同一
  // 投递管线：失败自动入恢复队列、微信重放哨兵兜底、投递事件落盘）。旧路
  // gateway_send.mjs detached + stdio ignore 是 fire-and-forget：23:18 第一封
  // 三无（无发送记录/无队列/无日志）与 20:11 revise 提示同型病——三轮已把
  // revise 收口到 send_or_queue，六轮补齐 ack。收件人由 send_or_queue 从
  // 状态文件解析（ownerSenderId）。测试缝：options.ackPython 指向 stub
  // 观测派发参数（与 reviseNoticePython 同型）。
  const python = options.ackPython || options.python || "python3";
  const cwd = payload.workspaceDir || process.cwd();
  const scriptsDir = resolveFlowScriptsDir(options);
  (log.info || console.log)("[morning-main-agent-v2] ack dispatching via send_or_queue (first ledger notice)");
  spawnDetached(python, [
    "-c",
    `import sys;sys.path.insert(0,${JSON.stringify(scriptsDir)});from morning_delivery import send_or_queue;from pathlib import Path;send_or_queue(Path(${JSON.stringify(payload.statePath)}),${JSON.stringify(payload.message)},"晨间第一封回条")`,
  ], cwd, options?.backgroundChildren);
}

function resolveAckSender(options, mustSend = false) {
  if (typeof options.ackSender === "function") return options.ackSender;
  // [2026-10-11 桥修复三轮] 闭包绑定 options：旧式直接返回 defaultWechatAckSender
  // 时，调用方的单参 (payload) 会错位到 options 位 → TypeError 被上层 catch 吞掉
  // → 卡片二默认 ack 从未真正发出过（代码读实锤，同 AU4 踩中的同型病）。
  // [2026-10-11 桥修复六轮] mustSend（面板答案轮）不再受 ackEnabled 门控：
  // live 配置无 ackEnabled 键，index.ts 默认 true 与 openclaw.plugin.json
  // schema default:true 现已对齐。ackEnabled 只保留给非面板轮的卡片二抄送。
  if (options.ackEnabled || mustSend) return (payload) => defaultWechatAckSender(options, payload);
  return null;
}

async function sendWechatAckIfEligible(options, captured, result, panelAnswers = "") {
  const log = options?.logger || console;
  // [2026-10-11 桥修复六轮] 每次判定一行可见性：发/不发及原因落
  // stateRoot/diagnostics/morning-evidence-debug.jsonl（可用 options.ackDecisionLogPath 改道，
  // 测试用）。23:18 实锤：回条未发且「无发送记录、无队列、无日志」三无，
  // 事后无从归因——判定不可见本身就是病，先补眼睛。排障对照用，写失败
  // 绝不影响决定。
  const ackDecisionLog = (outcome, extra = {}) => {
    try {
      const normalizedInfo = result?.normalized || {};
      const ackLogPath = resolveDiagnosticPath(
        options,
        captured?.statePath,
        "morning-evidence-debug.jsonl",
        "ackDecisionLogPath",
      );
      mkdirSync(dirname(ackLogPath), { recursive: true });
      appendFileSync(
        ackLogPath,
        `${JSON.stringify({
          at: new Date().toISOString(),
          kind: "ack_decision",
          sessionKey: String(captured?.sessionKey || ""),
          action: result?.decision?.action || null,
          stateChanged: Boolean(normalizedInfo.stateChanged),
          hasPanelAnswers: Boolean(String(panelAnswers || "").trim()),
          answersHead: String(panelAnswers || "").trim().slice(0, 60) || null,
          outcome,
          ...extra,
        })}\n`,
        "utf8",
      );
    } catch {
      // 排障对照日志，失败不影响决定
    }
  };
  try {
    if (result?.decision?.action !== "continue") {
      ackDecisionLog("skipped:not_continue");
      return;
    }
    const normalized = result.normalized || {};
    if (!normalized.stateChanged) {
      ackDecisionLog("skipped:no_state_change");
      return;
    }
    const stateAfter = result.stateAfter || {};
    // [2026-10-11 桥修复五轮/六轮] 面板答案必发：panelAnswers 就是与
    // normalizer evidence 语料同口径的合并提取（四载体①②③ ∪ 内嵌答案块
    // ④——extractAskUserAnswersForTurn 的完整返回），非空即视为面板答案轮，
    // 第一封台账必发，与 originSessionKeys 成员资格无关（今晚演练实锤：
    // 用户在自己微信会话里面板答题，旧规则按「投递会话在微信」跳过 ack，
    // 台账记录缺失）。纯文字轮（合并语料空）维持原判定：非成员会话照发
    // （卡片二），成员（微信）会话不发（回复本身已在微信）。
    const hasPanelAnswers = Boolean(String(panelAnswers || "").trim());
    if (!hasPanelAnswers) {
      const originKeys = Array.isArray(stateAfter.originSessionKeys)
        ? stateAfter.originSessionKeys.map((k) => String(k).toLowerCase())
        : null;
      const isOriginSession =
        !originKeys ||
        originKeys.length === 0 ||
        originKeys.includes(String(captured.sessionKey || "").toLowerCase());
      if (isOriginSession) {
        ackDecisionLog("skipped:text_round_origin_session");
        return; // 纯文字轮：本会话就是投递会话（回复已在其中），无需抄送
      }
    }
    // [六轮] 面板答案轮必发：mustSend 让默认发送器无条件可用，
    // ackEnabled 只再管非面板轮的卡片二抄送。
    const ackSender = resolveAckSender(options, hasPanelAnswers);
    if (!ackSender) {
      ackDecisionLog("skipped:no_sender");
      return;
    }
    const usingDefaultSender = typeof options.ackSender !== "function";
    const target = resolveAckTarget(options, stateAfter);
    if (usingDefaultSender && !target) {
      ackDecisionLog("skipped:no_target");
      return;
    }
    await ackSender({
      statePath: captured.statePath,
      state: stateAfter,
      sessionKey: String(captured.sessionKey || ""),
      message: buildWechatAckMessage(stateAfter),
    });
    ackDecisionLog("dispatched", { target: target || null });
  } catch (error) {
    ackDecisionLog("error", { reason: String(error?.message || error).slice(0, 200) });
    (log.error || console.error)(
      "[morning-main-agent-v2] WeChat ack failed (accounting unaffected):",
      error?.message || error,
    );
  }
}

// [2026-10-11 桥修复二轮·缺口B] 不可回炉的 revise → 用户可见提示。
// 运行时只有在 event.hadDeterministicSideEffect=true 时才拒绝倒带（dist 源码：
// "requested revision after potential side effects; not rewinding"）——那正是
// 修正机会被静默丢弃的场景（演练轮弹过 ask_user 后打回，账未入、无任何痕迹）。
// 此时发一条人话提示。发送失败只记日志，不影响决定与任何状态。
// [2026-11-05 干等修复·博哥拍板] 可回炉 revise 也发提示：2026-11-05 晨间实战，
// evidence 被拒 → 运行时静默自动重试 → 博哥端零反馈，连问「？又断了」
// 「就让人干等」——「能重试就不打扰」旧设计被实战证伪。可回炉路径改为也发
// 一条简短提示（措辞区分：正在自动重写），同一轮多次打回只发第一条
// （rejectNotifiedSet 去重，agent_end 清理）。
// [2026-10-11 桥修复三轮·收口] 默认发送器改走 send_or_queue（与收拢/缺件提醒
// 同一投递管线：失败自动入恢复队列、微信重放哨兵兑底）。旧路 gateway_send.mjs
// detached + stdio ignore 是 fire-and-forget：20:11:52 实况 revise+副作用后
// 用户未收到提示且无任何痕迹可查。仅 live 轮发送；测试注入仍走 ackSender/
// reviseNoticeSender，默认管线可用 reviseNoticePython 指向 stub 观测。
function buildReviseNoticeMessage(result) {
  const reason = String(result?.decision?.reason || "").trim();
  const shortReason = reason.length > 80 ? `${reason.slice(0, 80)}…` : reason;
  return [
    "📩 你的晨间选择收到了，但这一轮记账被拦下了，我会人工补记。",
    `原因：${shortReason}`,
  ].join("\n");
}

// [2026-11-05 干等修复] 可回炉 revise 的提示措辞：与不可回炉区分——
// 这个场景运行时会自动倒带重试，用户只需知道「在重写、稍等」。
function buildRewindableReviseNoticeMessage(result) {
  const reason = String(result?.decision?.reason || "").trim();
  const shortReason = reason.length > 80 ? `${reason.slice(0, 80)}…` : reason;
  return [
    "⏸ 这一轮晨间记账没过校验，正在自动重写，稍等下一条回话。",
    `原因：${shortReason}`,
  ].join("\n");
}

function defaultReviseNoticeSender(options, payload) {
  const log = options?.logger || console;
  const python = options.reviseNoticePython || options.python || "python3";
  const cwd = payload.workspaceDir || process.cwd();
  const scriptsDir = resolveFlowScriptsDir(options);
  (log.info || console.log)(
    "[morning-main-agent-v2] revise notice dispatching via send_or_queue (unrewindable revise)",
  );
  spawnDetached(python, [
    "-c",
    `import sys;sys.path.insert(0,${JSON.stringify(scriptsDir)});from morning_delivery import send_or_queue;from pathlib import Path;send_or_queue(Path(${JSON.stringify(payload.statePath)}),${JSON.stringify(payload.message)},"晨间记账拦截提示")`,
  ], cwd, options?.backgroundChildren);
}

function resolveReviseNoticeSender(options) {
  // 闭包绑定 options：调用方统一以 (payload) 单参调用（AU4 实测旧式直接返
  // 函数会把 payload 错位到 options 位，TypeError 被吞=静默丢失，20:11 同型病）。
  if (typeof options.ackSender === "function") return (payload) => options.ackSender(payload);
  if (typeof options.reviseNoticeSender === "function") return (payload) => options.reviseNoticeSender(payload);
  return (payload) => defaultReviseNoticeSender(options, payload);
}

// dedupeKey=本轮 turns 键；rejectNotifiedSet=注册闭包内的已提示集合。
// 返回 true=本轮发出了提示；集合就地更新，调用方无需额外处理。
async function sendReviseNoticeIfUnrewindable(options, event, captured, result, dedupeKey, rejectNotifiedSet) {
  const log = options?.logger || console;
  try {
    if (result?.decision?.action !== "revise") return false;
    if (result.shadowOnly !== false) return false; // 只 live 轮发真提示
    const unrewindable = event?.hadDeterministicSideEffect === true;
    if (!unrewindable) {
      // 可回炉：同一轮多次打回只发第一条，防轰炸（agent_end 清集合）。
      if (!dedupeKey || !rejectNotifiedSet || rejectNotifiedSet.has(dedupeKey)) return false;
    }
    await resolveReviseNoticeSender(options)({
      statePath: captured.statePath,
      // revise 路径没有 stateAfter；读当前激活状态给提示链路提供上下文
      state: loadActiveState(captured.statePath),
      sessionKey: String(captured.sessionKey || ""),
      workspaceDir: captured.workspaceDir,
      message: unrewindable
        ? buildReviseNoticeMessage(result)
        : buildRewindableReviseNoticeMessage(result),
    });
    if (!unrewindable && dedupeKey && rejectNotifiedSet) rejectNotifiedSet.add(dedupeKey);
    return true;
  } catch (error) {
    (log.error || console.error)(
      "[morning-main-agent-v2] revise notice failed (decision/state unaffected):",
      error?.message || error,
    );
    return false;
  }
}


export function registerMorningV2ShadowHooks(api, defaults = {}) {
  const turns = new Map();
  const settleTimers = new Map();
  const reminderTimers = new Map();
  const remindedSet = new Set();
  const rejectNotifiedSet = new Set();
  const backgroundChildren = new Set();
  const logger = resolveLogger(api, defaults);

  const schedulerService = {
    id: "morning-main-agent-v2-scheduler",
    start() {
      logger.info("[morning-main-agent-v2] background scheduler service started");
    },
    stop() {
      for (const timer of settleTimers.values()) clearTimeout(timer);
      settleTimers.clear();
      for (const timer of reminderTimers.values()) clearTimeout(timer);
      reminderTimers.clear();
      for (const child of backgroundChildren) {
        try {
          child.kill("SIGTERM");
        } catch {}
      }
      backgroundChildren.clear();
      logger.info("[morning-main-agent-v2] background scheduler service stopped");
    },
  };
  if (typeof api?.registerService === "function") {
    api.registerService(schedulerService);
  }

  api.on(
    "before_prompt_build",
    async (event, ctx) => {
      const options = pluginConfig(ctx, defaults, api, logger, backgroundChildren);
      if (options.mode && !["shadow", "live"].includes(options.mode)) return;
      const sessionKey = String(ctx?.sessionKey || event?.sessionKey || "");
      if (sessionKey.includes("commitments") || sessionKey.includes(":cron:")) return;
      // 心跳巡检轮不注入晨间状态：2026-08-18 实测，注入会让主助手在 45 分钟
      // 心跳里"好心"重发晨间候选，成为用户从未批准的催办。首版只匹配心跳
      // 文案，漏了 trigger 形态的心跳轮（文案由 runner 拼装，钩子看到的
      // prompt 不含它）——改为认 trigger 字段，文案匹配仅作兜底。
      if (String(ctx?.trigger || "") === "heartbeat") return;
      // 飞书信封先剥掉：桥接/心跳识别、三件事证据、初始化口令都按用户原话判定
      const inboundPrompt = stripChannelEnvelope(event?.prompt);
      if (inboundPrompt.includes("[OpenClaw heartbeat poll]")) return;
      // [2026-10-11 桥修复] mirror 回放/超时系统通知不是用户意志：不注入、
      // 不捕获（必须早于恢复队列与注入白名单逻辑）。
      if (isBridgeSystemPrompt(inboundPrompt)) return;
      // [2026-11-29 初始化] 初始化直通优先于三件事状态：触发词开启问卷；
      // 口令推进问卷并把教练提示词注入本轮；非口令轮注入上一步的教练要求。
      const statePath = statePathFor(options, event, ctx);
      const promptIsInitCommand = isInitCommand(inboundPrompt);
      const promptIsInitTrigger = isInitTrigger(inboundPrompt);
      let initState = null;
      if (promptIsInitCommand || promptIsInitTrigger) {
        // [2026-11-30 安全] 初始化会改写目标档案，只接受主人：与三件事流程同口径
        // （配置的 expectedSenderId 或会话键里带主人 ID）。非主人会话不推进、不提示，
        // 避免任意会话（包括别的 agent 的测试会话）误改初始化状态。
        const initSenderId = String(senderIdFor(event, ctx) || "");
        const initExpected = String(options.expectedSenderId || "").toLowerCase();
        const initIsOwner = Boolean(
          initExpected &&
            (initSenderId.toLowerCase() === initExpected ||
              sessionKey.toLowerCase().includes(initExpected)),
        );
        if (initIsOwner) {
          const initResult = runInitTurn(inboundPrompt, options, ctx);
          if (initResult) {
            initState = initResult;
          } else if (promptIsInitCommand) {
            // 口令处理失败：明确告知，不落入三件事流程（避免把口令当选择证据）
            return {
              prependContext:
                "初始化引擎暂时不可用。请告知用户稍后重试（对机器人再说一次刚才的话），不要把这句口令当作三件事的选择或确认。",
            };
          }
        } else if (promptIsInitCommand) {
          // 非主人发了初始化口令：不让它被当成三件事证据
          return { prependContext: "这句是教练初始化口令，但当前会话不是主人会话，不处理。请直接告知用户：初始化只能在主人自己的会话里进行。" };
        }
      }
      if (initState && (promptIsInitTrigger || promptIsInitCommand)) {
        return { prependContext: initState.visibleText };
      }
      // 初始化会话中段（用户用自然语言回答目标）：读初始化状态注入教练上下文，
      // 读完即返回，不进三件事注入（两条流程互不抢话）。
      // 注意：必须用 let——下方过期回看路径会重新赋值（state = refreshed）。
      // 2026-11-30 实锤：写成 const 时 OpenClaw 构建器直接拒绝加载插件
      // （"This assignment will throw because state is a constant"），普通 node 只告警。
      let state = loadActiveState(statePath);
      if (!state) {
        // 初始化会话中段（用户用自然语言回答目标）：读初始化状态注入教练上下文；
        // 读不到初始化会话即退出（无三件事状态、无初始化 → 零打扰）。
        // 只对主人会话注入（与口令直通同口径），别人的普通聊天不套教练提示词。
        const initSenderId = String(senderIdFor(event, ctx) || "");
        const initExpected = String(options.expectedSenderId || "").toLowerCase();
        const initIsOwner = Boolean(
          initExpected &&
            (initSenderId.toLowerCase() === initExpected ||
              sessionKey.toLowerCase().includes(initExpected)),
        );
        if (initIsOwner) {
          const initStateFile = resolveInitStatePathFor(options, event, ctx);
          const initSession = readInitSession(initStateFile);
          if (initSession && !initSession.completed && !initSession.declined) {
            // 采访轮：模型只做「听、追问、归纳」。
            // ① systemPrompt 整体替换为教练提示词——压掉主 agent 自带的工作记忆与人设
            //   （2026-11-30 实锤：prependContext 压不住，它会去读项目清单、调 ask_user）
            // ② toolsAllow: [] 禁用全部工具——它只能说话，不能动手
            // ③ 轮次上限：超过 MAX_INTERVIEW_TURNS 仍无候选，提示先给个初稿
            if (initSession.awaitingInterview) {
              const turns = Number(initSession.interviewTurns || 0);
              const extra =
                turns >= MAX_INTERVIEW_TURNS
                  ? "\n\n（已经聊了几轮：这一轮请直接给出你归纳的 1~2 个目标，并附机器块。）"
                  : "";
              return {
                systemPrompt: INIT_INTERVIEW_SYSTEM_PROMPT_JS + extra,
                toolsAllow: [],
                prependContext: `【教练初始化采访·第 ${Math.min(step1Number(initSession), 4)}/4 步·第 ${turns + 1} 轮】用户刚说的话就是本轮消息。只追问与他回答直接相关的事。`,
              };
            }
            return { prependContext: initSessionPrompt(initSession) };
          }
        }
        return;
      }
      // [2026-10-10 注入范围修复 S2] 恢复队列接线移位：必须在白名单校验之前——
      // 非投递会话的入站消息也是恢复重放的触发时机；原位置在注入 return 前，
      // 加白名单后非投递会话提前 return 会让这段永远走不到。
      try {
        if (String(ctx?.trigger || "user") === "user" && statePath) {
          const st = JSON.parse(readFileSync(statePath, "utf-8"));
          const queue = Array.isArray(st?.outboundQueue) ? st.outboundQueue : [];
          if (queue.some((it) => it && it.status === "awaiting_wechat_recovery")) {
            spawnDetached(
              options.python || "python3",
              [join(resolveFlowScriptsDir(options), "morning_delivery.py"), statePath, "--recover-queue"],
              ctx?.workspaceDir || process.cwd(),
              backgroundChildren,
            );
          }
        }
      } catch {}
      // [S3] 过期即停：expiresAt 已过不再注入，不等 watchdog 收尾。时钟优先
      // 测试注入的 nowIso，避免假时钟在真实时间面前"永远没过期"。
      const expiresAtMs = Date.parse(String(state.expiresAt || ""));
      if (Number.isFinite(expiresAtMs)) {
        const nowMs = options.nowIso ? Date.parse(options.nowIso) : Date.now();
        if (Number.isFinite(nowMs) && nowMs > expiresAtMs) return;
      }
      // [S2] 注入白名单：只对提案实际投递到的会话注入协议。originSessionKeys
      // 由 morning_delivery.py 投递成功时写入（统一小写）；比较双侧规范化——
      // 同一微信会话在 cron 记录里全小写、运行时混合大小写（2026-10-10 实锤），
      // 严格比较会把发起会话自己挡在门外。字段缺失（存量状态/恢复期）放行
      // 并记审计日志，待新提案全部带上字段后自然收敛。
      const originKeys = Array.isArray(state.originSessionKeys)
        ? state.originSessionKeys.map((k) => String(k).toLowerCase())
        : null;
      // [2026-10-11 桥修复] 成员资格从「是否接账」降级为「是否注入」：非投递
      // 会话（App/webchat 等）只要当天存在激活晨间状态也参与接账——状态存在
      // 与活跃性已由 loadActiveState 把关、过期已由上面的 expiresAt 检查把关，
      // 这里不再因非成员提前 return；注入范围维持 S2 原样不动。
      let injectAllowed = true;
      if (originKeys && originKeys.length > 0) {
        injectAllowed = originKeys.includes(sessionKey.toLowerCase());
      } else {
        logger.warn(
          `[morning-main-agent-v2] inject allowed without originSessionKeys (proposal=${state.proposalId || "?"} session=${sessionKey})`,
        );
      }
      // 收拢兜底：内存防抖计时器在 Gateway 重启后丢失。旧版只注入提示让用户
      // "直接回复确认定稿"，但状态停在 draft_ready，finalize 必被拒——提示是
      // 死路（2026-08-24 修复⑦）。现在先以系统身份补跑 settle 把状态推进到
      // 待确认，提示才真正成立。
      let recoveryHint = "";
      // settle 系统事件本身不触发恢复——那是正常收拢流程，不是丢闹钟场景；
      // 时钟优先用测试注入的 nowIso，避免假时钟在真实时间面前“永远过期”。
      if (
        state.status === "draft_ready" &&
        state.debounceUntil &&
        !inboundPrompt.startsWith("MORNING_V2_SETTLE")
      ) {
        const deadline = new Date(state.debounceUntil).getTime();
        const nowMs = options.nowIso ? new Date(options.nowIso).getTime() : Date.now();
        if (Number.isFinite(deadline) && Number.isFinite(nowMs) && nowMs > deadline) {
          try {
            await performSystemSettle(options, statePath, ctx);
          } catch (error) {
            logger.error("[morning-main-agent-v2] Recovery settle failed:", error);
          }
          const refreshed = loadActiveState(statePath);
          if (refreshed && refreshed.status === "awaiting_final_confirmation") {
            state = refreshed;
            recoveryHint = "\n\n⚠️ 收拢计时器因重启丢失，系统已自动补齐收拢并冻结草案：直接回复\"确认定稿\"即可收尾，或继续调整三件事。";
          } else {
            recoveryHint = "\n\n⚠️ 收拢计时器因重启丢失，自动补齐收拢未成功；请稍后再发一条消息，系统会再次尝试补齐。";
          }
        }
      }
      const key = turnKey(event, ctx);
      if (!key) return;
      const senderId = senderIdFor(event, ctx);
      const expectedSenderId = String(options.expectedSenderId || "");
      const expectedLower = expectedSenderId.toLowerCase();
      // [2026-11-02 身份门误杀修复] 机主判定在全局插件锚（expectedSenderId，现为微信锚）
      // 之外，并入当天晨间状态自己的投递锚 ownerSenderId：senderId 命中或投递会话键内含
      // 该锚即验明正身。2026-11-02 11:44 实锤：机主从网页端在飞书投递会话里面板答题，
      // senderId 被网关归一成 gateway-owner，旧判定 senderIsOwner=false，require_owner
      // 把三件契约全拒（「该晨间变更没有通过主人身份校验」），收拢静默停摆。
      const stateOwnerLower = String(state?.ownerSenderId || "").toLowerCase();
      const senderIsOwner = Boolean(
        (expectedLower && (
          senderId.toLowerCase() === expectedLower ||
          sessionKey.toLowerCase().includes(expectedLower)
        )) ||
        (stateOwnerLower && (
          senderId.toLowerCase() === stateOwnerLower ||
          sessionKey.toLowerCase().includes(stateOwnerLower)
        )),
      );
      // [2026-11-02 重写轮顶包修复] 运行时打回重写会再触发一次 before_prompt_build，
      // event.prompt 是重写 wrapper，captureUserPrompt 走历史恢复——但 event.messages
      // 里本轮真实用户消息已被 wrapper 顶替，恢复只能拿到上一轮的消息。11:55 实锤：
      // 上一轮「再来一次」把 11:52 轮真 prompt 顶掉，finalize 对着错误原话做证据
      // 校验，正确契约连吃两次误拒。已有原始捕获时，重写轮一律保留原捕获。
      const priorCapture = turns.get(key);
      const isRewriteRound = RETRY_PROMPT_RE.test(String(event?.prompt || ""));
      if (!(priorCapture && isRewriteRound)) {
        turns.set(key, {
          statePath,
          // 优先取当前 prompt（before_prompt_build 的 event.prompt 就是本轮用户消息，
          // 不会像 event.messages 那样拿到上一条）；重试轮 prompt 被 wrapper 替换时
          // 才回退到从会话历史恢复。2026-08-20 实测：旧逻辑总拿到上一条用户消息，
          // 导致 evidence 校验必失败，首次回复必被打回。
          userPrompt: captureUserPrompt(event),
          senderId: senderId || expectedSenderId,
          senderIsOwner,
          trigger: String(ctx?.trigger || "user"),
          sessionKey,
          workspaceDir: String(ctx?.workspaceDir || process.cwd()),
          capturedAt: new Date().toISOString(),
        });
        // 状态落盘：把本轮捕获写入 state/morning/turns/，Gateway 重启后
        // before_agent_finalize 仍能从磁盘恢复（2026-08-20 加固）。
        persistTurn(statePath, key, turns.get(key), logger);
      }
      if (!injectAllowed) return;
      return { prependContext: buildPromptInjection(state, key, statePath) + recoveryHint };
    },
    { priority: 80 },
  );

  api.on(
    "before_agent_finalize",
    async (event, ctx) => {
      const options = pluginConfig(ctx, defaults, api, logger, backgroundChildren);
      if (options.mode && !["shadow", "live"].includes(options.mode)) return;
      // [2026-10-11 桥修复四轮·现场录像] 当天有激活晨间状态才写，落最新一次
      // finalize 事件结构，供下次实战一眼对照真实载体形态。
      const finalizeStatePath = statePathFor(options, event, ctx);
      if (loadActiveState(finalizeStatePath)) {
        writeFinalizeEventRecording(event, ctx, options, finalizeStatePath);
      }
      // [2026-10-11 桥修复] mirror 回放/超时系统通知轮：finalize 直接无决定
      // 返回——不捕获、不入账（事件 prompt 与会话历史用户消息都查）。
      if (
        isBridgeSystemPrompt(event?.prompt) ||
        isBridgeSystemPrompt(recoverOriginalUserPrompt(event))
      ) {
        return;
      }
      const key = turnKey(event, ctx);
      let captured = turns.get(key) || loadTurn(finalizeStatePath, key);
      if (!captured) {
        // 2026-08-25 修复：消息在上一轮飞行中到达时会被排队/合并，finalize
        // 事件的 turnKey 与 before_prompt_build 捕获的 key 对不上（实测
        // 11:30 确认轮 durationMs=1045、无 turn 缓存、decision=null，
        // finalize 被静默吞掉）。兑底：与 before_prompt_build 同样的门槛
        // （非心跳/非 cron/非 commitments）下，若晨间状态活跃，从会话历史
        // 恢复本轮真实用户消息，构造最小捕获对象，让校验照常进行。
        const fallbackSessionKey = String(ctx?.sessionKey || event?.sessionKey || "");
        if (
          !fallbackSessionKey.includes("commitments") &&
          !fallbackSessionKey.includes(":cron:") &&
          String(ctx?.trigger || "") !== "heartbeat" &&
          !String(event?.prompt || "").includes("[OpenClaw heartbeat poll]")
        ) {
          const recoveredPrompt = recoverOriginalUserPrompt(event);
          const fallbackStatePath = statePathFor(options, event, ctx);
          const activeState = loadActiveState(fallbackStatePath);
          // [2026-10-11 桥修复] 兜底接账放宽：与 before_prompt_build 同口径——
          // 当天存在激活晨间状态即放行；S2 成员资格不再拦截接账（只管注入），
          // 真实入账仍由 normalizer 的主人身份校验兜底。
          if (recoveredPrompt && activeState) {
            const senderId = senderIdFor(event, ctx);
            const expectedLower = String(options.expectedSenderId || "").toLowerCase();
            // [2026-11-02 身份门误杀修复] 与 before_prompt_build 捕获同口径：机主判定
            // 并入当天状态的投递锚 ownerSenderId（实锤见上方注释）。
            const stateOwnerLower = String(activeState?.ownerSenderId || "").toLowerCase();
            const senderIsOwner = Boolean(
              (expectedLower && (
                senderId.toLowerCase() === expectedLower ||
                fallbackSessionKey.toLowerCase().includes(expectedLower)
              )) ||
              (stateOwnerLower && (
                senderId.toLowerCase() === stateOwnerLower ||
                fallbackSessionKey.toLowerCase().includes(stateOwnerLower)
              )),
            );
            captured = {
              statePath: fallbackStatePath,
              userPrompt: recoveredPrompt,
              senderId: senderId || String(options.expectedSenderId || ""),
              senderIsOwner,
              trigger: String(ctx?.trigger || "user"),
              sessionKey: fallbackSessionKey,
              workspaceDir: String(ctx?.workspaceDir || process.cwd()),
              capturedAt: new Date().toISOString(),
              recoveredCapture: true,
            };
          }
        }
      }
      if (!captured) {
        // [2026-10-12 桥修复七轮] 静默丢弃留痕：回复检出契约却无可接账/无
        // captured（零点盲区形态），warn 一行 + 落一条 skipped:no_captured_turn。
        if (String(event?.lastAssistantMessage || "").includes("MORNING_V2_CONTRACT")) {
          logDroppedContractTurn(options, event, ctx, key, finalizeStatePath);
        }
        return;
      }
      // The finalized reply must be validated against the SAME turn's captured
      // prompt. Never fall back to another turn's data — a mismatch here means
      // session contamination (e.g. a debug console sharing this session).
      // [2026-10-11 桥修复三轮] 本轮 ask_user 面板答案并入 evidence 语料：
      // 走独立字段 userEvidenceCorpus 而非拼进 userPrompt——normalizer 的
      // 口令/系统事件精确匹配（finalize fullmatch、SETTLE_EVENT）仍用纯净
      // prompt，只有 evidence 比对用扩展语料，面板答案不会干扰口令判定。
      const askUserAnswersText = extractAskUserAnswersForTurn(event);
      const request = {
        statePath: captured.statePath,
        userPrompt: captured.userPrompt,
        ...(askUserAnswersText
          ? { userEvidenceCorpus: `${captured.userPrompt}\n${askUserAnswersText}` }
          : {}),
        assistantText: String(event.lastAssistantMessage || ""),
        senderId: captured.senderId,
        senderIsOwner: captured.senderIsOwner,
        // [2026-10-11 桥修复二轮·缺口C] normalizer 侧用 sessionKey 对
        // state.originSessionKeys 做归属校验（双侧小写）：定时任务轮
        // senderId 可能为空，投递会话本身应视同机主。
        sessionKey: captured.sessionKey,
        trigger: captured.trigger,
        runId: String(event.runId || ctx?.runId || key),
        turnId: String(event.turnId || event.runId || ctx?.runId || key),
        now: options.nowIso || new Date().toISOString(),
        workspaceDir: captured.workspaceDir,
        commit: true,
      };
      try {
        try {
          const reqLogPath = resolveDiagnosticPath(
            options,
            captured.statePath,
            "morning-request-debug.jsonl",
            "requestDebugLogPath",
          );
          mkdirSync(dirname(reqLogPath), { recursive: true });
          appendFileSync(reqLogPath, JSON.stringify({
            at: new Date().toISOString(),
            key,
            userPrompt: request.userPrompt,
            userPromptLen: request.userPrompt.length,
            evidenceCorpusLen: (request.userEvidenceCorpus || "").length,
          }) + "\n", "utf8");
        } catch {}
        const result = await runNormalizer(request, options);
        turns.set(key, { ...captured, normalizerResult: result });
        runLiveSideEffects(options, captured, result, ctx, settleTimers, reminderTimers, remindedSet);
        // [2026-10-11 桥修复·卡片二] 非投递会话入账成功 → 微信抄送 ack。
        // [2026-10-11 桥修复五轮] 面板答案轮必发（不看会话身份）；
        // [2026-10-11 桥修复六轮] panelAnswers 复用本轮 evidence 语料的同一
        // 合并提取（四载体∪内嵌答案块，非空即必发、绕过 ackEnabled 门控），
        // 默认管线走 send_or_queue，每次判定落一行 ack_decision 日志。
        await sendWechatAckIfEligible(options, captured, result, askUserAnswersText);
        // [2026-10-11 桥修复二轮·缺口B] 不可回炉的 revise → 用户可见提示，防静默丢失。
        await sendReviseNoticeIfUnrewindable(options, event, captured, result, key, rejectNotifiedSet);
        return result.decision;
      } catch (error) {
        const modeLabel = options.mode === "live" ? "实战" : "影子";
        return {
          action: "revise",
          reason: `晨间 V2 ${modeLabel}规范化脚本失败：${error.message}`,
          retry: {
            instruction: "晨间 V2 校验器暂时失败。请明确说明本轮没有写入日记，并停止任何晨间状态变更。",
            idempotencyKey: `morning-v2-normalizer-failure:${key}`,
            maxAttempts: 2,
          },
        };
      }
    },
    { priority: 100, timeoutMs: 12_000 },
  );

  api.on(
    "message_sending",
    async (event) => {
      if (typeof event.content !== "string") return;
      // 采访轮的候选块对用户不可见（状态已由 reply_payload_sending 存下）
      if (INIT_CANDIDATES_RE.test(event.content)) {
        const clean = stripInitCandidates(event.content);
        return clean ? { content: clean } : undefined;
      }
      const stripped = stripMachineContract(event.content);
      if (stripped === event.content.trim()) return;
      if (!stripped || stripped.includes("MORNING_V2_CONTRACT") || stripped.includes("MORNING_V2_ANSWERS")) {
        return {
          cancel: true,
          cancelReason: "morning_v2_machine_contract_not_safely_removed",
        };
      }
      return { content: stripped };
    },
    { priority: 100 },
  );

  // [2026-11-29 卡片接线 + 初始化] 出站回复挂飞书 MessagePresentation 卡片：
  // ① 三件事会话：按当前三件事状态出卡（选卡/确认卡）；
  // ② 初始化会话：按初始化步骤出按钮卡。
  // 卡片仅挂在本会话的文本回复上；非晨间/非初始化轮零打扰。
  if (typeof api.on === "function") {
    api.on(
      "reply_payload_sending",
      async (event, ctx) => {
        const options = pluginConfig(ctx, defaults, api, logger, backgroundChildren);
        if (options.mode && !["shadow", "live"].includes(options.mode)) return;
        const payload = event?.payload;
        if (!payload || typeof payload.text !== "string" || !payload.text.trim()) return;
        const sessionKey = String(event?.sessionKey || ctx?.sessionKey || "");
        if (sessionKey.includes("commitments") || sessionKey.includes(":cron:")) return;
        const statePath = statePathFor(options, event, ctx);
        const initStateFile = resolveInitStatePathFor(options, event, ctx);
        const initSession = readInitSession(initStateFile);
        const morningState = loadActiveState(statePath);
        // 初始化会话优先：初始化进行中（未完成、未拒绝）时挂初始化按钮卡
        const initStep = Number(initSession?.step || 1);
        // 采访轮（模型回复）出站：剥离候选块 → 存入初始化状态 → 挂「确认」卡。
        // 候选块是模型对用户原话的归纳；只有用户点「✅ 就是这个目标」才会进入下一步。
        if (
          initSession && !initSession.completed && !initSession.declined &&
          initSession.awaitingInterview && typeof payload.text === "string" &&
          INIT_CANDIDATES_RE.test(payload.text)
        ) {
          const candidates = parseInitCandidates(payload.text);
          const cleanText = stripInitCandidates(payload.text);
          if (!cleanText) return;
          if (candidates) {
            initSession.goals = candidates.goals;
            if (candidates.actions?.length) initSession.actions = candidates.actions;
            initSession.goalConfirmed = false;
            if (candidates.identity) initSession.identity = candidates.identity;
            writeInitSession(initStateFile, initSession);
          }
          const card = candidates ? buildInitPresentation(1, initSession) : null;
          return card
            ? { payload: { ...payload, text: cleanText, presentation: card } }
            : { payload: { ...payload, text: cleanText } };
        }
        // 已有卡片的直答轮不重复挂；其余初始化轮按当前步骤补挂按钮卡
        if (
          initSession && !initSession.completed && !initSession.declined &&
          !payload.presentation && payload.text.includes("教练初始化")
        ) {
          const initCard = buildInitPresentation(initStep, initSession);
          if (initCard) {
            return { payload: { ...payload, presentation: initCard } };
          }
        }
        if (!morningState) return;
        try {
          const request = {
            mode: options.mode || "shadow",
            statePath,
            workspaceDir: ctx?.workspaceDir || process.cwd(),
          };
          const result = await runNormalizer(request, options, { action: "feishu-card" });
          const presentation = result?.presentation;
          if (!result?.active || !presentation?.blocks?.length) return;
          return { payload: { ...payload, presentation } };
        } catch (error) {
          (logger.warn || console.warn)(`[morning-main-agent-v2] attach presentation failed: ${error?.message || error}`);
          return;
        }
      },
      { priority: 50 },
    );
  }

  // [2026-11-30 初始化直答] 触发词与按钮口令：钩子直接回复（文案 + 卡片），完全跳过模型。
  // 为什么：主 agent 自带大量工作记忆与技能，提示词压不住；初始化是确定性流程，不需要模型发挥。
  // 只有用户用「自然语言说目标」时才交给模型（走 before_prompt_build 的会话中段注入）。
  api.on(
    "before_agent_reply",
    async (event, ctx) => {
      const options = pluginConfig(ctx, defaults, api, logger, backgroundChildren);
      const sessionKey = String(ctx?.sessionKey || "");
      const body = stripChannelEnvelope(event?.cleanedBody);
      // 诊断留痕：只在识别为初始化触发/口令时记一行（不再每条消息都记）
      if (isInitCommand(body) || isInitTrigger(body)) {
        (logger.info || console.log)(
          `[morning-main-agent-v2] init direct-reply: step=trigger session=${sessionKey.slice(0, 60)} body=${JSON.stringify(body.slice(0, 20))}`,
        );
      }
      if (options.mode && !["shadow", "live"].includes(options.mode)) return;
      if (sessionKey.includes("commitments") || sessionKey.includes(":cron:")) return;
      if (String(ctx?.trigger || "user") !== "user") return;
      if (!isInitCommand(body) && !isInitTrigger(body)) return;
      // 主人校验：与三件事流程同口径
      const senderId = String(senderIdFor(event, ctx) || "");
      const expected = String(options.expectedSenderId || "").toLowerCase();
      const isOwner = Boolean(
        expected && (senderId.toLowerCase() === expected || sessionKey.toLowerCase().includes(expected)),
      );
      if (!isOwner) {
        if (isInitCommand(body)) {
          return {
            handled: true,
            reply: { text: "这句是教练初始化口令，但当前会话不是主人会话，不处理。初始化只能在主人自己的会话里进行。" },
          };
        }
        return;
      }
      const result = runInitTurn(body, options, ctx);
      if (!result?.directReply) {
        return {
          handled: true,
          reply: { text: "初始化引擎暂时不可用，请稍后再对我说一次「初始化」。" },
        };
      }
      const presentation = result.presentation && result.presentation.blocks?.length ? result.presentation : undefined;
      const reply = presentation ? { text: result.userText, presentation } : { text: result.userText };
      return { handled: true, reply };
    },
    { priority: 90 },
  );

  api.on("agent_end", async (event, ctx) => {
    const options = pluginConfig(ctx, defaults, api, logger, backgroundChildren);
    const key = turnKey(event, ctx);
    const captured = turns.get(key);
    if (!captured) return;
    appendAudit(options, {
      at: new Date().toISOString(),
      hook: "agent_end",
      runId: event.runId || ctx?.runId || null,
      sessionKey: ctx?.sessionKey || null,
      success: Boolean(event.success),
      durationMs: event.durationMs ?? null,
      statePath: captured.statePath,
      decision: captured.normalizerResult?.decision || null,
      shadowOnly: captured.normalizerResult?.shadowOnly !== false,
    });
    turns.delete(key);
    rejectNotifiedSet.delete(key);
    clearTurn(statePathFor(options, event, ctx), key);
  });

  return {
    turns,
    settleTimers,
    reminderTimers,
    backgroundChildren,
    service: schedulerService,
    stop: () => schedulerService.stop(),
  };
}
