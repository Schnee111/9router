#!/usr/bin/env node
// Single-shot OpenCode free-lane probe with the transport the lane actually requires.
//
// Why this exists: the rotator used to judge a WireGuard node with plain curl, whose
// OpenSSL ClientHello upstream refuses with 429 FreeUsageLimitError before any quota
// accounting. That verdict was therefore always "rate_limited" no matter how good the
// exit IP was. This probe runs inside the gateway container (wreq-js is baked into the
// image) and mirrors the executor's request shape: Bun cipher list, `Bearer public`,
// v2 CLI headers, and a `ses_` session id minted the way generateSessionId() does.
//
// Usage (host side):
//   sudo docker cp oc_lane_probe.js 9router:/tmp/oc_lane_probe.js
//   sudo docker exec -e NODE_PATH=/app/node_modules 9router node /tmp/oc_lane_probe.js <model>
//
// Prints exactly one JSON object on stdout:
//   {"status":"ok|rate_limited|ip_blocked|unreachable|error","http":<n>,"detail":"..."}

const CIPHERS = [
  'TLS_AES_128_GCM_SHA256', 'TLS_AES_256_GCM_SHA384', 'TLS_CHACHA20_POLY1305_SHA256',
  'ECDHE-ECDSA-AES128-GCM-SHA256', 'ECDHE-RSA-AES128-GCM-SHA256',
  'ECDHE-ECDSA-AES256-GCM-SHA384', 'ECDHE-RSA-AES256-GCM-SHA384',
  'ECDHE-ECDSA-CHACHA20-POLY1305', 'ECDHE-RSA-CHACHA20-POLY1305',
  'ECDHE-ECDSA-AES128-SHA', 'ECDHE-RSA-AES128-SHA',
  'ECDHE-ECDSA-AES256-SHA', 'ECDHE-RSA-AES256-SHA',
  'AES128-GCM-SHA256', 'AES256-GCM-SHA384', 'AES128-SHA', 'AES256-SHA',
].join(':');

// Mirrors OPENCODE_UA in open-sse/executors/opencode.js: upstream rejects the v1 UA
// shape with 403, and a UA the executor never sends would make this probe judge a
// different client than the chat path.
const OPENCODE_UA = 'opencode/latest/2.0.26/cli';
const BASE62 = '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz';
const SESSION_PREFIX_MASK = (1n << 48n) - 1n;

const MODEL = process.argv[2] || process.env.OC_MODEL || 'deepseek-v4.1-flash-free';
const PROXY = process.env.OC_PROXY || 'http://protonvpn-proxy:8888';
const URL = 'https://opencode.ai/inference/v1/chat/completions';
const MAX_TIMEOUT_MS = 600000;
const TIMEOUT_MS = (() => {
  const parsed = Number(process.env.OC_TIMEOUT_MS);
  return Number.isFinite(parsed) && parsed > 0
    ? Math.min(parsed, MAX_TIMEOUT_MS)
    : 20000;
})();

// Same shape the executor mints: ses_ + 12 hex of ~(now * 0x1000 + counter), low 48
// bits, + 14 base62 chars. A wrong prefix or a large counter is refused with
// 403 FreeTierError, which this probe would otherwise report as a dirty exit IP and
// rotate on.
function generateSessionId() {
  const value = ~(BigInt(Date.now()) * 0x1000n + 1n) & SESSION_PREFIX_MASK;
  const bytes = require('crypto').randomBytes(14);
  let tail = '';
  for (let i = 0; i < 14; i += 1) tail += BASE62[bytes[i] % 62];
  return `ses_${value.toString(16).padStart(12, '0')}${tail}`;
}

function headers() {
  const session = generateSessionId();
  return {
    'Content-Type': 'application/json',
    Authorization: 'Bearer public',
    'User-Agent': OPENCODE_UA,
    'x-opencode-client': 'cli',
    'x-opencode-session': session,
    'x-opencode-session-id': session,
    'x-session-affinity': session,
    'x-session-id': session,
    'x-opencode-project': 'global',
    Accept: '*/*',
  };
}

function emit(status, http, detail) {
  process.stdout.write(JSON.stringify({ status, http, detail: String(detail).slice(0, 160) }) + '\n');
}

(async () => {
  let wreq;
  let session;
  let settled = false;
  const finish = (status, http, detail) => {
    if (settled) return;
    settled = true;
    emit(status, http, detail);
    process.exitCode = 0;
  };
  const hardTimer = setTimeout(() => {
    if (settled) return;
    settled = true;
    // wreq-js can leave handles open if createSession() or close() hangs. Write
    // the machine-readable verdict, then force-exit only after stdout has flushed.
    process.stdout.write(JSON.stringify({
      status: 'unreachable', http: 0, detail: 'probe hard timeout',
    }) + '\n', () => process.exit(0));
  }, TIMEOUT_MS + 8000);

  try {
    wreq = require('/app/node_modules/wreq-js');
    session = await wreq.createSession({
      emulation: { tlsOptions: { cipherList: CIPHERS } },
      proxy: PROXY,
    });
    const res = await session.fetch(URL, {
      method: 'POST',
      headers: headers(),
      body: JSON.stringify({ model: MODEL, messages: [{ role: 'user', content: 'ping' }], max_tokens: 8 }),
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
    const text = await res.text();
    const http = res.status;
    if (text.includes('FreeUsageLimitError')) {
      finish('rate_limited', http, text);
    } else if (text.includes('FreeTierError')) {
      finish('ip_blocked', http, text);
    } else if (http === 200) {
      finish('ok', http, text.slice(0, 80));
    } else {
      finish('error', http, text);
    }
  } catch (e) {
    finish(e?.name === 'TimeoutError' ? 'unreachable' : 'error', 0, e?.message || String(e));
  } finally {
    clearTimeout(hardTimer);
    try {
      await session?.close?.();
    } catch {
      // A close error must not swallow the verdict above.
    }
    // finish() sets exitCode, but let stdout and the verdict line flush first.
    process.exitCode = 0;
  }
})();
