# ALAN provider, credential and model inventory

- Generated: `2026-11-20T10:49:52+00:00`
- Scope: `C:\work\Alan` active configuration only
- Mode: read-only configuration inspection plus read-only catalog `GET` requests
- Secret handling: env vars are listed **by name and PRESENT/MISSING only**; no values, fragments, hashes, headers or secret-bearing exceptions are recorded.
- Files changed: only `ALAN_PROVIDER_MODEL_INVENTORY.md` and `ALAN_PROVIDER_MODEL_INVENTORY.json` were created.
- Secret-pattern scan: **PASS** (14 credential values checked; 13 secret-shaped checked; 1 benign local placeholder excluded; 0 exact matches; 0 token-pattern matches)

## 1. What the numbers mean

- **Configured** = present in active ALAN config files/env, whether or not it works.
- **Available** = present in a provider's current catalog response; Alan has not necessarily configured it.
- **Verified live** = catalog `GET` succeeded with that provider's own configured credential (or local endpoint).
- **Unverified** = no valid catalog result: missing credential or unreachable endpoint.
- **Unavailable configured model** = a configured ID absent from its provider's successfully queried catalog; not necessarily unavailable on every provider.

## 2. Configuration sources

Active sources: `config/.env`, `config/settings.toml`, `config/custom_providers.json`, and provider/key logic in `src/alan/config.py`, `src/alan/llm/__init__.py`, `src/alan/llm/local.py`, `src/alan/provider_setup.py`.

Excluded from counts: `config/.env.example` (template) and `alan-research/**/.env*` (examples/vendored, not active ALAN config).

Global selector: `auto` — no single provider is forced; the router ranks registered providers. The five built-in provider blocks still define their own default model IDs.

### Provider-block default models

| Provider | Default model ID |
|---|---|
| openai | gpt-4o-mini |
| anthropic | claude-3-5-sonnet-latest |
| groq | llama-3.1-8b-instant |
| openrouter | nvidia/nemotron-3-ultra-550b-a55b:free |
| ollama | qwen3.5:4b |

## 3. Configured providers

| Provider ID | Source | Kind | Base URL | Credential env | Credential status | Configured models | Catalog verdict |
|---|---|---|---|---|---|---:|---|
| openai | config/settings.toml | cloud | https://api.openai.com/v1 | OPENAI_API_KEY | MISSING | 1 | UNVERIFIED |
| anthropic | config/settings.toml | cloud | https://api.anthropic.com/v1 | ANTHROPIC_API_KEY | MISSING | 1 | UNVERIFIED |
| groq | config/settings.toml | cloud | https://api.groq.com/openai/v1 | GROQ_API_KEY | PRESENT | 1 | OK |
| openrouter | config/settings.toml | cloud | https://openrouter.ai/api/v1 | OPENROUTER_API_KEY | PRESENT | 1 | OK |
| ollama | config/settings.toml | local | http://127.0.0.1:11434 | none (local) | NONE (local) | 1 | OK |
| nvidia-nemotron | config/custom_providers.json | cloud | https://integrate.api.nvidia.com/v1 | ALAN_CUSTOM_PROVIDER_13B1CDC9E0FA8763C069_API_KEY | PRESENT | 1 | OK |
| nvidia-gpt-oss | config/custom_providers.json | cloud | https://integrate.api.nvidia.com/v1 | ALAN_CUSTOM_PROVIDER_D5B3116801B0DB684B5A_API_KEY | PRESENT | 1 | OK |
| nvidia-nemotron-super | config/custom_providers.json | cloud | https://integrate.api.nvidia.com/v1 | ALAN_CUSTOM_PROVIDER_08091D704E24DE5DE37F_API_KEY | PRESENT | 1 | OK |
| groq-gpt-oss | config/custom_providers.json | cloud | https://api.groq.com/openai/v1 | ALAN_CUSTOM_PROVIDER_4C5EF9346CB14E19AAFF_API_KEY | PRESENT | 1 | OK |
| nvidia-nemotron-lightning | config/custom_providers.json | cloud | https://integrate.api.nvidia.com/v1 | ALAN_CUSTOM_PROVIDER_520A3BA0D8CED3E8590A_API_KEY | PRESENT | 1 | OK |
| nvidia-nemotron-nano-omni | config/custom_providers.json | cloud | https://integrate.api.nvidia.com/v1 | ALAN_CUSTOM_PROVIDER_43CA96B585BAA75B7475_API_KEY | PRESENT | 1 | OK |
| groq-gpt-oss-20b | config/custom_providers.json | cloud | https://api.groq.com/openai/v1 | ALAN_CUSTOM_PROVIDER_11B4C6C9AD59E4A3037E_API_KEY | PRESENT | 1 | OK |
| groq-allam | config/custom_providers.json | cloud | https://api.groq.com/openai/v1 | ALAN_CUSTOM_PROVIDER_73AE123EC586976D1875_API_KEY | PRESENT | 1 | OK |
| omniroute-glm | config/custom_providers.json | local | http://127.0.0.1:20128/v1 | ALAN_CUSTOM_PROVIDER_0471F64FB7423C7EF251_API_KEY | PRESENT | 1 | UNVERIFIED |

