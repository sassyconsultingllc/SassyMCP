// Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
// SPDX-License-Identifier: Apache-2.0
// SassyMCP OAuth Proxy Worker
//
// Sits between claude.ai (OAuth 2.1 client) and the SassyMCP bridge
// (static bearer token). Handles DCR, consent, PKCE, token issuance,
// and proxies /mcp calls with the upstream bearer injected.
//
// Secrets (set via `wrangler secret put`):
//   PRE_AUTH_SECRET      — pasted by user on consent screen. At least 24
//                          characters, or every route answers 500.
//                          Changing it revokes every code and token.
//   UPSTREAM_BEARER      — forwarded as the upstream Authorization header
//
// Vars (in wrangler.toml):
//   UPSTREAM_URL         — your SassyMCP bridge, e.g. https://mcp.<your-domain>.tld/mcp
//
// KV (binding OAUTH_KV):
//   client:<client_id>   — {client_id, redirect_uris[]}; expires after 1 day
//                          unless a consent is approved, then 90 days from
//                          the last approval or token issue
//   code:<auth_code>     — {client_id, redirect_uri, code_challenge, expires_at, kv}
//   token:<access_token> — {client_id, issued_at, expires_at, kv, refresh}
//   refresh:<token>      — {client_id, issued_at, chain_started, kv, access}
//   fail:ip:<ip>, fail:global — wrong-secret counters {count, first, blocked_until}
//   reg:ip:<ip>          — registrations from one address {count, first}
//
// `kv` is the key version: a hash of PRE_AUTH_SECRET. A record made under
// another secret is refused, so rotating the secret revokes everything.
//
// KV has no atomic increment and is eventually consistent, so the counters
// are best effort: parallel requests can each be counted once fewer.

const JSON_HEADERS = { "Content-Type": "application/json" };
// CORS * is required for MCP OAuth 2.1 DCR: Claude Web (and other hosted
// clients) call /register and /token from origins we do not control.
// Authorization is PKCE + PRE_AUTH_SECRET, not origin allowlisting.
const CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, Authorization, mcp-protocol-version",
    "Access-Control-Max-Age": "86400",
};

const MIN_SECRET_LENGTH = 24;
const ACCESS_TTL_S = 3600;
const REFRESH_TTL_S = 30 * 24 * 3600;        // one refresh token: 30 days
const REFRESH_CHAIN_MAX_S = 90 * 24 * 3600;  // from first issue, however often rotated
const CLIENT_PENDING_TTL_S = 24 * 3600;      // registered, never approved
const CLIENT_APPROVED_TTL_S = 90 * 24 * 3600;
const REGISTER_WINDOW_S = 3600;
const REGISTER_MAX_PER_IP = 10;
const MAX_REGISTER_BODY = 8192;
const MAX_REDIRECT_URIS = 10;
// Wrong PRE_AUTH_SECRET submissions.
const FAIL_WINDOW_S = 3600;
const IP_BACKOFF_MAX_S = 300;   // 1s, 2s, 4s ... after each failure
const IP_FAIL_LIMIT = 10;       // then locked for IP_LOCK_S
const IP_LOCK_S = 3600;
const GLOBAL_FAIL_LIMIT = 100;  // from all addresses together
const GLOBAL_LOCK_S = 900;

const HTML_HEADERS = {
    "Content-Type": "text/html; charset=utf-8",
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
};
// No form-action: Chrome applies it to the redirect that follows the form
// post, which goes to the client's redirect_uri.
function htmlHeaders(nonce) {
    return {
        ...HTML_HEADERS,
        "Content-Security-Policy":
            `default-src 'none'; style-src 'nonce-${nonce}'; base-uri 'none'; frame-ancestors 'none'`,
    };
}

// --- Crypto helpers ----------------------------------------------
function b64url(bytes) {
    return btoa(String.fromCharCode(...new Uint8Array(bytes)))
        .replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
function randomToken(n = 32) {
    const b = new Uint8Array(n);
    crypto.getRandomValues(b);
    return b64url(b);
}
async function sha256(s) {
    const buf = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(s));
    return b64url(buf);
}

