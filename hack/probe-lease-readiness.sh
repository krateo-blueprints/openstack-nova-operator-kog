#!/usr/bin/env bash
# Does a generated controller report NotReady when its Lease is unreachable?
#
# THIS ARM EXISTS BECAUSE NOTHING ANYWHERE COVERS IT, and the request came from
# the oasgen-provider session with the reason stated plainly: their readiness
# listener (#815) has four Ready-side arms measured on a real fleet and NO
# NEGATIVE CONTROL. A replica waiting for a peer's Lease is READY -- only a Lease
# that cannot be read or written is NotReady -- and FOUR of their documentation
# surfaces asserted the inverse, including values.schema.json, which is what an
# operator reads. The code was always right. The behaviour is correct from
# oasgen 0.85.0; the shipped wording stays inverted until 0.86.0.
#
# So the arm asserts THE CODE'S behaviour, never the schema text at the tag
# under test, and it is built so that it can fail.
#
# TWO INDEPENDENT READINGS, deliberately not one job:
#
#   READING 1  the readiness question, on a MINIMAL planted RestDefinition.
#              Nothing about this chart's auth can break it.
#   READING 2  this chart installed at the same provider version -- do its
#              generated controllers come up, and did the provider record an
#              apiKey secret grant? That is the apiKey-RBAC safe-set reading
#              (docs/configuration.md), and it is reported SEPARATELY so that a
#              chart failure cannot destroy reading 1.
#
# TWO CHANNELS, because they move on timescales two orders of magnitude apart --
# measured from the provider's own chart and runtime by the oasgen session:
#
#   /readyz          503 within ~2s of the Lease becoming unreachable, because
#                    the ownership loop retries every RetryPeriod (2s at
#                    v1.28.1) and `set()` assigns lastErr UNCONDITIONALLY.
#   pod Ready        False only after periodSeconds x failureThreshold, which is
#                    10 x 30 = 300s in the shipped chart.
#
# A ONE-MINUTE SAMPLE OF POD-READY WOULD THEREFORE RECORD A FALSE NEGATIVE on a
# probe that is working perfectly. So the window is DERIVED FROM THE DEPLOYED
# SPEC rather than hardcoded: those two numbers live in a chart that moves
# independently of the code, and a probe that hardcodes someone else's constant
# measures the past.
#
# Exit codes: 0 reading 1 confirmed, 1 a real finding, 3 VOID (nothing measured).
set -uo pipefail

# shellcheck source=hack/lib/self-test-guard.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/self-test-guard.sh" || {
  printf 'could not source lib/self-test-guard.sh, so the self-test has no\n' >&2
  printf 'ordering guard and a not-yet-defined arm would read as empty.\n' >&2
  exit 3
}
# LC_ALL=C: this script does arithmetic on command output (the derived window,
# status codes, grep counts) and uses bracket ranges, both of which are
# locale-sensitive.
export LC_ALL=C

say()  { printf '\n\033[1m== %s\033[0m\n' "$*"; }
ok()   { printf '\033[32m  OK: %s\033[0m\n' "$*"; }
bad()  { printf '\033[31m  BAD: %s\033[0m\n' "$*"; }
fail() { printf '\n\033[31mFAIL: %s\033[0m\n' "$*" >&2; exit 1; }
void() { printf '\n\033[33mVOID: %s\033[0m\n' "$*" >&2; exit 3; }

# ---------------------------------------------------------------------------
# PURE FUNCTIONS. Every one of these decides a verdict, so each is tested below
# in BOTH directions -- a parser that cannot say "no" cannot say "yes" either.
# ---------------------------------------------------------------------------

# derived_window <periodSeconds> <failureThreshold> -- seconds before the kubelet
# flips Ready to False, plus slack. Empty inputs mean the field was absent from
# the deployed spec, and Kubernetes' own defaults then apply (10 and 3): that is
# a different number, and saying which was used is the difference between a
# derived window and a guess.
derived_window() {
  local p="${1:-}" f="${2:-}"
  [ -n "$p" ] || p=10
  [ -n "$f" ] || f=3
  printf '%d' $(( p * f ))
}

# leases_resource_name <role json> <index> -- the FIRST resourceName the rule is
# scoped to, or empty if it is unscoped. At most one line, ever.
#
# THIS EXISTS BECAUSE THE PROBE VOIDED WITHOUT IT, run 44919186010. The grant is
#
#     resources: ["leases"]
#     resourceNames: [{resource}-{apiGroup}-{apiVersion}]
#     verbs: ["get", "update"]
#
# and `kubectl auth can-i get leases.coordination.k8s.io` with NO NAME asks "can
# you get ANY lease?" -- to which a resourceNames-scoped grant correctly answers
# **no**. So the baseline check reported "the subject cannot get Leases even
# before the strip", the precondition refused, and the run VOIDed with nothing
# measured.
#
# The scope was in the provider's asset and in my own notes, and I wrote a
# nameless can-i anyway. The name is now READ FROM THE ROLE rather than
# reconstructed from {resource}-{apiGroup}-{apiVersion}, because deriving it
# would be guessing at a template this probe can simply look up.
leases_resource_name() {
  # SINGULAR, AND IT PRINTS AT MOST ONE LINE. The first version printed every
  # resourceName and the caller did `| head -1`, which the reviewer caught:
  # under `set -o pipefail`, if a rule ever lists MORE than one name, head exits
  # after the first, the python producer takes SIGPIPE on its next write, and the
  # pipeline status goes non-zero. Whether that kills the step or merely leaves a
  # value set depends on timing and buffering -- the same shape measured failing
  # 20 of 20 times with GNU tar on 2026-11-19.
  #
  # Today every rule has exactly one name, so the race never fires and a test
  # that cannot feed a SECOND name would never see it. The selection now lives
  # HERE, in the pure function, where an arm asserts both that two names yield
  # the first and that the output is exactly one line.
  printf '%s' "$1" | python3 -c '
import json, sys
try:
    role = json.load(sys.stdin)
except Exception:
    sys.exit(0)
try:
    idx = int(sys.argv[1])
except Exception:
    sys.exit(0)
rules = role.get("rules") or []
if 0 <= idx < len(rules):
    names = rules[idx].get("resourceNames") or []
    if names:
        print(names[0])
' "$2" 2>/dev/null
}

# leases_rule_index <role json> -- the index of the rule granting READ/WRITE on
# coordination.k8s.io/leases, or empty.
#
# IT MUST BE THE get/update RULE, NOT MERELY THE FIRST LEASES RULE, and that
# distinction was a real bug here. The provider's generated Role carries TWO
# leases rules, verified in its own asset at 0.84.0:
#
#   verbs: ["create"]                                        <- no resourceNames
#   verbs: ["get","update"]  resourceNames: [<this kind>]    <- scoped
#
# The split is deliberate: `resourceNames` cannot scope a `create`, so a create
# rule carrying one grants nothing and the controller blocks forever with every
# health signal green. For THIS arm the consequence is sharper -- stripping the
# `create` rule leaves an EXISTING Lease readable and renewable, so a controller
# that already holds one keeps working and the arm VOIDs on the can-i check.
# Correct, but a wasted dispatch. The get/update rule is the surgical target.
leases_rule_index() {
  printf '%s' "$1" | python3 -c '
import json, sys
try:
    role = json.load(sys.stdin)
except Exception:
    sys.exit(0)
for i, r in enumerate(role.get("rules") or []):
    groups = r.get("apiGroups") or []
    res = r.get("resources") or []
    verbs = [v.lower() for v in (r.get("verbs") or [])]
    if "coordination.k8s.io" not in groups:
        continue
    if not ("leases" in res or "*" in res):
        continue
    # read or write, never create-only: create alone cannot read a Lease.
    if "get" in verbs or "update" in verbs or "*" in verbs:
        print(i)
        break
' 2>/dev/null
}

