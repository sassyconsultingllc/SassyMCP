// Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
// SPDX-License-Identifier: Apache-2.0

/**
 * Vitest suite for the billing worker. KV is an in-memory stub. Fixture
 * payloads follow the object shapes in Lemon Squeezy's documentation:
 *   https://docs.lemonsqueezy.com/help/webhooks/webhook-requests
 *   https://docs.lemonsqueezy.com/api/license-keys
 *   https://docs.lemonsqueezy.com/api/orders/the-order-object
 *   https://docs.lemonsqueezy.com/api/subscriptions/the-subscription-object
 *
 * Run:  npm test   (from sassymcp-billing/)
 */

import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import worker from "../src/index.js";

const ORIGIN = "https://billing.example.test";
const SECRET = "ls-webhook-signing-secret";
const KEY = "38b1460a-5104-4067-a91d-77b872934d51";
const ORDER_ID = "2201";

function makeKv() {
    const store = new Map();
    const ttl = new Map();
    return {
        get: async (key, opts) => {
            const v = store.get(key);
            if (v === undefined) return null;
            return opts === "json" || opts?.type === "json" ? JSON.parse(v) : v;
        },
        put: async (key, value, opts) => {
            store.set(key, value);
            if (opts?.expirationTtl) ttl.set(key, opts.expirationTtl);
        },
        delete: async (key) => { store.delete(key); ttl.delete(key); },
        __store: store,
        __ttl: ttl,
    };
}

function makeEnv(overrides = {}) {
    return {
        BILLING_KV: makeKv(),
        LS_WEBHOOK_SECRET: SECRET,
        UNREVOKE_EVENTS: "order_created,license_key_created",
        REVOKE_EVENTS: "order_refunded",
        ...overrides,
    };
}

// ── Fixtures ─────────────────────────────────────────────────────────

function licenseKeyEvent(event_name, attrs = {}) {
    return {
        meta: { event_name, custom_data: { customer_id: 25 } },
        data: {
            type: "license-keys",
            id: "77",
            attributes: {
                store_id: 1, customer_id: 1, order_id: Number(ORDER_ID), order_item_id: 1,
                product_id: 1, user_name: "Test Buyer", user_email: "buyer@example.test",
                key: KEY, key_short: "XXXX-77b872934d51",
                activation_limit: 5, instances_count: 0,
                disabled: false, status: "inactive", status_formatted: "Inactive",
                expires_at: null,
                created_at: "2026-11-01T10:00:00.000000Z",
                updated_at: "2026-11-01T10:00:00.000000Z",
                ...attrs,
            },
        },
    };
}

function orderEvent(event_name, attrs = {}) {
    return {
        meta: { event_name, custom_data: { customer_id: 25 } },
        data: {
            type: "orders",
            id: ORDER_ID,
            attributes: {
                store_id: 1, customer_id: 1, identifier: "104e18a2-d755-4d4b-80c4-a6c1dcbe1c10",
                order_number: 1, user_name: "Test Buyer", user_email: "buyer@example.test",
                currency: "USD", total: 999, refunded_amount: 0,
                status: "paid", status_formatted: "Paid",
                refunded: false, refunded_at: null,
                first_order_item: { id: 1, order_id: Number(ORDER_ID), product_id: 1, variant_id: 1 },
                created_at: "2026-11-01T10:00:00.000000Z",
                updated_at: "2026-11-01T10:00:00.000000Z",
                test_mode: false,
                ...attrs,
            },
        },
    };
}

function subscriptionEvent(event_name, attrs = {}) {
    return {
        meta: { event_name },
        data: {
            type: "subscriptions",
            id: "9",
            attributes: {
                store_id: 1, customer_id: 1, order_id: Number(ORDER_ID), order_item_id: 1,
                product_id: 1, variant_id: 1, status: "expired", status_formatted: "Expired",
                ends_at: "2026-12-01T10:00:00.000000Z",
                created_at: "2026-11-01T10:00:00.000000Z",
                updated_at: "2026-12-01T10:00:00.000000Z",
                test_mode: false,
                ...attrs,
            },
        },
    };
}

