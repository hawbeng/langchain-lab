#!/usr/bin/env bash
# Register this repo with Rancher Fleet (run against Rancher's LOCAL cluster):
#   - read-only SSH deploy key for the repo (private key -> Secret in fleet-local/fleet-default only;
#     public key -> GitHub via `gh`; nothing is printed or kept on disk)
#   - GitRepo langchain-lab-pilot (fleet-local -> local cluster, fleet/aiops-pilot)
#   - GitRepo langchain-lab-demo  (fleet-default -> DEMO_CLUSTER, fleet/demo + fleet/demo-faults)
# Both with drift correction, so manual changes are reverted to what Git says.
#
#   KUBECONFIG=~/.kube/rancher-local.yaml BRANCH=main ./scripts/setup-fleet.sh
set -euo pipefail
cd "$(dirname "$0")/.."
# python3 may be a non-working stub on Windows (Git Bash); use whichever Python actually runs.
PY=python3; "$PY" -c "" 2>/dev/null || PY=python
REPO_SLUG="${REPO_SLUG:-hawbeng/langchain-lab}"
BRANCH="${BRANCH:-main}"
DEMO_CLUSTER="${DEMO_CLUSTER:-c-j45lr}"          # harvester-01's Fleet cluster name in fleet-default
KEY_TITLE="rancher-fleet (read-only)"
echo "==> Context: $(kubectl config current-context)  repo $REPO_SLUG@$BRANCH"
kubectl get crd gitrepos.fleet.cattle.io >/dev/null

# SSH over port 443 (ssh.github.com): same deploy key, survives networks that throttle/filter port 22
# (seen in this lab: intermittent "dial tcp ...:22: connection timed out" in Fleet's clone job).
GIT_URL="${GIT_URL:-ssh://git@ssh.github.com:443/${REPO_SLUG}.git}"
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
# GitHub's SSH host keys via the authenticated API (unauthenticated /meta is rate-limited and can return nothing).
gh api meta > "$tmp/meta.json" || { echo "could not read GitHub SSH host keys (gh api meta)"; exit 1; }
"$PY" -c '
import json, sys
keys = json.load(sys.stdin)["ssh_keys"]
for host in ("github.com", "[ssh.github.com]:443"):
    for key in keys:
        print(host, key)' < "$tmp/meta.json" > "$tmp/known_hosts"
[[ -s "$tmp/known_hosts" ]] || { echo "empty known_hosts - refusing to continue"; exit 1; }

if ! kubectl -n fleet-local get secret langchain-lab-git >/dev/null 2>&1; then
  ssh-keygen -q -t ed25519 -N "" -C "$KEY_TITLE" -f "$tmp/id"
  gh api "repos/$REPO_SLUG/keys" -f title="$KEY_TITLE" -f key="$(cat "$tmp/id.pub")" -F read_only=true \
    --jq '"    deploy key added: id=\(.id) read_only=\(.read_only)"'
else  # keep the existing deploy key; only refresh known_hosts
  kubectl -n fleet-local get secret langchain-lab-git -o jsonpath='{.data.ssh-privatekey}' | base64 --decode > "$tmp/id"
fi
for ns in fleet-local fleet-default; do
  kubectl -n "$ns" create secret generic langchain-lab-git --type=kubernetes.io/ssh-auth \
    --from-file=ssh-privatekey="$tmp/id" --from-file=known_hosts="$tmp/known_hosts" \
    --dry-run=client -o yaml | kubectl apply -f - >/dev/null
done

kubectl apply -f - <<EOF
apiVersion: fleet.cattle.io/v1alpha1
kind: GitRepo
metadata: {name: langchain-lab-pilot, namespace: fleet-local}
spec:
  repo: ${GIT_URL}
  branch: ${BRANCH}
  paths: [fleet/aiops-pilot]
  clientSecretName: langchain-lab-git
  pollingInterval: 1m
  correctDrift: {enabled: true}
---
apiVersion: fleet.cattle.io/v1alpha1
kind: GitRepo
metadata: {name: langchain-lab-demo, namespace: fleet-default}
spec:
  repo: ${GIT_URL}
  branch: ${BRANCH}
  paths: [fleet/demo, fleet/demo-faults]
  clientSecretName: langchain-lab-git
  pollingInterval: 1m
  correctDrift: {enabled: true}
  targets:
    - clusterName: ${DEMO_CLUSTER}
EOF
echo "==> Watch: kubectl get gitrepos -A ; kubectl get bundles -A | grep langchain-lab"
