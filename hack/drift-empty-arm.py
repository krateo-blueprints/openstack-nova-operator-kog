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
  MEASURED  subject-b only: a report, not a pass/fail, because nobody knows what the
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

SUBCOMMANDS
  mock [--port N]                     the request-logging stand-in; one JSON line per request
  sample <arm>                        one status sample of the arm's CR (needs kubectl), a JSON line
  analyse --mock-log F --samples F [--events F] [--ctl-log F]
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
SELFCHECK_UA = "drift-arm-selfcheck"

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


def sample_once(arm):
    d = ARMS[arm]
    cmd = ["kubectl"] + (["--context", os.environ["KCTX"]] if os.environ.get("KCTX") else []) + \
          ["-n", NS, "get", "%s.%s" % (d["plural"], GROUP), d["cr"], "-o", "json"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            return {"t": time.time(), "arm": arm, "ok": False, "why": "kubectl rc %d: %s" % (r.returncode, r.stderr.strip()[:200])}
        return {"t": time.time(), "arm": arm, "ok": True, "conds": condense(json.loads(r.stdout))}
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
    ev = {}
    for e in events or []:
        ev[e.get("reason", "?")] = ev.get(e.get("reason", "?"), 0) + 1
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


def analyse(reqs, samples, events, ctl_text, bad_lines=0):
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
    if ctl_text is None:
        rep["notes"].append("controller log UNREAD (this is not zero lines)")
    for a in ORDER:
        lines = None if ctl_text is None else \
            [l for l in ctl_text.splitlines() if ARMS[a]["cr"] in l and re.search(r"drift|updat|patch", l, re.I)]
        ev = None if events is None else [e for e in events if e.get("name") == ARMS[a]["cr"]]
        rep["arms"].append(judge_arm(a, reqs, samples, ev, lines, resync))
    vs = [x["verdict"] for x in rep["arms"]]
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
        out.append("%-10s   events=%s; controller-log lines naming this CR with drift|updat|patch=%s (best-effort grep)"
                   % ("", a["events"], a["ctl_lines"]))
        for t in a["transitions"]:
            out.append("%-10s   +%6.0fs  %s" % ("", t["at_s"], t["conds"]))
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


def simulate(cmp_fn, resync=180.0, horizon=1260.0, step=30.0, ready=True, start_at=1000.0):
    """-> (reqs, samples) from the REAL mock over HTTP with a virtual clock. The modelled
    controller checks on the resync grid, writes on drift where the kind has an update verb,
    and latches after MAX_DRIFT_REPEATS drifting checks."""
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
    try:
        t = 0.0
        while t <= horizon:
            now[0] = start_at + t
            for a in ORDER:
                d = ARMS[a]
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
                        if checks[a] >= MAX_DRIFT_REPEATS:
                            latched[a] = True
                up = ready and t >= 5
                conds = [["Ready", "True" if up else "False", "Available" if up else "Creating"]]
                if latched[a]:
                    conds.append(["DriftNotConverging", "True", "DriftNotConverging"])
                samples.append({"t": start_at + t, "arm": a, "ok": True, "conds": conds})
            t += step
    finally:
        srv.shutdown()
        srv.server_close()
    return [json.loads(l) for l in lines], samples


def self_test():
    npass = nfail = 0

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
    rep, rc = analyse(reqs, samples, [], "")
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
    rep_n, rc_n = analyse(reqs_n, samples_n, [], "")
    vn = verdicts(rep_n)
    t("no-op comparator: subject-a is a FINDING (not reproduced), never PASS", "FINDING", vn["subject-a"])
    t("no-op comparator: run exit is 1", 1, rc_n)
    t("no-op comparator: the verdicts DIFFER from the faithful run's", True, vn != v)
    t("no-op comparator: the control still reads quiet (so the subject is what moved)", "PASS", vn["control-a"])
    rep_l, _ = analyse(*simulate(lambda c, r: True), [], "")
    t("an always-drift comparator makes control-a a FINDING", "FINDING", verdicts(rep_l)["control-a"])

    print("== VOID, strictly distinct from zero")
    rep_z, rc_z = analyse([], samples, [], "")
    t("zero requests -> every arm VOID", ["VOID"] * 4, [a["verdict"] for a in rep_z["arms"]])
    t("zero requests -> exit 2, never 0", 2, rc_z)
    t("a VOID line carries no write count", False, "writes_total" in render(rep_z))
    own = [{"ts": 1.0, "m": "GET", "p": "/v2.1/p/os-quota-sets/tenant-subj-a", "arm": "subject-a", "code": 200, "ua": SELFCHECK_UA}] * 3
    rep_o, rc_o = analyse(own, samples, [], "")
    t("only the workflow's own reachability checks -> still VOID (they are not the controller)", 2, rc_o)
    rep_s, rc_s = analyse(*simulate(drift, horizon=360.0), [], "")
    t("short window (360s < 420s) -> VOID on every arm", ["VOID"] * 4, [a["verdict"] for a in rep_s["arms"]])
    t("short window says TOO SHORT, not zero", True, all("TOO SHORT" in a["why"] for a in rep_s["arms"]))
    t("short window -> exit 2", 2, rc_s)
    reqs_m = [r for r in reqs if r["arm"] != "control-a"]
    rep_m, rc_m = analyse(reqs_m, samples, [], "")
    t("one arm never reached -> that arm VOID, the others still read", ["PASS", "VOID", "MEASURED", "PASS"],
      [a["verdict"] for a in rep_m["arms"]])
    t("one VOID outranks a clean rest: exit 2", 2, rc_m)
    rep_nr, _ = analyse(*simulate(drift, ready=False), [], "")
    t("a control that never reached Ready is VOID, not quiet", "VOID", verdicts(rep_nr)["control-a"])
    rep_g, _ = analyse([r for r in reqs if r["m"] != "GET"], samples, [], "")
    t("control-b with no GET after the first resync -> VOID (second pass never seen)", True,
      verdicts(rep_g)["control-b"] == "VOID" and "second Observe pass" in arm(rep_g, "control-b")["why"])
    rep_u, _ = analyse(reqs, [dict(s, ok=False) for s in samples], [], "")
    t("unreadable samples -> VOID, not an empty condition list", "VOID", verdicts(rep_u)["subject-a"])

    print("== a window that proves reproduction but cannot judge the latch")
    rep_c, _ = analyse(*simulate(drift, horizon=600.0), [], "")
    ca = arm(rep_c, "subject-a")
    t("600s: subject-a PASS and says the latch is UNDETERMINED", True, ca["verdict"] == "PASS" and "UNDETERMINED" in ca["why"])

    print("== resync is read from the controller's own line")
    t("Starting. line parsed from nanoseconds", {180.0}, resync_from_ctl('{"msg":"Starting.","resyncInterval":180000000000}'))
    rep_r, _ = analyse(reqs, samples, [], '{"msg":"Starting.","resyncInterval":900000000000}')
    t("a 900s resync makes the same 1260s run TOO SHORT (needs 1860s)", True,
      verdicts(rep_r)["subject-a"] == "VOID" and "TOO SHORT" in arm(rep_r, "subject-a")["why"])

    print("== credential gate")
    t("absent -> PROCEED", "PROCEED", token_gate("ABSENT")[0])
    t("exactly the placeholder -> PROCEED", "PROCEED", token_gate(PLACEHOLDER_B64)[0])
    t("a real-looking token -> VOID", "VOID", token_gate("cmVhbHRva2Vu")[0])
    t("'placeholder2' is not the placeholder -> VOID", "VOID", token_gate("cGxhY2Vob2xkZXIy")[0])
    t("unreadable -> VOID, never absent", "VOID", token_gate("UNREADABLE")[0])
    t("the constant is base64 of the literal", "placeholder", base64.b64decode(PLACEHOLDER_B64).decode())

    print("== the stand-in never logs a header or a body")
    t("no logged line contains the token literal", 0, sum(1 for r in reqs if "placeholder" in json.dumps(r)))

    print("\n  %d passed, %d failed" % (npass, nfail))
    return 0 if nfail == 0 else 1


def main(argv):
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
            print("usage: analyse --mock-log F --samples F [--events F] [--ctl-log F]", file=sys.stderr)
            return EXIT_USAGE
        reqs, bad = load_jsonl(opt["mock-log"])
        samples, _ = load_jsonl(opt["samples"])
        if reqs is None or samples is None:
            print("VOID: the mock log or the samples file could not be READ. Nothing was measured.")
            return EXIT_VOID
        events = ctl = None
        if "events" in opt:
            try:
                with open(opt["events"]) as f:
                    items = json.load(f).get("items", [])
                events = [{"name": (e.get("involvedObject") or {}).get("name", ""), "reason": e.get("reason", "")} for e in items]
            except (OSError, ValueError):
                events = None
        if "ctl-log" in opt:
            try:
                with open(opt["ctl-log"]) as f:
                    ctl = f.read()
            except OSError:
                ctl = None
        rep, rc = analyse(reqs, samples, events, ctl, bad)
        print(render(rep))
        print({0: "EXIT 0: no VOID and no FINDING", 1: "EXIT 1: FINDING (an arm contradicted its prediction)",
               2: "EXIT 2: VOID (something was NOT measured; this is not a pass)"}[rc])
        return rc
    print(__doc__, file=sys.stderr)
    return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
