#!/usr/bin/env python3
"""The drift-empty arm: what does rest-dynamic-controller do when a vendor answers a
DECLARED path as present-but-EMPTY, instead of omitting it?

THE TWO RULES BEING REPRODUCED (oasgen-provider monorepo, tag 1.5.1, as cited by the
maintainer-side reading; NOT re-read by this script -- if the lines have moved, the cites
move, the measurement does not):

  1. ABSENT-KEY RULE   go/rest-dynamic-controller/internal/tools/comparison/comparison.go
                       lines 277, 502, 522: a declared spec key the observed response does
                       NOT contain is SKIPPED. No drift, no update.
  2. PRESENT-AND-EMPTY RULE (same file, lines 499, 509, 518), ONE-DIRECTIONAL: a populated CR
                       object against a PRESENT BUT EMPTY remote object IS a difference.
                       empty-vs-empty is equal; an empty CR object against a populated
                       remote stays equal.
  The latch: go/rest-dynamic-controller/internal/controllers/drift.go, maxDriftRepeats = 5
  (line 42) and driftLatched(repeats) = repeats >= maxDriftRepeats (line 163). THE COUNTER
  COUNTS CHECKS, NOT WRITES (restResources.go line 954 says so), so writes are bounded
  ABOVE by five. This script never asserts "five writes"; it asserts 1..5.
  drift.go:154-158 words the condition as "drift check %d of %d", also a CHECK count: an operator
  can legitimately see "drift check 4 of 5" beside fewer than four writes. Not a discrepancy.

THE FOUR ARMS (all four against ONE request-logging stand-in, `mock`, in-cluster):
  subject-a  ComputeQuota        GET answers {"quota_set": {}}      has an update verb
  control-a  ComputeQuota        GET echoes quota_set populated      must be QUIET
  subject-b  ComputeServerGroup  GET answers policies: []            NO update verb
  control-b  ComputeServerGroup  GET answers policies populated      must be QUIET

VERDICT VOCABULARY. Four words, never conflated:
  PASS      the arm behaved as PREDICTED (control quiet; subject-a wrote 1..5 times and,
            when the window was long enough to see it, latched)
  FINDING   the arm CONTRADICTED its prediction (control not quiet; subject-a wrote 0 or
            more than 5 times; latch absent over a window long enough to see it)
  MEASURED  subject-b only (and, for the progress sequence, a partial one): a report, not a pass/fail, because nobody knows what the
            controller does when drift is detected on a kind with no update verb
  VOID      a precondition failed, so NOTHING WAS MEASURED. Never a pass, never zero.
  A VOID arm prints no write count at all.

VOID CAUSES (each is its own message): the stand-in saw ZERO requests (whole run); an arm's
CR was never requested; fewer than MIN_SAMPLES readable status samples; the observed span is
shorter than two resyncs plus slack (420s at 180s); no GET after the first resync (a second
Observe pass was never seen); a control that never reached Ready.

EXIT CODES of `analyse`: 0 every arm PASS/MEASURED; 1 at least one FINDING (and no VOID);
2 any VOID (outranks 1: an unmeasured arm means the run cannot say the rest is fine);
64 usage.

THE PROGRESS SEQUENCE (subject-a only; a fifth, separately-judged line "progress"):
  Upstream's CODE-DERIVED, NOT MEASURED prediction: the Ready message reads `drift check N of 5`
  for N = 1,2,3,4 and then is REPLACED by the no-ceiling form `the same difference has been
  reported on %d consecutive checks`; `5 of 5` is NEVER printed (restResources.go:944 takes the
  latched branch and returns at :989 before drift is reported). This arm tries to FALSIFY that.
    FINDING  a `N of M` with N == M was seen: contradicts upstream's code reading. A finding
             against oasgen-provider, not against this chart. Exit 1.
    PASS     no N == M, and 1..M-1 were all observed.
    MEASURED a partial sequence (window or sampler saw too little): NOT evidence of a ceiling.
    VOID     (a) the installed oasgen is below 1.1.0 or unproven: the text did not exist
             (drift.go is 6895 bytes at 1.0.0/1.0.1, 10042 from 1.1.0; boundary measured at the adjacent tags, not inferred from a size change), so VOID-by-version;
             (b) subject-a was itself VOID; (c) the samples carry no message field (an old
             sampler); (d) ZERO progress strings in any sample: the POSITIVE CONTROL failed, so
             an absent `5 of 5` is unreadable and is reported as VOID, never as "none seen".
  EXIT CODE: the progress line is a SECOND, independent question and does NOT affect the exit
  code except as a FINDING (exit 1). A progress VOID/MEASURED is printed on its own line and the
  four drift arms alone decide the exit, so a dispatch below 1.1.0 keeps its good drift reading.
  Also reported: the ordered de-duplicated sequence with first-seen times, and the first message
  AFTER the last progress string, verbatim, compared to the predicted replacement form.

SUBCOMMANDS
  mock [--port N]                     the request-logging stand-in; one JSON line per request
  sample <arm>                        one status sample of the arm's CR (needs kubectl), a JSON line
  analyse --mock-log F --samples F [--events F] [--ctl-log F] [--oasgen-version V]
  token-gate <ABSENT|UNREADABLE|b64>  the credential gate (exit 0 PROCEED, 2 VOID)
  --self-test                         offline: real HTTP mock on 127.0.0.1 under a virtual clock
"""
import base64
import http.server
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

EXIT_OK, EXIT_FINDING, EXIT_VOID, EXIT_USAGE = 0, 1, 2, 64

WRITE_METHODS = ("POST", "PUT", "PATCH")
RESYNC_S = 180.0
SLACK_S = 60.0
MAX_DRIFT_REPEATS = 5          # drift.go:42 -- counts CHECKS, so writes are bounded above by it
MIN_SAMPLES = 10
GROUP = "nova.openstack.krateo.io"
NS = "krateo-system"
PROJ = "p"
PLACEHOLDER_B64 = "cGxhY2Vob2xkZXI="   # base64("placeholder")
PROGRESS_RE = re.compile(r"drift check (\d+) of (\d+)")
REPLACEMENT_RE = re.compile(r"the same difference has been reported on \d+ consecutive checks")
PROGRESS_MIN_VERSION = (1, 1, 0)   # first appearance, measured at the ADJACENT tags 1.0.1 (absent) and 1.1.0 (present); drift.go 6895 B -> 10042 B
SELFCHECK_UA = "drift-arm-selfcheck"
ANALYSIS_SENTINEL = "ANALYSIS-COMPLETE"

QUOTA_POPULATED = {"cores": 20, "instances": 10, "ram": 51200, "key_pairs": 100,
                   "metadata_items": 128, "server_groups": 10, "server_group_members": 10}
POLICY = "anti-affinity"

# key: what the stand-in recognises the arm by (a tenant id, or the server group's
# vendor-side name; its id is "id-" + name).
ARMS = {
    "subject-a": dict(role="subject", kind="ComputeQuota", plural="computequotas", cr="drift-subject-a",
                      key="tenant-subj-a", has_update=True),
    "control-a": dict(role="control", kind="ComputeQuota", plural="computequotas", cr="drift-control-a",
                      key="tenant-ctrl-a", has_update=True),
    "subject-b": dict(role="subject", kind="ComputeServerGroup", plural="computeservergroups",
                      cr="drift-subject-b", key="sg-subject-b", has_update=False),
    "control-b": dict(role="control", kind="ComputeServerGroup", plural="computeservergroups",
                      cr="drift-control-b", key="sg-control-b", has_update=False),
}
ORDER = ["subject-a", "control-a", "subject-b", "control-b"]


