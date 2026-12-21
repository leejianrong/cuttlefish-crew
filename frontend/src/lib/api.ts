// A thin, typed client for the fleet daemon's HTTP surface (ADR-0009,
// `cuttlefish.fleet.server`). Hand-written types mirroring the Python dataclasses
// that slice adds -- no OpenAPI-codegen machinery for five routes.

import { sameOriginTransport, type ApiTransport, type SocketLike } from "./relay";
import type { AutopilotOptions, AutopilotStatus, Control } from "./autopilot";
import type { CardStat } from "./cardstat";
import type { ChatResponse } from "./chat";
import type { OverviewData } from "./overview";
import type { BackendUsage, UsageView } from "./usage";
import { terminalPath } from "./terminal";

/** A device paired through the relay (ADR-0039). Never carries a key or a secret. */
/** A shell open right now (CUT-319). */
export interface OpenShellInfo {
  id: string;
  project_id: string;
  project: string;
  device: string;
  age_s: number;
}

const ticketHeader = (ticket?: string): Record<string, string> =>
  ticket ? { "x-stepup-ticket": ticket } : {};

export interface DeviceInfo {
  id: string;
  name: string;
  tier: DeviceTier;
  created_at: number;
  last_seen_at: number | null;
  revoked_at: number | null;
}

export type DeviceTier = "view" | "approve" | "terminal" | "admin";

/** A worker machine (ADR-0057): another computer that runs agents for this one. Never carries a key. */
export interface WorkerInfo {
  id: string;
  name: string;
  /** What the worker says about itself in its heartbeat; empty until the first one. */
  host: string;
  platform: string;
  /** Whether it has sent a heartbeat lately. A machine that lost its network shows as offline. */
  online: boolean;
  /** CUT-208: what the machine reported in its last heartbeat; null while offline or silent about it. */
  health?: {
    load1?: number;
    cpus?: number;
    disk_free?: number;
    disk_total?: number;
    agents?: number;
  } | null;
  /** `disk` (nearly full) and `load` (busy). A warning only: nothing is blocked. */
  flags?: string[];
  /** CUT-214: what the machine lacks of the worker profile, each item named ("docker missing"); `[]`
   * matches it, null while offline or when the worker did not report its tools. A warning only. */
  drift?: string[] | null;
  /** CUT-292: what the machine's backends reported about their limits; null while offline. */
  usage?: Record<string, BackendUsage> | null;
  created_at: number;
  last_seen_at: number | null;
}

/** CUT-216: a project's docker compose stack on its worker. `ports` are the host ports it published. */
export interface StackInfo {
  worker: string;
  state: "starting" | "up" | "stopping" | "down" | "failed";
  ports: { service: string; target: number; published: number }[];
  error: string;
  at: number;
}

/** A device that proved the pairing secret and is waiting for the owner to confirm it. */
export interface PendingDevice {
  id: string;
  name: string;
  /** The six digits it shows; they must match the ones on the phone. */
  code: string;
  /** `worker` for a machine joining with `cuttlefish worker join`; anything else is a browser. */
  kind?: "device" | "worker";
  requested_at: number;
}

export interface DevicesState {
  devices: DeviceInfo[];
  pending: PendingDevice[];
  pairing: { expires_at: number } | null;
}

export interface RelayInfo {
  enabled: boolean;
  url?: string;
  /** The https page a phone should open, when the daemon knows it (behind `tailscale serve`). */
  page_url?: string | null;
  room?: string;
  /** Set when this request came through the relay from a paired device. */
  you?: DeviceInfo | null;
}

export type RoleStatus =
  "queued" | "working" | "blocked" | "done" | "failed" | "stopped";

/** A project's permission mode (ADR-0025). */
export type PermissionMode = "ask-first" | "standard" | "auto";

/** A role's access: a mode, or read-only (roles only). */
export type AccessLevel = PermissionMode | "read-only";

/** A project's or role's own limits, by key (`LimitInfo.key`); a key that is absent inherits. */
export type LimitValues = Record<string, number>;

/** One setting a project or role may override, with what it reads when nothing is set. */
export interface LimitInfo {
  key: string;
  title: string;
  summary: string;
  unit: string;
  minimum: number;
  maximum: number | null;
  /** The value in force when neither the role nor the project sets one (the daemon's
   * environment variable, else the built-in default). */
  default: number;
  /** What `0` means when it is more than just a number, e.g. "no limit". */
  zero_means: string | null;
}

export interface RoleDefinition {
  name: string;
  persona: string;
  /** KAN-1809: this role's own agent backend; null/absent uses the project's. */
  backend?: string | null;
  /** V4-B/V4-C: null inherits the project's mode; otherwise this role's own level. Read-only
   * blocks edits on Claude Code and Codex but not kopicode (ADR-0025). */
  access?: AccessLevel | null;
  /** V5-limit-settings: this role's own limits, laid over the project's. Absent keys inherit. */
  limits?: LimitValues;
  /** CUT-326: the only secret names this role's agent gets (its model key aside); null is all. */
  secrets?: string[] | null;
  /** V4-B: true while a built-in role still carries its built-in prompt. Read-only. */
  default_prompt?: boolean;
}

/** One folder in the picker (V4-E). */
export interface FolderEntry {
  name: string;
  path: string;
  is_git: boolean;
}

export interface FolderListing {
  path: string;
  root: string;
  roots: string[];
  /** null at a browse root: there is nowhere further up to go. */
  parent: string | null;
  truncated: boolean;
  folders: FolderEntry[];
}

export interface FolderInspection {
  path: string;
  name: string;
  is_git: boolean;
  branch: string | null;
  /** null when git could not say (not a repo, or it timed out). */
  dirty: boolean | null;
  last_commit: string | null;
  languages: string[];
}

export interface TeamTemplate {
  name: string;
  title: string;
  summary: string;
  roles: string[];
}

/** A built-in role from the library (V4-B). */
export interface BuiltinRole {
  name: string;
  summary: string;
  prompt: string;
  access: "standard" | "read-only";
}

export interface PermissionPreset {
  name: string;
  title: string;
  summary: string;
  /** Command prefixes, each as one line ("uv run pytest"). */
  commands: string[];
  default: boolean;
}

/** What the Permissions tab shows that the daemon owns, so the screen cannot drift from it. */
export interface PermissionsCatalog {
  modes: { name: PermissionMode; title: string; summary: string }[];
  presets: PermissionPreset[];
  never_allowed: { label: string; summary: string }[];
  backends: { name: string; when: string; summary: string }[];
}

