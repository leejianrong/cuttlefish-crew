// Unit: the Agent session card's copy (agentsession.ts).

import { describe, expect, it } from "vitest";
import type { AgentSession, PastSession } from "./api";
import {
  TERMINAL_COMMAND_NOTE,
  backendLabel,
  isTerminalCommand,
  pastSessionText,
  explanation,
  lastActionText,
  stateText,
} from "./agentsession";

function session(over: Partial<AgentSession>): AgentSession {
  return {
    state: "running",
    tmux_session: "cf-p1",
    backend: "claude-code",
    session_id: "abc",
    last_action: null,
    at: null,
    ...over,
  };
}

describe("lastActionText", () => {
  it("says which of the three things happened", () => {
    expect(lastActionText(session({ last_action: "started" }))).toBe(
      "Started a new Claude Code session.",
    );
    expect(lastActionText(session({ last_action: "reattached" }))).toContain(
      "reattached",
    );
    expect(lastActionText(session({ last_action: "relaunched" }))).toContain(
      "resume command",
    );
  });

  it("says nothing before a session has ever come up", () => {
    expect(
      lastActionText(session({ state: "none", last_action: null })),
    ).toBeNull();
  });
});

describe("stateText and explanation", () => {
  it("names each state", () => {
    expect(stateText(session({ state: "running" }))).toBe("Running in tmux");
    expect(stateText(session({ state: "stopped" }))).toBe("Stopped");
    expect(stateText(session({ state: "none" }))).toBe("Not started");
  });

  it("tells a running session's user where permission questions go", () => {
    expect(explanation(session({ state: "running" }))).toContain(
      "not under Needs you",
    );
    expect(explanation(session({ state: "running", asks: "terminal" }))).toContain(
      "not under Needs you",
    );
    expect(explanation(session({ state: "running", asks: "needs-you" }))).toContain(
      "appear under Needs you",
    );
    const auto = explanation(session({ state: "running", asks: "auto" }));
    expect(auto).toContain("never asks");
    expect(auto).toContain("start it again");
    expect(explanation(session({ state: "stopped" }))).toContain(
      "where it left off",
    );
  });
});

describe("backendLabel", () => {
  it("uses the product names and falls back to the raw name", () => {
    expect(backendLabel("codex")).toBe("Codex");
    expect(backendLabel("other")).toBe("other");
    expect(backendLabel(null)).toBe("the agent");
  });
});

describe("a terminal command (CUT-233)", () => {
  const cmd = session({ backend: "terminal", asks: "none", session_id: null });

  it("says plainly there is no live status or Needs you for it", () => {
    expect(isTerminalCommand(cmd)).toBe(true);
    expect(isTerminalCommand(session({}))).toBe(false);
    expect(TERMINAL_COMMAND_NOTE).toContain("no live status");
    expect(TERMINAL_COMMAND_NOTE).toContain("no Needs you cards");
    expect(TERMINAL_COMMAND_NOTE).toContain("only in the Terminal tab");
    expect(explanation(cmd)).toBe(TERMINAL_COMMAND_NOTE);
    expect(explanation({ ...cmd, asks: undefined })).toBe(TERMINAL_COMMAND_NOTE);
  });

  it("never claims a resume it did not do", () => {
    expect(backendLabel("terminal")).toBe("Terminal command");
    const text = lastActionText({ ...cmd, last_action: "relaunched" });
    expect(text).toContain("from the start");
    expect(text).not.toContain("conversation carries on");
  });
});

describe("pastSessionText", () => {
  it("names the backend, when it started and the first part of the id", () => {
    const row: PastSession = {
      session_id: "11111111-1111-4111-8111-111111111111",
      backend: "claude-code",
      first_at: "2026-12-08T10:00:00Z",
      last_at: "2026-12-08T10:00:00Z",
      current: false,
      resumable: true,
    };
    const now = Date.parse("2026-12-08T13:00:00Z") / 1000;
    expect(pastSessionText(row, now)).toBe("Claude Code · started 3 h ago · 11111111");
  });
});
