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
#       5 CREDENTIAL CANARY finding (debug on, the token's literal appeared in a log line);
#         outranks VOID, ranks below 1 and 4.
#         WIRING PROOF (PROBE_CANARY_WIRING_TARGET set, test-only): scans for the target OR
#         the token, so it can only ADD to what the real canary looks for. Exit 5 is its
#         EXPECTED outcome; it can never exit 0 and is NEVER evidence that no credential
#         leaked. A target that never appears is VOID (3), not clean.
#       6 ERROR-FIELD finding: an existence-ANSWERABLE kind (RestDefinition ExistenceAnswerable=True) was logged
#         "and never will" with a 'getting REST client info' error. Own verdict, never NOT-FIRED-PAST-BOUND.
#         Ranks below 1 and 4, above 5 and VOID. The COUNT reading beside it never sets an exit code.
#       4 ESCALATION finding only (oasgen 1.4.0 CreateOutcomeUnresolved: a duplicate, an
#         unmarked CR escalating, a log/event mismatch, not fired past the bound WITH a "checked again on every resync" message; "and never will" is UNREACHABLE, exit 0). An
#         observedGeneration finding keeps exit 1 and outranks it; both outrank VOID.
#         An unreadable log, a short window or a timeout is VOID (3), never 'did not fire'.
#
# THE ESCALATION BOUND, AND WHY A DELIVERY GATE EXISTS. oasgen-provider 1.4.0's
# CreateOutcomeUnresolved bound is set by REST_CONTROLLER_CREATE_OUTCOME_UNRESOLVED_AFTER,
# which is DOCUMENTED NOWHERE UPSTREAM as of 1.4.0 (docs/configuration.md lists 16
# other REST_CONTROLLER_* variables and not this one; its only docs hit is the
# release log). The four facts below were DERIVED FROM SOURCE AND MEASUREMENT, not
# read from docs: RE-CHECK THEM against upstream docs once those exist; do not trust
# this note indefinitely.
#   1. `0` means TAKE THE DEFAULT (15 minutes), not "disabled". It is resolved in
#      the controller, so a Starting line printing 0s is correct and is no finding.
#   2. The knob is reachable only through `rdc.env`, a free-form map the chart
#      cannot validate.
#   3. A TYPO'D KEY and an UNPARSEABLE VALUE both yield a silent 15m: env.Duration
#      returns its default on a parse error, and a misspelled key renders into the
#      ConfigMap exactly like a correct one (measured upstream, with controls). So
#      neither failure is visible in the chart, in the rendered ConfigMap, or in
#      helm's output.
#   4. Starting.'s createOutcomeUnresolvedAfter, compared with the REQUESTED value,
#      is the ONLY discriminator that exists. Hence bound_gate(): if the controllers
#      do not read back what was asked, the run is VOID and aborts before any
#      object is created. Without it, a 300s window against a silently restored
#      900s bound yields a clean negative indistinguishable from a working
#      instrument. DO NOT SKIP OR SOFTEN THIS GATE to save a step; a mismatch is
#      never a warning.
#   5. THE TWO CHANNELS DISAGREE IN REPRESENTATION, BY CONSTRUCTION (verified from
#      upstream source at 1.4.0; upstream's own first docs draft said both read
#      0s / the same string, and was wrong -- corrected only because a run VOIDed).
#      Starting. logs the raw time.Duration, so int64 NANOSECONDS (0, 60000000000
#      for 60s, 900000000000 for 15m; main.go calls no .String() on resync or
#      either retry interval either). The escalation Info line calls .String() on
#      `bound`, so "15m0s". Nothing chose this: adding .String() to the Starting.
#      chain would read as a pure readability fix and would break any site-locked
#      parser. dur_seconds() therefore accepts BOTH, at every call site, and
#      rejects only the unparseable. A bare integer is NANOSECONDS, never seconds
#      (60000000000 read as seconds is 1,900 years and silently inverts the age
#      test). Re-check this against the upstream docs once they land.
#
#        PROBE_REQUESTED_DEBUG  "true" if the install was asked for debug logging
#        (rdc.env.REST_CONTROLLER_DEBUG=true; the chart has no dedicated key, so rdc.env
#        is the only channel and a typo'd key is silent). DEBUG IS READ BACK from the
#        Starting. line's `debug` key, never echoed. Whenever debug is on, the token Secret
#        must be absent or exactly the placeholder, else VOID before anything is created
#        (a past verbose version logged credential HEADERS; our floor is 0.26.1 for that).
#        After capture, the string `placeholder` must appear in NO provider log line
#        (exit 5 = it did); an empty capture voids that check, it never passes it.
# Usage: probe-observed-generation.sh <kubeconfig> <context> [namespace]
#        probe-observed-generation.sh --self-test      (offline, no cluster)
# Env:   PROBE_REQUESTED_BOUND  the createOutcomeUnresolvedAfter the install was asked to set
#        (empty = left unset). The run is VOID unless Starting. reads it back.
#        PROBE_WINDOW seconds between the two readings (default 300; must exceed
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
# ComputeVolumeAttachment joined on 2026-11-30 when the chart enabled it by default. The
# arm's failure-mode table was measured on SIX kinds; the seventh is in scope here
# but not yet separately measured.
kinds() { printf '%s\n' Instance ComputeFlavor ComputeKeypair ComputeServerGroup ComputeAggregate ComputeQuota ComputeVolumeAttachment; }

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
    ComputeVolumeAttachment) cat <<EOF
  server_id: "00000000-0000-0000-0000-000000000000"
  volumeAttachment:
    volumeId: "00000000-0000-0000-0000-000000000001"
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

# ---------------------------------------------------------------------------
# ESCALATION CAPTURE (oasgen-provider 1.4.0 CreateOutcomeUnresolved). Additive:
# nothing above this line, and no token or printed line of the status arm,
# depends on it. PEER-REPORTED, NOT VERIFIED HERE: the reason needs the
# krateo.io/external-create-pending marker AND age > bound (default 900s; a
# Starting line printing createOutcomeUnresolvedAfter=0s means TAKE THE DEFAULT,
# it is not a misconfiguration); the site returns nil, so it surfaces only on a
# plain 180s resync pass, i.e. in (900,1080]s of marker age; and exactly one
# Warning event plus one Info transition line are emitted per transition.
# WHERE EACH FIELD COMES FROM is printed beside it: logs are not status.
# ---------------------------------------------------------------------------
ESC_REASON=CreateOutcomeUnresolved
ESC_DEFAULT_BOUND=900
ESC_RESYNC=180
ESC_SLACK=30   # one status write and a clock edge past the last possible pass

# kv <key> <line> -> first value of key in a JSON or logfmt line, else empty.
kv() { printf '%s\n' "$2" | sed -nE 's/.*(^|[^A-Za-z0-9_])"?'"$1"'"?[:=] *"?([^", }]+)"?.*/\2/p;q'; }

# esc_log_summary <logtext> <crname> -> fields read from the provider's
# escalation Info line FOR THAT CR. A line counts only if it carries the reason,
# a pendingAge key AND names the CR (a condition message that merely mentions the
# reason has no pendingAge key and is not the transition line). No line means
# n/a, never a value; a line without a key means MISSING (expected, absent).
esc_log_summary() {
  local lines n first f v out
  lines=$(printf '%s\n' "$1" | awk -v n="$2" -v r="$ESC_REASON" 'index($0,r) && index($0,"pendingAge") && $0 ~ ("(^|[^A-Za-z0-9-])" n "([^A-Za-z0-9-]|$)")')
  if [ -z "$lines" ]; then
    printf 'logLines=0 pendingSince=n/a pendingAge=n/a bound=n/a'; return
  fi
  n=$(printf '%s\n' "$lines" | wc -l | tr -d ' ')
  first=$(printf '%s\n' "$lines" | sed -n '1p')
  out="logLines=$n"
  for f in pendingSince pendingAge bound; do
    v=$(kv "$f" "$first"); [ -n "$v" ] || v=MISSING
    out="$out $f=$v"
  done
  printf '%s' "$out"
}

# esc_unattributed <logtext> -> count of escalation-shaped lines naming NO probe
# CR. If any exist, "0 lines for this CR" proves nothing about that CR.
esc_unattributed() {
  printf '%s\n' "$1" | awk -v r="$ESC_REASON" 'index($0,r) && index($0,"pendingAge") && $0 !~ /og-probe-/ {c++} END {print c+0}'
}

# ---------------------------------------------------------------------------
# PER-CR PROVIDER LOG LINES, UNFILTERED. Added after run 46386319894 (upstream
# unstructured-runtime#148): four marked CRs, two resync passes past the bound,
# zero escalations, and no way to tell whether the existence check was reached.
# We do NOT know what that check logs, or whether it logs. So this reader selects
# on the CR NAME ONLY -- no message, key or phrase -- and prints what it finds.
# It feeds no token, no judge and no exit code: it is evidence for a reader.
# ---------------------------------------------------------------------------
LOGCAP=40       # lines printed per CR
LOGLINEMAX=1000 # bytes per printed line; a longer line is cut and says so

# crlog_total <logtext> -> count of non-empty provider log lines (the control).
crlog_total() { printf '%s\n' "$1" | awk 'NF {c++} END {print c+0}'; }

# crlog_control <total> <ns> -> the control line; a zero total is an explicit VOID,
# never a quiet zero, because then every per-CR count reads the same as "nothing".
crlog_control() {
  if [ "$1" -gt 0 ]; then
    printf '  total provider log lines in %s (control, all deployments): %s\n' "$2" "$1"
  else
    printf '  total provider log lines in %s (control, all deployments): 0 -- VOID: the capture is empty, so every per-CR count below means NOTHING (capture broken, not "logged nothing")\n' "$2"
  fi
}

# crlog_match <logtext> <crname> -> every line naming the CR EXACTLY: the name must
# be bounded by non-name characters (name chars are A-Za-z0-9 and -), so
# og-probe-a never claims a line that only names og-probe-ab. Name compared as a
# literal string (index), never as a regex.
crlog_match() {
  printf '%s\n' "$1" | awk -v n="$2" '
    NF {
      s = $0; off = 0
      while ((i = index(s, n)) > 0) {
        b = (i + off > 1) ? substr($0, i + off - 1, 1) : ""
        a = substr(s, i + length(n), 1)
        if (b !~ /[A-Za-z0-9-]/ && a !~ /[A-Za-z0-9-]/) { print; break }
        off += i; s = substr(s, i + 1)
      }
    }'
}

# crlog_report <logtext> <crname> <cap> -> "count=N" on the first line, then up to
# cap lines (each indented, cut at LOGLINEMAX with " [line cut]"), then, if more
# matched, "[truncated K lines]". count is the MATCHED total, not the printed one.
crlog_report() {
  local m c
  m=$(crlog_match "$1" "$2")
  c=$(printf '%s\n' "$m" | awk 'NF {c++} END {print c+0}')
  printf 'count=%s\n' "$c"
  [ "$c" -gt 0 ] || return 0
  printf '%s\n' "$m" | awk -v cap="$3" -v max="$LOGLINEMAX" -v c="$c" '
    NR <= cap { l = $0; if (length(l) > max) l = substr(l, 1, max) " [line cut]"; print "    | " l }
    END { if (c > cap) printf "    [truncated %d lines]\n", c - cap }'
}

# starting_values <logtext> -> one createOutcomeUnresolvedAfter per Starting line.
starting_values() {
  local l v
  printf '%s\n' "$1" | awk 'index($0,"Starting") && index($0,"createOutcomeUnresolvedAfter")' \
    | while IFS= read -r l; do v=$(kv createOutcomeUnresolvedAfter "$l"); [ -z "$v" ] || printf '%s\n' "$v"; done
}

# dur_seconds <duration> -> integer seconds, or ? if it cannot be read exactly.
# TWO FORMS, because the real 1.4.0 Starting line (run 46381031338) emits int64
# NANOSECONDS ("maxErrorRetryInterval":90000000000 = the documented 90s) while
# other places print Go strings ("1m0s"):
#   - a bare integer is NANOSECONDS: 60000000000 -> 60, 0 -> 0. It must be a whole
#     number of seconds and at most 15 digits (exact in awk), else ?. A bare 60 is
#     therefore ? and never 60 seconds: widening "any number is seconds" would turn
#     60000000000 into 1,900 years and silently invert every age test.
#   - h/m/s units: 15m, 1m0s, 1h2m3s.
dur_seconds() {
  case "$1" in ''|*[!0-9hms]*) printf '?'; return ;; esac
  case "$1" in
    *[!0-9]*) ;;
    *) case "${#1}" in 1|2|3|4|5|6|7|8|9|10|11|12|13|14|15) ;; *) printf '?'; return ;; esac
       printf '%s' "$1" | awk '{ if ($0 % 1000000000 == 0) printf "%d\n", $0 / 1000000000; else print "?" }'
       return ;;
  esac
  printf '%s' "$1" | awk '{ s=$0; t=0; ok=1
    while (length(s)>0) { if (match(s,/^[0-9]+[hms]/)) { v=substr(s,1,RLENGTH-1)+0; u=substr(s,RLENGTH,1); t+=v*(u=="h"?3600:(u=="m"?60:1)); s=substr(s,RLENGTH+1) } else { ok=0; break } }
    if (ok) print t; else print "?" }'
}

# esc_bound <starting-value> -> effective bound seconds. 0s / empty = the default.
esc_bound() {
  local d
  [ -n "$1" ] || { printf '%s' "$ESC_DEFAULT_BOUND"; return; }
  d=$(dur_seconds "$1")
  if [ "$d" = "?" ]; then printf '?'
  elif [ "$d" -eq 0 ]; then printf '%s' "$ESC_DEFAULT_BOUND"
  else printf '%s' "$d"; fi
}

# esc_age_class <marker-age> <bound> -> past | within | ?   (past = the last
# possible qualifying resync pass, bound+180s, has gone by with slack)
esc_age_class() {
  case "$1$2" in *'?'*) printf '?'; return ;; esac
  if [ "$1" -gt $(( $2 + ESC_RESYNC + ESC_SLACK )) ]; then printf past; else printf within; fi
}

# create_state <CR json> -> incomplete | complete | no-pending | unparseable(<keys>) | unreadable
# THE REAL PREDICATE, not presence. unstructured-runtime v1.38.1 pkg/meta/meta.go:307-322
# (verified): ExternalCreateIncomplete(o) = pending is set AND pending is STRICTLY NEWER than
# max(succeeded, failed, not-requested). The -pending annotation is NOT removed on a normal
# successful create (the only removal is in worker.go's recovery else-branch), so a CR whose
# create SUCCEEDED still carries it: "marker present" is NOT "create incomplete".
#   incomplete   pending > max(the other three); an absent one counts as the zero time
#   complete     pending is set and is <= the newest of the other three (a tie is COMPLETE)
#   no-pending   no -pending annotation: creation never started, so not incomplete
#   unparseable  a PRESENT value is not RFC3339 (Go would read it as the zero time and say
#                "not incomplete"; we say VOID for that CR instead, never either answer)
# Keys are the AnnotationKeyExternalCreate* constants from meta.go:29,38,43,52.
create_state() {
  printf '%s\n' "$1" | python3 -I -c '
import json, re, sys
from datetime import datetime
P = "krateo.io/external-create-pending"
OTHERS = ("krateo.io/external-create-succeeded", "krateo.io/external-create-failed", "krateo.io/external-create-not-requested")
RX = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:\d\d)$")
def ts(v):
    if not isinstance(v, str):
        return None
    m = RX.match(v)
    if not m:
        return None
    frac = (m.group(2) or "")[:7]
    zone = "+00:00" if m.group(3) == "Z" else m.group(3)
    try:
        return datetime.fromisoformat(m.group(1) + frac + zone)
    except ValueError:
        return None