# cani_verdict <kubectl auth can-i output> -- yes | no | unreadable.
# `can-i` prints "yes"/"no" on stdout and exits 0/1, and an RBAC lookup that
# ERRORS also prints nothing: three outcomes, not two.
cani_verdict() {
  case "$(printf '%s' "${1:-}" | tr -d '[:space:]')" in
    yes) printf 'yes' ;;
    no)  printf 'no' ;;
    *)   printf 'unreadable' ;;
  esac
}

# readyz_class <http status> -- ready | notready | unreachable.
readyz_class() {
  case "${1:-}" in
    200)          printf 'ready' ;;
    500|503)      printf 'notready' ;;
    ""|000)       printf 'unreachable' ;;
    *)            printf 'unreachable' ;;
  esac
}

# rule_at <role json> <index> -- the single rule at that index, as compact JSON,
# or empty. The restore needs the RULE, not the whole Role: see restore().
rule_at() {
  printf '%s' "$1" | python3 -c '
import json, sys
try:
    role = json.load(sys.stdin)
    idx = int(sys.argv[1])
except Exception:
    sys.exit(0)
rules = role.get("rules") or []
if 0 <= idx < len(rules):
    print(json.dumps(rules[idx], separators=(",", ":"), sort_keys=True))
' "$2" 2>/dev/null
}

# restore_classify <restore write rc> <can-i after> <readyz after> -- the FOUR outcomes
# of a restore, which the first version collapsed into one exit code.
#
# Run 44926705596 exited 1, and the workflow renders 1 as "A REAL FINDING" -- a
# claim about the PROVIDER's listener. But both channels had already CONFIRMED
# their listener works; what failed was my own teardown. Setup and subject
# failing the same way is the rule this repo keeps relearning, and here it was
# sitting in the verdict code itself.
#
# Three different causes produced that single exit:
#   (a) the restoring WRITE failed, and its error went to /dev/null
#   (b) the apply worked, but can-i was read ONCE and immediately -- an RBAC
#       decision takes a moment to propagate, so "no" may be a race of my making
#   (c) the grant really is back and /readyz is STILL 503 -- a sticky lastErr
#       latch, which would be a genuine provider defect
# (a) and (b) are mine. Only (c) is theirs. They must not share an exit code.
restore_classify() {
  case "$1" in
    0) ;;
    *) printf 'write-failed\n'; return ;;
  esac
  if [ "$2" != yes ]; then printf 'grant-not-back\n'; return; fi
  case "$3" in
    ready)    printf 'recovered\n' ;;
    notready) printf 'latched\n' ;;
    *)        printf 'unreadable\n' ;;
  esac
}

