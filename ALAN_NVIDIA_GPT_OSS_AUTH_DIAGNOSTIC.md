# ALAN — `nvidia-gpt-oss` authentication diagnostic

**Date:** 2026-11-20
**Scope:** Read-only investigation. No credentials, provider configuration, or files were modified except this report. No paid API calls were made (the probes used `GET /models`, which lists models, and a 1-token completion that the endpoint rejected with HTTP 410 before any generation). No credential values, fragments, prefixes, suffixes, or hashes appear anywhere in this document.

---

## 1. Bottom line

**The API key is not the problem. The configured model ID is dead.**

`nvidia-gpt-oss` is configured with model `openai/gpt-oss-20b`. NVIDIA retired that model on **2026-11-18T08:00:00Z**. Live requests to `https://integrate.api.nvidia.com/v1/chat/completions` for that model now return **HTTP 410 Gone** with:

> The model 'openai/gpt-oss-20b' has reached its end of life on 2026-11-18T08:00:00Z and is no longer available.

The configured key authenticates successfully against the same endpoint (`GET /v1/models` → **HTTP 200**, 33 models returned). The failure was interpreted as an authentication problem because the model ID is absent from the live catalog and Alan's `available()` check only verifies that a key string exists — it does not validate the model. That combination makes a retired-model failure look exactly like "my new key does not work."

**Root cause:** stale `model` value in `config\custom_providers.json` for `nvidia-gpt-oss`, not credential replacement.

---

## 2. Findings by requested check

### 2.1 `.env` loading by the active desktop process
**Live desktop-process state was unavailable at recheck.** There was no running ALAN desktop/listener process to inspect:

- Listener check: `NO_LISTENER`
- No `run_desktop_neon.py` Python process present (only the diagnostic PowerShell itself matched the process query)
- Prior HTTP probes to the local API failed with `ConnectionRefusedError: [WinError 10061]`

Per the investigation constraints, live-process facts are reported as **unavailable** rather than inferred from static config.

**What was verified instead (fresh diagnostic process):** importing `alan.config` from `C:\work\Alan` loads `config\.env` and the target variable is **PRESENT** in that process. `load_dotenv(ENV_FILE, override=False)` runs at config import; the env file mtime is `20-11-26 03:32:16 PM`, which is after the model retirement date but is when the key was replaced.

### 2.2 Exact env-var presence in process
- Target variable: `ALAN_CUSTOM_PROVIDER_D5B3116801B0DB684B5A_API_KEY`
- In a fresh process **after** importing `alan.config`: **PRESENT**
- Before importing `alan.config`: **MISSING** (expected — the loader has not run yet)
- `config\.env` occurrences: exactly **1** (line 28), single-quoted, no embedded whitespace, value length 72
- Live desktop process: **unavailable** (no process running)

No value was printed at any point.

### 2.3 Custom-provider env read path — correct
`src\alan\config.py`:
- `_custom_provider_env(name)` derives the env name as `ALAN_CUSTOM_PROVIDER_` + `sha256(name).hexdigest()[:20].upper()` + `_API_KEY`. For `nvidia-gpt-oss` this yields exactly the target variable above.
- `load_custom_providers()` sets `provider["api_key"] = os.environ.get(_custom_provider_env(name))` when present. It does **not** read any `provider["env"]` field; the derived name is authoritative.
- Verified: `load_custom_providers()` returns `nvidia-gpt-oss` with `model=openai/gpt-oss-20b`, `base_url=https://integrate.api.nvidia.com/v1`, and `api_key` present (`has_key=True`).

The key replacement landed in the correct variable and is being read correctly.

### 2.4 Base URL and auth header — correct
- `src\alan\llm\cloud.py`, `OpenAIProvider.__init__` (lines 32–42): `self.name = provider`; `self._api_key = api_key if api_key else get_api_key(provider)`. `base_url` is passed to the OpenAI client (lines 61–62).
- Auth is the standard OpenAI SDK `Authorization: Bearer <key>` header on the configured base URL.
- Definitive check using the **key as loaded from the replaced env var**:
  - `GET https://integrate.api.nvidia.com/v1/models` → **HTTP 200**, 33 models listed.
  - Conclusion: the key and header authenticate fine. This is not a 401/403 rejection.

