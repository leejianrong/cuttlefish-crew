import { describe, expect, it, vi } from "vitest";
import {
  b64urlToBuffer,
  bufferToB64url,
  creationOptions,
  requestOptions,
} from "./passkey";

describe("passkey conversion", () => {
  it("round-trips base64url without padding", () => {
    const bytes = new Uint8Array([251, 255, 0, 1, 2]);
    const text = bufferToB64url(bytes.buffer);
    expect(text).toBe("-_8AAQI");
    expect(new Uint8Array(b64urlToBuffer(text))).toEqual(bytes);
  });

  it("turns the daemon's options into buffers", () => {
    const get = requestOptions({
      challenge: "AQID",
      allowCredentials: [{ id: "BAUG", type: "public-key" }],
    });
    expect(new Uint8Array(get.challenge as ArrayBuffer)).toEqual(
      new Uint8Array([1, 2, 3]),
    );
    const allowed = get.allowCredentials?.[0].id as ArrayBuffer;
    expect(new Uint8Array(allowed)).toEqual(new Uint8Array([4, 5, 6]));
    const make = creationOptions({
      challenge: "AQID",
      user: { id: "BAUG", name: "owner" },
    });
    expect(new Uint8Array(make.user.id as ArrayBuffer)).toEqual(
      new Uint8Array([4, 5, 6]),
    );
  });
});

describe("withPasskey", () => {
  it("runs the work again with a ticket only when the daemon asks for a passkey", async () => {
    const { withPasskey } = await import("./passkey");
    const { FleetApiError } = await import("./api");
    const credential = {
      id: "c",
      rawId: new Uint8Array([1]).buffer,
      type: "public-key",
      response: { clientDataJSON: new Uint8Array([1]).buffer, authenticatorData: new Uint8Array([1]).buffer, signature: new Uint8Array([1]).buffer },
      getClientExtensionResults: () => ({}),
    };
    vi.stubGlobal("navigator", { credentials: { get: async () => credential } });
    const client = {
      stepUpOptions: async () => ({ challenge: "AQ", allowCredentials: [] }),
      stepUpAssert: async () => ({ ticket: "T1" }),
    } as never;
    const calls: (string | undefined)[] = [];
    const work = async (ticket?: string) => {
      calls.push(ticket);
      if (!ticket) throw new FleetApiError(403, "Tap your passkey to do this.");
      return "done";
    };
    expect(await withPasskey(client, work)).toBe("done");
    expect(calls).toEqual([undefined, "T1"]);
    await expect(
      withPasskey(client, async () => {
        throw new FleetApiError(403, "This device is not allowed");
      }),
    ).rejects.toThrow("not allowed");
    vi.unstubAllGlobals();
  });
});