/** One role's cumulative usage so far (KAN-1712/ADR-0017), derived from the
 * episodic journal -- `cost_usd` is `null` when no backend reported a dollar
 * figure (kopicode, Codex), which is "unknown", not "free" (KAN-1810). */
export interface RoleUsage {
  tokens: number;
  cost_usd: number | null;
}

export interface ManagerBudget {
  /** False when the backend writes no transcript to read (everything but Claude Code). */
  metered: boolean;
  tokens_used: number | null;
  turns_used: number | null;
  max_tokens: number | null;
  max_turns: number | null;
  paused: boolean;
  error: string | null;
}

/** A project's own run-scoped usage ceiling (KAN-1712/ADR-0017) -- `null` on
 * either field means "no ceiling," never zero. */
export interface ProjectBudget {
  max_tokens: number | null;
  max_cost_usd: number | null;
}

/** One ecosystem found at a project's root (V5-E2): read from its files, nothing is run. */
export interface EcosystemEnv {
  ecosystem: "python" | "node" | "go" | "rust" | "java" | "ruby";
  tool: string | null;
  manifests: string[];
  lockfile: string | null;
  /** A version the project asks for, as it wrote it (`3.12`, `>=20`). */
  version_hint: string | null;
  env_dir: string | null;
  /** True when its own install (`.venv`, `node_modules`) is there, false when it is missing,
   * null when there is nothing in the project folder to look for. */
  installed: boolean | null;
  notes: string[];
  /** The folder it was found in, relative to the project root: \`.\` is the root itself (V5-E6b). */
  path?: string;
}

/** Whether cuttlefish installs dependencies before a team starts (V5-E3). */
export type PrepareSetting = "ask" | "auto" | "off";

/** One install cuttlefish would run now: the commands are exactly what it runs. */
export interface PrepareStepView {
  ecosystem: EcosystemEnv["ecosystem"];
  name: string;
  commands: string[][];
  reason: string;
  path?: string;
}

export interface PrepareInfo {
  setting: PrepareSetting;
  steps: PrepareStepView[];
  /** Ecosystems cuttlefish cannot install yet, with why: shown, never hidden. */
  unsupported: {
    ecosystem: EcosystemEnv["ecosystem"];
    name: string;
    reason: string;
  }[];
  /** Projects whose install ran and made no folder: no dependencies, so nothing is missing. */
  nothing_to_install?: { ecosystem: EcosystemEnv["ecosystem"]; path: string }[];
}

export interface EnvironmentSpec {
  root: string;
  /** False when the project's folder is not there at all, which is not "nothing recognised". */
  root_exists: boolean;
  ecosystems: EcosystemEnv[];
  prepare: PrepareInfo;
}

export interface ProjectSummary {
  id: string;
  name: string;
  root: string;
  secrets_scope: string;
  /** KAN-1809: the project's default backend; null uses the daemon's. */
  backend?: string | null;
  /** CUT-233: a command run in the tmux agent session instead of a known tool, or null. */
  terminal_command?: string | null;
  /** CUT-238: each new goal runs in its own git worktree and branch. */
  worktree_per_goal?: boolean;
  /** CUT-296: what a goal's worktree links (directories) and copies (files) from the checkout. */
  worktree_share?: { dirs: string[]; files: string[] };
  /** CUT-206: the worker machine this project's teams run on; absent or null runs on this PC.
   * `name` is null when the worker was removed. */
  worker?: { id: string; name: string | null; online: boolean } | null;
  /** CUT-298: per role in `status`. `backend` is present only when it differs from the project's
   * own, `model` only where cuttlefish sets one, `at` is when the role last did anything. */
  role_info?: Record<string, { backend?: string; model?: string; at?: string }>;
  /** CUT-299: false when this project opted out of continuing after a usage limit; absent means on. */
  continue_after_reset?: boolean;
  /** CUT-287: the goal branch's diff counts and PR state, from the daemon's cached sweep (see
   * `lib/cardstat.ts`). Absent for a project with no goal branch, or before the first sweep. */
  gs?: CardStat;
  /** CUT-207: work the project's last worker may still hold that is not pushed; null when none. */
  worker_handover?: string | null;
  /** CUT-191: free-form labels the project list is grouped and filtered by. */
  tags?: string[];
  /** ADR-0052: this is the manager agent's project, not a builder's. */
  is_manager?: boolean;
  /** CUT-151: the manager's use today against its daily ceiling; only on the manager's project. */
  manager_budget?: ManagerBudget;
  /** CUT-259: wake the manager for this project's requests; null follows the daemon's setting. */
  delegate_approvals?: boolean | null;
  /** CUT-185: minutes a builder's decision waits before its recommended option is taken; null never. */
  decision_wait_minutes?: number | null;
  /** What actually applies: the project's own choice, else the daemon's. */
  delegate_approvals_effective?: boolean;
  /** V4-C: applies the next time the team starts, not to a team already running. */
  mode: PermissionMode;
  /** V4-F: the command groups switched on (names from the permissions catalogue). */
  presets: string[];
  roles: RoleDefinition[];
  last_team_id: string | null;
  /** V5-E3: whether cuttlefish installs dependencies before a team starts. */
  env_prepare: PrepareSetting;
  /** V5-limit-settings: the project's own limits; a role's override them. */
  limits: LimitValues;
  /** The last team was started with a review gate: a blocked role is then waiting for you. */
  require_approval: boolean;
  allow: string[][];
  running: boolean;
  /** The operator asked the team to stop and its round has not ended yet. */
  stopping: boolean;
  status: Record<string, RoleStatus>;
  /** When the last team's journal last changed (ISO 8601); null before a team has run. */
  last_event_at?: string | null;
  budget: ProjectBudget;
  usage: Record<string, RoleUsage>;
}

export interface RoleStart {
  name: string;
  text: string;
}

export interface EpisodicEventView {
  seq: number;
  ts: string;
  event_type: string;
  payload: Record<string, unknown>;
}

/** What a person may answer a request with (ADR-0028). */
export type RequestAnswer =
  "allow_once" | "allow_always" | "deny" | "answer" | "decline";

export type RequestResolution =
  | "allowed_once"
  | "allowed_always"
  | "denied"
  | "expired"
  | "cancelled"
  | "abandoned"
  | "superseded"
  | "answered"
  | "declined";