### 2.5 Registry model/credential association — correct
- `src\alan\runtime.py`, `build_router()` (lines 440–468): for a custom provider it constructs `OpenAIProvider(model=c["model"], base_url=c["base_url"], provider=name, api_key=c["api_key"], ...)` and registers it via `as_model_provider(provider)`.
- `config\settings.toml` line 28: `provider = "auto"`, so all custom providers are registered.
- End-to-end verification of the registered object:
  - Router contains `nvidia-gpt-oss`.
  - Its adapted inner provider is an `OpenAIProvider` with `model=openai/gpt-oss-20b`, `base_url=https://integrate.api.nvidia.com/v1`, and key present.
  - Calling its `chat()` raises `ProviderError: nvidia-gpt-oss request failed: Error code: 410 - ... end of life ...` — i.e. the request reaches the correct endpoint with the correct credential and is refused solely because of the model ID.

### 2.6 Stale runtime config after restart
- `config\custom_providers.json` mtime: `15-11-26 12:41:37 AM` — **before** the model was retired on `18-11-26`.
- `config\.env` mtime: `20-11-26 03:32:16 PM` — the key was replaced **after** retirement.
- The static config therefore still pins a model that no longer exists. A fresh process reproduces the failure, so this is not a stale in-memory value from an old process; it is persisted in the config file.
- No live desktop process existed at recheck, so a "restart did not clear it" claim cannot be validated here — and is unnecessary: the config itself is the stale artifact.

### 2.7 Sanitized auth-error origin
- The error surfaced by a real call is generated in `src\alan\llm\cloud.py` lines 107–111: the OpenAI SDK exception (HTTP 410) is wrapped as `ProviderError("nvidia-gpt-oss request failed: ...")`. It is a **model-gone** error, not an auth error.
- Alan's setup verifier already classifies it correctly in `src\alan\provider_setup.py`:
  - `_probe_completion()` lines 1136–1137: `410`/`end of life` → `"model '...' is gone from that endpoint (410)"`.
  - Verified by calling it directly: `ok=False`, `network_only=False`, note = `model 'openai/gpt-oss-20b' is gone from that endpoint (410)`.
- Persisted logs (`data\logs\alan-desktop.log`, `alan-launch-stdout.log`, event JSONL) contained **no** provider-specific `AuthenticationError`, `401`, "incorrect API key", or "invalid API key" records for `nvidia-gpt-oss` / `gpt-oss-20b`. Log strings matching generic `api key`/`authentication` terms were unrelated historical events.
- Why it *looked* like auth: `OpenAIProvider.available()` (cloud.py lines 66–70) returns `True, "ready"` whenever a key string is present; it never checks the model catalog. The saved status snapshots likewise list `nvidia-gpt-oss` as `available: true`. A provider that reports "ready" and then fails is easily misread as a bad key.

---

## 3. Comparison with the working `nvidia-nemotron` provider

Both providers share the same base URL (`https://integrate.api.nvidia.com/v1`) and both have a key loaded from the same mechanism. The difference is the model ID:

| Provider | Model | Key loaded | Base URL | Model in live 33-model catalog |
|---|---|---|---|---|
| `nvidia-gpt-oss` | `openai/gpt-oss-20b` | yes | NVIDIA NIM | **No — retired 2026-11-18** |
| `nvidia-nemotron` | `nvidia/nemotron-3-ultra-550b-a55b` | yes | NVIDIA NIM | Yes |
| `nvidia-nemotron-super` | `nvidia/nemotron-3.5-super-vl-120b-a12b` | yes | NVIDIA NIM | Yes |
| `nvidia-nemotron-lightning` | `nvidia/nemotron-3.5-lightning-30b-a3b` | yes | NVIDIA NIM | Yes |
| `nvidia-nemotron-nano-omni` | `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning` | yes | NVIDIA NIM | Yes |

`nvidia-nemotron` works because its model is still served. It is not using a different key or a different auth path. This comparison isolates the cause to the stale model ID and rules out provider wiring, endpoint, and credential differences.

