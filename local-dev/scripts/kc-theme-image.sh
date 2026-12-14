#!/usr/bin/env bash
# kc-theme-image.sh — run local Keycloak with an unreleased ol-keycloakify theme
#
# Builds the theme from an ol-keycloakify checkout into a Keycloak image
# (local-dev/keycloak/Dockerfile), pushes it to the k3d registry, and points the
# core stack at it through its `keycloak_image` config. A running
# `tilt up` picks the change up on its own: local-infra-core re-applies and the
# operator rolls keycloak-0, which takes a minute or two and logs every local
# session out.
#
# Usage:
#   ./local-dev/scripts/kc-theme-image.sh [CHECKOUT]   # default: ../ol-keycloakify
#   ./local-dev/scripts/kc-theme-image.sh --reset      # back to the published image
#
# The default checkout is the ol-keycloakify sibling of this repo, the same
# workspace layout the root Tiltfile assumes (MITOL_WORKSPACE_ROOT overrides the
# workspace directory there and here). The image tag is the checkout's short
# HEAD plus a hash of its uncommitted changes and of the Dockerfile, so each
# distinct input gets its own tag and the operator rolls once per change.
#
# Environment:
#   DOCKER                  docker CLI to invoke (default: docker)
#   LOCAL_DEV_REGISTRY_PUSH registry as the host reaches it (default: localhost:5001)
#   LOCAL_DEV_REGISTRY_PULL registry as the cluster nodes reach it
#                           (default: k3d-registry.localhost:5000)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
DOCKERFILE="${REPO_ROOT}/local-dev/keycloak/Dockerfile"
CORE_STACK_DIR="${REPO_ROOT}/local-dev/infra/core"
CORE_STACK="local-dev.core.Dev"
CORE_STACK_FILE="${CORE_STACK_DIR}/Pulumi.${CORE_STACK}.yaml"
# The projection of LOCAL_DEV_KEYCLOAK_IMAGE_DIGEST in src/bridge/lib/versions.py
# that the sync-version-pins hook keeps in step with it.
BASE_DIGEST_PIN="${REPO_ROOT}/src/bridge/lib/version_pins/LOCAL_DEV_KEYCLOAK_IMAGE_DIGEST"

DOCKER="${DOCKER:-docker}"
# The daemon treats `localhost` as insecure automatically but insists on TLS for
# `k3d-registry.localhost`, so pushes go to the former; in-cluster pulls use the
# k3s registry mirror name, which is also how Tilt-built images are referenced.
PUSH_REGISTRY="${LOCAL_DEV_REGISTRY_PUSH:-localhost:5001}"
PULL_REGISTRY="${LOCAL_DEV_REGISTRY_PULL:-k3d-registry.localhost:5000}"
REPO="keycloak"

die() { echo "error: $*" >&2; exit 1; }

usage() { sed -n '2,/^$/p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

core_config() { pulumi -C "${CORE_STACK_DIR}" config "$@" --stack "${CORE_STACK}"; }

case "${1:-}" in -h|--help) usage; exit 0 ;; esac

for tool in "${DOCKER}" jq curl git shasum kubectl pulumi; do
  command -v "${tool}" >/dev/null || die "${tool} is required"
done
# Run against a missing stack file, `pulumi config set` would write one holding
# only keycloak_image, without the example's encryptionsalt or APISIX keys; the
# root Tiltfile creates it from the example. `config` itself also fails until
# the stack exists in state, which local-infra-core's first apply ensures.
# Checked here so a fresh checkout fails before the build, not after it.
if [[ ! -f "${CORE_STACK_FILE}" ]] || ! core_config >/dev/null 2>&1; then
  die "the core stack is not set up yet; start Tilt (./local-dev/scripts/start.sh) and let local-infra-core apply once"
fi

case "${1:-}" in
  --reset)
    core_config rm keycloak_image
    echo "keycloak_image removed from ${CORE_STACK_FILE}. If Tilt is running, local-infra-core re-applies and keycloak-0 rolls back to the published image (a minute or two)."
    exit 0
    ;;
  -*) die "unknown option: $1 (see --help)" ;;
esac