// --- Configuration and key version -------------------------------
function configError(env) {
    const secret = env.PRE_AUTH_SECRET || "";
    if (secret.length >= MIN_SECRET_LENGTH) return null;
    return errorJson("server_error",
        `PRE_AUTH_SECRET is ${secret ? "too short" : "not set"}: it must be at least `
        + `${MIN_SECRET_LENGTH} characters. Set it with \`wrangler secret put PRE_AUTH_SECRET\`.`,
        500);
}
async function keyVersion(env) {
    return sha256(`sassymcp-oauth key version 1\n${env.PRE_AUTH_SECRET}`);
}
function clientIp(request) {
    return request.headers.get("CF-Connecting-IP") || "unknown";
}

// --- Failure counters --------------------------------------------
async function blockedFor(env, key, now) {
    const rec = await env.OAUTH_KV.get(key, "json");
    if (!rec || !(rec.blocked_until > now)) return 0;
    return Math.ceil((rec.blocked_until - now) / 1000);
}
async function recordFailure(env, key, now, { limit, lockS, backoff }) {
    let rec = await env.OAUTH_KV.get(key, "json");
    if (!rec || now - rec.first > FAIL_WINDOW_S * 1000) {
        rec = { count: 0, first: now, blocked_until: 0 };
    }
    rec.count += 1;
    if (rec.count >= limit) {
        rec.blocked_until = now + lockS * 1000;
    } else if (backoff) {
        rec.blocked_until = now + Math.min(2 ** (rec.count - 1), IP_BACKOFF_MAX_S) * 1000;
    }
    await env.OAUTH_KV.put(key, JSON.stringify(rec),
        { expirationTtl: FAIL_WINDOW_S + lockS });
    return rec;
}

// --- JSON responses ----------------------------------------------
function jsonResponse(obj, status = 200, extraHeaders = {}) {
    return new Response(JSON.stringify(obj), {
        status,
        headers: { ...JSON_HEADERS, ...CORS_HEADERS, ...extraHeaders },
    });
}
function errorJson(error, description, status = 400) {
    return jsonResponse({ error, error_description: description }, status);
}

// --- Handlers ----------------------------------------------------

// GET /.well-known/oauth-authorization-server
function wellKnownAuthServer(origin) {
    return jsonResponse({
        issuer: origin,
        authorization_endpoint: `${origin}/authorize`,
        token_endpoint: `${origin}/token`,
        registration_endpoint: `${origin}/register`,
        revocation_endpoint: `${origin}/revoke`,
        revocation_endpoint_auth_methods_supported: ["none"],
        response_types_supported: ["code"],
        grant_types_supported: ["authorization_code", "refresh_token"],
        code_challenge_methods_supported: ["S256"],
        token_endpoint_auth_methods_supported: ["none", "client_secret_post"],
        scopes_supported: ["mcp"],
    });
}

// GET /.well-known/oauth-protected-resource
function wellKnownProtectedResource(origin) {
    return jsonResponse({
        resource: `${origin}/mcp`,
        authorization_servers: [origin],
        bearer_methods_supported: ["header"],
        scopes_supported: ["mcp"],
    });
}