Note: there are **no** `gpt-oss` models of any kind in the current 33-model catalog, so there is no like-for-like `gpt-oss-20b` replacement on this endpoint right now.

---

## 4. Recommended correction (not applied — needs your decision)

Do **not** regenerate the key again; it is valid. Change the stale model reference instead. Options, in order of least disruption:

1. **Keep the provider name, change only the model.** In `config\custom_providers.json`, set `nvidia-gpt-oss.model` to a currently catalogued NVIDIA model (for example `nvidia/nemotron-3-ultra-550b-a55b`, matching the working provider). Keeping the name `nvidia-gpt-oss` matters: the env-var name is derived from the name, so renaming the provider would orphan the working key and create a second missing env var. Be aware the name would then be misleading (`gpt-oss` in the name, nemotron in the model).
2. **Retire the provider entry.** Remove/disable `nvidia-gpt-oss` entirely and rely on the already-working `nvidia-nemotron` (and the other catalogued NVIDIA entries). This avoids a misleading name. If you remove it, also remove its now-unused env var from `config\.env` as a separate, explicit cleanup step — do not leave a live credential unattached to a provider.
3. **Point it at a different endpoint** that still serves a `gpt-oss` model, if you specifically need gpt-oss. That would require both a new base URL and a model ID, and a fresh key for that endpoint. This is the largest change and was not investigated here.

After any change, re-verify with `src\alan\provider_setup.py::_probe_completion(base_url, key, model)` — it should return `ok=True`. Also consider hardening `OpenAIProvider.available()` (cloud.py 66–70) to optionally validate the model against the catalog so a retired model no longer reports "ready"; that is a code change and was intentionally not made during this read-only investigation.

---

## 5. Evidence trail (sanitized)

All probes ran from `C:\work\Alan` with the project `.venv` interpreter and imported the real config. Outputs below contain no credential values.

```
ENV_OCCURRENCES 1
ENV_LINE 28 quoted_double False quoted_single True has_whitespace False value_length 72
PROCESS_ENV_AFTER_IMPORT PRESENT
LOADED_PROVIDER_MODEL openai/gpt-oss-20b
LOADED_PROVIDER_BASE_URL https://integrate.api.nvidia.com/v1
LOADED_PROVIDER_HAS_KEY True
PROVIDER_AVAILABLE True reason_kind ready

ENV_PRESENT PRESENT
BASE_URL https://integrate.api.nvidia.com/v1
MODEL openai/gpt-oss-20b
HTTP_STATUS 200                      # GET /v1/models with the loaded key
MODELS_BODY_PREFIX {"object":"list",...

MODEL_COUNT 33
MODEL_PRESENT False                  # openai/gpt-oss-20b not in catalog
MODEL_ID_EXACT openai/gpt-oss-20b
CLOSE_IDS []                         # no gpt-oss model at all

HTTP_STATUS 410                      # POST /v1/chat/completions
ERROR_BODY {"type":"about:blank","title":"Gone","status":410,
  "detail":"The model 'openai/gpt-oss-20b' has reached its end of life
  on 2026-11-18T08:00:00Z and is no longer available."}

ALAN_PROBE_OK False
ALAN_PROBE_NETWORK_ONLY False
ALAN_PROBE_NOTE model 'openai/gpt-oss-20b' is gone from that endpoint (410)

REGISTERED True
INNER_CLASS OpenAIProvider
INNER_MODEL openai/gpt-oss-20b
INNER_BASE_URL https://integrate.api.nvidia.com/v1
INNER_HAS_KEY True
CHAT_ERROR_TYPE ProviderError
CHAT_ERROR nvidia-gpt-oss request failed: Error code: 410 - ... end of life ...
```

---

## 6. Constraints honored

- Read-only: no credentials, config, Git history, or user files changed; this report is the only file created in the repo.
- No secret values printed or stored — env presence reported only as PRESENT/MISSING.
- No provider configuration changed; root cause established before recommending any correction.
- No live desktop process existed, so live-process claims are marked unavailable rather than inferred.
- No paid generation occurred; requests that would generate tokens were rejected by the endpoint with 410 before usage.