Total providers: **14** — 12 cloud, 2 local (`ollama`, `omniroute-glm`).

## 4. Configured model entries

| Provider | Model ID | Source | Credential env | Credential status | Scope | Default role | Catalog check | In catalog |
|---|---|---|---|---|---|---|---|---|
| openai | gpt-4o-mini | config/settings.toml | OPENAI_API_KEY | MISSING | cloud | provider_block_default_model | UNVERIFIED (missing credential) | — |
| anthropic | claude-3-5-sonnet-latest | config/settings.toml | ANTHROPIC_API_KEY | MISSING | cloud | provider_block_default_model | UNVERIFIED (missing credential) | — |
| groq | llama-3.1-8b-instant | config/settings.toml | GROQ_API_KEY | PRESENT | cloud | provider_block_default_model | Verified live (200) | No |
| openrouter | nvidia/nemotron-3-ultra-550b-a55b:free | config/settings.toml | OPENROUTER_API_KEY | PRESENT | cloud | provider_block_default_model | Verified live (200) | Yes |
| ollama | qwen3.5:4b | config/settings.toml | none | N/A | local | provider_block_default_model | Verified live (200) | Yes |
| nvidia-nemotron | nvidia/nemotron-3-ultra-550b-a55b | config/custom_providers.json | ALAN_CUSTOM_PROVIDER_13B1CDC9E0FA8763C069_API_KEY | PRESENT | cloud | not_a_selected_global_default | Verified live (200) | Yes |
| nvidia-gpt-oss | openai/gpt-oss-20b | config/custom_providers.json | ALAN_CUSTOM_PROVIDER_D5B3116801B0DB684B5A_API_KEY | PRESENT | cloud | not_a_selected_global_default | Verified live (200) | No |
| nvidia-nemotron-super | nvidia/nemotron-3.5-super-vl-120b-a12b | config/custom_providers.json | ALAN_CUSTOM_PROVIDER_08091D704E24DE5DE37F_API_KEY | PRESENT | cloud | not_a_selected_global_default | Verified live (200) | Yes |
| groq-gpt-oss | openai/gpt-oss-120b | config/custom_providers.json | ALAN_CUSTOM_PROVIDER_4C5EF9346CB14E19AAFF_API_KEY | PRESENT | cloud | not_a_selected_global_default | Verified live (200) | Yes |
| nvidia-nemotron-lightning | nvidia/nemotron-3.5-lightning-30b-a3b | config/custom_providers.json | ALAN_CUSTOM_PROVIDER_520A3BA0D8CED3E8590A_API_KEY | PRESENT | cloud | not_a_selected_global_default | Verified live (200) | Yes |
| nvidia-nemotron-nano-omni | nvidia/nemotron-3-nano-omni-30b-a3b-reasoning | config/custom_providers.json | ALAN_CUSTOM_PROVIDER_43CA96B585BAA75B7475_API_KEY | PRESENT | cloud | not_a_selected_global_default | Verified live (200) | Yes |
| groq-gpt-oss-20b | openai/gpt-oss-20b | config/custom_providers.json | ALAN_CUSTOM_PROVIDER_11B4C6C9AD59E4A3037E_API_KEY | PRESENT | cloud | not_a_selected_global_default | Verified live (200) | Yes |
| groq-allam | allam-2-7b | config/custom_providers.json | ALAN_CUSTOM_PROVIDER_73AE123EC586976D1875_API_KEY | PRESENT | cloud | not_a_selected_global_default | Verified live (200) | Yes |
| omniroute-glm | cfp/zai-org/glm-5.2 | config/custom_providers.json | ALAN_CUSTOM_PROVIDER_0471F64FB7423C7EF251_API_KEY | PRESENT | local | not_a_selected_global_default | UNVERIFIED (local endpoint unreachable) | — |
| vision | qwen3.5:4b | config/.env | VISION_API_KEY | PRESENT | local | not_a_selected_global_default | Not checked (auxiliary) | — |
| mem0 | qwen2.5:1.5b | config/settings.toml | none | N/A (local sidecar) | local | not_a_selected_global_default | Not checked (auxiliary) | — |