// POST /register  — Dynamic Client Registration (RFC 7591)
async function handleRegister(request, env) {
    if (request.method !== "POST") return errorJson("invalid_request", "POST required", 405);
    let body;
    try {
        const text = await request.text();
        if (text.length > MAX_REGISTER_BODY) {
            return errorJson("invalid_request", "Request body too large", 413);
        }
        body = JSON.parse(text);
    } catch { return errorJson("invalid_request", "Invalid JSON", 400); }
    if (!body || typeof body !== "object") return errorJson("invalid_request", "Invalid JSON", 400);

    const redirect_uris = Array.isArray(body.redirect_uris) ? body.redirect_uris : [];
    if (redirect_uris.length === 0) {
        return errorJson("invalid_redirect_uri", "redirect_uris required", 400);
    }
    if (redirect_uris.length > MAX_REDIRECT_URIS) {
        return errorJson("invalid_redirect_uri", `at most ${MAX_REDIRECT_URIS} redirect_uris`, 400);
    }
    for (const uri of redirect_uris) {
        try {
            const u = new URL(uri);
            const loopback = u.hostname === "localhost" || u.hostname === "127.0.0.1";
            if (u.protocol !== "https:" && !(u.protocol === "http:" && loopback)) {
                return errorJson("invalid_redirect_uri", `non-https redirect: ${uri}`, 400);
            }
        } catch {
            return errorJson("invalid_redirect_uri", `malformed: ${uri}`, 400);
        }
    }

    // Registration is open by design (DCR), so it is capped per address.
    const now = Date.now();
    const regKey = `reg:ip:${clientIp(request)}`;
    let reg = await env.OAUTH_KV.get(regKey, "json");
    if (!reg || now - reg.first > REGISTER_WINDOW_S * 1000) reg = { count: 0, first: now };
    if (reg.count >= REGISTER_MAX_PER_IP) {
        const wait = Math.max(1, Math.ceil((reg.first + REGISTER_WINDOW_S * 1000 - now) / 1000));
        return jsonResponse({ error: "too_many_requests",
            error_description: "Too many client registrations from this address" },
            429, { "Retry-After": String(wait) });
    }
    reg.count += 1;
    await env.OAUTH_KV.put(regKey, JSON.stringify(reg), { expirationTtl: REGISTER_WINDOW_S });

    const client_id = `c_${randomToken(16)}`;
    const record = {
        client_id,
        client_name: String(body.client_name || "unknown").slice(0, 100),
        redirect_uris,
        token_endpoint_auth_method: body.token_endpoint_auth_method || "none",
        grant_types: body.grant_types || ["authorization_code", "refresh_token"],
        response_types: body.response_types || ["code"],
        created_at: now,
    };
    await env.OAUTH_KV.put(`client:${client_id}`, JSON.stringify(record),
        { expirationTtl: CLIENT_PENDING_TTL_S });

    return jsonResponse({
        client_id,
        client_id_issued_at: Math.floor(record.created_at / 1000),
        redirect_uris,
        token_endpoint_auth_method: record.token_endpoint_auth_method,
        grant_types: record.grant_types,
        response_types: record.response_types,
    }, 201);
}

