#!/usr/bin/env bash
# Run a list of CADGenBench fixtures through the harness, optionally in parallel,
# and collect results into the submission layout:
#   results/<run_name>/<id>/output.step
#
# Usage:
#   run_sweep.sh <fixtures_file> <run_name> [model] [mcp_spec] [jobs] [exec_timeout]
#
#   fixtures_file : one fixture id per line (# comments and blanks ignored)
#   run_name      : names the work/ and results/ subdirectory for this sweep
#   model         : agent model id             (default: claude-opus-4-8).
#                   claude-* routes to Claude Code; agy/* routes to Google
#                   Antigravity CLI; google/* routes through Codex + Vercel;
#                   any other id routes to the Codex CLI. All produce one STEP.
#   mcp_spec      : build123d-mcp spec for uv tool run (default: build123d-mcp==0.4.1;
#                   pass "build123d-mcp @ file:///path" to test a local build)
#   jobs          : fixtures to run concurrently (default 4). Each fixture has
#                   its own work dir, so parallel runs never collide. If you hit
#                   API rate limits (429s), lower this.
#   exec_timeout  : seconds, passed to both drivers as --exec-timeout (default:
#                   each server's own default, 120s). Codex's tool_timeout_sec
#                   is fixed at 600s in run_fixture_codex.sh, so keep this under
#                   that or Codex's own client-side wait gives up first.
#
# Watch one fixture live:
#   tail -n0 -f work/<run>/<id>_run/stream.jsonl | python3 harness/stream_filter.py work/<run>/<id>_run
#
# Requires: uv and the selected agent CLI: claude, agy, or codex.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"

