// Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
// SPDX-License-Identifier: Apache-2.0

/**
 * Vitest suite for the OAuth proxy worker. KV is an in-memory stub with
 * the get/put/delete surface the worker uses; it records each key's TTL
 * and drops a key once the (fake) clock passes it.
 *
 * Run:  npm test   (from sassymcp-oauth/)
 */

import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import worker from "../src/index.js";

const ORIGIN = "https://oauth.example.test";
const SECRET = "correct horse battery staple 42";
const REDIRECT = "https://client.example.test/cb";

function makeKv() {
    const store = new Map();
    const ttl = new Map();
    const expires = new Map();
    return {
        get: async (key, opts) => {
            if (expires.has(key) && expires.get(key) <= Date.now()) {
                store.delete(key); expires.delete(key); ttl.delete(key);
            }
            const v = store.get(key);
            if (v === undefined) return null;
            return opts === "json" || opts?.type === "json" ? JSON.parse(v) : v;
        },
        put: async (key, value, opts) => {
            store.set(key, value);
            if (opts?.expirationTtl) {
                ttl.set(key, opts.expirationTtl);
                expires.set(key, Date.now() + opts.expirationTtl * 1000);
            } else { ttl.delete(key); expires.delete(key); }
        },
        delete: async (key) => { store.delete(key); ttl.delete(key); expires.delete(key); },
        __store: store,
        __ttl: ttl,
    };
}

function makeEnv(overrides = {}) {
    return {
        OAUTH_KV: makeKv(),
        PRE_AUTH_SECRET: SECRET,
        UPSTREAM_BEARER: "upstream-bearer",
        UPSTREAM_URL: "https://upstream.example.test/mcp",
        ...overrides,
    };
}

function b64url(bytes) {
    return btoa(String.fromCharCode(...new Uint8Array(bytes)))
        .replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
async function challengeFor(verifier) {
    return b64url(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier)));
}

async function register(env, ip = "198.51.100.1", body = { redirect_uris: [REDIRECT], client_name: "Test" }) {
    return worker.fetch(new Request(`${ORIGIN}/register`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "CF-Connecting-IP": ip },
        body: JSON.stringify(body),
    }), env);
}

async function submitConsent(env, client_id, secret, ip = "198.51.100.1", verifier = "v".repeat(43)) {
    const form = new URLSearchParams({
        client_id, redirect_uri: REDIRECT, response_type: "code", state: "s1",
        code_challenge: await challengeFor(verifier), code_challenge_method: "S256",
        pre_auth_secret: secret,
    });
    return worker.fetch(new Request(`${ORIGIN}/authorize`, {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded", "CF-Connecting-IP": ip },
        body: form.toString(),
    }), env);
}

async function tokenRequest(env, fields) {
    return worker.fetch(new Request(`${ORIGIN}/token`, {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams(fields).toString(),
    }), env);
}

/** Register, approve and exchange: returns {client_id, access_token, refresh_token}. */
async function signIn(env, ip = "198.51.100.1") {
    const client_id = (await (await register(env, ip)).json()).client_id;
    const verifier = "v".repeat(43);
    const res = await submitConsent(env, client_id, SECRET, ip, verifier);
    expect(res.status).toBe(302);
    const code = new URL(res.headers.get("Location")).searchParams.get("code");
    const tok = await tokenRequest(env, {
        grant_type: "authorization_code", code, client_id,
        redirect_uri: REDIRECT, code_verifier: verifier,
    });
    expect(tok.status).toBe(200);
    return { client_id, ...(await tok.json()) };
}

async function callMcp(env, access_token) {
    return worker.fetch(new Request(`${ORIGIN}/mcp`, {
        method: "POST",
        headers: { Authorization: `Bearer ${access_token}`, "Content-Type": "application/json" },
        body: "{}",
    }), env);
}

beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-12-01T00:00:00Z"));
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ upstream: true })));
});
afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
});

const advance = (seconds) => vi.setSystemTime(Date.now() + seconds * 1000);

