#!/usr/bin/env bash
# Is `status.observedGeneration` ABSENT on a CR that has never converged?
#
# oasgen-provider PR #1003 (first released in 1.3.0) stamps
# status.observedGeneration on a CONVERGED observe pass. This arm is the
# NEGATIVE control for that, and this repo is the only place that can run it:
# a converging cluster destroys the evidence, because its CRs pass through the
# never-converged state in seconds and then leave it. Our charts install against
# the unroutable https://nova.invalid, so our CRs never converge and never leave.
#
# TWO QUESTIONS, answered by one reading:
#   1. ABSENT, not present-and-zero. If anything wrote a literal 0 (e.g.
#      SetNestedField on an unread generation) a converging cluster would
#      overwrite it within a resync and nobody would see it. Here it would sit.
#   2. Does the convergence gate actually gate. A stamped generation on a CR that
#      never converged means the gate is wrong. Upstream's mutation coverage for
#      that gate exists only on the RESTAction path; the main Observe path has
#      none, so this is the live arm for it.
#
# PRESENCE, NOT VALUE. `kubectl -o jsonpath` cannot be trusted to separate a
# missing key from a literal 0, so every reading here is `-o json` + jq `has()`,
# and every reading is reported as ONE of SIX distinct outcomes:
#
#   ABSENT       the key is not there                          (the prediction)
#   ZERO         present, literal 0                            (finding: stray write)
#   STAMPED:N    present, a positive integer N                 (finding: gate failed)
#   ODD:<json>   present, and neither of the above (null, "3", -1, 1.5)
#   UNREADABLE   no CR / no status / not JSON                  (VOID, never "absent")
#   NOCONTROL    status has no conditions                      (VOID: the probe could
#                not be shown to see a field that IS there, so ABSENT would mean nothing)
#   CONVERGED    Ready=True                                    (VOID: not a never-
#                converged CR, so not a datum for this arm)
#
# EXIT: 0 every CR ABSENT at both readings, control holding
#       1 a FINDING (ZERO, STAMPED or ODD on a never-converged CR) -- reported
#         separately, never as "unexpected value". Outranks VOID: a key that IS
#         present is a positive observation that no voided arm can undo.
#       3 VOID: something was not measured; that is NOT a pass.
#
# Usage: probe-observed-generation.sh <kubeconfig> <context> [namespace]
#        probe-observed-generation.sh --self-test      (offline, no cluster)
# Env:   PROBE_WINDOW seconds between the two readings (default 300; must exceed
#        the controller's resync, 180s at 0.52.0)
export LC_ALL=C
set -uo pipefail

# shellcheck source=hack/lib/self-test-guard.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/self-test-guard.sh" || {
  printf 'could not source lib/self-test-guard.sh, so the self-test has no\n' >&2
  printf 'ordering guard and a not-yet-defined arm would read as empty.\n' >&2
  exit 3
}

say()  { printf '\n\033[1m== %s\033[0m\n' "$*"; }
ok()   { printf '\033[32m  OK: %s\033[0m\n' "$*"; }
bad()  { printf '\033[31m  BAD: %s\033[0m\n' "$*"; }
void() { printf '\n\033[33mVOID: %s\033[0m\n' "$*" >&2; exit 3; }

GROUP=nova.openstack.krateo.io

# The Kinds this arm holds a CR for. A Kind enabled in chart/values.yaml but
# missing here would be SILENTLY skipped -- a narrower result than it appears --
# so the self-test derives the enabled set from values.yaml and compares, and the
# live run compares against the RestDefinitions the cluster actually has.
# EXCLUDED, on purpose: ComputeVolumeAttachment ships `enabled: false`, renders no
# RestDefinition and so generates no CRD; there is nothing to hold a CR against.
kinds() { printf '%s\n' Instance ComputeFlavor ComputeKeypair ComputeServerGroup ComputeAggregate ComputeQuota; }

cr_name() { printf 'og-probe-%s' "$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')"; }