# ---- single-fixture worker (invoked by the parallel fan-out below) ----
if [[ "${1:-}" == "--one" ]]; then
  fid="$2"; RUN="$3"; MODEL="$4"; MCP_SPEC="$5"; EXEC_TIMEOUT="${6:-}"
  WORKROOT="$HERE/work/$RUN"; RESULTS="$HERE/results/$RUN"
  IN="$WORKROOT/${fid}_in"; WORK="$WORKROOT/${fid}_run"
  mkdir -p "$WORKROOT" "$RESULTS/$fid"
  # Optional quota-aware start gate (Claude subscription runs): blocks until a
  # new fixture may start. See harness/quota_gate.sh.
  if [[ -n "${CGB_START_GATE:-}" ]]; then
    "$CGB_START_GATE" "$fid" "$WORKROOT" >> "$WORKROOT/quota_gate.log" 2>&1
  fi
  echo "[$fid] start"
  CACHE_DIR="$HERE/.fixture_cache/$fid"
  if [[ ! -d "$CACHE_DIR" ]]; then
    EXISTING_IN="$(find "$HERE/work" -maxdepth 2 -type d -name "${fid}_in" 2>/dev/null | head -n1 || true)"
    if [[ -n "$EXISTING_IN" && -d "$EXISTING_IN" ]]; then
      mkdir -p "$HERE/.fixture_cache"
      TMP_CACHE="$HERE/.fixture_cache/.tmp.${fid}.$$"
      rm -rf "$TMP_CACHE"
      cp -a "$EXISTING_IN" "$TMP_CACHE"
      mv "$TMP_CACHE" "$CACHE_DIR" 2>/dev/null || rm -rf "$TMP_CACHE"
    fi
  fi
  if [[ -d "$CACHE_DIR" ]]; then
    rm -rf "$IN"
    cp -a "$CACHE_DIR" "$IN"
    echo "cached from $CACHE_DIR" > "$WORKROOT/${fid}.fetch.log"
  else
    if ! uv run --with huggingface_hub python "$HERE/harness/fetch_fixture.py" "$fid" "$IN" \
          > "$WORKROOT/${fid}.fetch.log" 2>&1; then
      echo "[$fid] FETCH FAILED (see work/$RUN/${fid}.fetch.log)"; exit 0
    fi
    mkdir -p "$HERE/.fixture_cache"
    TMP_CACHE="$HERE/.fixture_cache/.tmp.${fid}.$$"
    rm -rf "$TMP_CACHE"
    cp -a "$IN" "$TMP_CACHE"
    mv "$TMP_CACHE" "$CACHE_DIR" 2>/dev/null || rm -rf "$TMP_CACHE"
  fi
  # Pick the agent driver by model id. All drivers share the same arguments and
  # output.step / stream.jsonl / filtered.log layout.
  case "$MODEL:$MCP_SPEC" in
    claude*:none|:none) DRIVER="run_fixture_claude_nomcp.sh"; FILTER="stream_filter.py" ;;
    claude*:*)          DRIVER="run_fixture.sh";              FILTER="stream_filter.py" ;;
    agy/*:*)            DRIVER="run_fixture_agy.sh";          FILTER="stream_filter_agy.py" ;;
    *)                   DRIVER="run_fixture_codex.sh";       FILTER="stream_filter_codex.py" ;;
  esac
  "$HERE/harness/$DRIVER" "$IN" "$WORK" "$MODEL" "$MCP_SPEC" "$EXEC_TIMEOUT" \
        > "$WORKROOT/${fid}.driver.log" 2>&1 || echo "[$fid] run_fixture returned nonzero"
  # Save a readable, committable run log as verification evidence. stream_filter
  # drops the init event (paths/session id) and image blocks, and truncates — so
  # filtered.log is safe to publish. Raw stream.jsonl stays in work/ (gitignored:
  # huge, embeds base64 renders).
  if [[ -f "$WORK/stream.jsonl" ]]; then
    mkdir -p "$HERE/logs/$RUN"
    python3 "$HERE/harness/$FILTER" "$WORK" < "$WORK/stream.jsonl" >/dev/null 2>&1 || true
    [[ -f "$WORK/filtered.log" ]] && cp "$WORK/filtered.log" "$HERE/logs/$RUN/${fid}.log"
  fi
  if [[ -f "$WORK/model.py" ]]; then
    cp "$WORK/model.py" "$RESULTS/$fid/model.py"
  fi
  if [[ -f "$WORK/output.step" ]]; then
    cp "$WORK/output.step" "$RESULTS/$fid/output.step"
    echo "[$fid] DONE ($(wc -c < "$WORK/output.step" | tr -d ' ') bytes)"
  else
    echo "[$fid] MISSING output.step"
  fi
  exit 0
fi

# ---- sweep driver ----
LIST="${1:?fixtures list file (one id per line)}"
RUN="${2:?run name}"
MODEL="${3:-claude-opus-4-8}"
MCP_SPEC="${4:-build123d-mcp==0.4.1}"
JOBS="${5:-4}"
EXEC_TIMEOUT="${6:-}"

# A reasoning-effort suffix on the model id ("gpt-5.5:high", codex only) is part
# of the scored system but otherwise silently inherits ~/.codex/config.toml.
# Split it out so run_meta pins both the base model and the effort. The full
# token (with suffix) is still what's passed to the driver, which re-splits it.
REASONING_EFFORT="config-default"
MODEL_ID="$MODEL"
case "$MODEL" in
  *:*) REASONING_EFFORT="${MODEL##*:}"; MODEL_ID="${MODEL%%:*}" ;;
esac
case "$MODEL_ID" in
  agy/*-low)    REASONING_EFFORT="low" ;;
  agy/*-medium) REASONING_EFFORT="medium" ;;
  agy/*-xhigh)  REASONING_EFFORT="xhigh" ;;
  agy/*-high)   REASONING_EFFORT="high" ;;
esac

# Provider/driver are part of the scored system. google/* models use the
# Vercel AI Gateway's Codex compatibility endpoint in run_fixture_codex.sh;
# other Codex models retain the user's configured provider.
CREDENTIAL_SOURCE="provider-default"
case "$MODEL_ID" in
  claude-*)
    AGENT_DRIVER="claude-code"
    MODEL_PROVIDER="claude-code-default"
    PROVIDER_ENDPOINT="default"
    MCP_TOOL_TRANSPORT="persistent-loopback-http"
    AGENT_MODE="single-turn-quota-resumable"
    if [[ "${CGB_CLAUDE_USE_API_KEY:-0}" == "1" && -n "${ANTHROPIC_API_KEY:-}" ]]; then
      CREDENTIAL_SOURCE="anthropic-api-key"
    else
      CREDENTIAL_SOURCE="claude-subscription"
    fi
    ;;
  agy/*)
    AGENT_DRIVER="antigravity-cli"
    MODEL_PROVIDER="google-antigravity"
    PROVIDER_ENDPOINT="antigravity-managed"
    MODEL_ID="${MODEL_ID#agy/}"
    MCP_TOOL_TRANSPORT="native-mcp-dispatch"
    ;;
  google/*)
    AGENT_DRIVER="codex-cli"
    MODEL_PROVIDER="vercel-ai-gateway"
    PROVIDER_ENDPOINT="https://ai-gateway.vercel.sh/codex/v1"
    MCP_TOOL_TRANSPORT="namespace-flatten-proxy"
    ;;
  *)
    AGENT_DRIVER="codex-cli"
    MODEL_PROVIDER="codex-config-default"
    PROVIDER_ENDPOINT="default"
    MCP_TOOL_TRANSPORT="native"
    ;;
esac
[[ -n "${MCP_TOOL_TRANSPORT:-}" ]] || MCP_TOOL_TRANSPORT="native"
[[ -n "${AGENT_MODE:-}" ]] || AGENT_MODE="$([[ "$AGENT_DRIVER" == "antigravity-cli" ]] && echo plan-then-accept-edits || echo single-turn)"
RECOGNITION_POLICY="${CGB_RECOGNITION_POLICY:-default}"
if [[ "$RECOGNITION_POLICY" == "default" && "${CGB_FORCE_RECOGNITION:-0}" == "1" ]]; then
  RECOGNITION_POLICY="required-in-edit-planning-with-corrective-turn"
fi
CODEX_CLI_VERSION="not-applicable"
AGY_CLI_VERSION="not-applicable"
if [[ "$AGENT_DRIVER" == "codex-cli" ]]; then
  CODEX_CLI_VERSION="$(codex --version 2>/dev/null | awk '{print $NF}' || true)"
  [[ -n "$CODEX_CLI_VERSION" ]] || CODEX_CLI_VERSION="unknown"
fi
if [[ "$AGENT_DRIVER" == "antigravity-cli" ]]; then
  AGY_CLI_VERSION="$(agy --version 2>/dev/null || true)"
  [[ -n "$AGY_CLI_VERSION" ]] || AGY_CLI_VERSION="unknown"
fi

# Optional uv overrides file, made absolute because drivers run from temp dirs.
OVERRIDE_ARGS=()
if [[ -n "${CGB_UV_OVERRIDES:-}" ]]; then
  [[ -f "$CGB_UV_OVERRIDES" ]] || { echo "ERROR: CGB_UV_OVERRIDES file not found: $CGB_UV_OVERRIDES"; exit 1; }
  CGB_UV_OVERRIDES="$(cd "$(dirname "$CGB_UV_OVERRIDES")" && pwd)/$(basename "$CGB_UV_OVERRIDES")"
  export CGB_UV_OVERRIDES
  OVERRIDE_ARGS=(--overrides "$CGB_UV_OVERRIDES")
fi

mkdir -p "$HERE/work/$RUN" "$HERE/results/$RUN"
FIXES="$(sed 's/#.*//' "$LIST" | tr -d '[:blank:]' | grep -E '^[0-9]+$' || true)"
n="$(printf '%s\n' "$FIXES" | grep -c . || true)"
[[ "$n" -gt 0 ]] || { echo "no fixture ids in $LIST"; exit 1; }

