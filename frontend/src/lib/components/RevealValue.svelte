<script lang="ts">
  // A secret's value, hidden until a passkey tap, then shown for ten seconds (CUT-329).
  import type { FleetClient } from "../api";
  import { passkeysAvailable, shellTicket } from "../passkey";

  let {
    client,
    projectId,
    name,
    env,
  }: { client: FleetClient; projectId: string | null; name: string; env?: string } = $props();

  const SHOWN_FOR_S = 10;
  let value = $state<string | null>(null);
  let left = $state(0);
  let problem = $state<string | null>(null);
  let timer: ReturnType<typeof setInterval> | undefined;

  function hide() {
    clearInterval(timer);
    value = null;
  }

  async function show() {
    problem = null;
    try {
      const ticket = await shellTicket(client);
      value = (await client.revealSecret(projectId, name, env, ticket)).value;
      left = SHOWN_FOR_S;
      timer = setInterval(() => {
        left -= 1;
        if (left <= 0) hide();
      }, 1000);
    } catch (error) {
      problem = error instanceof Error ? error.message : "Could not show it.";
    }
  }

  $effect(() => () => clearInterval(timer));
</script>

{#if value !== null}
  <span class="shown mono" role="status">{value}</span>
  <button class="btn btn-text sm" type="button" onclick={hide}>Hide ({left})</button>
{:else}
  <span class="sealed" role="img" aria-label="Value hidden">••••••••••••</span>
  {#if passkeysAvailable()}
    <button class="btn btn-text sm" type="button" aria-label="Show {name}" onclick={show}>Show</button>
  {/if}
  {#if problem}<span class="body-small warn" role="alert">{problem}</span>{/if}
{/if}

<style>
  .shown {
    overflow-wrap: anywhere;
    background: var(--md-sys-color-tertiary-container);
    color: var(--md-sys-color-on-tertiary-container);
    border-radius: 6px;
    padding: 1px 6px;
  }
  .warn {
    color: var(--md-sys-color-error);
  }
</style>
