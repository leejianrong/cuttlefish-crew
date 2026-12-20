import { describe, expect, it } from "vitest";
import { pushRecent, spend, tapMod, toggleSaved, withMods } from "./shellbar";

describe("sticky modifiers", () => {
  it("arms on a tap, locks on a quick second tap, and a slow second tap clears", () => {
    expect(tapMod("off", 9999)).toBe("armed");
    expect(tapMod("armed", 100)).toBe("locked");
    expect(tapMod("armed", 2000)).toBe("off");
    expect(tapMod("locked", 100)).toBe("off");
  });

  it("spends an armed modifier on one key and keeps a locked one", () => {
    expect(spend("armed")).toBe("off");
    expect(spend("locked")).toBe("locked");
  });

  it("turns Ctrl plus a letter into the control byte and Alt into an Escape prefix", () => {
    expect(withMods("c", true, false)).toBe("\x03");
    expect(withMods("C", true, false)).toBe("\x03");
    expect(withMods("d", true, false)).toBe("\x04");
    expect(withMods("b", false, true)).toBe("\x1bb");
    expect(withMods("b", true, true)).toBe("\x1b\x02");
    expect(withMods("7", true, false)).toBe("7");
    expect(withMods("ls -la", true, true)).toBe("ls -la");
  });
});

describe("history and saved commands", () => {
  it("keeps the newest first without repeats and ignores blanks", () => {
    expect(pushRecent(["a", "b"], "b")).toEqual(["b", "a"]);
    expect(pushRecent(["a"], "  ")).toEqual(["a"]);
    expect(pushRecent(Array.from({ length: 50 }, (_, i) => `c${i}`), "new")).toHaveLength(50);
  });

  it("toggles a saved command", () => {
    expect(toggleSaved(["a"], "b")).toEqual(["a", "b"]);
    expect(toggleSaved(["a", "b"], "a")).toEqual(["b"]);
  });
});
