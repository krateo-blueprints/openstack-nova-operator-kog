#!/usr/bin/env python3
"""The create-unresolved-on-an-ANSWERABLE-kind arm.

WHY IT EXISTS. hack/probe-observed-generation.sh carries a must-be-absent reading (#339):
if any "and never will" log line names an existence-ANSWERABLE kind, that is a FINDING --
the check that upstream oasgen's permanent-unanswerable marking has not become too broad.
For an answerable kind to produce such a line THREE things must hold at once:

  (1) the krateo.io/external-create-pending marker is on the CR
        unstructured-runtime worker.go:811  `if meta.ExternalCreateIncomplete(el)` wraps
        EVERYTHING from :812 on (the existence check, the :920 unanswerable early return and
        the :947 escalation); meta.go:307-313 returns false when pending.IsZero().
  (2) an observe error
  (3) IsExistenceUnanswerable(obsErr) is true
        upstream's fix makes this FALSE for answerable kinds; that is what the reading tests.

In this chart's only existing configuration (every kind against the unroutable
https://nova.invalid) condition (1) is ALSO false for the one answerable kind, because it
fails at Observe so no create is ever attempted and no marker is ever set. MEASURED, run
46427913993, oasgen 1.5.1:
    ComputeVolumeAttachment/og-probe-computevolumeattachment
        marker=FALSE  markerAge=?  readyReason=ObserveFailed  msgClass=other
So the #339 reading reports PASS whether or not upstream's fix is right: its pass is pinned
by construction. (Cites above are peer-reported from upstream's tree, NOT re-read here.)

THIS ARM puts ComputeVolumeAttachment into the marked-and-past-bound state against a
RESPONDING endpoint, so the :947 escalation is actually reachable and the must-be-absent
reading becomes falsifiable.

THE CONTROL MUST ANSWER A DECLARED STATUS. Run 46442112754 (oasgen 1.5.1) answered the control 201 and
the control FAILED: the marker was present. Cause (measured): the create operation declares ONLY 200
and upstream's HasValidStatusCode is an EXACT MATCH against the declared 2xx codes merged with the
verb's successCodes, not a 2xx range check, so 201 was as undeclared as the subject's 202 and could
not discriminate. precheck now asserts the dual: CONTROL_STATUS must be in the declared set, else
void:control-status-not-declared.

THE CREATE IS ANSWERED 202 WITH NO BODY (a decision, not a default). A 202 with no body is a
COMPLETED response that carries no identifier: the create outcome cannot be resolved into one,
which is the genuine "create outcome unknown" shape the marker exists for, and it is real Nova
behaviour for some operations. An accept-then-timeout would instead leave the request IN
FLIGHT and produce a TRANSPORT failure, a different condition.

ARMS
  subject  ComputeVolumeAttachment, create answered 202 + empty body, GET answers 404.
           MEASUREMENT, not pass/fail: does the :947 escalation fire on an answerable kind
           with a configured bound?
  control  the same kind, create answered 200 (CONTROL_STATUS: a status the document DECLARES, read
           from the document by precheck, never assumed) + a body carrying the identifier, GET then 200.
           Must show NO marker and NO escalation: it proves the subject's marker came from the
           ambiguous create and not from the kind.

VERDICT VOCABULARY, four words, never conflated:
  VOID      nothing was measured (configuration did not produce the state, bound not delivered,
            window short, stand-in saw nothing, unreadable input). NEVER "did not fire".
  PASS      the control held.
  MEASURED  the subject's escalation fired exactly once as a Warning event + Info line.
  FINDING   a prediction was contradicted: over-broad marking ("and never will" on an
            answerable kind), not fired past the bound with the "checked again on every
            resync" message, duplicate / log-without-event / event-without-log /
            non-Warning, or a control that was marked or escalated.

TWO UNIT TRAPS, BOTH MEASURED, both handled in dur_seconds():
  - createOutcomeUnresolvedAfter=0 means the 15-MINUTE DEFAULT, not "disabled". A zero read back
    is VOID (bound not delivered), never "no bound".
  - The controller's `Starting.` line emits the raw duration as integer NANOSECONDS
    (60000000000 = 60s; a bare 60 is 60 NANOseconds and is refused), while the escalation line's
    `bound` field is a duration STRING ("15m0s"). dur_seconds() is a PORT of the function of
    the same name in hack/probe-observed-generation.sh; the self-test extracts that function
    from the script and runs it beside this port over a vector, so a drift between them fails.

EXIT CODES of `analyse`: 0 every arm PASS/MEASURED; 1 at least one FINDING (and no VOID);
2 any VOID (outranks 1); 5 credential literal found in the controller logs; 64 usage.

SUBCOMMANDS
  mock [--port N]                      the request-logging stand-in; one JSON line per request
  sample <arm>                         one status sample of the arm's CR (needs kubectl)
  analyse --mock-log F --samples F --ctl-log F --bound B --window S [--events F]
  precheck --rendered FILE             the 202 precondition (branches A/B/C), before the cluster
  window-check <window_s> <bound> [resync_s]   refuse a short window BEFORE the cluster (rc 2)
  token-gate <ABSENT|UNREADABLE|b64>   the credential gate (exit 0 PROCEED, 2 VOID)
  --self-test                          offline
"""
import base64
import copy
import http.server
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request

EXIT_OK, EXIT_FINDING, EXIT_VOID, EXIT_CRED, EXIT_USAGE = 0, 1, 2, 5, 64

GROUP = "nova.openstack.krateo.io"
NS = "krateo-system"
PROJ = "p"
PLACEHOLDER = "placeholder"
PLACEHOLDER_B64 = base64.b64encode(PLACEHOLDER.encode()).decode()
SELFCHECK_UA = "cua-arm-selfcheck"
REASON = "CreateOutcomeUnresolved"
MARKER = "krateo.io/external-create-pending"
# The four tracking annotations, AnnotationKeyExternalCreate{Pending,Succeeded,Failed,NotRequested}
# (unstructured-runtime v1.38.1 pkg/meta/meta.go:29,38,43,52 -- VERIFIED against the source).
CREATE_OTHERS = ("krateo.io/external-create-succeeded", "krateo.io/external-create-failed", "krateo.io/external-create-not-requested")
CREATE_KEYS = (MARKER,) + CREATE_OTHERS
_RFC3339 = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:\d\d)$")


def _ts(v):
    """RFC3339 -> aware datetime, else None (Go's time.Parse(time.RFC3339) would give the zero time)."""
    import datetime
    if not isinstance(v, str):
        return None
    m = _RFC3339.match(v)
    if not m:
        return None
    try:
        return datetime.datetime.fromisoformat(m.group(1) + (m.group(2) or "")[:7] + ("+00:00" if m.group(3) == "Z" else m.group(3)))
    except ValueError:
        return None


def create_state(ann):
    """THE REAL PREDICATE, not presence: unstructured-runtime v1.38.1 pkg/meta/meta.go:307-322 (verified).
    ExternalCreateIncomplete = pending is set AND pending is STRICTLY NEWER than max(succeeded, failed,
    not-requested). The -pending annotation is NOT removed on a normal successful create (the only removal
    is worker.go's recovery else-branch), so a create that SUCCEEDED still carries it: presence is not
    incompleteness.
      incomplete | complete (a tie is complete) | no-pending | unparseable (a PRESENT value is not RFC3339:
      Go would read it as the zero time; we say VOID for that CR, never either answer) | unreadable."""
    if not isinstance(ann, dict):
        return "unreadable"
    if MARKER not in ann:
        return "no-pending"
    if any(k in ann and _ts(ann[k]) is None for k in CREATE_KEYS):
        return "unparseable"
    others = [_ts(ann[k]) for k in CREATE_OTHERS if k in ann]
    return "incomplete" if (not others or _ts(ann[MARKER]) > max(others)) else "complete"


def states_of(samples):
    return [create_state(s.get("ann")) for s in samples]
DEFAULT_RESYNC_S = 180      # only the PRE-CLUSTER window check uses this; analysis reads Starting.
SLACK_S = 60
MIN_SAMPLES = 8

ARMS = {
    "subject": dict(cr="cua-subject", srv="srv-subject", vol="vol-subject"),
    "control": dict(cr="cua-control", srv="srv-control", vol="vol-control"),
}
ORDER = ["subject", "control"]


# ---------------------------------------------------------------------------
# DURATIONS. A port of dur_seconds() in hack/probe-observed-generation.sh.
# ---------------------------------------------------------------------------
def dur_seconds(v):
    """-> int seconds, or None if it cannot be read exactly.
    Bare integer = NANOSECONDS (whole seconds only, at most 15 digits); else h/m/s units."""
    v = "" if v is None else str(v)
    if not v or re.search(r"[^0-9hms]", v):
        return None
    if v.isdigit():
        if len(v) > 15:
            return None
        n = int(v)
        return n // 1_000_000_000 if n % 1_000_000_000 == 0 else None
    t, s = 0, v
    while s:
        m = re.match(r"([0-9]+)([hms])", s)
        if not m:
            return None
        t += int(m.group(1)) * {"h": 3600, "m": 60, "s": 1}[m.group(2)]
        s = s[m.end():]
    return t


def min_window(bound_s, resync_s):
    return bound_s + resync_s + SLACK_S


def kv(line, key):
    """First value of key in a JSON or logfmt line, else None. JSON is parsed, not grepped."""
    try:
        o = json.loads(line)
        if isinstance(o, dict) and key in o:
            return str(o[key])
        if isinstance(o, dict):
            return None
    except ValueError:
        pass
    m = re.search(r'(?:^|[^A-Za-z0-9_])"?%s"?[:=] *"?([^", }]+)' % re.escape(key), line)
    return m.group(1) if m else None


