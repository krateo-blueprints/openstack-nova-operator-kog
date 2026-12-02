#!/usr/bin/env bash
# Does oasgen re-apply CRDs in a loop when nothing has changed?
#
# THE DISCRIMINATOR IS THE LOG PAIR, NOT resourceVersion. A CRD's
# resourceVersion advances for reasons unrelated to re-application -- status
# subresource writes, other controllers, the apiserver's own bookkeeping -- so
# an advancing resourceVersion is consistent with both a quiet system and a hot
# loop, and cannot separate them. `Applying CRD` / `Applied CRD` pairs in the
# provider's own log are the thing that actually means "it did the work again".
#
# AND A RESTART RE-APPLIES BY DESIGN, which is why restarts are counted rather
# than ignored. A provider that restarted during the window legitimately
# re-applies every CRD on startup. If restarts changed, this window cannot
# separate a regression from correct startup behaviour, so it VOIDs and says
# to re-run -- it does NOT quietly attribute the pairs to the restart, because
# a restart plus a real loop produces the same counts as a restart alone.
#
# RUN THIS BEFORE hack/probe-apikey-rbac.sh, NEVER AFTER. That probe plants and
# deletes a Secret plus one Configuration per kind, which triggers TWO separate
# upstream restarts -- oasgen-provider#507 (a Configuration change restarts a
# healthy controller) and #588 (any secretRef Secret-set change rolls it on
# every deploy.Deploy) -- so it replaces every controller pod repeatedly and the logs
# this probe counts go with them. The log-head check below would VOID rather
# than report a false count, but a VOID costs a window and the ordering costs
# nothing.
#
# RUNS ON AN EXISTING CLUSTER. Creates no cluster and deletes none, and changes
# nothing: it reads logs and waits.
set -uo pipefail
export LC_ALL=C

KUBECONFIG_PATH="${1:-}"
CONTEXT="${2:-}"
NS="${3:-krateo-system}"
WINDOW="${4:-180}"

bold() { printf '\n\033[1m== %s\033[0m\n' "$1"; }
ok()   { printf '\033[32m  OK: %s\033[0m\n' "$1"; }
bad()  { printf '\033[31m  FOUND: %s\033[0m\n' "$1"; }
say()  { printf '  %s\n' "$1"; }
void() { printf '\n\033[33m  VOID: %s\033[0m\n' "$1"; exit 9; }

K() { kubectl --kubeconfig "$KUBECONFIG_PATH" --context "$CONTEXT" "$@"; }

# --- pure classifier, so --self-test can exercise every branch --------------
# Args: pairs_before pairs_after restarts_before restarts_after head_before head_after
# Order matters: the checks that invalidate the comparison come FIRST, because
# a rotated log or a restart makes the pair counts incomparable and any verdict
# drawn from them would be about the instrument, not the subject.
classify_549() {
  local pb="$1" pa="$2" rb="$3" ra="$4" hb="$5" ha="$6" ab="${7:-1}" aa="${8:-2}"
  if [ "$hb" != "$ha" ]; then
    echo "void:the log's first line changed between samples, so it rotated or was truncated and the counts are not comparable"
    return
  fi
  if [ "$rb" != "$ra" ]; then
    echo "void:the provider restarted during the window ($rb -> $ra). A restart re-applies every CRD by design, and a restart plus a real loop produces the same counts as a restart alone"
    return
  fi
  if [ "$aa" -le "$ab" ]; then
    echo "void:the RestDefinition controller logged nothing new during the window ($ab -> $aa lines), so it may never have run. 'No new pairs' from a provider that never reconciled is not a measurement of its behaviour"
    return
  fi
  if [ "$pb" -eq 0 ]; then
    echo "void:zero Applying/Applied pairs were present even in the baseline, so it is unknown whether this instrument can see a pair at all"
    return
  fi
  if [ "$pa" -gt "$pb" ]; then
    echo "found:$((pa - pb)) new Applying/Applied pair(s) with no restart and nothing changed"
    return
  fi
  if [ "$pa" -lt "$pb" ]; then
    echo "void:the pair count went DOWN ($pb -> $pa) without the log rotating, which should be impossible and means the count is not measuring what it claims"
    return
  fi
  echo "clean:the pair count held at $pb across the window with no restart"
}