/** Something that needs a person: a kopicode agent paused on a command (kind `permission`) or
 * asking a question (kind `question`), or one stuck on its environment (kind `blocked`). */
export interface NeedsYouRequest {
  id: string;
  kind: "permission" | "question" | "blocked" | "decision";
  /** `pending`, or how it ended. */
  state: "pending" | RequestResolution;
  title: string;
  /** The command line or the question, already redacted. */
  detail: string;
  why: string;
  answers: string[];
  suggested_rule: string[] | null;
  /** A question's choices, when the agent offered some; shown as buttons. */
  options?: string[];
  /** A decision's recommended option, one of `options`. */
  recommended?: string | null;
  /** What stalls while a decision waits, in the builder's words. */
  cost_of_waiting?: string | null;
  role: string | null;
  backend: string | null;
  /** When an answer takes effect: `now` is a live prompt, the others are not. */
  lands: "now" | "end_of_turn" | "next_round";
  /** From a project's agent session in tmux: its own terminal can answer too (ADR-0040). */
  session?: boolean;
  /** False for a tool that is not a shell command (a WebFetch); absent means a command. */
  command?: boolean;
  expires_at: string;
  project_id: string;
  project_name: string;
  /** Pending only: seconds left when the daemon answered. */
  expires_in_s?: number | null;
  /** Resolved only. */
  by?: "person" | "timeout" | "system";
  rule?: string[] | null;
  /** A question's answer, as the person typed it (already redacted). */
  text?: string | null;
  raised_at?: string;
  resolved_at?: string | null;
}

export interface AnswerResult {
  request_id: string;
  resolution: RequestResolution;
  by: "person" | "manager" | "timeout" | "system";
  rule: string[] | null;
  already: boolean;
}

export class FleetApiError extends Error {
  constructor(
    public status: number,
    message: string,
    /** CUT-207: a move was refused because the old machine may hold work that is not pushed. */
    public unpushed = false,
  ) {
    super(message);
    this.name = "FleetApiError";
  }
}

/** Thrown by `FleetClient.request` when `fetch` itself fails (daemon unreachable,
 * wrong base URL) -- distinct from `FleetApiError`, which means the daemon *did*
 * answer, just with an error status. */
/** The daemon's own words when it refused a request outright (403): a device paired through the relay is held to a tier (ADR-0039),
 * and "check that the daemon is still running" would send a person the wrong way. Null for any other failure. */
export function refusal(error: unknown): string | null {
  return error instanceof FleetApiError && error.status === 403 ? error.message : null;
}

export class FleetUnreachableError extends Error {
  constructor(baseUrl: string) {
    super(`couldn't reach the fleet daemon at ${baseUrl}`);
    this.name = "FleetUnreachableError";
  }
}

/** Which auth mode a running `cuttlefish serve` is in (ADR-0011): "token" is the
 * default loopback mode's static, printed-once bearer token; "password" is a
 * non-loopback bind's login/session mode, `POST /api/login` mints the session
 * token used the same way from then on. */
export type AuthMode = "token" | "password";

/** `GET /api/auth-mode` is one of two routes reachable with no credential at all
 * (`POST /api/login` is the other) -- a plain `fetch`, not `FleetClient.request`,
 * since there is no token yet to attach. */
export async function fetchAuthMode(baseUrl: string): Promise<AuthMode> {
  let response: Response;
  try {
    response = await fetch(`${baseUrl}/api/auth-mode`);
  } catch {
    throw new FleetUnreachableError(baseUrl);
  }
  if (!response.ok) {
    throw new FleetApiError(response.status, response.statusText);
  }
  return ((await response.json()) as { mode: AuthMode }).mode;
}

/** `POST /api/login` (password mode only) -- exchanges the operator's password
 * for a short-lived session token, used exactly like the static token from then
 * on (the same `x-cuttlefish-token` header). */
export async function login(
  baseUrl: string,
  password: string,
): Promise<string> {
  let response: Response;
  try {
    response = await fetch(`${baseUrl}/api/login`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ password }),
    });
  } catch {
    throw new FleetUnreachableError(baseUrl);
  }
  if (!response.ok) {
    const body = await response
      .json()
      .catch(() => ({ detail: response.statusText }));
    throw new FleetApiError(
      response.status,
      body.detail ?? response.statusText,
    );
  }
  return ((await response.json()) as { token: string }).token;
}

/** One secret's name and what it is: an agent `credential` (a backend runs on it) or a project
 * `secret`. The value is never sent. */
export interface SecretRow {
  name: string;
  kind: "credential" | "secret";
}

/** `?env=` for a named environment; the default one needs none. */
export function envQuery(env?: string): string {
  return env && env !== "default" ? `?env=${encodeURIComponent(env)}` : "";
}

export interface SecretVersion {
  version: number;
  /** Seconds since the epoch. */
  at: number;
}

export interface ProjectSecrets {
  /** false when the daemon has no secrets key: nothing can be stored. */
  enabled: boolean;
  /** The environment these rows are from, and every one the project has a secret in. */
  environment: string;
  environments: string[];
  /** true when the daemon holds each agent's API key itself (the credential broker). */
  broker: boolean;
  project: SecretRow[];
  shared: SecretRow[];
}

/** A secret shared with every project, and what removing it would do (project names). */
export interface SharedSecretRow extends SecretRow {
  /** Projects with their own value of this name: they keep it. */
  overridden_in: string[];
  /** Projects that would lose the name if it were removed. */
  lost_by: string[];
}

export interface SharedSecrets {
  enabled: boolean;
  broker: boolean;
  shared: SharedSecretRow[];
}

/** One file in a project's `.cuttlefish/artifacts/` (CUT-97). `path` is relative to that folder. */
export interface Artifact {
  path: string;
  name: string;
  /** `other` is listed by name only; the daemon will not serve it. `html` is served as text and run only in the dashboard's sandboxed frame. */
  kind: "markdown" | "image" | "video" | "html" | "manifest" | "other";
  size: number;
  /** Seconds since the epoch. */
  modified: number;
}

/** A project's agent in tmux (CUT-95): whether it is up, and how it last got there. */
export interface AgentSession {
  state: "running" | "stopped" | "none";
  tmux_session: string;
  backend: string | null;
  session_id: string | null;
  last_action: "started" | "reattached" | "relaunched" | null;
  at: string | null;
  /** Where its permission questions go: Needs you (hooks), nowhere (Auto), or its terminal. */
  asks?: "needs-you" | "auto" | "terminal" | "none";
}