# ---- provenance stamp: tie this run to the exact code that produced it ----
GIT_COMMIT="$(git -C "$HERE" rev-parse HEAD 2>/dev/null || echo unknown)"
GIT_BRANCH="$(git -C "$HERE" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
GIT_DIRTY=false
if [[ -n "$(git -C "$HERE" status --porcelain 2>/dev/null)" ]]; then
  # porcelain catches untracked files too, which `git diff` misses
  GIT_DIRTY=true
  git -C "$HERE" diff HEAD > "$HERE/results/$RUN/uncommitted.patch" 2>/dev/null || true
fi
TS="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
FIX_JSON="$(printf '%s\n' "$FIXES" | awk 'NF{if(c++)printf ",";printf "\"%s\"",$0}')"
# Resolve the spec to the actual installed version so provenance records what ran.
if [[ "$MCP_SPEC" == "none" ]]; then
  MCP_VERSION="none"
  BUILD123D_VERSION="not-applicable"
else
  MCP_VERSION="$(uv tool run --python 3.12 ${OVERRIDE_ARGS[@]+"${OVERRIDE_ARGS[@]}"} "$MCP_SPEC" --version 2>/dev/null | awk '{print $NF}' || true)"
  [[ -n "$MCP_VERSION" ]] || MCP_VERSION="unknown"
  BUILD123D_VERSION="$(uv tool run --python 3.12 ${OVERRIDE_ARGS[@]+"${OVERRIDE_ARGS[@]}"} --from "$MCP_SPEC" \
    python -c 'from importlib.metadata import version; print(version("build123d"))' 2>/dev/null || true)"
  [[ -n "$BUILD123D_VERSION" ]] || BUILD123D_VERSION="unknown"
