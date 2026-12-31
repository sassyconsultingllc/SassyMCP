// Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
// SPDX-License-Identifier: Apache-2.0
// SassyMCP Billing Worker — LemonSqueezy webhook receiver + revocation oracle.
//
// SassyMCP is sold as a one-time perpetual license. LS calls
// POST /lemonsqueezy/webhook on order_created, order_refunded,
// license_key_created, license_key_updated. We verify the X-Signature
// HMAC, classify the event, and either set or clear a revocation
// record in KV keyed by the SHA-256 of the license key string. The
// raw license key never lands in KV or logs.
//
// The classifier still recognizes subscription_* events generically
// (driven by env lists) so the same Worker can be repurposed if the
// pricing model ever changes — but the deployed env defaults only
// subscribe to the four one-time events listed above.
//
// SassyMCP installs call GET /lemonsqueezy/check/:hash to learn whether their
// own key has been revoked. The lookup is cached at the edge (60s) so a million
// installs polling hourly cost roughly one origin hit per minute per unique key.
//
// Secrets (set via `wrangler secret put`):
//   LS_WEBHOOK_SECRET — matches the value configured in the LS webhook UI
//
// Vars (in wrangler.toml):
//   UNREVOKE_EVENTS — comma-separated event_name list that clears revocations
//   REVOKE_EVENTS   — comma-separated event_name list that sets revocations
//
// KV (binding BILLING_KV):
//   revoke:<sha256hex> — JSON { status, reason, revoked_at, license_key_id }
//   last:<sha256hex>   — JSON { ts, action, event }: the newest event applied
//                        to that key. An event with an older timestamp is
//                        ignored, so a replayed order_created cannot undo a
//                        later revocation.
//   order:<order_id>   — JSON [sha256hex, ...]: the keys an order created,
//                        learned from license key events. Order and
//                        subscription payloads carry no key string.
//   evt:<sha256hex>    — a webhook body already handled (7 days)
//
// Payload shapes, as documented by Lemon Squeezy (read 2026-12-31):
//   request, headers, retries (3 attempts: +5s, +25s), meta.event_name:
//     https://docs.lemonsqueezy.com/help/webhooks/webhook-requests
//   which object each event sends:
//     https://docs.lemonsqueezy.com/help/webhooks/event-types
//   license key object (license_key_created / license_key_updated):
//     key, order_id, disabled, status inactive|active|expired|disabled,
//     updated_at  https://docs.lemonsqueezy.com/api/license-keys
//   order object (order_created / order_refunded): id, status
//     pending|failed|paid|refunded|partial_refund|fraudulent, refunded
//     (true only when fully refunded), refunded_at, updated_at; no key
//     https://docs.lemonsqueezy.com/api/orders/the-order-object
//   subscription object (subscription_expired): order_id, status, updated_at;
//     no key  https://docs.lemonsqueezy.com/api/subscriptions/the-subscription-object
// The documented payload has no delivery id and no sent-at time, so
// duplicates are recognised by the hash of the body and ordering uses the
// object's own updated_at.
//
// Public surface:
//   GET  /                              — health check
//   POST /lemonsqueezy/webhook          — LS-only, signature-verified
//   GET  /lemonsqueezy/check/:hash      — public, edge-cached

const JSON_HEADERS = { "Content-Type": "application/json" };
const CACHE_HEADERS = { "Cache-Control": "public, max-age=60" };

const MAX_BODY_BYTES = 128 * 1024;        // real payloads are a few KB
const DEDUPE_TTL_S = 7 * 24 * 3600;
const MAX_FUTURE_SKEW_MS = 5 * 60 * 1000; // a later timestamp is read as "now"
const MAX_KEYS_PER_ORDER = 50;

function jsonResponse(obj, status = 200, extra = {}) {
    return new Response(JSON.stringify(obj), {
        status,
        headers: { ...JSON_HEADERS, ...extra },
    });
}

function errorJson(error, description, status = 400) {
    return jsonResponse({ error, error_description: description }, status);
}

// ── Crypto helpers ───────────────────────────────────────────────────

function hexFromBuf(buf) {
    return [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

async function hmacSha256Hex(secret, message) {
    const key = await crypto.subtle.importKey(
        "raw",
        new TextEncoder().encode(secret),
        { name: "HMAC", hash: "SHA-256" },
        false,
        ["sign"],
    );
    const sig = await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(message));
    return hexFromBuf(sig);
}

async function sha256Hex(s) {
    const buf = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(s));
    return hexFromBuf(buf);
}

function timingSafeEqualHex(a, b) {
    // Inputs are hex strings of identical length when both come from
    // SHA-256 HMAC, but we still defend against length mismatch first
    // so an attacker can't time-distinguish "wrong length" from
    // "right length, wrong bits".
    if (typeof a !== "string" || typeof b !== "string") return false;
    if (a.length !== b.length) return false;
    let diff = 0;
    for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
    return diff === 0;
}

// ── LS event classification ──────────────────────────────────────────