def min_span(resync):
    return 2 * resync + SLACK_S


def latch_span(resync):
    return MAX_DRIFT_REPEATS * resync + SLACK_S


# ---------------------------------------------------------------------------
# THE STAND-IN. Answers by path; the arm is recognised from the path (tenant id /
# server-group id) or, for the create POST, from the body's `name`. It logs METHOD, PATH,
# ARM, CODE and User-Agent -- never a header value and never a body, so the placeholder
# token cannot reach its log.
# ---------------------------------------------------------------------------
def arm_by_key(key):
    for a, d in ARMS.items():
        if d["key"] == key:
            return a
    return ""


def respond(method, path, body):
    """-> (code, obj|None, arm). Pure: the self-test calls it directly and over HTTP."""
    pre = "/v2.1/%s" % PROJ
    if not path.startswith(pre + "/"):
        return 404, {"error": "unmatched path"}, ""
    p = path[len(pre):].split("?")[0]
    m = re.fullmatch(r"/os-quota-sets/([^/]+)", p)
    if m:
        arm = arm_by_key(m.group(1))
        if not arm:
            return 404, {"error": "unknown tenant"}, ""
        if method == "GET":
            return 200, {"quota_set": ({} if ARMS[arm]["role"] == "subject" else dict(QUOTA_POPULATED))}, arm
        if method == "PUT":     # acknowledged, but the GET never changes: the Ironic shape
            return 200, {"quota_set": dict(QUOTA_POPULATED)}, arm
        if method == "DELETE":
            return 202, None, arm
        return 405, {"error": "method"}, arm
    if p == "/os-server-groups" and method == "POST":
        try:
            name = json.loads(body or b"{}").get("server_group", {}).get("name", "")
        except ValueError:
            name = ""
        arm = arm_by_key(name)
        if not arm:
            return 400, {"error": "unknown server group name"}, ""
        return 200, {"server_group": {"id": "id-" + name, "name": name, "policies": [POLICY], "members": []}}, arm
    m = re.fullmatch(r"/os-server-groups/id-([^/]+)", p)
    if m:
        arm = arm_by_key(m.group(1))
        if not arm:
            return 404, {"error": "unknown server group"}, ""
        if method == "GET":
            pol = [] if ARMS[arm]["role"] == "subject" else [POLICY]
            return 200, {"server_group": {"id": "id-" + m.group(1), "name": m.group(1), "policies": pol, "members": []}}, arm
        if method == "DELETE":
            return 204, None, arm
        return 405, {"error": "method"}, arm
    return 404, {"error": "unmatched path"}, ""


