// Pure helpers for the Permissions and Team tabs: drafts, comparisons, role edits. Nothing
// here touches the network or the DOM, so each rule is testable on its own.

import { FleetApiError, refusal, type AccessLevel, type BuiltinRole, type RoleDefinition } from "./api";

/** Whether two lists hold the same items, ignoring order. */
export function sameSet(a: readonly string[], b: readonly string[]): boolean {
  return a.length === b.length && a.every((item) => b.includes(item));
}

/** The draft's own commands once the saved ones changed from outside the tab (an Always allow
 * answered on Needs you): the draft keeps what was typed and gains what is newly saved, so the
 * rule shows without a reload and the tab does not call it an unsaved edit. */
export function withNewlySaved(
  draft: readonly string[],
  before: readonly string[],
  now: readonly string[],
): string[] {
  const added = now.filter((line) => !before.includes(line) && !draft.includes(line));
  return added.length === 0 ? [...draft] : [...draft, ...added];
}

/** `enabled` with `name` switched on or off, kept in the catalogue's order. */
export function togglePreset(
  enabled: readonly string[],
  name: string,
  on: boolean,
  catalogue: readonly string[],
): string[] {
  const next = new Set(enabled);
  if (on) next.add(name);
  else next.delete(name);
  return catalogue.filter((entry) => next.has(entry));
}

/** The commands the operator declared on top of the presets, as one line each. */
export function allowToLines(allow: readonly (readonly string[])[]): string[] {
  return allow.map((command) => command.join(" "));
}

/** One typed command as an argv, or null if it is blank. */
export function parseCommand(text: string): string[] | null {
  const words = text.trim().split(/\s+/).filter(Boolean);
  return words.length > 0 ? words : null;
}

/** `lines` plus `line`, unless it is blank or already there. */
export function addCommand(lines: readonly string[], text: string): string[] {
  const words = parseCommand(text);
  if (!words) return [...lines];
  const line = words.join(" ");
  return lines.includes(line) ? [...lines] : [...lines, line];
}

export function removeCommand(lines: readonly string[], line: string): string[] {
  return lines.filter((entry) => entry !== line);
}

const ACCESS_NAMES: Record<string, string> = {
  "ask-first": "Ask first",
  standard: "Standard",
  auto: "Auto",
  "read-only": "Read-only",
};

/** A mode or access level as words: "ask-first" is "Ask first". */
export function modeLabel(mode: string): string {
  return ACCESS_NAMES[mode] ?? mode;
}

/** A role's access as words, falling back to the project's mode when it sets none. */
export function accessLabel(access: AccessLevel | null | undefined, projectMode: string): string {
  return access ? modeLabel(access) : `Project default (${modeLabel(projectMode)})`;
}

/** Said wherever an ACP agent is chosen (CUT-260): the broker cannot hide a tool's own login. */
export const ACP_LOGIN_NOTE =
  "An ACP agent keeps its own tool's login: whatever account that tool is signed in to on this " +
  "machine, the agent uses it, and cuttlefish cannot hide that. It runs the command in " +
  "CUTTLEFISH_ACP_AGENT on the machine running the daemon.";

/** The agent behind a name from the daemon: "claude-code" is "Claude Code". */
export function backendLabel(name: string): string {
  const names: Record<string, string> = { "claude-code": "Claude Code", codex: "Codex", acp: "ACP agent" };
  return names[name] ?? name;
}

export function builtinByName(
  builtins: readonly BuiltinRole[],
  name: string,
): BuiltinRole | undefined {
  return builtins.find((entry) => entry.name === name);
}

/** A built-in as a role to register: its prompt as the persona, read-only where it is. */
export function roleFromBuiltin(builtin: BuiltinRole): RoleDefinition {
  return {
    name: builtin.name,
    persona: builtin.prompt,
    backend: null,
    access: builtin.access === "read-only" ? "read-only" : null,
  };
}

/** True while a built-in role still carries its built-in prompt. */
export function isDefaultPrompt(role: RoleDefinition, builtins: readonly BuiltinRole[]): boolean {
  const builtin = builtinByName(builtins, role.name);
  return builtin !== undefined && role.persona === builtin.prompt;
}

/** Whether "Reset to default" does anything: a built-in whose prompt or access was changed. */
export function canReset(role: RoleDefinition, builtins: readonly BuiltinRole[]): boolean {
  const builtin = builtinByName(builtins, role.name);
  if (!builtin) return false;
  const defaultAccess = builtin.access === "read-only" ? "read-only" : null;
  return role.persona !== builtin.prompt || (role.access ?? null) !== defaultAccess;
}