// GET /authorize — render consent; POST /authorize — complete flow
async function handleAuthorize(request, env, origin) {
    const url = new URL(request.url);
    const params = request.method === "POST"
        ? await request.formData()
        : url.searchParams;

    const client_id = params.get("client_id");
    const redirect_uri = params.get("redirect_uri");
    const response_type = params.get("response_type");
    const state = params.get("state") || "";
    const code_challenge = params.get("code_challenge");
    const code_challenge_method = params.get("code_challenge_method");
    const scope = params.get("scope") || "mcp";

    if (!client_id || !redirect_uri || response_type !== "code") {
        return errorJson("invalid_request", "Missing client_id, redirect_uri, or response_type=code", 400);
    }
    if (code_challenge_method !== "S256" || !code_challenge) {
        return errorJson("invalid_request", "PKCE S256 required", 400);
    }

    const client = await env.OAUTH_KV.get(`client:${client_id}`, "json");
    if (!client) return errorJson("invalid_client", "Unknown client_id", 400);
    if (!client.redirect_uris.includes(redirect_uri)) {
        return errorJson("invalid_redirect_uri", "redirect_uri not registered for this client", 400);
    }

    if (request.method === "GET") {
        return renderConsent({ client, redirect_uri, state, code_challenge, scope, origin });
    }

    // POST = submission of consent form
    const now = Date.now();
    const ipKey = `fail:ip:${clientIp(request)}`;
    const wait = Math.max(await blockedFor(env, ipKey, now),
                          await blockedFor(env, "fail:global", now));
    if (wait > 0) {
        // Locked: the submitted secret is not looked at, so a guess made
        // during the wait learns nothing.
        return renderConsent({ client, redirect_uri, state, code_challenge, scope, origin,
            error: `Too many wrong attempts. Try again in ${wait} seconds.`,
            status: 429, retryAfter: wait });
    }
    const submitted = params.get("pre_auth_secret") || "";
    const expected = env.PRE_AUTH_SECRET || "";
    // Both sides are hashed with SHA-256 and the digests compared over
    // their full length, so neither content nor length is leaked.
    const ok = expected.length >= MIN_SECRET_LENGTH && submitted.length > 0
        && await timingSafeEqual(submitted, expected);
    if (!ok) {
        const rec = await recordFailure(env, ipKey, now,
            { limit: IP_FAIL_LIMIT, lockS: IP_LOCK_S, backoff: true });
        await recordFailure(env, "fail:global", now,
            { limit: GLOBAL_FAIL_LIMIT, lockS: GLOBAL_LOCK_S, backoff: false });
        const retryAfter = Math.ceil((rec.blocked_until - now) / 1000);
        return renderConsent({ client, redirect_uri, state, code_challenge, scope, origin,
            error: `Incorrect pre-auth secret. Try again in ${retryAfter} seconds.`,
            retryAfter });
    }
    await env.OAUTH_KV.delete(ipKey);
    // An approved client is kept; one nobody approved expires in a day.
    await env.OAUTH_KV.put(`client:${client_id}`, JSON.stringify(client),
        { expirationTtl: CLIENT_APPROVED_TTL_S });

    const code = randomToken(32);
    const codeRecord = {
        client_id,
        redirect_uri,
        code_challenge,
        scope,
        expires_at: now + 60_000, // 60s
        kv: await keyVersion(env),
    };
    await env.OAUTH_KV.put(`code:${code}`, JSON.stringify(codeRecord), { expirationTtl: 120 });

    const redirect = new URL(redirect_uri);
    redirect.searchParams.set("code", code);
    if (state) redirect.searchParams.set("state", state);
    return new Response(null, {
        status: 302,
        headers: { "Location": redirect.toString(), "Cache-Control": "no-store",
                   "Referrer-Policy": "no-referrer" },
    });
}

// SHA-256 hash compare — defeats both length-leak and JIT timing leaks
// the original constant-time-style JS loop was vulnerable to.
//
// The old implementation had two issues:
//   1. The early-return on length-mismatch revealed the expected length
//      (an attacker could measure response time across guesses).
//   2. A byte-by-byte JS loop with String.charCodeAt is constant-time
//      at the source level only; V8 can add early exits during JIT,
//      and charCodeAt in a hot loop is not a primitive the engine
//      treats as constant-time.
//
// crypto.subtle.digest runs in native runtime code over the full input
// regardless of content; comparing equal-length SHA-256 digests with a
// constant-time byte loop on Uint8Array removes both leaks.
async function timingSafeEqual(a, b) {
    const enc = new TextEncoder();
    const [ah, bh] = await Promise.all([
        crypto.subtle.digest("SHA-256", enc.encode(a)),
        crypto.subtle.digest("SHA-256", enc.encode(b)),
    ]);
    const av = new Uint8Array(ah);
    const bv = new Uint8Array(bh);
    let diff = 0;
    for (let i = 0; i < av.length; i++) diff |= av[i] ^ bv[i];
    return diff === 0;
}