// Returns "revoke" | "unrevoke" | "ignore" for a parsed LS event body.
//
// `license_key_updated` is special: the action depends on the inner
// `status` attribute LS sends with the new state. Everything else
// matches against the configured REVOKE_EVENTS / UNREVOKE_EVENTS lists,
// which keeps deployment-time tuning possible without code changes.
function classifyEvent(event, env) {
    const name = event?.meta?.event_name;
    if (!name) return "ignore";
    const a = event?.data?.attributes || {};

    if (name === "license_key_updated") {
        // Statuses: inactive | active | expired | disabled. "inactive" is a
        // good key with no activation at the moment, not a revoked one.
        if (a.disabled === true || a.disabled === 1) return "revoke";
        if (a.status === "disabled" || a.status === "expired") return "revoke";
        if (a.status === "active" || a.status === "inactive") return "unrevoke";
        return "ignore";
    }
    if (name === "order_refunded") {
        // Sent for partial refunds too; `refunded` is true only for a full one.
        if (a.refunded !== true && a.status !== "refunded") return "ignore";
    }

    const revokeSet = new Set((env.REVOKE_EVENTS || "").split(",").map((s) => s.trim()).filter(Boolean));
    const unrevokeSet = new Set((env.UNREVOKE_EVENTS || "").split(",").map((s) => s.trim()).filter(Boolean));
    if (revokeSet.has(name)) return "revoke";
    if (unrevokeSet.has(name)) return "unrevoke";
    return "ignore";
}

// LS puts the license key string in different places depending on the
// event family. license_key_* events have it at data.attributes.key;
// subscription_* events have a license_keys array hanging off the
// subscription, and order_* events have it nested under the order's
// first_subscription_item or directly on the order's license keys.
// This helper checks every known location and returns the first hit.
function extractLicenseKey(event) {
    const a = event?.data?.attributes || {};
    if (a.key && typeof a.key === "string") return a.key;
    if (a.license_key && typeof a.license_key === "string") return a.license_key;
    const lks = a.license_keys;
    if (Array.isArray(lks) && lks[0]?.attributes?.key) return lks[0].attributes.key;
    const custom = event?.meta?.custom_data || {};
    if (custom.license_key && typeof custom.license_key === "string") return custom.license_key;
    return null;
}

function extractLicenseKeyId(event) {
    const a = event?.data?.attributes || {};
    if (a.license_key_id) return a.license_key_id;
    if (event?.data?.type === "license-keys") return event?.data?.id;
    return null;
}

// The order an event belongs to: the object itself for order events, the
// order_id attribute for license keys and subscriptions.
function extractOrderId(event) {
    const d = event?.data || {};
    const id = d.type === "orders" ? d.id : d.attributes?.order_id;
    return id === undefined || id === null || id === "" ? null : String(id);
}

// When the object last changed, in ms. null when the payload has no
// usable time. A time ahead of this Worker's clock is read as now.
function eventTime(event, now) {
    const a = event?.data?.attributes || {};
    const stamp = (event?.meta?.event_name === "order_refunded" && a.refunded_at)
        || a.updated_at || a.created_at;
    const ms = typeof stamp === "string" ? Date.parse(stamp) : NaN;
    if (!Number.isFinite(ms)) return null;
    return ms > now + MAX_FUTURE_SKEW_MS ? now : ms;
}

function logUnmatched(event, why) {
    // No key, email or name: only what identifies the delivery to its owner.
    console.warn(JSON.stringify({
        msg: "lemonsqueezy event not applied",
        why,
        event: event?.meta?.event_name || "unknown",
        data_type: event?.data?.type || null,
        data_id: event?.data?.id ?? null,
    }));
}

// ── Handlers ─────────────────────────────────────────────────────────

