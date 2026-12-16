# Grok (xAI SuperGrok) as a third pooled backend

Status: accepted

## Context

A SuperGrok / Grok Build subscription is usable through the `grok` CLI. Its
login is an OIDC token pair; its inference goes to `cli-chat-proxy.grok.com`
in the OpenAI Responses wire format, which `openai_translate.py` already
speaks for Codex. The pool had two Responses-API shaped needs in one code path
and `kind == "codex"` tests scattered across the bridge, gateway, router,
daemon and CLI. A second Responses kind would have meant finding every one.

## Decision

- **One registry, not a second copy of Codex.** `responses_backend.BACKENDS`
  holds what differs per kind: endpoint, request headers, refresh, model
  mapping and windows, classifier, request size cap. The bridge, gateway,
  router, capacity guard and usage probe ask it. Codex behaviour is unchanged;
  what is Codex only (prepaid credits, per-model buckets, `codex_cli`) keeps
  its own name.
- **Profile fields keep their `codex_*` names for Grok** (`codex_model`,
  `codex_reasoning_effort`). Renaming them touches every saved config, export
  bundle, test and the Dashboard for no behaviour; they mean "this Profile's
  own backend model and effort". `codex_home` is not used: `add-grok-account`
  runs in a throwaway `GROK_HOME` under `GROK_ACCOUNTS_DIR` and removes it.
- **Credential** is stored in `openai_credential`'s shape, plus the OIDC
  `client_id` (per login, not a constant), added to the blob only when set so
  a Codex credential's stored bytes do not change. The xAI `user_id` is the
  Profile's `account_uuid`, and the re-login dedupe is scoped to kind `grok`.
- **Model map** is a small family table (Fable xhigh, Opus high, Sonnet medium
  on `grok-4.7`; Haiku on `grok-4.7-build-fast` low), editable in Settings as
  `grok_model_parity`, overridable per Profile, unknown models mapped by family.
- **Quota** is one weekly window. A billing read (`GET /billing?format=credits`,
  the same read-only, user-present, backed-off probe as the other providers)
  gives the period end (`billingPeriodEnd`) and percent (`config.creditUsagePercent`,
  the only percent field read; absent when missing).
  `usage_limit_reached` / `usage_pool_exhausted` park the account until the
  period end (one hour when unknown); `concurrency_limit` / `global_rate_limit`
  are short cooldowns. A full window is unroutable until it resets.
- **Serving the `grok` CLI** (`/grok/v1/*`, `claude-unlimited grok`) follows
  ADR 0010: relay with the credential swapped, rotation before the first byte,
  conversations pinned by `x-grok-conv-id`, off by default
  (`grok_cli_serving`). The launcher sets `GROK_HOME`,
  `GROK_CLI_CHAT_PROXY_BASE_URL` and `GROK_AUTH_PROVIDER_COMMAND` for that run
  only, so the user's `~/.grok` is never written (their `config.toml` is
  copied once, read only).

## Unverified assumptions

Remaining items found by reading the CLI and its cache, not yet confirmed by a
published contract or a live failure:

- The error body shape the CLI acts on for a spent pool (`usage_limit_reached`
  / `usage_pool_exhausted`, modelled on Codex's), and the upstream path set and
  methods for the CLI relay.
- Whether `GROK_AUTH_PROVIDER_COMMAND` runs through a shell; the install pointer
  printed when `grok` is missing.
- The request size cap (Codex's 50 MB is reused) and the 256K windows.

All of it fails soft: an unreadable answer is an error or an absent number,
never a wrong one.

## Live run

Verified against a real SuperGrok Lite account on 2026-12-16:

- **Login & billing read:** `GET https://cli-chat-proxy.grok.com/v1/billing?format=credits`
  returned HTTP 200 with `{config: {currentPeriod, creditUsagePercent, productUsage, billingPeriodStart, billingPeriodEnd, ...}}`, parsed cleanly into the weekly usage headers (98.0% used, 10080-minute window, period reset timestamp).
- **Token refresh:** form-encoded `grant_type=refresh_token` against
  `https://auth.x.ai/oauth2/token` with the login's `client_id` refreshed an
  expired access token, returned a rotated `refresh_token` and new `expires_at`,
  and persisted the rotated pair in the secret store.
- **Full turn & connection probe:** `POST https://cli-chat-proxy.grok.com/v1/responses`
  with the `x-grok-*` headers and `grok_models` parity (`claude-haiku-5-5` →
  `grok-4.7-build-fast`, effort `low`) returned HTTP 200 SSE that translated
  into Anthropic SSE (`message_start`, `content_block_*`, `message_delta` with
  `end_turn` and input/output/cache-read/reasoning token usage, `message_stop`)
  both with tools and without tools, and `connection_test` returned `ok: True`
  (HTTP 200). The live run caught one wire difference: xAI rejects `tool_choice`
  with HTTP 400 (`invalid-argument`) when no `tools` are supplied, so
  `openai_bridge.run` now drops `tool_choice` on tool-less Grok requests while
  leaving Codex unchanged.

Still **not** exercised against a live account:

- **A spent-account error**, the body that parks an account until its period
  ends (the test account was at 98% weekly credits, not 100% exhausted, so that
  error path remains covered only by unit tests against modelled shapes).

## Terms

Pooling a subscription and serving it through a third-party proxy is the
user's own responsibility, as in ADR 0001. xAI has not blessed it. Serving the
`grok` CLI across several accounts is the part most likely to be read against
the terms, which is why it is off by default.

## Consequences

- A change to a Responses kind is checked against both. The CLI relay is a
  second copy of the Codex one (kept apart so Codex's tests and wire rules are
  untouched); folding both under one spec is the obvious follow-up.
- Login, billing read, OIDC token refresh (with refresh-token rotation), and
  full streaming `/v1/responses` turns have been verified against a live xAI
  account; the spent-account error shape remains unconfirmed live (see Live run).