spec_for() {
  local n; n=$(cr_name "$1")
  case "$1" in
    Instance) cat <<EOF
  server:
    name: ${n}
    flavorRef: "b2-7"
    imageRef: "00000000-0000-0000-0000-000000000000"
    networks:
      - uuid: "00000000-0000-0000-0000-000000000000"
EOF
    ;;
    ComputeFlavor) cat <<EOF
  flavor:
    name: ${n}
    ram: 2048
    vcpus: 1
    disk: 20
EOF
    ;;
    ComputeKeypair) printf '  keypair:\n    name: %s\n' "$n" ;;
    ComputeServerGroup) printf '  server_group:\n    name: %s\n    policies:\n      - anti-affinity\n' "$n" ;;
    ComputeAggregate) printf '  aggregate:\n    name: %s\n    availability_zone: nova\n' "$n" ;;
    ComputeQuota) cat <<EOF
  tenant_id: "00000000000000000000000000000000"
  quota_set:
    cores: 20
    instances: 10
EOF
    ;;
    *) return 1 ;;
  esac
}

# manifest <namespace> -> one Configuration + one CR per Kind, all against the
# placeholder token Secret. Real objects, applied for real (never --dry-run: a
# dry-run object has no status and would read as a false ABSENT).
manifest() {
  local ns="$1" k n
  while IFS= read -r k; do
    n=$(cr_name "$k")
    cat <<EOF
---
apiVersion: ${GROUP}/v1alpha1
kind: ${k}Configuration
metadata: { name: ${n}-cfg, namespace: ${ns} }
spec:
  authentication:
    apiKey:
      tokenRef: { name: og-probe-token, namespace: ${ns}, key: token }
      header: X-Auth-Token
---
apiVersion: ${GROUP}/v2-1
kind: ${k}
metadata: { name: ${n}, namespace: ${ns} }
spec:
  configurationRef: { name: ${n}-cfg, namespace: ${ns} }
$(spec_for "$k")
EOF
  done < <(kinds)
}

