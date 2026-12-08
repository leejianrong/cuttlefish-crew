<script lang="ts">
  import {
    refusal,
    type AccessLevel,
    type BuiltinRole,
    type FleetClient,
    type LimitInfo,
    type LimitValues,
    type ProjectSummary,
    type RoleDefinition,
    type TeamTemplate,
  } from "../api";
  import {
    addableBuiltins,
    ACP_LOGIN_NOTE,
    builtinByName,
    canReset,
    isDefaultPrompt,
    removeRole,
    replaceRole,
    resetRole,
    roleFromBuiltin,
    roleNameProblem,
    sameGrants,
    toggleGrant,
  } from "../team";
  import { mergeLabel, teamBranch, type TeamBranch } from "../teambranch";
  import { clearDraft, loadDraft, saveDraft } from "../drafts";
  import { overrideCount, sameLimits } from "../limits";
  import Icon from "./Icon.svelte";
  import LimitsEditor from "./LimitsEditor.svelte";

  let {
    client,
    project,
    onChanged,
    onDirtyChange,
  }: {
    client: FleetClient;
    project: ProjectSummary;
    onChanged: () => Promise<void>;
    /** Whether any role or limits edit is unsaved, for the page's leave-page warning. */
    onDirtyChange?: (dirty: boolean) => void;
  } = $props();

  const BACKENDS = [
    { value: "", label: "Project default" },
    { value: "kopicode", label: "kopicode" },
    { value: "claude-code", label: "Claude Code" },
    { value: "codex", label: "Codex" },
    { value: "acp", label: "ACP agent" },
  ];
  const ACCESS: { value: string; label: string }[] = [
    { value: "", label: "Project default" },
    { value: "ask-first", label: "Ask first" },
    { value: "standard", label: "Standard" },
    { value: "auto", label: "Auto" },
    { value: "read-only", label: "Read-only" },
  ];

  let limitCatalog = $state<LimitInfo[]>([]);
  // The project's own and shared secret names a role can be limited to (never values).
  let secretNames = $state<string[]>([]);
  $effect(() => {
    client.listProjectSecrets(project.id).then(
      (list) =>
        (secretNames = [...new Set([...list.project, ...list.shared].filter((row) => row.kind === "secret").map((row) => row.name))].sort()),
      () => (secretNames = []),
    );
  });
  // The project's own limits being edited, and a counter that re-creates the editors when the
  // values change from outside them (a save, a discard, another role).
  const ownLimits = (): LimitValues => ({ ...project.limits });
  // Unsaved edits survive leaving the project and coming back (lib/drafts.ts).
  type Kept = { roles: Record<string, RoleDefinition>; limits: LimitValues | null };
  const kept = () => loadDraft<Kept>(project.id, "team");
  let projectLimits = $state<LimitValues>(kept()?.limits ?? ownLimits());
  let limitsReset = $state(0);
  let savingLimits = $state(false);
  let limitsInvalid = $state(false);
  let roleLimitsInvalid = $state(false);
  let limitsError = $state<string | null>(null);
  let limitsNotice = $state<string | null>(null);
  const limitsDirty = $derived(!sameLimits(projectLimits, project.limits));
  // A box holding something that cannot be saved keeps Save off (the stored value is the last valid one).
  const limitsSavable = $derived(limitsDirty && !limitsInvalid);

  // The last team's branch and each role's merge result (CUT-239). Re-read when a role's state
  // changes, since a merge is reported at the end of a round. A failure leaves the card out.
  let branch = $state<TeamBranch | null>(null);
  $effect(() => {
    void project.last_team_id;
    void JSON.stringify(project.status);
    let live = true;
    client
      .getEvents(project.id)
      .then(({ events }) => {
        if (live) branch = teamBranch(events);
      })
      .catch(() => {});
    return () => (live = false);
  });

  let builtins = $state<BuiltinRole[]>([]);
  let templates = $state<TeamTemplate[]>([]);
  let loadError = $state<string | null>(null);

  const firstRole = () => project.roles[0]?.name ?? null;
  let selectedName = $state<string | null>(firstRole());
  // Edits in progress, one per role, so moving to another role never loses them.
  let drafts = $state<Record<string, RoleDefinition>>({ ...kept()?.roles });
  let adding = $state(false);
  let newName = $state("");
  let confirmTemplate = $state<string | null>(null);
  let confirmingRemove = $state(false);
  let saving = $state(false);
  let error = $state<string | null>(null);
  let notice = $state<string | null>(null);

  const selected = $derived(project.roles.find((role) => role.name === selectedName) ?? null);
  const draft = $derived(selected ? (drafts[selected.name] ?? selected) : null);
  const dirty = $derived(selected !== null && differs(draft, selected));

  function differs(a: RoleDefinition | null, b: RoleDefinition | null): boolean {
    if (!a || !b) return false;
    return (
      a.persona !== b.persona ||
      (a.backend ?? null) !== (b.backend ?? null) ||
      (a.access ?? null) !== (b.access ?? null) ||
      !sameLimits(a.limits, b.limits) ||
      !sameGrants(a.secrets, b.secrets)
    );
  }

  function isEdited(role: RoleDefinition): boolean {
    return differs(drafts[role.name] ?? role, role);
  }

  // Keep what differs from what is saved; drop it when it is saved, discarded or edited back.
  const anyEdited = $derived(project.roles.some(isEdited) || limitsDirty);
  $effect(() => onDirtyChange?.(anyEdited));
  $effect(() => {
    if (!anyEdited) return clearDraft(project.id, "team");
    const roles: Record<string, RoleDefinition> = {};
    for (const role of project.roles) if (isEdited(role)) roles[role.name] = $state.snapshot(drafts[role.name]);
    saveDraft(project.id, "team", {
      roles,
      limits: limitsDirty ? $state.snapshot(projectLimits) : null,
    });
  });

  function edit(patch: Partial<RoleDefinition>) {
    if (!selected || !draft) return;
    drafts[selected.name] = { ...draft, ...patch };
  }

  function discard() {
    if (selected) delete drafts[selected.name];
    limitsReset += 1;
  }

  async function saveProjectLimits() {
    savingLimits = true;
    limitsError = null;
    limitsNotice = null;
    try {
      await client.updateLimits(project.id, projectLimits);
      await onChanged();
      limitsNotice = "Saved. A team already running keeps the values it started with.";
    } catch (caught) {
      limitsError =
        refusal(caught) ?? "Couldn't save that. Check that the daemon is still running, then try again.";
    } finally {
      savingLimits = false;
    }
  }

  function discardProjectLimits() {
    projectLimits = ownLimits();
    limitsReset += 1;
    limitsError = null;
    limitsNotice = null;
  }
  const addable = $derived(addableBuiltins(project.roles, builtins));
  const newNameProblem = $derived(newName ? roleNameProblem(newName, project.roles) : null);

  $effect(() => {
    Promise.all([client.listBuiltinRoles(), client.listTemplates(), client.listLimits()]).then(
      ([roleResult, templateResult, limitResult]) => {
        builtins = roleResult.roles;
        templates = templateResult.templates;
        limitCatalog = limitResult.limits;
      },
      () => (loadError = "Couldn't load the built-in roles. Check that the daemon is still running."),
    );
  });

  function select(name: string) {
    selectedName = name;
    limitsReset += 1;
    confirmingRemove = false;
    error = null;
    notice = null;
  }

  async function write(roles: RoleDefinition[], message: string) {
    saving = true;
    error = null;
    notice = null;
    try {
      await client.updateRoles(project.id, roles);
      await onChanged();
      notice = message;
      return true;
    } catch (caught) {
      error =
        refusal(caught) ?? "Couldn't save that. Check that the daemon is still running, then try again.";
      return false;
    } finally {
      saving = false;
    }
  }

  async function saveRole() {
    if (!draft || !selected) return;
    const name = selected.name;
    const ok = await write(replaceRole(project.roles, name, draft), `Saved ${name}.`);
    if (ok) {
      delete drafts[name];
      limitsReset += 1;
    }
  }

  function resetDraft() {
    if (draft) edit(resetRole(draft, builtins));
  }

  async function addBuiltin(name: string) {
    const builtin = builtinByName(builtins, name);
    if (!builtin) return;
    const ok = await write([...project.roles, roleFromBuiltin(builtin)], `Added ${name}.`);
    if (ok) {
      adding = false;
      selectedName = name;
    }
  }

  async function addCustom(event: SubmitEvent) {
    event.preventDefault();
    const name = newName.trim();
    if (roleNameProblem(name, project.roles) !== null) return;
    const ok = await write(
      [...project.roles, { name, persona: "", backend: null, access: null }],
      `Added ${name}.`,
    );
    if (ok) {
      newName = "";
      adding = false;
      selectedName = name;
    }
  }

  async function remove() {
    if (!selected) return;
    const name = selected.name;
    const remaining = removeRole(project.roles, name);
    const ok = await write(remaining, `Removed ${name}.`);
    if (ok) {
      delete drafts[name];
      confirmingRemove = false;
      selectedName = remaining[0]?.name ?? null;
    }
  }

  async function applyTemplate(name: string) {
    const template = templates.find((entry) => entry.name === name);
    if (!template) return;
    const roles = template.roles
      .map((roleName) => builtinByName(builtins, roleName))
      .filter((builtin): builtin is BuiltinRole => builtin !== undefined)
      .map(roleFromBuiltin);
    const ok = await write(roles, `Team replaced with ${template.title}.`);
    if (ok) {
      confirmTemplate = null;
      drafts = {};
      selectedName = roles[0]?.name ?? null;
    }
  }

  function field(event: Event): string {
    return (event.currentTarget as HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement)
      .value;
  }