self_test() {
  assert_arms_callable
  local pass=0 fail_n=0
  t() {
    if [ "$2" = "$3" ]; then printf '  %-62s PASS\n' "$1"; pass=$((pass+1))
    else printf '  %-62s FAIL want=%s got=%s\n' "$1" "$2" "$3"; fail_n=$((fail_n+1)); fi
  }
  for fn in derived_window leases_rule_index cani_verdict readyz_class; do
    command -v "$fn" > /dev/null 2>&1 \
      || fail "$fn is not defined, so every arm below would compare empty strings
    and pass. That is the vacuous-arm failure this repo has shipped before."
  done

  # THE WINDOW. The shipped chart's 10 x 30 must give 300, and the Kubernetes
  # defaults must give 30 -- a tenfold difference, which is exactly why this is
  # derived and not typed.
  t "the shipped chart's probe gives a 300s window" 300 "$(derived_window 10 30)"
  t "absent fields fall back to k8s defaults, NOT to 300" 30 "$(derived_window '' '')"
  t "a partial spec uses the default for the missing half" 50 "$(derived_window 10 5)"

  # THE LEASES RULE FINDER, both directions.
  local with_leases without_leases second_rule star_role
  with_leases='{"rules":[{"apiGroups":["coordination.k8s.io"],"resources":["leases"],"verbs":["get"]}]}'
  without_leases='{"rules":[{"apiGroups":[""],"resources":["secrets"],"verbs":["get"]}]}'
  second_rule='{"rules":[{"apiGroups":[""],"resources":["secrets"],"verbs":["get"]},{"apiGroups":["coordination.k8s.io"],"resources":["leases"],"verbs":["*"]}]}'
  star_role='{"rules":[{"apiGroups":["coordination.k8s.io"],"resources":["*"],"verbs":["*"]}]}'
  t "a leases rule is found at index 0" 0 "$(leases_rule_index "$with_leases")"
  t "a Role without leases yields NO index" "" "$(leases_rule_index "$without_leases")"
  t "a leases rule at index 1 is found as 1" 1 "$(leases_rule_index "$second_rule")"
  t "a wildcard resources rule counts as granting leases" 0 "$(leases_rule_index "$star_role")"
  t "malformed JSON yields no index rather than crashing" "" "$(leases_rule_index 'not json')"

  # THE RESOURCE-NAME READER, both directions. Without a name the can-i asks
  # "can you get ANY lease?", which a scoped grant answers "no" to -- that is
  # exactly how run 44919186010 VOIDed with the grant present.
  local scoped unscoped
  scoped='{"rules":[{"apiGroups":["coordination.k8s.io"],"resources":["leases"],"resourceNames":["things-x-v1"],"verbs":["get","update"]}]}'
  unscoped='{"rules":[{"apiGroups":["coordination.k8s.io"],"resources":["leases"],"verbs":["get"]}]}'
  local two
  two='{"rules":[{"apiGroups":["coordination.k8s.io"],"resources":["leases"],"resourceNames":["first-name","second-name"],"verbs":["get","update"]}]}'
  # rule_at -- the restore needs the RULE it removed, and a probe that cannot
  # capture it must say so rather than put back nothing and call it restored.
  local onerule tworule
  onerule='{"rules":[{"apiGroups":["coordination.k8s.io"],"resources":["leases"],"verbs":["get","update"]}]}'
  tworule='{"rules":[{"apiGroups":[""],"resources":["configmaps"],"verbs":["get"]},{"apiGroups":["coordination.k8s.io"],"resourceNames":["x"],"resources":["leases"],"verbs":["get","update"]}]}'
  t "rule_at returns the rule as compact JSON" \
    '{"apiGroups":["coordination.k8s.io"],"resources":["leases"],"verbs":["get","update"]}' \
    "$(rule_at "$onerule" 0)"
  t "rule_at picks the RIGHT index, not the first" \
    '{"apiGroups":["coordination.k8s.io"],"resourceNames":["x"],"resources":["leases"],"verbs":["get","update"]}' \
    "$(rule_at "$tworule" 1)"
  t "rule_at at index 0 of a two-rule role is the OTHER one" \
    '{"apiGroups":[""],"resources":["configmaps"],"verbs":["get"]}' "$(rule_at "$tworule" 0)"
  t "rule_at out of range yields nothing" "" "$(rule_at "$onerule" 5)"
  t "rule_at on malformed JSON yields nothing" "" "$(rule_at 'not json' 0)"
  t "rule_at output is ONE line, so it can go inside a patch" 1 \
    "$(rule_at "$tworule" 1 | grep -c . || true)"
  # the two indices must not agree, or "picks the right index" proves nothing
  t "the two indices yield DIFFERENT rules" "differ" \
    "$([ "$(rule_at "$tworule" 0)" != "$(rule_at "$tworule" 1)" ] && echo differ || echo SAME)"

  # THE RESTORE CLASSIFIER -- four outcomes with two different OWNERS. Run
  # 44926705596 collapsed all of them into exit 1, which the workflow renders as
  # a finding about the provider.
  t "a failed restoring write is MINE, not a finding" "write-failed" "$(restore_classify 1 yes ready)"
  t "a failed write outranks everything after it" "write-failed" "$(restore_classify 1 no notready)"
  t "the grant never coming back is MINE" "grant-not-back" "$(restore_classify 0 no ready)"
  t "grant back AND /readyz ready is a clean restore" "recovered" "$(restore_classify 0 yes ready)"
  t "grant back BUT /readyz still 503 is THEIRS -- a sticky latch" "latched" "$(restore_classify 0 yes notready)"
  t "an unreadable /readyz is not a verdict" "unreadable" "$(restore_classify 0 yes garbage)"
  # and the discriminator: the two residue outcomes must NOT equal the latch,
  # because that equality is exactly the bug being fixed.
  t "residue and the latch are DIFFERENT tokens" "differ" \
    "$([ "$(restore_classify 0 no ready)" != "$(restore_classify 0 yes notready)" ] && echo differ || echo SAME)"
  t "a scoped rule yields its resourceName" "things-x-v1" "$(leases_resource_name "$scoped" 0)"
  t "an UNSCOPED rule yields nothing" "" "$(leases_resource_name "$unscoped" 0)"
  t "an out-of-range index yields nothing" "" "$(leases_resource_name "$scoped" 7)"
  t "malformed JSON yields nothing rather than crashing" "" "$(leases_resource_name 'not json' 0)"
  # THE TWO-NAME CASE, which the reviewer asked for and which the previous
  # version could not express: with `| head -1` at the CALL SITE, a second name
  # raced; with the selection in here, two names yield the FIRST and nothing else.
  t "TWO names yield the FIRST" "first-name" "$(leases_resource_name "$two" 0)"
  t "TWO names yield exactly ONE line" 1 "$(leases_resource_name "$two" 0 | grep -c . || true)"
  t "a single name also yields exactly one line" 1 \
    "$(leases_resource_name "$scoped" 0 | grep -c . || true)"
  t "no pipe is needed at the call site: no head/sed in the assignment" 0 \
    "$(grep -c 'leases_resource_name[^(]*| *head' "${BASH_SOURCE[0]}" || true)"

  # THE REAL CLUSTER SHAPE: the generated Role carries BOTH leases rules, create
  # first. Picking the first match returns the create rule, whose removal leaves
  # an existing Lease readable -- so this arm must prove the function skips it.
  local real_role create_only
  real_role='{"rules":[{"apiGroups":["coordination.k8s.io"],"resources":["leases"],"verbs":["create"]},{"apiGroups":["coordination.k8s.io"],"resources":["leases"],"resourceNames":["things-x-v1"],"verbs":["get","update"]}]}'
  create_only='{"rules":[{"apiGroups":["coordination.k8s.io"],"resources":["leases"],"verbs":["create"]}]}'
  t "with BOTH rules it picks get/update (index 1), not create (0)" 1 \
    "$(leases_rule_index "$real_role")"
  t "a create-ONLY role yields no index: removing it reads nothing" "" \
    "$(leases_rule_index "$create_only")"

  # CAN-I, three outcomes. The third is the one that matters: an RBAC lookup
  # that errors must not read as "no", or a failed mutation check would look
  # like a successful strip.
  t "can-i yes reads as yes" yes "$(cani_verdict 'yes')"
  t "can-i no reads as no" no "$(cani_verdict 'no')"
  t "can-i with trailing newline still reads" no "$(cani_verdict 'no
')"
  t "empty can-i output is UNREADABLE, not no" unreadable "$(cani_verdict '')"
  t "an error string is UNREADABLE, not no" unreadable "$(cani_verdict 'Error from server (Forbidden)')"

  # READYZ, three outcomes. An unreachable endpoint must never read as NotReady:
  # that is the difference between "the listener says not ready" and "there is
  # no listener", which is the whole reason this arm has a precondition.
  t "200 is ready" ready "$(readyz_class 200)"
  t "503 is notready" notready "$(readyz_class 503)"
  t "500 is notready" notready "$(readyz_class 500)"
  t "an empty status is UNREACHABLE, not notready" unreachable "$(readyz_class '')"
  t "000 is UNREACHABLE, not notready" unreachable "$(readyz_class 000)"
  t "404 is UNREACHABLE, not notready" unreachable "$(readyz_class 404)"


  # THE REAL ENTRY POINT, through the argument shape the workflow passes (<kubeconfig> <context>). Both hooks
  # fire before any cluster work. A crash must exit 3 (VOID), never 1; a genuine verdict exit 1 must survive.
  local self="${BASH_SOURCE[0]}" crash_rc finding_rc
  PROBE_SELFTEST_CRASH=1 bash "$self" /nonexistent ctx >/dev/null 2>&1; crash_rc=$?
  t "entry point: an unbound-variable crash exits 3 (VOID), never 1" 3 "$crash_rc"
  PROBE_SELFTEST_FINDING=1 bash "$self" /nonexistent ctx >/dev/null 2>&1; finding_rc=$?
  t "entry point: a genuine verdict exit 1 is kept as 1 (the guard does not swallow findings)" 1 "$finding_rc"
  t "entry point: the crash message says nothing was measured" 1 \
    "$(PROBE_SELFTEST_CRASH=1 bash "$self" /nonexistent ctx 2>&1 | grep -c 'INSTRUMENT CRASHED.*NOTHING was measured' || true)"

  printf '\n  %d passed, %d failed\n' "$pass" "$fail_n"
  [ "$fail_n" -eq 0 ] || fail "a verdict function is wrong, so no cluster reading would be readable"
  ok "the window derivation and all three verdict parsers discriminate in both directions"
}

[ "${1:-}" = "--self-test" ] && { say "verdict functions (no cluster)"; self_test; exit 0; }