try:
    d = json.load(sys.stdin)
    md = d.get("metadata")
    if not isinstance(d, dict) or not isinstance(md, dict):
        raise ValueError("shape")
    a = md.get("annotations")
    if a is None:
        a = {}
    if not isinstance(a, dict):
        raise ValueError("annotations")
    if P not in a:
        print("no-pending"); sys.exit(0)
    bad = [k for k in (P,) + OTHERS if k in a and ts(a[k]) is None]
    if bad:
        print("unparseable(%s)" % ",".join(k.rsplit("/", 1)[1] for k in bad)); sys.exit(0)
    others = [ts(a[k]) for k in OTHERS if k in a]
    print("incomplete" if not others or ts(a[P]) > max(others) else "complete")
except SystemExit:
    raise
except Exception:
    print("unreadable")
'
}
# create_mk <create_state> -> true | false | ?   (the token esc_judge consumes)
create_mk() { case "$1" in incomplete) printf true ;; complete|no-pending) printf false ;; *) printf '?' ;; esac; }

# marker_age <json> <now-epoch> -> seconds since the marker's value, or ?
marker_age() {
  local v; v=$(jq -r '.metadata.annotations["krateo.io/external-create-pending"] // empty | tostring' <<<"$1" 2>/dev/null) || v=""
  [ -n "$v" ] || { printf '?'; return; }
  python3 -I - "$v" "$2" <<'PY' 2>/dev/null || printf '?'
import sys, re, datetime
v, now = sys.argv[1], int(sys.argv[2])
try:
    if re.fullmatch(r'\d+', v):
        t = int(v)
    else:
        d = datetime.datetime.fromisoformat(v.replace('Z', '+00:00'))
        if d.tzinfo is None:
            raise ValueError("no tz")
        t = int(d.timestamp())
    print(now - t)
except Exception:
    print('?')
PY
}

# events_summary <events-json> <crname> -> counts of v1 Events for that CR whose
# REASON is CreateOutcomeUnresolved. Reason and involvedObject.name only: a
# message that names the reason is not the reason. `count` is summed, because the
# API aggregates a repeat into one Event with count=2 and that is a SECOND emission.
events_summary() {
  local out
  out=$(jq -r --arg n "$2" --arg r "$ESC_REASON" 'if (type != "object") or ((.items|type) != "array") then "unreadable" else
    [.items[] | select(.involvedObject.name == $n)] as $e
    | ($e | map(select(.reason == $r))) as $x
    | "reasonEvents=\($x|map(.count // 1)|add // 0) warning=\($x|map(select(.type == "Warning")|(.count // 1))|add // 0) nonWarning=\($x|map(select(.type != "Warning")|(.count // 1))|add // 0) truncated=\($x|map(select((.message // "")|test("\\[truncated")))|length) anyReasonForCR=\($e|length)"
    end' <<<"$1" 2>/dev/null) || out=""
  [ -n "$out" ] || out=unreadable
  printf '%s' "$out"
}

# THE TWO BRANCHES THAT BOTH SET Ready reason CreateOutcomeUnknown (emitted by krateo-platformops/unstructured-runtime, v1.38.1 under RDC 1.5.1 -- NOT oasgen-provider, whose tree holds "and never will" only in a comment and a fixture; the wording can change on a runtime pin bump alone, which is why case 3 is VOID; the wrap is SILENT, so the message is the only signal of the branch;
# controller, told to us by upstream and MEASURED here in run 46418196183):
#   worker.go:126 errCreateUnanswerable -- message contains "and never will". The :920
#     unanswerable early return, which returns at :943 BEFORE the escalation at :947 is
#     reachable. It CANNOT fire, by design. Expected for a document set with no findby.
#   worker.go:113 errCreateIncomplete -- message contains "checked again on every resync".
#     The :947 path, where the escalation WAS reachable; not firing there is a real finding.
# They share a reason and differ ONLY in the message, so the message is what is read
# (the Ready condition's .message in status.conditions, NOT the annotation message, which
# carries different recovery text). ASCII substrings only, never the full sentence.
# msg_class <condition message> -> unanswerable | incomplete | other | unreadable
# Both substrings present is ambiguous and is `other` (VOID), never either verdict.
msg_class() {
  local m="$1" u=0 i=0
  if [ -z "$m" ] || [ "$m" = unreadable ] || [ "$m" = none ]; then printf unreadable; return; fi
  case "$m" in *"and never will"*) u=1 ;; esac
  case "$m" in *"checked again on every resync"*) i=1 ;; esac
  if [ "$u" -eq 1 ] && [ "$i" -eq 0 ]; then printf unanswerable
  elif [ "$i" -eq 1 ] && [ "$u" -eq 0 ]; then printf incomplete
  else printf other; fi
}

# esc_judge <marked true|false|?> <nlog> <nevents> <nonwarning> <logs_ok 1|0> <events_ok 1|0> <ageclass> [<msgclass>]
# -> PASS:... | FINDING:... | UNREACHABLE:... | VOID:... ; nlog/nevents are ? when unreadable.
# UNREACHABLE is not a finding and not a pass: the escalation cannot fire for this CR.
# A missing/unrecognised msgclass past the bound is VOID, never a finding and never a pass.
# A timeout, an unreadable log or a short window is a VOID, never "did not fire".
esc_judge() {
  local m="$1" nl="$2" ne="$3" nw="$4" lo="$5" eo="$6" ac="$7" mc="${8:-}" x
  for x in nl ne nw; do eval "case \"\$$x\" in ''|*[!0-9]*) $x='?' ;; esac"; done
  case "$m" in true|false) ;; *) printf 'VOID:marker-unreadable'; return ;; esac
  if [ "$m" = false ]; then
    if { [ "$nl" != '?' ] && [ "$nl" -gt 0 ]; } || { [ "$ne" != '?' ] && [ "$ne" -gt 0 ]; }; then
      printf 'FINDING:UNMARKED-ESCALATED(log=%s,events=%s)' "$nl" "$ne"; return
    fi
    if [ "$nl" = 0 ] && [ "$ne" = 0 ] && [ "$lo" = 1 ] && [ "$eo" = 1 ]; then printf 'PASS:control-held'
    else printf 'VOID:control-not-readable'; fi
    return
  fi
  if { [ "$nl" != '?' ] && [ "$nl" -gt 1 ]; } || { [ "$ne" != '?' ] && [ "$ne" -gt 1 ]; }; then
    printf 'FINDING:DUPLICATE(log=%s,events=%s)' "$nl" "$ne"; return
  fi
  if [ "$nw" != '?' ] && [ "$nw" -gt 0 ]; then printf 'FINDING:EVENT-NOT-WARNING(%s)' "$nw"; return; fi
  if [ "$nl" = 1 ] && [ "$ne" = 1 ]; then printf 'PASS:fired-once'; return; fi
  if [ "$nl" = 1 ] && [ "$ne" = 0 ] && [ "$eo" = 1 ]; then printf 'FINDING:LOG-WITHOUT-EVENT'; return; fi
  if [ "$nl" = 0 ] && [ "$ne" = 1 ] && [ "$lo" = 1 ]; then printf 'FINDING:EVENT-WITHOUT-LOG'; return; fi
  if [ "$nl" = 0 ] && [ "$ne" = 0 ] && [ "$lo" = 1 ] && [ "$eo" = 1 ]; then
    case "$ac" in
      past)
        case "$mc" in
          unanswerable) printf 'UNREACHABLE:NO-ANSWERABLE-EXISTENCE' ;;
          incomplete) printf 'FINDING:NOT-FIRED-PAST-BOUND' ;;
          *) printf 'VOID:condition-message-unrecognised(%s)' "${mc:-unset}" ;;
        esac ;;
      within) printf 'VOID:window-short(marker younger than bound+resync)' ;;
      *) printf 'VOID:marker-age-unknown' ;;
    esac
    return
  fi
  printf 'VOID:capture-not-readable'
}

# ---------------------------------------------------------------------------
# THE ERROR-FIELD READING (oasgen-provider 1.5.2 markIfInfoPermanentlyUnanswerable,
# exists.go:80, on top of the fail() closure that routes every failing path through
# markIfPermanentlyUnanswerable). TWO readings over the captured provider log, kept
# DISTINCT, plus the control that makes a zero readable. JSON is parsed with python3,
# never with grep/sed.
#
# An "and never will" line is a log line whose msg/message contains that text (the
# worker.go:126 text). Of those, a line "carries an error field" iff it has a
# non-empty `error` key. Baseline at 1.5.1 (run 46422543212, measured): 36 such lines,
# ALL with an error field, 0 naming "getting REST client info"; the field demonstrably
# holds content (36x "existence check: this kind declares no findby verb ...", 11x
# "making request: Get ...", 10x "making request: Post ...", 7x "secrets ...").
#   1. COUNT (observation only, never pass or fail): how many of those lines have an
#      error naming `getting REST client info`, per kind. 0 at 1.5.1. NON-ZERO at
#      1.5.2+ is EXPECTED (markIfInfoPermanentlyUnanswerable fired) and is no defect.
#   2. MUST-BE-ABSENT (the one that can fail): no such line may belong to a kind whose
#      ExistenceAnswerable condition is status "True". That kind's existence CAN be
#      read, so "and never will" on it means upstream's permanent marking is too broad
#      -- a defect in upstream's fix. The answerable set is DERIVED FROM THE CLUSTER
#      (each kind's RestDefinition ExistenceAnswerable condition -- NOT the CR's, which
#      never carries it), never named here. A kind whose RestDefinition has no such
#      condition contributes VOID, never "absent". An EMPTY answerable set is VOID too
#      (answerable-set-empty): the check had nothing to catch, so it was not performed.
#   CONTROL: at least one "and never will" line with an error field. Zero such lines
#   voids BOTH readings (the field reader may be dead); it never prints 0.
# A line is attributed to a kind by the exact CR name (bounded by non-name chars) in
# any string value, or by a kind/Kind field equal to the Kind. A qualifying line naming
# no probe CR is UNATTRIBUTED and voids reading 2 (it might be the answerable kind).
# ni_read <logtext> <spec: one "Kind=state=crname" per line, state True|False|other>
# -> lines: "kind<TAB>Kind<TAB>count<TAB>answerable|unanswerable|unknown",
#           "control<TAB>never<TAB>witherror<TAB>named<TAB>unattributed",
#           "COUNT<TAB>token", "ABSENT<TAB>token"
NI_NEEDLE="getting REST client info"
NI_TAB=$(printf '\t')
ni_read() {
  NI_SPEC="$2" NI_NEEDLE="$NI_NEEDLE" python3 -I -c '
import json, os, re, sys
needle = os.environ["NI_NEEDLE"]
kinds = []
for ln in os.environ["NI_SPEC"].splitlines():
    if not ln.strip():
        continue
    k, st, crn = (ln.split("=", 2) + ["", ""])[:3]
    kinds.append((k, "answerable" if st == "True" else "unanswerable" if st == "False" else "unknown", crn))
pats = {k: re.compile(r"(?<![A-Za-z0-9-])" + re.escape(crn) + r"(?![A-Za-z0-9-])") for k, _, crn in kinds if crn}
def strings(o):
    if isinstance(o, str):
        yield o
    elif isinstance(o, dict):
        for v in o.values():
            yield from strings(v)
    elif isinstance(o, list):
        for v in o:
            yield from strings(v)
never = witherr = named = unattr = 0
counts = {k: 0 for k, _, _ in kinds}
for raw in sys.stdin.read().splitlines():
    raw = raw.strip()
    if not raw.startswith("{"):
        continue
    try:
        d = json.loads(raw)
    except ValueError:
        continue
    if not isinstance(d, dict):
        continue
    msg = d.get("msg", d.get("message", ""))
    if not isinstance(msg, str) or "and never will" not in msg:
        continue
    never += 1
    err = d.get("error")
    if err is None or err == "" or err == {} or err == []:
        continue
    witherr += 1
    etxt = err if isinstance(err, str) else json.dumps(err)
    if needle not in etxt:
        continue
    named += 1
    vals = list(strings(d))
    kf = d.get("kind", d.get("Kind"))
    hit = False
    for k, _, _ in kinds:
        if (k in pats and any(pats[k].search(v) for v in vals)) or kf == k:
            counts[k] += 1
            hit = True
    if not hit:
        unattr += 1
for k, st, _ in kinds:
    print("kind\t%s\t%d\t%s" % (k, counts[k], st))
print("control\t%d\t%d\t%d\t%d" % (never, witherr, named, unattr))
if witherr == 0:
    print("COUNT\tVOID:no-and-never-will-line-carries-an-error-field(%d and-never-will lines)" % never)
    print("ABSENT\tVOID:no-and-never-will-line-carries-an-error-field(%d and-never-will lines)" % never)
    sys.exit(0)
print("COUNT\tOBSERVED:%d(%s)" % (named, ",".join("%s=%d" % (k, counts[k]) for k, _, _ in kinds)))
bad = [(k, counts[k]) for k, st, _ in kinds if st == "answerable" and counts[k] > 0]
unk = [k for k, st, _ in kinds if st == "unknown"]
nans = [k for k, st, _ in kinds if st == "answerable"]
if bad:
    print("ABSENT\tFINDING:ANSWERABLE-KIND-MARKED-UNANSWERABLE(%s)" % ",".join("%s=%d" % b for b in bad))
elif not nans:
    # EMPTY-POPULATION GUARD. The check is "no answerable kind may be marked unanswerable"; with
    # no answerable kind there is nothing it could have caught, so it was NOT performed. This is
    # VOID, never PASS and never "absent". (The derivation used to read the CR, which never
    # carries this condition, so the set was empty on every run: pass-by-construction closed.)
    print("ABSENT\tVOID:answerable-set-empty(answerable=0,unanswerable=%d,unknown=%d)-the-check-was-not-performed" % (
        sum(1 for _, st, _ in kinds if st == "unanswerable"), len(unk)))
elif unk:
    print("ABSENT\tVOID:no-ExistenceAnswerable-condition-on(%s)" % ",".join(unk))
elif unattr:
    print("ABSENT\tVOID:%d-qualifying-line(s)-name-no-probe-CR" % unattr)
else:
    print("ABSENT\tPASS:none-of(%s)-named" % ",".join(nans))
' <<<"$1"
}
# ni_line <crname> <JSON error value> -> one fixture log line (self-test only).
ni_line() { printf '{"level":"info","msg":"cannot determine creation result, and never will: x","name":"%s","error":%s}\n' "$1" "$2"; }
# ni_token <ni_read output> <COUNT|ABSENT> -> that reading's token.
ni_token() { printf '%s\n' "$1" | awk -F"$NI_TAB" -v w="$2" '$1==w {print $2; exit}'; }
# ni_rc <ABSENT token> -> 6 FINDING | 3 VOID | 0 PASS. The COUNT reading never sets an
# exit code; a control VOID reaches here because the ABSENT token carries it too.
ni_rc() { case "$1" in FINDING:*) printf 6 ;; PASS:*) printf 0 ;; *) printf 3 ;; esac; }
# ni_rd_answerability <RestDefinition list JSON> <Kind> -> True | False | absent | unreadable | no-restdefinition
# ExistenceAnswerable is a condition on the RestDefinition (oasgen-provider
# go/oasgen-provider/internal/controllers/restdefinition/unanswerable_existence.go: type declared :43,
# set :157 False / :176 True; existenceConditionFor takes the *RestDefinition*), NEVER on a generated
# kind's CR. Reading it off the CR is always "missing". The RestDefinition for a kind is the item
# whose spec.resource.kind equals it. Each non-True/False state is its own word:
#   absent             the RD is readable and carries no ExistenceAnswerable condition
#   unreadable         the list, the item or its status.conditions cannot be read as such
#   no-restdefinition  the list is readable but no RD has that kind (or more than one does)
ni_rd_answerability() {
  NI_KIND="$2" python3 -I -c '
import json, os, sys
try:
    d = json.load(sys.stdin)
    items = d.get("items") if isinstance(d, dict) else None
    if not isinstance(items, list):
        print("unreadable"); sys.exit(0)
    rds = [i for i in items if isinstance(i, dict) and ((i.get("spec") or {}).get("resource") or {}).get("kind") == os.environ["NI_KIND"]]
    if len(rds) != 1:
        print("no-restdefinition"); sys.exit(0)
    conds = (rds[0].get("status") or {}).get("conditions")
    if not isinstance(conds, list):
        print("unreadable"); sys.exit(0)
    c = [x for x in conds if isinstance(x, dict) and x.get("type") == "ExistenceAnswerable"]
    print(c[0].get("status") if c and c[0].get("status") in ("True", "False") else ("absent" if not c else "unreadable"))
except SystemExit:
    raise
except Exception:
    print("unreadable")
' <<<"$1"
}

