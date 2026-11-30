// Reference browser/Node client. Keep the service secret on the server side.
const encoder = new TextEncoder();

function canonical(body) {
  const text = JSON.stringify(body, Object.keys(body).sort());
  return { text, digest: null };
}

async function sha256Hex(text) {
  const hash = await crypto.subtle.digest("SHA-256", encoder.encode(text));
  return [...new Uint8Array(hash)].map(b => b.toString(16).padStart(2, "0")).join("");
}

async function sign(secret, projectId, method, path, timestamp, nonce, digest) {
  const message = JSON.stringify({
    project_id: projectId, method, path, timestamp, nonce, body_sha256: digest,
  }, Object.keys({
    project_id: 1, method: 1, path: 1, timestamp: 1, nonce: 1, body_sha256: 1,
  }).sort());
  const key = await crypto.subtle.importKey(
    "raw", encoder.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"],
  );
  const mac = await crypto.subtle.sign("HMAC", key, encoder.encode(message));
  return [...new Uint8Array(mac)].map(b => b.toString(16).padStart(2, "0")).join("");
}

export async function call(baseUrl, projectId, secret, path, body, options = {}) {
  const text = JSON.stringify(body);
  const digest = await sha256Hex(text);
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