describe("secret length", () => {
    it.each([undefined, "", "short-secret", "x".repeat(23)])(
        "refuses to operate with PRE_AUTH_SECRET=%j", async (secret) => {
            const env = makeEnv({ PRE_AUTH_SECRET: secret });
            for (const path of ["/register", "/authorize", "/token", "/revoke", "/mcp", "/health",
                                "/.well-known/oauth-authorization-server"]) {
                const res = await worker.fetch(new Request(`${ORIGIN}${path}`, { method: "POST" }), env);
                expect(res.status, path).toBe(500);
                const body = await res.json();
                expect(body.error).toBe("server_error");
                expect(body.error_description).toContain("at least 24 characters");
            }
            expect(env.OAUTH_KV.__store.size).toBe(0);
        });

    it("works with a 24 character secret", async () => {
        const env = makeEnv({ PRE_AUTH_SECRET: "x".repeat(24) });
        expect((await register(env)).status).toBe(201);
    });
});

describe("the happy path still works", () => {
    it("register, consent, token, proxy", async () => {
        const env = makeEnv();
        const { access_token } = await signIn(env);
        const res = await callMcp(env, access_token);
        expect(res.status).toBe(200);
        const upstream = fetch.mock.calls[0];
        expect(upstream[1].headers.get("Authorization")).toBe("Bearer upstream-bearer");
    });
});

describe("wrong secret attempts", () => {
    it("backs off exponentially, then locks the address out", async () => {
        const env = makeEnv();
        const client_id = (await (await register(env)).json()).client_id;

        let res = await submitConsent(env, client_id, "wrong-1");
        expect(res.status).toBe(400);
        expect(res.headers.get("Retry-After")).toBe("1");

        // Inside the backoff even the right secret is not looked at.
        res = await submitConsent(env, client_id, SECRET);
        expect(res.status).toBe(429);
        expect(res.headers.get("Location")).toBeNull();

        const waits = [];
        for (let i = 2; i <= 9; i++) {
            advance(Number(res.headers.get("Retry-After")) + 1);
            res = await submitConsent(env, client_id, `wrong-${i}`);
            expect(res.status).toBe(400);
            waits.push(Number(res.headers.get("Retry-After")));
        }
        expect(waits).toEqual([2, 4, 8, 16, 32, 64, 128, 256]);

        advance(257);
        res = await submitConsent(env, client_id, "wrong-10");
        expect(Number(res.headers.get("Retry-After"))).toBe(3600);

        advance(3500);
        res = await submitConsent(env, client_id, SECRET);
        expect(res.status).toBe(429);

        advance(101);
        res = await submitConsent(env, client_id, SECRET);
        expect(res.status).toBe(302);
    });

    it("a correct secret clears the address's counter", async () => {
        const env = makeEnv();
        const client_id = (await (await register(env)).json()).client_id;
        await submitConsent(env, client_id, "wrong");
        advance(2);
        expect((await submitConsent(env, client_id, SECRET)).status).toBe(302);
        expect(env.OAUTH_KV.__store.has("fail:ip:198.51.100.1")).toBe(false);
    });

    it("locks everyone out when guesses come from many addresses", async () => {
        const env = makeEnv();
        const client_id = (await (await register(env)).json()).client_id;
        for (let i = 0; i < 100; i++) {
            const res = await submitConsent(env, client_id, "wrong", `203.0.113.${i}`);
            expect(res.status).toBe(400);
        }
        // A fresh address with the right secret is refused during the lock.
        let res = await submitConsent(env, client_id, SECRET, "192.0.2.77");
        expect(res.status).toBe(429);
        expect(Number(res.headers.get("Retry-After"))).toBe(900);
        advance(901);
        res = await submitConsent(env, client_id, SECRET, "192.0.2.77");
        expect(res.status).toBe(302);
    });

    it("counters expire from KV", async () => {
        const env = makeEnv();
        const client_id = (await (await register(env)).json()).client_id;
        await submitConsent(env, client_id, "wrong");
        expect(env.OAUTH_KV.__ttl.get("fail:ip:198.51.100.1")).toBe(7200);
        expect(env.OAUTH_KV.__ttl.get("fail:global")).toBe(4500);
    });
});