# starting_debug <logtext> -> the `debug` value of each Starting line (true|false).
starting_debug() {
  local l v
  printf '%s\n' "$1" | awk 'index($0,"Starting") && index($0,"\"debug\"")' \
    | while IFS= read -r l; do v=$(kv debug "$l"); [ -z "$v" ] || printf '%s\n' "$v"; done
}

# DEBUG GATE. The chart has no dedicated debug key (rdc.env is the only channel and
# a typo'd key is silent), so the request proves nothing; Starting.'s `debug` is read.
PLACEHOLDER=placeholder
PLACEHOLDER_B64=$(printf '%s' "$PLACEHOLDER" | base64 | tr -d '\n')
# ONE trailing LF is accepted as the placeholder: `echo placeholder | kubectl create secret ... --from-file`
# or a hand-written `echo` stores "placeholder\n", the commonest artefact of making this Secret by hand, and
# refusing it is a false VOID that teaches people to route around the gate. NOTHING else is widened: CRLF,
# a second LF, leading/trailing space and any near-miss stay refused (self-test "token gate ..." arms).
PLACEHOLDER_NL_B64=$(printf '%s\n' "$PLACEHOLDER" | base64 | tr -d '\n')
# debug_gate <requested:true|empty> <starting debug values> <secret .data.token base64 | ABSENT | UNREADABLE>
#   -> PROCEED:<note> | VOID:<reason>
debug_gate() {
  local req="$1" vals="$2" sec="$3" v first="" on=0
  vals=$(printf '%s\n' "$vals" | sed '/^$/d')
  if [ -n "$vals" ]; then
    while IFS= read -r v; do
      case "$v" in true|false) ;; *) printf 'VOID:Starting printed debug=%s, which is not true/false' "$v"; return ;; esac
      if [ -z "$first" ]; then first="$v"
      elif [ "$v" != "$first" ]; then printf 'VOID:controllers disagree on debug (%s vs %s)' "$first" "$v"; return; fi
    done <<<"$vals"
    [ "$first" = true ] && on=1
  fi
  if [ "$req" = true ]; then
    [ -n "$vals" ] || { printf 'VOID:debug was requested but no Starting line carries a debug key, so the level in force is UNKNOWN'; return; }
    [ "$first" = true ] || { printf 'VOID:DEBUG NOT DELIVERED. Requested true but Starting reads debug=%s (a typo in the env key is silent)' "$first"; return; }
  fi
  if [ "$on" -eq 0 ]; then printf 'PROCEED:debug off (Starting reads debug=%s); the token check is skipped' "${first:-<no key>}"; return; fi
  case "$sec" in
    UNREADABLE) printf 'VOID:debug is ON (read back) and the token Secret could not be read, so it cannot be shown to be the placeholder'; return ;;
    ABSENT) printf 'PROCEED:debug ON (read back); no token Secret exists, this arm creates it as the placeholder' ;;
    "$PLACEHOLDER_B64"|"$PLACEHOLDER_NL_B64") printf 'PROCEED:debug ON (read back); the token Secret is exactly the placeholder' ;;
    *) printf 'VOID:debug is ON (read back) and the token Secret is NOT the placeholder. Refusing: debug logging against a real credential. Nothing was created.' ;;
  esac
}

# secret_state <kubectl rc> <json, empty if not found> -> ABSENT | UNREADABLE | <.data.token base64>
secret_state() {
  if [ "$1" -ne 0 ]; then printf UNREADABLE
  elif [ -z "$2" ]; then printf ABSENT
  else jq -r '.data.token // "UNREADABLE"' <<<"$2" 2>/dev/null || printf UNREADABLE; fi
}

# canary_verdict <total log lines> <lines containing the placeholder> -> CLEAN | FINDING:<n> | VOID:capture-empty
# A clean answer from an empty capture is the failure this guards: zero lines contain no token.
canary_verdict() {
  if [ "$1" -eq 0 ]; then printf 'VOID:capture-empty'
  elif [ "$2" -gt 0 ]; then printf 'FINDING:%s' "$2"
  else printf 'CLEAN'; fi
}
# canary_hits <logtext> -> count of lines containing the placeholder literally.
canary_hits() { printf '%s\n' "$1" | awk -v p="$PLACEHOLDER" 'index($0,p) {c++} END {print c+0}'; }

# ---- WIRING PROOF (test-only) ------------------------------------------------------
# The canary's exit-5 path is otherwise reachable by no offline arm. This lets ONE
# dispatch prove detection -> FINDING line -> exit 5 by pointing the scan at a string
# that is guaranteed to appear. It is built so it cannot be used to WEAKEN the canary:
#   * empty or unset means the TOKEN value, never "match nothing";
#   * a set target is scanned IN ADDITION to the token (a union), so a hit on either is a
#     FINDING and the real canary still runs inside the same pass;
#   * a wiring run has no CLEAN outcome at all: a target that never appears is
#     VOID:wiring-not-proved (exit 3), so no setting yields a clean-looking result;
#   * the run is marked, at start, at the canary and at the end, as not citable as clean.
# canary_target <env value> -> the string the wiring scan adds to the token scan.
canary_target() { if [ -n "$1" ]; then printf '%s' "$1"; else printf '%s' "$PLACEHOLDER"; fi; }
# canary_hits_any <logtext> <target> -> count of lines containing the target OR the token.
# ENVIRON, not -v: -v would interpret backslash escapes in an arbitrary target.
canary_hits_any() { printf '%s\n' "$1" | T="$2" P="$PLACEHOLDER" awk 'index($0,ENVIRON["T"]) || index($0,ENVIRON["P"]) {c++} END {print c+0}'; }
# wiring_verdict <total log lines> <hits> -> FINDING:<n> | VOID:capture-empty | VOID:wiring-not-proved
wiring_verdict() {
  if [ "$1" -eq 0 ]; then printf 'VOID:capture-empty'
  elif [ "$2" -gt 0 ]; then printf 'FINDING:%s' "$2"
  else printf 'VOID:wiring-not-proved'; fi
}
# wiring_job_rc <PROBE_CANARY_WIRING_TARGET> <probe exit> -> the JOB's exit code.
# A wiring proof that meets its expectation (exit 5) is a PASS, so the job is green and a
# deliberate dispatch does not redden main's status. Every other wiring outcome stays red:
# 3 not proved, 4 a higher-precedence finding masked it, and 0 is impossible by design, so
# it is mapped to 99 rather than passed through. Outside wiring mode nothing changes, so a
# real exit 5 (a credential finding) still fails the job.
wiring_job_rc() {
  if [ -z "$1" ]; then printf '%s' "$2"
  elif [ "$2" -eq 5 ]; then printf 0
  elif [ "$2" -eq 0 ]; then printf 99
  else printf '%s' "$2"; fi
}
wiring_banner() {
  printf '  ################################################################################\n'
  printf '  ## CANARY WIRING PROOF -- NOT A CLEAN CANARY. This run scans for a test target. ##\n'
  printf '  ## Do NOT cite it as evidence that no credential leaked: it can never say so.   ##\n'
  printf '  ## EXPECTED RESULT: probe exit 5; the JOB is then green = wiring proved.        ##\n'
  printf '  ## Exit 3 (VOID) here means the wiring was NOT proved. Exit 0 is impossible.     ##\n'
  printf '  ################################################################################\n'
}

