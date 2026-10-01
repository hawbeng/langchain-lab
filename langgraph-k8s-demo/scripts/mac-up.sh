#!/usr/bin/env bash
# Deploy the agent on local k3s (Mac) with LiteLLM in front of Ollama running natively on macOS.
#
#   1. find the Mac host from inside the k3s VM and verify Ollama answers there
#   2. deploy LiteLLM (ns llm) with the ops-agent alias -> Ollama, optional ops-agent-cloud -> Gemini
#   3. pin LiteLLM egress to the host IP with NetworkPolicy
#   4. prove a tool call works through the gateway
#   5. deploy the agent (scripts/deploy.sh) pointed at the gateway, plus agent -> gateway NetworkPolicy
#
# Settings: .env.mac (see .env.mac.example). Run scripts/mac-check.sh on the host first.
# Portable to macOS bash 3.2 / BSD tools.
set -euo pipefail
cd "$(dirname "$0")/.."
export ENV_FILE="${ENV_FILE:-.env.mac}"
[[ -f "$ENV_FILE" ]] || { echo "Missing $ENV_FILE - cp .env.mac.example .env.mac and edit it"; exit 1; }
set -a; . "./$ENV_FILE"; set +a
: "${OLLAMA_MODEL:?set OLLAMA_MODEL in $ENV_FILE}"
CLOUD_MODEL="${CLOUD_MODEL:-gemini-3.8-flash}"
CURL_IMAGE=curlimages/curl:8.22.0
say() { echo; echo "==> $*"; }

say "Context: $(kubectl config current-context)"
arch=$(kubectl get nodes -o jsonpath='{.items[0].status.nodeInfo.architecture}')
echo "    node architecture: $arch"
if [[ "$arch" != "arm64" && "${ALLOW_ANY_CONTEXT:-0}" != "1" ]]; then
  echo "    This overlay is meant for k3s on Apple Silicon. Switch context, or set ALLOW_ANY_CONTEXT=1 to override."
  exit 1
fi

# ---------------------------------------------------------------------------- 1. host discovery
if [[ -n "${OLLAMA_IP:-}" ]]; then
  say "Using OLLAMA_IP=$OLLAMA_IP from $ENV_FILE"
  targets="$OLLAMA_IP"
else
  say "Discovering the Mac host from inside the cluster"
  targets="host.rancher-desktop.internal host.lima.internal host.orb.internal host.docker.internal host.k3d.internal"