async function handleWebhook(request, env, ctx) {
    if (request.method !== "POST") {
        return errorJson("invalid_request", "POST required", 405);
    }
    if (!env.LS_WEBHOOK_SECRET) {
        // Misconfiguration: refuse loud rather than silently accepting
        // unauthenticated webhooks.
        return errorJson("server_misconfigured", "LS_WEBHOOK_SECRET not set", 500);
    }

    if (Number(request.headers.get("Content-Length") || 0) > MAX_BODY_BYTES) {
        return errorJson("payload_too_large", `body over ${MAX_BODY_BYTES} bytes`, 413);
    }
    // Read the raw body once for signature verification AND parsing —
    // re-reading via request.json() after request.text() throws.
    const raw = await request.text();
    if (new TextEncoder().encode(raw).length > MAX_BODY_BYTES) {
        return errorJson("payload_too_large", `body over ${MAX_BODY_BYTES} bytes`, 413);
    }
    const sig = request.headers.get("X-Signature") || "";
    const expected = await hmacSha256Hex(env.LS_WEBHOOK_SECRET, raw);
    if (!timingSafeEqualHex(sig, expected)) {
        return errorJson("invalid_signature", "X-Signature mismatch", 401);
    }

    let event;
    try {
        event = JSON.parse(raw);
    } catch {
        return errorJson("invalid_body", "body is not JSON", 400);
    }

    // A retry or a replay is the same bytes. It is marked only after the
    // event was handled, so a delivery that failed here is retried in full.
    const seenKey = `evt:${await sha256Hex(raw)}`;
    const eventName = event?.meta?.event_name || "unknown";
    if (await env.BILLING_KV.get(seenKey)) {
        return jsonResponse({ received: true, duplicate: true, event: eventName });
    }
    const done = async (body) => {
        await env.BILLING_KV.put(seenKey, "1", { expirationTtl: DEDUPE_TTL_S });
        return jsonResponse({ received: true, event: eventName, ...body });
    };

    const now = Date.now();
    const action = classifyEvent(event, env);
    const licenseKey = extractLicenseKey(event);
    const licenseKeyId = extractLicenseKeyId(event);
    const orderId = extractOrderId(event);

    // Which keys this event is about: the key in the payload, or the keys
    // recorded for its order.
    let hashes = [];
    if (licenseKey) {
        const hash = await sha256Hex(licenseKey);
        hashes = [hash];
        if (orderId) {
            const known = (await env.BILLING_KV.get(`order:${orderId}`, "json")) || [];
            if (!known.includes(hash) && known.length < MAX_KEYS_PER_ORDER) {
                await env.BILLING_KV.put(`order:${orderId}`, JSON.stringify([...known, hash]));
            }
        }
    } else if (orderId) {
        const known = await env.BILLING_KV.get(`order:${orderId}`, "json");
        if (Array.isArray(known)) hashes = known;
    }

    if (action === "ignore") {
        return done({ action, note: "event does not change a license" });
    }
    if (hashes.length === 0) {
        // A revocation that matches nothing is the one that must not pass
        // silently. order_created normally arrives before its key exists.
        if (action === "revoke") {
            logUnmatched(event, orderId ? "no license key known for this order" : "no license key or order in payload");
        }
        return done({ action, matched: false, note: "no license key found for this event" });
    }

    const ts = eventTime(event, now);
    let applied = 0;
    let stale = 0;
    let kept = 0;
    for (const hash of hashes) {
        const last = await env.BILLING_KV.get(`last:${hash}`, "json");
        if (last && (ts === null || ts < last.ts
                || (ts === last.ts && last.action === "revoke" && action === "unrevoke"))) {
            stale += 1; // older than what was already applied: out of order or replayed
            continue;
        }
        const kvKey = `revoke:${hash}`;
        if (action === "revoke") {
            await env.BILLING_KV.put(
                kvKey,
                JSON.stringify({
                    status: "revoked",
                    reason: eventName,
                    revoked_at: now,
                    license_key_id: licenseKeyId,
                }),
            );
        } else {
            const current = await env.BILLING_KV.get(kvKey, "json");
            if (current && current.reason === "order_refunded") {
                // A key update (an activation, say) after a refund must not
                // bring the license back. Delete the record by hand to undo.
                logUnmatched(event, "license was revoked by a refund; not cleared");
                kept += 1;
                continue;
            }
            await env.BILLING_KV.delete(kvKey);
        }
        await env.BILLING_KV.put(`last:${hash}`, JSON.stringify({ ts: ts ?? 0, action, event: eventName }));
        applied += 1;
    }
    if (stale > 0) logUnmatched(event, "older than the state already recorded");

    return done({ action, matched: true, applied, stale, kept_revoked: kept });
}

async function handleCheck(request, env, hash) {
    if (request.method !== "GET") {
        return errorJson("invalid_request", "GET required", 405);
    }
    if (!/^[a-f0-9]{64}$/.test(hash)) {
        return errorJson("invalid_hash", "hash must be SHA-256 hex (64 lowercase hex chars)", 400);
    }
    const record = await env.BILLING_KV.get(`revoke:${hash}`, "json");
    if (record) {
        return jsonResponse({ status: "revoked", ...record }, 200, CACHE_HEADERS);
    }
    // Default-trust: unknown hash means we never received a revocation
    // for this key. The local SassyMCP install still does a weekly
    // authoritative LS validate, so an attacker can't bypass policy by
    // submitting an unminted key — they can only avoid the fast-path
    // hint, which delays revocation by at most one week.
    return jsonResponse({ status: "active" }, 200, CACHE_HEADERS);
}

function handleHealth() {
    return jsonResponse({
        service: "sassymcp-billing",
        endpoints: [
            "POST /lemonsqueezy/webhook",
            "GET /lemonsqueezy/check/{sha256hex}",
        ],
    });
}

// ── Entrypoint ───────────────────────────────────────────────────────

export default {
    async fetch(request, env, ctx) {
        const url = new URL(request.url);
        const path = url.pathname.replace(/\/+$/, "") || "/";

        if (path === "/") return handleHealth();
        if (path === "/lemonsqueezy/webhook") return handleWebhook(request, env, ctx);
        if (path.startsWith("/lemonsqueezy/check/")) {
            const hash = path.substring("/lemonsqueezy/check/".length);
            return handleCheck(request, env, hash);
        }
        return errorJson("not_found", path, 404);
    },
};