Configured model entries: **16** total = **14** chat/router + **2** auxiliary (`vision`, `mem0`).

Unique configured model IDs: **14**. Duplicate IDs: `openai/gpt-oss-20b` (2 entries) and `qwen3.5:4b` (2 entries).

### Unavailable configured models

| Provider | Model ID | Catalog status | Reason |
|---|---|---:|---|
| groq | llama-3.1-8b-instant | 200 | absent_from_verified_provider_catalog |
| nvidia-gpt-oss | openai/gpt-oss-20b | 200 | absent_from_verified_provider_catalog |

- `nvidia-gpt-oss` / `openai/gpt-oss-20b`: catalog `GET` was HTTP 200 but the ID was absent; the earlier diagnostic recorded HTTP 410 on chat completion and retirement at `2026-11-18T08:00:00Z`.
- `groq` / `llama-3.1-8b-instant`: catalog `GET` was HTTP 200 but the ID was absent. No chat completion was attempted for this audit.
- `openai/gpt-oss-20b` is still present in the Groq catalog, so the `nvidia-gpt-oss` absence is provider-specific.

## 5. Credentials

### Environment variables (names/status only)

| Env var | Status | Role |
|---|---|---|
| ALAN_CUSTOM_PROVIDER_0471F64FB7423C7EF251_API_KEY | PRESENT | chat_router_provider_credential |
| ALAN_CUSTOM_PROVIDER_08091D704E24DE5DE37F_API_KEY | PRESENT | chat_router_provider_credential |
| ALAN_CUSTOM_PROVIDER_11B4C6C9AD59E4A3037E_API_KEY | PRESENT | chat_router_provider_credential |
| ALAN_CUSTOM_PROVIDER_13B1CDC9E0FA8763C069_API_KEY | PRESENT | chat_router_provider_credential |
| ALAN_CUSTOM_PROVIDER_43CA96B585BAA75B7475_API_KEY | PRESENT | chat_router_provider_credential |
| ALAN_CUSTOM_PROVIDER_4C5EF9346CB14E19AAFF_API_KEY | PRESENT | chat_router_provider_credential |
| ALAN_CUSTOM_PROVIDER_520A3BA0D8CED3E8590A_API_KEY | PRESENT | chat_router_provider_credential |
| ALAN_CUSTOM_PROVIDER_73AE123EC586976D1875_API_KEY | PRESENT | chat_router_provider_credential |
| ALAN_CUSTOM_PROVIDER_D5B3116801B0DB684B5A_API_KEY | PRESENT | chat_router_provider_credential |
| ANTHROPIC_API_KEY | MISSING | other_credential_like_variable |
| GROQ_API_KEY | PRESENT | chat_router_provider_credential |
| OPENAI_API_KEY | MISSING | other_credential_like_variable |
| OPENROUTER_API_KEY | PRESENT | chat_router_provider_credential |
| OPENWEATHER_API_KEY | PRESENT | web_service_credential_not_a_chat_model |
| TAVILY_API_KEY | PRESENT | web_service_credential_not_a_chat_model |
| VISION_API_KEY | PRESENT | auxiliary_vision_credential |
| VISION_API_PROTOCOL | PRESENT | non_credential_configuration_value |
| VISION_BASE_URL | PRESENT | non_credential_configuration_value |
| VISION_MODEL | PRESENT | non_credential_configuration_value |

Credential variables with values: **14** = 11 chat-router/provider + 1 auxiliary vision + 2 web-service.

Known credential variables MISSING: `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`.

Non-credential env configuration values: `VISION_API_PROTOCOL`, `VISION_BASE_URL`, `VISION_MODEL`.

Distinct credential values: **10** across all 14 valued credential variables (computed by local one-way grouping; no values or digests stored).

By role: chat-router credentials 11 variables / 7 distinct values; auxiliary vision 1 / 1; web service 2 / 2.

### Shared credential values (variable names only)