/** The goal last given to a project's builder (CUT-171). */
export interface Goal {
  text: string;
  /** When it was given, ISO 8601 in UTC. */
  at?: string;
  backend?: string;
  /** CUT-238: the branch the goal is worked on, when the project gives each goal a worktree. */
  branch?: string;
  worktree?: string;
  /** CUT-296: what the new worktree got from the checkout, in the response that starts the goal. */
  shared?: { linked?: string[]; copied?: string[]; skipped?: { path: string; why: string }[] };
  /** CUT-241: the pull request opened for this goal, read back from the journal. */
  pr_url?: string;
}

/** A goal asked of a project's builder on a recurrence (CUT-246). Times are ISO 8601 in UTC. */
export interface Schedule {
  id: string;
  project_id: string;
  goal: string;
  /** `every <N>m`, `every <N>h` or `daily HH:MM`, always UTC. */
  recurrence: string;
  enabled: boolean;
  next_due: string;
  last_run: string | null;
  /** `started`, `skipped: <why>` or `skipped by precheck: <why>`. */
  last_result: string | null;
  /** CUT-297: a run reached later than this many minutes past its slot is skipped; null runs late. */
  grace_minutes?: number | null;
  /** CUT-297: a command that must exit 0 for a run to go ahead; null has no check. */
  precheck?: string | null;
}

/** The answer to "open a pull request" (CUT-241). A refusal is `ok: false` with a plain reason;
 * `code` is `not_pushed` when pushing the branch first would fix it. */
export interface PullRequestResult {
  ok: boolean;
  url?: string;
  existing?: boolean;
  code?: string;
  reason?: string;
  branch?: string;
  base?: string;
  /** Changes left out of the pull request because they are not committed. */
  warning?: string;
}

/** One line of a hunk (CUT-289): `old` is its number on the base side (not for an added line) and
 * `new` its number in the branch (not for a removed one). */
export interface DiffLine {
  type: " " | "+" | "-";
  text: string;
  old?: number;
  new?: number;
}

export interface DiffHunk {
  header: string;
  old_start: number;
  new_start: number;
  lines: DiffLine[];
}

export interface DiffFile {
  path: string;
  old_path?: string;
  status: "added" | "deleted" | "modified" | "renamed" | "untracked";
  additions: number;
  deletions: number;
  binary: boolean;
  hunks: DiffHunk[];
  /** Cut at the per-file line cap. */
  truncated?: boolean;
  /** Counted but its lines were not read, because the whole diff is over the size cap. */
  omitted?: boolean;
  /** Its lines are left out on purpose: the file looks like a secret or is git-ignored. */
  withheld?: "secret";
}

/** A goal branch's diff (CUT-289). A refusal is `ok: false` with a `code` (`no_goal`,
 * `default_branch`, `no_branch`, `no_base`, `on_worker`, `git_failed`) and a plain `reason`. */
export interface GoalDiffResult {
  ok: boolean;
  code?: string;
  reason?: string;
  branch?: string;
  base?: string;
  /** The branch tip the diff was read at. */
  head?: string;
  mode?: "worktree" | "branch";
  /** Uncommitted or untracked work is in this diff. */
  dirty?: boolean;
  files?: DiffFile[];
  /** How many files differ in all; the only count a stat carries. */
  files_changed?: number;
  additions?: number;
  deletions?: number;
  truncated?: boolean;
  note?: string;
}

/** One check of a pull request (CUT-242). */
export interface PrCheck {
  name: string;
  state: "pass" | "fail" | "pending" | "skipped";
  url: string;
}

/** The goal's pull request as `gh` reports it (CUT-242). `ok: false` is quiet: `no_pr`, `no_goal`,
 * `gh_missing`, `not_logged_in`, `gh_failed`, `on_worker`. */
export interface PrStatusResult {
  ok: boolean;
  code?: string;
  reason?: string;
  number?: number;
  url?: string;
  title?: string;
  state?: "open" | "merged" | "closed";
  draft?: boolean;
  review?: "approved" | "changes_requested" | "review_required";
  checks_state?: "passing" | "failing" | "pending" | "none";
  checks: PrCheck[];
}

/** One piece of review text on a pull request (CUT-293): other people's words, scrubbed and cut. */
export interface PrCommentItem {
  kind: "review" | "comment" | "inline";
  author: string;
  body: string;
  /** For an inline comment: the file and line it is on. Empty otherwise. */
  path: string;
  line: string;
  /** For a review: `approved`, `changes_requested`, `commented`... */
  state: string;
  url: string;
}

export interface PrCommentsResult {
  ok: boolean;
  code?: string;
  reason?: string;
  number?: number;
  comments: PrCommentItem[];
  /** Older comments left out to stay within the cap. */
  omitted?: number;
}

/** The answer to "remove the worktree" (CUT-250). `branch_note` says why a branch was kept. */
export interface WorktreeRemoval {
  ok: boolean;
  code?: string;
  reason?: string;
  branch_deleted?: boolean;
  branch_note?: string;
}

/** A password-mode daemon sends a fresh session token in this header once the one in use is past
 * half its life (ADR-0038). */
export const TOKEN_REFRESH_HEADER = "x-cuttlefish-token-refresh";

export class FleetClient {
  /** `token` changes when the daemon sends a fresh one; `onToken` lets the app store it. */
  constructor(
    public readonly baseUrl: string,
    public token: string,
    private readonly onToken?: (token: string) => void,
    /** How requests and the terminal socket reach the daemon: directly (the default), or through a relay. */
    private readonly transport: ApiTransport = sameOriginTransport(baseUrl),
  ) {}

  /** The passkey step-up a shell needs (CUT-318). */
  stepUpStatus(): Promise<{ registered: number; required: boolean }> {
    return this.request("/api/stepup");
  }

  stepUpOptions(): Promise<Record<string, unknown>> {
    return this.request("/api/stepup/options", { method: "POST" });
  }

  stepUpAssert(credential: Record<string, unknown>): Promise<{ ticket: string }> {
    return this.request("/api/stepup/assert", {
      method: "POST",
      body: JSON.stringify({ credential }),
    });
  }

  stepUpRegisterOptions(proof: { code?: string; ticket?: string }): Promise<Record<string, unknown>> {
    return this.request("/api/stepup/register-options", {
      method: "POST",
      body: JSON.stringify(proof),
    });
  }