KUBECONFIG_PATH="${1:?usage: probe-lease-readiness.sh <kubeconfig> <context> [namespace] | --self-test}"
CONTEXT="${2:?usage: probe-lease-readiness.sh <kubeconfig> <context> [namespace] | --self-test}"
NS="${3:-krateo-system}"
# A CRASH IS A VOID, NEVER A FINDING. The workflow maps exit 1 to "A REAL FINDING", and an unbound variable
# (`set -u`), a `${1:?}` or a `fail` before any verdict also exit 1. The only legitimate exit 1 is the
# verdict's own, which sets VERDICT_REACHED first; an exit 1 without it is an instrument failure and is
# rewritten to 3 (VOID). Enforced for every arm by hack/check-arm-crash-safety.py.
VERDICT_REACHED=""
# shellcheck disable=SC2329  # invoked indirectly by the `trap crash_guard EXIT` line directly below; shellcheck cannot follow a trap handler
crash_guard() {
  local rc=$?
  if [ -n "${EXIT_CLEANUP:-}" ]; then "$EXIT_CLEANUP"; fi
  if [ "$rc" -eq 1 ] && [ -z "$VERDICT_REACHED" ]; then
    printf '\n\033[33mVOID: the INSTRUMENT CRASHED (exit 1 before any verdict was reached). NOTHING was measured. This is not a finding and not a pass.\033[0m\n' >&2
    exit 3
  fi
}
trap crash_guard EXIT
# Test-only hooks, evaluated before anything else runs, so the self-test can drive the REAL entry point.
[ -z "${PROBE_SELFTEST_CRASH:-}" ] || : "${UNSET_ON_PURPOSE}"
[ -z "${PROBE_SELFTEST_FINDING:-}" ] || { VERDICT_REACHED=1; exit 1; }
K() { kubectl --kubeconfig "$KUBECONFIG_PATH" --context "$CONTEXT" "$@"; }

# shellcheck source=hack/lib/wait.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/wait.sh"
command -v wait_for > /dev/null \
  || fail "hack/lib/wait.sh was sourced but defined nothing; every retry below
    would read as a failure of the thing being measured."

say "verdict functions, before touching the cluster"
self_test

say "preconditions -- each says what its failure means"
K get --raw /readyz > /dev/null 2>&1 \
  || void "cannot reach the API server (kubeconfig=$KUBECONFIG_PATH context=$CONTEXT)."
K get crd restdefinitions.ogen.krateo.io > /dev/null 2>&1 \
  || void "restdefinitions.ogen.krateo.io is absent, so oasgen-provider is not installed."
ok "API reachable, oasgen-provider present"

# TWO DIFFERENT apiGroups, NOT two kinds in one group. The provider names the
# generated Role `{resource}-{apiGroup}-{apiVersion}`, so two RestDefinitions
# sharing all three share one Role -- and stripping it would disable the control
# along with the subject. Distinct kinds alone would probably differ in
# `{resource}`, which is luck rather than design; distinct groups cannot collide.
SUBJ_GROUP=leasesubject.krateo.io
CTRL_GROUP=leasecontrol.krateo.io
SUBJ=lease-subject
CTRL=lease-control
PROBE_UA=probe-lease-control

# fragment -- the smallest OAS that makes oasgen generate a controller. Minimal
# ON PURPOSE: reading 1 must not be able to fail because of anything specific to
# this chart's documents, so nothing here resembles them.
fragment() {
  cat <<'OAS'
openapi: 3.0.3
info:
  title: lease readiness probe
  version: "1"
servers:
  - url: http://unused.invalid/v1
paths:
  /things:
    post:
      operationId: createThing
      requestBody:
        required: true
        content:
          application/json:
            schema:
              $ref: '#/components/schemas/ThingCreate'
      responses:
        '200':
          description: made
          content:
            application/json:
              schema:
                $ref: '#/components/schemas/ThingEnvelope'
  /things/{id}:
    get:
      operationId: getThing
      parameters:
        - name: id
          in: path
          required: true
          schema:
            type: string
      responses:
        '200':
          description: it
          content:
            application/json:
              schema:
                $ref: '#/components/schemas/ThingEnvelope'
    delete:
      operationId: deleteThing
      parameters:
        - name: id
          in: path
          required: true
          schema:
            type: string
      responses:
        '204':
          description: gone
components:
  securitySchemes:
    apiKey:
      type: apiKey
      in: header
      name: X-Auth-Token
  schemas:
    ThingSpec:
      type: object
      properties:
        name:
          type: string
    ThingCreate:
      type: object
      properties:
        thing:
          $ref: '#/components/schemas/ThingSpec'
    ThingSummary:
      type: object
      properties:
        id:
          type: string
    ThingEnvelope:
      type: object
      properties:
        thing:
          $ref: '#/components/schemas/ThingSummary'
OAS
}

# plant <rd-name> <Kind> <apiGroup>
plant() {
  local f; f=$(mktemp)
  fragment > "$f"
  K -n "$NS" create configmap "$1-oas" --from-file=oas.yaml="$f" \
    --dry-run=client -o yaml | K apply -f - > /dev/null \
    || void "could not create the ConfigMap for $1."
  rm -f "$f"
  K apply -f - > /dev/null <<EOF || void "could not apply RestDefinition $1."
apiVersion: ogen.krateo.io/v1alpha1
kind: RestDefinition
metadata: { name: $1, namespace: ${NS} }
spec:
  oasPath: configmap://${NS}/$1-oas/oas.yaml
  resourceGroup: $3
  resource:
    kind: $2
    identifiers:
      - thing.id
    verbsDescription:
      - action: create
        method: POST
        path: /things
      - action: get
        method: GET
        path: /things/{id}
        requestFieldMapping:
          - inPath: id
            inCustomResource: status.thing.id
      - action: delete
        method: DELETE
        path: /things/{id}
        requestFieldMapping:
          - inPath: id
            inCustomResource: status.thing.id
EOF
}

# deploy_for <rd-name> -- the generated controller Deployment, found BY NAME.
# There is no rest-dynamic-controller label on these Deployments; a label
# selector that matches nothing prints silence, and silence here is
# indistinguishable from "the controller is not there".
deploy_for() {
  K -n "$NS" get deployments.apps -o name 2>/dev/null | grep -m1 "$1" || true
}

say "planting two minimal RestDefinitions: one SUBJECT, one CONTROL"
plant "$SUBJ" LeaseProbeSubject "$SUBJ_GROUP"
plant "$CTRL" LeaseProbeControl "$CTRL_GROUP"
# shellcheck disable=SC2329  # invoked indirectly, as wait_for's "$@"
_both_deploys() { [ -n "$(deploy_for "$SUBJ")" ] && [ -n "$(deploy_for "$CTRL")" ]; }
wait_for "both generated controller Deployments to appear" 40 6 _both_deploys \
  || void "after 240s there is no Deployment for one or both planted definitions.
    subject='$(deploy_for "$SUBJ")' control='$(deploy_for "$CTRL")'.
    Without two controllers there is no control, and an arm that cannot be
    contradicted is not worth running."
SUBJ_DEP=$(deploy_for "$SUBJ"); CTRL_DEP=$(deploy_for "$CTRL")
ok "subject=${SUBJ_DEP} control=${CTRL_DEP}"