# classify <json> -> one token. PRESENCE is asked with has(), never the value.
classify() {
  local out
  out=$(jq -r '
    def ready: ([.status.conditions[]? | select(.type=="Ready")][0].status);
    if type != "object" then "UNREADABLE"
    elif (.status|type) != "object" then "UNREADABLE"
    elif ((.status|has("conditions")|not) or ((.status.conditions|type) != "array") or ((.status.conditions|length) == 0)) then "NOCONTROL"
    elif ready == "True" then "CONVERGED"
    elif (.status|has("observedGeneration")|not) then "ABSENT"
    else .status.observedGeneration as $g
      | if ($g|type) == "number" and $g == 0 then "ZERO"
        elif ($g|type) == "number" and $g > 0 and $g == ($g|floor) then "STAMPED:\($g)"
        else "ODD:\($g|tojson)" end
    end' <<<"$1" 2>/dev/null) || out=UNREADABLE
  [ -n "$out" ] || out=UNREADABLE
  printf '%s' "$out"
}

# describe <json> -> the three facts reported per CR, never collapsed.
describe() {
  jq -r '"has(observedGeneration)=\((.status // {}) | has("observedGeneration"))  control has(conditions)=\((.status // {}) | has("conditions"))  Ready=\(([.status.conditions[]? | select(.type=="Ready")][0].status) // "none")  value=\(if ((.status // {}) | has("observedGeneration")) then (.status.observedGeneration|tojson) else "-" end)"' \
    <<<"$1" 2>/dev/null || printf 'unreadable'
}

# annotations <json> -> ONE line read off metadata.annotations, never off a
# condition message. A message that NAMES krateo.io/external-create-pending (the
# recovery instruction) is not the annotation; only has() on the map is.
# Printed separately, so none of these can be confused with another:
#   map=missing  no `annotations` key on metadata
#   map=null     the key is there but null
#   map=empty    {}
#   map=present  at least one key
#   map=odd      not an object
#   marker=true  has("krateo.io/external-create-pending"), whatever its value
#   value=       the marker's value as JSON ("" is present-and-empty, not absent)
#   keys=        EVERY annotation key, so a differently named marker is visible
#   similar=     keys matching create-pending, other than the marker itself
annotations() {
  local out
  out=$(jq -r '
    def m: "krateo.io/external-create-pending";
    if (type != "object") or ((.metadata|type) != "object") then "unreadable"
    else .metadata as $md
      | ($md.annotations) as $a
      | (if ($md|has("annotations")|not) then "missing"
         elif ($a|type) == "null" then "null"
         elif ($a|type) != "object" then "odd"
         elif ($a|length) == 0 then "empty"
         else "present" end) as $state
      | (if $state == "present" then $a else {} end) as $o
      | "annotation marker=\($o|has(m))  map=\($state)  value=\(if ($o|has(m)) then ($o[m]|tojson) else "-" end)  keys=\($o|keys|tojson)  similar=\([$o|keys[]|select(test("create-pending") and . != m)]|tojson)"
    end' <<<"$1" 2>/dev/null) || out=""
  [ -n "$out" ] || out=unreadable
  printf '%s' "$out"
}

# verdict <token>... -> "<rc> <labels>". Findings are separate: a stray 0 is not
# a stamped generation is not an odd value.
verdict() {
  local t zero=0 stamped=0 odd=0 voided=0 clean=0 labels="" rc
  [ "$#" -gt 0 ] || { printf '3 VOID(no-readings)'; return; }
  for t in "$@"; do
    case "$t" in
      ABSENT) clean=$((clean+1)) ;;
      ZERO) zero=$((zero+1)) ;;
      STAMPED:*) stamped=$((stamped+1)) ;;
      ODD:*) odd=$((odd+1)) ;;
      *) voided=$((voided+1)) ;;
    esac
  done
  [ "$zero" -gt 0 ] && labels="$labels LITERAL-ZERO($zero)"
  [ "$stamped" -gt 0 ] && labels="$labels STAMPED-ON-NEVER-CONVERGED($stamped)"
  [ "$odd" -gt 0 ] && labels="$labels ODD-VALUE($odd)"
  if [ $((zero+stamped+odd)) -gt 0 ]; then rc=1
  elif [ "$voided" -gt 0 ]; then rc=3; labels="$labels VOID($voided)"
  else rc=0; labels=" ALL-ABSENT($clean)"; fi
  printf '%s%s' "$rc" "$labels"
}

# expected_kinds_from_values -> the Kinds chart/values.yaml enables, one per line.
expected_kinds_from_values() {
  python3 - "$1" <<'PY'
import sys, yaml
v = yaml.safe_load(open(sys.argv[1]))
for _, rd in sorted(v["restdefinitions"].items()):
    if rd.get("enabled") is True:
        print(rd["resourceKind"])
PY
}