function renderConsent({ client, redirect_uri, state, code_challenge, scope, origin, error, status, retryAfter }) {
    const nonce = randomToken(16);
    const safeClient = escapeHtml(client.client_name);
    const safeRedirect = escapeHtml(redirect_uri);
    const errorHtml = error ? `<p class="err">${escapeHtml(error)}</p>` : "";
    const body = `<!doctype html>
<html><head><meta charset="utf-8">
<title>Authorize ${safeClient} — SassyMCP</title>
<style nonce="${nonce}">
  body { font-family: system-ui, -apple-system, Segoe UI, sans-serif; background: #0b0d10; color: #e6e6e6; max-width: 520px; margin: 60px auto; padding: 0 20px; }
  h1 { font-size: 22px; margin-bottom: 4px; }
  .sub { color: #888; margin-bottom: 28px; }
  .card { background: #15181c; border: 1px solid #2a2f36; border-radius: 8px; padding: 22px; }
  label { display: block; font-size: 13px; color: #a9b1bb; margin-bottom: 6px; }
  input[type=password] { width: 100%; padding: 10px 12px; border: 1px solid #2a2f36; border-radius: 6px; background: #0b0d10; color: #e6e6e6; font-size: 14px; box-sizing: border-box; }
  button { margin-top: 16px; padding: 10px 18px; background: #3b82f6; color: white; border: 0; border-radius: 6px; font-size: 14px; cursor: pointer; }
  button:hover { background: #2563eb; }
  .err { color: #f87171; font-size: 13px; margin: 10px 0; }
  .meta { font-size: 12px; color: #666; margin-top: 14px; word-break: break-all; }
  code { background: #1f242b; padding: 2px 6px; border-radius: 3px; font-size: 12px; }
</style>
</head><body>
<h1>Authorize connection</h1>
<p class="sub">Client <strong>${safeClient}</strong> wants to access SassyMCP.</p>
<div class="card">
  <form method="post" action="/authorize">
    <input type="hidden" name="client_id" value="${escapeHtml(client.client_id)}">
    <input type="hidden" name="redirect_uri" value="${safeRedirect}">
    <input type="hidden" name="response_type" value="code">
    <input type="hidden" name="state" value="${escapeHtml(state)}">
    <input type="hidden" name="code_challenge" value="${escapeHtml(code_challenge)}">
    <input type="hidden" name="code_challenge_method" value="S256">
    <input type="hidden" name="scope" value="${escapeHtml(scope)}">
    ${errorHtml}
    <label for="pre_auth_secret">Pre-auth secret</label>
    <input id="pre_auth_secret" name="pre_auth_secret" type="password" autofocus autocomplete="off" required>
    <button type="submit">Authorize</button>
  </form>
  <div class="meta">Redirect: <code>${safeRedirect}</code></div>
</div>
</body></html>`;
    const headers = htmlHeaders(nonce);
    if (retryAfter) headers["Retry-After"] = String(retryAfter);
    return new Response(body, { status: status || (error ? 400 : 200), headers });
}

function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, c => ({
        "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"
    }[c]));
}

// POST /token
async function handleToken(request, env) {
    if (request.method !== "POST") return errorJson("invalid_request", "POST required", 405);
    const form = await request.formData();
    const grant_type = form.get("grant_type");

    if (grant_type === "authorization_code") {
        return await exchangeAuthCode(form, env);
    }
    if (grant_type === "refresh_token") {
        return await refreshAccessToken(form, env);
    }
    return errorJson("unsupported_grant_type", `grant_type=${grant_type}`, 400);
}

async function exchangeAuthCode(form, env) {
    const code = form.get("code");
    const client_id = form.get("client_id");
    const redirect_uri = form.get("redirect_uri");
    const code_verifier = form.get("code_verifier");

    if (!code || !client_id || !redirect_uri || !code_verifier) {
        return errorJson("invalid_request", "Missing required params");
    }

    const record = await env.OAUTH_KV.get(`code:${code}`, "json");
    if (!record) return errorJson("invalid_grant", "Unknown or expired code");
    await env.OAUTH_KV.delete(`code:${code}`); // single-use

    if (record.expires_at < Date.now()) return errorJson("invalid_grant", "Code expired");
    if (record.kv !== await keyVersion(env)) return errorJson("invalid_grant", "Code was revoked");
    if (record.client_id !== client_id) return errorJson("invalid_grant", "client_id mismatch");
    if (record.redirect_uri !== redirect_uri) return errorJson("invalid_grant", "redirect_uri mismatch");

    const verifierHash = await sha256(code_verifier);
    if (verifierHash !== record.code_challenge) {
        return errorJson("invalid_grant", "PKCE verifier mismatch");
    }

    return await issueTokenPair(client_id, record.scope, env, Date.now());
}