selftest() {
  local fails=0 got want
  bold "--self-test: every branch of the #549 classifier"
  # pb pa rb ra hb ha | want
  while IFS='|' read -r args want; do
    [ -n "$args" ] || continue
    # shellcheck disable=SC2086  # deliberate word-splitting of the arg list
    got=$(classify_549 $args)
    got="${got%%:*}"
    if [ "$got" = "$want" ]; then
      say "classify_549($args) -> $got  ok"
    else
      say "classify_549($args) -> $got, wanted $want  *** WRONG ***"; fails=$((fails+1))
    fi
  done <<'ROWS'
6 6 0 0 H H 10 20|clean
6 9 0 0 H H 10 20|found
6 6 0 0 H H 10 10|void
6 6 0 0 H H 20 10|void
6 9 0 0 H H 10 10|void
6 6 0 1 H H 10 20|void
6 9 0 1 H H 10 20|void
6 6 0 0 H J 10 20|void
6 9 0 0 H J 10 20|void
0 0 0 0 H H 10 20|void
0 3 0 0 H H 10 20|void
6 4 0 0 H H 10 20|void
ROWS
  # Precedence matters and is the easiest thing to get wrong: a rotated log
  # must VOID even when the pairs look like a finding, and a restart must VOID
  # even when the pairs look clean. Assert the ORDER, not just the outcomes.
  if [[ "$(classify_549 6 9 0 0 H J 10 20)" == void:*rotated* ]]; then
    say "a rotated log VOIDs even when the pairs look like a finding  ok"
  else
    say "*** SUITE DEFECT: rotation does not take precedence over a finding ***"; fails=$((fails+1))
  fi
  if [[ "$(classify_549 6 6 0 1 H H 10 20)" == void:*restarted* ]]; then
    say "a restart VOIDs even when the pairs look clean  ok"
  else
    say "*** SUITE DEFECT: a restart does not take precedence over a clean read ***"; fails=$((fails+1))
  fi
  # And the suite must be able to produce all three verdicts.
  local c f v
  c=$(classify_549 6 6 0 0 H H 10 20); f=$(classify_549 6 9 0 0 H H 10 20); v=$(classify_549 0 0 0 0 H H 10 20)
  if [ "${c%%:*}" = clean ] && [ "${f%%:*}" = found ] && [ "${v%%:*}" = void ]; then
    say "all three verdicts reachable  ok"
  else
    say "*** SUITE DEFECT: not every verdict is reachable ***"; fails=$((fails+1))
  fi
  if [ "$fails" -ne 0 ]; then printf '\n  --- FAIL: %s arm(s) ---\n' "$fails"; return 1; fi
  printf '\n  --- all arms pass ---\n'
  return 0
}

if [ "${1:-}" = "--self-test" ]; then selftest; exit $?; fi

[ -n "$KUBECONFIG_PATH" ] && [ -n "$CONTEXT" ] || {
  echo "usage: probe-549-reapply.sh <kubeconfig> <context> [namespace] [window-seconds]" >&2
  echo "       probe-549-reapply.sh --self-test" >&2
  echo "The context is REQUIRED and never defaulted: the ambient kubeconfig on a" >&2
  echo "shared machine reaches real remote clusters." >&2
  exit 2
}

bold "preconditions"
K version --request-timeout=10s >/dev/null 2>&1 || \
  void "the cluster is not reachable with that kubeconfig/context."
POD=$(K -n "$NS" get pod -l app.kubernetes.io/name=oasgen-provider \
  -o jsonpath='{.items[0].metadata.name}' 2>/dev/null)
[ -n "$POD" ] || void "no oasgen-provider pod found in $NS, so there is no log to read."
IMG=$(K -n "$NS" get pod "$POD" -o jsonpath='{.spec.containers[0].image}' 2>/dev/null)
say "pod:   $POD"
say "image: ${IMG:-<unknown>}"

