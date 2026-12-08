# ADR-0059: The shell on the phone is a login shell started from the filtered environment

- Status: Accepted
- Date: 2026-12-08
- Deciders: Jian (card CUT-316, epic CUT-E30), development agent

## Context

Agents refuse `sudo` and other risky commands, and Jian needs his own terminal on the PC from his phone for those.
The Terminal tab already opens his shell in the project folder inside tmux (CUT-170, ADR-0035), so it survives a
dropped connection. That shell ran as a plain `$SHELL` on the agent's allowlisted environment (ADR-0029), so his
profile never ran and his own `PATH` additions and tools were missing.

## Decision

The shell starts as `$SHELL -l`. It is still launched with `env -i` and the allowlisted environment, so the daemon's
variables (`CUTTLEFISH_SECRETS_KEY`, relay and hook tokens, model keys) never reach it. The login shell then loads
`/etc/profile` and the owner's profile, which is where the owner's own variables and `PATH` belong. `sudo` works
because tmux gives the shell a real terminal; whether it is allowed is the PC's sudoers, not cuttlefish.

The shell stays in the Terminal tier. It opens only behind the step-up, idle close and session cap of CUT-318.

## Consequences

- A profile that exports a secret hands that secret to the shell. That is the owner's own file and is accepted.
- No second shell route exists; the CUT-122 work reuses `kind="shell"`.
