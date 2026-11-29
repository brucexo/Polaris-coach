// DeepSeek Harness (@deepseek-ai/dsh / Cordis) Thin Adapter for Polaris-coach
// Delegates 100% of state lookup, prompt injection, and validation to normalizer.py.
import { commitToolCall, prepareTurn, processTurn, stripOutboundContract } from "../bridge-client.mjs";

export const name = "polaris-coach";

export function apply(ctx: any, config: Record<string, unknown> = {}) {
  let currentTurnStatePath = "";
  let currentUserPrompt = "";

  ctx.on("agent/before-prompt", async (event: any) => {
    currentUserPrompt = String(event?.prompt || "");
    const prepared = await prepareTurn(
      {
        ...config,
        prompt: currentUserPrompt,
        sessionKey: String(event?.sessionId || "dsh-session"),
        turnId: String(event?.turnId || "dsh-turn"),
      },
      config,
    );
    if (!prepared?.active || !prepared?.injectAllowed) return undefined;
    currentTurnStatePath = String(prepared.statePath || "");
    return { prependContext: prepared.prependContext };
  });

  ctx.on("agent/before-finalize", async (event: any) => {
    const assistantText = String(event?.lastAssistantMessage || event?.content || "");
    if (!currentTurnStatePath || !assistantText.includes("MORNING_V2_CONTRACT")) return undefined;
    const result = await processTurn(
      {
        ...config,
        statePath: currentTurnStatePath,
        userPrompt: currentUserPrompt || String(event?.prompt || ""),
        assistantText,
        senderIsOwner: true,
        turnId: String(event?.turnId || "dsh-turn"),
        runId: String(event?.runId || event?.turnId || "dsh-turn"),
        commit: true,
      },
      config,
    );
    return result?.decision;
  });

  ctx.on("message/sending", async (event: any) => {
    if (typeof event?.content !== "string") return undefined;
    const res = await stripOutboundContract(event.content, config);
    if (!res?.changed) return undefined;
    return res.cancel ? { cancel: true } : { content: res.content };
  });

  return {
    commitMorningContract: (params: Record<string, unknown>) =>
      commitToolCall({ ...config, ...params, contract: params }, config),
  };
}
