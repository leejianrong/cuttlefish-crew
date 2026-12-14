# ADR-0060: Outside apps reach the manager through daemon-side adapters whose tokens live in a scope no agent reads

- Status: Proposed, 2026-12-08, for Jian's decision (CUT-217; nothing is built; CUT-E27 holds the build)
- Date: 2026-12-08
- Deciders: Jian (to accept), development agent for CUT-217

## Context

`docs/plans/2026-10-31-autonomous-portfolio-vision.md` wants the manager to report to, and hear from, Slack,
Telegram, email, a calendar and Notion (CUT-218 to CUT-222). Each needs a token. Three things already exist and must
not be undone:

- The relay holds no project data and no secrets (ADR-0037, ADR-0043). A connector token there would be the first.
- A secret in the store is handed to every agent of its project, and a **shared** secret to every project's agents
  (`FleetDaemon.project_secret_names`). That is why the push notifier's URL is an environment setting and not a secret
  (`fleet/notifier.py`). A Slack token stored the ordinary way would reach every agent.
- What a manager may see is fixed by construction: `fleet/digest.py` builds one-line summaries from allowlisted typed
  fields, capped, and the episodic store redacts known secret values at write time (ADR-0004).

## Decision

1. **Outbound and inbound are different shapes.**
   - **Outbound** (a digest, a Needs you card, a limit) is a *sink*: a small `send(title, body)` adapter, the shape
     `notifier.py` already has. Telegram, Slack, email and Notion are four more sinks beside the webhook.
   - **Inbound** (a reply, a command) is a *channel*: the daemon **dials out** to fetch messages (Telegram long poll,
     Slack Socket Mode, IMAP). It never listens on a public port and the relay is not in the path.
2. **Tokens live in the daemon's secrets store under a reserved scope**, `connector:<name>`, which
   `project_secret_names` never includes. They are decrypted inside the adapter and nowhere else, as a local value, never
   a satay task argument or result (ADR-0006), never sent to the relay, never in a log line. The scope is edited with the
   same dashboard and CLI as any secret, and its reads belong in the secrets audit log (ADR-0058, in review).
3. **An inbound message is a person speaking through a paired identity, with a ceiling.** A channel is paired like a
   device (ADR-0039): the owner confirms it on the PC and names the sender it trusts (a chat id, a Slack user). A message
   from anyone else is dropped. Its tier is at most **Approve**: it can answer a Needs you card, steer, or ask for a
   digest. It cannot reach Terminal or Admin routes, and the never-allowed list holds as it does for every caller.
4. **What leaves is the digest, scrubbed again at send.** Every outbound text is built from the digest (CUT-150) or a
   card's title and project name, never from raw events, file contents, diffs or prompts. At send it is passed through
   the same `Redactor` the journal uses, cut to the adapter's size, and journaled as a `ConnectorSent(channel, chars)`
   event without its text.
5. **An agent's own connectors are a separate question** (CUT-223). They would be per project and opt-in, with the
   token leased as in ADR-0031 and not copied. That needs its own decision and is not made here.

## Consequences

- No new listener, no new relay protocol, and a stolen relay account exposes no connector token.
- A channel can only act as far as Approve, so a compromised Slack account can answer a permission card but cannot
  open a shell. It can still answer a permission card the owner would not have, which is the cost of replying from a
  phone; the owner's per-project list for the manager (CUT-255, in review) and the never-allowed list limit it.
- Every connector adds a dependency on a third party's API shape. Each adapter is tested against a fake, and a failure
  logs the exception class only, as the notifier does.
- Nothing is built yet. If this is accepted, CUT-218 (Telegram) goes first because it needs no public endpoint.

## Not decided

Whether replies may carry a free-text instruction to a builder (steer) from a channel, or only fixed answers. The first
build should allow fixed answers only and the owner can widen it after using it.