  stepUpRegister(credential: Record<string, unknown>, name: string): Promise<{ registered: number }> {
    return this.request("/api/stepup/register", {
      method: "POST",
      body: JSON.stringify({ credential, name }),
    });
  }

  /** The terminal's socket for a project (ADR-0035), over whichever transport this client has. */
  openTerminal(projectId: string): SocketLike {
    return this.transport.openSocket(terminalPath(projectId));
  }

  /** Keep a refreshed session token, so a phone that is in use stays signed in. */
  private keepRefreshedToken(response: Response): void {
    const fresh = response.headers.get(TOKEN_REFRESH_HEADER);
    if (fresh && fresh !== this.token) {
      this.token = fresh;
      this.onToken?.(fresh);
    }
  }

  private async request<T>(path: string, init?: RequestInit): Promise<T> {
    let response: Response;
    try {
      response = await this.transport.fetch(path, {
        ...init,
        headers: {
          "content-type": "application/json",
          "x-cuttlefish-token": this.token,
          ...init?.headers,
        },
      });
    } catch {
      throw new FleetUnreachableError(this.baseUrl);
    }
    this.keepRefreshedToken(response);
    if (!response.ok) {
      const body = await response
        .json()
        .catch(() => ({ detail: response.statusText }));
      throw new FleetApiError(
        response.status,
        body.detail ?? response.statusText,
        body.unpushed === true,
      );
    }
    if (response.status === 204) {
      return undefined as T;
    }
    return (await response.json()) as T;
  }

  /** Subfolders of `path` (default: the first browse root). 403 outside the browse roots. */
  listFolders(path?: string): Promise<FolderListing> {
    const query = path ? `?path=${encodeURIComponent(path)}` : "";
    return this.request(`/api/fs${query}`);
  }

  inspectFolder(path: string): Promise<FolderInspection> {
    return this.request(`/api/fs/inspect?path=${encodeURIComponent(path)}`);
  }

  listPermissions(): Promise<PermissionsCatalog> {
    return this.request("/api/permissions");
  }

  listBuiltinRoles(): Promise<{ roles: BuiltinRole[] }> {
    return this.request("/api/roles");
  }

  updatePresets(id: string, presets: string[]): Promise<ProjectSummary> {
    return this.request(`/api/projects/${id}/presets`, {
      method: "PATCH",
      body: JSON.stringify({ presets }),
    });
  }

  listLimits(): Promise<{ limits: LimitInfo[] }> {
    return this.request("/api/limits");
  }

  /** Sets the project's own limits; an empty object clears them. A running team keeps the
   * values it started with. */
  updateLimits(id: string, limits: LimitValues): Promise<ProjectSummary> {
    return this.request(`/api/projects/${id}/limits`, {
      method: "PATCH",
      body: JSON.stringify({ limits }),
    });
  }

  listTemplates(): Promise<{ default: string; templates: TeamTemplate[] }> {
    return this.request("/api/templates");
  }

  listProjects(): Promise<{ projects: ProjectSummary[] }> {
    return this.request("/api/projects");
  }

  getProject(id: string): Promise<ProjectSummary> {
    return this.request(`/api/projects/${id}`);
  }

  getEnvironment(id: string): Promise<EnvironmentSpec> {
    return this.request(`/api/projects/${id}/environment`);
  }

  async listArtifacts(id: string): Promise<Artifact[]> {
    const body = await this.request<{ artifacts: Artifact[] }>(`/api/projects/${id}/artifacts`);
    return body.artifacts;
  }

  /** One artifact's bytes. Fetched here, with the token, because a plain `<img src>` or link
   * cannot send the header. */
  async readArtifact(id: string, path: string): Promise<Blob> {
    let response: Response;
    try {
      response = await this.transport.fetch(
        `/api/projects/${id}/artifacts/file?path=${encodeURIComponent(path)}`,
        { headers: { "x-cuttlefish-token": this.token } },
      );
    } catch {
      throw new FleetUnreachableError(this.baseUrl);
    }
    this.keepRefreshedToken(response);
    if (!response.ok) {
      const body = await response.json().catch(() => ({ detail: response.statusText }));
      throw new FleetApiError(response.status, body.detail ?? response.statusText);
    }
    return response.blob();
  }

  /** The project's compose stack on its worker, or `{ stack: null }` when none was started. */
  getStack(id: string): Promise<{ stack: StackInfo | null }> {
    return this.request(`/api/projects/${id}/stack`);
  }

  startStack(id: string): Promise<{ stack: StackInfo | null }> {
    return this.request(`/api/projects/${id}/stack/start`, { method: "POST", body: "{}" });
  }

  stopStack(id: string): Promise<{ stack: StackInfo | null }> {
    return this.request(`/api/projects/${id}/stack/stop`, { method: "POST", body: "{}" });
  }

  /** A page from the running stack's published port, fetched by its worker. */
  async readStackPage(id: string, port: number, path: string): Promise<Blob> {
    let response: Response;
    try {
      response = await this.transport.fetch(
        `/api/projects/${id}/stack/page?port=${port}&path=${encodeURIComponent(path)}`,
        { headers: { "x-cuttlefish-token": this.token } },
      );
    } catch {
      throw new FleetUnreachableError(this.baseUrl);
    }
    this.keepRefreshedToken(response);
    if (!response.ok) {
      const body = await response.json().catch(() => ({ detail: response.statusText }));
      throw new FleetApiError(response.status, body.detail ?? response.statusText);
    }
    return response.blob();
  }

  getAgentSession(id: string): Promise<AgentSession> {
    return this.request(`/api/projects/${id}/agent-session`);
  }

  startAgentSession(id: string, backend?: string): Promise<AgentSession> {
    return this.request(`/api/projects/${id}/agent-session/start`, {
      method: "POST",
      body: JSON.stringify(backend ? { backend } : {}),
    });
  }

  /** The conversation, read from the agent's own session record (CUT-172). `after` is the last
   * answer's cursor; null reads from near the end. */
  getChat(id: string, after: number | null): Promise<ChatResponse> {
    const query = after === null ? "" : `?after=${after}`;
    return this.request(`/api/projects/${id}/chat${query}`);
  }

  /** Say something to the builder: pasted into its session and sent (CUT-173). Terminal tier. */
  sendChat(id: string, text: string): Promise<{ sent: "delivered" | "queued"; state: string }> {
    return this.request(`/api/projects/${id}/chat`, {
      method: "POST",
      body: JSON.stringify({ text }),
    });
  }

