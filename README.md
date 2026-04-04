# synapse-turn-broker

Reference TURN credential broker for Synapse federated deployments.

It sits between Synapse and Cloudflare Realtime TURN so multiple homeservers can receive the same TURN credential set within a short time bucket.

## What it does
- accepts Synapse-style `POST /credentials {"ttl": ...}` requests
- authenticates callers with a Bearer token
- requests TURN credentials from Cloudflare Realtime TURN
- filters `turn:` / `turns:` URLs on port `:53`
- clamps TTL to a configured maximum
- shares one response across a short Redis cache bucket
- returns Matrix-style TURN credentials: `username`, `password`, `ttl`, `uris`

## Security model
Implemented in this reference repo:
- broker auth via Bearer token
- constant-time token comparison
- Redis internal-only, no published port
- broker only published on host `127.0.0.1:18765`
- Cloudflare API token loaded from file, never committed
- `Cache-Control: no-store`
- TTL upper bound enforcement
- simple Redis-backed rate limiting
- minimal error leakage on upstream failure

Recommended in production:
- put the public endpoint behind Caddy / nginx and HTTPS
- put the public endpoint behind Cloudflare Access or another edge auth layer
- allow only your Synapse egress IPs when practical
- rotate the broker token periodically
- keep Cloudflare API token and broker token in files, not inline env in Git

## Environment
Required:
- `TURN_BROKER_AUTH_TOKEN`
- `TURN_CLOUDFLARE_KEY_ID`
- `TURN_CLOUDFLARE_API_TOKEN_FILE`

Optional:
- `TURN_BROKER_CACHE_BUCKET_SECONDS` (default: `30`)
- `TURN_BROKER_MAX_TTL_SECONDS` (default: `3600`)
- `TURN_BROKER_REDIS_URL` (default: `redis://redis:6379/0`)
- `TURN_CLOUDFLARE_API_BASE_URL` (default: `https://rtc.live.cloudflare.com/v1`)
- `TURN_BROKER_RATE_LIMIT_WINDOW_SECONDS` (default: `60`)
- `TURN_BROKER_RATE_LIMIT_MAX_REQUESTS` (default: `120`)

## Local run
```bash
cp .env.example .env
mkdir -p secrets
# put Cloudflare TURN API token into ./secrets/turn_cloudflare_api_token
# edit .env and fill TURN_BROKER_AUTH_TOKEN + TURN_CLOUDFLARE_KEY_ID

docker compose up -d --build
curl -sS http://127.0.0.1:18765/healthz
curl -sS -X POST http://127.0.0.1:18765/credentials \
  -H 'Authorization: Bearer <token>' \
  -H 'Content-Type: application/json' \
  --data '{"ttl":3600}'
```

## Synapse config example
```yaml
turn_federation_deployment: true
turn_broker_url: https://turn-broker.example.com/credentials
turn_broker_api_token_path: /path/to/turn-broker-api-token
turn_user_lifetime: 1h
```

## Reverse proxy example
Expose `/healthz` and `/credentials` only, and proxy them to `127.0.0.1:18765`.
