#!/usr/bin/env bash
# Host-side checks for the Mac overlay. Run on the Mac itself (not in k3s) before mac-up.sh.
# Verifies Ollama is reachable from the k3s VM, the model is pulled, and it actually emits tool calls.
# Portable to macOS bash 3.2 / BSD tools.
set -euo pipefail
cd "$(dirname "$0")/.."
ENV_FILE="${ENV_FILE:-.env.mac}"
if [[ -f "$ENV_FILE" ]]; then set -a; . "./$ENV_FILE"; set +a; fi
MODEL_NAME="${OLLAMA_MODEL:-qwen3:30b-a3b}"
O=http://127.0.0.1:11434
ok()   { printf '  \033[32mOK\033[0m   %s\n' "$*"; }
warn() { printf '  \033[33mWARN\033[0m %s\n' "$*"; }
fail() { printf '  \033[31mFAIL\033[0m %s\n' "$*"; exit 1; }

echo "1. Ollama running"
v=$(curl -s -m 5 $O/api/version) || fail "nothing on :11434 - start it: OLLAMA_HOST=0.0.0.0:11434 OLLAMA_CONTEXT_LENGTH=32768 OLLAMA_KEEP_ALIVE=-1 ollama serve"
ok "ollama $v"

echo "2. Listening on all interfaces (the k3s VM cannot reach 127.0.0.1 on the Mac)"
if command -v lsof >/dev/null; then
  l=$(lsof -nP -iTCP:11434 -sTCP:LISTEN 2>/dev/null | awk 'NR>1{print $9}' | sort -u | tr '\n' ' ')
  case "$l" in
    *'*:11434'*|*'0.0.0.0:11434'*|*'[::]:11434'*) ok "listening on $l" ;;
    *) warn "listening on '$l' only - restart with OLLAMA_HOST=0.0.0.0:11434 (Ollama.app: launchctl setenv OLLAMA_HOST 0.0.0.0:11434, then restart the app)" ;;
  esac
else
  warn "lsof not found; skipping"
fi

echo "3. Model pulled: $MODEL_NAME"
curl -s -m 5 $O/api/tags | grep -qF "\"$MODEL_NAME\"" && ok "found" || fail "not pulled - run: ollama pull $MODEL_NAME"

echo "4. Tool call through the OpenAI-compatible API (first call loads the model; can take a while)"
start=$(date +%s)
resp=$(curl -s -m 600 $O/v1/chat/completions -H 'content-type: application/json' -d '{
  "model": "'"$MODEL_NAME"'", "temperature": 0,
  "messages": [{"role":"system","content":"You are a Kubernetes assistant. '"${SYSTEM_PROMPT_EXTRA:-}"'"},
               {"role":"user","content":"List the pods in namespace demo."}],
  "tools": [{"type":"function","function":{"name":"list_pods","description":"List pods in a namespace",
            "parameters":{"type":"object","properties":{"namespace":{"type":"string"}},"required":["namespace"]}}}]}')
secs=$(( $(date +%s) - start ))
if echo "$resp" | grep -q '"tool_calls"' && echo "$resp" | grep -q 'list_pods'; then
  ok "model called list_pods (${secs}s)"
else
  fail "no tool call in response (${secs}s) - pick a tool-capable model. Response: $(echo "$resp" | head -c 400)"
fi

echo "5. Loaded models (check CONTEXT is ~32768, not the small default)"
ollama ps 2>/dev/null || warn "ollama CLI not on PATH"
[[ -z "${OLLAMA_CONTEXT_LENGTH:-}" ]] && warn "OLLAMA_CONTEXT_LENGTH not set in this shell - confirm the server was started with it (see CONTEXT above)"

echo
echo "Host looks good. Next: ./scripts/mac-up.sh"