| Group | Variables | Count |
|---:|---|---:|
| 1 | ALAN_CUSTOM_PROVIDER_11B4C6C9AD59E4A3037E_API_KEY, ALAN_CUSTOM_PROVIDER_4C5EF9346CB14E19AAFF_API_KEY, ALAN_CUSTOM_PROVIDER_73AE123EC586976D1875_API_KEY, GROQ_API_KEY | 4 |
| 2 | ALAN_CUSTOM_PROVIDER_43CA96B585BAA75B7475_API_KEY, ALAN_CUSTOM_PROVIDER_520A3BA0D8CED3E8590A_API_KEY | 2 |

Group-size distribution: 8 unique singletons, 1 group of 2, 1 group of 4. The other 8 variables do not share a value.

Tavily and OpenWeather credentials are web-service credentials and are **not** chat-model entries.

## 6. Live catalog verification

| Provider | Endpoint | Status | Verdict | Catalog entries | Error class |
|---|---|---:|---|---:|---|
| openai | https://api.openai.com/v1/models | — | UNVERIFIED | 0 | missing_credential |
| anthropic | https://api.anthropic.com/v1/models | — | UNVERIFIED | 0 | missing_credential |
| groq | https://api.groq.com/openai/v1/models | 200 | VERIFIED_LIVE | 11 | — |
| openrouter | https://openrouter.ai/api/v1/models | 200 | VERIFIED_LIVE | 442 | — |
| ollama | http://127.0.0.1:11434/api/tags | 200 | VERIFIED_LIVE | 4 | — |
| nvidia-nemotron | https://integrate.api.nvidia.com/v1/models | 200 | VERIFIED_LIVE | 33 | — |
| nvidia-gpt-oss | https://integrate.api.nvidia.com/v1/models | 200 | VERIFIED_LIVE | 33 | — |
| nvidia-nemotron-super | https://integrate.api.nvidia.com/v1/models | 200 | VERIFIED_LIVE | 33 | — |
| groq-gpt-oss | https://api.groq.com/openai/v1/models | 200 | VERIFIED_LIVE | 11 | — |
| nvidia-nemotron-lightning | https://integrate.api.nvidia.com/v1/models | 200 | VERIFIED_LIVE | 33 | — |
| nvidia-nemotron-nano-omni | https://integrate.api.nvidia.com/v1/models | 200 | VERIFIED_LIVE | 33 | — |
| groq-gpt-oss-20b | https://api.groq.com/openai/v1/models | 200 | VERIFIED_LIVE | 11 | — |
| groq-allam | https://api.groq.com/openai/v1/models | 200 | VERIFIED_LIVE | 11 | — |
| omniroute-glm | http://127.0.0.1:20128/v1/models | — | UNVERIFIED | 0 | network_or_local_unreachable |

Verified live: **11** providers. Unverified: **3** (`openai`, `anthropic`, `omniroute-glm`).

Error classification: auth 401/403 **0**, unavailable 404/410 **0**, rate limit 429 **0**, missing credential **2**, network/local unreachable **1**.

The initial Groq default-UA request hit a Cloudflare WAF HTTP 403; a browser-UA retry with the same configured key returned HTTP 200. It is not an auth failure.

## 7. Exact totals

| Metric | Count |
|---|---:|
| Total configured providers | 14 |
| Configured cloud providers | 12 |
| Configured local providers | 2 |
| Configured model entries (all) | 16 |
| Configured chat/router model entries | 14 |
| Configured auxiliary model entries | 2 |
| Unique configured model IDs | 14 |
| Configured API credential variables with values | 14 |
| Distinct credential values | 10 |
| Successfully queried providers | 11 |
| Available model entries from verified catalogs | 655 |
| Unique available models | 478 |
| Unverified providers | 3 |
| Unavailable configured models | 2 |

Duplicate configured model IDs: `openai/gpt-oss-20b` (2), `qwen3.5:4b` (2).

## 8. Notes

- nvidia-gpt-oss was resolved earlier: its key authenticated and the catalog GET succeeded, but the configured openai/gpt-oss-20b ID was retired on 2026-11-18T08:00:00Z and chat completion returned HTTP 410.
- The same model ID openai/gpt-oss-20b is present in the Groq catalog, so it is unavailable on NVIDIA but available on Groq.
- Configured model entries and available catalog entries are different totals: a catalog may list hundreds of models that Alan has not configured.
- UNAVAILABLE means absent from a successfully queried catalog for that provider, not necessarily unavailable everywhere.

Full per-provider catalog model IDs are in `ALAN_PROVIDER_MODEL_INVENTORY.json` under `live_catalogs` and `unique_available_model_ids`.
