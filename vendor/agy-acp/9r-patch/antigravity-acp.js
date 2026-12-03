export default {
  id: "antigravity-acp",
  priority: 19,
  hasFree: true,
  alias: "agy-acp",
  uiAlias: "agy-acp",
  hidden: false,
  display: {
    name: "Antigravity ACP",
    icon: "rocket_launch",
    color: "#F59E0B",
    textIcon: "ACP",
    website: "https://antigravity.google",
    notice: {
      signupUrl: "https://antigravity.google",
      text: "Runs Google's own `agy acp` server (Agent Client Protocol) on 127.0.0.1:20130. Traffic carries the official Antigravity CLI fingerprint instead of a replayed OAuth token, which is what Google's ToS sweep flags. Manage accounts at http://<host>:20130/admin.",
    },
  },
  category: "free",
  authType: "none",
  noAuth: true,
  authModes: ["none"],
  transport: {
    // registry transport baseUrl is used verbatim — no path is appended,
    // so it must be the full chat endpoint, not just the /v1 root.
    // "agy-acp" is the compose service name: 9router reaches the bridge over
    // the internal compose network. A non-container deployment must point this
    // at wherever the bridge runs (it publishes no host port by design).
    baseUrl: "http://agy-acp:20130/v1/chat/completions",
    format: "openai",
  },
  models: [
    // Verified live with POST /admin/test on 2026-12-03. Gemini 3.8 Flash and the
    // 4.6-era Claude ids were retired upstream (`Unknown model ID`), so they are
    // gone from this list: the catalog must never advertise an id the accounts
    // cannot serve.
    { id: "gemini-4-hydrogen-high", name: "Gemini 4 Hydrogen (High)" },
    { id: "gemini-4-hydrogen-medium", name: "Gemini 4 Hydrogen (Medium)" },
    { id: "gemini-4-hydrogen-low", name: "Gemini 4 Hydrogen (Low)" },
    { id: "gemini-4-hydrogen-xhigh", name: "Gemini 4 Hydrogen (XHigh)" },
    // Carbon / Neon tiers answer on profile karere only; the pool falls back there.
    { id: "gemini-4-carbon-high", name: "Gemini 4 Carbon (High)" },
    { id: "gemini-4-carbon-medium", name: "Gemini 4 Carbon (Medium)" },
    { id: "gemini-4-carbon-low", name: "Gemini 4 Carbon (Low)" },
    { id: "gemini-4-neon-high", name: "Gemini 4 Neon (High)" },
    { id: "gemini-4-neon-medium", name: "Gemini 4 Neon (Medium)" },
    // Claude 5.5 answered again on karere on 2026-12-03 after the earlier
    // "Third-party quota reached" window cleared.
    { id: "claude-opus-5-5-high", name: "Claude Opus 5.5 (High)" },
    { id: "claude-sonnet-5-5-high", name: "Claude Sonnet 5.5 (High)" },
  ],
};