# CONTROL-PLANE STARVATION PREFLIGHT, from openstack-ironic-operator-kog, who
# measured kube-controller-manager at 143 restarts and kube-scheduler at 141
# while etcd and apiserver sat at 3 -- three kind control planes on one 15.6GiB
# VM. The apiserver cannot answer the lease GET inside its deadline, the kcm
# loses leadership and exits 1. Object reads stay CORRECT throughout, so a
# probe that reads state notices nothing; what breaks is DURATIONS and GARBAGE
# COLLECTION, because the GC runs inside the kcm. This probe measures a change
# over a time window, so it is squarely in the affected class.
KSTARVED=$(K -n kube-system get pods -o json 2>/dev/null | python3 -I -c 'import sys, json
try: d=json.load(sys.stdin)
except Exception: print("UNREADABLE"); raise SystemExit
# Only the control-plane components matter here, and on a MANAGED cluster
# (GKE and friends) none of them appear in kube-system at all.
CP=("kube-controller-manager","kube-scheduler","kube-apiserver","etcd")
seen=0; hot=[]
for p in d.get("items",[]):
    n=p["metadata"]["name"]
    if not any(n.startswith(c) for c in CP): continue
    seen+=1
    for cs in p.get("status",{}).get("containerStatuses",[]) or []:
        if cs.get("restartCount",0) > 5:
            hot.append("%s=%d" % (n, cs["restartCount"]))
if seen==0: print("MANAGED")
elif hot:   print("HOT " + " ".join(hot))
else:       print("OK %d" % seen)
')
case "$KSTARVED" in
  MANAGED)
    # NOT a pass. On a managed control plane there are no component pods to
    # read, so this check CANNOT see starvation -- and "none above 5" would
    # have implied it looked. The live GC control below is then the ONLY
    # starvation signal, which is exactly why ironic insisted on it.
    say "control-plane pods: NONE VISIBLE (managed cluster). The restart check"
    say "  cannot apply here; the live GC control below is the only signal."
    ;;
  OK\ *)   say "control-plane pods: ${KSTARVED#OK } visible, none above 5 restarts" ;;
  HOT\ *)  void "the control plane is restarting: ${KSTARVED#HOT }. Durations and garbage collection are unreliable here. Re-run on a quiet cluster." ;;
  UNREADABLE) void "could not read kube-system pod restart counts, so control-plane health is unknown -- which is NOT the same as healthy." ;;
  *)       void "the control-plane health check produced an unrecognised result (${KSTARVED}), so its outcome is uninterpretable." ;;
esac
# A FRESH CLUSTER HAS ZERO RESTARTS BY CONSTRUCTION, so the check above proves
# nothing on a new build. ironic's live control does: delete a Deployment and
# time how long its ReplicaSet survives. The GC runs in the kcm, so a healthy
# cluster collects in about a second and a starved one does not collect at all.
K -n "$NS" create deployment probe-549-gc --image=registry.k8s.io/pause:3.9 --replicas=1 >/dev/null 2>&1 || true
if K -n "$NS" get deployments.apps probe-549-gc >/dev/null 2>&1; then
  K -n "$NS" delete deployments.apps probe-549-gc --wait=false >/dev/null 2>&1 || true
  GCOK=no
  for _ in $(seq 1 15); do
    if [ "$(K -n "$NS" get rs -l app=probe-549-gc --no-headers 2>/dev/null | wc -l | tr -d ' ')" = "0" ]; then
      GCOK=yes; break
    fi
    sleep 1
  done
  K -n "$NS" delete rs -l app=probe-549-gc --ignore-not-found >/dev/null 2>&1 || true
  [ "$GCOK" = yes ] || void "a deleted Deployment's ReplicaSet survived 15s. Garbage collection runs inside kube-controller-manager, so this is control-plane starvation -- durations measured here would be properties of the load, not of the provider."
  ok "live control: GC collected a deleted Deployment's ReplicaSet within 15s"
else
  say "could not create the GC control Deployment; skipping the live starvation control"
