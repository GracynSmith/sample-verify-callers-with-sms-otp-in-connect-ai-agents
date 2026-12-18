#!/usr/bin/env bash
# =============================================================================
# profile-drop.sh  -  Profile Drop: add or update one test customer.
#
# PURPOSE
#   Asks for the details the AI agent will collect (name, account number, date
#   of birth) plus the mobile number that receives the OTP, writes a one-row
#   CSV and drops it into the stack's drop bucket. The CSV flows through
#   Lambda -> Kinesis -> Pipe -> Customer Profiles, and the script waits until
#   the profile can be found by the _account key that VerifyCustomer uses.
#
#   Re-running with the same account number UPDATES that profile (for example
#   to change the mobile number or date of birth).
#
#   Console alternative: download data/profile-drop-template.csv, fill in one
#   or more rows, and upload it to the drop bucket (S3 console > bucket >
#   Upload). Any *.csv with the same header is processed. BirthDate must be
#   MM-DD-YYYY (for example 03-12-1984) and PhoneNumber E.164.
#
# USAGE
#   ./profile-drop.sh                   finds the stack by its template description
#   ./profile-drop.sh --stack NAME      use this stack (or set STACK_NAME=NAME)
#
# PREREQUISITE
#   The CloudFormation stack built from otp-verify-caller.yaml is in
#   CREATE_COMPLETE (or UPDATE_COMPLETE). The script reads the stack Outputs
#   DropBucketName and ProfilesDomain. No .env.local file is used.
#
# NOTE: bash / AWS CloudShell. Not for Windows PowerShell.
# =============================================================================
set -uo pipefail
_err()  { printf '\033[31mERROR:\033[0m %s\n' "$*" >&2; }
_ok()   { printf '\033[32mOK\033[0m %s\n' "$*"; }
_info() { printf '\033[36m-\033[0m %s\n' "$*"; }

STACK_NAME="${STACK_NAME:-}"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --stack) STACK_NAME="${2:-}"; shift 2 ;;
    --stack=*) STACK_NAME="${1#--stack=}"; shift ;;
    -h|--help) sed -n '2,29p' "$0"; exit 0 ;;
    *) _err "Unknown argument: $1 (use --stack NAME)"; exit 1 ;;
  esac
done

AWS_REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-$(aws configure get region 2>/dev/null)}}"
if [[ -z "${AWS_REGION}" ]]; then
  _err "No AWS Region. Set AWS_REGION (for example export AWS_REGION=us-west-2)."
  exit 1
fi
export AWS_REGION AWS_DEFAULT_REGION="${AWS_REGION}"

if [[ -z "${STACK_NAME}" ]]; then
  # Stacks whose template Description starts with the sample prefix.
  mapfile -t _stacks < <(aws cloudformation list-stacks \
    --stack-status-filter CREATE_COMPLETE UPDATE_COMPLETE UPDATE_ROLLBACK_COMPLETE \
    --query "StackSummaries[?starts_with(TemplateDescription, 'AI-Agent-Caller-OTP-Verify:')].StackName" \
    --output text 2>/dev/null | tr '\t' '\n' | sed '/^$/d')
  if [[ "${#_stacks[@]}" -eq 0 ]]; then
    _err "No stack in ${AWS_REGION} was built from otp-verify-caller.yaml. Deploy it first, or pass --stack NAME."
    exit 1
  elif [[ "${#_stacks[@]}" -eq 1 ]]; then
    STACK_NAME="${_stacks[0]}"
  else
    echo "Several OTP-Verify stacks found in ${AWS_REGION}:"
    for _i in "${!_stacks[@]}"; do echo "  $((_i + 1))) ${_stacks[$_i]}"; done
    while true; do
      read -r -p "Stack to use (1-${#_stacks[@]}): " _pick </dev/tty
      [[ "${_pick}" =~ ^[0-9]+$ && "${_pick}" -ge 1 && "${_pick}" -le "${#_stacks[@]}" ]] && break
      _err "Enter a number from 1 to ${#_stacks[@]}."
    done
    STACK_NAME="${_stacks[$((_pick - 1))]}"
  fi
fi

_out() {  # _out OutputKey
  aws cloudformation describe-stacks --stack-name "${STACK_NAME}" \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue | [0]" --output text 2>/dev/null
}
PROFILE_DROP_BUCKET="$(_out DropBucketName)"
PROFILES_DOMAIN="$(_out ProfilesDomain)"
if [[ -z "${PROFILE_DROP_BUCKET}" || "${PROFILE_DROP_BUCKET}" == "None" \
   || -z "${PROFILES_DOMAIN}" || "${PROFILES_DOMAIN}" == "None" ]]; then
  _err "Outputs DropBucketName or ProfilesDomain not found on stack ${STACK_NAME} in ${AWS_REGION}. Is the stack complete?"
  exit 1