self_test() {
  assert_arms_callable
  local pass=0 fail_n=0
  t() {
    if [ "$2" = "$3" ]; then printf '  %-62s PASS\n' "$1"; pass=$((pass+1))
    else printf '  %-62s FAIL want=%s got=%s\n' "$1" "$2" "$3"; fail_n=$((fail_n+1)); fi
  }
  local C='"conditions":[{"type":"Ready","status":"False"}]'

  # THE FOUR OUTCOMES THE ARM EXISTS TO SEPARATE.
  local a z s u
  a=$(classify "{\"status\":{$C}}")
  z=$(classify "{\"status\":{$C,\"observedGeneration\":0}}")
  s=$(classify "{\"status\":{$C,\"observedGeneration\":7}}")
  u=$(classify '{"metadata":{"name":"x"}}')
  t "key absent -> ABSENT" ABSENT "$a"
  t "key present as literal 0 -> ZERO" ZERO "$z"
  t "key present as 7 -> STAMPED:7" STAMPED:7 "$s"
  t "no status at all -> UNREADABLE" UNREADABLE "$u"
  t "those four are four DIFFERENT outcomes" 4 \
    "$(printf '%s\n' "$a" "$z" "$s" "$u" | sort -u | grep -c . || true)"

  # THE CONTROL: a status with no conditions cannot show the probe sees fields.
  t "status without conditions -> NOCONTROL (even if the key is absent)" NOCONTROL \
    "$(classify '{"status":{"foo":1}}')"
  t "empty conditions list -> NOCONTROL" NOCONTROL \
    "$(classify '{"status":{"conditions":[]}}')"
  t "NOCONTROL is not ABSENT" 1 \
    "$([ "$(classify '{"status":{}}')" != ABSENT ] && echo 1 || echo 0)"
  # Not a never-converged CR: not a datum, and a stamp there is the feature.
  t "Ready=True -> CONVERGED (excluded, not a negative-control datum)" CONVERGED \
    "$(classify '{"status":{"conditions":[{"type":"Ready","status":"True"}],"observedGeneration":3}}')"
  # Present-but-not-a-generation values must not hide as ABSENT or ZERO.
  t "null is present, so ODD:null and not ABSENT" ODD:null \
    "$(classify "{\"status\":{$C,\"observedGeneration\":null}}")"
  t "a string '3' -> ODD" 'ODD:"3"' "$(classify "{\"status\":{$C,\"observedGeneration\":\"3\"}}")"
  t "-1 -> ODD" ODD:-1 "$(classify "{\"status\":{$C,\"observedGeneration\":-1}}")"
  t "1.5 -> ODD" ODD:1.5 "$(classify "{\"status\":{$C,\"observedGeneration\":1.5}}")"
  t "empty input -> UNREADABLE" UNREADABLE "$(classify '')"
  t "non-JSON input -> UNREADABLE" UNREADABLE "$(classify 'Error from server (NotFound)')"
  t "JSON null -> UNREADABLE" UNREADABLE "$(classify 'null')"
  # describe reports presence separately from value.
  t "describe: absent reports has=false value=-" \
    'has(observedGeneration)=false  control has(conditions)=true  Ready=False  value=-' \
    "$(describe "{\"status\":{$C}}")"
  t "describe: a literal 0 reports has=true value=0" \
    'has(observedGeneration)=true  control has(conditions)=true  Ready=False  value=0' \
    "$(describe "{\"status\":{$C,\"observedGeneration\":0}}")"

  # THE ANNOTATION READ. Presence of krateo.io/external-create-pending, read off
  # metadata.annotations with has(). Each state must be told apart from the others.
  local M=krateo.io/external-create-pending
  t "annotation: marker present" \
    'annotation marker=true  map=present  value="2026-01-01T00:00:00Z"  keys=["krateo.io/external-create-pending"]  similar=[]' \
    "$(annotations "{\"metadata\":{\"annotations\":{\"$M\":\"2026-01-01T00:00:00Z\"}}}")"
  t "annotation: marker absent, other annotations present" \
    'annotation marker=false  map=present  value=-  keys=["a/b","c/d"]  similar=[]' \
    "$(annotations '{"metadata":{"annotations":{"a/b":"1","c/d":"2"}}}')"
  t "annotation: annotations key missing entirely" \
    'annotation marker=false  map=missing  value=-  keys=[]  similar=[]' \
    "$(annotations '{"metadata":{"name":"x"}}')"
  t "annotation: annotations is an empty map" \
    'annotation marker=false  map=empty  value=-  keys=[]  similar=[]' \
    "$(annotations '{"metadata":{"annotations":{}}}')"
  t "annotation: annotations is null" \
    'annotation marker=false  map=null  value=-  keys=[]  similar=[]' \
    "$(annotations '{"metadata":{"annotations":null}}')"
  t "annotation: marker present with an EMPTY-STRING value is still present" \
    'annotation marker=true  map=present  value=""  keys=["krateo.io/external-create-pending"]  similar=[]' \
    "$(annotations "{\"metadata\":{\"annotations\":{\"$M\":\"\"}}}")"
  t "annotation: a differently named create-pending key is listed, marker false" \
    'annotation marker=false  map=present  value=-  keys=["krateo.io/create-pending-v2"]  similar=["krateo.io/create-pending-v2"]' \
    "$(annotations '{"metadata":{"annotations":{"krateo.io/create-pending-v2":"x"}}}')"
  t "annotation: marker and a similar key together" \
    'annotation marker=true  map=present  value="x"  keys=["krateo.io/external-create-pending","other.io/create-pending"]  similar=["other.io/create-pending"]' \
    "$(annotations "{\"metadata\":{\"annotations\":{\"$M\":\"x\",\"other.io/create-pending\":\"y\"}}}")"
  # The reason this arm exists: a condition MESSAGE that names the key is not the key.
  t "annotation: a message naming the marker is NOT the marker" \
    'annotation marker=false  map=missing  value=-  keys=[]  similar=[]' \
    "$(annotations "{\"metadata\":{\"name\":\"x\"},\"status\":{\"conditions\":[{\"type\":\"Ready\",\"message\":\"remove the annotation $M to retry\"}]}}")"
  t "annotation: empty input is unreadable, not marker=false" unreadable "$(annotations '')"
  t "annotation: non-JSON is unreadable" unreadable "$(annotations 'Error from server (NotFound)')"
  t "annotation: JSON null is unreadable" unreadable "$(annotations 'null')"
  t "annotation: the classifier is untouched by annotations" ABSENT \
    "$(classify "{\"metadata\":{\"annotations\":{\"$M\":\"x\"}},\"status\":{$C}}")"

  # THE VERDICT must be able to FAIL, and its findings must stay separate.
  t "all ABSENT -> clean" "0 ALL-ABSENT(3)" "$(verdict ABSENT ABSENT ABSENT)"
  t "one ZERO fails, labelled LITERAL-ZERO" "1 LITERAL-ZERO(1)" "$(verdict ABSENT ZERO ABSENT)"
  t "one STAMPED fails, labelled STAMPED-ON-NEVER-CONVERGED" \
    "1 STAMPED-ON-NEVER-CONVERGED(1)" "$(verdict ABSENT STAMPED:4)"
  t "ZERO and STAMPED are reported SEPARATELY" \
    "1 LITERAL-ZERO(1) STAMPED-ON-NEVER-CONVERGED(1)" "$(verdict ZERO STAMPED:2)"
  t "ODD is its own label" "1 ODD-VALUE(1)" "$(verdict ODD:null ABSENT)"
  t "UNREADABLE among ABSENT is VOID, never clean" "3 VOID(1)" "$(verdict ABSENT UNREADABLE)"
  t "NOCONTROL is VOID" "3 VOID(1)" "$(verdict ABSENT NOCONTROL)"
  t "CONVERGED is VOID" "3 VOID(1)" "$(verdict ABSENT CONVERGED)"
  t "a finding outranks a void" "1 LITERAL-ZERO(1)" "$(verdict ZERO UNREADABLE)"
  t "no readings at all is VOID, not clean" "3 VOID(no-readings)" "$(verdict)"

  # THE MANIFEST: every Kind is present with its Configuration, parses, and the
  # Kinds are exactly what the chart enables, so none is silently skipped.
  local m n_docs
  m=$(manifest krateo-system)
  n_docs=$(printf '%s\n' "$m" | python3 -c 'import sys,yaml; print(len([d for d in yaml.safe_load_all(sys.stdin) if d]))' 2>/dev/null || echo BROKEN)
  t "manifest parses as YAML: a Configuration and a CR per Kind" "$(( $(kinds | wc -l | tr -d ' ') * 2 ))" "$n_docs"
  local k
  while IFS= read -r k; do
    t "manifest holds ${k} and ${k}Configuration" "1 1" \
      "$(printf '%s\n' "$m" | grep -cx "kind: ${k}" || true) $(printf '%s\n' "$m" | grep -cx "kind: ${k}Configuration" || true)"
  done < <(kinds)
  local want_kinds got_kinds
  want_kinds=$(expected_kinds_from_values "$(dirname "${BASH_SOURCE[0]}")/../chart/values.yaml" | sort | tr '\n' ' ')
  got_kinds=$(kinds | sort | tr '\n' ' ')
  t "the arm's Kinds are exactly the chart's enabled Kinds" "$want_kinds" "$got_kinds"
  t "that comparison is not two empty strings" 1 "$([ -n "$want_kinds" ] && echo 1 || echo 0)"
  t "ComputeVolumeAttachment (enabled:false) is not in the arm" 0 \
    "$(printf '%s\n' "$m" | grep -c VolumeAttachment || true)"

  printf '\n  %d passed, %d failed\n' "$pass" "$fail_n"
  [ "$fail_n" -eq 0 ] || { printf 'FAIL: the probe logic is wrong; no cluster reading would be readable\n' >&2; exit 1; }
  ok "classifier separates ABSENT / ZERO / STAMPED / UNREADABLE, the control gates, the verdict can fail"
}

