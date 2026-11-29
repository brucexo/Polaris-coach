// Pi (@earendil-works/pi-coding-agent) Thin Adapter for Polaris-coach
// Delegates 100% of state lookup, prompt injection, and validation to normalizer.py.
import { commitToolCall, prepareTurn, processTurn } from "../bridge-client.mjs";

export default function registerPiExtension(pi: any, options: Record<string, unknown> = {}) {
  let activeTurnStatePath = "";
  let activeUserPrompt = "";

  pi.on("before_agent_start", async (event: any, ctx: any) => {
    activeUserPrompt = String(event?.prompt || "");
    const prepared = await prepareTurn(
      {
        ...options,
        prompt: activeUserPrompt,
        sessionKey: String(ctx?.sessionId || "pi-session"),
        turnId: String(event?.turnId || "pi-turn"),
        trigger: event?.messageType === "custom" ? "system" : "user",
      },
      options,
    );
    if (!prepared?.active || !prepared?.injectAllowed) return undefined;
    activeTurnStatePath = String(prepared.statePath || "");
    return {
      prependContext: prepared.prependContext,
    };
  });

  pi.on("turn_end", async (event: any, ctx: any) => {
    const assistantText = String(event?.assistantMessage || event?.text || "");
    if (!activeTurnStatePath || !assistantText.includes("MORNING_V2_CONTRACT")) return undefined;
    return processTurn(
      {
        ...options,
        statePath: activeTurnStatePath,
        userPrompt: activeUserPrompt,
        assistantText,
        senderIsOwner: true,
        turnId: String(event?.turnId || "pi-turn"),
        runId: String(event?.turnId || "pi-turn"),
        commit: true,
      },
      options,
    );
  });

  if (typeof pi.registerTool === "function") {
    pi.registerTool({
      name: "polaris_morning_commit",
      description: "Submit morning 3-task draft operations to Polaris-coach normalizer.py",
      parameters: {
        type: "object",
        properties: {
          intent: { type: "string" },
          replyKind: { type: "string" },
          operations: { type: "array" },
          draftHash: { type: "string" },
          userPrompt: { type: "string" },
          visibleText: { type: "string" },
        },
        required: ["intent", "replyKind", "userPrompt"],
      },
      execute: async (_toolCallId: string, params: Record<string, unknown>) => {
        const res = await commitToolCall({ ...options, ...params, contract: params }, options);
        return { content: [{ type: "text", text: JSON.stringify(res) }] };
      },
    });
  }
}