# ---------------------------------------------------------------------------
# THE STAND-IN
# ---------------------------------------------------------------------------
class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.created = set()


def arm_by_srv(srv):
    for a, d in ARMS.items():
        if d["srv"] == srv:
            return a
    return ""


CONTROL_STATUS = 200


def respond(method, path, state):
    """-> (code, obj|None, arm). The subject's create is 202 with NO BODY; its GET is 404.
    The control's create is CONTROL_STATUS (200, declared) with an identifier, and its GET then answers 200."""
    pre = "/v2.1/%s/servers/" % PROJ
    p = path.split("?")[0]
    if not p.startswith(pre):
        return 404, {"error": "unmatched path"}, ""
    rest = p[len(pre):]
    m = re.fullmatch(r"([^/]+)/os-volume_attachments(?:/([^/]+))?", rest)
    if not m:
        return 404, {"error": "unmatched path"}, ""
    srv, vol = m.group(1), m.group(2)
    arm = arm_by_srv(srv)
    if not arm:
        return 404, {"error": "unknown server"}, ""
    d = ARMS[arm]
    att = {"volumeAttachment": {"id": d["vol"], "volumeId": d["vol"], "serverId": d["srv"], "device": "/dev/vdb"}}
    if vol is None and method == "POST":
        if arm == "subject":
            return 202, None, arm
        with state.lock:
            state.created.add(arm)
        return CONTROL_STATUS, att, arm
    if vol == d["vol"] and method == "GET":
        with state.lock:
            have = arm in state.created
        if have:
            return 200, att, arm
        return 404, {"itemNotFound": {"message": "Volume attachment not found", "code": 404}}, arm
    if vol == d["vol"] and method == "DELETE":
        with state.lock:
            had = arm in state.created
            state.created.discard(arm)
        return (202, None, arm) if had else (404, {"itemNotFound": {"message": "not found", "code": 404}}, arm)
    if vol is None and method == "GET":
        return 200, {"volumeAttachments": []}, arm
    return 405, {"error": "method"}, arm