/** `role` with its built-in prompt and access restored; its backend is kept. */
export function resetRole(role: RoleDefinition, builtins: readonly BuiltinRole[]): RoleDefinition {
  const builtin = builtinByName(builtins, role.name);
  if (!builtin) return role;
  // Limits are not part of the built-in role: a reset puts back the prompt and permissions only.
  return {
    ...roleFromBuiltin(builtin),
    backend: role.backend ?? null,
    limits: role.limits,
    secrets: role.secrets,
  };
}

/** Whether two secret grants are the same list (null, every secret, equals only null). */
export function sameGrants(
  a: readonly string[] | null | undefined,
  b: readonly string[] | null | undefined,
): boolean {
  if (a == null || b == null) return (a ?? null) === (b ?? null);
  return a.length === b.length && [...a].sort().join("\n") === [...b].sort().join("\n");
}

/** `grants` with `name` added, or removed if it was there. */
export function toggleGrant(grants: readonly string[], name: string): string[] {
  return grants.includes(name) ? grants.filter((g) => g !== name) : [...grants, name];
}

/** Built-ins not yet on the team, for the "Add a role" menu. */
export function addableBuiltins(
  roles: readonly RoleDefinition[],
  builtins: readonly BuiltinRole[],
): BuiltinRole[] {
  const present = new Set(roles.map((role) => role.name));
  return builtins.filter((builtin) => !present.has(builtin.name));
}

export type RoleNameProblem = "empty" | "duplicate" | null;

export function roleNameProblem(name: string, roles: readonly RoleDefinition[]): RoleNameProblem {
  const trimmed = name.trim();
  if (!trimmed) return "empty";
  return roles.some((role) => role.name === trimmed) ? "duplicate" : null;
}

/** `roles` with the role named `name` replaced by `next` (same position). */
export function replaceRole(
  roles: readonly RoleDefinition[],
  name: string,
  next: RoleDefinition,
): RoleDefinition[] {
  return roles.map((role) => (role.name === name ? next : role));
}

export function removeRole(roles: readonly RoleDefinition[], name: string): RoleDefinition[] {
  return roles.filter((role) => role.name !== name);
}

/**
 * The command groups a new project should start with: the defaults, plus Go and Rust when the
 * folder looks like one, so a Go project can run `go test` without a visit to Permissions.
 * `null` means "just the defaults" (send nothing).
 */
export function presetsForLanguages(
  languages: readonly string[],
  defaults: readonly string[],
): string[] | null {
  const wantsGoRust = languages.some((language) => language === "Go" || language === "Rust");
  if (!wantsGoRust || defaults.includes("go-rust")) return null;
  return [...defaults, "go-rust"];
}

/** What to tell a person whose Save failed. The daemon refuses a bad command with a reason
 * (a 400 naming the command), and that reason is the useful part; anything else is most likely
 * the daemon being away. `applied` lists what an earlier step of the same Save did save. */
export function saveFailure(error: unknown, applied: readonly string[]): string {
  const saved = applied.length > 0 ? `Saved ${applied.join(" and ")}, but not the rest. ` : "";
  const refused = refusal(error);
  if (refused) return `${saved}${refused}`;
  if (error instanceof FleetApiError && error.status === 400) {
    return `${saved}Couldn't save: ${error.message}.`;
  }
  return applied.length > 0
    ? `${saved}Check that the daemon is still running, then save again.`
    : "Couldn't save those changes. Check that the daemon is still running, then try again.";
}

/** What to tell a person whose Start failed. The daemon answers a start it could not carry out
 * with a 409 whose detail is the real reason (a binary not on PATH, a bad key); that is the
 * useful part, minus the project id it leads with, which a person never sees. A daemon that did
 * not answer at all is a different message, and any other failure points at the daemon's log
 * (`~/.cuttlefish/logs/cuttlefish.log`). */
export function startFailure(error: unknown): string {
  const refused = refusal(error);
  if (refused) return refused;
  if (error instanceof FleetApiError && error.status === 409) {
    const reason = error.message.replace(/^project '[^']*' (failed to start: )?/, "").trim();
    if (reason) return `Couldn't start that team: ${reason.replace(/\.$/, "")}.`;
  }
  if (error instanceof FleetApiError) {
    return "Couldn't start that team. The daemon's log (~/.cuttlefish/logs/cuttlefish.log) says why.";
  }
  return "Couldn't reach the daemon to start that team. Check that it is still running.";
}