async function refreshAccessToken(form, env) {
    const refresh_token = form.get("refresh_token");
    const client_id = form.get("client_id");
    if (!refresh_token) return errorJson("invalid_request", "refresh_token required");

    const record = await env.OAUTH_KV.get(`refresh:${refresh_token}`, "json");
    if (!record) return errorJson("invalid_grant", "Unknown refresh_token");
    if (client_id && record.client_id !== client_id) {
        return errorJson("invalid_grant", "client_id mismatch");
    }

    // Rotate: invalidate old refresh token, issue new pair
    await env.OAUTH_KV.delete(`refresh:${refresh_token}`);
    if (record.access) await env.OAUTH_KV.delete(`token:${record.access}`);
    if (record.kv !== await keyVersion(env)) {
        return errorJson("invalid_grant", "refresh_token was revoked");
    }
    // Rotation does not extend the sign-in: it ends REFRESH_CHAIN_MAX_S
    // after the first token of the chain was issued.
    const chainStarted = record.chain_started || record.issued_at || 0;
    if (Date.now() - chainStarted >= REFRESH_CHAIN_MAX_S * 1000) {
        return errorJson("invalid_grant", "Sign-in expired; authorize again");
    }
    return await issueTokenPair(record.client_id, record.scope, env, chainStarted);
}

// POST /revoke — RFC 7009. Always 200: an unknown token is not an error.
async function handleRevoke(request, env) {
    if (request.method !== "POST") return errorJson("invalid_request", "POST required", 405);
    let form;
    try { form = await request.formData(); }
    catch { return errorJson("invalid_request", "form body required"); }
    const token = form.get("token");
    if (!token || typeof token !== "string") return errorJson("invalid_request", "token required");
    const client_id = form.get("client_id");
    const done = new Response(null, { status: 200, headers: { ...CORS_HEADERS, "Cache-Control": "no-store" } });

    // The token and the one issued with it go together.
    for (const [kind, other] of [["token", "refresh"], ["refresh", "token"]]) {
        const record = await env.OAUTH_KV.get(`${kind}:${token}`, "json");
        if (!record) continue;
        if (client_id && record.client_id !== client_id) return done;
        await env.OAUTH_KV.delete(`${kind}:${token}`);
        const paired = kind === "token" ? record.refresh : record.access;
        if (paired) await env.OAUTH_KV.delete(`${other}:${paired}`);
        return done;
    }
    return done;
}

async function issueTokenPair(client_id, scope, env, chainStarted) {
    const client = await env.OAUTH_KV.get(`client:${client_id}`, "json");
    if (!client) return errorJson("invalid_client", "Unknown or expired client_id");

    const access_token = randomToken(32);
    const refresh_token = randomToken(32);
    const expiresInSec = ACCESS_TTL_S;
    const now = Date.now();
    const kv = await keyVersion(env);
    const chainLeft = Math.floor((chainStarted + REFRESH_CHAIN_MAX_S * 1000 - now) / 1000);

    await env.OAUTH_KV.put(
        `token:${access_token}`,
        JSON.stringify({ client_id, scope, issued_at: now, expires_at: now + expiresInSec * 1000,
                         kv, refresh: refresh_token }),
        { expirationTtl: expiresInSec + 60 }
    );
    await env.OAUTH_KV.put(
        `refresh:${refresh_token}`,
        JSON.stringify({ client_id, scope, issued_at: now, chain_started: chainStarted,
                         kv, access: access_token }),
        { expirationTtl: Math.max(60, Math.min(REFRESH_TTL_S, chainLeft)) }
    );
    await env.OAUTH_KV.put(`client:${client_id}`, JSON.stringify(client),
        { expirationTtl: CLIENT_APPROVED_TTL_S });

    return jsonResponse({
        access_token,
        token_type: "Bearer",
        expires_in: expiresInSec,
        refresh_token,
        scope,
    }, 200, { "Cache-Control": "no-store", "Pragma": "no-cache" });
}

