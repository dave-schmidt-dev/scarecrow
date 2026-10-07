# Local Model Service Compatibility Contract (Task 15.0)

Status: documentation evidence ONLY. This is `local-service-api-evidence`. It is NOT a live connection:
no request was made to any Ollama or LM Studio instance, no transcript or credential was sent anywhere.
Only public documentation pages were fetched (access date 2026-10-07 for every source).
Fixtures below are FICTIONAL, shaped after the documented schemas. Anything not stated by an official page is marked UNKNOWN; Task 15.1 must not assume it.
Doc version/commit: none of the pages exposed a commit hash or doc revision in the fetched text. Ollama `main` branch raw file was fetched (commit UNKNOWN). LM Studio pages reference "LM Studio 0.4.0" as the release introducing `/api/v1/*`.
Note: pages were fetched through a summarizing fetcher (WebFetch), so quotes are the fetcher's extraction, not raw bytes; re-verify any field Task 15.1 treats as load-critical against the live page.

## 1. Sources

| # | URL | Used for |
|---|-----|----------|
| S1 | https://raw.githubusercontent.com/ollama/ollama/main/docs/api.md | /api/tags, /api/version, /api/ps, /api/show, /api/chat, conventions, status codes |
| S2 | https://docs.ollama.com/api/chat | /api/chat request/response fields |
| S3 | https://docs.ollama.com/api/errors | error shape, status codes, mid-stream error |
| S4 | https://docs.ollama.com/api/streaming | NDJSON, stream:false |
| S5 | https://docs.ollama.com/api/openai-compatibility | OpenAI-compatible endpoints, supported/unsupported fields |
| S6 | https://docs.ollama.com/context-length | default context by VRAM, OLLAMA_CONTEXT_LENGTH |
| S7 | https://docs.ollama.com/faq | bind address, num_ctx default 4096, keep_alive, queue/503 |
| S8 | https://lmstudio.ai/docs/app/api/endpoints/openai | OpenAI-compat endpoints, port 1234 |
| S9 | https://lmstudio.ai/docs/app/api/endpoints/rest | native v1 REST overview |
| S10 | https://lmstudio.ai/docs/developer/rest/list | GET /api/v1/models schema |
| S11 | https://lmstudio.ai/docs/developer/rest/chat | POST /api/v1/chat |
| S12 | https://lmstudio.ai/docs/developer/rest/streaming-events | SSE events |
| S13 | https://lmstudio.ai/docs/developer/core/authentication | auth |
| S14 | https://lmstudio.ai/docs/developer/openai-compat/chat-completions | OpenAI chat params |
| S15 | https://lmstudio.ai/docs/developer/openai-compat/models | /v1/models (no schema given) |
| S16 | https://lmstudio.ai/docs/developer/core/server and https://lmstudio.ai/docs/developer/rest | server start, 0.4.0 note |
Failed fetches (404, not used): raw.githubusercontent.com/ollama/ollama/main/docs/openai.md, docs/faq.md.

## 2. Protocol decision

Scarecrow binds the NATIVE API of each service, not the OpenAI-compatible layer:
- Ollama: native `/api/tags`, `/api/version`, `/api/chat` (S1, S2). Native exposes `options.num_ctx`, `keep_alive`, `done_reason`, and a version endpoint; the OpenAI layer cannot set num_ctx per request (S5: set via Modelfile) and has no version endpoint (UNKNOWN whether /v1 exposes one).
- LM Studio: native `/api/v1/models` and `/api/v1/chat` (S9-S11). Native gives `max_context_length`, `loaded_instances[].config.context_length`, per-request `context_length`, and `capabilities`. Caveat: native chat uses `input` + `system_prompt` (not a messages array) and is stateful by default (`store` default true); Scarecrow must send `store:false` and never `previous_response_id`.
- Fallback option for LM Studio only if 15.1 cannot use native chat: `/v1/chat/completions` (S8, S14), with no per-request context control and unspecified streaming/error details (UNKNOWN). Not the default binding.
Default remains the embedded backend; both adapters are opt-in.

## 3. Ollama adapter

Base: `http://127.0.0.1:11434` (S7: "Ollama binds 127.0.0.1 port 11434 by default").

### 3.1 Discovery / version / capability
- `GET /api/tags` -> `{"models":[{name, model, modified_at, size, digest, details:{parent_model, format, family, families, parameter_size, quantization_level}}]}` (S1). No transcript is involved.
- `GET /api/version` -> `{"version":"<string>"}` (S1). Minimum supported version: UNKNOWN (docs do not state per-field availability by version). Policy for 15.1: treat any response with a string `version` as reachable; do not gate on a number.
- `GET /api/ps` -> loaded models with size, digest, details, expiry, VRAM (S1); exact field names not captured here: UNKNOWN, do not bind in 15.1.
- `POST /api/show` `{model, verbose?}` -> modelfile, parameters, template, details, model_info, capabilities (S1). `capabilities` value vocabulary: UNKNOWN. Per-model max context key name inside `model_info`: UNKNOWN (architecture-prefixed key not documented in fetched text).

