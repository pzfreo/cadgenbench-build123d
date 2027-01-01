#!/usr/bin/env bash
# The Codex driver must use the login, not an API key, and must pass the uv
# overrides as a flag: Codex does not forward UV_OVERRIDE to MCP servers.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TMP="$(mktemp -d "${TMPDIR:-/tmp}/cgb_codex_test.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/in" "$TMP/out" "$TMP/bin"
: > "$TMP/in/input.png"
printf '#!/usr/bin/env bash\nexit 0\n' > "$TMP/bin/uv"
cat > "$TMP/bin/codex" <<'SH'
#!/usr/bin/env bash
[[ -z "${OPENAI_API_KEY:-}${CODEX_API_KEY:-}" ]] || { echo "leaked API key" >&2; exit 9; }
printf '%s\n' "$@" > args.txt
echo step > output.step
SH
chmod +x "$TMP/bin/uv" "$TMP/bin/codex"

run() {
  PATH="$TMP/bin:$PATH" OPENAI_API_KEY=no CODEX_API_KEY=no \
    "$ROOT/harness/run_fixture_codex.sh" "$TMP/in" "$TMP/out" gpt-6.3-astra:xhigh build123d-mcp==0.4.1 240 \
    > "$TMP/driver.log" 2>&1
  test -s "$TMP/out/output.step"
}
CGB_UV_OVERRIDES=/x/next.txt run
grep -qF '"3.12","--overrides","/x/next.txt","build123d-mcp==0.4.1","--no-sandbox"' "$TMP/out/args.txt"
CGB_UV_OVERRIDES="" run
grep -qF '"3.12","build123d-mcp==0.4.1","--no-sandbox"' "$TMP/out/args.txt"
echo "codex subscription and overrides: PASS"