def make_server(port, host="0.0.0.0", clock=time.time, sink=None):
    sink = sink or (lambda line: (sys.stdout.write(line + "\n"), sys.stdout.flush()))

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _do(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else b""
            code, obj, arm = respond(self.command, self.path, body)
            data = b"" if obj is None else json.dumps(obj).encode()
            sink(json.dumps({"ts": clock(), "m": self.command, "p": self.path.split("?")[0], "arm": arm,
                             "code": code, "ua": self.headers.get("User-Agent", "")}))
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _do

    srv = http.server.ThreadingHTTPServer((host, port), H)
    srv.daemon_threads = True
    return srv


# ---------------------------------------------------------------------------
# THE READERS
# ---------------------------------------------------------------------------
def load_jsonl(path):
    """-> (records, unparseable_count) or (None, 0) if the file cannot be read (UNREAD, not empty)."""
    try:
        f = open(path)
    except OSError:
        return None, 0
    out, bad = [], 0
    with f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
                if isinstance(o, dict):
                    out.append(o)
                else:
                    bad += 1
            except ValueError:
                bad += 1
    return out, bad


def condense(obj):
    """A kubectl -o json CR -> [[type, status, reason]]. A CR with no conditions yields []."""
    conds = (obj.get("status") or {}).get("conditions") or []
    return [[c.get("type", ""), c.get("status", ""), c.get("reason", "")] for c in conds if isinstance(c, dict)]


def messages(obj):
    """A kubectl -o json CR -> [[type, message]] for EVERY condition, verbatim (may be "")."""
    conds = (obj.get("status") or {}).get("conditions") or []
    return [[c.get("type", ""), c.get("message", "") or ""] for c in conds if isinstance(c, dict)]


def sample_once(arm):
    d = ARMS[arm]
    cmd = ["kubectl"] + (["--context", os.environ["KCTX"]] if os.environ.get("KCTX") else []) + \
          ["-n", NS, "get", "%s.%s" % (d["plural"], GROUP), d["cr"], "-o", "json"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            return {"t": time.time(), "arm": arm, "ok": False, "why": "kubectl rc %d: %s" % (r.returncode, r.stderr.strip()[:200])}
        return {"t": time.time(), "arm": arm, "ok": True,
                "conds": condense(json.loads(r.stdout)), "msgs": messages(json.loads(r.stdout))}
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        return {"t": time.time(), "arm": arm, "ok": False, "why": str(e)[:200]}


def latch_seen(samples, events):
    for s in samples:
        for ty, _st, rs in s.get("conds", []):
            if "DriftNotConverging" in (ty, rs):
                return True
    return any(e.get("reason") == "DriftNotConverging" for e in events or [])


def resync_from_ctl(text):
    """The controller's own resyncInterval from its Starting. line, nanoseconds -> seconds."""
    return {int(m.group(1)) / 1e9 for m in re.finditer(r'"resyncInterval"\s*:\s*(\d+)', text or "")}


def parse_version(v):
    """'1.5.1' -> (1,5,1); anything unparseable -> None. A pre-release suffix is dropped."""
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?", (v or "").strip())
    return tuple(int(x) for x in m.groups()) if m else None


def _pick(msgs):
    """The Ready message if non-empty, else the first non-empty one, else ''."""
    for ty, m in msgs:
        if ty == "Ready" and m:
            return m
    for _ty, m in msgs:
        if m:
            return m
    return ""


def progress_report(samples, subject_reqs, version, subject_verdict):
    """The progress-sequence line for subject-a. Pure. Never conflates VOID with 'none seen'."""
    rep = {"arm": "progress", "verdict": "VOID", "cause": "", "sequence": [], "ceiling_seen": False,
           "after": None, "after_at_s": None, "after_matches_prediction": None}
    v = parse_version(version)
    if v is None:
        rep.update(cause="version", why="the installed oasgen version %r is unproven or unparseable, so whether the "
                   "`drift check N of M` text exists is unknown. Nothing was measured." % (version,))
        return rep
    if v < PROGRESS_MIN_VERSION:
        rep.update(cause="version", why="VOID-by-version: oasgen %s is below 1.1.0, where `drift check %%d of %%d` first appeared "
                   "(drift.go is 6895 bytes at 1.0.0 and 1.0.1 with no driftProgress, 10042 from 1.1.0; the boundary was measured at the adjacent tag, not inferred from a size change). The string CANNOT exist "
                   "here: this is neither a finding nor an absence." % version)
        return rep
    if subject_verdict != "PASS":
        rep.update(cause="subject", why="subject-a is %s, not a reproduced drift, so there is no progress sequence to read "
                   "(its own verdict carries the exit code)" % subject_verdict)
        return rep
    ok = sorted([s for s in samples if s.get("arm") == "subject-a" and s.get("ok")], key=lambda s: s["t"])
    if not ok or not subject_reqs:
        rep.update(cause="subject", why="no readable subject-a samples or no subject-a request: nothing to read")
        return rep
    if any("msgs" not in s for s in ok):
        rep.update(cause="sampler", why="the samples carry no `msgs` field (a sampler that predates the progress read), "
                   "so the message was never captured. This is not zero progress strings.")
        return rep
    t0 = min(r["ts"] for r in subject_reqs)
    seen, last_idx = [], -1
    for i, s in enumerate(ok):
        found = [(int(a), int(b)) for _ty, m in s["msgs"] for a, b in PROGRESS_RE.findall(m)]
        if found:
            last_idx = i
        for nm in found:
            if nm not in [(e["n"], e["m"]) for e in seen]:
                seen.append({"n": nm[0], "m": nm[1], "at_s": round(s["t"] - t0, 1)})
    rep["samples"] = len(ok)
    if not seen:
        rep.update(cause="control", why="POSITIVE CONTROL FAILED: ZERO `drift check N of M` strings in %d readable subject-a "
                   "samples at oasgen %s (>= 1.1.0, where the text exists). Either the sampler cannot see them or the "
                   "controller never printed one. An absent `5 of 5` is UNREADABLE here, so this is VOID, not 'none seen'."
                   % (len(ok), version))
        return rep
    for s in ok[last_idx + 1:]:
        m = _pick(s["msgs"])
        if m and not PROGRESS_RE.search(m):
            rep.update(after=m, after_at_s=round(s["t"] - t0, 1), after_matches_prediction=bool(REPLACEMENT_RE.search(m)))
            break
    rep["sequence"] = seen
    rep["seq_str"] = ",".join("%d" % e["n"] for e in seen)
    if any(e["n"] == e["m"] for e in seen):
        hit = [e for e in seen if e["n"] == e["m"]][0]
        rep.update(verdict="FINDING", ceiling_seen=True, why="`%d of %d` WAS PRINTED: this CONTRADICTS upstream's code reading "
                   "(the latched branch at restResources.go:944-989 should return before drift is reported, so N == M should "
                   "never show). A finding against oasgen-provider, NOT against this chart. Sequence %s."
                   % (hit["n"], hit["m"], rep["seq_str"]))
        return rep
    top = max(e["m"] for e in seen)
    have = {e["n"] for e in seen}
    if all(k in have for k in range(1, top)):
        rep.update(verdict="PASS", why="no N == M in the sequence %s (every value 1..%d observed; the prediction held over this "
                   "window). Upstream's code-derived claim is consistent with the measurement, not proven by it." % (rep["seq_str"], top - 1))
    else:
        rep.update(verdict="MEASURED", why="PARTIAL sequence %s of the expected 1..%d: a short window or a coarse sampler "
                   "is NOT evidence of a ceiling, and not a pass either." % (rep["seq_str"], top - 1))
    return rep


def tally_events(events):
    """Per reason: `objects` (Event objects carrying it) and `occurrences` (sum of `count`, falling back
    to `series.count`, then 1). KEPT DISTINCT: client-go events aggregation (PEER-REPORTED, not read by
    this arm's author) folds an isomorphic repeat within 6 minutes into one Event SERIES, so objects
    undercount repeats. `count_fields` is how many of the objects actually CARRIED a count: 0 means the
    field was ABSENT everywhere, so occurrences == objects is an assumption, not a reading."""
    out = {}
    for e in events:
        r = out.setdefault(e.get("reason", "?"), {"objects": 0, "occurrences": 0, "count_fields": 0})
        c = e.get("count")
        if not isinstance(c, int) or isinstance(c, bool):
            c = e.get("series_count")
        r["objects"] += 1
        if isinstance(c, int) and not isinstance(c, bool) and c >= 1:
            r["occurrences"] += c
            r["count_fields"] += 1
        else:
            r["occurrences"] += 1
    return out


def fmt_events(ev):
    if not isinstance(ev, dict):
        return str(ev)
    if not ev:
        return "none (objects=0 occurrences=0)"
    parts = []
    for k in sorted(ev):
        v = ev[k]
        note = "" if v["count_fields"] else " [count field ABSENT on every object: occurrences is ASSUMED = objects, not read]"
        parts.append("%s: objects=%d occurrences=%d%s" % (k, v["objects"], v["occurrences"], note))
    return "; ".join(parts)


def judge_arm(arm, reqs, samples, events, ctl_lines, resync):
    d = ARMS[arm]
    mine = [r for r in reqs if r.get("arm") == arm]
    ok = [s for s in samples if s.get("arm") == arm and s.get("ok")]
    rep = {"arm": arm, "kind": d["kind"], "role": d["role"], "has_update": d["has_update"],
           "requests": len(mine), "samples_ok": len(ok)}
    if not mine:
        rep.update(verdict="VOID", why="the stand-in logged ZERO requests for this arm's CR, so the arm never reached the instrument")
        return rep
    if len(ok) < MIN_SAMPLES:
        rep.update(verdict="VOID", why="only %d readable status samples (need >= %d), so the condition timeline is unreadable" % (len(ok), MIN_SAMPLES))
        return rep
    first_req = min(r["ts"] for r in mine)
    ready = [s["t"] for s in ok if any(c[0] == "Ready" and c[1] == "True" for c in s["conds"])]
    first_ready = min(ready) if ready else None
    if d["role"] == "control" and first_ready is None:
        rep.update(verdict="VOID", why="the control never reached Ready=True, so 'quiet after Ready' was never asked")
        return rep
    start = first_ready if first_ready is not None else first_req
    span = max(s["t"] for s in ok) - start
    rep.update(window_start_basis="first Ready=True" if first_ready is not None else "first request", span_s=round(span, 1))
    if span < min_span(resync):
        rep.update(verdict="VOID", why="observed span %.0fs is shorter than two resyncs plus slack (%.0fs): TOO SHORT. "
                   "This is not zero writes." % (span, min_span(resync)))
        return rep
    latched = latch_seen(ok, events)
    if not any(r["m"] == "GET" and r["ts"] > start + resync for r in mine) and not latched:
        rep.update(verdict="VOID", why="no GET reached the stand-in after the first resync, so a second Observe pass was "
                   "never seen (and no latch explains the silence)")
        return rep
    by = {}
    for r in mine:
        by[r["m"]] = by.get(r["m"], 0) + 1
    writes_total = sum(1 for r in mine if r["m"] in WRITE_METHODS)
    writes_win = sum(1 for r in mine if r["m"] in WRITE_METHODS and r["ts"] >= start)
    ev = tally_events(events or [])
    trans, last = [], None
    for s in sorted(ok, key=lambda s: s["t"]):
        key = json.dumps(s["conds"], sort_keys=True)
        if key != last:
            trans.append({"at_s": round(s["t"] - first_req, 1), "conds": s["conds"]})
            last = key
    rep.update(by_method=by, writes_total=writes_total, writes_in_window=writes_win, latch_seen=latched,
               latch_observable=span >= latch_span(resync), events=ev if events is not None else "UNREAD",
               transitions=trans, ctl_lines=len(ctl_lines) if ctl_lines is not None else "UNREAD")
    if d["role"] == "control":
        if writes_win == 0 and not latched:
            rep.update(verdict="PASS", why="quiet: zero writes after Ready over a valid window")
        else:
            rep.update(verdict="FINDING", why="CONTROL NOT QUIET (%d writes after Ready, latch=%s): the stand-in or the "
                       "comparison is not what this arm assumes" % (writes_win, latched))
    elif arm == "subject-a":
        if writes_total == 0:
            rep.update(verdict="FINDING", why="NOT REPRODUCED: zero writes against a present-and-empty quota_set over a valid window")
        elif writes_total > MAX_DRIFT_REPEATS:
            rep.update(verdict="FINDING", why="%d writes exceeds the at-most-%d bound" % (writes_total, MAX_DRIFT_REPEATS))
        elif span >= latch_span(resync) and not latched:
            rep.update(verdict="FINDING", why="%d writes but no DriftNotConverging over a span (%.0fs) that covers %d resyncs"
                       % (writes_total, span, MAX_DRIFT_REPEATS))
        else:
            rep.update(verdict="PASS", why="REPRODUCED: %d write(s) (1..%d), latch %s" % (
                writes_total, MAX_DRIFT_REPEATS,
                "seen" if latched else "UNDETERMINED (span %.0fs < %.0fs needed to cover %d resyncs)"
                % (span, latch_span(resync), MAX_DRIFT_REPEATS)))
    else:
        rep.update(verdict="MEASURED", why="no update verb; a report, not a pass/fail: writes=%d by_method=%s latch=%s"
                   % (writes_total, by, latched))
    return rep


def analyse(reqs, samples, events, ctl_text, bad_lines=0, version=None):
    """-> (report, rc). events: None means UNREAD; ctl_text: None means UNREAD."""
    rep = {"arms": [], "notes": []}
    # The workflow's own reachability check carries this User-Agent. It proves the stand-in
    # answers; it must never count as the CONTROLLER reaching it, or a never-reached
    # instrument would read as reached.
    own = [r for r in reqs if r.get("ua") == SELFCHECK_UA]
    reqs = [r for r in reqs if r.get("ua") != SELFCHECK_UA]
    if own:
        rep["notes"].append("%d of the stand-in's own reachability-check request(s) excluded" % len(own))
    if not reqs:
        why = "the stand-in logged ZERO requests in total: the instrument was never reached, so 'no drift' is unreadable"
        rep["arms"] = [{"arm": a, "verdict": "VOID", "why": why} for a in ORDER]
        rep["progress"] = {"arm": "progress", "verdict": "VOID", "cause": "subject", "why": why, "sequence": []}
        return rep, EXIT_VOID
    rs = resync_from_ctl(ctl_text)
    if len(rs) == 1:
        resync = next(iter(rs))
        rep["notes"].append("resync READ from the controller's Starting. line: %.0fs" % resync)
    elif len(rs) > 1:
        resync = max(rs)
        rep["notes"].append("controllers disagree on resyncInterval %s; using the largest (%.0fs)" % (sorted(rs), resync))
    else:
        resync = RESYNC_S
        rep["notes"].append("resync UNREAD (no Starting. line with resyncInterval); ASSUMED %.0fs" % resync)
    if bad_lines:
        rep["notes"].append("%d unparseable mock-log line(s) ignored" % bad_lines)
    if events is None:
        rep["notes"].append("events UNREAD (this is not zero events)")
    rep["notes"].append(
        "unstructured-runtime version: NOT READ -- it is not available at runtime (the RDC image's go.mod is not readable from the cluster) and no oasgen->runtime mapping is asserted here. "
        "Event numbers below are NOT COMPARABLE across unstructured-runtime v1.38.2, which changed event routing (upstream #141): before it a reason was compared with the string \"Normal\", which no reason equals, so every event was throttled; "
        "v1.38.1 old route, v1.38.2 new route, v1.39.0 identical to v1.38.2 (all PEER-REPORTED, not re-measured here). As reported, nothing published pins v1.38.2 or later yet, so held numbers are on the old universally-throttled path -- UNVERIFIED for this run (oasgen %s)." % (version or "UNPROVEN"))
    if ctl_text is None:
        rep["notes"].append("controller log UNREAD (this is not zero lines)")
    for a in ORDER:
        lines = None if ctl_text is None else \
            [l for l in ctl_text.splitlines() if ARMS[a]["cr"] in l and re.search(r"drift|updat|patch", l, re.I)]
        ev = None if events is None else [e for e in events if e.get("name") == ARMS[a]["cr"]]
        rep["arms"].append(judge_arm(a, reqs, samples, ev, lines, resync))
    sa = [a for a in rep["arms"] if a["arm"] == "subject-a"][0]
    rep["progress"] = progress_report(samples, [r for r in reqs if r.get("arm") == "subject-a"], version, sa["verdict"])
    # TWO INDEPENDENT QUESTIONS. The four drift arms (valid at every version) own the exit code.
    # The progress line (valid only from 1.1.0) is reported on its own line and contributes ONLY
    # when it is a FINDING (an N == M, which contradicts upstream's code reading). A progress
    # VOID or MEASURED is printed, but never discards a good drift measurement.
    vs = [x["verdict"] for x in rep["arms"]] + (["FINDING"] if rep["progress"]["verdict"] == "FINDING" else [])
    return rep, (EXIT_VOID if "VOID" in vs else EXIT_FINDING if "FINDING" in vs else EXIT_OK)


def render(rep):
    out = ["note: " + n for n in rep.get("notes", [])]
    for a in rep["arms"]:
        v = a["verdict"]
        if v == "VOID":
            out.append("%-10s VOID      %s" % (a["arm"], a["why"]))
            continue
        out.append("%-10s %-8s  %s" % (a["arm"], v, a["why"]))
        out.append("%-10s   kind=%s update_verb=%s span=%ss (window from %s) requests=%d by_method=%s"
                   % ("", a["kind"], a["has_update"], a["span_s"], a["window_start_basis"], a["requests"], a["by_method"]))
        out.append("%-10s   writes_total=%d writes_after_window_start=%d latch_seen=%s latch_observable=%s"
                   % ("", a["writes_total"], a["writes_in_window"], a["latch_seen"], a["latch_observable"]))
        out.append("%-10s   events (objects = Event objects, occurrences = sum of count; NOT the same): %s; controller-log lines naming this CR with drift|updat|patch=%s (best-effort grep)"
                   % ("", fmt_events(a["events"]), a["ctl_lines"]))
        for t in a["transitions"]:
            out.append("%-10s   +%6.0fs  %s" % ("", t["at_s"], t["conds"]))
    p = rep.get("progress")
    if p:
        out.append("%-10s %-8s  %s" % ("progress", p["verdict"] + ("(version)" if p.get("cause") == "version" else ""), p["why"]))
        if p["verdict"] != "VOID":
            for e in p["sequence"]:
                out.append("%-10s   +%6.0fs  drift check %d of %d" % ("", e["at_s"], e["n"], e["m"]))
            out.append("%-10s   ceiling (N==M) seen: %s" % ("", p["ceiling_seen"]))
            if p["after"] is None:
                out.append("%-10s   first message AFTER the last progress string: NOT OBSERVED (none followed it in the window)" % "")
            else:
                out.append("%-10s   first message AFTER the last progress string (+%.0fs), verbatim: %s"
                           % ("", p["after_at_s"], json.dumps(p["after"])))
                out.append("%-10s   predicted form `the same difference has been reported on N consecutive checks`: %s"
                           % ("", "MATCH" if p["after_matches_prediction"] else "DIFFERENT (record it, it is a measurement)"))
    return "\n".join(out)


def token_gate(state):
    """state: ABSENT | UNREADABLE | <base64 token>. -> (PROCEED|VOID, why). Refuses anything but the placeholder."""
    if state == "ABSENT":
        return "PROCEED", "no token Secret exists; this arm creates it as the literal placeholder"
    if state == "UNREADABLE":
        return "VOID", "the token Secret could not be read, so it cannot be shown to be absent or the placeholder"
    if state == PLACEHOLDER_B64:
        return "PROCEED", "the token Secret is exactly the literal placeholder"
    return "VOID", "the token Secret exists and is NOT the literal placeholder. Refusing before creating anything."


# ---------------------------------------------------------------------------
# SELF-TEST. A REAL HTTP stand-in under a VIRTUAL clock, driven by a MODEL of the
# controller's comparison (the two rules). The model is mine, not upstream's: this proves
# the stand-in, the readers and the verdicts; it does NOT prove what 1.5.1 does.
# ---------------------------------------------------------------------------
ABSENT = object()


def _empty(v):
    return v == {} or v == [] or v is None


def drift(cr_val, remote):
    """The two rules. Absent remote key -> skipped. Present-and-empty remote -> drift only
    when the CR side is populated. Empty CR vs populated remote -> equal."""
    if remote is ABSENT:
        return False
    if _empty(remote):
        return not _empty(cr_val)
    if _empty(cr_val):
        return False
    if isinstance(cr_val, dict):
        return any(k in remote and remote[k] != v for k, v in cr_val.items())
    return cr_val != remote


def noop_drift(cr_val, remote):
    return False


LATCH_MSG = "the same difference has been reported on %d consecutive checks"


def simulate(cmp_fn, resync=180.0, horizon=1260.0, step=30.0, ready=True, start_at=1000.0, mode="predicted"):
    """-> (reqs, samples) from the REAL mock over HTTP with a virtual clock. The modelled
    controller checks on the resync grid, writes on drift where the kind has an update verb,
    and latches after MAX_DRIFT_REPEATS drifting checks. `mode` is the MESSAGE model for subject-a
    (mine, not upstream's): predicted = `drift check N of 5` for N<5 then the latch form;
    ceiling = also prints `drift check 5 of 5`; none = never prints a progress string."""
    now = [start_at]
    lines = []
    srv = make_server(0, host="127.0.0.1", clock=lambda: now[0], sink=lines.append)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d/v2.1/%s" % (port, PROJ)

    def call(method, path, body=None):
        rq = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(), method=method,
                                    headers={"User-Agent": "selftest", "X-Auth-Token": "placeholder"})
        try:
            with urllib.request.urlopen(rq, timeout=10) as r:
                raw = r.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError:
            return None

    samples = []
    checks = {a: 0 for a in ORDER}
    latched = {a: False for a in ORDER}
    created = set()
    msg = {a: "" for a in ORDER}
    try:
        t = 0.0
        while t <= horizon:
            now[0] = start_at + t
            for a in ORDER:
                d = ARMS[a]
                if (t % resync) == 0 and latched[a] and d["has_update"] and mode != "none":
                    msg[a] = LATCH_MSG % checks[a]
                if (t % resync) == 0 and not latched[a]:
                    if d["kind"] == "ComputeQuota":
                        g = call("GET", "/os-quota-sets/" + d["key"])
                        drifted = cmp_fn(QUOTA_POPULATED, g.get("quota_set", ABSENT))
                    else:
                        if a not in created:
                            call("POST", "/os-server-groups", {"server_group": {"name": d["key"], "policies": [POLICY]}})
                            created.add(a)
                        g = call("GET", "/os-server-groups/id-" + d["key"])
                        drifted = cmp_fn([POLICY], g["server_group"].get("policies", ABSENT))
                    if drifted:
                        checks[a] += 1
                        if d["has_update"]:
                            call("PUT", "/os-quota-sets/" + d["key"], {"quota_set": QUOTA_POPULATED})
                        if mode == "none":
                            msg[a] = "the resource is being updated"
                        elif checks[a] < MAX_DRIFT_REPEATS or mode == "ceiling":
                            msg[a] = "drift check %d of %d" % (checks[a], MAX_DRIFT_REPEATS)
                        else:
                            msg[a] = LATCH_MSG % checks[a]
                        if checks[a] >= MAX_DRIFT_REPEATS:
                            latched[a] = True
                up = ready and t >= 5
                conds = [["Ready", "True" if up else "False", "Available" if up else "Creating"]]
                if latched[a]:
                    conds.append(["DriftNotConverging", "True", "DriftNotConverging"])
                samples.append({"t": start_at + t, "arm": a, "ok": True, "conds": conds, "msgs": [["Ready", msg[a]]]})
            t += step
    finally:
        srv.shutdown()
        srv.server_close()
    return [json.loads(l) for l in lines], samples


def self_test():
    npass = nfail = 0

    def an(reqs, samples, events, ctl, bad=0, version="1.5.1"):
        return analyse(reqs, samples, events, ctl, bad, version)

    def t(name, want, got):
        nonlocal npass, nfail
        if want == got:
            npass += 1
            print("  %-82s PASS" % name)
        else:
            nfail += 1
            print("  %-82s FAIL want=%r got=%r" % (name, want, got))

    def verdicts(rep):
        return {a["arm"]: a["verdict"] for a in rep["arms"]}

    def arm(rep, name):
        return [a for a in rep["arms"] if a["arm"] == name][0]

    print("== stand-in bodies, from the function the HTTP server calls")
    t("subject-a GET quota_set is the EMPTY OBJECT", {"quota_set": {}}, respond("GET", "/v2.1/p/os-quota-sets/tenant-subj-a", b"")[1])
    t("control-a GET quota_set is fully populated", QUOTA_POPULATED, respond("GET", "/v2.1/p/os-quota-sets/tenant-ctrl-a", b"")[1]["quota_set"])
    t("subject-b GET policies is the EMPTY ARRAY", [], respond("GET", "/v2.1/p/os-server-groups/id-sg-subject-b", b"")[1]["server_group"]["policies"])
    t("control-b GET policies is populated", [POLICY], respond("GET", "/v2.1/p/os-server-groups/id-sg-control-b", b"")[1]["server_group"]["policies"])
    t("an unknown tenant is a 404, never a 200", 404, respond("GET", "/v2.1/p/os-quota-sets/nobody", b"")[0])
    t("the create POST is attributed from the body name", "subject-b",
      respond("POST", "/v2.1/p/os-server-groups", json.dumps({"server_group": {"name": "sg-subject-b"}}).encode())[2])

    print("== the two rules, as modelled (the asymmetry must be visible)")
    t("populated CR vs present-EMPTY object -> drift", True, drift(QUOTA_POPULATED, {}))
    t("populated CR vs present-EMPTY array -> drift", True, drift([POLICY], []))
    t("populated CR vs ABSENT key -> no drift", False, drift(QUOTA_POPULATED, ABSENT))
    t("empty CR vs empty remote -> equal", False, drift({}, {}))
    t("empty CR vs populated remote -> equal", False, drift({}, QUOTA_POPULATED))
    t("populated CR vs identical populated remote -> equal", False, drift(QUOTA_POPULATED, dict(QUOTA_POPULATED)))

    print("== full pipeline, faithful comparator, 1260s window (covers five resyncs)")
    reqs, samples = simulate(drift)
    rep, rc = an(reqs, samples, [], "")
    v = verdicts(rep)
    t("subject-a PASS (reproduced)", "PASS", v["subject-a"])
    t("control-a PASS (quiet)", "PASS", v["control-a"])
    t("subject-b MEASURED", "MEASURED", v["subject-b"])
    t("control-b PASS (quiet; its create POST precedes Ready)", "PASS", v["control-b"])
    t("run exit code 0", 0, rc)
    sa, sb = arm(rep, "subject-a"), arm(rep, "subject-b")
    t("subject-a writes are at least one and bounded ABOVE by five", True, 1 <= sa["writes_total"] <= 5)
    t("subject-a latch seen over a >= 5-resync span", True, sa["latch_seen"])
    t("subject-b (no update verb) wrote only the one create POST", 1, sb["writes_total"])

    print("== THE INSTRUMENT CAN FAIL: a no-op comparator must be READ as a failure")
    reqs_n, samples_n = simulate(noop_drift)
    rep_n, rc_n = an(reqs_n, samples_n, [], "")
    vn = verdicts(rep_n)
    t("no-op comparator: subject-a is a FINDING (not reproduced), never PASS", "FINDING", vn["subject-a"])
    t("no-op comparator: run exit is 1", 1, rc_n)
    t("no-op comparator: the verdicts DIFFER from the faithful run's", True, vn != v)
    t("no-op comparator: the control still reads quiet (so the subject is what moved)", "PASS", vn["control-a"])
    rep_l, _ = an(*simulate(lambda c, r: True), [], "")
    t("an always-drift comparator makes control-a a FINDING", "FINDING", verdicts(rep_l)["control-a"])

    print("== VOID, strictly distinct from zero")
    rep_z, rc_z = an([], samples, [], "")
    t("zero requests -> every arm VOID", ["VOID"] * 4, [a["verdict"] for a in rep_z["arms"]])
    t("zero requests -> exit 2, never 0", 2, rc_z)
    t("a VOID line carries no write count", False, "writes_total" in render(rep_z))
    own = [{"ts": 1.0, "m": "GET", "p": "/v2.1/p/os-quota-sets/tenant-subj-a", "arm": "subject-a", "code": 200, "ua": SELFCHECK_UA}] * 3
    rep_o, rc_o = an(own, samples, [], "")
    t("only the workflow's own reachability checks -> still VOID (they are not the controller)", 2, rc_o)
    rep_s, rc_s = an(*simulate(drift, horizon=360.0), [], "")
    t("short window (360s < 420s) -> VOID on every arm", ["VOID"] * 4, [a["verdict"] for a in rep_s["arms"]])
    t("short window says TOO SHORT, not zero", True, all("TOO SHORT" in a["why"] for a in rep_s["arms"]))
    t("short window -> exit 2", 2, rc_s)
    reqs_m = [r for r in reqs if r["arm"] != "control-a"]
    rep_m, rc_m = an(reqs_m, samples, [], "")
    t("one arm never reached -> that arm VOID, the others still read", ["PASS", "VOID", "MEASURED", "PASS"],
      [a["verdict"] for a in rep_m["arms"]])
    t("one VOID outranks a clean rest: exit 2", 2, rc_m)
    rep_nr, _ = an(*simulate(drift, ready=False), [], "")
    t("a control that never reached Ready is VOID, not quiet", "VOID", verdicts(rep_nr)["control-a"])
    rep_g, _ = an([r for r in reqs if r["m"] != "GET"], samples, [], "")
    t("control-b with no GET after the first resync -> VOID (second pass never seen)", True,
      verdicts(rep_g)["control-b"] == "VOID" and "second Observe pass" in arm(rep_g, "control-b")["why"])
    rep_u, _ = an(reqs, [dict(s, ok=False) for s in samples], [], "")
    t("unreadable samples -> VOID, not an empty condition list", "VOID", verdicts(rep_u)["subject-a"])

    print("== a window that proves reproduction but cannot judge the latch")
    rep_c, _ = an(*simulate(drift, horizon=600.0), [], "")
    ca = arm(rep_c, "subject-a")
    t("600s: subject-a PASS and says the latch is UNDETERMINED", True, ca["verdict"] == "PASS" and "UNDETERMINED" in ca["why"])

    print("== resync is read from the controller's own line")
    t("Starting. line parsed from nanoseconds", {180.0}, resync_from_ctl('{"msg":"Starting.","resyncInterval":180000000000}'))
    rep_r, _ = an(reqs, samples, [], '{"msg":"Starting.","resyncInterval":900000000000}')
    t("a 900s resync makes the same 1260s run TOO SHORT (needs 1860s)", True,
      verdicts(rep_r)["subject-a"] == "VOID" and "TOO SHORT" in arm(rep_r, "subject-a")["why"])

    print("== the progress sequence: the prediction, and the arms that can FALSIFY it")

    def prog(rep_):
        return rep_["progress"]

    reqs_p, samples_p = simulate(drift)
    rep_p, rc_p = an(reqs_p, samples_p, [], "")
    pp = prog(rep_p)
    t("predicted model: sequence is 1,2,3,4", "1,2,3,4", pp.get("seq_str"))
    t("predicted model: NOT a finding, PASS, exit 0", ("PASS", 0, False), (pp["verdict"], rc_p, pp["ceiling_seen"]))
    t("predicted model: first message AFTER the last progress string is the no-ceiling form, verbatim",
      LATCH_MSG % 5, pp["after"])
    t("predicted model: that message is compared to the prediction and MATCHES", True, pp["after_matches_prediction"])
    t("predicted model: the render prints the sequence and the verbatim message", True,
      "drift check 4 of 5" in render(rep_p) and json.dumps(LATCH_MSG % 5) in render(rep_p))

    reqs_c, samples_c = simulate(drift, mode="ceiling")
    rep_c5, rc_c5 = an(reqs_c, samples_c, [], "")
    pc = prog(rep_c5)
    t("FINDING ARM: a `5 of 5` in the sequence is a FINDING", "FINDING", pc["verdict"])
    t("FINDING ARM: the sequence is 1,2,3,4,5 and the ceiling flag is set", ("1,2,3,4,5", True), (pc.get("seq_str"), pc["ceiling_seen"]))
    t("FINDING ARM: the job goes RED (exit 1)", 1, rc_c5)
    t("FINDING ARM: the verdict is attributed to upstream's code reading, not to this chart", True,
      "CONTRADICTS upstream" in pc["why"] and "NOT against this chart" in pc["why"])
    t("FINDING ARM: the other four arms are unchanged (the finding is the progress line alone)",
      ["PASS", "PASS", "MEASURED", "PASS"], [a["verdict"] for a in rep_c5["arms"]])
    _real = progress_report
    try:
        globals()["progress_report"] = lambda *a, **k: dict(_real(*a, **k), verdict="PASS", ceiling_seen=False)
        _rep_n, _rc_n = an(reqs_c, samples_c, [], "")
        t("FINDING ARM is not vacuous: with the check replaced by a no-op the SAME fixture exits 0", 0, _rc_n)
    finally:
        globals()["progress_report"] = _real
    t("FINDING ARM: and with the real check restored it exits 1 again", 1, an(reqs_c, samples_c, [], "")[1])

    reqs_z, samples_z = simulate(drift, mode="none")
    rep_zp, rc_zp = an(reqs_z, samples_z, [], "")
    pz = prog(rep_zp)
    t("ZERO progress strings -> VOID (positive control failed), never PASS", "VOID", pz["verdict"])
    t("ZERO progress strings -> cause is the control, and the text refuses to say 'none seen'", True,
      pz["cause"] == "control" and "UNREADABLE" in pz["why"] and "POSITIVE CONTROL FAILED" in pz["why"])
    t("ZERO progress strings -> the progress line is VOID but the exit code is the drift arms' (0)", 0, rc_zp)
    t("ZERO progress strings -> VOID is still printed on its own line", True, "progress" in render(rep_zp) and "VOID" in render(rep_zp).split("progress", 1)[1])
    t("ZERO progress strings does not print a sequence or a ceiling flag", False, "ceiling (N==M)" in render(rep_zp))
    t("the other arms still read normally beside a VOID progress line", ["PASS", "PASS", "MEASURED", "PASS"],
      [a["verdict"] for a in rep_zp["arms"]])

    rep_v, rc_v = an(reqs_p, samples_p, [], "", version="1.0.0")
    t("version 1.0.0 -> VOID-by-version on its line, exit stays the drift arms' (0)", ("VOID", "version", 0), (prog(rep_v)["verdict"], prog(rep_v)["cause"], rc_v))
    t("version 1.0.0 -> says it is neither a finding nor an absence, with the byte evidence", True,
      "neither a finding nor an absence" in prog(rep_v)["why"] and "6895" in prog(rep_v)["why"] and "10042" in prog(rep_v)["why"])
    t("version 1.0.1 is below the bound", "VOID", prog(an(reqs_p, samples_p, [], "", version="1.0.1")[0])["verdict"])
    t("version 1.1.0 is AT the bound and MUST PROCEED (a false VOID discards a real reading)", "PASS", prog(an(reqs_p, samples_p, [], "", version="1.1.0")[0])["verdict"])
    t("version 1.2.0 is AT the bound and is read", "PASS", prog(an(reqs_p, samples_p, [], "", version="1.2.0")[0])["verdict"])
    t("version 1.10.0 is compared numerically, not as a string", "PASS", prog(an(reqs_p, samples_p, [], "", version="1.10.0")[0])["verdict"])
    t("an unproven (None) version is VOID", "VOID", prog(an(reqs_p, samples_p, [], "", version=None)[0])["verdict"])
    t("an unparseable version is VOID", "VOID", prog(an(reqs_p, samples_p, [], "", version="latest")[0])["verdict"])
    t("a progress FINDING still turns an otherwise clean run red (exit 1)", 1, an(reqs_c, samples_c, [], "")[1])
    t("version VOID outranks a would-be FINDING (1.0.0 + a 5-of-5 fixture is VOID, not FINDING)", "VOID",
      prog(an(reqs_c, samples_c, [], "", version="1.0.0")[0])["verdict"])

    seen_once, first = [], [False]
    for s_ in samples_p:
        s2 = dict(s_)
        has = bool(PROGRESS_RE.search(s_["msgs"][0][1]))
        if has and first[0]:
            s2["msgs"] = [["Ready", ""]]
        elif has:
            first[0] = True
        seen_once.append(s2)
    rep_o1, rc_o1 = an(reqs_p, seen_once, [], "")
    po = prog(rep_o1)
    t("a sampler that sees the string ONCE: sequence is just 1", "1", po.get("seq_str"))
    t("seen-once is NOT a finding and NOT a PASS: MEASURED (partial), exit 0", ("MEASURED", 0), (po["verdict"], rc_o1))
    t("seen-once says a short window is not evidence of a ceiling", True, "NOT evidence of a ceiling" in po["why"])

    no_msgs = [{k: v for k, v in s_.items() if k != "msgs"} for s_ in samples_p]
    t("samples with no `msgs` field (old sampler) -> VOID, not zero strings", ("VOID", "sampler"),
      (prog(an(reqs_p, no_msgs, [], "")[0])["verdict"], prog(an(reqs_p, no_msgs, [], "")[0])["cause"]))
    t("subject-a VOID -> the progress line is VOID too", "VOID",
      prog(an([r for r in reqs_p if r["arm"] != "subject-a"], samples_p, [], "")[0])["verdict"])
    t("N of M message on a non-Ready condition is still seen (the Ready read is a preference, not a filter)", "1",
      progress_report([dict(s_, msgs=[["Ready", ""], ["Synced", "drift check 1 of 5"]]) if i == 3 else s_
                       for i, s_ in enumerate(samples_p) if s_["arm"] == "subject-a"],
                      [r for r in reqs_p if r["arm"] == "subject-a"], "1.5.1", "PASS").get("sequence", [{}])[0].get("n") and "1" or "")
    t("parse_version", [(1, 5, 1), (1, 2, 0), None], [parse_version("1.5.1"), parse_version("v1.2.0-rc1"), parse_version("1.5")])

    print("== credential gate")
    t("absent -> PROCEED", "PROCEED", token_gate("ABSENT")[0])
    t("exactly the placeholder -> PROCEED", "PROCEED", token_gate(PLACEHOLDER_B64)[0])
    t("a real-looking token -> VOID", "VOID", token_gate("cmVhbHRva2Vu")[0])
    t("'placeholder2' is not the placeholder -> VOID", "VOID", token_gate("cGxhY2Vob2xkZXIy")[0])
    t("unreadable -> VOID, never absent", "VOID", token_gate("UNREADABLE")[0])
    t("the constant is base64 of the literal", "placeholder", base64.b64decode(PLACEHOLDER_B64).decode())

    print("== the stand-in never logs a header or a body")
    t("no logged line contains the token literal", 0, sum(1 for r in reqs if "placeholder" in json.dumps(r)))

    print("== events: objects and occurrences are separate quantities")
    ev_t = tally_events([{"reason": "ResourceUpdated", "count": 3}, {"reason": "ResourceUpdated", "series_count": 2},
                         {"reason": "ResourceUpdated"}, {"reason": "Other"}])
    t("occurrences sum count, then series.count, then 1; objects counts objects", (3, 6), (ev_t["ResourceUpdated"]["objects"], ev_t["ResourceUpdated"]["occurrences"]))
    t("count_fields counts only the objects that carried a count", (2, 0), (ev_t["ResourceUpdated"]["count_fields"], ev_t["Other"]["count_fields"]))
    t("count absent everywhere is SAID, not collapsed", True, "ABSENT on every object" in fmt_events(ev_t) and "ASSUMED" in fmt_events({"X": ev_t["Other"]}))
    t("a present count is not flagged absent", False, "ABSENT" in fmt_events({"R": {"objects": 1, "occurrences": 4, "count_fields": 1}}))
    rep_e = analyse(reqs_p, samples_p, [{"name": "drift-subject-a", "reason": "ResourceUpdated", "count": 5, "series_count": None}], "", 0, "1.5.1")[0]
    t("analyse carries objects=1 occurrences=5 through to the render", True,
      "objects=1 occurrences=5" in render(rep_e) and "NOT COMPARABLE across unstructured-runtime v1.38.2" in render(rep_e))
    t("the write counts are unchanged by event data", sa["writes_total"], arm(rep_e, "subject-a")["writes_total"])

    print("== main(), driven through the REAL argument list the workflow passes (a witness where the code is hard to call)")
    import contextlib
    import io
    import tempfile

    def run_main(reqs_, samples_, extra=(), events_=None, ctl_=None, with_ctl=True, with_events=True):
        d = tempfile.mkdtemp(prefix="drift-main-")
        mp, sp = os.path.join(d, "mock.log"), os.path.join(d, "samples.jsonl")
        with open(mp, "w") as f:
            f.write("".join(json.dumps(r) + "\n" for r in reqs_))
        with open(sp, "w") as f:
            f.write("".join(json.dumps(r) + "\n" for r in samples_))
        args = ["analyse", "--mock-log", mp, "--samples", sp]
        if with_events:
            ep = os.path.join(d, "events.json")
            with open(ep, "w") as f:
                json.dump({"items": events_ or []}, f)
            args += ["--events", ep]
        if with_ctl:
            cp = os.path.join(d, "ctl.log")
            with open(cp, "w") as f:
                f.write(ctl_ or "")
            args += ["--ctl-log", cp]
        args += list(extra)
        buf, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
            rc_ = main(args)
        return rc_, buf.getvalue(), err.getvalue()

    rcm, outm, _ = run_main(reqs_p, samples_p, ["--oasgen-version", "1.5.1"])
    t("main(): clean run exits 0", 0, rcm)
    t("main(): clean run prints the verdict table and the completion sentinel with exit=0", True,
      "subject-a" in outm and ("%s exit=0" % ANALYSIS_SENTINEL) in outm)
    rcm, outm, _ = run_main(reqs_c, samples_c, ["--oasgen-version", "1.5.1"], with_ctl=False)
    t("main(): FINDING run (a `5 of 5`) exits 1 and carries the sentinel exit=1", (1, True),
      (rcm, ("%s exit=1" % ANALYSIS_SENTINEL) in outm))
    rcm, outm, _ = run_main([], samples_p, ["--oasgen-version", "1.5.1"], with_events=False)
    t("main(): VOID run (no stand-in requests) exits 2, sentinel exit=2, never a pass", (2, True, False),
      (rcm, ("%s exit=2" % ANALYSIS_SENTINEL) in outm, "EXIT 0" in outm))
    rcm, outm, _ = run_main(reqs_p, samples_p, ["--oasgen-version", "1.0.0"])
    t("main(): progress VOID-by-version keeps the drift arms' exit 0 and prints the progress line", (0, True),
      (rcm, "progress" in outm and "VOID" in outm.split("progress", 1)[1]))
    rcm, outm, _ = run_main(reqs_z, samples_z, ["--oasgen-version", "1.5.1"])
    t("main(): zero progress strings -> exit 0, progress line VOID (positive control)", (0, True),
      (rcm, "POSITIVE CONTROL FAILED" in outm or "UNREADABLE" in outm))
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        rcu = main(["analyse", "--samples", "x"])
    t("main(): a usage error keeps its own code 64", 64, rcu)
    with contextlib.redirect_stdout(io.StringIO()):
        rcg = main(["token-gate", "ABSENT"])
    t("main(): token-gate ABSENT proceeds (0)", 0, rcg)
    _an = analyse
    try:
        def _boom(*a, **k):
            raise NameError("name 'an' is not defined")
        globals()["analyse"] = _boom
        rcx, outx, errx = run_main(reqs_p, samples_p, ["--oasgen-version", "1.5.1"])
    finally:
        globals()["analyse"] = _an
    t("main(): an UNEXPECTED EXCEPTION is VOID (2), never FINDING (1)", 2, rcx)
    t("main(): the crash says plainly that the instrument crashed and nothing was measured", True,
      "INSTRUMENT CRASHED" in outx and "NOTHING was measured" in outx)
    t("main(): a crash prints NO completion sentinel (so the workflow cannot read it as a verdict)", False, ANALYSIS_SENTINEL in outx)

    print("\n  %d passed, %d failed" % (npass, nfail))
    return 0 if nfail == 0 else 1


def main(argv):
    """Top level: a crash is a VOID (2), never a FINDING (1). Usage errors keep 64."""
    try:
        return _main(argv)
    except SystemExit:
        raise
    except BaseException as e:   # incl. KeyboardInterrupt: nothing was measured either way
        import traceback
        traceback.print_exc()
        print("VOID: the INSTRUMENT CRASHED (%s: %s). NOTHING was measured. This is not a finding, not a pass and not zero writes." % (type(e).__name__, e))
        return EXIT_VOID


def _main(argv):
    if argv[:1] == ["--self-test"]:
        return self_test()
    if argv[:1] == ["mock"]:
        make_server(int(argv[argv.index("--port") + 1]) if "--port" in argv else 8080).serve_forever()
        return 0
    if argv[:1] == ["sample"] and len(argv) == 2 and argv[1] in ARMS:
        print(json.dumps(sample_once(argv[1])))
        return 0
    if argv[:1] == ["token-gate"] and len(argv) == 2:
        v, why = token_gate(argv[1])
        print("%s: %s" % (v, why))
        return EXIT_OK if v == "PROCEED" else EXIT_VOID
    if argv[:1] == ["analyse"]:
        opt, i = {}, 1
        while i + 1 < len(argv) and argv[i].startswith("--"):
            opt[argv[i][2:]] = argv[i + 1]
            i += 2
        if "mock-log" not in opt or "samples" not in opt:
            print("usage: analyse --mock-log F --samples F [--events F] [--ctl-log F] [--oasgen-version V]", file=sys.stderr)
            return EXIT_USAGE
        reqs, bad = load_jsonl(opt["mock-log"])
        samples, _ = load_jsonl(opt["samples"])
        if reqs is None or samples is None:
            print("VOID: the mock log or the samples file could not be READ. Nothing was measured.")
            return EXIT_VOID
        events = ctl = None
        version = opt.get("oasgen-version")
        if "events" in opt:
            try:
                with open(opt["events"]) as f:
                    items = json.load(f).get("items", [])
                events = [{"name": (e.get("involvedObject") or {}).get("name", ""), "reason": e.get("reason", ""),
                           "count": e.get("count"), "series_count": (e.get("series") or {}).get("count")} for e in items]
            except (OSError, ValueError):
                events = None
        if "ctl-log" in opt:
            try:
                with open(opt["ctl-log"]) as f:
                    ctl = f.read()
            except OSError:
                ctl = None
        rep, rc = analyse(reqs, samples, events, ctl, bad, version)
        print(render(rep))
        print({0: "EXIT 0: no VOID and no FINDING among the drift arms (the progress line is separate: read its status above)", 1: "EXIT 1: FINDING (an arm, or the progress sequence, contradicted its prediction)",
               2: "EXIT 2: VOID (something was NOT measured; this is not a pass)"}[rc])
        # SENTINEL: printed only after the analysis ran to the end. The workflow treats an exit 1 as a
        # FINDING only if this line is in the output; a script killed or broken before here has none.
        print("%s exit=%d" % (ANALYSIS_SENTINEL, rc))
        return rc
    print(__doc__, file=sys.stderr)
    return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