### 3.2 Completion: POST /api/chat (S1, S2)
Request: `model` (req), `messages` (req, `{role,content}`), `stream` (default TRUE), `format`, `options` (temperature, top_k, top_p, seed, num_ctx, ...), `keep_alive` (default "5m"), `think`, `tools`, `logprobs`, `top_logprobs`.
Scarecrow MUST send `stream` explicitly (default is true, easy to get wrong).
Non-streaming response: `{model, created_at, message:{role,content,[thinking],[tool_calls]}, done:true, done_reason, total_duration, load_duration, prompt_eval_count, prompt_eval_duration, eval_count, eval_duration}`. Durations are nanoseconds (S1). `done_reason` appears on final chunk; full value set UNKNOWN (example shows "stop").
Streaming: `application/x-ndjson`, one JSON object per line; chunks have `done:false` and a `message.content` fragment; final line `done:true` carries `done_reason` and the metrics (S1, S4). Truncation signal: absence of a `done:true` line is a protocol error.

### 3.3 Errors (S3)
- Non-stream: HTTP status + `{"error":"<message>"}` with `application/json`. Statuses: 200, 400, 404 (model missing), 429, 500, 502 (cloud only).
- Mid-stream: status stays 200; an NDJSON line `{"error":"..."}` appears among chunks.
- Overload: S7 says "it will respond with a 503"; 503 is absent from the S3 list: treat both as documented. Queue default `OLLAMA_MAX_QUEUE` 512; `OLLAMA_NUM_PARALLEL` default 1 (S7).

### 3.4 Cancellation
Official docs fetched contain NO statement on client-disconnect semantics (S4, S7). UNKNOWN. Scarecrow contract: cancel by closing the connection and enforcing its own finite timeout; do NOT assume the server stops generation; do not rely on server-side cancel. 15.1 fixture servers must model "client closed, server may continue".

### 3.5 Context / num_ctx
- Default: S7 states 4096; S6 states VRAM-tiered defaults (<24 GB: 4k, 24-48 GB: 32k, >=48 GB: 256k). The two official pages disagree; treat default as UNKNOWN/host-dependent.
- Overrides: `options.num_ctx` per request (S7), env `OLLAMA_CONTEXT_LENGTH` (S6, S7), Modelfile `PARAMETER num_ctx` (S5). Observe allocated context via `ollama ps` CLI CONTEXT column (S6); HTTP field name: UNKNOWN.
- Behavior when prompt exceeds num_ctx (truncate vs error): UNKNOWN in fetched text. Scarecrow must size the prompt itself and send an explicit `num_ctx`; a larger num_ctx may need more VRAM (S6).
- Changing `num_ctx` may reload the model: UNKNOWN.

### 3.6 Auth
Local server: no credentials (S5: any api_key "ignored by Ollama" on the OpenAI layer; native local needs none per S1, no auth described). Scarecrow sends no Authorization header. Cloud (`ollama.com`, `OLLAMA_API_KEY`) is out of scope and must be rejected. Loopback literal only (127.0.0.1 / [::1]); `OLLAMA_HOST` can expose other interfaces (S7), which Scarecrow rejects by endpoint policy.

### 3.7 Fictional fixtures

Discovery request: `GET http://127.0.0.1:11434/api/tags` (no body).
```json
{"models":[{"name":"example-model:latest","model":"example-model:latest","modified_at":"2026-01-01T00:00:00Z","size":1234567890,"digest":"0000000000000000000000000000000000000000000000000000000000000000","details":{"parent_model":"","format":"gguf","family":"example","families":["example"],"parameter_size":"7B","quantization_level":"Q4_K_M"}}]}
```
Version: `GET /api/version` -> `{"version":"0.0.0-fixture"}`

