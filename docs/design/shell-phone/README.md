# Shell tab on the phone: mockups (CUT-315, epic CUT-E30)

`mockups.html` shows five states of the Shell tab at 390 px, using only the `--md-sys-*` roles from
`frontend/src/theme-tokens.css`. Open it in a browser; no build step. Nothing here is built yet.

1. **Shell** with the command bar, a sticky Ctrl/Alt row and the key row.
2. **History and saved commands** sheet (CUT-317, CUT-325).
3. **Step-up prompt** before a shell opens (CUT-318): a passkey tap, with the reason it asks.
4. **Idle warning** 60 s before the idle close (CUT-318): the only text on the screen that counts down.
5. **Closed** after idle or the cap, saying which and that the tmux shell lives on (built in the
   `4408` close of CUT-318).

Sign-off goes in a comment on CUT-315. Questions for the reviewer: is Ctrl/Alt sticky-until-next-key
(shown) or sticky-until-tapped-off? Should saved commands run on tap, or paste and wait for Enter (shown)?