# bound_gate <requested> <starting-values, one per line> -> PROCEED:<note> | VOID:<reason>
# THE PRECONDITION OF THE WHOLE ESCALATION READING. See the header: the knob is
# undocumented upstream, and a typo'd key or an unparseable value is invisible
# everywhere except the Starting line. Compared in SECONDS, so 60s == 1m0s.
# `requested` empty means "left unset", for which the only honest reading is 0s.
bound_gate() {
  local req="$1" vals="$2" v s first="" rs
  vals=$(printf '%s\n' "$vals" | sed '/^$/d')
  [ -n "$vals" ] || { printf 'VOID:no Starting line carried createOutcomeUnresolvedAfter, so the bound that is in force is UNKNOWN (oasgen < 1.4.0, or the controllers had not logged yet)'; return; }
  while IFS= read -r v; do
    s=$(dur_seconds "$v")
    [ "$s" != "?" ] || { printf 'VOID:Starting printed createOutcomeUnresolvedAfter=%s, which is not a plain h/m/s duration; the bound in force cannot be compared' "$v"; return; }
    if [ -z "$first" ]; then first="$s"
    elif [ "$s" != "$first" ]; then printf 'VOID:controllers disagree on createOutcomeUnresolvedAfter (%ss vs %ss), so no single bound is in force' "$first" "$s"; return; fi
  done <<<"$vals"
  v=$(printf '%s\n' "$vals" | sed -n '1p')
  if [ -z "$req" ]; then
    if [ "$first" = 0 ]; then printf 'PROCEED:requested nothing; Starting reads %s -> 0s means TAKE THE DEFAULT (%ss). That is correct and is NOT a finding' "$v" "$ESC_DEFAULT_BOUND"
    else printf 'VOID:requested NO bound but Starting reads %s; something else set it, so the bound is not the one this run was asked to test' "$v"; fi
    return
  fi
  rs=$(dur_seconds "$req")
  [ "$rs" != "?" ] || { printf 'VOID:the requested bound %s is not a plain h/m/s duration, so it cannot be compared with what Starting read' "$req"; return; }
  if [ "$rs" = "$first" ]; then printf 'PROCEED:requested %s, Starting reads %s (equal in seconds: %s)' "$req" "$v" "$rs"
  else printf 'VOID:BOUND NOT DELIVERED. Requested %s but Starting reads %s. A typo in the env key or an unparseable value silently yields the 15m default; any escalation reading at this window would be a clean negative that means NOTHING' "$req" "$v"; fi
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

  # THE ESCALATION CAPTURE. Log parsing, event counting and the per-CR judge.
  # Fixtures are JSON-shaped and logfmt-shaped lines; the real 1.4.0 line shape
  # is peer-reported, so the parser accepts both and the arms pin both.
  local LJ LF
  LJ='{"level":"info","message":"CreateOutcomeUnresolved","name":"og-probe-instance","pendingSince":"2026-11-30T10:00:00Z","pendingAge":"15m3s","bound":"15m0s"}'
  LF='INF escalating reason=CreateOutcomeUnresolved name=og-probe-computeflavor pendingSince=2026-11-30T10:00:05Z pendingAge=15m1s bound=15m0s'
  t "kv: JSON key" "15m3s" "$(kv pendingAge "$LJ")"
  t "kv: logfmt key" "15m1s" "$(kv pendingAge "$LF")"
  t "kv: a timestamp value keeps its colons" "2026-11-30T10:00:00Z" "$(kv pendingSince "$LJ")"
  t "kv: absent key is empty, not a neighbour's value" "" "$(kv nosuchkey "$LJ")"
  t "log: fields read per CR (JSON)" \
    'logLines=1 pendingSince=2026-11-30T10:00:00Z pendingAge=15m3s bound=15m0s' \
    "$(esc_log_summary "$LJ" og-probe-instance)"
  t "log: fields read per CR (logfmt), each CR its own line" \
    'logLines=1 pendingSince=2026-11-30T10:00:05Z pendingAge=15m1s bound=15m0s' \
    "$(esc_log_summary "$LJ"$'\n'"$LF" og-probe-computeflavor)"
  # THE PARSER MUST BE ABLE TO FAIL: no escalation line, no fabricated pendingAge.
  local NOESC
  NOESC='{"level":"info","message":"Starting.","createOutcomeUnresolvedAfter":"0s"}
{"level":"error","name":"og-probe-instance","message":"Ready=False reason CreateOutcomeUnknown; later CreateOutcomeUnresolved applies"}
{"level":"info","name":"og-probe-instance","pendingSince":"2026-11-30T10:00:00Z","message":"observe"}'
  t "log: NO escalation line -> n/a everywhere, no fabricated pendingAge" \
    'logLines=0 pendingSince=n/a pendingAge=n/a bound=n/a' "$(esc_log_summary "$NOESC" og-probe-instance)"
  t "log: empty log -> n/a" 'logLines=0 pendingSince=n/a pendingAge=n/a bound=n/a' "$(esc_log_summary '' og-probe-instance)"
  t "log: a message naming the reason (no pendingAge key) is NOT the transition line" 0 \
    "$(esc_log_summary "$NOESC" og-probe-instance | sed -E 's/^logLines=([0-9]+).*/\1/')"
  t "log: another CR's line is not this CR's" 'logLines=0 pendingSince=n/a pendingAge=n/a bound=n/a' \
    "$(esc_log_summary "$LJ" og-probe-computekeypair)"
  t "log: a CR whose name is a PREFIX of another's does not claim its line" 'logLines=0 pendingSince=n/a pendingAge=n/a bound=n/a' \
    "$(esc_log_summary '{"message":"CreateOutcomeUnresolved","name":"og-probe-ab","pendingAge":"16m"}' og-probe-a)"
  t "log: two escalation lines are counted as 2" 2 \
    "$(esc_log_summary "$LJ"$'\n'"$LJ" og-probe-instance | sed -E 's/^logLines=([0-9]+).*/\1/')"
  t "log: a line missing a key reports MISSING, not n/a" \
    'logLines=1 pendingSince=MISSING pendingAge=16m bound=MISSING' \
    "$(esc_log_summary '{"message":"CreateOutcomeUnresolved","name":"og-probe-instance","pendingAge":"16m"}' og-probe-instance)"
  t "log: escalation-shaped line naming no probe CR is counted unattributed" 1 \
    "$(esc_unattributed '{"message":"CreateOutcomeUnresolved","pendingAge":"16m"}'$'\n'"$LJ")"
  t "log: unattributed is 0 when every line names a probe CR" 0 "$(esc_unattributed "$LJ")"
  # PER-CR PROVIDER LOG LINES (unfiltered, name-only). Fixtures are deliberately
  # NOT escalation-shaped: the reader must not depend on any message or key.
  local CL CB
  CL='{"level":"info","msg":"reconciling","name":"og-probe-a"}
{"level":"info","msg":"checking existence","name":"og-probe-ab"}
plain text line mentioning og-probe-a at end og-probe-a
og-probe-a is first on this line
{"level":"debug","name":"og-probe-b","x":"og-probe-a-b"}'
  t "crlog: lines present for a CR (prefix-named CR's line excluded, either end)" "count=3" "$(crlog_report "$CL" og-probe-a 40 | sed -n 1p)"
  t "crlog: a line is printed verbatim under its count" '    | {"level":"info","msg":"checking existence","name":"og-probe-ab"}' \
    "$(crlog_report "$CL" og-probe-ab 40 | sed -n 2p)"
  t "crlog: no lines for a CR while others have lines -> count=0 and nothing else" "count=0" "$(crlog_report "$CL" og-probe-zzz 40)"
  t "crlog: PREFIX name does not claim the longer name's line" "count=1" "$(crlog_report "$CL" og-probe-b 40 | sed -n 1p)"
  t "crlog: a longer name does not claim the shorter's lines" "count=1" "$(crlog_report "$CL" og-probe-ab 40 | sed -n 1p)"
  t "crlog: a name followed by -suffix inside a value is not the CR" "0" "$(crlog_match 'x og-probe-a-b y' og-probe-a | wc -l | tr -d ' ')"
  t "crlog: total control counts non-empty lines" 5 "$(crlog_total "$CL")"
  t "crlog: total control is 0 for an empty log (the VOID case)" 0 "$(crlog_total '')"
  t "crlog: total control is 0 for a whitespace-only log" 0 "$(crlog_total $'\n  \n')"
  t "crlog: control line with a non-zero total carries no VOID" 0 "$(crlog_control 7 ns | grep -c VOID)"
  t "crlog: control line with a zero total is an explicit VOID" 1 "$(crlog_control 0 ns | grep -c 'VOID: the capture is empty')"
  t "crlog: a name PRECEDED by name characters is not the CR (x-og-probe-a)" 0 "$(crlog_match 'x-og-probe-a end' og-probe-a | wc -l | tr -d ' ')"
  t "crlog: a rejected first hit does not hide an exact second hit on the same line" 1 "$(crlog_match 'og-probe-ab then og-probe-a.' og-probe-a | wc -l | tr -d ' ')"
  CB=$(for i in $(seq 1 45); do printf '{"name":"og-probe-a","i":%s}\n' "$i"; done)
  t "crlog: past the cap, count is the MATCHED total" "count=45" "$(crlog_report "$CB" og-probe-a 40 | sed -n 1p)"
  t "crlog: past the cap, exactly cap lines are printed" 40 "$(crlog_report "$CB" og-probe-a 40 | grep -c '^    | ')"
  t "crlog: past the cap, the marker names the remainder" "    [truncated 5 lines]" "$(crlog_report "$CB" og-probe-a 40 | grep -F '[truncated')"
  t "crlog: at the cap there is NO truncation marker" 0 "$(crlog_report "$CB" og-probe-a 45 | grep -cF '[truncated')"
  t "crlog: an over-long line is cut and says so" "yes" \
    "$(crlog_report "$(printf '{"name":"og-probe-a","p":"%s"}' "$(head -c 1500 /dev/zero | tr '\0' x)")" og-probe-a 40 | grep -qF '[line cut]' && echo yes || echo no)"
  # DEBUG GATE and CREDENTIAL CANARY. Real Starting shape: debug is a JSON boolean.
  local SD0 SD1
  SD0='{"level":"info","message":"Starting.","createOutcomeUnresolvedAfter":0,"workers":5,"debug":false,"prettyJSONDebug":false}'
  SD1='{"level":"info","message":"Starting.","createOutcomeUnresolvedAfter":0,"workers":5,"debug":true,"prettyJSONDebug":false}'
  t "debug: read back false" false "$(starting_debug "$SD0")"
  t "debug: read back true" true "$(starting_debug "$SD1")"
  t "debug: prettyJSONDebug is not the debug key" "" "$(starting_debug '{"message":"Starting.","prettyJSONDebug":true,"debug_x":true}')"
  t "debug: the key outside a Starting line is not read" "" "$(starting_debug '{"message":"x","debug":true}')"
  t "debug gate: requested, read back true, token = placeholder -> PROCEED" PROCEED "$(debug_gate true true "$PLACEHOLDER_B64" | cut -d: -f1)"
  t "debug gate: requested, read back true, token ABSENT (arm creates it) -> PROCEED" PROCEED "$(debug_gate true true ABSENT | cut -d: -f1)"
  t "debug gate: requested, read back true, any other token -> VOID" VOID "$(debug_gate true true "$(printf realtoken | base64)" | cut -d: -f1)"
  t "debug gate: that VOID says Nothing was created" 1 "$(debug_gate true true "$(printf realtoken | base64)" | grep -c 'NOT the placeholder')"
  t "debug gate: a token that merely CONTAINS the placeholder is not the placeholder" VOID "$(debug_gate true true "$(printf 'placeholder2' | base64)" | cut -d: -f1)"
  t "debug gate: requested, read back true, token unreadable -> VOID" VOID "$(debug_gate true true UNREADABLE | cut -d: -f1)"
  t "debug gate: requested but Starting reads false -> VOID not delivered" VOID "$(debug_gate true false "$PLACEHOLDER_B64" | cut -d: -f1)"
  t "debug gate: ... and says NOT DELIVERED" 1 "$(debug_gate true false "$PLACEHOLDER_B64" | grep -c 'DEBUG NOT DELIVERED')"
  t "debug gate: requested but no Starting debug key -> VOID" VOID "$(debug_gate true '' "$PLACEHOLDER_B64" | cut -d: -f1)"
  t "debug gate: controllers disagree -> VOID" VOID "$(debug_gate true $'true\nfalse' "$PLACEHOLDER_B64" | cut -d: -f1)"
  t "debug gate: OFF requested, read back false, REAL token -> PROCEED (check skipped entirely)" PROCEED "$(debug_gate '' false "$(printf realtoken | base64)" | cut -d: -f1)"
  t "debug gate: OFF, token unreadable -> PROCEED (skipped, run unaffected)" PROCEED "$(debug_gate '' false UNREADABLE | cut -d: -f1)"
  t "debug gate: OFF, pre-1.4.0 Starting has no debug key -> PROCEED" PROCEED "$(debug_gate '' '' "$PLACEHOLDER_B64" | cut -d: -f1)"
  t "debug gate: NOT requested but read back TRUE and real token -> VOID (debug set by other means)" VOID "$(debug_gate '' true "$(printf realtoken | base64)" | cut -d: -f1)"
  t "debug gate: NOT requested but read back TRUE and placeholder -> PROCEED" PROCEED "$(debug_gate '' true "$PLACEHOLDER_B64" | cut -d: -f1)"
  # shellcheck disable=SC2016  # the pattern is literal text, not an expansion
  t "debug gate: the placeholder constant is the one the Secret is created with" 1 "$(grep -c -- '--from-literal=token=\$PLACEHOLDER' "${BASH_SOURCE[0]}")"
  t "secret_state: kubectl failed -> UNREADABLE" UNREADABLE "$(secret_state 1 '')"
  t "secret_state: not found (empty, rc 0) -> ABSENT" ABSENT "$(secret_state 0 '')"
  t "secret_state: present -> its base64 token" "$PLACEHOLDER_B64" "$(secret_state 0 "{\"data\":{\"token\":\"$PLACEHOLDER_B64\"}}")"
  t "secret_state: present but no token key -> UNREADABLE, never ABSENT" UNREADABLE "$(secret_state 0 '{"data":{"other":"eA=="}}')"
  t "secret_state: non-JSON -> UNREADABLE" UNREADABLE "$(secret_state 0 'garbage')"
  # TOKEN GATE, byte-exact semantics, driven through the REAL chain (secret_state on Secret JSON -> debug_gate).
  # Fixtures are placeholder-shaped literals only. kubectl returns .data.token as base64 of the stored bytes
  # and jq -r adds only a LF that $(...) strips, so the gate sees the stored bytes exactly: nothing upstream
  # of the comparison trims or adds whitespace.
  tg() { local b; b=$(printf '%s' "$1" | base64 | tr -d '\n'); "${2:-debug_gate}" true true "$(secret_state 0 "{\"data\":{\"token\":\"$b\"}}")" | cut -d: -f1; }
  t "token gate: 'placeholder' -> PROCEED" PROCEED "$(tg placeholder)"
  t "token gate: 'placeholder\\n' (echo) -> PROCEED, a false VOID teaches people to route around the gate" PROCEED "$(tg $'placeholder\n')"
  t "token gate: 'placeholder\\r\\n' (CRLF) -> VOID" VOID "$(tg $'placeholder\r\n')"
  t "token gate: 'placeholder\\n\\n' (two LF) -> VOID, only ONE LF is tolerated" VOID "$(tg $'placeholder\n\n')"
  t "token gate: 'placeholder ' (trailing space) -> VOID" VOID "$(tg 'placeholder ')"
  t "token gate: ' placeholder' (leading space) -> VOID" VOID "$(tg ' placeholder')"
  t "token gate: '\\nplaceholder' (leading LF) -> VOID" VOID "$(tg $'\nplaceholder')"
  t "token gate: 'place holder' (internal space) -> VOID" VOID "$(tg 'place holder')"
  t "token gate: 'placeholderX' (near-miss) -> VOID" VOID "$(tg placeholderX)"
  t "token gate: '' (empty) -> VOID" VOID "$(tg '')"
  t "token gate: absent Secret -> PROCEED" PROCEED "$(debug_gate true true "$(secret_state 0 '')" | cut -d: -f1)"
  # MUTATION PROOF ("token gate mutation"): replace the accepting comparison with a catch-all in a throwaway
  # copy of debug_gate. The mutant must ACCEPT every must-refuse fixture while the real function refuses
  # them, so the gate is known to be able to refuse. The arm first proves the mutation APPLIED (the text
  # changed) and that the mutant accepts a control that the real gate also accepts, so a no-op sed cannot pass.
  local MUT_SRC MUT_ORIG
  MUT_ORIG=$(declare -f debug_gate)
  # shellcheck disable=SC2016  # a pattern matched against debug_gate's own SOURCE TEXT as declare -f prints it; expanding $PLACEHOLDER_* would make it match nothing and the mutation would not apply
  MUT_SRC=${MUT_ORIG//'"$PLACEHOLDER_B64" | "$PLACEHOLDER_NL_B64")'/'*)'}  # declare -f re-spaces the | alternation
  t "token gate mutation: the mutation APPLIED (function text changed)" differ "$([ "$MUT_SRC" != "$MUT_ORIG" ] && echo differ || echo same)"
  t "token gate mutation: the mutant has no PLACEHOLDER comparison left" 0 "$(printf '%s\n' "$MUT_SRC" | grep -c 'PLACEHOLDER_B64')"
  eval "${MUT_SRC/debug_gate/debug_gate_mut}"
  t "token gate mutation: mutant accepts the control 'placeholder'" PROCEED "$(tg placeholder debug_gate_mut)"
  local mf
  for mf in placeholderX 'placeholder ' ' placeholder' $'placeholder\r\n' $'placeholder\n\n' ''; do
    t "token gate mutation: mutant ACCEPTS '$(printf '%s' "$mf" | od -An -c | tr -s ' ' | tr -d '\n')' (real gate refuses it above)" PROCEED "$(tg "$mf" debug_gate_mut)"
    t "token gate mutation: real gate REFUSES the same '$(printf '%s' "$mf" | od -An -c | tr -s ' ' | tr -d '\n')'" VOID "$(tg "$mf")"
  done
  unset -f debug_gate_mut
  t "canary: a log containing the placeholder -> FINDING" FINDING:1 "$(canary_verdict 5 "$(canary_hits $'a\nAuthorization: placeholder\nb')")"
  t "canary: a log without it -> CLEAN" CLEAN "$(canary_verdict 3 "$(canary_hits $'a\nb\nc')")"
  t "canary: an EMPTY capture is VOID, never CLEAN" VOID:capture-empty "$(canary_verdict "$(crlog_total '')" "$(canary_hits '')")"
  t "canary: empty capture with a (impossible) hit count still VOIDs" VOID:capture-empty "$(canary_verdict 0 3)"
  t "canary: counts every line, not once" 2 "$(canary_hits $'x-auth placeholder\nok\nplaceholder again')"
  t "wiring target: unset is the token value" "$PLACEHOLDER" "$(canary_target "${UNSET_WIRING_PROBE:-}")"
  t "wiring target: empty-but-present is the token value, never match-nothing" "$PLACEHOLDER" "$(canary_target '')"
  t "wiring target: set is exactly that value" "Starting." "$(canary_target 'Starting.')"
  t "wiring hits: counts the target" 1 "$(canary_hits_any $'a\nStarting. x\nb' 'Starting.')"
  t "wiring hits: ALSO counts the token (union, the real canary still runs)" 1 "$(canary_hits_any $'a\nAuth: placeholder\nb' 'Starting.')"
  t "wiring hits: a line with both counts once" 1 "$(canary_hits_any $'Starting. placeholder\nb' 'Starting.')"
  t "wiring hits: a backslash in the target is literal, not an escape" 1 "$(canary_hits_any $'a\\nb\nc' 'a\nb')"
  t "wiring verdict: a hit is a FINDING" FINDING:2 "$(wiring_verdict 9 2)"
  t "wiring verdict: NO hit is VOID, never CLEAN (a target that never appears cannot weaken it)" VOID:wiring-not-proved "$(wiring_verdict 9 0)"
  t "wiring verdict: an empty capture is VOID" VOID:capture-empty "$(wiring_verdict 0 0)"
  t "wiring verdict: no input yields CLEAN" 0 "$(for a in '0 0' '9 0' '9 1' '0 3'; do wiring_verdict "${a% *}" "${a#* }"; done | grep -c '^CLEAN')"
  t "job rc: wiring + 5 -> 0 (green, the expected outcome)" 0 "$(wiring_job_rc Starting. 5)"
  t "job rc: wiring + 3 -> 3 (not proved stays red)" 3 "$(wiring_job_rc Starting. 3)"
  t "job rc: wiring + 4 -> 4 (a masking finding stays red)" 4 "$(wiring_job_rc Starting. 4)"
  t "job rc: wiring + 1 -> 1" 1 "$(wiring_job_rc Starting. 1)"
  t "job rc: wiring + 0 -> 99 (impossible outcome fails loudly, never green)" 99 "$(wiring_job_rc Starting. 0)"
  t "job rc: NOT wiring + 5 -> 5 (a real credential finding must stay red)" 5 "$(wiring_job_rc '' 5)"
  t "job rc: NOT wiring + 0/1/3/4 unchanged" "0 1 3 4" "$(for r in 0 1 3 4; do printf '%s ' "$(wiring_job_rc '' $r)"; done | sed 's/ $//')"
  # shellcheck disable=SC2016  # the pattern is a literal workflow line, deliberately unexpanded
  t "job rc: the workflow's last step exits through --job-rc" 1 "$(grep -c -e '--job-rc "\$PROBE_CANARY_WIRING_TARGET" "\$rc"' "$(dirname "${BASH_SOURCE[0]}")/../.github/workflows/observed-generation-arm.yaml")"
  t "wiring banner: says it is a wiring proof" 1 "$(wiring_banner | grep -c 'CANARY WIRING PROOF')"
  t "wiring banner: says it is NOT a clean canary" 1 "$(wiring_banner | grep -c 'NOT A CLEAN CANARY')"
  t "wiring banner: states exit 5 is expected" 1 "$(wiring_banner | grep -c 'EXPECTED RESULT: probe exit 5')"
  t "wiring banner: states exit 0 is impossible" 1 "$(wiring_banner | grep -c 'Exit 0 is impossible')"
  # Source-shape arms: the marker is called at start, at the canary and at the end, each under [ -n "$WIRE" ].
  t "wiring: banner is called at exactly the 3 sites" 3 "$(grep -c '^ *wiring_banner$' "${BASH_SOURCE[0]}")"
  t "wiring: every call site sits under an [ -n \"\$WIRE\" ] guard" 3 "$(grep -B3 '^ *wiring_banner$' "${BASH_SOURCE[0]}" | grep -c "if \[ -n \"\\\$WIRE\" \]")"
  t "wiring: debug off in wiring mode is VOID, not skipped" 1 "$(grep -c 'CANARY=VOID:wiring-debu[g]-off' "${BASH_SOURCE[0]}")"
  t "wiring: the start-of-run marker announces the request" 1 "$(grep -c 'say "CANARY WIRING PROOF reques[t]ed' "${BASH_SOURCE[0]}")"
  t "wiring: the final result line is printed" 1 "$(grep -c 'WIRING PROOF result: exi[t] %s' "${BASH_SOURCE[0]}")"
  t "Starting: 0s is read as 0s" 0s "$(starting_values "$NOESC")"
  t "Starting: explicit value" "20m" "$(starting_values '{"message":"Starting.","createOutcomeUnresolvedAfter":"20m"}')"
  t "Starting: a Starting line WITHOUT the key yields nothing (pre-1.4.0 or unreadable)" "" \
    "$(starting_values '{"message":"Starting.","resync":"3m"}')"
  t "Starting: the key outside a Starting line is not read" "" "$(starting_values '{"createOutcomeUnresolvedAfter":"1m"}')"
  t "dur: 15m" 900 "$(dur_seconds 15m)"
  t "dur: 1h2m3s" 3723 "$(dur_seconds 1h2m3s)"
  t "dur: 0s" 0 "$(dur_seconds 0s)"
  t "dur: garbage" '?' "$(dur_seconds '15 minutes')"
  t "bound: 0s takes the default" 900 "$(esc_bound 0s)"
  t "bound: empty takes the default" 900 "$(esc_bound '')"
  t "bound: explicit 20m" 1200 "$(esc_bound 20m)"
  t "bound: unparseable is ?" '?' "$(esc_bound weird)"
  t "age: 1100 vs 900 is within (last pass is 1080, plus slack 30)" within "$(esc_age_class 1100 900)"
  t "age: 1111 vs 900 is past" past "$(esc_age_class 1111 900)"
  t "age: unknown marker age is ?" '?' "$(esc_age_class '?' 900)"
  t "marker age: epoch" 100 "$(marker_age '{"metadata":{"annotations":{"krateo.io/external-create-pending":"1000"}}}' 1100)"
  t "marker age: RFC3339" 60 "$(marker_age '{"metadata":{"annotations":{"krateo.io/external-create-pending":"2026-01-01T00:00:00Z"}}}' 1767225660)"
  t "marker age: garbage value is ?" '?' "$(marker_age '{"metadata":{"annotations":{"krateo.io/external-create-pending":"soon"}}}' 1100)"
  t "marker age: no marker is ?" '?' "$(marker_age '{"metadata":{"annotations":{}}}' 1100)"

  # EVENTS. Reason and involvedObject.name only; count is summed.
  local EV
  EV='{"items":[
   {"involvedObject":{"name":"og-probe-instance"},"reason":"CreateOutcomeUnresolved","type":"Warning","count":1,"message":"x"},
   {"involvedObject":{"name":"og-probe-computeflavor"},"reason":"CreateOutcomeUnresolved","type":"Warning","count":2,"message":"y [truncated…]"},
   {"involvedObject":{"name":"og-probe-computekeypair"},"reason":"CreateOutcomeUnresolved","type":"Normal","message":"z"},
   {"involvedObject":{"name":"og-probe-computequota"},"reason":"ReconcileError","type":"Warning","message":"names CreateOutcomeUnresolved in text"}]}'
  t "events: one Warning" 'reasonEvents=1 warning=1 nonWarning=0 truncated=0 anyReasonForCR=1' "$(events_summary "$EV" og-probe-instance)"
  t "events: an aggregated count=2 is TWO emissions, and [truncated is seen" \
    'reasonEvents=2 warning=2 nonWarning=0 truncated=1 anyReasonForCR=1' "$(events_summary "$EV" og-probe-computeflavor)"
  t "events: a Normal-typed one is nonWarning (count defaults to 1)" \
    'reasonEvents=1 warning=0 nonWarning=1 truncated=0 anyReasonForCR=1' "$(events_summary "$EV" og-probe-computekeypair)"
  t "events: a MESSAGE naming the reason is not the reason" \
    'reasonEvents=0 warning=0 nonWarning=0 truncated=0 anyReasonForCR=1' "$(events_summary "$EV" og-probe-computequota)"
  t "events: a CR with no events reads zero, not unreadable" \
    'reasonEvents=0 warning=0 nonWarning=0 truncated=0 anyReasonForCR=0' "$(events_summary "$EV" og-probe-computeaggregate)"
  t "events: non-JSON is unreadable" unreadable "$(events_summary 'Error from server' og-probe-instance)"
  t "events: JSON without items is unreadable" unreadable "$(events_summary '{"kind":"Status"}' og-probe-instance)"

  # THE JUDGE: the negative control is an ASSERTION that can PASS or FIND.
  t "judge: unmarked, nothing logged or evented, capture readable -> PASS" PASS:control-held "$(esc_judge false 0 0 0 1 1 past)"
  t "judge: unmarked CR escalated in the log -> FINDING" 'FINDING:UNMARKED-ESCALATED(log=1,events=0)' "$(esc_judge false 1 0 0 1 1 past)"
  t "judge: unmarked CR escalated as an event -> FINDING" 'FINDING:UNMARKED-ESCALATED(log=0,events=1)' "$(esc_judge false 0 1 0 1 1 past)"
  t "judge: unmarked, logs unreadable -> VOID, never PASS" VOID:control-not-readable "$(esc_judge false 0 0 0 0 1 past)"
  t "judge: unmarked, events unreadable -> VOID, never PASS" VOID:control-not-readable "$(esc_judge false 0 '?' 0 1 0 past)"
  t "judge: marked, one log line and one Warning -> PASS" PASS:fired-once "$(esc_judge true 1 1 0 1 1 past)"
  t "judge: marked, 2 log lines -> DUPLICATE finding" 'FINDING:DUPLICATE(log=2,events=1)' "$(esc_judge true 2 1 0 1 1 past)"
  t "judge: marked, 2 events -> DUPLICATE finding" 'FINDING:DUPLICATE(log=1,events=2)' "$(esc_judge true 1 2 0 1 1 past)"
  t "judge: marked, a non-Warning event -> finding" 'FINDING:EVENT-NOT-WARNING(1)' "$(esc_judge true 1 1 1 1 1 past)"
  t "judge: marked, log without event -> finding" FINDING:LOG-WITHOUT-EVENT "$(esc_judge true 1 0 0 1 1 past)"
  t "judge: marked, event without log -> finding" FINDING:EVENT-WITHOUT-LOG "$(esc_judge true 0 1 0 1 1 past)"
  t "judge: marked, event but logs not attributable -> VOID, not a mismatch" VOID:capture-not-readable "$(esc_judge true 0 1 0 0 1 past)"
  t "judge: marked, nothing, readable, PAST the bound -> NOT-FIRED finding" FINDING:NOT-FIRED-PAST-BOUND "$(esc_judge true 0 0 0 1 1 past incomplete)"
  t "judge: marked, nothing, window still SHORT -> VOID (a timeout/short window is not 'did not fire')" \
    'VOID:window-short(marker younger than bound+resync)' "$(esc_judge true 0 0 0 1 1 within)"
  t "judge: case 1 (marked, past, 'and never will') -> UNREACHABLE" UNREACHABLE:NO-ANSWERABLE-EXISTENCE "$(esc_judge true 0 0 0 1 1 past unanswerable)"
  t "judge: case 1 is NOT reported as a FINDING" 0 "$(esc_judge true 0 0 0 1 1 past unanswerable | grep -c '^FINDING' || true)"
  t "judge: case 2 (marked, past, 'checked again') -> FINDING, can still fail" FINDING:NOT-FIRED-PAST-BOUND "$(esc_judge true 0 0 0 1 1 past incomplete)"
  t "judge: case 3 (marked, past, unrecognised message) -> VOID" 'VOID:condition-message-unrecognised(other)' "$(esc_judge true 0 0 0 1 1 past other)"
  t "judge: past, message unreadable -> VOID, never a finding" 'VOID:condition-message-unrecognised(unreadable)' "$(esc_judge true 0 0 0 1 1 past unreadable)"
  t "judge: past, no msgclass supplied -> VOID, never a finding" 'VOID:condition-message-unrecognised(unset)' "$(esc_judge true 0 0 0 1 1 past)"
  t "judge: 'and never will' but UNMARKED is not case 1" PASS:control-held "$(esc_judge false 0 0 0 1 1 past unanswerable)"
  t "judge: 'and never will' but UNMARKED and escalated is still a FINDING" 'FINDING:UNMARKED-ESCALATED(log=1,events=0)' "$(esc_judge false 1 0 0 1 1 past unanswerable)"
  t "judge: 'and never will' marked but WITHIN the bound is not case 1" 'VOID:window-short(marker younger than bound+resync)' "$(esc_judge true 0 0 0 1 1 within unanswerable)"
  t "judge: 'and never will' marked, age unknown is not case 1" VOID:marker-age-unknown "$(esc_judge true 0 0 0 1 1 '?' unanswerable)"
  t "judge: 'and never will' marked past, capture unreadable is not case 1" VOID:capture-not-readable "$(esc_judge true 0 0 0 0 1 past unanswerable)"
  t "judge: 'and never will' but it DID fire twice is still a DUPLICATE" 'FINDING:DUPLICATE(log=2,events=2)' "$(esc_judge true 2 2 0 1 1 past unanswerable)"
  t "msg_class: worker.go:126 text -> unanswerable" unanswerable "$(msg_class 'cannot determine creation result, and never will: the existence check can never answer')"
  t "msg_class: worker.go:113 text -> incomplete" incomplete "$(msg_class 'cannot determine creation result; the existence check is checked again on every resync')"
  t "msg_class: unrelated text -> other" other "$(msg_class 'something else entirely')"
  t "msg_class: BOTH substrings is ambiguous -> other" other "$(msg_class 'and never will ... checked again on every resync')"
  t "msg_class: recovery-instruction text alone is not case 1" other "$(msg_class 'remove the krateo.io/external-create-pending annotation after verifying by hand')"
  t "msg_class: empty / none / unreadable -> unreadable" "unreadable unreadable unreadable" "$(msg_class '') $(msg_class none) $(msg_class unreadable)"
  t "judge: marked, nothing, age unknown -> VOID" VOID:marker-age-unknown "$(esc_judge true 0 0 0 1 1 '?')"
  t "judge: marked, nothing, capture unreadable -> VOID even past the bound" VOID:capture-not-readable "$(esc_judge true 0 0 0 0 1 past)"
  t "judge: marker unreadable -> VOID" VOID:marker-unreadable "$(esc_judge '?' 0 0 0 1 1 past)"

  # THE ERROR-FIELD READING. Fixtures are real-shape JSON log lines. The arm that proves
  # the must-be-absent check CAN FAIL is "answerable kind + 'getting REST client info'
  # -> FINDING"; its twin with the kind unanswerable must NOT, so the two differ ONLY in
  # the cluster-derived state.
  local NI_A NI_U NI_SPEC_BOTH NI_REST NI_FIND NI_OTHER
  NI_A=og-probe-computevolumeattachment; NI_U=og-probe-instance
  NI_SPEC_BOTH=$'Instance=False=og-probe-instance\nComputeVolumeAttachment=True=og-probe-computevolumeattachment'
  NI_REST='"getting REST client info: no secret"'
  NI_FIND='"existence check: this kind declares no findby verb, so existence cannot be read"'
  NI_OTHER='"making request: Get https://nova.invalid"'
  t "ni: unanswerable kind + 'getting REST client info' -> COUNTED, observation only" \
    "OBSERVED:1(Instance=1,ComputeVolumeAttachment=0)" \
    "$(ni_token "$(ni_read "$(ni_line "$NI_U" "$NI_REST")"$'\n'"$(ni_line "$NI_A" "$NI_FIND")" "$NI_SPEC_BOTH")" COUNT)"
  t "ni: ... and that is NOT a finding (must-be-absent PASS, exit 0)" "PASS:none-of(ComputeVolumeAttachment)-named 0" \
    "$(r=$(ni_read "$(ni_line "$NI_U" "$NI_REST")"$'\n'"$(ni_line "$NI_A" "$NI_FIND")" "$NI_SPEC_BOTH"); a=$(ni_token "$r" ABSENT); printf '%s %s' "$a" "$(ni_rc "$a")")"
  t "ni: ANSWERABLE kind + 'getting REST client info' -> FINDING, exit 6 (the arm that proves the check can fail)" \
    "FINDING:ANSWERABLE-KIND-MARKED-UNANSWERABLE(ComputeVolumeAttachment=1) 6" \
    "$(r=$(ni_read "$(ni_line "$NI_A" "$NI_REST")"$'\n'"$(ni_line "$NI_U" "$NI_FIND")" "$NI_SPEC_BOTH"); a=$(ni_token "$r" ABSENT); printf '%s %s' "$a" "$(ni_rc "$a")")"
  t "ni: the finding is its own verdict, never the escalation's NOT-FIRED-PAST-BOUND" 0 \
    "$(ni_token "$(ni_read "$(ni_line "$NI_A" "$NI_REST")"$'\n'"$(ni_line "$NI_U" "$NI_FIND")" "$NI_SPEC_BOTH")" ABSENT | grep -c 'NOT-FIRED' || true)"
  t "ni: same line, state flipped (VolumeAttachment False, Instance True) -> the finding disappears (state is what discriminates)" "PASS" \
    "$(ni_token "$(ni_read "$(ni_line "$NI_A" "$NI_REST")"$'\n'"$(ni_line "$NI_U" "$NI_FIND")" $'Instance=True=og-probe-instance\nComputeVolumeAttachment=False=og-probe-computevolumeattachment')" ABSENT | cut -d: -f1)"
  t "ni: answerable kind with an error naming SOMETHING ELSE -> NOT a finding (specific to this error)" "PASS" \
    "$(ni_token "$(ni_read "$(ni_line "$NI_A" "$NI_OTHER")"$'\n'"$(ni_line "$NI_U" "$NI_REST")" "$NI_SPEC_BOTH")" ABSENT | cut -d: -f1)"
  t "ni: zero 'and never will' lines -> VOID for BOTH readings, never 0" "VOID VOID" \
    "$(r=$(ni_read '{"level":"info","msg":"Starting."}' "$NI_SPEC_BOTH"); printf '%s %s' "$(ni_token "$r" COUNT | cut -d: -f1)" "$(ni_token "$r" ABSENT | cut -d: -f1)")"
  t "ni: 'and never will' lines but NONE carries an error field -> VOID for both (the control)" "VOID VOID" \
    "$(r=$(ni_read '{"msg":"cannot determine creation result, and never will: x","name":"og-probe-instance"}' "$NI_SPEC_BOTH"); printf '%s %s' "$(ni_token "$r" COUNT | cut -d: -f1)" "$(ni_token "$r" ABSENT | cut -d: -f1)")"
  t "ni: an EMPTY error field does not satisfy the control" VOID \
    "$(ni_token "$(ni_read "$(ni_line "$NI_U" '""')" "$NI_SPEC_BOTH")" ABSENT | cut -d: -f1)"
  t "ni: a lone line WITH an error field (any content) satisfies the control: count 0 is a readable 0" "OBSERVED:0(Instance=0,ComputeVolumeAttachment=0)" \
    "$(ni_token "$(ni_read "$(ni_line "$NI_U" "$NI_FIND")" "$NI_SPEC_BOTH")" COUNT)"
  t "ni: CR with NO ExistenceAnswerable condition -> VOID for that CR (neither answerable nor unanswerable)" \
    "VOID:no-ExistenceAnswerable-condition-on(ComputeVolumeAttachment)" \
    "$(ni_token "$(ni_read "$(ni_line "$NI_U" "$NI_FIND")" $'Instance=True=og-probe-instance\nComputeVolumeAttachment=missing=og-probe-computevolumeattachment')" ABSENT)"
  t "ni: ... and a finding still outranks that VOID" "FINDING" \
    "$(ni_token "$(ni_read "$(ni_line "$NI_A" "$NI_REST")" $'Instance=missing=og-probe-instance\nComputeVolumeAttachment=True=og-probe-computevolumeattachment')" ABSENT | cut -d: -f1)"
  t "ni: no kind reports ExistenceAnswerable=True -> VOID (nothing could have failed), not PASS" "VOID" \
    "$(ni_token "$(ni_read "$(ni_line "$NI_U" "$NI_FIND")" 'Instance=False=og-probe-instance')" ABSENT | cut -d: -f1)"
  t "ni: a qualifying line naming no probe CR -> VOID for reading 2 (it may be the answerable kind)" "VOID" \
    "$(ni_token "$(ni_read "$(ni_line og-other "$NI_REST")"$'\n'"$(ni_line "$NI_U" "$NI_FIND")" "$NI_SPEC_BOTH")" ABSENT | cut -d: -f1)"
  t "ni: CR name is matched bounded: og-probe-instancex is NOT counted for Instance (it is unattributed)" "OBSERVED:1(Instance=0,ComputeVolumeAttachment=0)" \
    "$(ni_token "$(ni_read "$(ni_line og-probe-instancex "$NI_REST")"$'\n'"$(ni_line "$NI_U" "$NI_FIND")" "$NI_SPEC_BOTH")" COUNT)"
  t "ni: attribution by a kind field when no CR name is present" "FINDING" \
    "$(ni_token "$(ni_read '{"msg":"cannot determine creation result, and never will: x","kind":"ComputeVolumeAttachment","error":"getting REST client info: x"}' "$NI_SPEC_BOTH")" ABSENT | cut -d: -f1)"
  t "ni: non-JSON noise and 'message' key are handled" "OBSERVED:1(Instance=1,ComputeVolumeAttachment=0)" \
    "$(ni_token "$(ni_read $'E1129 klog line\n{"message":"x, and never will: y","name":"og-probe-instance","error":"getting REST client info"}' "$NI_SPEC_BOTH")" COUNT)"
  t "ni: COUNT and ABSENT stay distinct tokens (OBSERVED vs PASS/FINDING/VOID)" "OBSERVED PASS" \
    "$(r=$(ni_read "$(ni_line "$NI_U" "$NI_REST")" "$NI_SPEC_BOTH"); printf '%s %s' "$(ni_token "$r" COUNT | cut -d: -f1)" "$(ni_token "$r" ABSENT | cut -d: -f1)")"
  t "ni_rc: FINDING 6, PASS 0, VOID 3, anything else 3" "6 0 3 3" "$(ni_rc FINDING:x) $(ni_rc PASS:x) $(ni_rc VOID:x) $(ni_rc '')"
  # ERROR 2: ExistenceAnswerable is read from the RESTDEFINITION for the kind, never from the CR.
  RDJ() { printf '{"items":[{"spec":{"resource":{"kind":"ComputeVolumeAttachment"}},"status":{"conditions":%s}}]}' "$1"; }
  t "ni_rd_answerability: RD condition True" True \
    "$(ni_rd_answerability "$(RDJ '[{"type":"ExistenceAnswerable","status":"True"}]')" ComputeVolumeAttachment)"
  t "ni_rd_answerability: RD condition False" False \
    "$(ni_rd_answerability "$(RDJ '[{"type":"ExistenceAnswerable","status":"False"}]')" ComputeVolumeAttachment)"
  t "ni_rd_answerability: RD readable, condition ABSENT" absent \
    "$(ni_rd_answerability "$(RDJ '[{"type":"Ready","status":"True"}]')" ComputeVolumeAttachment)"
  t "ni_rd_answerability: RD status.conditions UNREADABLE (not a list)" unreadable \
    "$(ni_rd_answerability "$(RDJ '"x"')" ComputeVolumeAttachment)"
  t "ni_rd_answerability: the list itself is garbage / empty -> unreadable" "unreadable unreadable" \
    "$(ni_rd_answerability 'nope' ComputeVolumeAttachment) $(ni_rd_answerability '' ComputeVolumeAttachment)"
  t "ni_rd_answerability: no RD for that kind -> no-restdefinition" no-restdefinition \
    "$(ni_rd_answerability "$(RDJ '[{"type":"ExistenceAnswerable","status":"True"}]')" Instance)"
  t "ni_rd_answerability: a status other than True/False on the condition is unreadable, not a state" unreadable \
    "$(ni_rd_answerability "$(RDJ '[{"type":"ExistenceAnswerable","status":"Unknown"}]')" ComputeVolumeAttachment)"
  # ERROR 3: THE ARM THAT CLOSES THE PASS-BY-CONSTRUCTION. An empty answerable set is VOID.
  t "ni: EMPTY ANSWERABLE SET (every kind unknown) -> VOID answerable-set-empty, never PASS, exit 3" \
    "VOID:answerable-set-empty(answerable=0,unanswerable=0,unknown=2)-the-check-was-not-performed 3" \
    "$(r=$(ni_read "$(ni_line "$NI_U" "$NI_FIND")" $'Instance=absent=og-probe-instance\nComputeVolumeAttachment=unreadable=og-probe-computevolumeattachment'); a=$(ni_token "$r" ABSENT); printf '%s %s' "$a" "$(ni_rc "$a")")"
  t "ni: EMPTY ANSWERABLE SET (every kind False) -> VOID answerable-set-empty, never PASS" \
    "VOID:answerable-set-empty(answerable=0,unanswerable=2,unknown=0)-the-check-was-not-performed" \
    "$(ni_token "$(ni_read "$(ni_line "$NI_U" "$NI_FIND")" $'Instance=False=og-probe-instance\nComputeVolumeAttachment=False=og-probe-computevolumeattachment')" ABSENT)"
  t "ni: an EMPTY spec (nothing derived at all) -> VOID, even with a clean log" "VOID" \
    "$(ni_token "$(ni_read "$(ni_line "$NI_U" "$NI_FIND")" '')" ABSENT | cut -d: -f1)"

  # ERROR 1: create_state is a TIMESTAMP COMPARISON (meta.go:307-322), not presence.
  CS_P=krateo.io/external-create-pending; CS_S=krateo.io/external-create-succeeded
  CS_F=krateo.io/external-create-failed; CS_N=krateo.io/external-create-not-requested
  cs() { create_state "{\"metadata\":{\"annotations\":{$1}}}"; }
  t "create_state: pending only -> incomplete" incomplete "$(cs "\"$CS_P\":\"2026-11-30T10:00:00Z\"")"
  t "create_state: pending OLDER than succeeded -> COMPLETE (the case presence got wrong)" complete \
    "$(cs "\"$CS_P\":\"2026-11-30T10:00:00Z\",\"$CS_S\":\"2026-11-30T10:00:05Z\"")"
  t "create_state: pending older than failed -> complete" complete \
    "$(cs "\"$CS_P\":\"2026-11-30T10:00:00Z\",\"$CS_F\":\"2026-11-30T10:00:05Z\"")"
  t "create_state: pending older than not-requested -> complete" complete \
    "$(cs "\"$CS_P\":\"2026-11-30T10:00:00Z\",\"$CS_N\":\"2026-11-30T10:00:05Z\"")"
  t "create_state: pending NEWER than succeeded (a re-create) -> incomplete" incomplete \
    "$(cs "\"$CS_P\":\"2026-11-30T10:00:09Z\",\"$CS_S\":\"2026-11-30T10:00:05Z\"")"
  t "create_state: a TIE is complete (strictly newer, as meta.go says)" complete \
    "$(cs "\"$CS_P\":\"2026-11-30T10:00:05Z\",\"$CS_S\":\"2026-11-30T10:00:05Z\"")"
  t "create_state: newest of three others decides (pending beats two, loses to the third)" complete \
    "$(cs "\"$CS_P\":\"2026-11-30T10:00:05Z\",\"$CS_S\":\"2026-11-30T10:00:01Z\",\"$CS_F\":\"2026-11-30T10:00:02Z\",\"$CS_N\":\"2026-11-30T10:00:09Z\"")"
  t "create_state: offsets are compared as INSTANTS, not strings" incomplete \
    "$(cs "\"$CS_P\":\"2026-11-30T12:00:00+01:00\",\"$CS_S\":\"2026-11-30T10:59:59Z\"")"
  t "create_state: no pending -> no-pending (not incomplete) even with other stamps" no-pending \
    "$(cs "\"$CS_S\":\"2026-11-30T10:00:05Z\"")"
  t "create_state: no annotations at all -> no-pending" no-pending "$(create_state '{"metadata":{"name":"x"}}')"
  t "create_state: UNPARSEABLE pending -> unparseable (VOID), not incomplete and not complete" "unparseable(external-create-pending)" \
    "$(cs "\"$CS_P\":\"soon\"")"
  t "create_state: unparseable OTHER stamp while pending is set -> unparseable, naming it" "unparseable(external-create-succeeded)" \
    "$(cs "\"$CS_P\":\"2026-11-30T10:00:00Z\",\"$CS_S\":\"garbage\"")"
  t "create_state: a bare epoch is NOT RFC3339 (the runtime writes RFC3339) -> unparseable" "unparseable(external-create-pending)" \
    "$(cs "\"$CS_P\":\"1000\"")"
  t "create_state: non-JSON / null -> unreadable" "unreadable unreadable" "$(create_state 'nope') $(create_state 'null')"
  t "create_mk: incomplete true; complete / no-pending false; everything else ?" "true false false ? ?" \
    "$(create_mk incomplete) $(create_mk complete) $(create_mk no-pending) $(create_mk 'unparseable(x)') $(create_mk unreadable)"

  # THE DELIVERY GATE. requested vs what Starting.'s createOutcomeUnresolvedAfter reads.
  t "gate: requested 60s, Starting reads 60s -> PROCEED" PROCEED "$(bound_gate 60s 60s | cut -d: -f1)"
  t "gate: requested 60s, Starting reads 1m0s (Go formatting) -> PROCEED" PROCEED "$(bound_gate 60s 1m0s | cut -d: -f1)"
  t "gate: requested 60s, Starting reads 15m0s -> VOID (the typo / parse-error path)" VOID "$(bound_gate 60s 15m0s | cut -d: -f1)"
  t "gate: that VOID says the bound was NOT DELIVERED" 1 "$(bound_gate 60s 15m0s | grep -c 'BOUND NOT DELIVERED' || true)"
  t "gate: requested empty, Starting reads 0s -> PROCEED, 0s = take the default, not a finding" PROCEED "$(bound_gate '' 0s | cut -d: -f1)"
  t "gate: ... and the note records that 0s means TAKE THE DEFAULT" 1 "$(bound_gate '' 0s | grep -c 'TAKE THE DEFAULT' || true)"
  t "gate: requested empty, Starting reads 5m -> VOID (something else set it)" VOID "$(bound_gate '' 5m | cut -d: -f1)"
  t "gate: no Starting value at all -> VOID, never PROCEED" VOID "$(bound_gate 60s '' | cut -d: -f1)"
  t "gate: no Starting value and nothing requested -> VOID too" VOID "$(bound_gate '' '' | cut -d: -f1)"
  t "gate: controllers disagree -> VOID" VOID "$(bound_gate 60s $'60s\n15m0s' | cut -d: -f1)"
  t "gate: all controllers agree -> PROCEED" PROCEED "$(bound_gate 60s $'60s\n1m0s' | cut -d: -f1)"
  t "gate: unparseable Starting value -> VOID" VOID "$(bound_gate 60s '1.5s' | cut -d: -f1)"
  t "gate: unparseable requested value -> VOID" VOID "$(bound_gate sixty 60s | cut -d: -f1)"

  # THE REAL 1.4.0 SHAPE (run 46381031338): Starting.'s durations are int64
  # NANOSECONDS, e.g. "maxErrorRetryInterval":90000000000 (= the documented 90s).
  # A fixture that can only say "0s" cannot express this, so these use it verbatim.
  local REAL0 REAL60
  REAL0='{"level":"info","message":"Starting.","createOutcomeUnresolvedAfter":0,"maxErrorRetryInterval":90000000000,"minErrorRetryInterval":1000000000,"workers":5,"otelExportInterval":30000000000}'
  REAL60='{"level":"info","message":"Starting.","createOutcomeUnresolvedAfter":60000000000,"maxErrorRetryInterval":90000000000,"minErrorRetryInterval":1000000000,"workers":5,"otelExportInterval":30000000000}'
  t "real: Starting reads the bare integer 0" 0 "$(starting_values "$REAL0")"
  t "real: Starting reads 60000000000" 60000000000 "$(starting_values "$REAL60")"
  t "real: the sibling 90000000000 is the documented 90s (unit proof)" 90 "$(dur_seconds "$(kv maxErrorRetryInterval "$REAL60")")"
  t "dur: bare 0 is 0 seconds" 0 "$(dur_seconds 0)"
  t "dur: 60000000000 ns is 60 seconds, NOT 60000000000" 60 "$(dur_seconds 60000000000)"
  t "dur: 900000000000 ns is 900 seconds" 900 "$(dur_seconds 900000000000)"
  t "dur: a bare integer that is not whole seconds is ?, not rounded" '?' "$(dur_seconds 1500000000)"
  t "dur: a bare small integer (60) is ?, never 60 seconds" '?' "$(dur_seconds 60)"
  t "dur: an absurdly long integer is ?" '?' "$(dur_seconds 99999999999999999999)"
  t "dur: Go string form still parses" 60 "$(dur_seconds 1m0s)"
  t "bound: real 0 takes the default" 900 "$(esc_bound "$(starting_values "$REAL0")")"
  t "bound: real 60000000000 is 60" 60 "$(esc_bound "$(starting_values "$REAL60")")"
  t "age: real 0 bound, 1301s old marker is past (the run that VOIDed)" past "$(esc_age_class 1301 "$(esc_bound "$(starting_values "$REAL0")")")"
  t "gate: requested 60s, real Starting 60000000000 -> PROCEED" PROCEED "$(bound_gate 60s "$(starting_values "$REAL60")" | cut -d: -f1)"
  t "gate: requested 60s, real Starting 0 -> VOID not delivered" VOID "$(bound_gate 60s "$(starting_values "$REAL0")" | cut -d: -f1)"
  t "gate: requested 60s, real Starting 900000000000 -> VOID not delivered" VOID "$(bound_gate 60s 900000000000 | cut -d: -f1)"
  t "gate: requested empty, real Starting 0 -> PROCEED, take the default" PROCEED "$(bound_gate '' "$(starting_values "$REAL0")" | cut -d: -f1)"
  t "gate: requested empty, real Starting 60000000000 -> VOID" VOID "$(bound_gate '' "$(starting_values "$REAL60")" | cut -d: -f1)"
  t "gate: mixed forms agree (60000000000 and 1m0s) -> PROCEED" PROCEED "$(bound_gate 60s $'60000000000\n1m0s' | cut -d: -f1)"

  # BOTH REPRESENTATIONS, per upstream source at 1.4.0: Starting. logs the raw
  # time.Duration (int64 NANOSECONDS), the escalation line calls .String().
  t "both: 0 (Starting., ns) -> 0 -> esc_bound takes the default" "0 900" "$(dur_seconds 0) $(esc_bound 0)"
  t "both: 60000000000 (Starting., ns) -> 60" 60 "$(dur_seconds 60000000000)"
  t "both: 120000000000 (Starting., ns) -> 120" 120 "$(dur_seconds 120000000000)"
  t "both: 900000000000 (Starting., ns) -> 900" 900 "$(dur_seconds 900000000000)"
  t "both: 15m0s (escalation line, string) -> 900" 900 "$(dur_seconds 15m0s)"
  t "both: 60s (string) -> 60" 60 "$(dur_seconds 60s)"
  t "both: 60000000000 is not 60000000000 seconds (silent age-test inversion)" 1 \
    "$([ "$(dur_seconds 60000000000)" -lt 1000 ] && echo 1 || echo 0)"
  t "both: the escalation line's bound=15m0s is read as 900s by the same parser" 900 "$(dur_seconds "$(kv bound "$LJ")")"
  t "both: a nanosecond bound=900000000000 on the escalation line also reads 900s (future .String() removal)" 900 \
    "$(dur_seconds "$(kv bound '{"message":"CreateOutcomeUnresolved","name":"og-probe-instance","pendingAge":"16m","bound":900000000000}')")"
  t "both: gate compares a ns Starting value with a string request, and the reverse" "PROCEED PROCEED" \
    "$(bound_gate 15m 900000000000 | cut -d: -f1) $(bound_gate 900000000000 15m0s | cut -d: -f1)"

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

  # THE REAL ENTRY POINT, as a child process (the functions above are the easy-to-call part).
  local self="${BASH_SOURCE[0]}" crash_rc finding_rc
  PROBE_SELFTEST_CRASH=1 bash "$self" /nonexistent ctx >/dev/null 2>&1; crash_rc=$?
  t "entry point: an unbound-variable crash exits 3 (VOID), never 1 (FINDING)" 3 "$crash_rc"
  PROBE_SELFTEST_FINDING=1 bash "$self" /nonexistent ctx >/dev/null 2>&1; finding_rc=$?
  t "entry point: a genuine verdict exit 1 is kept as 1 (the guard does not swallow findings)" 1 "$finding_rc"
  t "entry point: the crash message says nothing was measured" 1 \
    "$(PROBE_SELFTEST_CRASH=1 bash "$self" /nonexistent ctx 2>&1 | grep -c 'INSTRUMENT CRASHED.*NOTHING was measured' || true)"

  printf '\n  %d passed, %d failed\n' "$pass" "$fail_n"
  [ "$fail_n" -eq 0 ] || { printf 'FAIL: the probe logic is wrong; no cluster reading would be readable\n' >&2; exit 1; }
  ok "classifier separates ABSENT / ZERO / STAMPED / UNREADABLE, the control gates, the verdict can fail"
}