fi
[ -n "$IMG" ] || void "could not read the pod's image, so the version under test is unknown."
# WHAT IS RUNNING IS THE POD'S DIGEST, NOT THE DEPLOYMENT'S TAG. Measured the
# hard way on 2026-11-11: after `helm upgrade` to 0.58.0 the Deployment's image
# field read `:0.58.0` while the pod still carried the 0.57.0 digest, because
# the rollout had not finished. A probe that reports the Deployment's tag as
# "the version under test" would have labelled a 0.57.0 measurement 0.58.0, and
# nothing in its output would have shown it. The only reason I caught it was
# comparing against a digest the maintainer had published.
#
# So: wait for the rollout, then read the POD's imageID, and VOID if the pods
# disagree with each other -- mid-rollout is not a version.
# shellcheck disable=SC2329  # invoked immediately below
_running_digest() {
  local pods digests
  K -n "$NS" rollout status deployments.apps/oasgen-provider --timeout=180s >/dev/null 2>&1 || return 1
  pods=$(K -n "$NS" get pod -l app.kubernetes.io/name=oasgen-provider \
    -o jsonpath='{range .items[*]}{.status.containerStatuses[0].imageID}{"\n"}{end}' 2>/dev/null) || return 1
  [ -n "$pods" ] || return 1
  digests=$(printf '%s\n' "$pods" | sed 's/.*sha256://' | sort -u | grep -c .)
  [ "$digests" = "1" ] || return 2
  printf '%s\n' "$pods" | head -1
}
RUNDIG=$(_running_digest); rc=$?
case "$rc" in
  0) say "running digest: $RUNDIG" ;;
  2) void "the oasgen-provider pods are running MORE THAN ONE image digest, so there is no single version under test. Mid-rollout is not a version." ;;
  *) void "could not determine the running image digest (rollout never completed, or no pod reported one). The Deployment's tag is what was REQUESTED, not what is running." ;;
esac


read_counts() {
  # Emits "pairs restarts head" on one line, or returns non-zero. The log read
  # is checked rather than discarded: an unreadable log and a quiet log are the
  # same empty string otherwise.
  local log pairs restarts head
  log=$(K -n "$NS" logs "$POD" --tail=-1 2>/dev/null) || return 1
  [ -n "$log" ] || return 1
  pairs=$(printf '%s\n' "$log" | grep -cE 'Applying CRD|Applied CRD') || pairs=0
  # ACTIVITY WITNESS. Without this, "no new pairs" is indistinguishable from
  # "the provider never ran" -- and under control-plane starvation on a loaded
  # box, never running is a real possibility that breaks nothing visible. Any
  # line from the RestDefinition controller proves it was awake.
  activity=$(printf '%s\n' "$log" | grep -cF 'managed/restdefinition.ogen.krateo.io') || activity=0
  # THE WORST DIRECTION OF THE THREE SITES THIS SCREEN FOUND: this is a
  # fingerprint the arm COMPARES, so a race does not garble a message, it
  # changes a verdict. `$log` is the pod's full log (`--tail=-1`), `head -1`
  # exits after one line, the printf takes EPIPE and pipefail promotes it --
  # and unlike the line above there is no `|| ` guard to absorb it.
  first_line=$(sed -n '1p' <<< "$log")
  head=$(cksum <<< "$first_line" | awk '{print $1}')
  restarts=$(K -n "$NS" get pod "$POD" -o jsonpath='{.status.containerStatuses[0].restartCount}' 2>/dev/null) || return 1
  [ -n "$restarts" ] || return 1
  printf '%s %s %s %s\n' "$pairs" "$restarts" "$head" "$activity"
}

bold "BASELINE"
B=$(read_counts) || void "could not read the provider log and restart count. An unreadable log and a quiet log are the same empty string, so this is not a measurement of zero."
read -r PB RB HB AB <<<"$B"
say "pairs=$PB restarts=$RB log-head-cksum=$HB controller-log-lines=$AB"
[ "$PB" -gt 0 ] || void "zero Applying/Applied pairs in the baseline. Either this provider has not applied a CRD since it started, or the phrases this probe greps for are not the phrases it logs -- and those read identically. Install the chart first, or check the log vocabulary."
ok "the instrument can see pairs: $PB in the baseline"

bold "WINDOW -- ${WINDOW}s with nothing changed"
say "changing nothing and waiting. Any pair appearing now had no trigger."
sleep "$WINDOW"

bold "AFTER"
A=$(read_counts) || void "could not re-read the provider log after the window."
read -r PA RA HA AA <<<"$A"
say "pairs=$PA restarts=$RA log-head-cksum=$HA controller-log-lines=$AA"

bold "VERDICT"
RESULT=$(classify_549 "$PB" "$PA" "$RB" "$RA" "$HB" "$HA" "$AB" "$AA")
WHY="${RESULT#*:}"
case "${RESULT%%:*}" in
  clean) ok "$WHY"; say "A measurement of ${IMG}, over ${WINDOW}s, and of nothing else."; exit 0 ;;
  found) bad "$WHY"; say "Nothing changed during the window and the provider did not restart, so these"; say "re-applications had no trigger. This is the #549 shape."; exit 1 ;;
  void)  void "$WHY" ;;
esac