const REFUND_FULL = { status: "refunded", status_formatted: "Refunded", refunded: true,
    refunded_amount: 999, refunded_at: "2026-11-10T12:00:00.000000Z",
    updated_at: "2026-11-10T12:00:00.000000Z" };

// ── Helpers ──────────────────────────────────────────────────────────

async function hex(buf) {
    return [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, "0")).join("");
}
async function sign(raw, secret = SECRET) {
    const key = await crypto.subtle.importKey("raw", new TextEncoder().encode(secret),
        { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
    return hex(await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(raw)));
}
async function sha256Hex(s) {
    return hex(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(s)));
}

async function deliver(env, event, { signature, raw } = {}) {
    const body = raw ?? JSON.stringify(event);
    const res = await worker.fetch(new Request(`${ORIGIN}/lemonsqueezy/webhook`, {
        method: "POST",
        headers: {
            "Content-Type": "application/json",
            "X-Event-Name": event?.meta?.event_name || "",
            "X-Signature": signature ?? await sign(body),
        },
        body,
    }), env, {});
    return { status: res.status, body: await res.json() };
}

async function check(env, key = KEY) {
    const res = await worker.fetch(new Request(`${ORIGIN}/lemonsqueezy/check/${await sha256Hex(key)}`), env, {});
    return (await res.json()).status;
}

let warn;
beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-12-15T00:00:00Z"));
    warn = vi.spyOn(console, "warn").mockImplementation(() => {});
});
afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
});

// ── Tests ────────────────────────────────────────────────────────────

describe("signature and size", () => {
    it("rejects a bad signature and changes nothing", async () => {
        const env = makeEnv();
        const res = await deliver(env, licenseKeyEvent("license_key_updated", { status: "disabled", disabled: true }),
            { signature: "0".repeat(64) });
        expect(res.status).toBe(401);
        expect(env.BILLING_KV.__store.size).toBe(0);
    });

    it("rejects a body over the limit before anything else", async () => {
        const env = makeEnv();
        const raw = JSON.stringify({ meta: { event_name: "order_created" }, pad: "x".repeat(140 * 1024) });
        const res = await deliver(env, null, { raw });
        expect(res.status).toBe(413);
        expect(env.BILLING_KV.__store.size).toBe(0);
    });
});

describe("license_key_updated statuses", () => {
    it.each([
        ["disabled", { status: "disabled", disabled: true }, "revoked"],
        ["expired", { status: "expired" }, "revoked"],
        ["inactive", { status: "inactive" }, "active"],
        ["active", { status: "active", instances_count: 1 }, "active"],
    ])("%s -> %s", async (_name, attrs, expected) => {
        const env = makeEnv();
        const res = await deliver(env, licenseKeyEvent("license_key_updated",
            { ...attrs, updated_at: "2026-11-05T10:00:00.000000Z" }));
        expect(res.status).toBe(200);
        expect(await check(env)).toBe(expected);
    });

    it("a re-enabled key that has no activation is cleared", async () => {
        const env = makeEnv();
        await deliver(env, licenseKeyEvent("license_key_updated",
            { status: "disabled", disabled: true, updated_at: "2026-11-05T10:00:00.000000Z" }));
        expect(await check(env)).toBe("revoked");
        await deliver(env, licenseKeyEvent("license_key_updated",
            { status: "inactive", disabled: false, updated_at: "2026-11-06T10:00:00.000000Z" }));
        expect(await check(env)).toBe("active");
    });
});