  /** Replace a project's tags (CUT-191); a refusal says which rule it broke. */
  setTags(id: string, tags: string[]): Promise<ProjectSummary> {
    return this.request(`/api/projects/${id}/tags`, {
      method: "PATCH",
      body: JSON.stringify({ tags }),
    });
  }

  /** Run each new goal in its own git worktree and branch (CUT-238); the next goal picks it up. */
  setWorktreePerGoal(id: string, on: boolean): Promise<ProjectSummary> {
    return this.request(`/api/projects/${id}/worktree-per-goal`, {
      method: "PATCH",
      body: JSON.stringify({ worktree_per_goal: on }),
    });
  }

  /** CUT-296: the ignored directories each new goal's worktree links to and the files it copies. */
  setWorktreeShare(id: string, dirs: string[], files: string[]): Promise<ProjectSummary> {
    return this.request(`/api/projects/${id}/worktree-share`, {
      method: "PATCH",
      body: JSON.stringify({ dirs, files }),
    });
  }

  /** CUT-206: run this project's teams on a worker machine, or (null) on this PC. The next team
   * picks it up; a refusal says why (a team is running, no such worker). */
  placeProject(id: string, workerId: string | null, acknowledgeUnpushed = false): Promise<ProjectSummary> {
    return this.request(`/api/projects/${id}/worker`, {
      method: "PATCH",
      body: JSON.stringify({ worker_id: workerId, acknowledge_unpushed: acknowledgeUnpushed }),
    });
  }

  /** CUT-207: move the project to another worker (or null: this PC). A running team is stopped
   * and started again there. Refused with `FleetApiError.unpushed` until the person has read what
   * the old machine may still hold and says go on. */
  moveProject(
    id: string,
    workerId: string | null,
    acknowledgeUnpushed = false,
    restart = false,
  ): Promise<ProjectSummary & { team_id: string | null }> {
    return this.request(`/api/projects/${id}/move`, {
      method: "POST",
      body: JSON.stringify({ worker_id: workerId, acknowledge_unpushed: acknowledgeUnpushed, restart }),
    });
  }

  /** CUT-185: how long a builder's decision waits before its recommended option is taken. */
  setDecisionWait(id: string, minutes: number | null): Promise<ProjectSummary> {
    return this.request(`/api/projects/${id}/decision-wait`, {
      method: "PATCH",
      body: JSON.stringify({ decision_wait_minutes: minutes }),
    });
  }

  /** CUT-259: wake the manager for this project's permission requests; null follows the daemon. */
  setDelegateApprovals(id: string, value: boolean | null): Promise<ProjectSummary> {
    return this.request(`/api/projects/${id}/delegate-approvals`, {
      method: "PATCH",
      body: JSON.stringify({ delegate_approvals: value }),
    });
  }

  /** Open a pull request for the goal's branch with the machine's `gh` login (CUT-241). */
  openPullRequest(id: string, push = false): Promise<PullRequestResult> {
    return this.request(`/api/projects/${id}/pull-request`, {
      method: "POST",
      body: JSON.stringify({ push }),
    });
  }

  /** The last goal's branch diff, read from git now (CUT-289). */
  getGoalDiff(id: string): Promise<GoalDiffResult> {
    return this.request(`/api/projects/${id}/goal/diff`);
  }

  /** Only the counts of the goal's diff, with no patch: cheap to poll (CUT-286). */
  getGoalStat(id: string): Promise<GoalDiffResult> {
    return this.request(`/api/projects/${id}/goal/diff/stat`);
  }

  /** The goal's pull request and its checks, read through the machine's gh (CUT-242). */
  getPrStatus(id: string): Promise<PrStatusResult> {
    return this.request(`/api/projects/${id}/goal/pull-request`);
  }

  /** The pull request's review text, read when asked (Approve tier, CUT-293). */
  getPrComments(id: string): Promise<PrCommentsResult> {
    return this.request(`/api/projects/${id}/goal/pull-request/comments`);
  }

  /** Remove the last goal's worktree (CUT-250). A refusal is `ok: false` with a plain reason. */
  removeGoalWorktree(id: string, deleteBranch = false): Promise<WorktreeRemoval> {
    return this.request(`/api/projects/${id}/goal/worktree/remove`, {
      method: "POST",
      body: JSON.stringify({ delete_branch: deleteBranch }),
    });
  }

  async getSchedules(id: string): Promise<Schedule[]> {
    return (await this.request<{ schedules: Schedule[] }>(`/api/projects/${id}/schedules`)).schedules;
  }

  addSchedule(
    id: string,
    goal: string,
    recurrence: string,
    options: { grace_minutes?: number | null; precheck?: string | null } = {},
  ): Promise<Schedule> {
    return this.request(`/api/projects/${id}/schedules`, {
      method: "POST",
      body: JSON.stringify({ goal, recurrence, ...options }),
    });
  }

  setScheduleEnabled(scheduleId: string, enabled: boolean): Promise<Schedule> {
    return this.request(`/api/schedules/${scheduleId}`, {
      method: "PATCH",
      body: JSON.stringify({ enabled }),
    });
  }

  deleteSchedule(scheduleId: string): Promise<{ status: string }> {
    return this.request(`/api/schedules/${scheduleId}`, { method: "DELETE" });
  }

  async getGoal(id: string): Promise<Goal | null> {
    return (await this.request<{ goal: Goal | null }>(`/api/projects/${id}/goal`)).goal;
  }

  /** Start the builder with `text` as its first message. Refused (409) when it is already running. */
  giveGoal(
    id: string,
    text: string,
    backend?: string,
    autopilot?: AutopilotOptions | false,
  ): Promise<{ goal: Goal; session: AgentSession }> {
    return this.request(`/api/projects/${id}/goal`, {
      method: "POST",
      body: JSON.stringify({
        text,
        ...(backend ? { backend } : {}),
        // On by default for a builder given a goal from the dashboard (ADR-0044).
        autopilot: autopilot === undefined ? true : autopilot,
      }),
    });
  }

  /** The goal, Autopilot, a timeline and a digest of what happened since `since` (CUT-176). */
  getOverview(id: string, since: string): Promise<OverviewData> {
    return this.request(`/api/projects/${id}/overview?since=${encodeURIComponent(since)}`);
  }