WORKSPACE_ROOT="${MITOL_WORKSPACE_ROOT:-${REPO_ROOT}/..}"
CHECKOUT="${1:-${WORKSPACE_ROOT}/ol-keycloakify}"
[[ -f "${CHECKOUT}/package.json" && -f "${CHECKOUT}/vite.config.ts" ]] \
  || die "${CHECKOUT} does not look like an ol-keycloakify checkout (pass the path as the first argument)"
CHECKOUT="$(cd "${CHECKOUT}" && pwd)"

curl -sf "http://${PUSH_REGISTRY}/v2/" >/dev/null \
  || die "no registry at ${PUSH_REGISTRY}; is the k3d cluster running? (./local-dev/scripts/start.sh)"

# The Dockerfile's base must be the image the core stack runs by default, so
# read the digest from the one place it is pinned rather than duplicating it.
BASE_DIGEST="$(grep -o '^sha256:[0-9a-f]\{64\}$' "${BASE_DIGEST_PIN}")"
[[ -n "${BASE_DIGEST}" ]] || die "no mitodl/keycloak digest in ${BASE_DIGEST_PIN}"

# The base is published for amd64 and arm64. Build for the k3d nodes'
# architecture, not the builder's default: a remote buildx builder would build
# its own, and containerd runs a lone manifest for another arch under
# emulation.
node_arch="$(kubectl --context local-dev get nodes \
  -o jsonpath='{.items[0].status.nodeInfo.architecture}')"
[[ -n "${node_arch}" ]] || die "could not read the k3d node architecture"

# Tag: short HEAD plus a hash of the tracked modifications, untracked files
# (gitignored ones excluded), the Dockerfile, the base and the target
# architecture, so edits made without committing still get a fresh tag and a
# fresh rollout.
head_sha="$(git -C "${CHECKOUT}" rev-parse --short HEAD)"
input_hash="$(
  {
    git -C "${CHECKOUT}" diff HEAD --
    git -C "${CHECKOUT}" ls-files --others --exclude-standard -z \
      | (cd "${CHECKOUT}" && xargs -0 cat 2>/dev/null)
    cat "${DOCKERFILE}"
    echo "${BASE_DIGEST}"
    echo "linux/${node_arch}"
  } | shasum -a 256 | cut -c1-8
)"
TAG="${head_sha}-${input_hash}"
PUSH_REF="${PUSH_REGISTRY}/${REPO}:${TAG}"
PULL_REF="${PULL_REGISTRY}/${REPO}:${TAG}"

echo "Building ${PUSH_REF} for linux/${node_arch} from ${CHECKOUT} ..."
# --provenance=false --sbom=false keeps the push a single image manifest:
# BuildKit's default attestation turns it into an OCI index.
"${DOCKER}" build \
  --platform "linux/${node_arch}" \
  --provenance=false --sbom=false \
  --build-arg "BASE_IMAGE=mitodl/keycloak@${BASE_DIGEST}" \
  -f "${DOCKERFILE}" \
  -t "${PUSH_REF}" \
  "${CHECKOUT}"
"${DOCKER}" push "${PUSH_REF}"

media="$(curl -sf "http://${PUSH_REGISTRY}/v2/${REPO}/manifests/${TAG}" \
  -H 'Accept: application/vnd.oci.image.manifest.v1+json' \
  -H 'Accept: application/vnd.docker.distribution.manifest.v2+json' \
  -H 'Accept: application/vnd.oci.image.index.v1+json' \
  -H 'Accept: application/vnd.docker.distribution.manifest.list.v2+json' \
  | jq -r '.mediaType // empty')"
case "${media}" in
  *index*|*manifest.list*)
    die "${PUSH_REF} was pushed as a multi-manifest index (${media}); the cluster nodes cannot pull it. Is a buildx driver overriding --provenance/--sbom?" ;;
esac

core_config set keycloak_image "${PULL_REF}"
cat <<EOF
keycloak_image = ${PULL_REF} set in ${CORE_STACK_FILE}

If Tilt is running it re-applies local-infra-core now and the operator rolls
keycloak-0 (a minute or two). Every local session is logged out by the restart.
Follow along with:
  kubectl --context local-dev -n local-infra rollout status statefulset/keycloak
Return to the published image with:
  ${BASH_SOURCE[0]} --reset
EOF