describe("retries and replays", () => {
    it("a replayed license_key_created does not undo a later revocation", async () => {
        const env = makeEnv();
        const created = licenseKeyEvent("license_key_created");
        expect((await deliver(env, created)).body.applied).toBe(1);
        await deliver(env, licenseKeyEvent("license_key_updated",
            { status: "disabled", disabled: true, updated_at: "2026-11-20T10:00:00.000000Z" }));
        expect(await check(env)).toBe("revoked");

        const replay = await deliver(env, created);
        expect(replay.body.duplicate).toBe(true);
        expect(await check(env)).toBe("revoked");
    });

    it("an old event is ignored even when its bytes are new", async () => {
        const env = makeEnv();
        await deliver(env, licenseKeyEvent("license_key_updated",
            { status: "disabled", disabled: true, updated_at: "2026-11-20T10:00:00.000000Z" }));
        // Same old state, different bytes (not caught by the duplicate check).
        const old = licenseKeyEvent("license_key_created", { instances_count: 3 });
        const res = await deliver(env, old);
        expect(res.body).toMatchObject({ applied: 0, stale: 1 });
        expect(await check(env)).toBe("revoked");
        expect(warn).toHaveBeenCalled();
    });

    it("a revocation wins a tie on the timestamp", async () => {
        const env = makeEnv();
        const at = { updated_at: "2026-11-20T10:00:00.000000Z" };
        await deliver(env, licenseKeyEvent("license_key_updated", { status: "disabled", disabled: true, ...at }));
        await deliver(env, licenseKeyEvent("license_key_updated", { status: "active", ...at }));
        expect(await check(env)).toBe("revoked");
    });

    it("a newer activation after a disable clears it", async () => {
        const env = makeEnv();
        await deliver(env, licenseKeyEvent("license_key_updated",
            { status: "disabled", disabled: true, updated_at: "2026-11-20T10:00:00.000000Z" }));
        await deliver(env, licenseKeyEvent("license_key_updated",
            { status: "active", updated_at: "2026-11-21T10:00:00.000000Z" }));
        expect(await check(env)).toBe("active");
    });

    it("remembers a handled body for 7 days, and only once it was handled", async () => {
        const env = makeEnv();
        const event = licenseKeyEvent("license_key_created");
        const raw = JSON.stringify(event);
        await deliver(env, event, { raw, signature: "bad" });
        expect(env.BILLING_KV.__store.has(`evt:${await sha256Hex(raw)}`)).toBe(false);
        await deliver(env, event, { raw });
        expect(env.BILLING_KV.__ttl.get(`evt:${await sha256Hex(raw)}`)).toBe(7 * 86400);
    });
});

describe("timestamps", () => {
    it("reads a time ahead of the clock as now, so it cannot block later events", async () => {
        const env = makeEnv();
        await deliver(env, licenseKeyEvent("license_key_updated",
            { status: "disabled", disabled: true, updated_at: "2031-01-01T00:00:00.000000Z" }));
        const last = JSON.parse(env.BILLING_KV.__store.get(`last:${await sha256Hex(KEY)}`));
        expect(last.ts).toBe(Date.now());
        vi.setSystemTime(new Date("2026-12-16T00:00:00Z"));
        await deliver(env, licenseKeyEvent("license_key_updated",
            { status: "active", updated_at: "2026-12-15T12:00:00.000000Z" }));
        expect(await check(env)).toBe("active");
    });

    it("accepts a time a couple of minutes ahead as it is", async () => {
        const env = makeEnv();
        await deliver(env, licenseKeyEvent("license_key_created", { updated_at: "2026-12-15T00:02:00.000000Z" }));
        const last = JSON.parse(env.BILLING_KV.__store.get(`last:${await sha256Hex(KEY)}`));
        expect(last.ts).toBe(Date.parse("2026-12-15T00:02:00Z"));
    });

    it("an event with no usable time cannot replace recorded state", async () => {
        const env = makeEnv();
        await deliver(env, licenseKeyEvent("license_key_updated",
            { status: "disabled", disabled: true, updated_at: "2026-11-20T10:00:00.000000Z" }));
        await deliver(env, licenseKeyEvent("license_key_updated",
            { status: "active", updated_at: "not a date", created_at: undefined }));
        expect(await check(env)).toBe("revoked");
    });
});