  /** Autopilot's state, the plan checklist and what the run has used (CUT-174). */
  getAutopilot(id: string): Promise<AutopilotStatus> {
    return this.request(`/api/projects/${id}/autopilot`);
  }

  /** Approve the plan, pause, resume, stop or nudge: fixed actions, not free text. */
  autopilotAction(id: string, action: Control): Promise<AutopilotStatus> {
    return this.request(`/api/projects/${id}/autopilot/${action}`, { method: "POST" });
  }

  stopAgentSession(id: string): Promise<AgentSession> {
    return this.request(`/api/projects/${id}/agent-session/stop`, {
      method: "POST",
    });
  }

  /** CUT-299: whether Autopilot continues this project's builder after a usage limit resets. */
  setContinueAfterReset(id: string, on: boolean): Promise<ProjectSummary> {
    return this.request(`/api/projects/${id}/continue-after-reset`, {
      method: "PATCH",
      body: JSON.stringify({ continue_after_reset: on }),
    });
  }

  /** CUT-299: read Codex's limits now (`account/rateLimits/read`, no model call). */
  refreshUsage(backend: string): Promise<UsageView> {
    return this.request("/api/usage/refresh", {
      method: "POST",
      body: JSON.stringify({ backend }),
    });
  }

  /** CUT-292: what each agent backend on this machine has said about its limits. */
  getUsage(): Promise<UsageView> {
    return this.request("/api/usage");
  }

  getRelay(): Promise<RelayInfo> {
    return this.request("/api/relay");
  }

  private relayRead: { at: number; info: Promise<RelayInfo | null> } | null = null;

  /** `getRelay`, kept for 30 s so a screen of cards asks once; `null` when the daemon cannot say. */
  private relayInfo(): Promise<RelayInfo | null> {
    const now = Date.now();
    if (this.relayRead === null || now - this.relayRead.at > 30_000) {
      this.relayRead = { at: now, info: this.getRelay().then((r) => r, () => null) };
    }
    return this.relayRead.info;
  }

  /** The tier of the device using this client (ADR-0039), or `null` for the PC's own dashboard and
   * when the daemon cannot say. The daemon still decides every request, this only lets the page
   * stop offering what would be refused. */
  async myTier(): Promise<DeviceTier | null> {
    return (await this.relayInfo())?.you?.tier ?? null;
  }

  /** The paired workers, or none without asking when the daemon was not started with `--relay`:
   * `/api/workers` answers 404 then, which every project page would log as an error. */
  async listWorkersIfRelay(): Promise<{ workers: WorkerInfo[] }> {
    return (await this.relayInfo())?.enabled ? this.listWorkers() : { workers: [] };
  }

  listDevices(): Promise<DevicesState> {
    return this.request("/api/devices");
  }

  /** Opens a pairing (replacing any open one). `payload` goes in a link's `#pair=` fragment. */
  startPairing(): Promise<{ payload: string; expires_at: number }> {
    return this.request("/api/devices/pairing", { method: "POST", body: "{}" });
  }

  cancelPairing(): Promise<{ status: string }> {
    return this.request("/api/devices/pairing", { method: "DELETE" });
  }

  confirmDevice(pendingId: string, tier?: "view" | "approve"): Promise<DeviceInfo> {
    return this.request(`/api/devices/pending/${encodeURIComponent(pendingId)}/confirm`, {
      method: "POST",
      body: JSON.stringify(tier ? { tier } : {}),
    });
  }

  rejectDevice(pendingId: string): Promise<{ status: string }> {
    return this.request(`/api/devices/pending/${encodeURIComponent(pendingId)}/reject`, {
      method: "POST",
      body: "{}",
    });
  }

  setDeviceTier(deviceId: string, tier: DeviceTier): Promise<DeviceInfo> {
    return this.request(`/api/devices/${encodeURIComponent(deviceId)}`, {
      method: "PATCH",
      body: JSON.stringify({ tier }),
    });
  }

  revokeDevice(deviceId: string): Promise<DeviceInfo> {
    return this.request(`/api/devices/${encodeURIComponent(deviceId)}`, { method: "DELETE" });
  }

  /** One secret's value, after a passkey tap; `projectId` null is the shared scope (CUT-329). */
  revealSecret(
    projectId: string | null,
    name: string,
    env: string | undefined,
    ticket: string,
  ): Promise<{ value: string }> {
    return this.request("/api/secrets/reveal", {
      method: "POST",
      body: JSON.stringify({ project_id: projectId, name, env }),
      headers: ticketHeader(ticket),
    });
  }

  listShells(): Promise<{ shells: OpenShellInfo[] }> {
    return this.request("/api/shells");
  }

  killShell(id: string): Promise<{ killed: string }> {
    return this.request(`/api/shells/${encodeURIComponent(id)}/kill`, { method: "POST" });
  }

  listWorkers(): Promise<{ workers: WorkerInfo[] }> {
    return this.request("/api/workers");
  }

  /** Opens a pairing for a worker machine. `payload` is what `cuttlefish worker join` takes. */
  startWorkerPairing(): Promise<{ payload: string; expires_at: number }> {
    return this.request("/api/workers/pairing", { method: "POST", body: "{}" });
  }

  removeWorker(workerId: string): Promise<WorkerInfo> {
    return this.request(`/api/workers/${encodeURIComponent(workerId)}`, { method: "DELETE" });
  }

  getEvents(id: string): Promise<{ events: EpisodicEventView[] }> {
    return this.request(`/api/projects/${id}/events`);
  }

  registerProject(input: {
    name: string;
    root: string;
    secrets_scope?: string;
    backend?: string | null;
    /** Omit both `roles` and `template` for the default team (builder + reviewer). */
    roles?: RoleDefinition[];
    template?: string;
    mode?: PermissionMode;
    presets?: string[];
    allow?: string[][];
    max_tokens?: number | null;
    max_cost_usd?: number | null;
  }): Promise<ProjectSummary> {
    return this.request("/api/projects", {
      method: "POST",
      body: JSON.stringify(input),
    });
  }

  updateRoles(id: string, roles: RoleDefinition[]): Promise<ProjectSummary> {
    return this.request(`/api/projects/${id}/roles`, {
      method: "PATCH",
      body: JSON.stringify({ roles }),
    });
  }

  updateMode(id: string, mode: PermissionMode): Promise<ProjectSummary> {
    return this.request(`/api/projects/${id}/mode`, {
      method: "PATCH",
      body: JSON.stringify({ mode }),
    });
  }