</script>

<div class="team">
  {#if project.running}
    <p class="banner" role="status">
      A team is running. Changes apply the next time you start it, not to the one running now.
    </p>
  {/if}
  {#if loadError}
    <p class="error" role="alert">{loadError}</p>
  {/if}

  {#if branch}
    <section aria-labelledby="branch-heading">
      <h2 id="branch-heading" class="title-large">The team's branch</h2>
      <p class="body-medium muted">
        The last team's work is on <code class="mono">{branch.branch}</code>, not in your checkout. Merge it, or open a
        pull request from it.
      </p>
      <ul class="merges">
        {#each branch.roles as role (role.role)}
          <li class="card filled merge" class:conflict={role.status === "conflict"}>
            <div class="merge-head">
              <span class="title-medium">{role.role}</span>
              <span
                class="tag"
                class:primary={role.status === "merged"}
                class:error={role.status === "conflict"}
              >
                {mergeLabel(role.status)}
              </span>
            </div>
            <code class="mono body-small branch-name">{role.branch}</code>
            {#if role.status === "conflict"}
              <p class="body-small" role="status">
                Its changes clash with the team branch{role.files.length ? " in" : ""}
                {#each role.files as file, i (file)}<code class="mono">{file}</code>{i < role.files.length - 1 ? ", " : ""}{/each}.
                cuttlefish did not resolve it. Its work is safe on its own branch.
              </p>
            {/if}
          </li>
        {/each}
      </ul>
    </section>
  {/if}

  <section aria-labelledby="templates-heading">
    <h2 id="templates-heading" class="title-large">Start from a template</h2>
    <p class="body-medium muted">Replaces this project's roles, including any prompt you edited.</p>
    <div class="templates">
      {#each templates as template (template.name)}
        <div class="card filled template">
          <span class="title-medium">{template.title}</span>
          <span class="body-small muted">{template.summary}</span>
          <div class="tags">
            {#each template.roles as role (role)}<span class="tag">{role}</span>{/each}
          </div>
          {#if confirmTemplate === template.name}
            <div class="confirm" role="alert">
              <span class="body-small">Replace the current team?</span>
              <button class="btn btn-danger sm" disabled={saving} onclick={() => applyTemplate(template.name)}>
                Replace
              </button>
              <button class="btn btn-text sm" onclick={() => (confirmTemplate = null)}>Keep mine</button>
            </div>
          {:else}
            <button class="btn btn-outlined sm" onclick={() => (confirmTemplate = template.name)}>
              Use this team
            </button>
          {/if}
        </div>
      {/each}
    </div>
  </section>

  <section aria-labelledby="roles-heading">
    <div class="heading-row">
      <h2 id="roles-heading" class="title-large">Roles</h2>
      {#if notice}<span class="body-small muted" role="status">{notice}</span>{/if}
    </div>
    <div class="roles">
      <div class="list">
        {#each project.roles as role (role.name)}
          <button
            type="button"
            class="item role-item"
            class:selected={role.name === selectedName}
            aria-pressed={role.name === selectedName}
            onclick={() => select(role.name)}
          >
            <span class="role-text">
              <span class="title-medium">{role.name}</span>
              <span class="body-small">
                {builtinByName(builtins, role.name)?.summary ?? "Custom role"}
              </span>
            </span>
            {#if isEdited(role)}<span class="tag attn">Unsaved</span>{/if}
            {#if role.access === "read-only"}<span class="tag primary">Read-only</span>{/if}
          </button>
        {:else}
          <p class="body-medium muted">No roles yet. Add one below or use a template above.</p>
        {/each}

        {#if adding}
          <div class="add-panel card filled">
            {#if addable.length > 0}
              <span class="label-medium muted">Built-in roles</span>
              <div class="tags">
                {#each addable as builtin (builtin.name)}
                  <button class="chip" disabled={saving} onclick={() => addBuiltin(builtin.name)}>
                    <Icon name="plus" size={16} />{builtin.name}
                  </button>
                {/each}
              </div>
            {/if}
            <form class="custom" onsubmit={addCustom}>
              <label class="field">
                <span class="field-label">Or name a custom role</span>
                <input bind:value={newName} placeholder="poet" spellcheck="false" />
              </label>
              <button class="btn btn-tonal" type="submit" disabled={!newName.trim() || newNameProblem !== null || saving}>
                Add
              </button>
            </form>
            {#if newNameProblem === "duplicate"}
              <p class="body-small error">A role with that name is already on the team.</p>
            {/if}
            <button class="btn btn-text sm" onclick={() => (adding = false)}>Close</button>
          </div>
        {:else}
          <button class="btn btn-text has-icon" onclick={() => (adding = true)}>
            <Icon name="plus" size={18} />Add a role
          </button>
        {/if}
      </div>

      {#if draft && selected}
        <div class="card editor">
          <div class="editor-head">
            <h3 class="title-large">{selected.name}</h3>
            {#if dirty}
              <span class="tag attn">Unsaved changes</span>
            {:else if isDefaultPrompt(draft, builtins)}
              <span class="tag primary">Default prompt</span>
            {:else if builtinByName(builtins, selected.name)}
              <span class="tag">Edited</span>
            {/if}
            <button
              class="btn btn-text sm reset"
              disabled={!canReset(draft, builtins)}
              title="Puts the built-in prompt and permissions back in the editor. Press Save role to keep it."
              onclick={resetDraft}
            >
              <Icon name="refresh" size={16} />Reset to default
            </button>
          </div>

          <div class="selects">
            <label class="field">
              <span class="field-label">Agent</span>
              <select
                value={draft.backend ?? ""}
                onchange={(event) => edit({ backend: field(event) || null })}
              >
                {#each BACKENDS as option (option.value)}
                  <option value={option.value}>{option.label}</option>
                {/each}
              </select>
            </label>
            <label class="field">
              <span class="field-label">Permissions</span>
              <select
                value={draft.access ?? ""}
                onchange={(event) => edit({ access: (field(event) || null) as AccessLevel | null })}
              >
                {#each ACCESS as option (option.value)}
                  <option value={option.value}>{option.label}</option>
                {/each}
              </select>
            </label>
          </div>
          {#if draft.backend === "acp"}
            <p class="body-small muted" data-testid="acp-login-note">{ACP_LOGIN_NOTE}</p>
          {/if}
          {#if draft.access === "read-only"}
            <p class="body-small muted">
              Read-only limits the shell to looking around. It also stops edits on Claude Code and
              Codex, but not on kopicode.
            </p>
          {/if}

          {#if secretNames.length > 0}
            <details class="role-limits" open={draft.secrets != null} data-testid="role-secrets">
              <summary class="title-small">
                Secrets for {selected.name}
                <span class="body-small muted">
                  {draft.secrets == null
                    ? "every secret the project has"
                    : `${draft.secrets.length} of ${secretNames.length} granted`}
                </span>
              </summary>
              <div class="grants">
              <label class="check">
                <input
                  type="checkbox"
                  checked={draft.secrets == null}
                  onchange={() => edit({ secrets: draft.secrets == null ? [] : null })}
                />
                Every secret the project has
              </label>
              {#if draft.secrets != null}
                {#each secretNames as name (name)}
                  <label class="check">
                    <input
                      type="checkbox"
                      checked={draft.secrets.includes(name)}
                      onchange={() => edit({ secrets: toggleGrant(draft.secrets ?? [], name) })}
                    />
                    <span class="mono">{name}</span>
                  </label>
                {/each}
                {@const refused = secretNames.filter((name) => !draft.secrets?.includes(name))}
                {#if refused.length > 0}
                  <p class="body-small muted" data-testid="role-secrets-refused">
                    Refused to {selected.name}: <span class="mono">{refused.join(", ")}</span>. Its
                    agent never receives them. Applies from the next start.
                  </p>
                {/if}
              {/if}
              </div>
            </details>
          {/if}

          {#if limitCatalog.length > 0}
            <details class="role-limits" open={overrideCount(draft.limits) > 0}>
              <summary class="title-small">
                Limits for {selected.name}
                <span class="body-small muted">
                  {overrideCount(draft.limits) > 0
                    ? `${overrideCount(draft.limits)} set here`
                    : "using the project's"}
                </span>
              </summary>
              {#key `${selected.name}:${limitsReset}`}
                <LimitsEditor
                  catalog={limitCatalog}
                  values={draft.limits ?? {}}
                  inherited={project.limits}
                  inheritedFrom="the project"
                  idPrefix="role-limit"
                  onChange={(next) => edit({ limits: next })}
                  onProblem={(has) => (roleLimitsInvalid = has)}
                />
              {/key}
            </details>
          {/if}

          <label class="field prompt">
            <span class="field-label">Prompt</span>
            <textarea
              rows="12"
              value={draft.persona}
              oninput={(event) => edit({ persona: field(event) })}
            ></textarea>
          </label>

          {#if error}<p class="body-small error" role="alert">{error}</p>{/if}
          <div class="editor-actions">
            {#if confirmingRemove}
              <span class="body-small" role="alert">Remove {selected.name} from this project?</span>
              <button class="btn btn-danger sm" disabled={saving} onclick={remove}>Remove</button>
              <button class="btn btn-text sm" onclick={() => (confirmingRemove = false)}>Keep it</button>
            {:else}
              <button class="btn btn-danger-text" disabled={saving} onclick={() => (confirmingRemove = true)}>
                <Icon name="trash" size={18} />Remove role
              </button>
            {/if}
            <span class="grow"></span>
            <button class="btn btn-text" disabled={!dirty || saving} onclick={discard}>
              Discard changes
            </button>
            <button class="btn btn-filled" disabled={!dirty || saving || roleLimitsInvalid} onclick={saveRole}>
              {saving ? "Saving…" : "Save role"}
            </button>
          </div>
          <p class="body-small muted">
            The agent also reads the project's own instructions file (CLAUDE.md or AGENTS.md) if it
            has one.
          </p>
        </div>
      {/if}
    </div>
  </section>

  {#if limitCatalog.length > 0}
    <section aria-labelledby="limits-heading">
      <div class="heading-row">
        <h2 id="limits-heading" class="title-large">Limits for this project</h2>
        {#if limitsNotice}<span class="body-small muted" role="status">{limitsNotice}</span>{/if}
      </div>
      <p class="body-medium muted">
        How much room a round gets and how long a role runs on its own before it stops or is held for
        you. A role can override any of these in its own editor above. Blank uses the daemon's
        setting. They apply to kopicode; Claude Code and Codex have no such controls.
      </p>
      <div class="card filled limits-card">
        {#key limitsReset}
          <LimitsEditor
            catalog={limitCatalog}
            values={projectLimits}
            inheritedFrom="the daemon's settings"
            idPrefix="project-limit"
            onChange={(next) => (projectLimits = next)}
            onProblem={(has) => (limitsInvalid = has)}
          />
        {/key}
        {#if limitsError}<p class="body-small error" role="alert">{limitsError}</p>{/if}
        <div class="editor-actions">
          <span class="grow"></span>
          <button class="btn btn-text" disabled={!limitsDirty || savingLimits} onclick={discardProjectLimits}>
            Discard changes
          </button>
          <button class="btn btn-filled" disabled={!limitsSavable || savingLimits} onclick={saveProjectLimits}>
            {savingLimits ? "Saving…" : "Save limits"}
          </button>
        </div>
      </div>
    </section>
  {/if}
</div>

<style>
  .team {
    display: flex;
    flex-direction: column;
    gap: 1.75rem;
  }

  section {
    display: flex;
    flex-direction: column;
    gap: 0.75rem;
  }

  h2,
  h3,
  p {
    margin: 0;
  }

  .banner {
    padding: 10px 14px;
    border-radius: var(--md-sys-shape-corner-small);
    background: var(--md-sys-color-attention-container);
    color: var(--md-sys-color-on-attention-container);
    font-size: 0.875rem;
  }

  .error {
    color: var(--md-sys-color-error);
  }

  .merges {
    list-style: none;
    margin: 0;
    padding: 0;
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(14rem, 1fr));
    gap: 12px;
  }

  .merge {
    padding: 16px;
    display: flex;
    flex-direction: column;
    gap: 8px;
    min-width: 0;
  }

  .merge.conflict {
    outline: 2px solid var(--md-sys-color-error);
    outline-offset: -2px;
  }

  .merge-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }

  .branch-name {
    overflow-wrap: anywhere;
    color: var(--md-sys-color-on-surface-variant);
  }

  .heading-row {
    display: flex;
    align-items: baseline;
    gap: 1rem;
  }

  .templates {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(14rem, 1fr));
    gap: 12px;
  }

  .template {
    padding: 16px;
    display: flex;
    flex-direction: column;
    gap: 8px;
    align-items: flex-start;
  }

  .tags {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
  }

  .confirm {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }

  .roles {
    display: grid;
    grid-template-columns: 20rem minmax(0, 1fr);
    gap: 1.5rem;
    align-items: start;
  }

  .list {
    display: flex;
    flex-direction: column;
    gap: 4px;
  }

  .role-item {
    min-height: 64px;
  }

  .role-text {
    display: flex;
    flex-direction: column;
    flex: 1;
    min-width: 0;
  }

  .add-panel {
    padding: 14px;
    display: flex;
    flex-direction: column;
    gap: 10px;
    align-items: flex-start;
  }

  .custom {
    display: flex;
    gap: 10px;
    align-items: center;
    width: 100%;
  }

  .custom .field {
    flex: 1;
    min-width: 0;
  }

  .add-panel :global(.field-label) {
    background: var(--md-sys-color-surface-container-low);
  }

  .editor {
    padding: 24px;
    display: flex;
    flex-direction: column;
    gap: 1.25rem;
  }

  .editor-head {
    display: flex;
    align-items: center;
    gap: 12px;
    flex-wrap: wrap;
  }

  .editor-head h3 {
    flex: 1;
  }

  .reset {
    gap: 6px;
  }

  .selects {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 1rem;
  }

  .editor :global(.field-label) {
    background: var(--md-sys-color-surface-container-lowest);
  }

  .role-limits {
    border: 1px solid var(--md-sys-color-outline-variant);
    border-radius: var(--md-sys-shape-corner-small);
    padding: 12px 16px;
  }

  .role-limits[open] {
    display: flex;
    flex-direction: column;
    gap: 1rem;
  }

  .grants {
    display: flex;
    flex-direction: column;
    gap: 4px;
    margin-top: 8px;
  }

  .grants .check {
    display: flex;
    align-items: center;
    gap: 8px;
  }

  .role-limits summary {
    cursor: pointer;
    display: flex;
    align-items: baseline;
    gap: 12px;
  }

  .limits-card {
    padding: 24px;
    display: flex;
    flex-direction: column;
    gap: 1.25rem;
  }

  .prompt textarea {
    line-height: 1.5rem;
    font-size: 0.875rem;
  }

  .editor-actions {
    display: flex;
    gap: 8px;
    align-items: center;
    flex-wrap: wrap;
  }

  .grow {
    flex: 1;
  }

  @media (max-width: 900px) {
    .roles {
      grid-template-columns: minmax(0, 1fr);
    }

    .selects {
      grid-template-columns: minmax(0, 1fr);
    }
  }
</style>