# --job-rc <wiring target> <probe exit>: the workflow's exit mapping, kept here so the self-test reaches it.
[ "${1:-}" = "--job-rc" ] && { wiring_job_rc "${2:-}" "${3:?usage: --job-rc <wiring target> <probe exit>}"; exit 0; }
[ "${1:-}" = "--self-test" ] && { say "observedGeneration classifier self-test (no cluster)"; self_test; exit 0; }

KUBECONFIG_PATH="${1:?usage: probe-observed-generation.sh <kubeconfig> <context> [namespace] | --self-test}"
CONTEXT="${2:?usage: probe-observed-generation.sh <kubeconfig> <context> [namespace] | --self-test}"
NS="${3:-krateo-system}"
# A CRASH IS A VOID, NEVER A FINDING. Exit 1 means "observedGeneration FINDING" to the workflow, but
# this script has no `set -e`, and an unbound variable (`set -u`) or the in-run self-test's own
# `exit 1` also exit 1. The only legitimate exit 1 is `exit "$final"` at the bottom, which sets
# VERDICT_REACHED first; an exit 1 without it is an instrument failure and is rewritten to 3 (VOID).
VERDICT_REACHED=""
# shellcheck disable=SC2329  # invoked indirectly by the `trap crash_guard EXIT` line directly below; shellcheck cannot follow a trap handler
crash_guard() {
  local rc=$?
  if [ "$rc" -eq 1 ] && [ -z "$VERDICT_REACHED" ]; then
    printf '\n\033[33mVOID: the INSTRUMENT CRASHED (exit 1 before any verdict was reached). NOTHING was measured. This is not a finding and not a pass.\033[0m\n' >&2
    exit 3
  fi
}
trap crash_guard EXIT
# Test-only hooks, evaluated before anything else runs, so the self-test can drive the REAL entry point.
[ -z "${PROBE_SELFTEST_CRASH:-}" ] || : "${UNSET_ON_PURPOSE}"
[ -z "${PROBE_SELFTEST_FINDING:-}" ] || { VERDICT_REACHED=1; exit 1; }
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