Completion request (non-streaming): `POST /api/chat`
```json
{"model":"example-model:latest","messages":[{"role":"user","content":"FIXTURE PROMPT"}],"stream":false,"options":{"num_ctx":8192,"temperature":0.2},"keep_alive":"5m"}
```
Response:
```json
{"model":"example-model:latest","created_at":"2026-01-01T00:00:01Z","message":{"role":"assistant","content":"FIXTURE REPLY"},"done":true,"done_reason":"stop","total_duration":1000000000,"load_duration":1000000,"prompt_eval_count":12,"prompt_eval_duration":100000000,"eval_count":5,"eval_duration":500000000}
```
Streaming response (3 NDJSON lines):
```
{"model":"example-model:latest","created_at":"2026-01-01T00:00:01Z","message":{"role":"assistant","content":"FIXTURE"},"done":false}
{"model":"example-model:latest","created_at":"2026-01-01T00:00:01Z","message":{"role":"assistant","content":" REPLY"},"done":false}
{"model":"example-model:latest","created_at":"2026-01-01T00:00:02Z","message":{"role":"assistant","content":""},"done":true,"done_reason":"stop","total_duration":1000000000,"load_duration":1000000,"prompt_eval_count":12,"prompt_eval_duration":100000000,"eval_count":5,"eval_duration":500000000}
```
Errors: `404 {"error":"model 'missing' not found"}` (message text fictional); mid-stream line `{"error":"an error was encountered while running the model"}` (S3 text).

## 4. LM Studio adapter

Base: `http://127.0.0.1:1234` (S8 documents port 1234 with host `localhost`; bind address and "serve on local network" default: UNKNOWN, pages not fetched/captured; Scarecrow connects to literal 127.0.0.1/[::1] only).

### 4.1 Discovery / version / capability
- `GET /api/v1/models` (S10), no parameters -> `{"models":[{type:"llm"|"embedding", publisher, key, display_name, architecture|null, quantization:{name|null,bits_per_weight|null}|null, size_bytes, params_string|null, loaded_instances:[{id, config:{context_length, eval_batch_size, parallel, flash_attention, ...}}], max_context_length, format:"gguf"|"mlx"|null, capabilities:{vision, trained_for_tool_use, reasoning}, description|null, variants, selected_variant}]}`. Only `type:"llm"` entries are candidates; skip `embedding`.
- Version endpoint: UNKNOWN (S16 documents none). Detection contract: presence of `/api/v1/models` returning the schema above implies LM Studio >= 0.4.0 (S9: v1 released with 0.4.0). Older servers (v0 `/api/v0/*`, OpenAI layer only) are unsupported by this adapter.
- `/v1/models` OpenAI listing exists (S15) but its response schema is UNKNOWN; not bound.
- Model load/unload/download endpoints exist (S9) and are UNSUPPORTED by Scarecrow (see section 5). JIT loading may list all downloaded models (S15), and a chat to an unloaded model may trigger a load (stream events `model_load.*`, S12); whether non-stream chat auto-loads: UNKNOWN.

### 4.2 Completion: POST /api/v1/chat (S11)
Request: `model`, `input` (string or array of objects), `system_prompt`, `stream` (default FALSE), `temperature`, `top_p`, `top_k`, `min_p`, `repeat_penalty`, `max_output_tokens`, `reasoning` ("off"|"low"|"medium"|"high"|"on"), `context_length`, `store` (default TRUE), `previous_response_id`, `integrations`.
Non-streaming response: `{model_instance_id, output:[{type:"message",content}|{type:"reasoning",content}|{type:"tool_call",...}|{type:"invalid_tool_call",...}], stats:{input_tokens, total_output_tokens, reasoning_output_tokens, tokens_per_second, time_to_first_token_seconds, model_load_time_seconds}, response_id}`. Scarecrow reads only `output[].type=="message"` content; reasoning content is never merged into summary text.
Streaming: SSE (`event: <type>` + `data: <json>`), `stream:true` (S12). Events: `chat.start`, `model_load.start`, `model_load.progress`, `prompt_processing.start` (others of the same family exist; full list not captured: UNKNOWN), `reasoning.delta`, `message.delta` (`content`), `error`, `chat.end` (`result` = aggregated non-stream shape). Completion = `chat.end`; stream ending without it is a protocol error.

### 4.3 Errors
- Streaming `error` event: `{"type":"error","error":{"type":"invalid_request","message":"...","code":"missing_required_parameter","param":"model"}}` (S12).
- Non-stream HTTP error body and 401 body: UNKNOWN (S11, S13 state not documented). Adapter must treat any non-2xx as failure and bound/redact the body.

### 4.4 Cancellation
UNKNOWN: no official page fetched documents client-disconnect semantics (S9/S16 "not covered"). Same Scarecrow contract as Ollama: close connection, own timeout, assume server may continue.

### 4.5 Context
- Per-request `context_length` (S11); `max_context_length` per model and `loaded_instances[].config.context_length` for the loaded context (S10). Behavior when `context_length` differs from a loaded instance (reload vs ignore) and on overflow: UNKNOWN. Scarecrow must prefer the loaded instance's context if present, never exceed `max_context_length`, and cap its own prompt.