describe("refunds", () => {
    it("a full refund revokes the keys of that order", async () => {
        const env = makeEnv();
        await deliver(env, orderEvent("order_created"));
        await deliver(env, licenseKeyEvent("license_key_created"));
        expect(await check(env)).toBe("active");
        const res = await deliver(env, orderEvent("order_refunded", REFUND_FULL));
        expect(res.body).toMatchObject({ action: "revoke", matched: true, applied: 1 });
        expect(await check(env)).toBe("revoked");
    });

    it("a partial refund does not revoke", async () => {
        const env = makeEnv();
        await deliver(env, licenseKeyEvent("license_key_created"));
        const res = await deliver(env, orderEvent("order_refunded", {
            status: "partial_refund", refunded: false, refunded_amount: 100,
            refunded_at: "2026-11-10T12:00:00.000000Z", updated_at: "2026-11-10T12:00:00.000000Z" }));
        expect(res.body.action).toBe("ignore");
        expect(await check(env)).toBe("active");
    });

    it("a replayed order_created or a later key update does not undo a refund", async () => {
        const env = makeEnv();
        const created = orderEvent("order_created");
        await deliver(env, licenseKeyEvent("license_key_created"));
        await deliver(env, orderEvent("order_refunded", REFUND_FULL));
        // New bytes, old time: an attacker-held or re-sent order_created.
        await deliver(env, { ...created, meta: { ...created.meta, custom_data: {} } });
        expect(await check(env)).toBe("revoked");
        // The buyer deactivates an instance after the refund.
        const res = await deliver(env, licenseKeyEvent("license_key_updated",
            { status: "inactive", updated_at: "2026-11-12T10:00:00.000000Z" }));
        expect(res.body.kept_revoked).toBe(1);
        expect(await check(env)).toBe("revoked");
    });

    it("a refund for an order with no known key is logged, without personal data", async () => {
        const env = makeEnv();
        const res = await deliver(env, orderEvent("order_refunded", REFUND_FULL));
        expect(res.status).toBe(200);
        expect(res.body.matched).toBe(false);
        expect(warn).toHaveBeenCalledTimes(1);
        const line = warn.mock.calls[0][0];
        expect(JSON.parse(line)).toMatchObject({ event: "order_refunded", data_type: "orders", data_id: ORDER_ID });
        expect(line).not.toContain("buyer@example.test");
        expect(line).not.toContain(SECRET);
        expect(line).not.toContain(KEY);
    });
});

describe("subscription_expired", () => {
    it("revokes through the order when it is in REVOKE_EVENTS", async () => {
        const env = makeEnv({ REVOKE_EVENTS: "order_refunded,subscription_expired" });
        await deliver(env, licenseKeyEvent("license_key_created"));
        const res = await deliver(env, subscriptionEvent("subscription_expired"));
        expect(res.body).toMatchObject({ action: "revoke", applied: 1 });
        expect(await check(env)).toBe("revoked");
    });

    it("is ignored by default", async () => {
        const env = makeEnv();
        await deliver(env, licenseKeyEvent("license_key_created"));
        expect((await deliver(env, subscriptionEvent("subscription_expired"))).body.action).toBe("ignore");
        expect(await check(env)).toBe("active");
    });
});

describe("the raw key", () => {
    it("never lands in KV", async () => {
        const env = makeEnv();
        await deliver(env, licenseKeyEvent("license_key_created"));
        await deliver(env, orderEvent("order_refunded", REFUND_FULL));
        for (const [k, v] of env.BILLING_KV.__store) {
            expect(k).not.toContain(KEY);
            expect(v).not.toContain(KEY);
        }
    });
});