fi
MCP_GIT_COMMIT="not-applicable"
MCP_GIT_BRANCH="not-applicable"
MCP_GIT_DIRTY=false
if [[ "$MCP_SPEC" == *"file://"* ]]; then
  MCP_LOCAL_PATH="${MCP_SPEC##*file://}"
  if git -C "$MCP_LOCAL_PATH" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    MCP_GIT_COMMIT="$(git -C "$MCP_LOCAL_PATH" rev-parse HEAD)"
    MCP_GIT_BRANCH="$(git -C "$MCP_LOCAL_PATH" rev-parse --abbrev-ref HEAD)"
    [[ -z "$(git -C "$MCP_LOCAL_PATH" status --porcelain)" ]] || MCP_GIT_DIRTY=true
  else
    MCP_GIT_COMMIT="unknown"
    MCP_GIT_BRANCH="unknown"
  fi
fi

# Agy currently stores MCP servers in its user-level configuration. Configure
# the exact pinned command once before the parallel fan-out; individual Agy
# workers then start their own isolated stdio server processes. Claude workers
# instead use the fixture-local persistent HTTP server in run_fixture.sh.
if [[ "$AGENT_DRIVER" == "antigravity-cli" ]]; then
  command -v agy >/dev/null || { echo "ERROR: 'agy' not on PATH"; exit 1; }
  AGY_MCP_ARGS=(mcp add build123d uv tool run --python 3.12 ${OVERRIDE_ARGS[@]+"${OVERRIDE_ARGS[@]}"} "$MCP_SPEC" --no-sandbox --disable-tool-groups drawing)
  if [[ "${CGB_PROMPT_STYLE:-default}" == "official-baseline-minimal-mcp" ]]; then
    AGY_MCP_ARGS+=(--tools "prepare_drawing,crop_drawing,execute_file,measure,render_view,cross_sections,validate,export")
  fi
  [[ -n "$EXEC_TIMEOUT" ]] && AGY_MCP_ARGS+=(--exec-timeout "$EXEC_TIMEOUT")
  agy "${AGY_MCP_ARGS[@]}" >/dev/null || { echo "ERROR: could not configure Agy build123d MCP"; exit 1; }
