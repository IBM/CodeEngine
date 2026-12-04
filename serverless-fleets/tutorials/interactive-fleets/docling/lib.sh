#!/bin/bash
# Shared helpers and configuration for deploy / clean / test / test-fleet.
# Source it; do not execute it.

if [[ -t 1 ]]; then C_BLUE=$'\033[94m'; C_GREEN=$'\033[32m'; C_YELLOW=$'\033[33m'; C_RED=$'\033[31m'; C_GREY=$'\033[90m'; C_END=$'\033[0m'
else C_BLUE=""; C_GREEN=""; C_YELLOW=""; C_RED=""; C_GREY=""; C_END=""; fi

step()  { echo; echo "${C_BLUE}═══ $* ═══${C_END}"; }
msg()   { echo "${C_BLUE}$*${C_END}"; }
ok()    { echo "${C_GREEN}✔  $*${C_END}"; }
warn()  { echo "${C_YELLOW}⚠  $*${C_END}" >&2; }
die()   { echo "${C_RED}✘  $*${C_END}" >&2; exit 1; }

# Every ibmcloud call goes through this wrapper, which prints the exact command
# (shell-quoted, copy-pasteable) before running it. The line goes to fd 3, a copy
# of the original stderr, so it stays visible even inside $(...) or when the
# call's own output is redirected to /dev/null. Secret values passed via
# --from-literal KEY=VALUE are masked, very long arguments shortened.
exec 3>&2
ibmcloud() {
  local arg line="" mask_next=0
  for arg in "$@"; do
    if (( mask_next )); then arg="${arg%%=*}=***"; mask_next=0; fi
    (( ${#arg} > 200 )) && arg="${arg:0:60}...(${#arg} chars)"   # e.g. the worker prehook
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

# ── Shared configuration (one variable per concept) ─────────────────────────
NAME_PREFIX="${NAME_PREFIX:-interactive-docling}"
FN_NAME="${FN_NAME:-interactive-docling-fn}"
TRUSTED_PROFILE_NAME="${TRUSTED_PROFILE_NAME:-interactive-docling-fn-access}"
AUTH_SECRET_NAME="${AUTH_SECRET_NAME:-${FN_NAME}-auth}"
ICR_REGISTRY="${ICR_REGISTRY:-private.de.icr.io}"
IMAGE_REPO="${IMAGE_REPO:-interactive-docling-task}"     # fleet task image
FN_IMAGE_REPO="${FN_IMAGE_REPO:-interactive-docling-fn}"  # function code bundle
COS_PREFIX="${COS_PREFIX:-interactive-docling}"
OUTPUT_STORE="${OUTPUT_STORE:-fleet-output-store}"   # PDS mounted at /data/results; the function reads/writes the same bucket

# Fleets created by ./deploy are named "<NAME_PREFIX>-<8 hex chars of the image content hash>".
FLEET_NAME_REGEX="^${NAME_PREFIX}-[0-9a-f]{8}\$"
BUILDRUN_PREFIX="${NAME_PREFIX}-build-"

# Prints "<name> <id>" for every fleet created by ./deploy.
list_own_fleets() {
  ibmcloud ce fleet list --output json \
    | jq -r --arg re "${FLEET_NAME_REGEX}" '.fleets[]? | select(.name | test($re)) | "\(.name) \(.id)"'
}

# Prints the function's API token (stored in a Code Engine secret by ./deploy).
read_api_token() {
  local raw
  raw=$(ibmcloud ce secret get --name "${AUTH_SECRET_NAME}" --decode --output json 2>/dev/null \
        | jq -r '.data.API_TOKEN // empty') || true
  if [[ ! "${raw}" =~ ^[0-9a-f]{64}$ ]]; then
    raw=$(printf '%s' "${raw}" | base64 --decode 2>/dev/null) || true  # older CLIs return base64
  fi
  [[ "${raw}" =~ ^[0-9a-f]{64}$ ]] && printf '%s' "${raw}"
}

# Sets COS_BUCKET and COS_REGION from the output PDS unless COS_BUCKET is already set.
resolve_results_bucket() {
  local pds
  COS_BUCKET="${COS_BUCKET:-}"
  COS_REGION="${COS_REGION:-}"
  [[ -n "${COS_BUCKET}" && -n "${COS_REGION}" ]] && return 0
  pds=$(ibmcloud ce pds get --name "${OUTPUT_STORE}" --output json) \
    || die "Persistent data store '${OUTPUT_STORE}' not found (see README prerequisites)."
  [[ -n "${COS_BUCKET}" ]] || COS_BUCKET=$(jq -r '.data.bucket_name // .cos_bucket_name // empty' <<<"${pds}")
  [[ -n "${COS_REGION}" ]] || COS_REGION=$(jq -r '.data.bucket_location // .bucket_region // empty' <<<"${pds}")
  [[ -n "${COS_BUCKET}" && -n "${COS_REGION}" ]] \
    || die "Could not derive bucket/region from PDS '${OUTPUT_STORE}'. Set COS_BUCKET and COS_REGION."
}