[ "${1:-}" = "--self-test" ] && { say "observedGeneration classifier self-test (no cluster)"; self_test; exit 0; }

KUBECONFIG_PATH="${1:?usage: probe-observed-generation.sh <kubeconfig> <context> [namespace] | --self-test}"
CONTEXT="${2:?usage: probe-observed-generation.sh <kubeconfig> <context> [namespace] | --self-test}"
NS="${3:-krateo-system}"
WINDOW="${PROBE_WINDOW:-300}"
K() { kubectl --kubeconfig "$KUBECONFIG_PATH" --context "$CONTEXT" "$@"; }

# shellcheck source=hack/lib/wait.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/wait.sh"
command -v wait_for >/dev/null \
  || void "hack/lib/wait.sh did not define wait_for; every wait below would read as a failure of the thing waited for."
command -v jq >/dev/null || void "jq is not installed; every reading below needs it."
case "$WINDOW" in ''|*[!0-9]*) void "PROBE_WINDOW must be an integer (got '$WINDOW')." ;; esac
[ "$WINDOW" -gt 180 ] || void "PROBE_WINDOW=$WINDOW does not exceed the 180s resync, so the second reading could precede a full observe pass."

say "classifier self-test, before touching the cluster"
self_test

say "preconditions"
K get --raw /readyz > /dev/null 2>&1 || void "cannot reach the API server."
K get crd restdefinitions.ogen.krateo.io > /dev/null 2>&1 \
  || void "restdefinitions.ogen.krateo.io is absent, so oasgen-provider is not installed."