def make_server(port, host="0.0.0.0", clock=time.time, sink=None):
    sink = sink or (lambda line: (sys.stdout.write(line + "\n"), sys.stdout.flush()))
    state = State()

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _do(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                self.rfile.read(n)
            code, obj, arm = respond(self.command, self.path, state)
            data = b"" if obj is None else json.dumps(obj).encode()
            # METHOD, PATH, ARM, CODE, User-Agent only: never a header value, never a body.
            sink(json.dumps({"ts": clock(), "m": self.command, "p": self.path.split("?")[0], "arm": arm,
                             "code": code, "ua": self.headers.get("User-Agent", "")}))
            self.send_response(code)
            if data:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if data:
                self.wfile.write(data)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _do

    srv = http.server.ThreadingHTTPServer((host, port), H)
    srv.daemon_threads = True
    return srv


# ---------------------------------------------------------------------------
# READERS
# ---------------------------------------------------------------------------
def load_jsonl(path):
    """-> list of dicts, or None if the file cannot be read (UNREAD, not empty)."""
    try:
        f = open(path)
    except OSError:
        return None
    out = []
    with f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if isinstance(o, dict):
                out.append(o)
    return out


def read_text(path):
    try:
        with open(path, errors="replace") as f:
            return f.read()
    except OSError:
        return None


def condense(obj):
    md = obj.get("metadata") or {}
    ann = md.get("annotations")
    ann = ann if isinstance(ann, dict) else {}
    conds = []
    for c in (obj.get("status") or {}).get("conditions") or []:
        if isinstance(c, dict):
            conds.append({"type": c.get("type", ""), "status": c.get("status", ""),
                          "reason": c.get("reason", ""), "message": str(c.get("message", ""))[:800]})
    st = obj.get("status")
    raw = st.get("conditions") if isinstance(st, dict) else None
    return {"ann": {k: ann[k] for k in CREATE_KEYS if k in ann}, "annotations_readable": isinstance(md.get("annotations"), (dict, type(None))),
            "conds": conds, "conds_read": isinstance(raw, list)}


def sample_once(arm):
    plural = "computevolumeattachments"
    cmd = ["kubectl"] + (["--context", os.environ["KCTX"]] if os.environ.get("KCTX") else []) + \
          ["-n", NS, "get", "%s.%s" % (plural, GROUP), ARMS[arm]["cr"], "-o", "json"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            return {"t": time.time(), "arm": arm, "ok": False, "why": "kubectl rc %d: %s" % (r.returncode, r.stderr.strip()[:200])}
        d = condense(json.loads(r.stdout))
        d.update(t=time.time(), arm=arm, ok=True)
        return d
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        return {"t": time.time(), "arm": arm, "ok": False, "why": str(e)[:200]}


def cond(sample, typ):
    for c in sample.get("conds", []):
        if c["type"] == typ:
            return c
    return None


def msg_class(m):
    """-> unanswerable | incomplete | other | unreadable. Both substrings present = other."""
    if not m or m in ("unreadable", "none"):
        return "unreadable"
    u, i = "and never will" in m, "checked again on every resync" in m
    if u and not i:
        return "unanswerable"
    if i and not u:
        return "incomplete"
    return "other"


def starting_names(ctl_text):
    """-> sorted deploymentName values of the Starting. lines (the controller names itself)."""
    names = set()
    for l in (ctl_text or "").splitlines():
        if "Starting" in l:
            n = kv(l, "deploymentName")
            # EMPTY IS UNAVAILABLE, NOT A NAME. oasgen 1.5.1 logs "deploymentName":"" on every
            # Starting. line (measured on run 46437783426 and every capture before it): the key is
            # present and the VALUE is empty. Presence was mistaken for usefulness once already.
            if n is not None and n.strip() != "":
                names.add(n)
    return sorted(names)


def starting_info(ctl_text):
    """-> (bound values [raw str], resync values [raw str]) from every Starting. line.
    resyncInterval is integer NANOSECONDS too (180000000000 = 180s); dur_seconds handles both."""
    bounds, resyncs = [], []
    for l in (ctl_text or "").splitlines():
        if "Starting" not in l:
            continue
        b = kv(l, "createOutcomeUnresolvedAfter")
        if b is not None:
            bounds.append(b)
        r = kv(l, "resyncInterval")
        if r is not None:
            resyncs.append(r)
    return bounds, resyncs


def bound_gate(requested, bounds, resyncs):
    """-> ('PROCEED', bound_s, resync_s, note) | ('VOID', None, None, why).
    Both values are compared in SECONDS, and BOTH unit forms are accepted."""
    req = dur_seconds(requested) if requested else None
    if req is None:
        return ("VOID", None, None, "the requested bound %r is not a readable duration (a bare integer is NANOSECONDS, "
                "so write 60s)" % (requested,))
    if req == 0:
        return ("VOID", None, None, "the requested bound is 0, which means the 15-minute DEFAULT and not 'disabled'; "
                "this arm needs a short bound delivered")
    if not bounds:
        return ("VOID", None, None, "no Starting. line carried createOutcomeUnresolvedAfter, so the bound in force is UNKNOWN")
    secs = []
    for b in bounds:
        s = dur_seconds(b)
        if s is None:
            return ("VOID", None, None, "Starting. printed createOutcomeUnresolvedAfter=%s, which is not a readable duration" % b)
        secs.append(s)
    if len(set(secs)) != 1:
        return ("VOID", None, None, "the controllers disagree on createOutcomeUnresolvedAfter (%s)" % sorted(set(secs)))
    if secs[0] == 0:
        return ("VOID", None, None, "Starting. read the bound back as 0 (%s): that is the 15-minute DEFAULT, NOT 'no bound'; "
                "the bound was NOT DELIVERED" % bounds[0])
    if secs[0] != req:
        return ("VOID", None, None, "BOUND NOT DELIVERED: requested %s (%ds) but Starting. reads %s (%ds)" % (requested, req, bounds[0], secs[0]))
    rs = [dur_seconds(r) for r in resyncs]
    if not rs or any(r is None or r <= 0 for r in rs):
        return ("VOID", None, None, "no readable resyncInterval on a Starting. line, and the arm does not hardcode one")
    if len(set(rs)) != 1:
        return ("VOID", None, None, "the controllers disagree on resyncInterval (%s)" % sorted(set(rs)))
    return ("PROCEED", secs[0], rs[0], "requested %s, Starting. reads %s (equal: %ds); resync %ds" % (requested, bounds[0], secs[0], rs[0]))


def esc_lines(ctl_text, cr):
    pat = re.compile(r"(^|[^A-Za-z0-9-])%s([^A-Za-z0-9-]|$)" % re.escape(cr))
    return [l for l in (ctl_text or "").splitlines() if REASON in l and "pendingAge" in l and pat.search(l)]


def never_will_lines(ctl_text, cr):
    pat = re.compile(r"(^|[^A-Za-z0-9-])%s([^A-Za-z0-9-]|$)" % re.escape(cr))
    return [l for l in (ctl_text or "").splitlines() if "and never will" in l and pat.search(l)]


def events_for(events_obj, cr):
    """-> (total, warning, non_warning) for REASON on that CR; counts summed."""
    tot = w = nw = 0
    for e in (events_obj or {}).get("items", []) or []:
        if (e.get("involvedObject") or {}).get("name") == cr and e.get("reason") == REASON:
            c = e.get("count") or 1
            tot += c
            if e.get("type") == "Warning":
                w += c
            else:
                nw += c
    return tot, w, nw


def create_reqs(reqs, arm):
    return [r for r in reqs if r.get("arm") == arm and r.get("m") == "POST" and str(r.get("p", "")).endswith("/os-volume_attachments")]


def judge_subject(reqs, samples, events, ctl, bound_s, resync_s, rd_obj=None):
    cr = ARMS["subject"]["cr"]
    rep = {"arm": "subject", "role": "MEASUREMENT"}
    cs = create_reqs(reqs, "subject")
    rep["create_requests"] = len(cs)
    rep["create_codes"] = sorted({r.get("code") for r in cs})
    if not cs:
        rep.update(verdict="VOID", why="the stand-in received ZERO create requests for the subject, so the configuration failed and the create was never answered 202")
        return rep
    ok = sorted([s for s in samples if s.get("arm") == "subject" and s.get("ok")], key=lambda s: s["t"])
    rep["samples_ok"] = len(ok)
    if len(ok) < MIN_SAMPLES:
        rep.update(verdict="VOID", why="only %d readable subject status samples (need >= %d)" % (len(ok), MIN_SAMPLES))
        return rep
    # ExistenceAnswerable is a condition on the RestDefinition (oasgen-provider
    # go/oasgen-provider/internal/controllers/restdefinition/unanswerable_existence.go: type :43, set
    # :157 False / :176 True, existenceConditionFor takes the *RestDefinition*), NEVER on the CR: a 40-sample
    # run saw only ['Ready', 'Synced'] on the CR. THREE distinct non-True states, never one "missing": a
    # reader must tell a kind whose RestDefinition does not report it (itself a finding to report upstream)
    # from one that reports it False, from a RestDefinition we could not read at all.
    st, cnd = rd_answerability(rd_obj)
    rep["existence_answerable"] = st
    rep["existence_answerable_source"] = "RestDefinition"
    if st == "no-restdefinition":
        rep.update(verdict="VOID", why="void:restdefinition-unreadable -- no RestDefinition (or not exactly one) for kind ComputeVolumeAttachment was supplied, so ExistenceAnswerable cannot be read")
        return rep
    if st == "unreadable":
        rep.update(verdict="VOID", why="void:existence-answerable-conditions-unreadable -- the RestDefinition's status.conditions is not a readable list (or the condition's status is neither True nor False), so ExistenceAnswerable cannot be read")
        return rep
    if st == "absent":
        rep.update(verdict="VOID", why="void:existence-answerable-absent -- the RestDefinition is readable (condition types seen: %s) but carries NO ExistenceAnswerable condition: the controller does not report it. If the control is clean this is itself a finding about an existence-answerable kind" % (cnd or "none"))
        rep["condition_types_seen"] = cnd
        return rep
    rep["existence_answerable_condition"] = {"reason": cnd.get("reason", ""), "message": cnd.get("message", "")}
    if st != "True":
        rep.update(verdict="VOID", why="void:existence-answerable-not-true -- the RestDefinition's condition is PRESENT with status %r (reason %r), so the kind is reported unanswerable; it is not the answerable kind this arm is about" % (st, cnd.get("reason", "")))
        return rep
    states = states_of(ok)
    rep["create_states"] = {k: states.count(k) for k in sorted(set(states))}
    if "unparseable" in states or "unreadable" in states:
        rep.update(verdict="VOID", why="void:create-annotation-unparseable -- a create-tracking annotation on the subject is present but is not an RFC3339 timestamp (or the annotations are unreadable), so 'create incomplete' cannot be computed; neither answer is given")
        return rep
    marked = [s for s, c in zip(ok, states) if c == "incomplete"]
    if not marked:
        rep.update(verdict="VOID", why="the subject was NEVER create-incomplete (%s newer than succeeded/failed/not-requested never held; states seen %s): the configuration failed to produce the marked state. This is NOT 'the escalation did not fire'" % (MARKER, rep["create_states"]))
        return rep
    first_marked = marked[0]["t"]
    span = ok[-1]["t"] - first_marked
    rep["marker_first_seen_s_before_end"] = round(span, 1)
    need = min_window(bound_s, resync_s)
    rep["span_needed_s"] = need
    nlog_lines = esc_lines(ctl, cr) if ctl is not None else None
    tot, w, nw = events_for(events, cr) if events is not None else (None, None, None)
    rep["escalation_log_lines"] = "UNREAD" if nlog_lines is None else len(nlog_lines)
    rep["escalation_events"] = "UNREAD" if tot is None else tot
    if nlog_lines is None or tot is None:
        rep.update(verdict="VOID", why="the controller log or the events were unreadable, so 'fired' and 'did not fire' are both unanswerable")
        return rep
    fired = len(nlog_lines) > 0 or tot > 0
    if not fired and span < need:
        rep.update(verdict="VOID", why="marker visible for only %.0fs, less than bound + one resync + slack (%ds): window too short. This is NOT 'did not fire'" % (span, need))
        return rep
    rc_seen = any((cond(s, "Ready") or {}).get("reason") == REASON for s in ok)
    rep["ready_reason_seen"] = rc_seen
    if fired:
        for l in nlog_lines:
            b = kv(l, "bound")
            bs = dur_seconds(b) if b is not None else None
            if b is not None and bs != bound_s:
                rep.update(verdict="VOID", why="the escalation line's bound %r (string form, %s s) is not the configured bound (%ds): the bound in force differs" % (b, bs, bound_s))
                return rep
        if len(nlog_lines) > 1 or tot > 1:
            rep.update(verdict="FINDING", why="DUPLICATE escalation (log=%d, events=%d)" % (len(nlog_lines), tot))
        elif nw > 0:
            rep.update(verdict="FINDING", why="EVENT-NOT-WARNING (%d)" % nw)
        elif len(nlog_lines) == 1 and tot == 0:
            rep.update(verdict="FINDING", why="LOG-WITHOUT-EVENT")
        elif len(nlog_lines) == 0 and tot == 1:
            rep.update(verdict="FINDING", why="EVENT-WITHOUT-LOG")
        else:
            rep.update(verdict="MEASURED", why="the escalation FIRED on an answerable kind with a configured bound (%ds): 1 Info line, 1 Warning event, condition reason %s %s. First observation of this; a measurement, not a pass" % (
                bound_s, REASON, "seen" if rc_seen else "NOT SEEN in the samples (sampling cadence can miss it)"))
        return rep
    last = [(cond(s, "Ready") or {}).get("message", "") for s in ok if cond(s, "Ready")]
    mc = msg_class(last[-1] if last else "")
    rep["ready_message_class"] = mc
    nw_lines = len(never_will_lines(ctl, cr))
    rep["never_will_log_lines"] = nw_lines
    if mc == "unanswerable":
        rep.update(verdict="FINDING", why="OVER-BROAD MARKING: the escalation did not fire and the Ready message says 'and never will' on a kind that reports ExistenceAnswerable=True (%d such log line(s)). This is the defect #339's must-be-absent reading could not reach" % nw_lines)
    elif mc == "incomplete":
        rep.update(verdict="FINDING", why="NOT FIRED PAST THE BOUND: marker visible %.0fs (>= %ds) and the message says 'checked again on every resync', where the escalation is reachable" % (span, need))
    else:
        rep.update(verdict="VOID", why="did not fire and the condition message is unrecognised (%s): neither branch can be named" % mc)
    return rep


def rd_answerability(rd):
    """-> (state, detail). state: True | False | absent | unreadable | no-restdefinition.
    rd is the RestDefinition object for the kind under test (or None). detail is the condition dict for
    True/False, the sorted list of condition types for absent, else None."""
    rd = pick_rd(rd)    # a List or a single RestDefinition; exactly one for the kind or none
    if not isinstance(rd, dict):
        return "no-restdefinition", None
    conds = (rd.get("status") or {}).get("conditions") if isinstance(rd.get("status") or {}, dict) else None
    if not isinstance(conds, list):
        return "unreadable", None
    c = [x for x in conds if isinstance(x, dict) and x.get("type") == "ExistenceAnswerable"]
    if not c:
        return "absent", sorted({str(x.get("type")) for x in conds if isinstance(x, dict)})
    if c[0].get("status") not in ("True", "False"):
        return "unreadable", None
    return c[0]["status"], c[0]


def pick_rd(doc, suffix="-volume-attachment"):
    """The RestDefinition for the kind under test from a `kubectl get restdefinitions -o json` list (or a
    single object). Exactly one match or None -- two would be an ambiguous reading."""
    if not isinstance(doc, dict):
        return None
    items = doc.get("items") if doc.get("kind") == "List" or isinstance(doc.get("items"), list) else [doc]
    m = [i for i in (items or []) if isinstance(i, dict) and ((i.get("spec") or {}).get("resource") or {}).get("kind") == "ComputeVolumeAttachment"]
    return m[0] if len(m) == 1 else None


def judge_control(reqs, samples, events, ctl, bound_s, resync_s):
    cr = ARMS["control"]["cr"]
    rep = {"arm": "control", "role": "CONTROL"}
    cs = create_reqs(reqs, "control")
    rep["create_requests"] = len(cs)
    if not cs:
        rep.update(verdict="VOID", why="the stand-in received ZERO create requests for the control, so 'no marker' proves nothing")
        return rep
    if not any(r.get("code") == CONTROL_STATUS for r in cs):
        rep.update(verdict="VOID", why="no control create was answered %d (codes %s), so the outcome was never resolvable" % (CONTROL_STATUS, sorted({r.get("code") for r in cs})))
        return rep
    ok = sorted([s for s in samples if s.get("arm") == "control" and s.get("ok")], key=lambda s: s["t"])
    rep["samples_ok"] = len(ok)
    if len(ok) < MIN_SAMPLES:
        rep.update(verdict="VOID", why="only %d readable control status samples (need >= %d)" % (len(ok), MIN_SAMPLES))
        return rep
    span = ok[-1]["t"] - ok[0]["t"]
    need = min_window(bound_s, resync_s)
    if span < need:
        rep.update(verdict="VOID", why="the control was watched for %.0fs, less than bound + resync + slack (%ds): too short to say 'quiet'" % (span, need))
        return rep
    if ctl is None or events is None:
        rep.update(verdict="VOID", why="the controller log or events were unreadable")
        return rep
    nlog = len(esc_lines(ctl, cr))
    tot, _, _ = events_for(events, cr)
    states = states_of(ok)
    rep["create_states"] = {k: states.count(k) for k in sorted(set(states))}
    if "unparseable" in states or "unreadable" in states:
        rep.update(verdict="VOID", why="void:create-annotation-unparseable -- a create-tracking annotation on the control is not an RFC3339 timestamp (or the annotations are unreadable), so 'create incomplete' cannot be computed")
        return rep
    marked = "incomplete" in states
    rep.update(marker_seen=marked, escalation_log_lines=nlog, escalation_events=tot)
    if marked:
        rep.update(verdict="FINDING", why="the CONTROL is create-INCOMPLETE (%s newer than succeeded/failed/not-requested) although its create was answered %d (a status the document declares) with an identifier: the incompleteness is not specific to the ambiguous create, so the subject's proves nothing" % (MARKER, CONTROL_STATUS))
    elif nlog or tot:
        rep.update(verdict="FINDING", why="UNMARKED CR ESCALATED (log=%d, events=%d)" % (nlog, tot))
    else:
        rep.update(verdict="PASS", why="never create-incomplete and no escalation over %.0fs after a resolvable %d create (states %s; a -pending left beside a newer -succeeded is COMPLETE, not a finding)" % (span, CONTROL_STATUS, rep["create_states"]))
    return rep


def analyse(reqs, samples, events_obj, ctl, requested, window_s, rd_obj=None, ctl_deployments=None):
    """-> (report, rc). Any of reqs/samples/ctl None means UNREAD."""
    rep = {"arms": [], "notes": []}
    if reqs is None or samples is None:
        rep["verdict"] = "VOID"
        rep["why"] = "the stand-in log or the samples were unreadable"
        return rep, EXIT_VOID
    own = [r for r in reqs if r.get("ua") == SELFCHECK_UA]
    reqs = [r for r in reqs if r.get("ua") != SELFCHECK_UA]
    if own:
        rep["notes"].append("%d of the stand-in's own reachability-check request(s) excluded" % len(own))
    if not reqs:
        rep["verdict"] = "VOID"
        rep["why"] = "the stand-in received ZERO requests from the controller: the instrument was never reached"
        return rep, EXIT_VOID
    if ctl is None:
        rep["verdict"] = "VOID"
        rep["why"] = "no controller log, so the bound delivered cannot be read back from Starting."
        return rep, EXIT_VOID
    names = starting_names(ctl)
    rep["controllers"] = names
    if names:
        # the name IS populated: it must be exactly one volume-attachment controller.
        if len(names) != 1 or not re.search(r"volume-?attachment", names[0], re.I):
            rep["verdict"] = "VOID"
            rep["why"] = "the Starting. deploymentName values are %s: exactly one volume-attachment controller was expected, so the log may be another deployment's" % names
            return rep, EXIT_VOID
        rep["attribution"] = "by-deploymentName"
    elif ctl_deployments == 1:
        # UNAVAILABLE (empty/absent on every Starting. line): attribute by the collection pattern,
        # which is only sound if EXACTLY ONE deployment matched it.
        rep["attribution"] = "by-pattern (deploymentName unavailable)"
    else:
        rep["verdict"] = "VOID"
        rep["why"] = ("deploymentName is unavailable on every Starting. line and the number of deployments matching the "
                      "collection pattern is %s, not exactly 1: the log cannot be attributed to the volume-attachment controller"
                      % ("UNKNOWN" if ctl_deployments is None else ctl_deployments))
        return rep, EXIT_VOID
    rep["notes"].append("controller attribution: %s" % rep["attribution"])
    bounds, resyncs = starting_info(ctl)
    st, bound_s, resync_s, note = bound_gate(requested, bounds, resyncs)
    rep["bound_gate"] = "%s: %s" % (st, note)
    if st != "PROCEED":
        rep["verdict"] = "VOID"
        rep["why"] = note
        return rep, EXIT_VOID
    rep["bound_s"], rep["resync_s"] = bound_s, resync_s
    try:
        w = int(window_s)
    except (TypeError, ValueError):
        w = -1
    if w < min_window(bound_s, resync_s):
        rep["verdict"] = "VOID"
        rep["why"] = "window %ss is shorter than bound + one resync + slack (%ds)" % (window_s, min_window(bound_s, resync_s))
        return rep, EXIT_VOID
    rep["arms"].append(judge_subject(reqs, samples, events_obj, ctl, bound_s, resync_s, rd_obj))
    rep["arms"].append(judge_control(reqs, samples, events_obj, ctl, bound_s, resync_s))
    cred = sum(1 for l in ctl.splitlines() if PLACEHOLDER in l)
    rep["credential_literal_lines"] = cred
    vs = [a["verdict"] for a in rep["arms"]]
    if cred:
        rep["verdict"] = "CREDENTIAL-FINDING"
        return rep, EXIT_CRED
    if "VOID" in vs:
        rep["verdict"] = "VOID"
        return rep, EXIT_VOID
    if "FINDING" in vs:
        rep["verdict"] = "FINDING"
        return rep, EXIT_FINDING
    rep["verdict"] = "OK"
    return rep, EXIT_OK


def print_report(rep):
    print("bound gate:", rep.get("bound_gate", "n/a"))
    for n in rep.get("notes", []):
        print("note:", n)
    if not rep["arms"]:
        print("VOID/ABORT:", rep.get("why"))
    for a in rep["arms"]:
        print("%-8s %-9s %s" % (a["arm"], a["verdict"], a["why"]))
        print("         detail:", json.dumps({k: v for k, v in a.items() if k not in ("arm", "verdict", "why")}, sort_keys=True))
    print("OVERALL: %s" % rep.get("verdict"))


def token_gate(state):
    if state == "UNREADABLE":
        return EXIT_VOID, "VOID: the token Secret could not be read, so it cannot be shown to be the placeholder. Nothing was created."
    if state == "ABSENT":
        return EXIT_OK, "PROCEED: no token Secret exists; this arm creates it as the placeholder"
    if state == PLACEHOLDER_B64:
        return EXIT_OK, "PROCEED: the token Secret is exactly the placeholder"
    return EXIT_VOID, "VOID: the token Secret is NOT the placeholder. Refusing: this arm is credential-free. Nothing was created."


# ---------------------------------------------------------------------------
# THE 202 PRECONDITION. A 202 is only the "outcome unresolved" input if OUR document leaves it
# undeclared. HasValidStatusCode is an EXACT MATCH against the OAS-declared 2xx codes merged with
# the verb's successCodes (peer-reported: validators.go:139-146, builder.go:38), not a 2xx range.
#   A (wanted)  202 declared nowhere -> unexpected status -> the call errors -> outcome unresolved,
#               marker stays, :811 true, :920 false (answerable), :947 reached.
#   B (silent)  202 declared on create / in successCodes -> a SUCCESS with no body
#               (restResources.go:2036) -> create-succeeded stamped -> :811 never opens.
#   C (silent)  create verb declares async config -> a 202 is an operation handle and existence
#               reports "async operation still in flight" (exists.go:131), returning at
#               worker.go:872 before :920 and :947.
# Both B and C look exactly like "the escalation did not fire", so they are asserted away BEFORE
# any cluster exists, from the artifacts (the OAS document, the rendered RestDefinition), never
# from the stand-in, which is what we control rather than what decides.
# ---------------------------------------------------------------------------
def _walk_keys(o, pred):
    if isinstance(o, dict):
        for k, v in o.items():
            if pred(str(k)) or _walk_keys(v, pred):
                return True
    elif isinstance(o, list):
        return any(_walk_keys(x, pred) for x in o)
    return False


def declared_codes(oas, method, path):
    op = ((oas.get("paths") or {}).get(path) or {}).get(method.lower())
    if not isinstance(op, dict):
        return None
    return {str(k) for k in (op.get("responses") or {})}


def declares_202(codes):
    return "202" in codes or "2XX" in {c.upper() for c in codes}


def verb_of(rd, action):
    for v in ((rd.get("spec") or {}).get("resource") or {}).get("verbsDescription") or []:
        if isinstance(v, dict) and v.get("action") == action:
            return v
    return None


def precheck(oas, rd):
    """-> (rc, [lines]). VOID reasons are distinct so a reader knows which branch they are in."""
    out, void = [], []
    cv, dv = verb_of(rd, "create"), verb_of(rd, "delete")
    if cv is None or dv is None:
        return EXIT_VOID, ["void:verb-missing -- the RestDefinition has no create and/or delete verb to read"]
    cc = declared_codes(oas, cv.get("method", ""), cv.get("path", ""))
    dc = declared_codes(oas, dv.get("method", ""), dv.get("path", ""))
    if cc is None or dc is None:
        return EXIT_VOID, ["void:operation-not-in-document -- create/delete %s %s / %s %s is not an operation of the OAS document" % (
            cv.get("method"), cv.get("path"), dv.get("method"), dv.get("path"))]
    out.append("create %s %s declares %s; delete %s %s declares %s" % (cv.get("method"), cv.get("path"), sorted(cc), dv.get("method"), dv.get("path"), sorted(dc)))
    # The control that makes an "absent" reading a reading: the detector must SEE a 202 on the
    # delete operation of this same document, or it is a parser that cannot see 202.
    if not declares_202(dc):
        void.append("void:detector-not-validated -- the delete operation declares no 202 in this document, so the detector has no positive control here and 'absent on create' would be unreadable")
    if declares_202(cc):
        void.append("void:create-declares-202 -- branch B: a declared 202 is a SUCCESS with no body, the create would be stamped succeeded and no marker would be set")
    sc = cv.get("successCodes")
    # THE DUAL: the control's status must be DECLARED (exact match against the declared 2xx codes
    # merged with successCodes, as upstream's HasValidStatusCode does), else it is as unresolved
    # as the subject.
    declared = {str(c) for c in cc} | {str(x) for x in (sc if isinstance(sc, list) else ([sc] if sc is not None else []))}
    if str(CONTROL_STATUS) not in declared:
        void.append("void:control-status-not-declared -- the control is answered %d but the create declares %s (successCodes %s): an exact-match check treats it as undeclared, the control would be as unresolved as the subject and could not discriminate" % (CONTROL_STATUS, sorted(cc), sc))
    if sc is not None and any(str(x) in ("202", "2XX") for x in (sc if isinstance(sc, list) else [sc])):
        void.append("void:successCodes-lists-202 -- branch B again, by the verb's successCodes")
    if _walk_keys(cv, lambda k: "async" in k.lower()):
        void.append("void:create-is-async -- branch C: the create verb declares async config, so a 202 is an operation handle and existence returns at worker.go:872 before :920 and :947")
    if void:
        return EXIT_VOID, out + void
    out.append("precheck OK: 202 is undeclared on create (branch A), successCodes does not list it, the create verb is not async; the detector saw 202 on delete; the control's %d is declared on create" % CONTROL_STATUS)
    return EXIT_OK, out


def render_docs(text):
    """Every document of a helm render or a `kubectl get -o yaml` List, flattened."""
    import yaml
    for d in yaml.safe_load_all(text):
        if isinstance(d, dict) and d.get("kind") == "List":
            for i in d.get("items") or []:
                yield i
        else:
            yield d


def load_rd_from_render(text, suffix="-volume-attachment"):
    for d in render_docs(text):
        if isinstance(d, dict) and d.get("kind") == "RestDefinition" and str((d.get("metadata") or {}).get("name", "")).endswith(suffix):
            return d
    return None


# ---------------------------------------------------------------------------
# SELF-TEST
# ---------------------------------------------------------------------------
def _fixture(*, subj_marker=True, subj_msg="checked again on every resync", subj_fire=True, subj_events=1,
             subj_log=1, ev_type="Warning", subj_create=202, ctl_create=True, ctl_code=200, conds_read=True, answerable_present=True, start_bound="60000000000",
             esc_bound="1m0s", answerable="True", ctl_marker=False, ctl_escalated=False, extra_ctl="", resync="180000000000", dname="nova-cua-volume-attachment-controller",
             requested="60s", window="600", subj_creates=1, n=40, step=15,
             subj_ann=None, ctl_ann=None, rd_missing=False):
    t0 = 1_000_000.0
    reqs = []
    for i in range(subj_creates):
        reqs.append({"ts": t0 + 5 + i, "m": "POST", "p": "/v2.1/p/servers/srv-subject/os-volume_attachments", "arm": "subject", "code": subj_create, "ua": "ctl"})
    reqs.append({"ts": t0 + 6, "m": "GET", "p": "/v2.1/p/servers/srv-subject/os-volume_attachments/vol-subject", "arm": "subject", "code": 404, "ua": "ctl"})
    if ctl_create:
        reqs.append({"ts": t0 + 5, "m": "POST", "p": "/v2.1/p/servers/srv-control/os-volume_attachments", "arm": "control", "code": ctl_code, "ua": "ctl"})
    samples = []
    for i in range(n):
        t = t0 + 10 + i * step
        # annotations as the CR carries them: pending alone is create-INCOMPLETE; subj_ann overrides.
        sa = (subj_ann if subj_ann is not None else {MARKER: "2026-11-30T10:00:00Z"}) if (subj_marker and i >= 1) else {}
        ca = ctl_ann if ctl_ann is not None else ({MARKER: "2026-11-30T10:00:00Z"} if ctl_marker else {})
        s = {"t": t, "arm": "subject", "ok": True, "ann": sa, "conds_read": True,
             # the CR NEVER carries ExistenceAnswerable (measured: types ['Ready','Synced'] over 40 samples)
             "conds": [{"type": "Ready", "status": "False", "reason": REASON if (subj_fire and t > t0 + 10 + 60 + 180) else "CreateOutcomeUnknown",
                        "message": subj_msg}, {"type": "Synced", "status": "False", "reason": "x", "message": ""}]}
        samples.append(s)
        samples.append({"t": t, "arm": "control", "ok": True, "ann": ca,
                        "conds": [{"type": "Ready", "status": "True", "reason": "Available", "message": ""}]})
    ctl = '{"level":"info","message":"Starting.","createOutcomeUnresolvedAfter":%s,"resyncInterval":%s,"deploymentName":"%s","workers":5}\n' % (start_bound, resync, dname)
    if subj_fire and subj_log:
        for _ in range(subj_log):
            ctl += '{"level":"info","message":"%s","name":"cua-subject","pendingSince":"2026-11-30T10:00:00Z","pendingAge":"4m3s","bound":"%s"}\n' % (REASON, esc_bound)
    if ctl_escalated:
        ctl += '{"level":"info","message":"%s","name":"cua-control","pendingAge":"4m","bound":"1m0s"}\n' % REASON
    ctl += extra_ctl
    items = []
    if subj_fire and subj_events:
        items.append({"involvedObject": {"name": "cua-subject"}, "reason": REASON, "type": ev_type, "count": subj_events})
    if ctl_escalated:
        items.append({"involvedObject": {"name": "cua-control"}, "reason": REASON, "type": "Warning", "count": 1})
    # ExistenceAnswerable is on the RESTDEFINITION for the kind under test.
    rdconds = ([{"type": "ExistenceAnswerable", "status": answerable, "reason": "ExistenceAnswerable", "message": ""}] if answerable_present else []) + \
              [{"type": "Ready", "status": "True"}]
    rd = None if rd_missing else {"kind": "List", "items": [
        {"spec": {"resource": {"kind": "Instance"}}, "status": {"conditions": []}},
        {"spec": {"resource": {"kind": "ComputeVolumeAttachment"}}, "status": {"conditions": rdconds if conds_read else "unreadable"}}]}
    return reqs, samples, {"items": items}, ctl, requested, window, rd


def self_test():
    fails = []
    n = [0]

    def t(name, want, got):
        n[0] += 1
        ok = want == got
        print("  %s  %s%s" % ("ok " if ok else "BAD", name, "" if ok else "   want=%r got=%r" % (want, got)))
        if not ok:
            fails.append(name)

    def run(deployments=None, **kw):
        rep, rc = analyse(*_fixture(**kw), ctl_deployments=deployments)
        return rep, rc

    def verdicts(rep):
        return {a["arm"]: a["verdict"] for a in rep["arms"]}

    print("== durations: both unit forms, and parity with the bash dur_seconds ==")
    t("60000000000 ns is 60s", 60, dur_seconds("60000000000"))
    t("'1m0s' is 60s", 60, dur_seconds("1m0s"))
    t("ns form and string form agree", dur_seconds("60000000000"), dur_seconds("1m0s"))
    t("a bare 60 is NANOSECONDS, not 60s: refused", None, dur_seconds("60"))
    t("0 is 0 (and is VOID at the gate, not 'no bound')", 0, dur_seconds("0"))
    t("15m0s is 900", 900, dur_seconds("15m0s"))
    t("fractional seconds are refused", None, dur_seconds("1.5s"))
    t("16 digits refused", None, dur_seconds("1" + "0" * 15))
    here = os.path.dirname(os.path.abspath(__file__))
    src = read_text(os.path.join(here, "probe-observed-generation.sh"))
    fn = None
    if src:
        m = re.search(r"^dur_seconds\(\) \{.*?^\}", src, re.S | re.M)
        fn = m.group(0) if m else None
    t("the bash dur_seconds was found to compare against", True, fn is not None)
    if fn:
        vec = ["60000000000", "60", "0", "1m0s", "15m", "15m0s", "1h2m3s", "", "1.5s", "5ms", "abc", "999999999999999", "1000000000000000",
               "1500000000", "3600000000000", "0s", "ms", "10"]
        mism = []
        for v in vec:
            r = subprocess.run(["bash", "-c", fn + '\ndur_seconds "$1"', "_", v], capture_output=True, text=True)
            b = r.stdout.strip()
            mine = dur_seconds(v)
            if b != ("?" if mine is None else str(mine)):
                mism.append((v, b, mine))
        t("port == bash dur_seconds over the whole vector", [], mism)

    print("== the stand-in: 202 with NO BODY, over real HTTP ==")
    lines = []
    srv = make_server(0, host="127.0.0.1", sink=lines.append)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    base = "http://127.0.0.1:%d/v2.1/p/servers/" % port

    def call(method, path):
        rq = urllib.request.Request(base + path, method=method, data=b"{}" if method == "POST" else None,
                                    headers={"User-Agent": "selftest"})
        try:
            with urllib.request.urlopen(rq) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()
    s_post = call("POST", "srv-subject/os-volume_attachments")
    t("subject create -> 202", 202, s_post[0])
    t("subject create has NO BODY", b"", s_post[1])
    t("subject GET after the create is still 404", 404, call("GET", "srv-subject/os-volume_attachments/vol-subject")[0])
    t("control GET before its create is 404", 404, call("GET", "srv-control/os-volume_attachments/vol-control")[0])
    c_post = call("POST", "srv-control/os-volume_attachments")
    t("control create -> CONTROL_STATUS (a declared 200)", 200, c_post[0])
    t("control create carries the identifier", "vol-control", json.loads(c_post[1])["volumeAttachment"]["volumeId"])
    t("control GET after its create is 200", 200, call("GET", "srv-control/os-volume_attachments/vol-control")[0])
    t("unknown server is 404 with no arm", 404, call("GET", "srv-nope/os-volume_attachments/x")[0])
    srv.shutdown()
    logged = [json.loads(l) for l in lines]
    t("the stand-in logged every request with its arm", ["subject", "subject", "control", "control", "control", ""], [r["arm"] for r in logged][:6])
    t("the log carries no header value and no body", True, all(set(r) == {"ts", "m", "p", "arm", "code", "ua"} for r in logged))

    print("== analyse: the arms ==")
    rep, rc = run()
    t("SUBJECT fired exactly once -> MEASURED (not PASS)", "MEASURED", verdicts(rep)["subject"])
    t("CONTROL held -> PASS", "PASS", verdicts(rep)["control"])
    t("a fired escalation exits 0", 0, rc)
    rep, rc = run(start_bound="1m0s")
    t("bound read back as a duration STRING gives the same verdict", "MEASURED", verdicts(rep)["subject"])
    t("... via the same bound", 60, rep["bound_s"])
    rep, rc = run(subj_fire=False, subj_msg="cannot determine creation result, and never will: x")
    t("not fired + 'and never will' on an ANSWERABLE kind -> FINDING (over-broad)", "FINDING", verdicts(rep)["subject"])
    t("... and the report says OVER-BROAD", True, "OVER-BROAD" in rep["arms"][0]["why"])
    t("... exit 1", 1, rc)
    rep, rc = run(subj_fire=False, subj_msg="create outcome unknown; checked again on every resync")
    t("not fired + 'checked again on every resync' -> FINDING (not fired past bound)", "FINDING", verdicts(rep)["subject"])
    t("... and it is the NOT-FIRED finding, not over-broad", True, "NOT FIRED" in rep["arms"][0]["why"])
    rep, rc = run(subj_fire=False, subj_msg="something else entirely")
    t("not fired + unrecognised message -> VOID", "VOID", verdicts(rep)["subject"])
    rep, rc = run(subj_marker=False, subj_fire=False, subj_msg="x")
    t("NO MARKER on the subject -> VOID, never 'did not fire'", "VOID", verdicts(rep)["subject"])
    t("... and it says so", True, "NEVER create-incomplete" in rep["arms"][0]["why"])
    t("... exit 2", 2, rc)
    rep, rc = run(start_bound="0")
    t("bound read back as 0 -> VOID", "VOID", rep["verdict"])
    t("... and it says DEFAULT, not 'no bound'", True, "DEFAULT" in rep["why"])
    t("... exit 2 and no arm was judged", (2, []), (rc, rep["arms"]))
    rep, rc = run(start_bound="0s")
    t("bound read back as the string 0s -> VOID", "VOID", rep["verdict"])
    rep, rc = run(start_bound="900000000000")
    t("bound read back as 15m (default) when 60s requested -> VOID not delivered", "VOID", rep["verdict"])
    rep, rc = run(start_bound="60")
    t("bound read back as a bare 60 (ns) -> VOID, never 60s", "VOID", rep["verdict"])
    rep, rc = run(requested="60")
    t("a bare 60 REQUESTED is refused (it would be 60 ns)", "VOID", rep["verdict"])
    rep, rc = run(requested="0")
    t("requested 0 is refused", "VOID", rep["verdict"])
    rep, rc = run(requested="")
    t("requested nothing is refused", "VOID", rep["verdict"])
    rep, rc = run(extra_ctl='{"message":"Starting.","createOutcomeUnresolvedAfter":900000000000,"resyncInterval":180000000000}\n')
    t("two controllers disagree on the bound -> VOID", "VOID", rep["verdict"])
    rep, rc = run(dname="nova-cua-server-controller")
    t("Starting. names a non-volume-attachment deployment -> VOID", "VOID", rep["verdict"])
    rep, rc = run(extra_ctl='{"message":"Starting.","createOutcomeUnresolvedAfter":60000000000,"resyncInterval":180000000000,"deploymentName":"other-volume-attachment-controller"}\n')
    t("two different deploymentNames -> VOID", "VOID", rep["verdict"])
    rep, rc = run(dname="", deployments=1)
    t("EMPTY deploymentName + exactly one pattern match -> proceeds, attributed by-pattern", ("by-pattern (deploymentName unavailable)", "OK"),
      (rep.get("attribution"), rep.get("verdict")))
    rep, rc = run(dname="", deployments=2)
    t("EMPTY deploymentName + TWO pattern matches -> VOID", ("VOID", True), (rep["verdict"], "not exactly 1" in rep["why"]))
    rep, rc = run(dname="")
    t("EMPTY deploymentName + match count UNKNOWN -> VOID, never a silent fallback", ("VOID", True), (rep["verdict"], "UNKNOWN" in rep["why"]))
    rep, rc = run(dname="nova-cua-server-controller", deployments=1)
    t("a NON-EMPTY deploymentName that does not match stays VOID even with one pattern match", "VOID", rep["verdict"])
    rep, rc = run(dname="nova-cua-volume-attachment-controller", deployments=None)
    t("a populated matching deploymentName needs no count, attributed by-deploymentName", "by-deploymentName", rep.get("attribution"))
    t("starting_names ignores empty values", [], starting_names('{"message":"Starting.","deploymentName":""}\n'))
    t("resyncInterval 180000000000 ns reads as 180s", 180, dur_seconds("180000000000"))
    rep, rc = run(resync="")
    t("no resyncInterval on Starting. -> VOID, not a hardcoded 180", "VOID", rep["verdict"])
    rep, rc = run(subj_creates=0)
    t("ZERO subject create requests -> VOID", "VOID", verdicts(rep)["subject"])
    rep, rc = run(ctl_create=False)
    t("ZERO control create requests -> control VOID", "VOID", verdicts(rep)["control"])
    rep, rc = analyse([], *_fixture()[1:])
    t("stand-in received zero requests at all -> VOID", "VOID", rep["verdict"])
    own = [{"ts": 1.0, "m": "GET", "p": "/v2.1/p/servers/srv-subject/os-volume_attachments/vol-subject", "arm": "subject", "code": 404, "ua": SELFCHECK_UA}]
    rep, rc = analyse(own, *_fixture()[1:])
    t("only the stand-in's own reachability check -> VOID", "VOID", rep["verdict"])
    rep, rc = run(window="200")
    t("window shorter than bound + resync + slack -> VOID", "VOID", rep["verdict"])
    rep, rc = run(n=14, subj_fire=False, subj_msg="checked again on every resync")
    t("marker visible for less than the needed span and not fired -> VOID", "VOID", verdicts(rep)["subject"] if rep["arms"] else "VOID")
    rep, rc = run(answerable="False")
    t("subject not ExistenceAnswerable=True -> VOID (premise failed)", "VOID", verdicts(rep)["subject"])
    print("== ExistenceAnswerable is read from the RESTDEFINITION: each non-True state is its own VOID reason ==")
    rep, rc = run(answerable_present=False)
    t("RD condition ABSENT -> VOID void:existence-answerable-absent", ("VOID", "absent", True),
      (verdicts(rep)["subject"], rep["arms"][0].get("existence_answerable"), "void:existence-answerable-absent" in rep["arms"][0]["why"]))
    rep, rc = run(answerable="False")
    t("RD condition PRESENT with status False -> VOID void:existence-answerable-not-true", ("VOID", "False", True),
      (verdicts(rep)["subject"], rep["arms"][0].get("existence_answerable"), "void:existence-answerable-not-true" in rep["arms"][0]["why"]))
    rep, rc = run(conds_read=False)
    t("RD status.conditions NOT READABLE -> VOID void:existence-answerable-conditions-unreadable", ("VOID", "unreadable", True),
      (verdicts(rep)["subject"], rep["arms"][0].get("existence_answerable"), "void:existence-answerable-conditions-unreadable" in rep["arms"][0]["why"]))
    rep, rc = run(rd_missing=True)
    t("NO RestDefinition supplied -> VOID void:restdefinition-unreadable (its own reason)", ("VOID", True),
      (verdicts(rep)["subject"], "void:restdefinition-unreadable" in rep["arms"][0]["why"]))
    rep, rc = run()
    t("RD condition PRESENT True -> proceeds (MEASURED), read from the RestDefinition", ("MEASURED", "True", "RestDefinition"),
      (verdicts(rep)["subject"], rep["arms"][0].get("existence_answerable"), rep["arms"][0].get("existence_answerable_source")))
    f = list(_fixture())
    f[1] = [dict(x, conds=x["conds"] + ([{"type": "ExistenceAnswerable", "status": "True", "reason": "x", "message": ""}] if x["arm"] == "subject" else [])) for x in f[1]]
    f[6] = None
    rep, rc = analyse(*f)
    t("INSTRUMENT-CAN-FAIL: a CR carrying ExistenceAnswerable=True does NOT satisfy the read when no RestDefinition says so (the old wrong source)",
      ("VOID", True), (verdicts(rep)["subject"], "void:restdefinition-unreadable" in rep["arms"][0]["why"]))
    sm = condense({"metadata": {}, "status": {"conditions": []}})
    sn = condense({"metadata": {}, "status": {"conditions": "x"}})
    t("condense: [] is readable, a non-list is not", (True, False), (sm["conds_read"], sn["conds_read"]))
    t("pick_rd: exactly one match by spec.resource.kind", True, pick_rd(_fixture()[6]) is not None and pick_rd({"kind": "List", "items": []}) is None)

    print("== create-incomplete is a TIMESTAMP COMPARISON (meta.go:307-322), not presence ==")
    P, S, F, N = CREATE_KEYS
    T0, T5, T9 = "2026-11-30T10:00:00Z", "2026-11-30T10:00:05Z", "2026-11-30T10:00:09Z"
    t("pending only -> incomplete", "incomplete", create_state({P: T0}))
    t("pending OLDER than succeeded -> COMPLETE (the case presence got wrong)", "complete", create_state({P: T0, S: T5}))
    t("pending older than failed -> complete", "complete", create_state({P: T0, F: T5}))
    t("pending older than not-requested -> complete", "complete", create_state({P: T0, N: T5}))
    t("pending NEWER than succeeded (re-create) -> incomplete", "incomplete", create_state({P: T9, S: T5}))
    t("a TIE is complete (strictly newer)", "complete", create_state({P: T5, S: T5}))
    t("the newest of the three others decides", "complete", create_state({P: T5, S: "2026-11-30T10:00:01Z", F: "2026-11-30T10:00:02Z", N: T9}))
    t("offsets compare as instants, not strings", "incomplete", create_state({P: "2026-11-30T12:00:00+01:00", S: "2026-11-30T10:59:59Z"}))
    t("no pending -> no-pending (not incomplete), whatever else is stamped", "no-pending", create_state({S: T5}))
    t("UNPARSEABLE pending -> unparseable (VOID), neither answer", "unparseable", create_state({P: "soon"}))
    t("unparseable OTHER stamp while pending is set -> unparseable", "unparseable", create_state({P: T0, S: "garbage"}))
    t("a bare epoch is not RFC3339 -> unparseable", "unparseable", create_state({P: "1000"}))
    t("annotations not a map -> unreadable", "unreadable", create_state("x"))
    print("== create-incomplete through analyse() ==")
    rep, rc = run(subj_ann={P: T0, S: T5}, subj_fire=False, subj_msg="x")
    t("SUBJECT whose -pending is older than -succeeded is never incomplete -> VOID 'NEVER create-incomplete', not 'did not fire'", ("VOID", True),
      (verdicts(rep)["subject"], "NEVER create-incomplete" in rep["arms"][0]["why"]))
    rep, rc = run(ctl_ann={P: T0, S: T5})
    t("CONTROL with pending older than succeeded (create SUCCEEDED, marker left behind) PASSES, not the false FINDING", "PASS", verdicts(rep)["control"])
    rep, rc = run(ctl_ann={P: T0})
    t("CONTROL with pending alone is create-incomplete -> FINDING", "FINDING", verdicts(rep)["control"])
    rep, rc = run(subj_ann={P: "soon"})
    t("SUBJECT with an unparseable timestamp -> VOID void:create-annotation-unparseable", ("VOID", True),
      (verdicts(rep)["subject"], "void:create-annotation-unparseable" in rep["arms"][0]["why"]))
    rep, rc = run(ctl_ann={P: "soon"})
    t("CONTROL with an unparseable timestamp -> VOID, never PASS and never FINDING", "VOID", verdicts(rep)["control"])

    print("== the control's status must be one the document DECLARES ==")
    rep, rc = run(ctl_code=201)
    t("a control answered an UNDECLARED code (201) is VOID, never a verdict", "VOID", verdicts(rep)["control"])
    rep, rc = run()
    t("a control whose marker clears (declared 200) PASSES", "PASS", verdicts(rep)["control"])
    rep, rc = run(ctl_marker=True)
    t("a control whose marker PERSISTS despite a declared status is still the FINDING", "FINDING", verdicts(rep)["control"])
    rep, rc = run(subj_log=2)
    t("duplicate escalation line -> FINDING", "FINDING", verdicts(rep)["subject"])
    rep, rc = run(ev_type="Normal")
    t("a non-Warning event -> FINDING", "FINDING", verdicts(rep)["subject"])
    rep, rc = run(subj_events=0)
    t("log without event -> FINDING", "FINDING", verdicts(rep)["subject"])
    rep, rc = run(subj_log=0)
    t("event without log -> FINDING", "FINDING", verdicts(rep)["subject"])
    rep, rc = run(esc_bound="15m0s")
    t("escalation line bound (string) differs from the configured bound -> VOID", "VOID", verdicts(rep)["subject"])
    rep, rc = run(ctl_marker=True)
    t("a MARKED control -> FINDING", "FINDING", verdicts(rep)["control"])
    rep, rc = run(ctl_escalated=True)
    t("an escalated control -> FINDING", "FINDING", verdicts(rep)["control"])
    rep, rc = run(extra_ctl="Authorization: placeholder\n")
    t("the credential literal in a controller log -> exit 5", 5, rc)
    rep, rc = analyse(*(_fixture()[:3] + (None,) + _fixture()[4:]))
    t("controller log unreadable -> VOID", "VOID", rep["verdict"])
    r2 = list(_fixture())
    r2[2] = None
    rep, rc = analyse(*r2)
    t("events unreadable -> VOID on the subject", "VOID", verdicts(rep)["subject"])

    print("== THE INSTRUMENT CAN FAIL (named in the PR body) ==")
    good, grc = run()
    bad, brc = run(subj_fire=False, subj_msg="cannot determine creation result, and never will: x")
    t("INSTRUMENT-CAN-FAIL: the same fixture with the escalation removed and an 'and never will' message is NOT the MEASURED verdict",
      True, verdicts(good)["subject"] == "MEASURED" and verdicts(bad)["subject"] == "FINDING" and (grc, brc) == (0, 1))
    nm, nrc = run(subj_marker=False, subj_fire=False, subj_msg="cannot determine creation result, and never will: x")
    t("INSTRUMENT-CAN-FAIL: a marker-less run with the SAME 'and never will' message is VOID, not the over-broad FINDING and not a pass "
      "(the by-construction pass of the old reading, reproduced and refused)", True,
      verdicts(nm)["subject"] == "VOID" and verdicts(bad)["subject"] == "FINDING")

    print("== the 202 precondition (branches A / B / C) ==")
    import copy
    oas_ok = {"paths": {"/servers/{server_id}/os-volume_attachments": {"post": {"responses": {"200": {}}}},
                        "/servers/{server_id}/os-volume_attachments/{volume_id}": {"get": {"responses": {"200": {}}},
                                                                                  "delete": {"responses": {"202": {}}}}}}

    def rd(create_extra=None):
        c = {"action": "create", "method": "POST", "path": "/servers/{server_id}/os-volume_attachments"}
        c.update(create_extra or {})
        return {"spec": {"resource": {"verbsDescription": [c, {"action": "delete", "method": "DELETE",
                                                                   "path": "/servers/{server_id}/os-volume_attachments/{volume_id}"}]}}}
    t("our actual shape (no 202 on create, delete declares 202) proceeds", 0, precheck(oas_ok, rd())[0])
    o = copy.deepcopy(oas_ok)
    o["paths"]["/servers/{server_id}/os-volume_attachments"]["post"]["responses"]["202"] = {}
    rc1, l1 = precheck(o, rd())
    t("an OAS declaring 202 on create -> VOID create-declares-202", (2, True), (rc1, any(x.startswith("void:create-declares-202") for x in l1)))
    o = copy.deepcopy(oas_ok)
    o["paths"]["/servers/{server_id}/os-volume_attachments"]["post"]["responses"] = {"2XX": {}}
    t("a 2XX wildcard on create counts as declaring 202", 2, precheck(o, rd())[0])
    rc2, l2 = precheck(oas_ok, rd({"successCodes": [200, 202]}))
    t("successCodes listing 202 -> VOID successCodes-lists-202", (2, True), (rc2, any(x.startswith("void:successCodes-lists-202") for x in l2)))
    t("our actual shape declares the control's status (200) -> proceeds", 0, precheck(oas_ok, rd())[0])
    oas_201 = copy.deepcopy(oas_ok)
    oas_201["paths"]["/servers/{server_id}/os-volume_attachments"]["post"]["responses"] = {"201": {}}
    rcc, lcc = precheck(oas_201, rd())
    t("create declaring only 201 (control's 200 undeclared) -> VOID control-status-not-declared", (2, True),
      (rcc, any(x.startswith("void:control-status-not-declared") for x in lcc)))
    t("200 undeclared but listed in successCodes proceeds (merged set)", 0, precheck(oas_201, rd({"successCodes": [200]}))[0])
    # MUTATION PROOF: the new check must be able to fail. Mutate the constant to the 201 that
    # failed run 46442112754 against the REAL shape of our document and require VOID.
    _saved = CONTROL_STATUS
    globals()["CONTROL_STATUS"] = 201
    try:
        mrc, ml = precheck(oas_ok, rd())
    finally:
        globals()["CONTROL_STATUS"] = _saved
    t("MUTATION PROOF: CONTROL_STATUS=201 against a create declaring only 200 is VOID (the run-46442112754 error, caught before the cluster)", (2, True),
      (mrc, any(x.startswith("void:control-status-not-declared") for x in ml)))
    t("successCodes without 202 proceeds", 0, precheck(oas_ok, rd({"successCodes": [200]}))[0])
    rc3, l3 = precheck(oas_ok, rd({"async": {"pollInterval": 5}}))
    t("an async create verb -> VOID create-is-async", (2, True), (rc3, any(x.startswith("void:create-is-async") for x in l3)))
    t("an async-named key anywhere under the verb is caught", 2, precheck(oas_ok, rd({"statusAsync": True}))[0])
    o = copy.deepcopy(oas_ok)
    o["paths"]["/servers/{server_id}/os-volume_attachments/{volume_id}"]["delete"]["responses"] = {"204": {}}
    rc5, l5 = precheck(o, rd())
    t("CONTROL: with no 202 on delete the detector has no positive control -> VOID, never a blind 'absent'", (2, True),
      (rc5, any(x.startswith("void:detector-not-validated") for x in l5)))
    t("CONTROL: the detector sees a 202 in the delete operation's declared set", True,
      declares_202(declared_codes(oas_ok, "DELETE", "/servers/{server_id}/os-volume_attachments/{volume_id}")))
    t("CONTROL: and does not see one on create", False,
      declares_202(declared_codes(oas_ok, "POST", "/servers/{server_id}/os-volume_attachments")))
    t("an operation not in the document -> VOID", 2, precheck({"paths": {}}, rd())[0])
    asset = read_text(os.path.join(here, "..", "chart", "assets", "volume-attachment.yaml"))
    real = None
    if asset:
        try:
            import yaml
            real = yaml.safe_load(re.sub(r"\{\{.*?\}\}", "x", asset))
        except Exception:
            real = None
    t("the REAL chart asset parsed", True, isinstance(real, dict))
    if isinstance(real, dict):
        t("the REAL chart asset: create declares no 202 and delete declares one", (False, True), (
            declares_202(declared_codes(real, "POST", "/servers/{server_id}/os-volume_attachments")),
            declares_202(declared_codes(real, "DELETE", "/servers/{server_id}/os-volume_attachments/{volume_id}"))))

    print("== credential gate ==")
    t("absent -> PROCEED", 0, token_gate("ABSENT")[0])
    t("exactly the placeholder -> PROCEED", 0, token_gate(PLACEHOLDER_B64)[0])
    t("a real-looking token -> VOID", 2, token_gate(base64.b64encode(b"realtoken").decode())[0])
    t("a token that merely CONTAINS the placeholder -> VOID", 2, token_gate(base64.b64encode(b"placeholder2").decode())[0])
    t("unreadable -> VOID", 2, token_gate("UNREADABLE")[0])

    print("== window pre-check ==")
    t("min window = bound + resync + slack", 300, min_window(60, 180))

    print("== main(), driven through the REAL argument list the workflow passes ==")
    import contextlib
    import io
    import tempfile

    def run_main(fx, extra_args=(), mock_path=None):
        reqs_, samples_, ev_, ctl_, requested_, window_, rd_ = fx
        d = tempfile.mkdtemp(prefix="cua-main-")
        mp, sp, ep, cp, rp = (os.path.join(d, x) for x in ("mock.log", "samples.jsonl", "events.json", "ctl.log", "rds.json"))
        if rd_ is not None:
            with open(rp, "w") as f:
                json.dump(rd_, f)
        with open(mp, "w") as f:
            f.write("".join(json.dumps(r) + "\n" for r in reqs_))
        with open(sp, "w") as f:
            f.write("".join(json.dumps(r) + "\n" for r in samples_))
        with open(ep, "w") as f:
            json.dump(ev_, f)
        with open(cp, "w") as f:
            f.write(ctl_)
        args = ["analyse", "--mock-log", mock_path or mp, "--samples", sp, "--bound", requested_, "--window", window_,
                "--events", ep, "--ctl-log", cp] + (["--restdefinitions", rp] if rd_ is not None else []) + list(extra_args)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            rc_ = main(args)
        return rc_, buf.getvalue()

    rcm, outm = run_main(_fixture())
    t("main(): clean fixture exits like analyse() does", analyse(*_fixture())[1], rcm)
    t("main(): prints the report and the completion sentinel with the same exit", True, ("%s exit=%d" % (ANALYSIS_SENTINEL, rcm)) in outm and "OVERALL" in outm)
    # a FINDING fixture: find one by analyse() and require main() to agree
    fnd = _fixture(subj_fire=False)
    want_f = analyse(*fnd)[1]
    rcf, outf = run_main(fnd)
    t("main(): a fixture analyse() calls a non-zero verdict gives the same code through main()", want_f, rcf)
    t("main(): ... with the matching sentinel", True, ("%s exit=%d" % (ANALYSIS_SENTINEL, want_f)) in outf)
    rcv, outv = run_main(_fixture(), mock_path="/nonexistent/mock.log")
    t("main(): an unreadable stand-in log is VOID (2) and carries the sentinel exit=2", (2, True), (rcv, ("%s exit=2" % ANALYSIS_SENTINEL) in outv))
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        t("main(): a usage error keeps its own code", EXIT_USAGE, main(["analyse", "--samples", "x"]))
    _an = globals()["analyse"]
    try:
        def _boom(*a, **k):
            raise NameError("name 'an' is not defined")
        globals()["analyse"] = _boom
        rcx, outx = run_main(_fixture())
    finally:
        globals()["analyse"] = _an
    t("main(): an UNEXPECTED EXCEPTION is VOID (2), never FINDING (1)", 2, rcx)
    t("main(): the crash says the instrument crashed and NOTHING was measured, with no sentinel", (True, False),
      ("INSTRUMENT CRASHED" in outx and "NOTHING was measured" in outx, ANALYSIS_SENTINEL in outx))

    print("%d arms, %d failed" % (n[0], len(fails)))
    return 0 if not fails else 1


ANALYSIS_SENTINEL = "ANALYSIS-COMPLETE"


def main(argv):
    """Top level: a crash is a VOID (2), never a FINDING (1). Usage errors keep 64."""
    try:
        return _main(argv)
    except SystemExit:
        raise
    except BaseException as e:   # incl. KeyboardInterrupt: nothing was measured either way
        import traceback
        traceback.print_exc()
        print("VOID: the INSTRUMENT CRASHED (%s: %s). NOTHING was measured. This is not a finding, not a pass and not 'the escalation did not fire'." % (type(e).__name__, e))
        return EXIT_VOID


def _main(argv):
    if argv[:1] == ["--self-test"]:
        return self_test()
    cmd = argv[0] if argv else ""
    if cmd == "mock":
        port = int(argv[argv.index("--port") + 1]) if "--port" in argv else 8080
        make_server(port).serve_forever()
        return 0
    if cmd == "sample":
        if len(argv) < 2 or argv[1] not in ARMS:
            return EXIT_USAGE
        print(json.dumps(sample_once(argv[1])))
        return 0
    if cmd == "token-gate":
        if len(argv) < 2:
            return EXIT_USAGE
        rc, msg = token_gate(argv[1])
        print(msg)
        return rc
    if cmd == "precheck":
        if len(argv) != 3 or argv[1] != "--rendered":
            return EXIT_USAGE
        import yaml
        try:
            text = open(argv[2]).read()
            rd = load_rd_from_render(text)
            oas = None
            # The OAS is the document the RestDefinition LOADS: the rendered ConfigMap's data,
            # not the asset file (which is a helm template and does not parse as YAML).
            for d in render_docs(text):
                if isinstance(d, dict) and d.get("kind") == "ConfigMap" and str((d.get("metadata") or {}).get("name", "")).endswith("-volume-attachment"):
                    oas = yaml.safe_load((d.get("data") or {}).get("volume-attachment.yaml", ""))
        except (OSError, ValueError, yaml.YAMLError) as e:
            print("VOID: precheck inputs unreadable: %s" % e)
            return EXIT_VOID
        if not isinstance(oas, dict) or rd is None:
            print("VOID: precheck inputs unreadable: no rendered ConfigMap OAS, or no rendered RestDefinition, ending -volume-attachment")
            return EXIT_VOID
        rc, lines = precheck(oas, rd)
        print("\n".join(lines))
        return rc
    if cmd == "window-check":
        if len(argv) < 3:
            return EXIT_USAGE
        try:
            w = int(argv[1])
        except ValueError:
            print("VOID: window %r is not an integer number of seconds. Nothing was created." % argv[1])
            return EXIT_VOID
        b = dur_seconds(argv[2]) if argv[2] else None
        if not b:
            print("VOID: the bound %r is empty, zero or unreadable (0 means the 15-minute DEFAULT; a bare integer is nanoseconds). Nothing was created." % argv[2])
            return EXIT_VOID
        r = int(argv[3]) if len(argv) > 3 else DEFAULT_RESYNC_S
        need = min_window(b, r)
        if w < need:
            print("VOID: window %ds is shorter than bound %ds + one resync %ds + slack %ds = %ds. Nothing was created." % (w, b, r, SLACK_S, need))
            return EXIT_VOID
        print("window %ds covers bound %ds + resync %ds + slack %ds" % (w, b, r, SLACK_S))
        return 0
    if cmd == "analyse":
        a = {}
        i = 1
        while i < len(argv):
            if argv[i].startswith("--") and i + 1 < len(argv):
                a[argv[i][2:]] = argv[i + 1]
                i += 2
            else:
                return EXIT_USAGE
        if not all(k in a for k in ("mock-log", "samples", "bound", "window")):
            return EXIT_USAGE
        ev = None
        if "events" in a:
            txt = read_text(a["events"])
            try:
                ev = json.loads(txt) if txt else None
            except ValueError:
                ev = None
        ctl = read_text(a["ctl-log"]) if "ctl-log" in a else None
        nd = None
        if "ctl-deployments" in a:
            try:
                nd = int(a["ctl-deployments"])
            except ValueError:
                nd = None
        rd = None
        if "restdefinitions" in a:
            txt = read_text(a["restdefinitions"])
            try:
                rd = json.loads(txt) if txt else None
            except ValueError:
                rd = None
        rep, rc = analyse(load_jsonl(a["mock-log"]), load_jsonl(a["samples"]), ev, ctl, a["bound"], a["window"], rd, nd)
        print_report(rep)
        # SENTINEL: printed only after the analysis ran to the end; the workflow reads an exit 1 as a
        # FINDING only when this line is present.
        print("%s exit=%d" % (ANALYSIS_SENTINEL, rc))
        return rc
    sys.stderr.write(__doc__)
    return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
