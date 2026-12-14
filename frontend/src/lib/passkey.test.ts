import { describe, expect, it } from "vitest";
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