# THE DELIVERY GATE, before any object is created and so before the window can be
# trusted. It READS the bound out of the controllers' Starting lines and compares
# it with what was asked for; it never echoes what was requested.
REQ_BOUND="${PROBE_REQUESTED_BOUND:-}"
collect_starting() {
  local d
  while IFS= read -r d; do
    [ -n "$d" ] || continue
    starting_values "$(K -n "$NS" logs "$d" --all-containers --tail=-1 2>&1)"
  done < <(K -n "$NS" get deployments.apps -o name 2>/dev/null)
}
collect_starting_debug() {
  local d
  while IFS= read -r d; do
    [ -n "$d" ] || continue
    starting_debug "$(K -n "$NS" logs "$d" --all-containers --tail=-1 2>&1)"
  done < <(K -n "$NS" get deployments.apps -o name 2>/dev/null)
}
# shellcheck disable=SC2329  # invoked indirectly, as wait_for's "$@"
_starting_seen() { [ -n "$(collect_starting)" ]; }
wait_for "a Starting line carrying createOutcomeUnresolvedAfter" 36 5 _starting_seen || true
say "delivery gate: does Starting.'s createOutcomeUnresolvedAfter equal the requested bound (${REQ_BOUND:-<unset>})"
gate=$(bound_gate "$REQ_BOUND" "$(collect_starting)")
printf '  requested=%s  gate: %s\n' "${REQ_BOUND:-<unset>}" "$gate"
case "$gate" in
  PROCEED:*) ok "bound delivered as requested (read from the Starting line, not echoed)" ;;
  *) void "${gate#VOID:} -- nothing was measured, and this is NOT 'the reason did not fire'." ;;