describe("rotating the secret", () => {
    it("revokes access tokens, refresh tokens and unspent codes", async () => {
        const env = makeEnv();
        const { client_id, access_token, refresh_token } = await signIn(env);
        const verifier = "v".repeat(43);
        const pending = await submitConsent(env, client_id, SECRET, "198.51.100.1", verifier);
        const code = new URL(pending.headers.get("Location")).searchParams.get("code");

        env.PRE_AUTH_SECRET = "a completely different secret 99";

        const res = await callMcp(env, access_token);
        expect(res.status).toBe(401);
        expect((await res.json()).error_description).toBe("revoked");
        expect(fetch).not.toHaveBeenCalled();

        const refreshed = await tokenRequest(env, { grant_type: "refresh_token", refresh_token, client_id });
        expect(refreshed.status).toBe(400);
        expect((await refreshed.json()).error).toBe("invalid_grant");

        const exchanged = await tokenRequest(env, {
            grant_type: "authorization_code", code, client_id,
            redirect_uri: REDIRECT, code_verifier: verifier,
        });
        expect((await exchanged.json()).error).toBe("invalid_grant");
    });

    it("refuses a token record written before key versions existed", async () => {
        const env = makeEnv();
        await env.OAUTH_KV.put("token:legacy", JSON.stringify({
            client_id: "c_x", scope: "mcp", issued_at: Date.now(), expires_at: Date.now() + 3600_000,
        }));
        expect((await callMcp(env, "legacy")).status).toBe(401);
    });
});

describe("/revoke", () => {
    async function revoke(env, fields) {
        return worker.fetch(new Request(`${ORIGIN}/revoke`, {
            method: "POST",
            headers: { "Content-Type": "application/x-www-form-urlencoded" },
            body: new URLSearchParams(fields).toString(),
        }), env);
    }

    it("is advertised", async () => {
        const meta = await (await worker.fetch(
            new Request(`${ORIGIN}/.well-known/oauth-authorization-server`), makeEnv())).json();
        expect(meta.revocation_endpoint).toBe(`${ORIGIN}/revoke`);
    });

    it("revoking the refresh token also ends the access token", async () => {
        const env = makeEnv();
        const { client_id, access_token, refresh_token } = await signIn(env);
        expect((await revoke(env, { token: refresh_token, client_id })).status).toBe(200);
        expect((await callMcp(env, access_token)).status).toBe(401);
        const refreshed = await tokenRequest(env, { grant_type: "refresh_token", refresh_token });
        expect(refreshed.status).toBe(400);
    });

    it("revoking the access token also ends the refresh token", async () => {
        const env = makeEnv();
        const { access_token, refresh_token } = await signIn(env);
        expect((await revoke(env, { token: access_token })).status).toBe(200);
        expect((await callMcp(env, access_token)).status).toBe(401);
        expect((await tokenRequest(env, { grant_type: "refresh_token", refresh_token })).status).toBe(400);
    });

    it("answers 200 for an unknown token and leaves another client's token alone", async () => {
        const env = makeEnv();
        const { access_token } = await signIn(env);
        expect((await revoke(env, { token: "nope" })).status).toBe(200);
        expect((await revoke(env, { token: access_token, client_id: "c_someone_else" })).status).toBe(200);
        expect((await callMcp(env, access_token)).status).toBe(200);
        expect((await revoke(env, {})).status).toBe(400);
    });
});

describe("client records", () => {
    it("an unapproved client expires in a day, an approved one in 90", async () => {
        const env = makeEnv();
        const client_id = (await (await register(env)).json()).client_id;
        expect(env.OAUTH_KV.__ttl.get(`client:${client_id}`)).toBe(86400);
        await submitConsent(env, client_id, SECRET);
        expect(env.OAUTH_KV.__ttl.get(`client:${client_id}`)).toBe(90 * 86400);

        const other = (await (await register(env)).json()).client_id;
        advance(86401);
        const res = await submitConsent(env, other, SECRET);
        expect(res.status).toBe(400);
        expect((await res.json()).error).toBe("invalid_client");
    });

    it("caps registrations per address per hour", async () => {
        const env = makeEnv();
        for (let i = 0; i < 10; i++) expect((await register(env, "203.0.113.9")).status).toBe(201);
        const res = await register(env, "203.0.113.9");
        expect(res.status).toBe(429);
        expect(Number(res.headers.get("Retry-After"))).toBeGreaterThan(0);
        expect((await register(env, "203.0.113.10")).status).toBe(201);
        advance(3601);
        expect((await register(env, "203.0.113.9")).status).toBe(201);
    });

    it("rejects oversized bodies, too many redirects and non-http schemes", async () => {
        const env = makeEnv();
        expect((await register(env, "a", { redirect_uris: [REDIRECT], client_name: "x".repeat(9000) })).status).toBe(413);
        expect((await register(env, "b", { redirect_uris: Array(11).fill(REDIRECT) })).status).toBe(400);
        expect((await register(env, "c", { redirect_uris: ["javascript://localhost/%0aalert(1)"] })).status).toBe(400);
        expect((await register(env, "d", { redirect_uris: ["http://127.0.0.1:8123/cb"] })).status).toBe(201);
    });
});

