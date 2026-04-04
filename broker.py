import hmac
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from flask import Flask, jsonify, request
from redis import Redis

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
logger = logging.getLogger("turn-broker")

app = Flask(__name__)

BROKER_AUTH_TOKEN = os.environ.get("TURN_BROKER_AUTH_TOKEN", "").strip()
CLOUDFLARE_KEY_ID = os.environ.get("TURN_CLOUDFLARE_KEY_ID", "").strip()
CLOUDFLARE_API_TOKEN_FILE = os.environ.get(
    "TURN_CLOUDFLARE_API_TOKEN_FILE", "/run/secrets/turn_cloudflare_api_token"
).strip()
CLOUDFLARE_API_BASE_URL = os.environ.get(
    "TURN_CLOUDFLARE_API_BASE_URL", "https://rtc.live.cloudflare.com/v1"
).rstrip("/")
REDIS_URL = os.environ.get("TURN_BROKER_REDIS_URL", "redis://redis:6379/0")
CACHE_BUCKET_SECONDS = int(os.environ.get("TURN_BROKER_CACHE_BUCKET_SECONDS", "30"))
MAX_TTL_SECONDS = int(os.environ.get("TURN_BROKER_MAX_TTL_SECONDS", "3600"))
RATE_LIMIT_WINDOW_SECONDS = int(
    os.environ.get("TURN_BROKER_RATE_LIMIT_WINDOW_SECONDS", "60")
)
RATE_LIMIT_MAX_REQUESTS = int(os.environ.get("TURN_BROKER_RATE_LIMIT_MAX_REQUESTS", "120"))

if not BROKER_AUTH_TOKEN:
    raise RuntimeError("TURN_BROKER_AUTH_TOKEN is required")
if len(BROKER_AUTH_TOKEN) < 32:
    raise RuntimeError("TURN_BROKER_AUTH_TOKEN must be at least 32 chars")
if not CLOUDFLARE_KEY_ID:
    raise RuntimeError("TURN_CLOUDFLARE_KEY_ID is required")
if not os.path.isfile(CLOUDFLARE_API_TOKEN_FILE):
    raise RuntimeError("TURN_CLOUDFLARE_API_TOKEN_FILE does not exist")
if CACHE_BUCKET_SECONDS <= 0:
    raise RuntimeError("TURN_BROKER_CACHE_BUCKET_SECONDS must be > 0")
if MAX_TTL_SECONDS <= 0:
    raise RuntimeError("TURN_BROKER_MAX_TTL_SECONDS must be > 0")
if RATE_LIMIT_WINDOW_SECONDS <= 0:
    raise RuntimeError("TURN_BROKER_RATE_LIMIT_WINDOW_SECONDS must be > 0")
if RATE_LIMIT_MAX_REQUESTS <= 0:
    raise RuntimeError("TURN_BROKER_RATE_LIMIT_MAX_REQUESTS must be > 0")

redis_client = Redis.from_url(REDIS_URL, decode_responses=True)


def _load_cloudflare_api_token() -> str:
    with open(CLOUDFLARE_API_TOKEN_FILE, "r", encoding="utf-8") as f:
        token = f.read().strip()
    if not token:
        raise RuntimeError("Cloudflare API token file is empty")
    return token


def _extract_turn_credentials(response: dict[str, Any], ttl: int) -> dict[str, Any]:
    ice_servers = response.get("iceServers")
    if not isinstance(ice_servers, list):
        raise ValueError("Cloudflare TURN response did not include an iceServers list")

    username = None
    password = None
    uris: list[str] = []

    for ice_server in ice_servers:
        if not isinstance(ice_server, dict):
            continue

        urls = ice_server.get("urls")
        if isinstance(urls, str):
            candidates = [urls]
        elif isinstance(urls, list):
            candidates = [u for u in urls if isinstance(u, str)]
        else:
            continue

        turn_urls = [
            u
            for u in candidates
            if u.startswith(("turn:", "turns:")) and ":53" not in u.split("?", 1)[0]
        ]
        if not turn_urls:
            continue

        ice_username = ice_server.get("username")
        ice_password = ice_server.get("credential")
        if not isinstance(ice_username, str) or not isinstance(ice_password, str):
            continue

        if username is None:
            username = ice_username
            password = ice_password
        elif username != ice_username or password != ice_password:
            raise ValueError("Cloudflare TURN response contained multiple credentials")

        for uri in turn_urls:
            if uri not in uris:
                uris.append(uri)

    if not username or not password or not uris:
        raise ValueError("Cloudflare TURN response did not include TURN credentials")

    return {
        "username": username,
        "password": password,
        "ttl": ttl,
        "uris": uris,
    }