fi
cat > "$HERE/results/$RUN/run_meta.json" <<JSON
{
  "run": "$RUN",
  "timestamp_utc": "$TS",
  "model": "$MODEL_ID",
  "reasoning_effort": "$REASONING_EFFORT",
  "agent_driver": "$AGENT_DRIVER",
  "model_provider": "$MODEL_PROVIDER",
  "provider_endpoint": "$PROVIDER_ENDPOINT",
  "credential_source": "$CREDENTIAL_SOURCE",
  "codex_cli_version": "$CODEX_CLI_VERSION",
  "agy_cli_version": "$AGY_CLI_VERSION",
  "agent_mode": "$AGENT_MODE",
  "recognition_policy": "$RECOGNITION_POLICY",
  "mcp_tool_transport": "$MCP_TOOL_TRANSPORT",
  "prompt_style": "${CGB_PROMPT_STYLE:-default}",
  "mcp_spec": "$MCP_SPEC",
  "mcp_version": "$MCP_VERSION",
  "build123d_version": "$BUILD123D_VERSION",
  "uv_overrides": "${CGB_UV_OVERRIDES:-none}",
  "mcp_git_commit": "$MCP_GIT_COMMIT",
  "mcp_git_branch": "$MCP_GIT_BRANCH",
  "mcp_git_dirty": $MCP_GIT_DIRTY,
  "exec_timeout": "${EXEC_TIMEOUT:-default}",
  "git_commit": "$GIT_COMMIT",
  "git_branch": "$GIT_BRANCH",
  "git_dirty": $GIT_DIRTY,
  "fixture_list": "$LIST",
  "fixtures": [$FIX_JSON]
}
JSON
[[ "$GIT_DIRTY" == true ]] && echo "WARNING: working tree dirty — run_meta records git_dirty=true (+ uncommitted.patch). Commit for clean provenance."

# Editing fixtures import large source parts; on an 8 GB host four or more
# concurrent edit sessions exhausted RAM (one MCP worker reached 2 GB). Cap
# all-editing sweeps (real 2xx ids, self-bench 91xx) unless overridden.
EDIT_MAX_JOBS="${CGB_EDIT_MAX_JOBS:-3}"
if [[ -n "$FIXES" ]] && ! grep -qvE '^(2[0-9]{2}|91[0-9]{2})$' <<<"$FIXES" \
    && (( JOBS > EDIT_MAX_JOBS )); then
  echo "editing-only sweep: capping parallel jobs $JOBS -> $EDIT_MAX_JOBS (set CGB_EDIT_MAX_JOBS to override)"
  JOBS="$EDIT_MAX_JOBS"
fi
echo "sweep '$RUN': $n fixtures, $JOBS in parallel, model=$MODEL_ID, effort=$REASONING_EFFORT, provider=$MODEL_PROVIDER, mcp=$MCP_SPEC, exec-timeout=${EXEC_TIMEOUT:-default}, recognition=$RECOGNITION_POLICY"
echo "provenance: $GIT_COMMIT ($GIT_BRANCH, dirty=$GIT_DIRTY) mcp=$MCP_VERSION@$MCP_GIT_COMMIT (dirty=$MCP_GIT_DIRTY) -> results/$RUN/run_meta.json"
echo

RUN_ORDER="$FIXES"
if [[ "${CGB_NO_LPT:-0}" != "1" ]]; then
  RUN_ORDER="$(python3 -c '
import pathlib, sys
root = pathlib.Path(sys.argv[1])
fids = [ln.strip() for ln in sys.stdin if ln.strip()]
def weight(fid: str):
    is_edit = 1 if (fid.isdigit() and int(fid) >= 200) else 0
    sz = 0
    cand = root / ".fixture_cache" / fid / "input.step"
    if cand.exists():
        sz = cand.stat().st_size
    else:
        for p in (root / "work").glob(f"*/{fid}_in/input.step"):
            sz = max(sz, p.stat().st_size)
            break
    return (is_edit, sz, int(fid) if fid.isdigit() else 0)
for fid in sorted(fids, key=weight, reverse=True):
    print(fid)
' "$HERE" <<< "$FIXES")"
fi

printf '%s\n' "$RUN_ORDER" | xargs -P "$JOBS" -I{} bash "$HERE/run_sweep.sh" --one {} "$RUN" "$MODEL" "$MCP_SPEC" "$EXEC_TIMEOUT"

echo
collected="$(find "$HERE/results/$RUN" -name output.step 2>/dev/null | wc -l | tr -d ' ')"
echo "sweep '$RUN' done: $collected/$n collected"
echo "package: uv run --with build123d-mcp --with trimesh --with scipy python package_submission.py results/$RUN"
