// The phone's shell command bar (CUT-317): sticky Ctrl/Alt, history and saved commands. Pure
// helpers, so they are unit-tested; the storage is the browser's own, so it is per device.

/** `armed` lasts for the next key; `locked` (a double tap) until tapped again. */
export type Mod = "off" | "armed" | "locked";

const DOUBLE_TAP_MS = 350;

export function tapMod(state: Mod, sinceLastTapMs: number): Mod {
  if (state === "off") return "armed";
  if (state === "armed" && sinceLastTapMs < DOUBLE_TAP_MS) return "locked";
  return "off";
}

/** After a key is sent, an armed modifier is spent and a locked one stays. */
export function spend(state: Mod): Mod {
  return state === "armed" ? "off" : state;
}

/** One typed character with the armed modifiers applied: Ctrl-letter is the control byte, Alt an
 * Escape prefix. Anything longer than one character (a paste, an escape sequence) passes through. */
export function withMods(data: string, ctrl: boolean, alt: boolean): string {
  if (data.length !== 1) return data;
  let out = data;
  if (ctrl) {
    const code = data.toUpperCase().charCodeAt(0);
    if (code >= 64 && code <= 95) out = String.fromCharCode(code - 64);
  }
  return alt ? "\x1b" + out : out;
}

const MAX_RECENT = 50;

export function pushRecent(list: string[], command: string): string[] {
  const text = command.trim();
  if (!text) return list;
  return [text, ...list.filter((c) => c !== text)].slice(0, MAX_RECENT);
}

export function toggleSaved(list: string[], command: string): string[] {
  return list.includes(command) ? list.filter((c) => c !== command) : [...list, command];
}

export const RECENT_KEY = "cuttlefish.shell.recent";
export const SAVED_KEY = "cuttlefish.shell.saved";

export function loadList(key: string): string[] {
  try {
    const parsed: unknown = JSON.parse(localStorage.getItem(key) ?? "[]");
    return Array.isArray(parsed) ? parsed.filter((c): c is string => typeof c === "string") : [];
  } catch {
    return [];
  }
}

export function saveList(key: string, list: string[]): void {
  try {
    localStorage.setItem(key, JSON.stringify(list));
  } catch {
    /* private mode or a full quota: the list lasts until the page closes */
  }
}