def _fetch_from_cloudflare(ttl: int) -> dict[str, Any]:
    api_token = _load_cloudflare_api_token()
    key_id = urllib.parse.quote(CLOUDFLARE_KEY_ID, safe="")
    url = (
        f"{CLOUDFLARE_API_BASE_URL}/turn/keys/"
        f"{key_id}/credentials/generate-ice-servers"
    )
    req = urllib.request.Request(
        url,
        data=json.dumps({"ttl": ttl}).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_token}",
            "Content-Type": "application/json",
            "User-Agent": "curl/7.81.0",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read().decode("utf-8")
            data = json.loads(body)
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        logger.warning("Cloudflare TURN API error status=%s body=%s", e.code, body[:300])
        raise

    if not isinstance(data, dict):
        raise ValueError("Cloudflare TURN API returned a non-object response")

    return _extract_turn_credentials(data, ttl)


def _bucket_cache_key(ttl: int) -> tuple[str, int]:
    now = int(time.time())
    bucket = now // CACHE_BUCKET_SECONDS
    expires_in = (bucket + 1) * CACHE_BUCKET_SECONDS - now + 5
    return f"turn-broker:v1:ttl:{ttl}:bucket:{bucket}", expires_in


def _client_identity() -> str:
    forwarded = request.headers.get("CF-Connecting-IP") or request.headers.get(
        "X-Forwarded-For", ""
    )
    if forwarded:
        return forwarded.split(",", 1)[0].strip() or "unknown"
    return request.remote_addr or "unknown"


def _check_rate_limit() -> None:
    identity = _client_identity()
    bucket = int(time.time()) // RATE_LIMIT_WINDOW_SECONDS
    key = f"turn-broker:ratelimit:{identity}:{bucket}"
    count = redis_client.incr(key)
    if count == 1:
        redis_client.expire(key, RATE_LIMIT_WINDOW_SECONDS + 5)
    if count > RATE_LIMIT_MAX_REQUESTS:
        raise PermissionError("rate limit exceeded")


def _require_auth() -> None:
    auth = request.headers.get("Authorization", "")
    expected = f"Bearer {BROKER_AUTH_TOKEN}"
    if not hmac.compare_digest(auth, expected):
        raise PermissionError("invalid bearer token")


@app.after_request
def _set_security_headers(resp):
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


@app.get("/healthz")
def healthz():
    redis_client.ping()
    return jsonify({"ok": True})


@app.post("/credentials")
def credentials():
    try:
        _require_auth()
        _check_rate_limit()
    except PermissionError as e:
        if str(e) == "rate limit exceeded":
            return jsonify({"error": "rate_limited"}), 429
        return jsonify({"error": "unauthorized"}), 401

    payload = request.get_json(silent=True) or {}
    raw_ttl = payload.get("ttl", MAX_TTL_SECONDS)
    try:
        ttl = int(raw_ttl)
    except (TypeError, ValueError):
        return jsonify({"error": "ttl must be an integer"}), 400

    if ttl <= 0:
        return jsonify({"error": "ttl must be > 0"}), 400

    ttl = min(ttl, MAX_TTL_SECONDS)

    cache_key, expires_in = _bucket_cache_key(ttl)
    cached = redis_client.get(cache_key)
    if cached:
        return app.response_class(cached, mimetype="application/json")

    try:
        response = _fetch_from_cloudflare(ttl)
    except Exception:
        logger.exception("failed to fetch TURN credentials from Cloudflare")
        return jsonify({"error": "upstream_failure"}), 502

    body = json.dumps(response, separators=(",", ":"))
    redis_client.set(cache_key, body, ex=expires_in)
    return app.response_class(body, mimetype="application/json")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)
