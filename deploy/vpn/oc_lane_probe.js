#!/usr/bin/env node
// Single-shot OpenCode free-lane probe with the transport the lane actually requires.
//
// Why this exists: the rotator used to judge a WireGuard node with plain curl, whose
// OpenSSL ClientHello upstream refuses with 429 FreeUsageLimitError before any quota
// accounting. That verdict was therefore always "rate_limited" no matter how good the
// exit IP was. This probe runs inside the gateway container (wreq-js is baked into the
// image) so the rotator sees what the chat path sees.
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

const MODEL = process.argv[2] || process.env.OC_MODEL || 'deepseek-v4.1-flash-free';
const PROXY = process.env.OC_PROXY || 'http://protonvpn-proxy:8888';
const URL = 'https://opencode.ai/inference/v1/chat/completions';
const TIMEOUT_MS = Number(process.env.OC_TIMEOUT_MS || 25000);

function headers() {
  const s = 'sess-' + Math.random().toString(16).slice(2, 14);
  return {
    'Content-Type': 'application/json',
    Authorization: 'Bearer public',
    'User-Agent': 'opencode/latest/2.0.29/cli',
    'x-opencode-client': 'cli',
    'x-opencode-session': s,
    'x-opencode-session-id': s,
    'x-session-affinity': s,
    'x-session-id': s,
  };
}

function emit(status, http, detail) {
  process.stdout.write(JSON.stringify({ status, http, detail: String(detail).slice(0, 160) }) + '\n');
}

(async () => {
  const wreq = require('/app/node_modules/wreq-js');
  let session;
  const timer = setTimeout(() => {
    emit('unreachable', 0, 'probe timeout');
    process.exit(0);
  }, TIMEOUT_MS + 5000);
  try {
    session = await wreq.createSession({
      emulation: { tlsOptions: { cipherList: CIPHERS } },
      proxy: PROXY,
    });
    const res = await session.fetch(URL, {
      method: 'POST',
      headers: headers(),
      body: JSON.stringify({ model: MODEL, messages: [{ role: 'user', content: 'ping' }], max_tokens: 8 }),
    });
    const text = await res.text();
    const http = res.status;
    if (text.includes('FreeUsageLimitError')) {
      emit('rate_limited', http, text);
    } else if (text.includes('FreeTierError')) {
      emit('ip_blocked', http, text);
    } else if (http === 200) {
      emit('ok', http, text.slice(0, 80));
    } else {
      emit('error', http, text);
    }
  } catch (e) {
    emit('unreachable', 0, e.message || String(e));
  } finally {
    clearTimeout(timer);
    await session?.close?.();
    process.exit(0);
  }
})();
