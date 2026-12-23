// The terminal tab's plumbing (CUT-96): the websocket address, the first message that signs in, what
// the phone's key row sends, and what a closed connection means. Pure, so it is unit-tested.

/** `http://host:8420` becomes `ws://host:8420`, `https` becomes `wss`. */
export function terminalUrl(baseUrl: string, projectId: string): string {
  const base = baseUrl.replace(/\/+$/, "").replace(/^http/, "ws");
  return `${base}${terminalPath(projectId)}`;
}

/** Where the daemon serves a project's terminal, whichever way the socket gets there. */
export function terminalPath(projectId: string): string {
  return `/api/projects/${encodeURIComponent(projectId)}/terminal`;
}

/** Which terminal: the agent's own tmux session, or the person's shell in the project folder (CUT-170). */
export type TerminalKind = "agent" | "shell";

export const TERMINAL_KINDS: { id: TerminalKind; label: string }[] = [
  { id: "agent", label: "Agent" },
  { id: "shell", label: "Shell" },
];

/** The first message. A browser cannot set a header on a websocket and a token in the address would
 * reach logs, so the token goes in the opening frame, with which terminal is wanted. */
export function authMessage(
  token: string,
  cols: number,
  rows: number,
  kind: TerminalKind = "agent",
  ticket?: string,
): string {
  return JSON.stringify({ type: "auth", token, size: { cols, rows }, kind, ticket });
}

/** Any message from the page resets the daemon's idle clock; this one says nothing else. */
export function keepOpenMessage(): string {
  return JSON.stringify({ type: "keepalive" });
}

export function resizeMessage(cols: number, rows: number): string {
  return JSON.stringify({ type: "resize", cols, rows });
}

/** Keys a phone keyboard does not have, sent as the bytes a terminal expects. */
export const KEY_ROW: { label: string; aria: string; send: string }[] = [
  { label: "Esc", aria: "Escape", send: "\x1b" },
  { label: "Tab", aria: "Tab", send: "\t" },
  { label: "Ctrl-C", aria: "Control C, interrupt", send: "\x03" },
  { label: "↑", aria: "Up arrow", send: "\x1b[A" },
  { label: "↓", aria: "Down arrow", send: "\x1b[B" },
  { label: "←", aria: "Left arrow", send: "\x1b[D" },
  { label: "→", aria: "Right arrow", send: "\x1b[C" },
  { label: "Enter", aria: "Enter", send: "\r" },
];

export type CloseKind = "unauthorised" | "forbidden" | "no-session" | "lost" | "ended";

export interface CloseInfo {
  kind: CloseKind;
  text: string;
}

/** What a closed socket means, in words. 4401 and 4404 are the daemon's own codes. */
export function describeClose(code: number, reason: string, kind: TerminalKind = "agent"): CloseInfo {
  const what = kind === "shell" ? "The shell" : "The agent";
  if (code === 4401) {
    return {
      kind: "unauthorised",
      text: "The daemon did not accept this sign-in. Sign in again and the terminal reconnects.",
    };
  }
  if (code === 4403) {
    return {
      // Signed in, but not allowed: the owner can raise this device's tier, so it may try again.
      kind: "forbidden",
      text: reason || "This device is not allowed to use the terminal. Raise it under Devices on the PC.",
    };
  }
  if (code === 4404) {
    return {
      kind: "no-session",
      text: reason || "No agent session is running for this project.",
    };
  }
  if (code === 4408) {
    // The daemon closed a shell on its own: idle, or the hard session cap. The tmux shell lives on.
    const why = reason.endsWith("idle")
      ? "it sat idle with no typing"
      : reason.endsWith("killed")
        ? "the owner closed it from the PC, or removed this device"
        : "it reached the time limit for one session";
    return {
      kind: "ended",
      text: `The shell was closed because ${why}. It is still running in tmux; open the shell again to carry on.`,
    };
  }
  if (code === 1000 || code === 1005) {
    return {
      kind: "ended",
      text: `The terminal closed. ${what} is still running in tmux.`,
    };
  }
  return {
    kind: "lost",
    text: `The connection to the daemon was lost. ${what} is still running in tmux.`,
  };
}
