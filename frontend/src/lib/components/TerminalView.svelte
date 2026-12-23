<script lang="ts">
  import { tick } from "svelte";
  import { Terminal } from "@xterm/xterm";
  import { FitAddon } from "@xterm/addon-fit";
  import "@xterm/xterm/css/xterm.css";
  import type { FleetClient } from "../api";
  import { enrolPasskey, passkeysAvailable, shellTicket } from "../passkey";
  import type { SocketLike } from "../relay";
  import {
    KEY_ROW,
    authMessage,
    TERMINAL_KINDS,
    describeClose,
    keepOpenMessage,
    resizeMessage,
    type CloseInfo,
    type TerminalKind,
  } from "../terminal";
  import { TERMINAL_COMMAND_NOTE } from "../agentsession";
  import {
    RECENT_KEY,
    SAVED_KEY,
    loadList,
    pushRecent,
    saveList,
    spend,
    tapMod,
    toggleSaved,
    withMods,
    type Mod,
  } from "../shellbar";
  import { keyboardOpen, screenHeight } from "../terminallayout";
  import {
    TERMINAL_THEME_CHOICES,
    ansiNames,
    appIsDark,
    loadTerminalTheme,
    resolveTerminalMode,
    saveTerminalTheme,
    type TerminalMode,
    type TerminalThemePreference,
  } from "../terminaltheme";

  let {
    client,
    projectId,
    active,
    terminalCommand = null,
  }: {
    client: FleetClient;
    projectId: string;
    active: boolean;
    terminalCommand?: string | null;
  } = $props();

  let host: HTMLDivElement | undefined = $state();
  let status = $state<"idle" | "connecting" | "connected" | "closed">("idle");
  let closed = $state<CloseInfo | null>(null);
  let closingSoon = $state(false);
  let starting = $state(false);
  // On a phone the screen is sized to the space left between the header and the bottom bar, so
  // the key row sits right under it instead of beneath the bar (CUT-98). Null means CSS decides.
  let panel: HTMLElement | undefined = $state();
  let bar: HTMLElement | undefined = $state();
  let keys: HTMLElement | undefined = $state();
  let screenPx = $state<number | null>(null);
  // The terminal's own light, dark or follow-the-app choice (CUT-169); dark unless the person chose.
  let themePref = $state<TerminalThemePreference>(loadTerminalTheme());
  let appDark = $state(appIsDark());
  let mode = $derived<TerminalMode>(resolveTerminalMode(themePref, appDark));

  let term: Terminal | null = null;
  let fit: FitAddon | null = null;
  let socket: SocketLike | null = null;
  let observer: ResizeObserver | null = null;
  let connectedFor = "";
  // Which terminal: the agent's session, or the person's own shell in the project folder (CUT-170).
  let kind = $state<TerminalKind>("agent");
  const encoder = new TextEncoder();
  const ANSI_KEYS = [
    "black", "red", "green", "yellow", "blue", "magenta", "cyan", "white",
    "brightBlack", "brightRed", "brightGreen", "brightYellow",
    "brightBlue", "brightMagenta", "brightCyan", "brightWhite",
  ] as const;

  function role(name: string, fallback: string): string {
    const value = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return value || fallback;
  }

  function xtermTheme(which: TerminalMode) {
    const name = (suffix: string) => `--term-${which}-${suffix}`;
    return {
      background: role(name("bg"), "#1d2426"),
      foreground: role(name("fg"), "#e4efef"),
      cursor: role(name("cursor"), "#7fd6dc"),
      cursorAccent: role(name("bg"), "#1d2426"),
      selectionBackground: role(name("selection"), "#3a5a5d"),
      ...Object.fromEntries(
        ansiNames(which).map((n, i) => [ANSI_KEYS[i], role(n, "")] as const).filter(([, v]) => v),
      ),
    };
  }

  function chooseKind(next: TerminalKind) {
    kind = next;
  }

  function chooseTheme(next: TerminalThemePreference) {
    themePref = next;
    saveTerminalTheme(next);
  }

  function ensureTerminal(): Terminal | null {
    if (term || !host) return term;
    term = new Terminal({
      cursorBlink: true,
      fontFamily: "'JetBrains Mono Variable', 'JetBrains Mono', ui-monospace, monospace",
      fontSize: 14,
      scrollback: 5000,
      theme: xtermTheme(mode),
    });
    fit = new FitAddon();
    term.loadAddon(fit);
    term.open(host);
    // A phone keyboard composes a typed letter and sends it later, so a sticky Ctrl or Alt would
    // wait for the next key. With one armed, take the composed letter now, send it with the
    // modifier, and keep xterm from sending the rest of that composition as well.
    const input = term.textarea;
    let spent = false;
    const swallow = (event: Event) => {
      if (spent) event.stopImmediatePropagation();
    };
    input?.addEventListener("input", swallow, true);
    input?.addEventListener(
      "compositionupdate",
      (event) => {
        if (spent) return swallow(event);
        const letter = event.data?.slice(-1);
        if (!letter || (ctrl === "off" && alt === "off")) return;
        event.stopImmediatePropagation();
        send(encoder.encode(withMods(letter, ctrl !== "off", alt !== "off")));
        ctrl = spend(ctrl);
        alt = spend(alt);
        spent = true;
      },
      true,
    );
    input?.addEventListener(
      "compositionend",
      (event) => {
        if (!spent) return;
        event.stopImmediatePropagation();
        spent = false;
        input.value = "";
      },
      true,
    );
    term.onData((data) => {
      send(encoder.encode(withMods(data, ctrl !== "off", alt !== "off")));
      if (data.length === 1) {
        ctrl = spend(ctrl);
        alt = spend(alt);
      }
    });
    observer = new ResizeObserver(() => refit());
    observer.observe(host);
    return term;
  }

  function refit() {
    if (!term || !fit || !active) return;
    try {
      fit.fit();
    } catch {
      return; // hidden or zero-sized: the next resize fits it
    }
    if (socket?.readyState === WebSocket.OPEN) socket.send(resizeMessage(term.cols, term.rows));
  }

  // On a phone the two switches fold behind one button, so the terminal starts higher.
  let optionsOpen = $state(false);
  async function toggleOptions() {
    optionsOpen = !optionsOpen;
    await tick();
    layout();
  }

  function layout() {
    if (!active || !panel || !window.matchMedia("(max-width: 640px)").matches) {
      screenPx = null;
      return;
    }
    const visible = window.visualViewport?.height ?? window.innerHeight;
    const typing = keyboardOpen(visible, window.innerHeight);
    // The panel starts at the top of the page when nothing above it is scrolled away.
    const top = panel.getBoundingClientRect().top + window.scrollY;
    const nav = document.getElementById("shell-nav")?.offsetHeight ?? 0;
    const chrome = (bar?.offsetHeight ?? 0) + (keys?.offsetHeight ?? 0) + 24;
    screenPx = screenHeight({ visible, layout: window.innerHeight, top, nav, chrome });
    // With a keyboard up, scroll the header away so the screen and the keys stay in view.
    if (typing) panel.scrollIntoView({ block: "start" });
  }

  function send(data: Uint8Array<ArrayBuffer>) {
    closingSoon = false;
    if (socket?.readyState === WebSocket.OPEN) socket.send(data);
  }

  function disconnect() {
    const current = socket;
    socket = null;
    if (current) {
      current.onclose = null;
      current.close();
    }
  }

  // A shell needs a passkey tap first (CUT-318). `enrol` shows the one-time setup when none exists.
  let enrol = $state(false);
  let enrolCode = $state("");
  let stepUpError = $state<string | null>(null);

  async function openShell() {
    stepUpError = null;
    closed = null;
    if (!passkeysAvailable()) {
      stepUpError =
        "A passkey needs an https page (for example Tailscale https) or localhost. This page is on plain http, so the shell stays closed.";
      status = "closed";
      return;
    }
    status = "connecting";
    try {
      const { registered, required } = await client.stepUpStatus();
      if (required && registered === 0) {
        enrol = true;
        status = "idle";
        return;
      }
      connect(required ? await shellTicket(client) : undefined);
    } catch (error) {
      stepUpError = error instanceof Error ? error.message : "The passkey was not accepted.";
      status = "closed";
    }
  }

  async function addFirstPasskey() {
    stepUpError = null;
    try {
      await enrolPasskey(client, { code: enrolCode });
      enrol = false;
      enrolCode = "";
      await openShell();
    } catch (error) {
      stepUpError = error instanceof Error ? error.message : "The passkey was not added.";
    }
  }

  function connect(ticket?: string) {
    const terminal = ensureTerminal();
    if (!terminal || !fit) return;
    disconnect();
    closed = null;
    status = "connecting";
    connectedFor = `${projectId}:${kind}`;
    terminal.reset();
    try {
      fit.fit();
    } catch {
      /* fitted on the first resize */
    }
    const ws = client.openTerminal(projectId);
    ws.binaryType = "arraybuffer";
    socket = ws;
    ws.onopen = () => ws.send(authMessage(client.token, terminal.cols, terminal.rows, kind, ticket));
    ws.onmessage = (event) => {
      if (typeof event.data === "string") {
        const type = (JSON.parse(event.data) as { type?: string }).type;
        if (type === "ready") {
          status = "connected";
          terminal.focus();
        } else if (type === "warning") closingSoon = true;
        return;
      }
      terminal.write(new Uint8Array(event.data as ArrayBuffer));
    };
    ws.onclose = (event) => {
      if (socket !== ws) return;
      socket = null;
      status = "closed";
      closingSoon = false;
      closed = describeClose(event.code, event.reason, kind);
    };
  }

  async function startSession() {
    starting = true;
    try {
      await client.startAgentSession(projectId);
      connect();
    } catch (error) {
      closed = {
        kind: "no-session",
        text: error instanceof Error ? error.message : "Could not start the agent session.",
      };
    } finally {
      starting = false;
    }
  }

  // Sticky Ctrl/Alt for a phone keyboard that has neither (CUT-317): a tap arms for the next
  // key, a quick second tap locks. History and saved commands live in this browser.
  let ctrl = $state<Mod>("off");
  let alt = $state<Mod>("off");
  let lastTap = 0;
  let recent = $state(loadList(RECENT_KEY));
  let saved = $state(loadList(SAVED_KEY));
  let draft = $state("");
  let listOpen = $state(false);

  function tap(which: "ctrl" | "alt") {
    const now = Date.now();
    const next = tapMod(which === "ctrl" ? ctrl : alt, now - lastTap);
    lastTap = now;
    if (which === "ctrl") ctrl = next;
    else alt = next;
    term?.focus();
  }

  function sendLine() {
    const line = draft.trim();
    if (!line) return;
    send(encoder.encode(line + "\r"));
    recent = pushRecent(recent, line);
    saveList(RECENT_KEY, recent);
    draft = "";
    listOpen = false;
  }

  function pick(command: string) {
    draft = command; // pasted, never run: Enter is the person's own
    listOpen = false;
  }

  function star(command: string) {
    saved = toggleSaved(saved, command);
    saveList(SAVED_KEY, saved);
  }

  function modLabel(name: string, state: Mod): string {
    return state === "locked" ? `${name} 🔒` : name;
  }

  function press(sequence: string) {
    send(encoder.encode(sequence));
    term?.focus();
  }

  // Connect when the tab is first shown, and again if it is shown for another project. A hidden
  // panel has no size to fit, so nothing is opened before then.
  $effect(() => {
    if (active && host && connectedFor !== `${projectId}:${kind}`) {
      if (kind === "shell") {
        connectedFor = `${projectId}:${kind}`;
        void openShell();
      } else connect();
    }
    else if (active) queueMicrotask(refit);
  });

  // Paint the palette again when the choice changes, and follow the app's own theme.
  $effect(() => {
    // Read first: with no terminal yet, a short-circuit would leave this effect tracking nothing.
    const palette = xtermTheme(mode);
    if (term) term.options.theme = palette;
  });

  $effect(() => {
    const follow = () => (appDark = appIsDark());
    const media = window.matchMedia("(prefers-color-scheme: dark)");
    media.addEventListener("change", follow);
    const watch = new MutationObserver(follow);
    watch.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
    return () => {
      media.removeEventListener("change", follow);
      watch.disconnect();
    };
  });

  // Size the screen when the tab is shown, and again when the window or the keyboard changes it.
  $effect(() => {
    if (!active) return;
    window.scrollTo({ top: 0 });
    layout();
    const again = () => layout();
    window.addEventListener("resize", again);
    window.visualViewport?.addEventListener("resize", again);
    return () => {
      window.removeEventListener("resize", again);
      window.visualViewport?.removeEventListener("resize", again);
    };
  });

  // After the sign-in dialog hands over a new client, a terminal that closed because its token was
  // refused, or because the daemon restarted under it, opens again by itself.
  // Read once on purpose: it is compared with the later value, not tracked.
  // svelte-ignore state_referenced_locally
  let lastClient = client;
  $effect(() => {
    if (client === lastClient) return;
    lastClient = client;
    if (active && (closed?.kind === "unauthorised" || closed?.kind === "lost")) {
      if (kind === "shell") void openShell();
      else connect();
    }
  });

  $effect(() => {
    return () => {
      disconnect();
      observer?.disconnect();
      term?.dispose();
      term = null;
      fit = null;
    };
  });