say "PRECONDITION -- is the readiness listener wired at this provider version?"
# This must fail DIFFERENTLY from the subject. If the listener is absent,
# /readyz returns nothing, and "no 503" would otherwise be reported as "readiness
# did not fire" -- a finding against a feature that is simply not present.
# Measured: oasgen 0.84.0 ships NO rdc readinessProbe at all (the key does not
# exist in values.yaml); 0.85.0 is the first version that wires it.
PROBE_JSON=$(K -n "$NS" get "$SUBJ_DEP" -o json 2>/dev/null | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
except Exception:
    sys.exit(0)
c = (d["spec"]["template"]["spec"]["containers"] or [{}])[0]
rp = c.get("readinessProbe") or {}
hg = rp.get("httpGet") or {}
print(json.dumps({"path": hg.get("path", ""), "port": hg.get("port", ""),
                  "period": rp.get("periodSeconds", ""),
                  "threshold": rp.get("failureThreshold", ""),
                  "has": bool(rp)}))
' 2>/dev/null)
[ -n "${PROBE_JSON:-}" ] || void "could not read the subject Deployment's spec at all."
RZ_PATH=$(printf '%s' "$PROBE_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["path"])')
RZ_PORT=$(printf '%s' "$PROBE_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["port"])')
RZ_PERIOD=$(printf '%s' "$PROBE_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["period"])')
RZ_THRESH=$(printf '%s' "$PROBE_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["threshold"])')
printf '    readinessProbe: path=%s port=%s periodSeconds=%s failureThreshold=%s\n' \
  "${RZ_PATH:-<none>}" "${RZ_PORT:-<none>}" "${RZ_PERIOD:-<default>}" "${RZ_THRESH:-<default>}"
if [ -z "${RZ_PATH:-}" ] || [ -z "${RZ_PORT:-}" ]; then
  void "the generated controller declares NO readinessProbe httpGet at this
    provider version, so there is no listener to read. Measured at oasgen
    0.84.0: the rdc readinessProbe key does not exist in values.yaml at all, and
    0.85.0 is the first version that wires it. This is NOT a finding about
    readiness -- it is the absence of the feature, and the two must never be
    reported as the same thing."
fi
WINDOW=$(derived_window "$RZ_PERIOD" "$RZ_THRESH")
ok "the listener is wired; the pod-Ready window DERIVES to ${WINDOW}s (not hardcoded)"

sa_of() {
  K -n "$NS" get "$1" -o jsonpath='{.spec.template.spec.serviceAccountName}' 2>/dev/null
}

# roles_with_leases <sa> -- every Role/ClusterRole bound to this ServiceAccount
# that grants coordination.k8s.io/leases, as "kind/name" lines.
roles_with_leases() {
  local sa="$1"
  K get rolebindings,clusterrolebindings -A -o json 2>/dev/null | python3 -c '
import json, sys
sa = sys.argv[1]; ns = sys.argv[2]
try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(0)
for item in data.get("items", []):
    subs = item.get("subjects") or []
    if not any(s.get("kind") == "ServiceAccount" and s.get("name") == sa
               and s.get("namespace", ns) == ns for s in subs):
        continue
    r = item.get("roleRef") or {}
    print("%s/%s" % (r.get("kind", ""), r.get("name", "")))
' "$sa" "$NS" 2>/dev/null | sort -u
}

role_json() {
  case "$1" in
    ClusterRole/*) K get clusterrole "${1#ClusterRole/}" -o json 2>/dev/null ;;
    Role/*)        K -n "$NS" get role "${1#Role/}" -o json 2>/dev/null ;;
    *)             printf '' ;;
  esac
}

# can_i_leases <sa> [lease-name] -- NAMES THE LEASE when one is given.
# A resourceNames-scoped grant answers "no" to the unnamed question, so asking
# without a name measures the wrong thing and reads as "no grant at all".
can_i_leases() {
  local target="leases.coordination.k8s.io"
  [ -n "${2:-}" ] && target="leases.coordination.k8s.io/$2"
  cani_verdict "$(K auth can-i get "$target" -n "$NS" \
    --as="system:serviceaccount:${NS}:$1" 2>/dev/null)"
}

# readyz_of <deploy> -- the pod's own /readyz, read from a curl pod against the
# pod IP. The POD LOG is read, never an attach: a curl that finishes before the
# attach is established writes into a stream nobody reads, and retrying a race
# does not change the odds.
readyz_of() {
  local ip pod out rc err phase i
  ip=$(K -n "$NS" get pod -l "$(K -n "$NS" get "$1" -o jsonpath='{.spec.selector.matchLabels}' 2>/dev/null \
        | python3 -c 'import json,sys; d=json.load(sys.stdin); print(",".join("%s=%s"%kv for kv in d.items()))' 2>/dev/null)" \
        -o jsonpath='{.items[0].status.podIP}' 2>/dev/null)
  if [ -z "${ip:-}" ]; then printf ''; return 1; fi
  err=$(mktemp); pod="probe-rz-$RANDOM"
  K -n "$NS" run "$pod" --restart=Never --attach=false --quiet \
      --image=curlimages/curl:8.11.0 -- \
      -s -o /dev/null -w '%{http_code}' -A "$PROBE_UA" \
      "http://${ip}:${RZ_PORT}${RZ_PATH}" > /dev/null 2> "$err"
  rc=$?
  if [ "$rc" -eq 0 ]; then
    for i in $(seq 1 20); do
      phase=$(K -n "$NS" get pod "$pod" -o jsonpath='{.status.phase}' 2>/dev/null)
      case "$phase" in Succeeded|Failed) break ;; esac
      sleep 1
    done
    out=$(K -n "$NS" logs "$pod" 2>> "$err")
    K -n "$NS" delete pod "$pod" --wait=false > /dev/null 2>&1
  else out=""; fi
  rm -f "$err"
  local code=""
  [[ $out =~ ([0-9][0-9][0-9]) ]] && code="${BASH_REMATCH[1]}"
  printf '%s' "$code"
}

pod_ready_of() {
  K -n "$NS" get pod -l "$(K -n "$NS" get "$1" -o jsonpath='{.spec.selector.matchLabels}' 2>/dev/null \
    | python3 -c 'import json,sys; d=json.load(sys.stdin); print(",".join("%s=%s"%kv for kv in d.items()))' 2>/dev/null)" \
    -o jsonpath='{.items[0].status.conditions[?(@.type=="Ready")].status}' 2>/dev/null
}

say "PRECONDITION -- can the Lease grant be removed from the SUBJECT ALONE?"
SUBJ_SA=$(sa_of "$SUBJ_DEP"); CTRL_SA=$(sa_of "$CTRL_DEP")
printf '    subject SA=%s   control SA=%s\n' "${SUBJ_SA:-<unread>}" "${CTRL_SA:-<unread>}"
[ -n "${SUBJ_SA:-}" ] && [ -n "${CTRL_SA:-}" ] \
  || void "could not read one or both ServiceAccount names, so nothing can be
    stripped and nothing would be measured."
if [ "$SUBJ_SA" = "$CTRL_SA" ]; then
  void "both controllers share the ServiceAccount '$SUBJ_SA'. Stripping its Lease
    grant would break the CONTROL as well, and an arm whose control fails with
    its subject measures nothing. Not a finding about readiness."
fi
mapfile -t SUBJ_ROLES < <(roles_with_leases "$SUBJ_SA")
mapfile -t CTRL_ROLES < <(roles_with_leases "$CTRL_SA")
printf '    roles bound to the subject: %s\n' "${SUBJ_ROLES[*]:-<none>}"
printf '    roles bound to the control: %s\n' "${CTRL_ROLES[*]:-<none>}"
TARGET=""
for r in "${SUBJ_ROLES[@]:-}"; do
  [ -n "$r" ] || continue
  idx=$(leases_rule_index "$(role_json "$r")")
  [ -n "${idx:-}" ] || continue
  shared=no
  for c in "${CTRL_ROLES[@]:-}"; do [ "$c" = "$r" ] && shared=yes; done
  if [ "$shared" = yes ]; then
    void "the only Lease-granting role bound to the subject ($r) is ALSO bound to
      the control, so removing that rule would disable both. The control exists
      precisely so that 'the subject went NotReady' can be told from 'something
      broke the cluster' -- without it this run would be unreadable."
  fi
  TARGET="$r"; TARGET_IDX="$idx"
  # The lease NAME, read from the rule itself. Without it every can-i below
  # answers "no" and the run VOIDs on a grant that is actually present.
  LEASE_NAME=$(leases_resource_name "$(role_json "$r")" "$idx")
  break
done
[ -n "${TARGET:-}" ] \
  || void "no Lease-granting Role is bound to the subject's ServiceAccount, so
    there is nothing to remove. Either the generated controller does not take a
    Lease at this version, or it reads one it was never granted -- both are
    interesting, and neither is the measurement this arm claims to make."
printf '    the rule is scoped to resourceNames: %s\n' "${LEASE_NAME:-<unscoped>}"
if [ -z "${LEASE_NAME:-}" ]; then
  printf '    (unscoped, so can-i is asked without a name)\n'
fi
ok "will remove rule ${TARGET_IDX} of ${TARGET}, bound to the subject only"

say "BASELINE -- both controllers healthy before anything is broken"
# shellcheck disable=SC2329  # invoked indirectly, as wait_for's "$@"
_both_ready() { [ "$(pod_ready_of "$SUBJ_DEP")" = "True" ] && [ "$(pod_ready_of "$CTRL_DEP")" = "True" ]; }
wait_for "both controller pods to report Ready=True" 40 6 _both_ready \
  || void "the controllers never both became Ready, so there is no healthy
    baseline to break. subject=$(pod_ready_of "$SUBJ_DEP") control=$(pod_ready_of "$CTRL_DEP")."
B_SUBJ_RZ=$(readyz_class "$(readyz_of "$SUBJ_DEP")")
B_CTRL_RZ=$(readyz_class "$(readyz_of "$CTRL_DEP")")
B_CANI=$(can_i_leases "$SUBJ_SA" "${LEASE_NAME:-}")
printf '    subject /readyz=%s   control /readyz=%s   subject can-i get leases=%s\n' \
  "$B_SUBJ_RZ" "$B_CTRL_RZ" "$B_CANI"
[ "$B_SUBJ_RZ" = ready ] && [ "$B_CTRL_RZ" = ready ] \
  || void "a baseline /readyz is not 'ready' (subject=$B_SUBJ_RZ control=$B_CTRL_RZ).
    Breaking something that is already broken measures nothing."
[ "$B_CANI" = yes ] \
  || void "the subject's ServiceAccount cannot get Leases even BEFORE the strip
    (can-i=$B_CANI). There is nothing to take away."
ok "baseline healthy on both channels, and the grant is present to remove"

say "THE MUTATION -- remove the Lease rule from the subject's role"
SAVED=$(mktemp)
role_json "$TARGET" > "$SAVED"
# THE RULE, captured before it is removed. The restore puts this one rule back
# rather than re-asserting the whole Role, which client-side apply cannot do to
# a controller-created object.
SAVED_RULE=$(rule_at "$(cat "$SAVED")" "$TARGET_IDX")
[ -s "$SAVED" ] || void "could not save $TARGET before mutating it. A test that
  breaks something it cannot restore leaves residue the next reader cannot tell
  from a real failure."
case "$TARGET" in
  ClusterRole/*) K patch clusterrole "${TARGET#ClusterRole/}" --type=json \
                   -p "[{\"op\":\"remove\",\"path\":\"/rules/${TARGET_IDX}\"}]" > /dev/null 2>&1 ;;
  Role/*)        K -n "$NS" patch role "${TARGET#Role/}" --type=json \
                   -p "[{\"op\":\"remove\",\"path\":\"/rules/${TARGET_IDX}\"}]" > /dev/null 2>&1 ;;
esac
PATCH_RC=$?

restore() {
  # THE INVERSE OF THE MUTATION, not an apply. Run 44928163907 named why the
  # apply could never have worked:
  #
  #   the apply FAILED rc=1: resource roles/<generated> is missing the
  #   kubectl.kubernetes.io/last-applied-configuration annotation which is
  #   required by kubectl apply
  #
  # The provider's controller creates these Roles, so kubectl never wrote that
  # annotation and client-side apply refuses them -- at EVERY provider version.
  # Their #872 documents it for operators, whose runbooks hit the same wall and
  # whose error message points at RBAC, the one place the cause is not.
  #
  # The mutation removed /rules/<idx>; the restore ADDS THAT RULE BACK at the
  # same index. That needs no annotation anyone had to write, restores the
  # original ORDER, and is the exact inverse rather than a re-assertion of the
  # whole object. `kubectl edit` and `apply --server-side` would also work; the
  # inverse patch is the one whose failure modes are the mutation's own.
  #
  # ITS ERROR IS KEPT, not sent to /dev/null. Run 44926705596 could not say WHY
  # the restore failed, because the one command that knew was silenced.
  local errf; errf=$(mktemp)
  if [ -z "${SAVED_RULE:-}" ]; then
    RESTORE_APPLY_RC=1
    RESTORE_APPLY_ERR="the rule to restore was never captured, so there is nothing to put back"
  else
    case "$TARGET" in
      ClusterRole/*) K patch clusterrole "${TARGET#ClusterRole/}" --type=json \
                       -p "[{\"op\":\"add\",\"path\":\"/rules/${TARGET_IDX}\",\"value\":${SAVED_RULE}}]" \
                       > /dev/null 2>"$errf" ;;
      Role/*)        K -n "$NS" patch role "${TARGET#Role/}" --type=json \
                       -p "[{\"op\":\"add\",\"path\":\"/rules/${TARGET_IDX}\",\"value\":${SAVED_RULE}}]" \
                       > /dev/null 2>"$errf" ;;
    esac
    RESTORE_APPLY_RC=$?
    RESTORE_APPLY_ERR=$(tr '\n' ' ' < "$errf" | cut -c1-240)
  fi
  rm -f "$errf"
  [ "$RESTORE_APPLY_RC" -eq 0 ] || printf '\033[31m    the restoring PATCH FAILED rc=%s: %s\033[0m\n' \
    "$RESTORE_APPLY_RC" "${RESTORE_APPLY_ERR:-<no stderr>}"
  # AND POLL, because an RBAC change takes a moment to propagate. Reading can-i
  # once, immediately after the apply, cannot tell a failed restore from a
  # decision that had simply not landed yet.
  local v=unreadable i
  for i in 1 2 3 4 5 6 7 8 9 10; do
    v=$(can_i_leases "$SUBJ_SA" "${LEASE_NAME:-}")
    [ "$v" = yes ] && break
    sleep 3
  done
  RESTORE_CANI=$v
  printf '    restore: patch rc=%s   can-i get leases = %s (polled up to 30s)\n' \
    "$RESTORE_APPLY_RC" "$v"
  [ "$v" = yes ] || printf '\033[31m    THE GRANT IS NOT BACK -- residue, and it is mine, not theirs\033[0m\n'
}
# The restore is hooked into the ONE EXIT trap (crash_guard, installed at the top) rather than owning a
# second trap: a trap that replaced it, or a `trap - EXIT` that cleared it, would drop the crash guard.
EXIT_CLEANUP=restore

[ "$PATCH_RC" -eq 0 ] || void "the patch removing rule ${TARGET_IDX} of ${TARGET} failed,
  so nothing was broken and nothing is being measured."

# THE MUTATION CHECK, which is the arm that makes the rest trustworthy. If the
# strip did not take, "/readyz stayed 200" would be reported as a readiness
# defect when in fact nothing was ever taken away.
# shellcheck disable=SC2329  # invoked indirectly, as wait_for's "$@"
_cani_no() { [ "$(can_i_leases "$SUBJ_SA" "${LEASE_NAME:-}")" = no ]; }
wait_for "the subject's Lease permission to disappear" 10 3 _cani_no \
  || void "after 30s the subject's ServiceAccount STILL reports can-i get
    leases=$(can_i_leases "$SUBJ_SA" "${LEASE_NAME:-}"). The mutation did not take, so any
    readiness reading below would be a reading of an unbroken system."
ok "the grant is gone: can-i get leases = no for the subject, and only the subject"
# THE CONTROL'S LEASE NAME, read from ITS OWN role. Referenced-but-unset was a
# defect in the first version of this fix: `${CTRL_LEASE_NAME:-}` is safe under
# `set -u` but an empty name asks the UNNAMED question, which a scoped grant
# answers "no" to -- so the control check would have VOIDed the run a second
# time, for the same reason, one line further down.
CTRL_LEASE_NAME=""
for r in "${CTRL_ROLES[@]:-}"; do
  [ -n "$r" ] || continue
  cidx=$(leases_rule_index "$(role_json "$r")")
  [ -n "${cidx:-}" ] || continue
  CTRL_LEASE_NAME=$(leases_resource_name "$(role_json "$r")" "$cidx")
  break
done
printf '    control lease name: %s\n' "${CTRL_LEASE_NAME:-<unscoped>}"
CTRL_CANI=$(can_i_leases "$CTRL_SA" "${CTRL_LEASE_NAME:-}")
[ "$CTRL_CANI" = yes ] \
  || void "the CONTROL's Lease permission also changed (can-i=$CTRL_CANI). The
    mutation was not isolated, so subject and control can no longer disagree."
ok "the control still holds its grant (can-i=yes), so the two can disagree"

say "CHANNEL 1 -- /readyz, which should flip in seconds"
# ~2s expected: the ownership loop retries every RetryPeriod (2s at v1.28.1) and
# set() assigns lastErr unconditionally, so one failed read is enough. 30s of
# slack, because a fast expectation that fails intermittently is worse than a
# slow one that does not.
# shellcheck disable=SC2329  # invoked indirectly, as wait_for's "$@"
_subj_notready() { [ "$(readyz_class "$(readyz_of "$SUBJ_DEP")")" = notready ]; }
if wait_for "the subject's /readyz to return 503" 10 3 _subj_notready; then
  RZ_VERDICT=notready
  ok "CHANNEL 1 = /readyz reports NOT READY within 30s of the Lease becoming unreachable"
else
  LAST=$(readyz_class "$(readyz_of "$SUBJ_DEP")")
  RZ_VERDICT="$LAST"
  if [ "$LAST" = ready ]; then
    bad "CHANNEL 1 = /readyz STILL REPORTS READY 30s after the Lease grant was
    removed, with can-i confirming the grant is gone and the control unaffected.
    That is the negative arm failing -- the condition nothing anywhere covers."
  else
    bad "CHANNEL 1 = /readyz is $LAST, which is neither ready nor a 503. An
    unreachable listener is not evidence about readiness; read the pod's events."
  fi
fi
CTRL_RZ_MID=$(readyz_class "$(readyz_of "$CTRL_DEP")")
if [ "$CTRL_RZ_MID" = ready ]; then
  ok "the control's /readyz is still ready, so channel 1 is attributable"
else
  bad "the CONTROL's /readyz is $CTRL_RZ_MID -- something broke beyond the subject,
    and channel 1 cannot be attributed to the Lease strip."
fi

say "CHANNEL 2 -- the pod's Ready condition, which should lag by ~${WINDOW}s"
# THE TWO-TIMESCALE READING. /readyz flipping while the pod is still Ready is the
# failureThreshold DOING ITS JOB, not a disagreement -- and recording it as a
# third state says more than either channel alone.
MID_POD=$(pod_ready_of "$SUBJ_DEP")
printf '    at ~30s: /readyz=%s   pod Ready=%s   (derived window %ss)\n' \
  "$RZ_VERDICT" "${MID_POD:-<unread>}" "$WINDOW"
if [ "$RZ_VERDICT" = notready ] && [ "${MID_POD:-}" = "True" ]; then
  ok "THE THRESHOLD IS WORKING: /readyz is already 503 while the pod is still
    Ready. A one-minute sample of pod-Ready alone would have called this a
    FALSE NEGATIVE on a correctly behaving probe."
fi
# shellcheck disable=SC2329  # invoked indirectly, as wait_for's "$@"
_pod_notready() { [ "$(pod_ready_of "$SUBJ_DEP")" = "False" ]; }
SLACK=$(( WINDOW / 4 + 30 ))
TRIES=$(( (WINDOW + SLACK) / 10 + 1 ))
if wait_for "the subject pod's Ready condition to become False (up to $((WINDOW + SLACK))s)" "$TRIES" 10 _pod_notready; then
  POD_VERDICT=notready
  ok "CHANNEL 2 = the pod went NotReady within the DERIVED window, so the kubelet
    consumed the listener's answer"
else
  POD_VERDICT=$(pod_ready_of "$SUBJ_DEP")
  bad "CHANNEL 2 = the pod is still Ready=${POD_VERDICT:-<unread>} after
    $((WINDOW + SLACK))s, which exceeds periodSeconds x failureThreshold. If
    channel 1 reported 503, the listener works and the kubelet is not consuming
    it; those are different defects and this row says which."
fi
CTRL_POD=$(pod_ready_of "$CTRL_DEP")
if [ "${CTRL_POD:-}" = "True" ]; then
  ok "the control pod stayed Ready=True throughout, which is what makes the
    subject's transition attributable to the Lease strip"
else
  bad "the CONTROL pod is Ready=${CTRL_POD:-<unread>}. Both moved, so this run
    measures 'something broke' rather than 'an unreachable Lease is reported'."
fi

say "RESTORE -- and prove it took, because residue is indistinguishable from a defect"
restore
EXIT_CLEANUP=   # restored and proven above; the guard stays installed
# shellcheck disable=SC2329  # invoked indirectly, as wait_for's "$@"
_subj_recovered() { [ "$(readyz_class "$(readyz_of "$SUBJ_DEP")")" = ready ]; }
if wait_for "the subject's /readyz to return 200 again" 12 5 _subj_recovered; then
  RZ_AFTER=ready
else
  RZ_AFTER=notready
fi
# CLASSIFY, rather than collapsing three causes into "stuck". The classifier is
# pure and has its own arms; this is only the dispatch.
RESTORE_VERDICT=$(restore_classify "${RESTORE_APPLY_RC:-1}" "${RESTORE_CANI:-unreadable}" "$RZ_AFTER")
case "$RESTORE_VERDICT" in
  recovered)
    ok "RESTORE = /readyz recovered, which also confirms lastErr is not sticky:
      a successful Lease read clears it" ;;
  latched)
    bad "RESTORE = THE GRANT IS BACK (can-i=yes) and /readyz is STILL 503 after
      60s. That is not residue -- it is a sticky lastErr latch, and it is a
      finding about the listener rather than about this probe." ;;
  write-failed)
    bad "RESIDUE, AND IT IS MINE: the restoring patch failed rc=${RESTORE_APPLY_RC}
      (${RESTORE_APPLY_ERR:-<no stderr>}). The channel readings above still stand --
      they were taken before this -- but the cluster was left stripped." ;;
  grant-not-back)
    bad "RESIDUE, AND IT IS MINE: the apply succeeded but can-i never returned yes
      within 30s of polling. The channel readings above still stand; the teardown
      did not. This says nothing about the listener." ;;
  *)
    bad "RESTORE is UNREADABLE (can-i=${RESTORE_CANI:-unset}, /readyz=${RZ_AFTER}),
      which is not a verdict about anything." ;;
esac

say "READING 2 -- does THIS CHART come up at the same provider version?"
# SEPARATE ON PURPOSE. This is the apiKey-RBAC safe-set question
# (docs/configuration.md), and it must not be able to void reading 1: a chart
# that cannot install says nothing about a readiness listener.
R2=unmeasured
CHART_DIR=$(mktemp -d)/chart
cp -r chart "$CHART_DIR" 2>/dev/null || true
if [ -d "$CHART_DIR" ]; then
  python3 - "$CHART_DIR" <<'PY'
import io, sys
p = sys.argv[1] + "/Chart.yaml"
# GLOBAL, not anchored to `version:`. Chart.yaml carries the CHART_VERSION
# placeholder TWICE -- `version` and `appVersion` -- and an anchored replace
# stamps only the first. helm semver-validates `version` and refuses a bad one,
# but accepts ANY string in `appVersion`, so a placeholder left there installs
# silently and the probe measures a chart it did not stage.
s = io.open(p, encoding="utf-8").read().replace("CHART_VERSION", "0.0.0-probe")
io.open(p, "w", encoding="utf-8").write(s)
PY
  # Asserted, not assumed -- the stamp is SETUP, so a survivor is a void (exit
  # 3), never a FAIL about the subject. Five other staging sites in this repo
  # already assert this; these two did not, which is why a placeholder could
  # have survived here unnoticed.
  grep -q CHART_VERSION "$CHART_DIR/Chart.yaml" \
    && void "the CHART_VERSION placeholder survived staging in $CHART_DIR/Chart.yaml, so this probe would measure a chart it did not stage. No arm ran."
  if helm --kubeconfig "$KUBECONFIG_PATH" --kube-context "$CONTEXT" \
       upgrade --install nova-lr "$CHART_DIR" -n "$NS" \
       --set nova.url="http://unused.invalid/v2.1/p" \
       --wait --timeout 8m > /tmp/probe-lr-helm.log 2>&1; then
    NS_GRANTED=$(K -n "$NS" get restdefinition -o json 2>/dev/null | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
except Exception:
    print("unreadable"); sys.exit(0)
items = [i for i in d.get("items", []) if i["metadata"]["name"].startswith("nova-lr")]
granted = sum(1 for i in items if (i.get("status") or {}).get("authSecretRBACNamespaces"))
digests = {(i.get("status") or {}).get("authSecretDigest", "") for i in items}
print("%d/%d granted; digests=%s" % (granted, len(items), sorted(d for d in digests if d)[:2]))
')
    printf '    %s\n' "$NS_GRANTED"
    R2=installed
    ok "READING 2 = the chart installed and its RestDefinitions report their auth
    grant state above. A populated authSecretRBACNamespaces with a digest that is
    not the FNV offset basis is the live half of the apiKey-RBAC claim."
  else
    R2=failed
    tail -15 /tmp/probe-lr-helm.log | sed 's/^/      /'
    bad "READING 2 = the chart did NOT install at this provider version. That is a
    finding about this chart, reported separately, and it does NOT affect
    reading 1 above -- which ran on a minimal definition for exactly this reason."
  fi
fi

say "VERDICT"
printf '    provider version under test  %s\n' "${OASGEN_VERSION:-<not passed>}"
printf '    derived pod-Ready window     %ss  (periodSeconds=%s x failureThreshold=%s)\n' \
  "$WINDOW" "${RZ_PERIOD:-default}" "${RZ_THRESH:-default}"
printf '    CHANNEL 1  /readyz           %s\n' "$RZ_VERDICT"
printf '    CHANNEL 2  pod Ready         %s\n' "${POD_VERDICT:-unmeasured}"
printf '    RESTORE                      %s\n' "${RESTORE_VERDICT:-unmeasured}"
printf '    READING 2  this chart        %s\n' "$R2"
cat <<'NOTE'

    WHAT THIS DOES NOT SHOW. One cluster, one provider version, one strip. It
    says nothing about a replica waiting for a peer's Lease -- that arm is Ready
    by design and is measured on a real fleet elsewhere. This is the negative
    half: a Lease that cannot be read must be reported.

    AND IT ASSERTS THE CODE, NOT THE DOCS. At the version under test the
    provider's own values.schema.json may still describe the inverse behaviour
    (inverted at and below 0.85.0, corrected from 0.86.0). The schema text was
    not consulted.
NOTE

if [ "$RZ_VERDICT" = notready ] && [ "${POD_VERDICT:-}" = notready ] \
   && [ "${RESTORE_VERDICT:-}" = recovered ] && [ "${CTRL_POD:-}" = "True" ]; then
  ok "READING 1 CONFIRMED on both channels, with the control healthy throughout
    and the restore proven."
  exit 0
fi

# RESIDUE EXITS 4, NOT 1. Both channels can be confirmed while MY teardown fails,
# and run 44926705596 proved it: exit 1 rendered as "A REAL FINDING" about the
# provider's listener when the only thing broken was my own cleanup. A verdict
# that cannot tell those apart sends someone hunting through the wrong codebase.
if [ "$RZ_VERDICT" = notready ] && [ "${POD_VERDICT:-}" = notready ] \
   && [ "${CTRL_POD:-}" = "True" ] \
   && { [ "${RESTORE_VERDICT:-}" = write-failed ] || [ "${RESTORE_VERDICT:-}" = grant-not-back ]; }; then
  printf '\033[33m  BOTH CHANNELS CONFIRMED; the TEARDOWN failed and that is mine.\033[0m\n'
  exit 4
fi
VERDICT_REACHED=1
exit 1
