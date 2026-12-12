#!/usr/bin/env bash
# start.sh — Start the MIT Learn local development environment.
#
# What this script does:
#   1. Validates that setup.sh has been run (cluster exists, kubeconfig configured)
#   2. Syncs Python dependencies via uv
#   3. Starts the Tilt development server
#
# Prerequisites: setup.sh must be run first.
#
# Usage:
#   ./local-dev/scripts/start.sh [tilt flags]
#   ./local-dev/scripts/start.sh --port 10351
#   ./local-dev/scripts/start.sh --host 0.0.0.0

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
CLUSTER_NAME="local-dev"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
log() { echo "▶ $*"; }
ok() { echo "  ✓ $*"; }
warn() { echo "  ⚠ $*"; }
err() {
	echo "  ✗ $*" >&2
	exit 1
}

# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
log "Validating local dev environment..."

# Check that k3d cluster exists
if ! k3d cluster list 2>/dev/null | grep -q "^${CLUSTER_NAME}"; then
	err "Cluster '${CLUSTER_NAME}' not found. Run ./local-dev/scripts/setup.sh first."
fi
ok "Cluster '${CLUSTER_NAME}' found."

# k3d records the server's fixed IP (`subnet:` in k3d-config.yaml) as a label
# on its container. A cluster created before that setting has none, and a
# stop/start or a Docker VM restart can leave its API down.
# Migration shim, added 2026-11-30: remove this check after 2027-01-29.
if [[ -z "$(docker inspect -f '{{index .Config.Labels "k3d.node.staticIP"}}' "k3d-${CLUSTER_NAME}-server-0" 2>/dev/null)" ]]; then
	warn "This cluster's server has no fixed IP: it predates 'subnet: auto' in k3d-config.yaml."
	warn "Recreate it when convenient. See \"k3s exits with 'failed to find interface with specified node ip'\" in local-dev/README.md."
fi

