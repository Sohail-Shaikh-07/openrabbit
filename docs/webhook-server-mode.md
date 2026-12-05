# Webhook And Server Mode

OpenRabbit v1.10 adds an optional self-hosted FastAPI webhook server (`openrabbit server`) for push-based GitHub pull request reviews and interactive `/openrabbit` pull request comments. Webhook mode reuses the same local review pipeline, repository context, PR memory, and command state as `openrabbit start` while staying disabled by default.

## Choosing Between Polling, Webhooks, And GitHub Actions

| Mode | Entry point | Inbound network needed | Good fit |
| --- | --- | --- | --- |
| Polling | `openrabbit start` | No | Local laptops, workstations behind NAT, or private environments that should never expose an HTTP port |
| Webhook server | `openrabbit server` | Yes (HTTPS proxy or tunnel) | Self-hosted servers, internal VM deployments, or teams wanting immediate push-based PR reviews without polling delay |
| GitHub Actions | `.github/workflows/*.yml` | No | Teams already running self-hosted or configured CI runners per pull request |

Polling and GitHub Actions remain unchanged. Keep using `openrabbit start` whenever you do not want to operate a public or reverse-proxied HTTPS endpoint.

## Required Configuration And Environment Variables

1. Configure `.openrabbit/config.yml` in your repository workspace:

```yaml
repository:
  target: owner/repo

github:
  token_env: GITHUB_TOKEN

webhook:
  enabled: true
  secret_env: GITHUB_WEBHOOK_SECRET
  allowed_events:
    - ping
    - pull_request
    - issue_comment
  max_payload_bytes: 1048576

model:
  provider: ollama
  model_name: qwen2.5-coder:7b
  base_model: qwen2.5-coder:7b
```

2. Export secrets through environment variables only (never put secret values inside `.openrabbit/config.yml` or `OPENRABBIT_WEBHOOK__...` overrides):

PowerShell:

```powershell
$env:GITHUB_TOKEN = "github_pat_your_token_here"
$env:GITHUB_WEBHOOK_SECRET = "your_long_random_webhook_secret"
```

macOS / Linux:

```bash
export GITHUB_TOKEN="github_pat_your_token_here"
export GITHUB_WEBHOOK_SECRET="your_long_random_webhook_secret"
```

Security rules enforced at startup and request time:

- `webhook.enabled` defaults to `false`; `POST /webhooks/github` returns `503` if disabled or if the secret environment variable is unset.
- Inline secret keys such as `webhook.secret` and `OPENRABBIT_WEBHOOK__SECRET` are rejected without printing the value.
- `webhook.secret_env` must be a valid environment variable identifier and cannot start with the reserved `OPENRABBIT_` prefix.
- `webhook.max_payload_bytes` bounds request bodies between `1024` bytes (`1 KiB`) and `10485760` bytes (`10 MiB`), returning `413` before reading unbounded streams.
- `webhook.allowed_events` accepts only `ping`, `pull_request`, and `issue_comment`.

## Required GitHub Token Permissions

Use a fine-grained Personal Access Token scoped to `repository.target` with:

- `Pull requests: Read and write` (fetches PR metadata/diffs and posts reviews or managed comments)
- `Issues: Read and write` (reads PR issue comments and linked issue context)
- `Contents: Read-only` (optional; useful when AST controls load bounded PR-head files)

## Starting The Local Or Self-Hosted Server

Verify your local model runtime first (for example, local desktop Ollama):

```bash
openrabbit model-health --workspace .
```

Start the webhook server bound to localhost (recommended behind a TLS reverse proxy):

```bash
openrabbit server --workspace . --host 127.0.0.1 --port 8000
```

Check server readiness:

```bash
curl http://127.0.0.1:8000/health
```

Expected response:

```json
{
  "status": "ok",
  "service": "openrabbit",
  "version": "1.10.0",
  "webhook_enabled": true
}
```

`/health` intentionally omits repository names, filesystem paths, and secret metadata. Interactive OpenAPI docs (`/docs`, `/redoc`, `/openapi.json`) are disabled on the webhook server surface.

## Reverse Proxy And TLS Exposure

Bind `openrabbit server` to `127.0.0.1` and terminate HTTPS in a reverse proxy such as Caddy or Nginx so GitHub delivers webhooks over TLS:

Example `Caddyfile`:

```text
reviews.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

Use `--host 0.0.0.0` only inside an isolated container or private network segment fronted by an ingress controller or firewall.

## Configuring The GitHub Repository Webhook

In GitHub, open `Settings -> Webhooks -> Add webhook` on `owner/repo`:

- **Payload URL**: `https://reviews.example.com/webhooks/github`
- **Content type**: `application/json` (required)
- **Secret**: Exact value stored in `GITHUB_WEBHOOK_SECRET`
- **SSL verification**: Enable SSL verification
- **Which events would you like to trigger this webhook?**: Let me select individual events:
  - `Pull requests`
  - `Issue comments`

When saved, GitHub sends a `ping` event. OpenRabbit verifies the `X-Hub-Signature-256` HMAC and `repository.full_name` match, then responds `202 Accepted` with `"dispatched": false` and `"reason": "ping_acknowledged"`.

## Supported Events And Shared Command Dispatch

| Event | Actionable triggers | Behavior |
| --- | --- | --- |
| `ping` | Any | Verifies signature and repository match; returns `202` with `dispatched: false` |
| `pull_request` | `opened`, `synchronize`, `reopened`, `ready_for_review` | Validates `repository.full_name` and nested `pull_request.base.repo.full_name` against `repository.target`, strips fork `head.repo` metadata, claims delivery ID, and runs incremental review in the background |
| `issue_comment` | `created` on a PR with `/openrabbit ...` or `@openrabbit ...` | Fetches canonical PR metadata from `repository.target` (ignoring untrusted URLs in the webhook payload) and dispatches `review`, `full review`, `improve`, `ask`, `summary`, `configuration`, `learn`, `pause`, `resume`, or `ignore` |

Non-actionable actions (such as `closed` PRs, issue comments on plain issues, or comments without an OpenRabbit command) return `202 Accepted` with `dispatched: false` and a safe reason code.

## Delivery State, Idempotency, And Privacy Boundaries

OpenRabbit tracks webhook deliveries in `.openrabbit/webhook-deliveries.sqlite3`:

- Actionable events require a valid `X-GitHub-Delivery` header.
- The first delivery atomically claims processing (`dispatched: true`).
- Concurrent in-progress or already-succeeded redeliveries of the same `X-GitHub-Delivery` return `202` with `dispatched: false` without running duplicate reviews.
- Failed or stale in-progress deliveries can be redelivered from GitHub's **Recent Deliveries** tab; OpenRabbit increments the attempt counter and retries safely.
- Reusing a delivery ID with different event, repository, PR, or operation metadata is rejected with `409 Conflict`.
- Privacy guarantee: the SQLite ledger stores only delivery IDs, event names, repository handles, PR numbers, operation kinds, statuses, timestamps, attempt counts, and exception class names. It never stores raw webhook bodies, secrets, tokens, model prompts, fork repository metadata, or raw exception messages.
- Polling isolation: running `openrabbit start` or `openrabbit start --once` does not touch `.openrabbit/webhook-deliveries.sqlite3`, while webhook command execution shares `.openrabbit/commands.json` and `.openrabbit/state/openrabbit.db` so pause/ignore/learnings and PR memory stay consistent.

## Troubleshooting

| Symptom / HTTP Status | Cause | Fix |
| --- | --- | --- |
| CLI exits with `webhook mode is disabled` | `webhook.enabled` is `false` | Set `webhook.enabled: true` in `.openrabbit/config.yml` or `OPENRABBIT_WEBHOOK__ENABLED=true` |
| CLI exits with `webhook secret is unavailable` | Secret env var is unset or empty | Export the variable named by `webhook.secret_env` (default `GITHUB_WEBHOOK_SECRET`) |
| `401 Unauthorized` (`GitHub webhook signature is invalid.`) | Mismatched secret or proxy altered raw request body | Ensure GitHub's webhook secret matches `GITHUB_WEBHOOK_SECRET` and your proxy forwards unmodified raw JSON bytes |
| `400 Bad Request` (`GitHub webhook event is missing or unsupported.`) | GitHub sent an unconfigured event (for example `push`) | Restrict GitHub webhook triggers to `Pull requests` and `Issue comments`, and check `webhook.allowed_events` |
| `400 Bad Request` (`repository.target` or `base repository` mismatch) | Webhook came from a different repo than `repository.target` | Point `repository.target` at the exact `owner/repo` configured in GitHub |
| `413 Content Too Large` | Webhook body exceeded `webhook.max_payload_bytes` | Raise `webhook.max_payload_bytes` (up to `10485760`) if your repository emits large PR payloads |
| `409 Conflict` | Same `X-GitHub-Delivery` reused with different event metadata | Use a fresh delivery UUID when testing manually with `curl` |
| Inbound HTTPS is blocked by firewall or corporate NAT | GitHub cannot reach your machine | Fall back to `openrabbit start --workspace . --repo owner/repo` for outbound-only polling |