# The Kinds the CLUSTER will serve must equal the Kinds this arm holds a CR for.
have=$(K -n "$NS" get restdefinitions.ogen.krateo.io -o jsonpath='{range .items[*]}{.spec.resource.kind}{"\n"}{end}' 2>/dev/null | sort | tr '\n' ' ')
want=$(kinds | sort | tr '\n' ' ')
[ -n "$have" ] || void "no RestDefinition found in $NS."
[ "$have" = "$want" ] || void "the cluster's RestDefinition Kinds differ from this arm's, so a Kind would be silently skipped or unservable.
    cluster: $have
    arm:     $want"
ok "RestDefinition Kinds on the cluster == the arm's Kinds: $have"

# shellcheck disable=SC2329  # invoked indirectly, as wait_for's "$@"
_crd_kind() { K get crd -o json 2>/dev/null | jq -e --arg k "$1" --arg g "$GROUP" '.items[] | select(.spec.group==$g and .spec.names.kind==$k)' >/dev/null; }
while IFS= read -r k; do
  wait_for "generated CRD for $k" 60 5 _crd_kind "$k" || void "CRD for $k never appeared."
  wait_for "generated CRD for ${k}Configuration" 60 5 _crd_kind "${k}Configuration" || void "CRD for ${k}Configuration never appeared."
done < <(kinds)
ok "every Kind and Configuration CRD is served"

say "creating REAL objects (no --dry-run) against the unroutable endpoint"
K -n "$NS" create secret generic og-probe-token --from-literal=token=placeholder --dry-run=client -o yaml \
  | K apply -f - >/dev/null || void "could not create the placeholder token Secret."