# Start the cluster if it is stopped (stop.sh pauses it via 'k3d cluster stop').
# The SERVERS column reports running/total (e.g. "1/1" running, "0/1" stopped).
SERVERS_STATUS="$(k3d cluster list "${CLUSTER_NAME}" --no-headers 2>/dev/null | awk '{print $2}')"
if [[ "${SERVERS_STATUS}" == 0/* ]]; then
	log "Cluster '${CLUSTER_NAME}' is stopped. Starting it..."
	if ! k3d cluster start "${CLUSTER_NAME}"; then
		err "Failed to start cluster '${CLUSTER_NAME}'. If the output above says 'Address already in use', run ./local-dev/scripts/stop.sh and then this script again; if the registry holds the server's address, also run 'docker stop k3d-registry.localhost' before this script. See \"k3s exits with 'failed to find interface with specified node ip'\" in local-dev/README.md."
	fi
	ok "Cluster '${CLUSTER_NAME}' started."
else
	ok "Cluster '${CLUSTER_NAME}' is running."
fi

# The registry is not a cluster node (no k3d.cluster label), so 'k3d cluster
# start' never touches it, and its unless-stopped policy will not revive it
# after an explicit stop (Docker Desktop dashboard, docker stop, a failed
# prune). Nothing else brings it back, and every image push then times out.
REGISTRY_STATE="$(docker inspect -f '{{.State.Running}}' k3d-registry.localhost 2>/dev/null)" ||
	err "Registry 'k3d-registry.localhost' not found. Run ./local-dev/scripts/setup.sh first."
if [[ "${REGISTRY_STATE}" != "true" ]]; then
	log "Registry 'k3d-registry.localhost' is stopped. Starting it..."
	docker start k3d-registry.localhost >/dev/null || err "Failed to start registry. Try 'docker start k3d-registry.localhost' manually."
fi
ok "Registry 'k3d-registry.localhost' is running."

# Check that kubeconfig context exists
if ! kubectl config get-contexts "local-dev" &>/dev/null; then
	err "kubectl context 'local-dev' not found. Run ./local-dev/scripts/setup.sh first."
fi
ok "kubectl context 'local-dev' configured."

# scripts/eks/eks.py setup can leave QA/Production contexts in ~/.kube/config
# (older versions wrote there by default). They authenticate through eks.py, so a
# bare kubectl can land on them. Best-effort: only eks.py's entries are detected.
if kubectl config view --kubeconfig "${HOME}/.kube/config" -o jsonpath='{.users[*].user.exec.args}' 2>/dev/null |
	grep -qF 'scripts/eks/eks.py","exec-credential"'; then
	err "${HOME}/.kube/config holds EKS contexts from scripts/eks/eks.py. Remove them with: uv run python scripts/eks/eks.py prune-default-kubeconfig"
fi

# Set active context
kubectl config use-context "local-dev" &>/dev/null

# Check that TLS certs exist
CERT_DIR="${REPO_ROOT}/local-dev/certs"
CERT_FILE="${CERT_DIR}/local-dev.pem"
if [[ ! -f "$CERT_FILE" ]]; then
	err "TLS certificates not found at ${CERT_FILE}. Run ./local-dev/scripts/setup.sh first."
fi
ok "TLS certificates found."

# ---------------------------------------------------------------------------
# Is this the cluster the Pulumi state was written against?
# ---------------------------------------------------------------------------
# State lives in this checkout and outlives the cluster. The stacks mostly
# recover on their own (every stack refreshes before applying), but the
# databases in a replaced cluster are empty, and unannounced that reads as data
# disappearing. The exception is apps-infra's dynamic resources, which refresh
# with the old cluster's Keycloak credentials; see
# pulumi-drop-dynamic-resources.py.
# kube-system's UID is assigned at bootstrap, so it changes with the cluster.
# The marker sits under .pulumi so wiping the state wipes the claim too.
CLUSTER_ID_FILE="${REPO_ROOT}/local-dev/infra/.pulumi/cluster-id"
live_cluster_id="$(kubectl --context local-dev get namespace kube-system -o jsonpath='{.metadata.uid}' 2>/dev/null)" || true

if [[ -z "${live_cluster_id}" ]]; then
	warn "Could not read the cluster's identity; skipping the replaced-cluster check."
elif [[ ! -f "${CLUSTER_ID_FILE}" ]]; then
	mkdir -p "$(dirname "${CLUSTER_ID_FILE}")"
	echo "${live_cluster_id}" >"${CLUSTER_ID_FILE}"
	ok "Recorded this cluster's identity."
elif [[ "$(cat "${CLUSTER_ID_FILE}")" != "${live_cluster_id}" ]]; then
	warn "This is not the cluster the Pulumi state was written against."
	warn "  It was replaced without teardown.sh — deleted by hand, or swept up by"
	warn "  'docker system prune', which removes stopped containers and orphans"
	warn "  the anonymous volumes holding every node's data."
	warn "  The infra stacks will reconcile and rebuild what is missing, but the"
	warn "  app databases in the new cluster are empty."
	# Newest dump that is actually complete: pg-backup.sh makes its directory up
	# front, so an interrupted run leaves one behind. keycloak-users.json is the
	# last artifact it writes, and the manifest/dump counts are the same check
	# pg-restore.sh makes. `|| true`: no .backups directory is the common case,
	# and pipefail would otherwise abort the script mid-warning.
	newest_backup=""
	while read -r candidate; do
		[[ -n "${candidate}" && -f "${candidate}/manifest.txt" ]] || continue
		[[ -s "${candidate}/keycloak-users.json" ]] || continue
		listed="$(wc -l <"${candidate}/manifest.txt" | tr -d ' ')"
		dumps="$(find "${candidate}" -maxdepth 1 -name '*.dump' | wc -l | tr -d ' ')"
		if [[ "${listed}" == "${dumps}" && "${dumps}" != "0" ]]; then
			newest_backup="${candidate}"
			break
		fi
	done < <(find "${REPO_ROOT}/local-dev/.backups" -mindepth 1 -maxdepth 1 -type d 2>/dev/null | sort -r || true)
	if [[ -n "${newest_backup}" ]]; then
		warn "  Newest dump is ${newest_backup##*/} — load it with:"
		warn "    ./local-dev/scripts/pg-restore.sh local-dev/.backups/${newest_backup##*/}"
	else
		warn "  No dump to restore from — worth running ./local-dev/scripts/pg-backup.sh"
		warn "  once there is data worth keeping."
	fi
	# The marker moves only once the stale resources are gone, so a failed
	# reset is retried on the next start instead of being forgotten.
	if python3 "${REPO_ROOT}/local-dev/scripts/pulumi-drop-dynamic-resources.py" \
		"${REPO_ROOT}/local-dev/infra/apps_infra" local-dev.apps-infra.Dev; then
		echo "${live_cluster_id}" >"${CLUSTER_ID_FILE}"
	else
		warn "  apps-infra will fail its refresh with 401 until its SCIM resources"
		warn "  are dropped from state. start.sh retries on the next run."
	fi
else
	ok "Pulumi state matches this cluster."
fi

# ---------------------------------------------------------------------------
# Heal stale container DNS (post-network-change recovery)
# ---------------------------------------------------------------------------
# Docker bakes a container's resolv.conf at start and never revisits it, so
# moving the host between networks leaves long-running containers pointing at
# resolvers they can no longer reach — image pulls and dagger builds then time
# out on the registry. This runs before the exec heal on purpose: re-baking DNS
# restarts the container anyway, and heal-exec.sh only bounces nodes that fail
# its own probe, so a node healed here is not restarted twice.
# This is a no-op when everything is current. Best-effort: never block startup.
log "Checking container DNS freshness..."
if ! "${SCRIPT_DIR}/heal-dns.sh"; then
	warn "DNS heal reported problems; continuing to start Tilt anyway."
fi

# ---------------------------------------------------------------------------
# Heal wedged kubelet exec/streaming (post-sleep recovery)
# ---------------------------------------------------------------------------
# After a Docker VM pause on Mac sleep (OrbStack or Docker Desktop), a node's kubelet exec/streaming server
# can come back wedged, so `kubectl exec` 502s even though the node is Ready.
# This is a no-op when everything is healthy. Best-effort: never block startup.
log "Checking kubelet exec/streaming health..."
if ! "${SCRIPT_DIR}/heal-exec.sh"; then
	warn "Exec heal reported problems; continuing to start Tilt anyway."
fi

# ---------------------------------------------------------------------------
# Sync Python dependencies
# ---------------------------------------------------------------------------
log "Syncing Python dependencies via uv..."

if ! command -v uv &>/dev/null; then
	err "uv not found. Install it and re-run: https://docs.astral.sh/uv/getting-started/installation/"
fi

cd "${REPO_ROOT}"
uv sync --quiet
ok "Python dependencies synced."

# ---------------------------------------------------------------------------
# Start Tilt
# ---------------------------------------------------------------------------
log "Starting Tilt..."
log "  Tilt UI will be available at http://localhost:10350"
log "  Press Ctrl+C to stop Tilt."
log "  To pause the cluster for a fast resume later, run:"
log "    ./local-dev/scripts/stop.sh"
log "  To destroy the entire cluster, run:"
log "    ./local-dev/scripts/teardown.sh"
log ""

# Pass all arguments to tilt up (allows --port, --host, etc.)
exec tilt up --context local-dev "$@"
