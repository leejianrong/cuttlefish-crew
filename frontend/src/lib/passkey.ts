// The passkey step-up before a shell opens (CUT-318). The daemon speaks WebAuthn JSON with
// base64url fields; the browser wants buffers. Pure conversion lives here so it can be unit-tested.

import { FleetApiError, type FleetClient } from "./api";

type Json = Record<string, unknown>;

export function b64urlToBuffer(text: string): ArrayBuffer {
  const padded = text
    .replace(/-/g, "+")
    .replace(/_/g, "/")
    .padEnd(Math.ceil(text.length / 4) * 4, "=");
  const bytes = Uint8Array.from(atob(padded), (c) => c.charCodeAt(0));
  return bytes.buffer;
}

export function bufferToB64url(buffer: ArrayBuffer): string {
  let text = "";
  for (const byte of new Uint8Array(buffer)) text += String.fromCharCode(byte);
  return btoa(text).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

type Descriptor = Json & { id: string };

function descriptors(list: unknown): Json[] | undefined {
  return Array.isArray(list)
    ? (list as Descriptor[]).map((d) => ({ ...d, id: b64urlToBuffer(d.id) }))
    : undefined;
}

/** The options the daemon sent, with the base64url fields turned into buffers. */
export function creationOptions(
  options: Json,
): PublicKeyCredentialCreationOptions {
  const user = options.user as Descriptor;
  return {
    ...options,
    challenge: b64urlToBuffer(options.challenge as string),
    user: { ...user, id: b64urlToBuffer(user.id) },
    excludeCredentials: descriptors(options.excludeCredentials),
  } as unknown as PublicKeyCredentialCreationOptions;
}

export function requestOptions(
  options: Json,
): PublicKeyCredentialRequestOptions {
  return {
    ...options,
    challenge: b64urlToBuffer(options.challenge as string),
    allowCredentials: descriptors(options.allowCredentials),
  } as unknown as PublicKeyCredentialRequestOptions;
}

/** A credential the browser made, as the JSON the daemon verifies. */
export function credentialJson(credential: PublicKeyCredential): Json {
  const response = credential.response as AuthenticatorAttestationResponse &
    AuthenticatorAssertionResponse;
  const out: Json = { clientDataJSON: bufferToB64url(response.clientDataJSON) };
  if (response.attestationObject)
    out.attestationObject = bufferToB64url(response.attestationObject);
  if (response.authenticatorData) {
    out.authenticatorData = bufferToB64url(response.authenticatorData);
    out.signature = bufferToB64url(response.signature);
  }
  return {
    id: credential.id,
    rawId: bufferToB64url(credential.rawId),
    type: credential.type,
    response: out,
    clientExtensionResults: credential.getClientExtensionResults(),
  };
}

export function passkeysAvailable(): boolean {
  return (
    typeof window !== "undefined" &&
    window.isSecureContext &&
    "credentials" in navigator
  );
}

/** Tap a registered passkey; returns the one-minute ticket the shell's first message carries. */
export async function shellTicket(client: FleetClient): Promise<string> {
  const options = await client.stepUpOptions();
  const credential = (await navigator.credentials.get({
    publicKey: requestOptions(options),
  })) as PublicKeyCredential | null;
  if (!credential) throw new Error("No passkey was chosen.");
  return (await client.stepUpAssert(credentialJson(credential))).ticket;
}

/** Register a passkey: the first needs `code` (printed on the PC), later ones a fresh `ticket`. */
export async function enrolPasskey(
  client: FleetClient,
  proof: { code?: string; ticket?: string },
): Promise<void> {
  const options = await client.stepUpRegisterOptions(proof);
  const credential = (await navigator.credentials.create({
    publicKey: creationOptions(options),
  })) as PublicKeyCredential | null;
  if (!credential) throw new Error("No passkey was made.");
  await client.stepUpRegister(credentialJson(credential), "this device");
}

/** Run `work`; if the daemon wants a passkey tap for it (a paired device editing a secret),
 *  tap once and run it again with the ticket. */
export async function withPasskey<T>(
  client: FleetClient,
  work: (ticket?: string) => Promise<T>,
): Promise<T> {
  try {
    return await work();
  } catch (error) {
    if (!(error instanceof FleetApiError) || error.status !== 403 || !/passkey/i.test(error.message))
      throw error;
    return work(await shellTicket(client));
  }
}
