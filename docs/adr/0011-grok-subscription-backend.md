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
  gives the tier and period end. The percent is derived from whatever used,
  limit, remaining or percent fields exist, and is absent when none do.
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

Found by reading the CLI and its cache, not by a published contract:

- The refresh request: form-encoded `grant_type`, `refresh_token`, `client_id`
  to `https://auth.x.ai/oauth2/token`; a JSON answer with `access_token` and an
  optional rotated `refresh_token`.
- The `x-grok-*` headers beyond conv-id and session-id (agent-id, turn-idx,
  client-version values), and that the backend accepts them from this client.
- The billing usage fields. Only `subscriptionTier` and `currentPeriod` are
  known, so the percent logic is a guess that fails safe to "no percent".
- The error body shape the CLI acts on for a spent pool (modelled on Codex's),
  and the upstream path set and methods the CLI calls.
- Whether `GROK_AUTH_PROVIDER_COMMAND` runs through a shell; the install pointer
  printed when `grok` is missing.
- The request size cap (Codex's 50 MB is reused) and the 256K windows.

All of it fails soft: an unreadable answer is an error or an absent number,
never a wrong one.

## Live run

None of it has been run against a real xAI account. The three things a live
account would prove are all outstanding, because no such account was available
while this was written:

- **Token refresh** against `https://auth.x.ai/oauth2/token`, including a
  rotated refresh token.
- **One full turn** through `/responses` with the `x-grok-*` headers, end to
  end, with the model map in place.
- **A spent-account error**, the body that parks an account until its period
  ends. This one may not be reachable on demand even with an account.

Each is covered by tests against recorded and hand-built shapes, not by a live
call, so treat the wire details above as unconfirmed until someone runs it.

## Terms

Pooling a subscription and serving it through a third-party proxy is the
user's own responsibility, as in ADR 0001. xAI has not blessed it. Serving the
`grok` CLI across several accounts is the part most likely to be read against
the terms, which is why it is off by default.

## Consequences

- A change to a Responses kind is checked against both. The CLI relay is a
  second copy of the Codex one (kept apart so Codex's tests and wire rules are
  untouched); folding both under one spec is the obvious follow-up.
- Every Grok behaviour above was exercised only against fakes; nothing here
  has run against a live xAI account. See Live run.