// ANY /mcp — verify token, proxy to upstream with injected bearer
async function handleMcpProxy(request, env, origin) {
    const auth = request.headers.get("Authorization") || "";
    const match = auth.match(/^Bearer\s+(.+)$/i);
    if (!match) {
        return new Response(JSON.stringify({ error: "unauthorized" }), {
            status: 401,
            headers: {
                ...JSON_HEADERS, ...CORS_HEADERS,
                "WWW-Authenticate": `Bearer resource_metadata="${origin}/.well-known/oauth-protected-resource"`,
            },
        });
    }
    const token = match[1];
    const record = await env.OAUTH_KV.get(`token:${token}`, "json");
    if (!record) {
        return new Response(JSON.stringify({ error: "invalid_token" }), {
            status: 401,
            headers: {
                ...JSON_HEADERS, ...CORS_HEADERS,
                "WWW-Authenticate": `Bearer error="invalid_token", resource_metadata="${origin}/.well-known/oauth-protected-resource"`,
            },
        });
    }
    if (record.kv !== await keyVersion(env)) {
        // Issued under a PRE_AUTH_SECRET that has since been changed.
        await env.OAUTH_KV.delete(`token:${token}`);
        return new Response(JSON.stringify({ error: "invalid_token", error_description: "revoked" }), {
            status: 401,
            headers: {
                ...JSON_HEADERS, ...CORS_HEADERS,
                "WWW-Authenticate": `Bearer error="invalid_token", error_description="revoked", resource_metadata="${origin}/.well-known/oauth-protected-resource"`,
            },
        });
    }
    if (record.expires_at < Date.now()) {
        await env.OAUTH_KV.delete(`token:${token}`);
        return new Response(JSON.stringify({ error: "invalid_token", error_description: "expired" }), {
            status: 401,
            headers: {
                ...JSON_HEADERS, ...CORS_HEADERS,
                "WWW-Authenticate": `Bearer error="invalid_token", error_description="expired"`,
            },
        });
    }

    // Build upstream request
    const upstreamHeaders = new Headers(request.headers);
    upstreamHeaders.set("Authorization", `Bearer ${env.UPSTREAM_BEARER}`);
    upstreamHeaders.delete("host");
    upstreamHeaders.delete("cf-connecting-ip");
    upstreamHeaders.delete("cf-ipcountry");
    upstreamHeaders.delete("cf-ray");
    upstreamHeaders.delete("cf-visitor");

    const upstream = await fetch(env.UPSTREAM_URL, {
        method: request.method,
        headers: upstreamHeaders,
        body: ["GET","HEAD"].includes(request.method) ? undefined : request.body,
    });

    const respHeaders = new Headers(upstream.headers);
    for (const [k, v] of Object.entries(CORS_HEADERS)) respHeaders.set(k, v);

    return new Response(upstream.body, {
        status: upstream.status,
        statusText: upstream.statusText,
        headers: respHeaders,
    });
}

// --- Router ------------------------------------------------------
export default {
    async fetch(request, env, ctx) {
        const url = new URL(request.url);
        const origin = `${url.protocol}//${url.host}`;

        if (request.method === "OPTIONS") {
            return new Response(null, { status: 204, headers: CORS_HEADERS });
        }

        // A short or missing PRE_AUTH_SECRET stops everything, loudly.
        const misconfigured = configError(env);
        if (misconfigured) return misconfigured;

        // Well-known metadata
        if (url.pathname === "/.well-known/oauth-authorization-server") {
            return wellKnownAuthServer(origin);
        }
        if (url.pathname === "/.well-known/oauth-protected-resource" ||
            url.pathname === "/.well-known/oauth-protected-resource/mcp") {
            return wellKnownProtectedResource(origin);
        }

        // OAuth endpoints
        if (url.pathname === "/register")   return handleRegister(request, env);
        if (url.pathname === "/authorize")  return handleAuthorize(request, env, origin);
        if (url.pathname === "/token")      return handleToken(request, env);
        if (url.pathname === "/revoke")     return handleRevoke(request, env);

        // MCP proxy (both /mcp and /mcp/ and /mcp/anything)
        if (url.pathname === "/mcp" || url.pathname.startsWith("/mcp/")) {
            return handleMcpProxy(request, env, origin);
        }

        // Health
        if (url.pathname === "/" || url.pathname === "/health") {
            return new Response("sassymcp-oauth ok", {
                status: 200, headers: { "Content-Type": "text/plain" },
            });
        }

        return new Response("Not Found", { status: 404 });
    }
};