mf=$(mktemp)
manifest "$NS" > "$mf"
if ! K apply -f "$mf" > /tmp/probe-og-apply.log 2>&1; then
  sed 's/^/    /' /tmp/probe-og-apply.log >&2
  void "the probe's own objects did not apply; nothing was measured."
fi
ok "applied; exit status read"

# shellcheck disable=SC2329  # invoked indirectly, as wait_for's "$@"
_has_conds() { [ "$(K -n "$NS" get "$1" "$2" -o json 2>/dev/null | jq '(.status.conditions // []) | length')" -gt 0 ]; }
while IFS= read -r k; do
  n=$(cr_name "$k")
  wait_for "$k/$n to be reconciling (carry a condition)" 60 5 _has_conds "${k,,}.${GROUP}" "$n" \
    || void "$k/$n never carried a condition, so no observe pass is evidenced for it."
done < <(kinds)
ok "every CR is carrying conditions"

declare -A UID0 J0
say "reading 1 (t0), then waiting ${WINDOW}s -- past one full resync"
while IFS= read -r k; do
  n=$(cr_name "$k")
  J0[$k]=$(K -n "$NS" get "${k,,}.${GROUP}" "$n" -o json 2>/dev/null || true)
  UID0[$k]=$(jq -r '.metadata.uid // "none"' <<<"${J0[$k]}" 2>/dev/null || echo none)
done < <(kinds)
sleep "$WINDOW"

say "reading 2 (t1)"
tokens=()
printf '  %-20s %-12s %-12s %s\n' KIND "t0" "t1" "t1 detail"
while IFS= read -r k; do
  n=$(cr_name "$k")
  j1=$(K -n "$NS" get "${k,,}.${GROUP}" "$n" -o json 2>/dev/null || true)
  u1=$(jq -r '.metadata.uid // "none"' <<<"$j1" 2>/dev/null || echo none)
  t0=$(classify "${J0[$k]}"); t1=$(classify "$j1")
  [ "${UID0[$k]}" = "$u1" ] && [ "$u1" != none ] || { t1=UNREADABLE; t0=UNREADABLE; echo "  (uid changed or unreadable for $k: the CR was re-created or lost)" >&2; }
  tokens+=("$t0" "$t1")
  printf '  %-20s %-12s %-12s %s\n' "$k/$n" "$t0" "$t1" "$(describe "$j1")"
done < <(kinds)

say "annotations at t1, read off metadata.annotations (not off any condition message)"
while IFS= read -r k; do
  n=$(cr_name "$k")
  printf '  %-34s %s\n' "$k/$n" "$(annotations "$(K -n "$NS" get "${k,,}.${GROUP}" "$n" -o json 2>/dev/null || true)")"
done < <(kinds)

say "full spec and status at t1, as read"
while IFS= read -r k; do
  n=$(cr_name "$k")
  printf -- '--- %s/%s\n' "$k" "$n"
  K -n "$NS" get "${k,,}.${GROUP}" "$n" -o json 2>/dev/null | jq '{metadata: {name: .metadata.name, uid: .metadata.uid, generation: .metadata.generation}, spec, status}' || echo unreadable
done < <(kinds)

say "VERDICT"
v=$(verdict "${tokens[@]}")
rc=${v%% *}; labels=${v#* }
printf '  readings: %s\n  verdict:  %s\n' "${tokens[*]}" "$v"
case "$rc" in
  0) ok "ABSENT on all $(kinds | wc -l | tr -d ' ') Kinds at both readings, control (has(conditions)) holding on every CR: the gate held and nothing wrote a literal 0." ;;
  1) bad "FINDING: $labels on a CR that NEVER converged (Ready!=True). A stamped generation falsifies the convergence gate on the main Observe path; a literal 0 is a stray write. These are different defects -- read the table above for which Kind." ;;
  *) printf '\033[33mVOID: %s -- nothing concluded, and this is NOT a pass.\033[0m\n' "$labels" >&2 ;;
esac
exit "$rc"