### 4.6 Auth
S13: "By default, LM Studio does not require authentication"; optional token via `Authorization: Bearer <token>` when enabled in Developer > Server Settings. Scarecrow sends NO credentials; if the server demands a token (401/403), the adapter reports "authentication required, unsupported" and stops. 401 body shape UNKNOWN.

### 4.7 Fictional fixtures

Discovery: `GET http://127.0.0.1:1234/api/v1/models`
```json
{"models":[{"type":"llm","publisher":"example-pub","key":"example-pub/example-model","display_name":"Example Model","architecture":"example","quantization":{"name":"Q4_K_M","bits_per_weight":4.5},"size_bytes":1234567890,"params_string":"7B","loaded_instances":[{"id":"example-pub/example-model","config":{"context_length":8192,"eval_batch_size":512,"parallel":1,"flash_attention":true}}],"max_context_length":32768,"format":"gguf","capabilities":{"vision":false,"trained_for_tool_use":false,"reasoning":false},"description":null},{"type":"embedding","publisher":"example-pub","key":"example-pub/example-embed","display_name":"Example Embed","architecture":null,"quantization":null,"size_bytes":123456789,"params_string":null,"loaded_instances":[],"max_context_length":2048,"format":"gguf","capabilities":{"vision":false,"trained_for_tool_use":false,"reasoning":false},"description":null}]}
```
(`variants`/`selected_variant` omitted: shape for single-variant models UNKNOWN; adapter must treat as optional.)

Completion request (non-streaming): `POST /api/v1/chat`
```json
{"model":"example-pub/example-model","system_prompt":"FIXTURE SYSTEM","input":"FIXTURE PROMPT","stream":false,"store":false,"temperature":0.2,"context_length":8192,"max_output_tokens":512}
```
Response:
```json
{"model_instance_id":"example-pub/example-model","output":[{"type":"message","content":"FIXTURE REPLY"}],"stats":{"input_tokens":12,"total_output_tokens":5,"reasoning_output_tokens":0,"tokens_per_second":40.0,"time_to_first_token_seconds":0.1,"model_load_time_seconds":0.0},"response_id":"resp_fixture0000"}
```
Streaming (`stream:true`):
```
event: chat.start
data: {"type":"chat.start","model_instance_id":"example-pub/example-model"}

event: message.delta
data: {"type":"message.delta","content":"FIXTURE"}

event: message.delta
data: {"type":"message.delta","content":" REPLY"}

event: chat.end
data: {"type":"chat.end","result":{"model_instance_id":"example-pub/example-model","output":[{"type":"message","content":"FIXTURE REPLY"}],"stats":{"input_tokens":12,"tokens_per_second":40.0}}}
```
Streaming error: `data: {"type":"error","error":{"type":"invalid_request","message":"\"model\" is required","code":"missing_required_parameter","param":"model"}}`.

## 5. Unsupported capabilities (Scarecrow will not send / bind)

Both adapters: credentials or Authorization headers; non-loopback, DNS, redirected or proxied endpoints; cloud endpoints; tools/function calling, MCP/integrations, images/vision input, embeddings, `format`/structured output, logprobs; model pull/create/delete/load/unload/download (no automatic import of files into server stores); any retry that falls back to a remote or different backend; sending a transcript in any discovery/version probe.
Ollama-specific: `/v1/*` OpenAI layer, `/api/generate`, `/api/embed*`, `think`, `keep_alive` other than the default, `OLLAMA_*` env management, relying on `/api/ps` HTTP fields.
LM Studio-specific: `/v1/responses`, `/v1/completions`, Anthropic-compatible endpoint, stateful chat (`store` true, `previous_response_id`), `reasoning` parameter, `integrations`, `/api/v0/*`.
Unverified so far, therefore not relied on: minimum versions, server-side cancellation, overflow behavior, LM Studio HTTP error bodies, LM Studio bind default.

## 6. Admission note for Task 15.1
UNKNOWN items above must be handled by fixture servers as "unspecified": finite client timeout, bounded body size, malformed/truncated stream rejection, and unsupported-context refusal rather than server-trusting behavior. Main must accept these exact bytes (digest below) before 15.1 begins.

## 7. Digest canonicalization
`content-sha256` is the lowercase hex SHA-256 of the UTF-8 bytes of every byte of this file BEFORE the final line (all lines up to and including the newline preceding the `content-sha256:` line, LF line endings, no normalization). The final line is exactly `content-sha256: <hex>` followed by a newline.
content-sha256: caf47c57d2526dcf42905cc6acb48f06d2cc20ebdf578b0bb23713a293271f1d