  updateAllow(id: string, allow: string[][]): Promise<ProjectSummary> {
    return this.request(`/api/projects/${id}/allow`, {
      method: "PATCH",
      body: JSON.stringify({ allow }),
    });
  }

  /** KAN-1712/ADR-0017: `null` on either field clears that ceiling back to
   * "unset" -- the daemon's own `/budget` route reads a missing key the same
   * way, so this always sends both explicitly. */
  updateBudget(
    id: string,
    maxTokens: number | null,
    maxCostUsd: number | null,
  ): Promise<ProjectSummary> {
    return this.request(`/api/projects/${id}/budget`, {
      method: "PATCH",
      body: JSON.stringify({ max_tokens: maxTokens, max_cost_usd: maxCostUsd }),
    });
  }

  listSharedSecrets(): Promise<SharedSecrets> {
    return this.request("/api/secrets");
  }

  setSharedSecret(name: string, value: string, ticket?: string): Promise<{ name: string }> {
    return this.request(`/api/secrets/${encodeURIComponent(name)}`, {
      method: "PUT",
      body: JSON.stringify({ value }),
      headers: ticketHeader(ticket),
    });
  }

  deleteSharedSecret(name: string, ticket?: string): Promise<{ name: string }> {
    return this.request(`/api/secrets/${encodeURIComponent(name)}`, {
      method: "DELETE",
      headers: ticketHeader(ticket),
    });
  }

  listProjectSecrets(id: string, env?: string): Promise<ProjectSecrets> {
    return this.request(`/api/projects/${id}/secrets${envQuery(env)}`);
  }

  /** A secret's versions, newest first. Never a value. */
  secretHistory(
    id: string,
    name: string,
    env?: string,
  ): Promise<{ versions: SecretVersion[] }> {
    return this.request(
      `/api/projects/${id}/secrets/${encodeURIComponent(name)}/history${envQuery(env)}`,
    );
  }

  /** Writes an earlier version as a new one. */
  rollbackSecret(
    id: string,
    name: string,
    version: number,
    env?: string,
  ): Promise<{ version: number }> {
    return this.request(
      `/api/projects/${id}/secrets/${encodeURIComponent(name)}/rollback${envQuery(env)}`,
      { method: "POST", body: JSON.stringify({ version }) },
    );
  }

  /** Stores `value` under `name` for this project, replacing any value. Never returned. */
  setProjectSecret(
    id: string,
    name: string,
    value: string,
    env?: string,
    ticket?: string,
  ): Promise<{ name: string }> {
    return this.request(
      `/api/projects/${id}/secrets/${encodeURIComponent(name)}${envQuery(env)}`,
      {
        method: "PUT",
        body: JSON.stringify({ value }),
        headers: ticketHeader(ticket),
      },
    );
  }

  deleteProjectSecret(
    id: string,
    name: string,
    env?: string,
    ticket?: string,
  ): Promise<{ name: string }> {
    return this.request(
      `/api/projects/${id}/secrets/${encodeURIComponent(name)}${envQuery(env)}`,
      {
        method: "DELETE",
        headers: ticketHeader(ticket),
      },
    );
  }

  deregisterProject(id: string): Promise<void> {
    return this.request(`/api/projects/${id}`, { method: "DELETE" });
  }

  startProject(
    id: string,
    roles: RoleStart[],
    requireApproval = false,
    prepare?: "yes" | "skip",
  ): Promise<{ team_id: string }> {
    return this.request(`/api/projects/${id}/start`, {
      method: "POST",
      body: JSON.stringify({
        roles,
        require_approval: requireApproval,
        prepare,
      }),
    });
  }

  updateEnvironmentPrepare(
    id: string,
    prepare: PrepareSetting,
  ): Promise<ProjectSummary> {
    return this.request(`/api/projects/${id}/environment`, {
      method: "PATCH",
      body: JSON.stringify({ prepare }),
    });
  }

  /** CUT-186: stop one project's team and builder; the names of what was stopped. */
  async killProject(id: string): Promise<Record<string, string[]>> {
    const result = await this.request<{ stopped: string[] }>(`/api/projects/${id}/kill`, {
      method: "POST",
    });
    return { [id]: result.stopped };
  }

  /** CUT-186: stop everything on every project; project id -> what was stopped. */
  async killAll(): Promise<Record<string, string[]>> {
    const result = await this.request<{ stopped: Record<string, string[]> }>("/api/kill-all", {
      method: "POST",
    });
    return result.stopped;
  }

  stopProject(id: string): Promise<{ status: string }> {
    return this.request(`/api/projects/${id}/stop`, { method: "POST" });
  }

  steerProject(
    id: string,
    role: string,
    text: string,
  ): Promise<{ status: string }> {
    return this.request(`/api/projects/${id}/steer`, {
      method: "POST",
      body: JSON.stringify({ role, text }),
    });
  }

  /** KAN-1711: `comment` is mandatory when `approved` is false (the daemon's own
   * `/approve` route rejects a comment-less rejection with a 400) and optional
   * otherwise. */
  approveProject(
    id: string,
    role: string,
    approved: boolean,
    comment?: string,
  ): Promise<{ status: string }> {
    return this.request(`/api/projects/${id}/approve`, {
      method: "POST",
      body: JSON.stringify({ role, approved, comment: comment ?? null }),
    });
  }

  /** Every pending request across the fleet (the rail badge and the Needs-you screen). */
  listRequests(): Promise<{ requests: NeedsYouRequest[] }> {
    return this.request("/api/requests");
  }

  listProjectRequests(
    id: string,
  ): Promise<{ pending: NeedsYouRequest[]; resolved: NeedsYouRequest[] }> {
    return this.request(`/api/projects/${id}/requests`);
  }

  /** `rule` is only for `allow_always`: the start of the command, which the daemon checks. `text`
   * is only for `answer`, a question's reply. A 409
   * means the request already ended another way; a 422's message says why a rule was refused. */
  answerRequest(
    projectId: string,
    requestId: string,
    answer: RequestAnswer,
    rule?: string[],
    text?: string,
  ): Promise<AnswerResult> {
    return this.request(
      `/api/projects/${projectId}/requests/${requestId}/answer`,
      {
        method: "POST",
        body: JSON.stringify({
          answer,
          ...(rule ? { rule } : {}),
          ...(text !== undefined ? { text } : {}),
        }),
      },
    );
  }
}
