// Reference browser/Node client. Keep the service secret on the server side.
const encoder = new TextEncoder();

// Stable JSON: recursively sorted keys, no whitespace — same as Python canonical_body.
function canonical(value) {
  if (Array.isArray(value)) return "[" + value.map(canonical).join(",") + "]";
  if (value && typeof value === "object") {
    return "{" + Object.keys(value).sort().map(
      key => JSON.stringify(key) + ":" + canonical(value[key]),
    ).join(",") + "}";
  }
  return JSON.stringify(value);
}

async function sha256Hex(text) {
  const hash = await crypto.subtle.digest("SHA-256", encoder.encode(text));
  return [...new Uint8Array(hash)].map(b => b.toString(16).padStart(2, "0")).join("");
}

async function sign(secret, projectId, method, path, timestamp, nonce, digest) {
  const message = [projectId, method, path, String(timestamp), nonce, digest].join("\n");
  const key = await crypto.subtle.importKey(
    "raw", encoder.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"],
  );
  const mac = await crypto.subtle.sign("HMAC", key, encoder.encode(message));
  return [...new Uint8Array(mac)].map(b => b.toString(16).padStart(2, "0")).join("");
}

export async function call(baseUrl, projectId, secret, path, body, options = {}) {
  const digest = await sha256Hex(canonical(body));
  const timestamp = Math.floor(Date.now() / 1000);
  const nonce = [...crypto.getRandomValues(new Uint8Array(16))]
    .map(b => b.toString(16).padStart(2, "0")).join("");
  const method = options.method || "POST";
  const signature = await sign(secret, projectId, method, path, timestamp, nonce, digest);
  const response = await fetch(baseUrl.replace(/\/$/, "") + path, {
    method,
    headers: {
      "Content-Type": "application/json",
      "X-Project-Id": projectId,
      "X-Timestamp": String(timestamp),
      "X-Nonce": nonce,
      "X-Signature": signature,
      "X-Body-SHA256": digest,
    },
    body: JSON.stringify({
      version: 1, project_id: projectId, method, path, timestamp, nonce,
      body, body_sha256: digest, signature,
    }),
  });
  return { status: response.status, body: await response.json() };
}
