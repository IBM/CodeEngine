#!/bin/bash
# Shared names and helpers for deploy, clean, test and test-fleet (source it).

if [[ -t 1 ]]; then C_BLUE=$'\033[94m'; C_GREEN=$'\033[32m'; C_YELLOW=$'\033[33m'; C_RED=$'\033[31m'; C_GREY=$'\033[90m'; C_END=$'\033[0m'
else C_BLUE=""; C_GREEN=""; C_YELLOW=""; C_RED=""; C_GREY=""; C_END=""; fi

step() { echo; echo "${C_BLUE}═══ $* ═══${C_END}"; }
msg()  { echo "${C_BLUE}$*${C_END}"; }
ok()   { echo "${C_GREEN}✔  $*${C_END}"; }
warn() { echo "${C_YELLOW}⚠  $*${C_END}" >&2; }
die()  { echo "${C_RED}✘  $*${C_END}" >&2; exit 1; }

# Prints every ibmcloud call to the original stderr (fd 3), also inside $(...).
# Values of --from-literal are masked, long arguments shortened.
exec 3>&2
ibmcloud() {
  local arg line="" mask=0
  for arg in "$@"; do
    (( mask )) && { arg="${arg%%=*}=***"; mask=0; }
    (( ${#arg} > 200 )) && arg="${arg:0:60}...(${#arg} chars)"
    [[ "${arg}" == "--from-literal" ]] && mask=1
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
    || die "No Code Engine project selected: ibmcloud login … && ibmcloud ce project select --name <project>"
}

# ── Names ────────────────────────────────────────────────────────────────────
NAME_PREFIX="${NAME_PREFIX:-interactive-wordcount}"
FLEET_NAME="${NAME_PREFIX}"
FN_NAME="${NAME_PREFIX}-fn"
AUTH_SECRET_NAME="${NAME_PREFIX}-fn-auth"
TRUSTED_PROFILE_NAME="${NAME_PREFIX}-fn-access"
BUILDRUN_PREFIX="${NAME_PREFIX}-build-"
IMAGE_REPO="${NAME_PREFIX}-task"
ICR_REGISTRY="${ICR_REGISTRY:-private.de.icr.io}"
COS_PREFIX="${COS_PREFIX:-interactive-fleet-result}"  # 1-day lifecycle rule from init-fleet-sandbox
OUTPUT_STORE="${OUTPUT_STORE:-fleet-output-store}"   # PDS of the bucket

fleet_id() {
  ibmcloud ce fleet list --output json \
    | jq -r --arg n "${FLEET_NAME}" 'first(.fleets[]? | select(.name == $n) | .id) // empty'
}

read_api_token() {
  ibmcloud ce secret get --name "${AUTH_SECRET_NAME}" --decode --output json 2>/dev/null \
    | jq -r '.data.API_TOKEN // empty'
}

# Sets COS_BUCKET and COS_REGION from the PDS OUTPUT_STORE.
resolve_bucket() {
  local pds
  pds=$(ibmcloud ce pds get --name "${OUTPUT_STORE}" --output json) \
    || die "Persistent data store '${OUTPUT_STORE}' not found (README, Prerequisites)"
  COS_BUCKET=$(jq -r '.data.bucket_name // empty' <<<"${pds}")
  COS_REGION=$(jq -r '.data.bucket_location // empty' <<<"${pds}")
  [[ -n "${COS_BUCKET}" && -n "${COS_REGION}" ]] || die "No bucket and region in PDS '${OUTPUT_STORE}'"
}
