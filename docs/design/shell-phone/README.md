# Shell tab on the phone: mockups (CUT-315, epic CUT-E30)

`mockups.html` shows five states of the Shell tab at 390 px, using only the `--md-sys-*` roles from
`frontend/src/theme-tokens.css`. Open it in a browser; no build step. Nothing here is built yet.

1. **Shell** with the command bar, a sticky Ctrl/Alt row and the key row.
2. **History and saved commands** sheet (CUT-317, CUT-325).
3. **Step-up prompt** before a shell opens (CUT-318): a passkey tap, with the reason it asks.
4. **Idle warning** 60 s before the idle close (CUT-318): the only text on the screen that counts down.
5. **Closed** after idle or the cap, saying which and that the tmux shell lives on (built in the
   `4408` close of CUT-318).

Decided 2026-12-14 (Jian): Ctrl and Alt stay armed until the next key, and a double-tap locks them until
tapped again (shown in state 1 as `Ctrl` armed and `Alt` locked). A saved command is pasted into the command bar and
waits for Enter; tapping it never runs it. The visual sign-off is still pending and does not block code (CUT-315).