describe("refresh tokens", () => {
    it("rotate, and the old one stops working", async () => {
        const env = makeEnv();
        const { client_id, access_token, refresh_token } = await signIn(env);
        const res = await tokenRequest(env, { grant_type: "refresh_token", refresh_token, client_id });
        expect(res.status).toBe(200);
        const next = await res.json();
        expect(next.refresh_token).not.toBe(refresh_token);
        expect((await callMcp(env, access_token)).status).toBe(401);
        expect((await callMcp(env, next.access_token)).status).toBe(200);
        expect((await tokenRequest(env, { grant_type: "refresh_token", refresh_token })).status).toBe(400);
    });

    it("stop after 90 days from the first issue, however often rotated", async () => {
        const env = makeEnv();
        let { client_id, refresh_token } = await signIn(env);
        const day = 86400;
        // Rotate every 20 days: each token alone would live 30 more days.
        for (let d = 20; d <= 80; d += 20) {
            advance(20 * day);
            const res = await tokenRequest(env, { grant_type: "refresh_token", refresh_token, client_id });
            expect(res.status, `day ${d}`).toBe(200);
            refresh_token = (await res.json()).refresh_token;
        }
        // Issued on day 80: KV keeps it only until day 90.
        expect(env.OAUTH_KV.__ttl.get(`refresh:${refresh_token}`)).toBe(10 * day);
        advance(9 * day);
        let res = await tokenRequest(env, { grant_type: "refresh_token", refresh_token, client_id });
        expect(res.status).toBe(200);
        refresh_token = (await res.json()).refresh_token;
        advance(2 * day);
        res = await tokenRequest(env, { grant_type: "refresh_token", refresh_token, client_id });
        expect(res.status).toBe(400);
        expect((await res.json()).error).toBe("invalid_grant");
    });

    it("the absolute limit holds even if KV still has the record", async () => {
        const env = makeEnv();
        const { client_id } = await signIn(env);
        const kv = JSON.parse([...env.OAUTH_KV.__store.entries()]
            .find(([k]) => k.startsWith("refresh:"))[1]).kv;
        await env.OAUTH_KV.put("refresh:old", JSON.stringify({
            client_id, scope: "mcp", issued_at: Date.now(),
            chain_started: Date.now() - 91 * 86400_000, kv,
        }));
        const res = await tokenRequest(env, { grant_type: "refresh_token", refresh_token: "old" });
        expect((await res.json()).error_description).toContain("expired");
    });
});

describe("consent page headers", () => {
    it("sends a nonce CSP with no unsafe-inline and the other headers", async () => {
        const env = makeEnv();
        const client_id = (await (await register(env)).json()).client_id;
        const q = new URLSearchParams({
            client_id, redirect_uri: REDIRECT, response_type: "code",
            code_challenge: "c".repeat(43), code_challenge_method: "S256",
        });
        const res = await worker.fetch(new Request(`${ORIGIN}/authorize?${q}`), env);
        expect(res.status).toBe(200);
        const csp = res.headers.get("Content-Security-Policy");
        expect(csp).not.toContain("unsafe-inline");
        expect(csp).toContain("default-src 'none'");
        expect(csp).toContain("frame-ancestors 'none'");
        const nonce = csp.match(/style-src 'nonce-([^']+)'/)[1];
        const html = await res.text();
        expect(html).toContain(`<style nonce="${nonce}">`);
        expect(html).not.toMatch(/<script|\son\w+=|style="/i);
        expect(res.headers.get("X-Content-Type-Options")).toBe("nosniff");
        expect(res.headers.get("Referrer-Policy")).toBe("no-referrer");
        expect(res.headers.get("Cache-Control")).toBe("no-store");
        expect(res.headers.get("X-Frame-Options")).toBe("DENY");
    });
});