fi
_info "Region .......... ${AWS_REGION}"
_info "Stack ........... ${STACK_NAME}"
_info "Drop bucket ..... ${PROFILE_DROP_BUCKET}"
_info "Profiles domain . ${PROFILES_DOMAIN}"
echo
ask() {  # ask VAR "prompt" "regex" "why" [default]
  local __n="$1" __p="$2" __r="$3" __w="$4" __d="${5:-}" __v
  while true; do
    if [[ -n "${__d}" ]]; then read -r -p "${__p} [${__d}]: " __v </dev/tty; __v="${__v:-${__d}}"
    else read -r -p "${__p}: " __v </dev/tty; fi
    [[ "${__v}" =~ ${__r} ]] && { printf -v "${__n}" '%s' "${__v}"; return; }
    _err "${__w}"
  done
}
_suggest="$(( 5000000 + RANDOM * 30 % 4999999 ))"
ask FIRST  "First name" '^[A-Za-z][A-Za-z .'"'"'-]{0,39}$' "Letters, spaces, apostrophes or hyphens."
ask LAST   "Last name"  '^[A-Za-z][A-Za-z .'"'"'-]{0,39}$' "Letters, spaces, apostrophes or hyphens."
ask ACCT   "Account (policy) number, 7 digits, Enter for a new one" '^[0-9]{7}$' "Exactly 7 digits." "${_suggest}"
while true; do
  # MM-DD-YYYY: the same format the AI agent prompt tells the agent to send to VerifyCustomer.
  ask DOB "Date of birth (MM-DD-YYYY)" '^[0-9]{2}-[0-9]{2}-[0-9]{4}$' "Use MM-DD-YYYY, e.g. 03-12-1984."
  _iso="${DOB:6:4}-${DOB:0:2}-${DOB:3:2}"
  [[ "$(date -d "${_iso}" +%F 2>/dev/null)" == "${_iso}" ]] && break
  _err "${DOB} is not a real date."
done
ask PHONE  "Mobile number in E.164 that receives the OTP (e.g. +12065550123)" '^\+[1-9][0-9]{7,14}$' \
  "Leading + and country code, digits only, no spaces."
ask POSTAL "Postal code" '^[A-Za-z0-9 -]{3,10}$' "3 to 10 letters or digits." "98101"
# One row. Demo policy data is fixed so the agent has something to share after VERIFIED.
_tmp="$(mktemp --suffix=.csv)"
cat > "${_tmp}" <<CSV
AccountNumber,FirstName,LastName,BirthDate,PhoneNumber,EmailAddress,PostalCode,policy_type,policy_status,claim_number,claim_status,coverage_summary
${ACCT},${FIRST},${LAST},${DOB},${PHONE},you@example.com,${POSTAL},Auto,Active,CLM-${ACCT},Under review,Full coverage with 500 dollar deductible
CSV
_before="$(aws customer-profiles search-profiles --domain-name "${PROFILES_DOMAIN}" \
  --key-name _account --values "${ACCT}" --query 'Items[0].ProfileId' --output text 2>/dev/null)"
aws s3 cp "${_tmp}" "s3://${PROFILE_DROP_BUCKET}/drop/${ACCT}-$(date +%s).csv" >/dev/null \
  || { _err "Upload failed."; rm -f "${_tmp}"; exit 1; }
rm -f "${_tmp}"
_ok "Dropped account ${ACCT}. Waiting for Customer Profiles (usually 10 to 30 s) ..."
_masked="${PHONE:0:2}******${PHONE: -4}"
for i in $(seq 1 18); do
  _row="$(aws customer-profiles search-profiles --domain-name "${PROFILES_DOMAIN}" \
    --key-name _account --values "${ACCT}" \
    --query 'Items[0].[ProfileId,BirthDate,PhoneNumber]' --output text 2>/dev/null)"
  read -r _pid _bd _ph <<< "${_row}"
  if [[ -n "${_pid:-}" && "${_pid}" != "None" && "${_bd:-}" == "${DOB}" && "${_ph:-}" == "${PHONE}" ]]; then
    echo
    if [[ -n "${_before}" && "${_before}" != "None" ]]; then _ok "Profile UPDATED (ProfileId ${_pid})."
    else _ok "Profile CREATED (ProfileId ${_pid})."; fi
    _info "Name ............ ${FIRST} ${LAST}"
    _info "Account number .. ${ACCT}   (say this to the AI agent)"
    _info "Date of birth ... ${DOB}"
    _info "OTP mobile ...... ${_masked}"
    exit 0
  fi
  sleep 5
done
_err "Profile for account ${ACCT} not visible with the new values after 90 s."
_info "Run this script again with the same values. Drop function logs:"
_info "  aws logs tail /aws/lambda/otp-notify-profile-drop-csv --since 10m   (add -<DeploymentSuffix> if the stack uses one)"
exit 1
