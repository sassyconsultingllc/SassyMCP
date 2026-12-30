<!--
   Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
   SPDX-License-Identifier: Apache-2.0
-->
# Golden frames for sassymcp/_sbwire.py

`golden.txt` holds one Sassy Browser MCP frame per line (`label<TAB>hex`),
encoded by the browser's own Rust types: `src/main.rs` includes the browser's
`src/mcp_protocol.rs` and `src/mcp_codec.rs` by path and serializes one value
of every `McpCommand` and `McpResponse` variant with bincode 1.3.3 and serde
1.0.228. `tests/test_sbrowser.py` holds the same values in Python (`GOLDEN`)
and must encode to, and decode from, exactly these bytes.

Regenerate after the browser's protocol changes (needs cargo and a checkout
of the browser at `/home/claude/ace2.0`, or edit the two `#[path]` lines):

    tests/golden/sbwire/regenerate.sh

then update `GOLDEN` in the test and the tables in `sassymcp/_sbwire.py` to
match. A new or changed variant fails the tests until all three agree.

## The stand-in listener

`standin/` is a second small Rust program: the browser's WebSocket upgrade and
Hello check (copied from `handle_client` in `src/mcp_server_native.rs`) over
the same tokio-tungstenite 0.24, with the browser's protocol types and canned
answers behind it. It is not the browser, but it is the real WebSocket library
and the real serializer, which a mock written in Python is not: it caught a
wrong handshake constant that the Python mock shared with the client.

    tests/golden/sbwire/regenerate.sh standin

builds it to `/tmp/sbwire-standin/target/release/sbwire-standin`; the
`standin` tests in `tests/test_sbrowser.py` run when that file exists
(`SBWIRE_STANDIN_BIN` names another place) and are skipped otherwise.
