#!/bin/sh
# Rebuild golden.txt from the browser's Rust sources, or with the argument
# "standin" build the stand-in listener that tests/test_sbrowser.py runs
# against when it finds it. Both include the browser's src/mcp_protocol.rs
# and src/mcp_codec.rs from /home/claude/ace2.0 by absolute path: edit the
# #[path] lines in the two main.rs files if the checkout is elsewhere.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
if [ "${1:-}" = "standin" ]; then
    build=${SBWIRE_STANDIN_BUILD:-/tmp/sbwire-standin}
    mkdir -p "$build/src"
    cp "$here/standin/Cargo.toml" "$build/Cargo.toml"
    cp "$here/standin/src/main.rs" "$build/src/main.rs"
    (cd "$build" && cargo build --quiet --release)
    echo "built $build/target/release/sbwire-standin (SBWIRE_STANDIN_BIN overrides where the tests look)"
    exit 0
fi
build=${SBWIRE_GOLDEN_BUILD:-/tmp/sbwire-golden}
mkdir -p "$build/src"
cp "$here/Cargo.toml" "$build/Cargo.toml"
cp "$here/src/main.rs" "$build/src/main.rs"
(cd "$build" && cargo run --quiet --release) > "$here/golden.txt.new"
mv "$here/golden.txt.new" "$here/golden.txt"
wc -l "$here/golden.txt"