esac

# THE DEBUG GATE, before any object is created. Debug is judged from what Starting.
# READ BACK, not from what was requested: someone who enables debug on a cluster with
# a real X-Auth-Token must be stopped here, not by a comment.
REQ_DEBUG="${PROBE_REQUESTED_DEBUG:-}"
case "$REQ_DEBUG" in true|false|'') ;; *) void "PROBE_REQUESTED_DEBUG must be true, false or empty (got '$REQ_DEBUG')." ;; esac
[ "$REQ_DEBUG" = true ] || REQ_DEBUG=""
DBG_READ=$(collect_starting_debug)
sec_json=$(K -n "$NS" get secret og-probe-token -o json --ignore-not-found 2>/dev/null); sec_rc=$?
SEC_STATE=$(secret_state "$sec_rc" "$sec_json")
say "debug gate: Starting.'s debug flag as READ BACK (requested: ${REQ_DEBUG:-<not requested>})"
dgate=$(debug_gate "$REQ_DEBUG" "$DBG_READ" "$SEC_STATE")
printf '  debug as read back from Starting: %s   (requested: %s)\n' "$(printf '%s' "$DBG_READ" | sort -u | tr '\n' ',' | sed 's/,$//')" "${REQ_DEBUG:-no}"
printf '  gate: %s\n' "$dgate"
case "$dgate" in
  PROCEED:*) ok "debug gate: ${dgate#PROCEED:}" ;;
  *) void "${dgate#VOID:} -- nothing was created and nothing was measured." ;;
esac
DEBUG_ON=0; printf '%s\n' "$DBG_READ" | grep -qx true && DEBUG_ON=1
# WIRING PROOF input (test-only). Empty/unset = the real canary, byte-comparable to before.
WIRE="${PROBE_CANARY_WIRING_TARGET:-}"
case "$WIRE" in *$'\n'*|*$'\r'*) void "PROBE_CANARY_WIRING_TARGET must be a single line." ;; esac
if [ -n "$WIRE" ]; then
  say "CANARY WIRING PROOF requested (target: '$WIRE')"
  wiring_banner
fi

say "creating REAL objects (no --dry-run) against the unroutable endpoint"
K -n "$NS" create secret generic og-probe-token --from-literal=token=$PLACEHOLDER --dry-run=client -o yaml \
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

say "escalation capture: provider logs and v1 Events for reason ${ESC_REASON} (oasgen-provider >= 1.4.0)"
printf '  Peer-reported expectation: marker + age > bound (default %ss) -> first qualifying resync pass lands in (%s,%s]s of marker age;\n' \
  "$ESC_DEFAULT_BOUND" "$ESC_DEFAULT_BOUND" "$((ESC_DEFAULT_BOUND + ESC_RESYNC))"
printf '  exactly ONE Warning event and ONE Info transition line per CR; the unmarked CRs must NOT escalate.\n'
printf '  (the transition line and the escalation Info line are read as the same line: reason + pendingAge key + the CR name)\n'
ESC_TOK=()
logdir=$(mktemp -d)
logs_ok=1; starting_all=""; ndeploy=0
while IFS= read -r d; do
  [ -n "$d" ] || continue
  ndeploy=$((ndeploy+1))
  lf="$logdir/$(printf '%s' "$d" | tr '/' '_').log"
  K -n "$NS" logs "$d" --all-containers --tail=-1 > "$lf" 2>&1
  lrc=$?
  [ "$lrc" -eq 0 ] || logs_ok=0
  printf '  log source: %-52s rc=%s bytes=%s\n' "$d" "$lrc" "$(wc -c < "$lf" | tr -d ' ')"
  sv=$(starting_values "$(cat "$lf")")
  [ -z "$sv" ] || starting_all="$starting_all$sv"$'\n'
  [ -z "$sv" ] || printf '    Starting line, createOutcomeUnresolvedAfter=%s  (from the Starting. log line of %s)\n' "$(printf '%s' "$sv" | tr '\n' ',')" "$d"