</script>

<section class="terminal" aria-labelledby="terminal-heading" bind:this={panel}>
  <div class="bar" bind:this={bar}>
    <h2 id="terminal-heading" class="title-medium">Terminal</h2>
    <button
      type="button"
      class="fold"
      aria-expanded={optionsOpen}
      aria-controls="terminal-options"
      onclick={toggleOptions}
    >
      Options
    </button>
    <span class="state body-small muted" role="status">
      {#if status === "connected" && kind === "shell"}Your shell, in the project folder
      {:else if status === "connected"}Connected to the agent's tmux session
      {:else if status === "connecting"}Connecting…
      {:else if status === "closed"}Not connected
      {/if}
    </span>
    <div class="opts" id="terminal-options" class:open={optionsOpen}>
      <div class="seg" role="group" aria-label="Which terminal">
        {#each TERMINAL_KINDS as choice (choice.id)}
          <button
            type="button"
            class:on={kind === choice.id}
            aria-pressed={kind === choice.id}
            onclick={() => chooseKind(choice.id)}
          >
            {choice.label}
          </button>
        {/each}
      </div>
      <div class="seg" role="group" aria-label="Terminal theme">
        {#each TERMINAL_THEME_CHOICES as choice (choice.id)}
          <button
            type="button"
            class:on={themePref === choice.id}
            aria-pressed={themePref === choice.id}
            onclick={() => chooseTheme(choice.id)}
          >
            {choice.label}
          </button>
        {/each}
      </div>
    </div>
  </div>

  {#if enrol}
    <div class="notice" data-testid="passkey-setup">
      <p class="body-medium">
        A shell needs a passkey. Enter the code printed in the terminal where
        <code>cuttlefish serve</code> runs, then confirm with your fingerprint, face or PIN.
      </p>
      <label class="field">
        <span class="field-label">Code from the PC</span>
        <input bind:value={enrolCode} autocomplete="off" spellcheck="false" />
      </label>
      <button class="btn btn-filled" disabled={!enrolCode.trim()} onclick={addFirstPasskey}>
        Add this device's passkey
      </button>
    </div>
  {/if}
  {#if stepUpError}
    <div class="notice" role="alert" data-testid="stepup-error">
      <p class="body-medium">{stepUpError}</p>
      <button class="btn btn-tonal" onclick={openShell}>Try again</button>
    </div>
  {/if}

  {#if closingSoon}
    <div class="notice" role="status" data-testid="idle-warning">
      <p class="body-medium">Closing soon: tap to keep it open.</p>
      <button
        class="btn btn-tonal"
        onclick={() => {
          socket?.send(keepOpenMessage());
          closingSoon = false;
        }}>Keep open</button>
    </div>
  {/if}

  {#if closed}
    <div class="notice" role="alert">
      <p class="body-medium">{closed.text}</p>
      {#if closed.kind === "no-session" && kind === "agent"}
        <button class="btn btn-filled" disabled={starting} onclick={startSession}>
          Start the agent session
        </button>
      {:else if closed.kind !== "unauthorised"}
        <button class="btn btn-tonal" onclick={() => (kind === "shell" ? openShell() : connect())}>
          {kind === "shell" ? "Open the shell again" : "Reconnect"}
        </button>
      {/if}
    </div>
  {/if}

  {#if kind === "agent" && terminalCommand}
    <p class="body-small muted shell-note" data-testid="terminal-command-note">
      Running <code>{terminalCommand}</code>. {TERMINAL_COMMAND_NOTE}
    </p>
  {/if}

  {#if kind === "shell"}
    <p class="body-small muted shell-note">
      Your login shell in the project folder, so your profile and sudo work. It starts from the
      agents' filtered environment with no project secrets, and needs no agent session. It keeps
      running when you close the tab.
    </p>
  {/if}

  <div
    class="screen"
    data-mode={mode}
    bind:this={host}
    data-testid="terminal-screen"
    style:height={screenPx === null ? undefined : `${screenPx}px`}
  ></div>

  <div class="keys" bind:this={keys} role="toolbar" aria-label="Keys a phone keyboard lacks">
    {#if kind === "shell"}
      <button
        type="button"
        class="key"
        class:on={ctrl !== "off"}
        aria-pressed={ctrl !== "off"}
        aria-label="Control, sticky: tap for the next key, double-tap to lock"
        onclick={() => tap("ctrl")}>{modLabel("Ctrl", ctrl)}</button
      >
      <button
        type="button"
        class="key"
        class:on={alt !== "off"}
        aria-pressed={alt !== "off"}
        aria-label="Alt, sticky: tap for the next key, double-tap to lock"
        onclick={() => tap("alt")}>{modLabel("Alt", alt)}</button
      >
    {/if}
    {#each KEY_ROW as key (key.label)}
      <button type="button" class="key" aria-label={key.aria} onclick={() => press(key.send)}>
        {key.label}
      </button>
    {/each}
  </div>

  {#if kind === "shell"}
    <form
      class="cmdbar"
      data-testid="command-bar"
      onsubmit={(e) => {
        e.preventDefault();
        sendLine();
      }}
    >
      <input
        class="mono"
        bind:value={draft}
        placeholder="Type a command"
        aria-label="Command to send to the shell"
        autocapitalize="off"
        autocomplete="off"
        autocorrect="off"
        spellcheck="false"
      />
      <button type="button" class="btn btn-text" onclick={() => (listOpen = !listOpen)}>
        History
      </button>
      <button type="submit" class="btn btn-filled" disabled={!draft.trim()}>Send</button>
    </form>
    {#if listOpen}
      <ul class="history" data-testid="command-history">
        {#each saved as command (command)}
          <li>
            <button type="button" class="pick mono" onclick={() => pick(command)}>{command}</button>
            <button type="button" class="star on" aria-label="Unsave {command}" onclick={() => star(command)}>★</button>
          </li>
        {/each}
        {#each recent.filter((c) => !saved.includes(c)) as command (command)}
          <li>
            <button type="button" class="pick mono" onclick={() => pick(command)}>{command}</button>
            <button type="button" class="star" aria-label="Save {command}" onclick={() => star(command)}>☆</button>
          </li>
        {/each}
        {#if saved.length === 0 && recent.length === 0}
          <li class="body-small muted">Nothing yet. Commands you send appear here.</li>
        {/if}
      </ul>
    {/if}
  {/if}
</section>

<style>
  .terminal {
    max-width: 72rem;
    margin: 1rem 0;
  }

  .bar {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: 0.75rem;
    flex-wrap: wrap;
    margin-bottom: 0.5rem;
  }

  .bar h2 {
    margin: 0;
  }

  /* Wide screens show both switches inline, state between them; the fold button is phone only. */
  .opts {
    display: contents;
  }

  .bar h2 {
    order: 0;
  }

  .opts > :first-child {
    order: 1;
  }

  .state {
    order: 2;
  }

  .opts > :last-child {
    order: 3;
  }

  .fold {
    display: none;
  }

  .shell-note {
    margin: 0 0 0.5rem;
  }

  .notice {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.75rem;
    flex-wrap: wrap;
    padding: 0.75rem 1rem;
    margin-bottom: 0.5rem;
    border-radius: var(--md-sys-shape-corner-medium, 12px);
    background: var(--md-sys-color-surface-container-high);
  }

  .notice p {
    margin: 0;
  }

  .screen {
    height: min(70vh, 40rem);
    min-height: 16rem;
    padding: 0.5rem;
    border-radius: var(--md-sys-shape-corner-medium, 12px);
    border: 1px solid transparent;
    overflow: hidden;
  }

  .screen[data-mode="dark"] {
    background: var(--term-dark-bg);
    border-color: var(--term-dark-border);
  }

  .screen[data-mode="light"] {
    background: var(--term-light-bg);
    border-color: var(--term-light-border);
  }

  .seg {
    display: inline-flex;
    border: 1px solid var(--md-sys-color-outline);
    border-radius: 1.25rem;
    overflow: hidden;
  }

  .seg button {
    min-height: 2.75rem;
    padding: 0 1rem;
    border: 0;
    background: transparent;
    color: var(--md-sys-color-on-surface);
    font: inherit;
    font-size: 0.8125rem;
    cursor: pointer;
  }

  .seg button.on {
    background: var(--md-sys-color-secondary-container);
    color: var(--md-sys-color-on-secondary-container);
    font-weight: 600;
  }

  .seg button:focus-visible {
    outline: 2px solid var(--md-sys-color-primary);
    outline-offset: -2px;
  }

  @media (max-width: 640px) {
    /* The screen is sized in script to what is left (see layout()); this is the fallback. */
    .screen {
      height: 52dvh;
      min-height: 7.5rem;
    }

    .terminal {
      margin: 0.25rem 0 0;
    }

    /* Height is what a phone's terminal needs most: the tab already says Terminal, and the
       shell's explanation is on a wide screen only. */
    .bar h2,
    .shell-note {
      display: none;
    }

    .bar {
      row-gap: 0.25rem;
      align-items: center;
      flex-wrap: wrap;
    }

    .fold {
      display: inline-flex;
      align-items: center;
      order: 0;
      min-height: 2.75rem;
      padding: 0 0.75rem;
      border: 1px solid var(--md-sys-color-outline);
      border-radius: 1.25rem;
      background: transparent;
      color: var(--md-sys-color-on-surface);
      font: inherit;
      font-size: 0.8125rem;
      cursor: pointer;
    }

    .fold[aria-expanded="true"] {
      background: var(--md-sys-color-secondary-container);
      color: var(--md-sys-color-on-secondary-container);
    }

    .fold:focus-visible {
      outline: 2px solid var(--md-sys-color-primary);
      outline-offset: 2px;
    }

    .state {
      order: 1;
    }

    .opts {
      display: none;
      order: 4;
      flex-basis: 100%;
      gap: 0.5rem;
      flex-wrap: wrap;
    }

    .opts.open {
      display: flex;
    }

    .opts > :first-child,
    .opts > :last-child {
      order: 0;
    }
  }

  .keys {
    display: flex;
    gap: 0.4rem;
    flex-wrap: wrap;
    margin-top: 0.5rem;
  }

  .key {
    min-width: 2.75rem;
    min-height: 2.75rem;
    padding: 0 0.75rem;
    border: 1px solid var(--md-sys-color-outline-variant);
    border-radius: var(--md-sys-shape-corner-small, 8px);
    background: var(--md-sys-color-surface-container);
    color: var(--md-sys-color-on-surface);
    font: inherit;
    cursor: pointer;
  }

  .key.on {
    background: var(--md-sys-color-primary);
    color: var(--md-sys-color-on-primary);
  }

  .cmdbar {
    display: flex;
    gap: 0.5rem;
    margin-top: 0.5rem;
    align-items: center;
  }

  .cmdbar input {
    flex: 1;
    min-width: 0;
    min-height: 2.75rem;
    padding: 0 0.75rem;
    border: 1px solid var(--md-sys-color-outline);
    border-radius: var(--md-sys-shape-corner-small, 8px);
    background: var(--md-sys-color-surface-container-lowest);
    color: var(--md-sys-color-on-surface);
    font-size: 16px; /* 16px or more, or iOS zooms the page on focus */
  }

  .cmdbar .btn {
    flex: none;
  }

  .history {
    list-style: none;
    margin: 0.5rem 0 0;
    padding: 0.25rem 0.5rem;
    max-height: 14rem;
    overflow-y: auto;
    border-radius: var(--md-sys-shape-corner-medium, 12px);
    background: var(--md-sys-color-surface-container-low);
  }

  .history li {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    border-bottom: 1px solid var(--md-sys-color-outline-variant);
  }

  .pick {
    flex: 1;
    min-height: 2.75rem;
    text-align: left;
    background: none;
    border: 0;
    color: var(--md-sys-color-on-surface);
    cursor: pointer;
    overflow-wrap: anywhere;
  }

  .star {
    min-width: 2.75rem;
    min-height: 2.75rem;
    background: none;
    border: 0;
    font-size: 1.25rem;
    color: var(--md-sys-color-on-surface-variant);
    cursor: pointer;
  }

  .star.on {
    color: var(--md-sys-color-primary);
  }

  .key:focus-visible {
    outline: 2px solid var(--md-sys-color-primary);
    outline-offset: 2px;
  }
</style>