fi
# Probe from the default namespace (no NetworkPolicies there) with a throwaway pod.
probe=$(kubectl run "ollama-probe-$RANDOM" -n default --rm -i --restart=Never --quiet --image="$CURL_IMAGE" \
  --command -- sh -c 'for h in '"$targets"'; do
      out=$(curl -s -m 4 -w "\n%{remote_ip}" "http://$h:11434/api/tags") || continue
      ip=$(echo "$out" | tail -n1); body=$(echo "$out" | sed "\$d")
      echo "FOUND $h $ip"; echo "$body"; exit 0
    done; echo NOTFOUND' 2>/dev/null) || true
line=$(echo "$probe" | grep -E '^(FOUND|NOTFOUND)' | head -n1)
if [[ "$line" != FOUND* ]]; then
  echo "    Could not reach Ollama on :11434 from a pod (tried: $targets)."
  echo "    Run ./scripts/mac-check.sh on the Mac; make sure Ollama listens on 0.0.0.0 and the macOS firewall allows it."
  echo "    If your VM uses another host alias, set OLLAMA_IP in $ENV_FILE."
  exit 1
fi
host=$(echo "$line" | awk '{print $2}'); ip=$(echo "$line" | awk '{print $3}')
echo "    reached Ollama at $host ($ip)"
echo "$probe" | grep -qF "\"$OLLAMA_MODEL\"" || { echo "    Model $OLLAMA_MODEL is not pulled on the host: ollama pull $OLLAMA_MODEL"; exit 1; }
echo "    model $OLLAMA_MODEL present"

# ---------------------------------------------------------------------------- 2. LiteLLM
say "Deploying LiteLLM gateway (namespace llm)"
kubectl apply -f k8s/mac/50-litellm.yaml

# Endpoint for the selector-less ollama-host Service = the Mac's IP.
kubectl apply -f - <<EOF
apiVersion: discovery.k8s.io/v1
kind: EndpointSlice
metadata:
  name: ollama-host-1
  namespace: llm
  labels: {kubernetes.io/service-name: ollama-host}
addressType: IPv4
ports: [{name: http, port: 11434, protocol: TCP}]
endpoints: [{addresses: ["$ip"]}]
EOF

# Master key: generated once, kept across reruns. The agent gets it as its OPENAI_API_KEY.
if kubectl -n llm get secret litellm >/dev/null 2>&1; then
  MASTER_KEY=$(kubectl -n llm get secret litellm -o jsonpath='{.data.LITELLM_MASTER_KEY}' | base64 --decode)
else
  MASTER_KEY="sk-$(openssl rand -hex 24 2>/dev/null || python3 -c 'import secrets; print(secrets.token_hex(24))')"
fi
secret_args=(--from-literal=LITELLM_MASTER_KEY="$MASTER_KEY")
[[ -n "${LITELLM_GOOGLE_API_KEY:-}" ]] && secret_args+=(--from-literal=GOOGLE_API_KEY="$LITELLM_GOOGLE_API_KEY")
kubectl -n llm create secret generic litellm "${secret_args[@]}" --dry-run=client -o yaml | kubectl apply -f -

cfg=$(mktemp); trap 'rm -f "$cfg"' EXIT
cat > "$cfg" <<EOF
model_list:
  - model_name: ops-agent                  # local: Ollama on the Mac (Metal GPU)
    litellm_params:
      model: ollama_chat/$OLLAMA_MODEL
      api_base: http://ollama-host.llm.svc.cluster.local:11434
EOF
if [[ -n "${LITELLM_GOOGLE_API_KEY:-}" ]]; then
  cat >> "$cfg" <<EOF
  - model_name: ops-agent-cloud            # cloud: same agent, same gateway, for A/B evals
    litellm_params:
      model: gemini/$CLOUD_MODEL
      api_key: os.environ/GOOGLE_API_KEY
EOF
fi
cat >> "$cfg" <<EOF
litellm_settings:
  drop_params: true                        # ignore OpenAI params a backend doesn't support
  request_timeout: 600
general_settings:
  master_key: os.environ/LITELLM_MASTER_KEY
EOF
kubectl -n llm create configmap litellm-config --from-file=config.yaml="$cfg" --dry-run=client -o yaml | kubectl apply -f -

# ---------------------------------------------------------------------------- 3. NetworkPolicy
kubectl apply -f - <<EOF
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: {name: default-deny, namespace: llm}
spec: {podSelector: {}, policyTypes: ["Ingress", "Egress"]}
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: {name: litellm, namespace: llm}
spec:
  podSelector: {matchLabels: {app: litellm}}
  policyTypes: ["Ingress", "Egress"]
  ingress:
    # only the agent may call the gateway (kubectl port-forward also works for testing)
    - from:
        - namespaceSelector: {matchLabels: {kubernetes.io/metadata.name: agent-demo}}
          podSelector: {matchLabels: {app: cluster-ops-agent}}
      ports: [{port: 4000}]
  egress:
    - ports: [{port: 53, protocol: UDP}, {port: 53, protocol: TCP}]
    - to: [{ipBlock: {cidr: $ip/32}}]      # Ollama on the Mac, nothing else on the host
      ports: [{port: 11434}]
    - ports: [{port: 443}]                 # cloud alias (Gemini); remove for a fully local setup
EOF

kubectl -n llm rollout restart deployment/litellm >/dev/null   # pick up config/secret changes
kubectl -n llm rollout status deployment/litellm --timeout=300s

# ---------------------------------------------------------------------------- 4. prove the gateway
say "Testing a tool call through the gateway (first call may load the model)"
kubectl -n llm port-forward svc/litellm 14000:4000 >/dev/null 2>&1 & PF=$!
trap 'rm -f "$cfg"; kill $PF 2>/dev/null || true' EXIT
for _ in $(seq 30); do curl -s -m 2 http://127.0.0.1:14000/health/liveliness >/dev/null && break; sleep 1; done
start=$(date +%s)
resp=$(curl -s -m 600 http://127.0.0.1:14000/v1/chat/completions \
  -H "Authorization: Bearer $MASTER_KEY" -H 'content-type: application/json' -d '{
  "model": "ops-agent", "temperature": 0,
  "messages": [{"role":"system","content":"You are a Kubernetes assistant. '"${SYSTEM_PROMPT_EXTRA:-}"'"},
               {"role":"user","content":"List the pods in namespace demo."}],
  "tools": [{"type":"function","function":{"name":"list_pods","description":"List pods in a namespace",
            "parameters":{"type":"object","properties":{"namespace":{"type":"string"}},"required":["namespace"]}}}]}')
if echo "$resp" | grep -q '"tool_calls"' && echo "$resp" | grep -q 'list_pods'; then
  echo "    ops-agent -> $OLLAMA_MODEL called list_pods via LiteLLM ($(( $(date +%s) - start ))s)"
else
  echo "    Gateway test failed: $(echo "$resp" | head -c 500)"; exit 1
fi
kill $PF 2>/dev/null || true

# ---------------------------------------------------------------------------- 5. agent
say "Deploying the agent against the gateway ($MODEL)"
export OPENAI_API_KEY="$MASTER_KEY"
./scripts/deploy.sh
kubectl apply -f k8s/mac/60-agent-to-llm-networkpolicy.yaml

echo
echo "==> Done. Agent -> LiteLLM (ops-agent) -> Ollama $OLLAMA_MODEL on $host ($ip)"
echo "    Demo:    ENV_FILE=$ENV_FILE ./scripts/demo.sh"
echo "    Compare: ./scripts/mac-compare.sh   (local vs cloud eval in LangSmith)"