done < <(K -n "$NS" get deployments.apps -o name 2>/dev/null)
[ "$ndeploy" -gt 0 ] || { logs_ok=0; echo "  no deployments listed in $NS: no logs to read"; }
LOGALL=$(cat "$logdir"/*.log 2>/dev/null || true)
START_VAL=$(printf '%s' "$starting_all" | sed -n '1p')
START_DISTINCT=$(printf '%s' "$starting_all" | sort -u | grep -c . || true)
if [ -z "$START_VAL" ]; then
  logs_ok=0
  printf '  createOutcomeUnresolvedAfter: NOT PRINTED by any Starting line -> VOID (oasgen < 1.4.0, or the Starting line was not read; the log reader is unproven)\n'
  ESC_TOK+=("VOID:no-starting-line")
else
  case "$START_VAL" in
    0|0s) printf '  createOutcomeUnresolvedAfter=%s  -> 0 (the 1.4.0 log emits nanoseconds; 0s in string form) means TAKE THE DEFAULT (%ss). This is correct and is NOT a misconfiguration or a finding.\n' "$START_VAL" "$ESC_DEFAULT_BOUND" ;;
    *)  printf '  createOutcomeUnresolvedAfter=%s  -> explicit bound of %ss, not the default\n' "$START_VAL" "$(dur_seconds "$START_VAL")" ;;
  esac
  [ "$START_DISTINCT" -le 1 ] || printf '  note: %s different createOutcomeUnresolvedAfter values across controllers; the first is used for the bound\n' "$START_DISTINCT"
fi
BOUND=$(esc_bound "$START_VAL")
UNATTR=$(esc_unattributed "$LOGALL")
if [ "$UNATTR" -gt 0 ]; then
  logs_ok=0
  printf '  %s escalation-shaped log line(s) name NO probe CR: per-CR log counts cannot be trusted -> log-based verdicts VOID\n' "$UNATTR"
fi
[ "$logs_ok" -eq 1 ] && printf '  log reader: every deployment log read (rc=0), a Starting line carrying the key was seen, no unattributed lines\n'

evf="$logdir/events.json"
K -n "$NS" get events -o json > "$evf" 2>/dev/null
erc=$?
EVJSON=$(cat "$evf")
events_ok=0
[ "$erc" -eq 0 ] && jq -e '(.items|type)=="array"' >/dev/null 2>&1 <<<"$EVJSON" && events_ok=1
printf '  event source: kubectl get events -n %s -o json   rc=%s readable=%s\n' "$NS" "$erc" "$events_ok"

NOW=$(date +%s)
n_marked=0; n_unmarked=0; ctl_tok=()
NI_SPEC_LIVE=""
# ExistenceAnswerable lives on the RestDefinitions, so read THEM once (not each CR).
RDLIST=$(K -n "$NS" get restdefinitions.ogen.krateo.io -o json 2>/dev/null || true)
printf '  bound used for marker-age classification: %ss (+%ss resync +%ss slack)\n' "$BOUND" "$ESC_RESYNC" "$ESC_SLACK"
while IFS= read -r k; do
  n=$(cr_name "$k")
  jc=$(K -n "$NS" get "${k,,}.${GROUP}" "$n" -o json 2>/dev/null || true)
  NI_SPEC_LIVE+="${k}=$(ni_rd_answerability "$RDLIST" "$k")=${n}"$'\n'
  # mk is the REAL predicate (pending newer than succeeded/failed/not-requested), not the presence
  # that kv marker reports: a create that SUCCEEDED keeps its -pending annotation.
  cst=$(create_state "$jc"); mk=$(create_mk "$cst")
  rr=$(jq -r '([.status.conditions[]? | select(.type=="Ready")][0].reason) // "none"' <<<"$jc" 2>/dev/null || echo unreadable)
  rmsg=$(jq -r '([.status.conditions[]? | select(.type=="Ready")][0].message) // "none"' <<<"$jc" 2>/dev/null || echo unreadable)
  mc=$(msg_class "$rmsg")
  age=$(marker_age "$jc" "$NOW")
  ac=$(esc_age_class "$age" "$BOUND")
  ls=$(esc_log_summary "$LOGALL" "$n")
  nl=$(kv logLines "$ls")
  if [ "$events_ok" -eq 1 ]; then es=$(events_summary "$EVJSON" "$n"); else es=unreadable; fi
  if [ "$es" = unreadable ]; then ne='?'; nw='?'; eo=0
  else ne=$(( $(kv warning "$es") + $(kv nonWarning "$es") )); nw=$(kv nonWarning "$es"); eo=1; fi
  judge=$(esc_judge "$mk" "$nl" "$ne" "$nw" "$logs_ok" "$eo" "$ac" "$mc")
  case "$mk" in true) n_marked=$((n_marked+1)) ;; false) n_unmarked=$((n_unmarked+1)); ctl_tok+=("$judge") ;; esac
  ESC_TOK+=("$judge")
  printf '  %-34s marker=%s createState=%s (from metadata.annotations) markerAge=%s(s) class=%s readyReason=%s msgClass=%s (from status.conditions)\n' "$k/$n" "$mk" "$cst" "$age" "$ac" "$rr" "$mc"
  printf '  %-34s   provider log:  %s   (from the escalation Info line)\n' "" "$ls"
  printf '  %-34s   v1 Events:     %s   (reason match, not message)\n' "" "$es"
  [ "${nl:-0}" -le 1 ] 2>/dev/null || printf '  %-34s   FINDING: %s Info transition lines for one CR (expected exactly 1)\n' "" "$nl"
  [ "$eo" -eq 0 ] || [ "$ne" -le 1 ] || printf '  %-34s   FINDING: %s Warning events for one CR (expected exactly 1)\n' "" "$ne"
  printf '  %-34s   judge: %s\n' "" "$judge"
done < <(kinds)
printf '  fleet shape read: marked=%s unmarked=%s (peer-reported expectation 4 and 2; a different shape is reported, not asserted)\n' "$n_marked" "$n_unmarked"

say "PER-CR PROVIDER LOG LINES (every line naming the CR; no message filter; evidence only, feeds no verdict)"
printf '  Selection is by exact CR name alone. count=0 with a non-zero total means the controllers logged nothing naming that CR.\n'
TOTAL_LOG=$(crlog_total "$LOGALL")
crlog_control "$TOTAL_LOG" "$NS"
while IFS= read -r k; do
  n=$(cr_name "$k")
  rep=$(crlog_report "$LOGALL" "$n" "$LOGCAP")
  printf '  %-34s provider log lines naming this CR: %s%s\n' "$k/$n" "$(printf '%s\n' "$rep" | sed -n 1p)" "$([ "$TOTAL_LOG" -gt 0 ] || printf "  (VOID: total is 0)")"
  printf '%s\n' "$rep" | sed -n '2,$p'
done < <(kinds)

say "ERROR-FIELD READING (oasgen >= 1.5.2 markIfInfoPermanentlyUnanswerable): two readings over the provider log, kept distinct"
NI_OUT=$(ni_read "$LOGALL" "$NI_SPEC_LIVE")
printf '%s\n' "$NI_OUT" | awk -F"$NI_TAB" '$1=="kind" {printf "  %-24s lines naming getting-REST-client-info: %s   RestDefinition ExistenceAnswerable => %s\n", $2, $3, $4}'
printf '%s\n' "$NI_OUT" | awk -F"$NI_TAB" '$1=="control" {printf "  control: %s and-never-will line(s), %s with an error field, %s of those naming the string, %s unattributed\n", $2, $3, $4, $5}'
NI_COUNT=$(ni_token "$NI_OUT" COUNT)
NI_ABSENT=$(ni_token "$NI_OUT" ABSENT)
printf '  READING 1 (COUNT, observation only, never pass or fail): %s\n' "$NI_COUNT"
printf '    0 is the oasgen 1.5.1 baseline; a NON-ZERO count at 1.5.2+ is EXPECTED (markIfInfoPermanentlyUnanswerable fired) and is NOT a defect.\n'
case "$NI_ABSENT" in
  FINDING:*) bad "READING 2 (MUST-BE-ABSENT) ${NI_ABSENT}: an existence-ANSWERABLE kind (ExistenceAnswerable=True on its RestDefinition) was logged 'and never will' with a 'getting REST client info' error. The permanent-unanswerable marking is too broad -- a defect in upstream's fix (oasgen exists.go), not in this chart." ;;
  PASS:*) ok "READING 2 (MUST-BE-ABSENT) ${NI_ABSENT}" ;;
  *) printf '\033[33m  READING 2 (MUST-BE-ABSENT) %s -- VOID, NOT a pass and NOT "absent".\033[0m\n' "$NI_ABSENT" >&2 ;;
esac
NI_RC=$(ni_rc "$NI_ABSENT")

say "CREDENTIAL CANARY (the Secret's literal value must appear in NO provider log line)"
CANARY=skipped
if [ -n "$WIRE" ]; then
  wiring_banner
  if [ "$DEBUG_ON" -eq 1 ]; then
    WTARGET=$(canary_target "$WIRE")
    CANARY=$(wiring_verdict "$TOTAL_LOG" "$(canary_hits_any "$LOGALL" "$WTARGET")")
    case "$CANARY" in
      FINDING:*) bad "WIRING PROOF: detection worked -- ${CANARY#FINDING:} provider log line(s) contain '$WTARGET' (or the token). The exit-5 mapping below is what is under test; this is NOT a credential finding." ;;
      *) printf '\033[33m  WIRING NOT PROVED (%s): the target was not found in %s captured line(s), so nothing about the canary was shown. Never read as clean.\033[0m\n' "${CANARY#VOID:}" "$TOTAL_LOG" >&2 ;;
    esac
  else
    CANARY=VOID:wiring-debug-off
    printf '\033[33m  WIRING NOT PROVED: debug is off (read back), so the canary never ran. Dispatch with debug on.\033[0m\n' >&2
  fi
elif [ "$DEBUG_ON" -eq 1 ]; then
  CANARY=$(canary_verdict "$TOTAL_LOG" "$(canary_hits "$LOGALL")")
  case "$CANARY" in
    CLEAN) ok "canary: 0 of $TOTAL_LOG provider log lines contain '$PLACEHOLDER' with debug ON (read back): no credential material in the log at this level" ;;
    FINDING:*) bad "CREDENTIAL FINDING: ${CANARY#FINDING:} provider log line(s) contain the token '$PLACEHOLDER' with debug ON. Debug logging prints credential material; the value here is worthless, a real one would not be. Do NOT run debug against a real token." ;;
    *) printf '\033[33m  VOID: canary not assessed (%s): the capture is empty, so "no leak" would be a clean answer from a dead reader.\033[0m\n' "${CANARY#VOID:}" >&2 ;;
  esac
else
  printf '  skipped: debug is off (read back), so the log is not asserted free of the token\n'
fi

say "VERDICT"
v=$(verdict "${tokens[@]}")
rc=${v%% *}; labels=${v#* }
printf '  readings: %s\n  verdict:  %s\n' "${tokens[*]}" "$v"
case "$rc" in
  0) ok "ABSENT on all $(kinds | wc -l | tr -d ' ') Kinds at both readings, control (has(conditions)) holding on every CR: the gate held and nothing wrote a literal 0." ;;
  1) bad "FINDING: $labels on a CR that NEVER converged (Ready!=True). A stamped generation falsifies the convergence gate on the main Observe path; a literal 0 is a stray write. These are different defects -- read the table above for which Kind." ;;
  *) printf '\033[33mVOID: %s -- nothing concluded, and this is NOT a pass.\033[0m\n' "$labels" >&2 ;;
esac
say "ESCALATION VERDICT"
esc_f=0; esc_v=0; esc_p=0; esc_u=0
for t in "${ESC_TOK[@]}"; do
  case "$t" in FINDING:*) esc_f=$((esc_f+1)); printf '  FINDING: %s\n' "$t" ;; VOID:*) esc_v=$((esc_v+1)); printf '  VOID: %s\n' "$t" ;; PASS:*) esc_p=$((esc_p+1)) ;; UNREACHABLE:*) esc_u=$((esc_u+1)); printf '  UNREACHABLE (not a finding): %s\n' "$t" ;; esac
done
if [ "$n_unmarked" -eq 0 ]; then
  printf '  NEGATIVE CONTROL (unmarked CRs must not escalate): VOID -- no unmarked CR was read, so there is no control; nothing is asserted\n' >&2
  esc_v=$((esc_v+1))
else
  ctl_f=0; ctl_p=0
  for t in "${ctl_tok[@]}"; do case "$t" in FINDING:*) ctl_f=$((ctl_f+1)) ;; PASS:*) ctl_p=$((ctl_p+1)) ;; esac; done
  if [ "$ctl_f" -gt 0 ]; then
    bad "NEGATIVE CONTROL (unmarked CRs must not escalate): FINDING -- $ctl_f of $n_unmarked unmarked CR(s) ESCALATED; the guard that returns false on a zero marker did not hold."
  elif [ "$ctl_p" -eq "$n_unmarked" ]; then
    ok "NEGATIVE CONTROL (unmarked CRs must not escalate): PASS -- $ctl_p of $n_unmarked unmarked CR(s): 0 transition lines, 0 events, with the log and event readers proven."
  else
    printf '  NEGATIVE CONTROL (unmarked CRs must not escalate): VOID -- %s of %s unmarked CR(s) could be asserted; the rest were not readable\n' "$ctl_p" "$n_unmarked" >&2
  fi
fi
printf '  per-CR judgements: PASS=%s FINDING=%s VOID=%s UNREACHABLE=%s\n' "$esc_p" "$esc_f" "$esc_v" "$esc_u"
if [ "$esc_u" -gt 0 ]; then
  printf '  UNREACHABLE: %s CR(s) are marked and past the bound but Ready says "and never will" (unstructured-runtime worker.go:126 errCreateUnanswerable). That branch returns at :943, BEFORE the escalation at :947 is reachable, so it cannot fire by design. This document set declares no findby verb, so existence is permanently unanswerable: EXPECTED behaviour, NOT a finding, NOT a pass.\n' "$esc_u"
fi
if [ "$esc_f" -gt 0 ]; then esc_class="CASE 2 FINDING (worker.go:113 checked-again-on-every-resync, escalation reachable and did not fire)"
elif [ "$esc_v" -gt 0 ]; then esc_class="CASE 3 VOID (not measured, or condition message unrecognised)"
elif [ "$esc_u" -gt 0 ]; then esc_class="CASE 1 UNREACHABLE (no findby; escalation structurally cannot fire; exit 0, nothing wrong)"
else esc_class="PASS only (no CR was UNREACHABLE, FINDING or VOID)"; fi
printf '  ESCALATION CLASS: %s\n' "$esc_class"
if [ "$esc_f" -gt 0 ]; then esc_rc=4; elif [ "$esc_v" -gt 0 ]; then esc_rc=3; else esc_rc=0; fi
# A window too short for the escalation to be POSSIBLE is declared, printed as VOID,
# and kept out of the exit code: the status arm's result must stay comparable with
# earlier runs. It is never read as "did not fire". Findings still count.
EB=$BOUND; [ "$EB" != "?" ] || EB=$ESC_DEFAULT_BOUND
if [ "$esc_rc" -eq 3 ] && [ "$WINDOW" -lt $(( EB + ESC_RESYNC + ESC_SLACK )) ]; then
  printf '\033[33mESCALATION NOT ASSESSED: PROBE_WINDOW=%s < %s (bound %ss in force + one resync + slack). VOID by design for this window; it does not change the exit code and is NOT "did not fire". Set a short bound (unresolved_after=60s) or dispatch with a longer window to measure it.\033[0m\n' \
    "$WINDOW" "$(( EB + ESC_RESYNC + ESC_SLACK ))" "$EB" >&2
  esc_rc=0; esc_short=1
else esc_short=0; fi
case "$esc_rc" in
  0) if [ "$esc_short" -eq 1 ]; then :
     elif [ "$esc_u" -gt 0 ]; then ok "escalation: UNREACHABLE on $esc_u CR(s) (no findby, worker.go:126 returns before :947); the rest PASS. Not a pass of the escalation and not a finding."
     else ok "escalation: every judgement PASS (marked CRs fired exactly once, unmarked CRs did not)"; fi ;;
  4) bad "escalation FINDING (exit 4, separate from the observedGeneration exit 1)" ;;
  *) printf '\033[33mVOID: escalation not (fully) measured -- NOT a pass, and NOT "the reason did not fire".\033[0m\n' >&2 ;;
esac
# Findings outrank voids, status or escalation; the status finding keeps exit 1.
if [ "$rc" -eq 1 ]; then final=1
elif [ "$esc_rc" -eq 4 ]; then final=4
elif [ "$NI_RC" -eq 6 ]; then final=6
elif [ "${CANARY%%:*}" = FINDING ]; then final=5
elif [ "$rc" -eq 3 ] || [ "$esc_rc" -eq 3 ] || [ "$NI_RC" -eq 3 ] || [ "${CANARY%%:*}" = VOID ]; then final=3
else final=0; fi
if [ -n "$WIRE" ]; then
  wiring_banner
  printf '  WIRING PROOF result: exit %s (CANARY=%s). %s\n' "$final" "$CANARY" \
    "$([ "$final" -eq 5 ] && echo 'Exit 5 is the EXPECTED outcome: detection, the FINDING line and the exit-5 mapping all held.' || echo 'Not the expected exit 5: the wiring was NOT proved by this run (a status/escalation finding outranks 5, or the target was absent).')"
fi
VERDICT_REACHED=1
exit "$final"
