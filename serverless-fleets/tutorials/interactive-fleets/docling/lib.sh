#!/bin/bash
# Shared names and helpers for deploy, clean, upload, test and test-fleet (source it).

if [[ -t 1 ]]; then C_BLUE=$'\033[94m'; C_GREEN=$'\033[32m'; C_YELLOW=$'\033[33m'; C_RED=$'\033[31m'; C_GREY=$'\033[90m'; C_END=$'\033[0m'
else C_BLUE=""; C_GREEN=""; C_YELLOW=""; C_RED=""; C_GREY=""; C_END=""; fi

step()  { echo; echo "${C_BLUE}═══ $* ═══${C_END}"; }
msg()   { echo "${C_BLUE}$*${C_END}"; }
ok()    { echo "${C_GREEN}✔  $*${C_END}"; }
warn()  { echo "${C_YELLOW}⚠  $*${C_END}" >&2; }
die()   { echo "${C_RED}✘  $*${C_END}" >&2; exit 1; }

# Prints every ibmcloud call (copy-pasteable) to the original stderr (fd 3), so it is
# visible even inside $(...). Values of --from-literal are masked, long arguments cut.
exec 3>&2
ibmcloud() {
  local arg line="" mask_next=0
  for arg in "$@"; do
    if (( mask_next )); then arg="${arg%%=*}=***"; mask_next=0; fi
    (( ${#arg} > 200 )) && arg="${arg:0:60}...(${#arg} chars)"
    [[ "${arg}" == "--from-literal" ]] && mask_next=1
    line+="$(printf '%q' "${arg}") "
  done
  echo "${C_GREY}\$ ibmcloud ${line% }${C_END}" >&3
  command ibmcloud "$@"
}

require_tools() {
  local t
  for t in "$@"; do type -P "$t" >/dev/null || die "'$t' is required but not installed"; done
}

require_ce_project() {
  ibmcloud ce project current >/dev/null 2>&1 \
    || die "No Code Engine project selected. Run: ibmcloud login … && ibmcloud ce project select --name <project>"
}

# ── Names ────────────────────────────────────────────────────────────────────
NAME_PREFIX="${NAME_PREFIX:-interactive-docling}"
FN_NAME="${FN_NAME:-interactive-docling-fn}"
TRUSTED_PROFILE_NAME="${TRUSTED_PROFILE_NAME:-interactive-docling-fn-access}"
AUTH_SECRET_NAME="${AUTH_SECRET_NAME:-${FN_NAME}-auth}"
ICR_REGISTRY="${ICR_REGISTRY:-private.de.icr.io}"
IMAGE_REPO="${IMAGE_REPO:-interactive-docling-task}"
COS_PREFIX="${COS_PREFIX:-interactive-docling}"
OUTPUT_STORE="${OUTPUT_STORE:-fleet-output-store}"   # PDS of the bucket used by function and worker
FLEET_NAME_REGEX="^${NAME_PREFIX}-[0-9a-f]{8}\$"      # fleets of ./deploy: <NAME_PREFIX>-<hash>
BUILDRUN_PREFIX="${NAME_PREFIX}-build-"

# "<name> <id>" of every fleet created by ./deploy.
list_own_fleets() {
  ibmcloud ce fleet list --output json \
    | jq -r --arg re "${FLEET_NAME_REGEX}" '.fleets[]? | select(.name | test($re)) | "\(.name) \(.id)"'
}

# The function's API token from its secret.
read_api_token() {
  ibmcloud ce secret get --name "${AUTH_SECRET_NAME}" --decode --output json 2>/dev/null \
    | jq -r '.data.API_TOKEN // empty'
}

# Sets COS_BUCKET and COS_REGION from the PDS OUTPUT_STORE, unless they are set.
resolve_results_bucket() {
  local pds
  COS_BUCKET="${COS_BUCKET:-}"
  COS_REGION="${COS_REGION:-}"
  [[ -n "${COS_BUCKET}" && -n "${COS_REGION}" ]] && return 0
  pds=$(ibmcloud ce pds get --name "${OUTPUT_STORE}" --output json) \
    || die "Persistent data store '${OUTPUT_STORE}' not found (see README prerequisites)."
  [[ -n "${COS_BUCKET}" ]] || COS_BUCKET=$(jq -r '.data.bucket_name // empty' <<<"${pds}")
  [[ -n "${COS_REGION}" ]] || COS_REGION=$(jq -r '.data.bucket_location // empty' <<<"${pds}")
  [[ -n "${COS_BUCKET}" && -n "${COS_REGION}" ]] \
    || die "Could not read bucket and region from PDS '${OUTPUT_STORE}'. Set COS_BUCKET and COS_REGION."
}
