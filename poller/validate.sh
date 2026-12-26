#!/usr/bin/env bash
# Offline validation for everything in this directory. Never touches AWS.
#
#   ./validate.sh            # unit tests + dashboard freshness (+ tools found on PATH)
#   ./validate.sh --plan     # also an offline `terraform plan` (fake creds, dead endpoints)
#
# Optional tools, found on PATH or via env: PROMTOOL, AMTOOL, TERRAFORM.
# promtool/amtool ship in the prometheus / alertmanager release tarballs.
set -uo pipefail
cd "$(dirname "$0")"
PY=${PYTHON:-python3}
PROMTOOL=${PROMTOOL:-$(command -v promtool || true)}
AMTOOL=${AMTOOL:-$(command -v amtool || true)}
TERRAFORM=${TERRAFORM:-$(command -v terraform || true)}
fail=0
step() { printf '\n== %s\n' "$*"; }
skip() { printf '   SKIPPED: %s\n' "$*"; }
check() { if "$@"; then echo "   OK"; else echo "   FAILED"; fail=1; fi; }
TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT

step "unit tests"
check "$PY" -m unittest test_spike

step "dashboard JSON matches generator"
check "$PY" grafana/build_dashboard.py --check

step "alert rules: promtool check + unit tests"
if [ -n "$PROMTOOL" ]; then
  check "$PROMTOOL" check rules alerts/rules.yml
  (cd alerts && check "$PROMTOOL" test rules rules_test.yml)
else skip "promtool not found"; fi

step "dashboard PromQL parses (as throwaway recording rules)"
if [ -n "$PROMTOOL" ]; then
  "$PY" - "$TMP/dash_rules.json" <<'EOF'
import json, sys
d = json.load(open("grafana/baymesh-derived-health.json"))
rules = [{"record": f"dashboard:check_{i}", "expr": t["expr"].replace("$edge_type", "all")}
         for i, t in enumerate(t for p in d["panels"] for t in p.get("targets", []))]
json.dump({"groups": [{"name": "dashboard", "rules": rules}]}, open(sys.argv[1], "w"))
print(f"   {len(rules)} panel queries")
EOF
  check "$PROMTOOL" check rules "$TMP/dash_rules.json"
else skip "promtool not found"; fi

step "alertmanager config (rendered with placeholder topic)"
if [ -n "$AMTOOL" ]; then
  "$PY" - alerts/alertmanager.yml.tftpl "$TMP/am.yml" <<'EOF'
import sys
s = open(sys.argv[1]).read()
s = s.replace("${topic_arn}", "arn:aws:sns:us-west-2:123456789012:baymesh-alerts").replace("${region}", "us-west-2")
body = s.split("alertmanager_config: |\n", 1)[1]
open(sys.argv[2], "w").write("\n".join(l[2:] if l.startswith("  ") else l for l in body.splitlines()) + "\n")
EOF
  check "$AMTOOL" check-config "$TMP/am.yml"
else skip "amtool not found"; fi

step "terraform fmt / validate"
if [ -n "$TERRAFORM" ]; then
  check "$TERRAFORM" -chdir=terraform fmt -check -diff
  mkdir -p "$TMP/w" && cp -R poller.py prompb.py snappy_min.py sigv4.py alerts terraform "$TMP/w/"
  # Offline and account-neutral: no real state, variables or S3 backend.
  rm -rf "$TMP/w/terraform/.terraform" "$TMP/w/terraform/build"
  rm -f "$TMP"/w/terraform/{terraform.tfstate*,terraform.tfvars,backend.hcl}
  printf 'terraform {\n  backend "local" {}\n}\n' > "$TMP/w/terraform/backend_override.tf"
  (cd "$TMP/w/terraform" && "$TERRAFORM" init -input=false -no-color >/dev/null \
     && check "$TERRAFORM" validate -no-color)
  if [ "${1:-}" = "--plan" ]; then
    step "terraform plan (OFFLINE: fake example creds, all endpoints -> 127.0.0.1:9)"
    cat > "$TMP/w/terraform/provider_override.tf" <<'EOF'
provider "aws" {
  region                      = var.region
  access_key                  = "AKIAIOSFODNN7EXAMPLE"
  secret_key                  = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
  skip_credentials_validation = true
  skip_requesting_account_id  = true
  skip_metadata_api_check     = true
  skip_region_validation      = true
  max_retries                 = 0
  endpoints {
    sts    = "http://127.0.0.1:9"
    iam    = "http://127.0.0.1:9"
    amp    = "http://127.0.0.1:9"
    lambda = "http://127.0.0.1:9"
    events = "http://127.0.0.1:9"
    sns    = "http://127.0.0.1:9"
    logs   = "http://127.0.0.1:9"
  }
}
EOF
    (cd "$TMP/w/terraform" && check env -u AWS_PROFILE -u AWS_ACCESS_KEY_ID -u AWS_SECRET_ACCESS_KEY \
        -u AWS_SESSION_TOKEN AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null \
        "$TERRAFORM" plan -input=false -no-color -refresh=false -lock=false | grep -E '^  # |^Plan:')
  fi
else skip "terraform not found"; fi

echo
if [ $fail -eq 0 ]; then echo "ALL CHECKS PASSED"; else echo "SOME CHECKS FAILED"; fi
exit $fail
