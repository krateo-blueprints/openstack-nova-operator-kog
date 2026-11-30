#!/usr/bin/env python3
"""Compare this PR's generated-CRD fingerprint with main's, and REFUSE a change.

Usage (CI, one smoke matrix leg):
    hack/crd-shape-diff.py ci --arm floor --head-version 0.54.1 \
        --head /tmp/crd-shape.txt
Usage (offline, any two files -- what the self-test and a reviewer use):
    hack/crd-shape-diff.py compare BASE.txt HEAD.txt --arm floor \
        --base-version 0.52.0 --head-version 0.54.1
    hack/crd-shape-diff.py --self-test

WHY THIS EXISTS. hack/crd-shape.py printed a fingerprint and uploaded it, and the
step's own comment said a bump PR's fingerprint "can be diffed against main's".
Nothing did the diff. hack/render-check.sh does, but it is a manual tool whose
only CI use is its refusals. So an oasgen pin move shipped with nothing watching
for a changed schema. This is the watcher.

THE HARDEST CLASS IS A NEW `default`. The API server materialises a CRD default
onto EXISTING stored objects, rest-dynamic-controller sends spec values whole,
and `kubectl apply` will not prune the result -- so reverting the CRD does not
undo it. Every other schema change is recoverable by reverting; that one is not.
It is reported first, labelled UNRECOVERABLE, and an ACK that covers one must say
so in a separate, non-empty field.

WHERE THE BASELINE COMES FROM, and why not a committed file. The baseline is the
`crd-shape-<ver>` artifact of main's smoke run FOR THE EXACT COMMIT THIS PR'S
MERGE REF WAS BUILT ON (the merge commit's first parent), for the SAME ARM.
  * Same arm, not same version: a pin-bump PR changes the head version, so main's
    artifact for the NEW version does not exist. The baseline version is read
    from main's own smoke.yaml at that commit.
  * Exact commit, not "latest green main run": a newer main run can contain
    changes this PR's merge ref does not, and that would manufacture a diff.
  * An artifact, not a committed baseline: it refreshes itself on every main
    push, so there is nothing to regenerate and nothing to rot. A committed file
    would have to be updated by hand in every PR that moves a field, and the
    update would itself be the unreviewed way past the check.
  The drawback is real and chosen: the artifact can be absent (main's run not
  finished yet, failed, or older than the 90-day retention). That is a REFUSAL,
  never a pass. The remedy is to re-run once main's smoke has finished, or
  dispatch smoke on main to mint a fresh baseline.

HOW A LEGITIMATE CHANGE GETS THROUGH. Same pattern as hack/prebump-gate.py: an
ACK in ACKS below, keyed by (arm, base version, head version) and PINNED to the
SHA-256 of the canonical diff. Change one line of the diff and the hash no longer
matches, so the ACK stops applying and the check refuses again -- it never falls
back to the ACK. An ACK cannot be a blanket exemption. A diff containing a
`default` change additionally needs `default_class`, a written account of what
the default materialises onto and why that is acceptable.

EXIT CODES (nonzero in every case that is not a verified match or a matching ACK):
    0  fingerprints equal, or every difference covered by a matching ACK,
       or (ci mode only) the event is not a pull request -- printed as
       NOT COMPARED, never as a match
    1  REFUSED: an unexplained change
    2  VOID: the instrument failed (baseline unobtainable, empty, unparseable,
       or the two sides cannot be told apart)
   64  usage
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile

GROUP = "nova.openstack.krateo.io"
WORKFLOW = "smoke.yaml"
STAMP_PREFIX = "# crd-shape keywords:"
COUNT_RE = re.compile(r"^# (\d+) CRDs in (\S+), (\d+) constrained fields$")
KEYWORDS = ("type", "enum", "pattern", "format", "minLength", "maxLength",
            "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
            "multipleOf", "minItems", "maxItems", "uniqueItems", "minProperties",
            "maxProperties", "required", "default", "nullable",
            "additionalProperties")
_KW_ALT = "|".join(KEYWORDS)
# A default's value may contain spaces, so it ends at the next KEYWORD=, not at
# the next space.
DEFAULT_RE = re.compile(r"(?:^| )default=(.*?)(?= (?:%s)=|$)" % _KW_ALT)

# ACKS: (arm, base_version, head_version) -> {patch_sha256, finding, default_class?}
# Empty on purpose. The first entry belongs to the first intended change, and the
# refusal message prints the exact hash and diff to record.
ACKS = {
    ('platform', '0.98.0', '0.98.0'): {
        "patch_sha256": "b13cb8f94ab2ea634f5abb2b464e91ef4dc42767a31cbbc183454088fe5e6e3f",
        "finding": "ComputeVolumeAttachment enabled by default (2026-11-30, Diego's decision, "
                   "arm re-run green at 0.98.0 with the dotted identifier): 38 lines ADDED, 0 "
                   "changed, 0 removed. 26 are the new resource CRD (v2-1), 12 its "
                   "Configuration CRD (v1alpha1). Default render goes 12 -> 14 CRDs, "
                   "266 -> 304 constrained fields.",
        "default_class": "the one default is "
                         "ComputeVolumeAttachmentConfiguration spec.authentication.apiKey.header "
                         "= 'X-Auth-Token', the SAME default every other Configuration kind "
                         "already carries; it materialises onto the credential header name only.",
    },
    ('floor', '0.54.1', '0.54.1'): {
        "patch_sha256": "b13cb8f94ab2ea634f5abb2b464e91ef4dc42767a31cbbc183454088fe5e6e3f",
        "finding": "ComputeVolumeAttachment enabled by default (2026-11-30, Diego's decision, "
                   "arm re-run green at 0.98.0 with the dotted identifier): 38 lines ADDED, 0 "
                   "changed, 0 removed. 26 are the new resource CRD (v2-1), 12 its "
                   "Configuration CRD (v1alpha1). Default render goes 12 -> 14 CRDs, "
                   "266 -> 304 constrained fields.",
        "default_class": "the one default is "
                         "ComputeVolumeAttachmentConfiguration spec.authentication.apiKey.header "
                         "= 'X-Auth-Token', the SAME default every other Configuration kind "
                         "already carries; it materialises onto the credential header name only.",
    },
}


class Void(Exception):
    """The instrument failed. Maps to exit 2 -- never to a pass."""


def sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# parsing -- strict, because "could not read it" must not look like "no change"
# ---------------------------------------------------------------------------
def parse_fingerprint(text, label):
    """-> (stamp, {(kind, version, path): rest}). Raises Void on anything off."""
    if not text or not text.strip():
        raise Void(f"{label} fingerprint is EMPTY. An empty file diffs equal to "
                   f"another empty file, which would read as 'no change'.")
    lines = text.splitlines()
    if not lines[0].startswith(STAMP_PREFIX):
        raise Void(f"{label} fingerprint line 1 is not the `{STAMP_PREFIX}` stamp "
                   f"(got {lines[0][:80]!r}); this is not a crd-shape.py output.")
    if len(lines) < 2:
        raise Void(f"{label} fingerprint has a stamp and nothing else.")
    m = COUNT_RE.match(lines[1])
    if not m:
        raise Void(f"{label} fingerprint line 2 is not the CRD-count header "
                   f"(got {lines[1][:80]!r}).")
    crds, group, declared = int(m.group(1)), m.group(2), int(m.group(3))
    if group != GROUP:
        raise Void(f"{label} fingerprint is for group {group}, not {GROUP}.")
    if crds == 0 or declared == 0:
        raise Void(f"{label} fingerprint declares {crds} CRDs / {declared} fields. "
                   f"A fingerprint of nothing cannot witness an absence of change.")
    body = {}
    for ln in lines[2:]:
        if not ln.strip():
            continue
        parts = ln.split(" ", 3)
        if len(parts) < 3 or ln.startswith("#"):
            raise Void(f"{label} fingerprint has an unparseable line: {ln[:100]!r}")
        key = (parts[0], parts[1], parts[2])
        if key in body:
            raise Void(f"{label} fingerprint repeats {key}; two sides of a diff "
                       f"must each be a function of the path.")
        body[key] = parts[3] if len(parts) == 4 else ""
    if len(body) != declared:
        raise Void(f"{label} fingerprint header declares {declared} fields but "
                   f"carries {len(body)}: truncated or hand-edited.")
    return lines[0], body


def default_of(rest):
    m = DEFAULT_RE.search(rest)
    return m.group(1) if m else None


# ---------------------------------------------------------------------------
# the comparison
# ---------------------------------------------------------------------------
def classify(base, head):
    """-> (default_changes, shape_changes, canonical_diff_text).

    default_changes/shape_changes are lists of printable strings. A key whose
    `default` value differs (appears, disappears, or changes) is a DEFAULT change
    even if its other constraints also moved; the rest are SHAPE changes.
    """
    dflt, shape, canon = [], [], []
    for key in sorted(set(base) | set(head)):
        b, h = base.get(key), head.get(key)
        if b == h:
            continue
        name = " ".join(key)
        bd = default_of(b) if b is not None else None
        hd = default_of(h) if h is not None else None
        if bd != hd:
            if bd is None:
                what = f"NEW default={hd}"
            elif hd is None:
                what = f"default REMOVED (was {bd})"
            else:
                what = f"default CHANGED {bd} -> {hd}"
            if b is None:
                what += " (on a NEW field)"
            elif h is None:
                what += " (field removed)"
            dflt.append(f"{name}: {what}")
        else:
            if b is None:
                shape.append(f"{name}: field ADDED  [{h}]")
            elif h is None:
                shape.append(f"{name}: field REMOVED  [{b}]")
            else:
                shape.append(f"{name}: CHANGED  [{b}] -> [{h}]")
        if b is not None:
            canon.append(f"-{name} {b}")
        if h is not None:
            canon.append(f"+{name} {h}")
    return dflt, shape, "\n".join(canon) + "\n"


def compare(base_text, head_text, arm, base_ver, head_ver, acks=None, out=print):
    """Return an exit code. Raises Void for an unreadable side."""
    acks = ACKS if acks is None else acks
    bstamp, base = parse_fingerprint(base_text, "BASELINE")
    hstamp, head = parse_fingerprint(head_text, "HEAD")
    header = []
    if bstamp != hstamp:
        # The instrument changed: the two sides were produced by different
        # keyword sets, so a diff of their bodies would blame the schema for it.
        # Reported as a change of its own and ACKable like any other.
        header = [f"INSTRUMENT: keyword stamp differs\n      base {bstamp}\n      head {hstamp}"]
    dflt, shape, canon = classify(base, head)
    canon = (f"stamp -{bstamp}\nstamp +{hstamp}\n" if header else "") + canon
    out(f"  {arm}: baseline {len(base)} fields (oasgen {base_ver}) vs head "
        f"{len(head)} fields (oasgen {head_ver})")
    if not (dflt or shape or header):
        out(f"  MATCH: identical fingerprints ({len(head)} fields).")
        return 0

    h = sha256(canon)
    for d in dflt:
        out(f"  DEFAULT   {d}")
    if dflt:
        out("            ^ UNRECOVERABLE class: the API server materialises a "
            "default onto EXISTING objects and reverting the CRD does not remove "
            "it. Stop and read what it would be applied to.")
    for s in shape:
        out(f"  SHAPE     {s}")
    for s in header:
        out(f"  {s}")

    ack = acks.get((arm, base_ver, head_ver))
    if ack is not None:
        if ack.get("patch_sha256") != h:
            out(f"  REFUSED: an ACK exists for ({arm}, {base_ver} -> {head_ver}) but "
                f"it is STALE: recorded against diff sha256 "
                f"{str(ack.get('patch_sha256'))[:16]}... and this diff hashes to "
                f"{h[:16]}.... The diff changed since it was reviewed; re-read it "
                f"and re-record. The check does not fall back to a stale ack.")
            return 1
        if dflt and not str(ack.get("default_class", "")).strip():
            out(f"  REFUSED: the ACK matches this diff, but the diff contains a "
                f"`default` change and the ACK has no `default_class`. A default "
                f"is unrecoverable, so accepting one needs its own written "
                f"account, not the general finding.")
            return 1
        if not str(ack.get("finding", "")).strip():
            out("  REFUSED: the matching ACK has an empty `finding`.")
            return 1
        out(f"  ACK       diff matches the recorded ack (sha256 {h[:16]}...)")
        out(f"            finding: {ack['finding']}")
        if dflt:
            out(f"            default_class: {ack['default_class']}")
        return 0

    out(f"  REFUSED: {len(dflt)} default change(s), {len(shape)} shape change(s)"
        f"{', and an instrument change' if header else ''} between main and this PR, "
        f"and no ACK covers them.")
    out(f"  To accept an INTENDED change, add to ACKS in hack/crd-shape-diff.py:")
    out(f"      ({arm!r}, {base_ver!r}, {head_ver!r}): {{")
    out(f"          \"patch_sha256\": \"{h}\",")
    out(f"          \"finding\": \"<what changed and why it is intended>\",")
    if dflt:
        out(f"          \"default_class\": \"<what each default materialises onto, "
            f"and why that is acceptable>\",")
    out(f"      }},")
    out("  The diff that hash covers:")
    for ln in canon.splitlines():
        out(f"      {ln}")
    return 1


# ---------------------------------------------------------------------------
# obtaining main's baseline (ci mode)
# ---------------------------------------------------------------------------
class Gh:
    def __init__(self, gh_bin):
        self.bin = gh_bin

    def run(self, *args):
        try:
            r = subprocess.run((self.bin,) + args, capture_output=True, text=True,
                               timeout=180)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise Void(f"gh invocation failed ({e})")
        if r.returncode != 0:
            raise Void(f"gh {' '.join(args)[:140]} failed (rc={r.returncode}): "
                       f"{r.stderr.strip()[:300]}")
        return r.stdout

    def json(self, *args):
        txt = self.run(*args)
        try:
            return json.loads(txt)
        except json.JSONDecodeError as e:
            raise Void(f"gh returned non-JSON for {' '.join(args)[:100]} ({e})")


def merge_first_parent(git_bin="git"):
    r = subprocess.run([git_bin, "cat-file", "-p", "HEAD"], capture_output=True, text=True)
    if r.returncode != 0:
        raise Void(f"could not read HEAD: {r.stderr.strip()}")
    parents = [ln.split()[1] for ln in r.stdout.splitlines() if ln.startswith("parent ")]
    if len(parents) != 2:
        raise Void(f"HEAD has {len(parents)} parent(s). A pull_request run checks "
                   f"out a MERGE commit (2 parents) whose first parent is main; "
                   f"anything else means there is no 'main side' to compare with.")
    return parents[0]


def baseline_version(gh, repo, base_sha, arm):
    """The oasgen version main's smoke.yaml assigned to `arm` at base_sha."""
    import yaml
    raw = gh.run("api", "-H", "Accept: application/vnd.github.raw",
                 f"repos/{repo}/contents/.github/workflows/{WORKFLOW}?ref={base_sha}")
    try:
        doc = yaml.safe_load(raw)
        inc = doc["jobs"]["smoke"]["strategy"]["matrix"]["include"]
    except Exception as e:  # noqa: BLE001 -- any shape surprise is VOID
        raise Void(f"could not read the smoke matrix from main@{base_sha[:12]} ({e})")
    hits = [i.get("oasgen") for i in inc if i.get("arm") == arm]
    if len(hits) != 1 or not hits[0]:
        raise Void(f"main@{base_sha[:12]} has no (or an ambiguous) smoke arm named "
                   f"{arm!r}: there is no baseline for an arm main never ran. A "
                   f"new arm needs a deliberate first baseline, not a pass.")
    return str(hits[0])


def fetch_baseline(gh, repo, base_sha, base_ver, dest):
    runs = gh.json("api", f"repos/{repo}/actions/workflows/{WORKFLOW}/runs"
                          f"?head_sha={base_sha}&branch=main&event=push&per_page=30")
    cand = [r for r in runs.get("workflow_runs", [])
            if r.get("head_sha") == base_sha and r.get("status") == "completed"
            and r.get("conclusion") == "success"]
    if not cand:
        seen = [(r.get("status"), r.get("conclusion")) for r in runs.get("workflow_runs", [])]
        raise Void(f"main has no COMPLETED SUCCESSFUL smoke run for {base_sha[:12]} "
                   f"(runs seen for that sha: {seen or 'none'}). Either it has not "
                   f"finished, it failed, or it never ran. That is NOT 'nothing "
                   f"changed'. Re-run this job once main's smoke is green.")
    run = max(cand, key=lambda r: r.get("run_number", 0))
    rid = run["id"]
    if str(rid) == os.environ.get("GITHUB_RUN_ID", ""):
        raise Void("the baseline run IS this run; a file compared with itself "
                   "asserts nothing.")
    arts = gh.json("api", f"repos/{repo}/actions/runs/{rid}/artifacts?per_page=100")
    name = f"crd-shape-{base_ver}"
    hit = [a for a in arts.get("artifacts", []) if a.get("name") == name]
    if len(hit) != 1:
        raise Void(f"main's run {rid} publishes {len(hit)} artifact(s) named {name} "
                   f"(has: {sorted(a.get('name') for a in arts.get('artifacts', []))})")
    if hit[0].get("expired"):
        raise Void(f"artifact {name} of main's run {rid} has EXPIRED (90-day "
                   f"retention). Dispatch smoke on main to mint a fresh baseline.")
    os.makedirs(dest, exist_ok=True)
    gh.run("run", "download", str(rid), "-n", name, "-D", dest, "-R", repo)
    path = os.path.join(dest, "crd-shape.txt")
    if not os.path.isfile(path):
        raise Void(f"downloaded {name} but {path} is not there "
                   f"(found {sorted(os.listdir(dest))})")
    with open(path, encoding="utf-8") as f:
        return f.read(), rid


def ci(args):
    arm, head_ver, head_path = args["arm"], args["head_version"], args["head"]
    event = os.environ.get("GITHUB_EVENT_NAME", "")
    if event != "pull_request":
        print(f"::notice::crd-shape-diff: NOT COMPARED (event is {event!r}, not "
              f"pull_request). On main this fingerprint becomes the next PR's "
              f"baseline; comparing it with itself would assert nothing.")
        print("  NOT COMPARED -- this is a skip, not a match.")
        return 0
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not repo:
        raise Void("GITHUB_REPOSITORY is unset")
    gh = Gh(os.environ.get("GH_BIN", "gh"))
    with open(head_path, encoding="utf-8") as f:
        head_text = f.read()
    base_sha = merge_first_parent()
    head_sha = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True,
                              text=True).stdout.strip()
    if not head_sha or head_sha == base_sha:
        raise Void("HEAD equals its own first parent; base and head are the same commit.")
    base_ver = baseline_version(gh, repo, base_sha, arm)
    print(f"  main@{base_sha[:12]} ran arm {arm} on oasgen {base_ver}; this PR runs "
          f"{head_ver}")
    with tempfile.TemporaryDirectory() as d:
        base_text, rid = fetch_baseline(gh, repo, base_sha, base_ver, d)
    print(f"  baseline: artifact crd-shape-{base_ver} of main run {rid}")
    return compare(base_text, head_text, arm, base_ver, head_ver)


# ---------------------------------------------------------------------------
# self-test: every refusal below was observed to fire, and each has a control
# ---------------------------------------------------------------------------
def _fp(rows, stamp=None):
    body = sorted(rows)
    return "\n".join([stamp or f"{STAMP_PREFIX} a,b,default",
                      f"# 2 CRDs in {GROUP}, {len(body)} constrained fields"] + body) + "\n"


def self_test():
    quiet = lambda *_a, **_k: None  # noqa: E731
    base_rows = [
        "ComputeServer v2-1 spec.server.name type=string",
        "ComputeServer v2-1 spec.server.flavorRef type=string required=['x']",
        "ComputeFlavor v2-1 spec.flavor.default type=boolean",      # property NAMED default
        "ComputeFlavor v2-1 spec.flavor.ram type=integer minimum=1",
    ]
    base = _fp(base_rows)
    problems = []

    def want(name, got, expect):
        if got != expect:
            problems.append(f"{name}: expected rc {expect}, got {got}")

    def run(head, acks=None, base_text=base):
        try:
            return compare(base_text, head, "floor", "1.0.0", "1.1.0", acks, out=quiet)
        except Void:
            return 2

    # CONTROL: identical passes, and a property NAMED default is not a default.
    want("identical", run(base), 0)
    # A new default on an existing field: the hardest class, refused.
    withdef = _fp(base_rows[:-1] + ["ComputeFlavor v2-1 spec.flavor.ram type=integer minimum=1 default=0"])
    want("new default refused", run(withdef), 1)
    want("new default {} refused", run(_fp(base_rows + ["ComputeServer v2-1 spec.server.meta type=object default={}"])), 1)
    want("new falsy default '' refused", run(_fp(base_rows + ["ComputeServer v2-1 spec.server.s type=string default=''"])), 1)
    # A default that CHANGES and one that is REMOVED.
    d0 = _fp(base_rows + ["ComputeServer v2-1 spec.server.n type=string default='a b'"])
    d1 = _fp(base_rows + ["ComputeServer v2-1 spec.server.n type=string default='a c'"])
    want("changed default (with spaces) refused", run(d1, base_text=d0), 1)
    want("removed default refused", run(base, base_text=d0), 1)
    # Ordinary shape drift is refused too.
    want("added field refused", run(_fp(base_rows + ["ComputeServer v2-1 spec.server.x type=string"])), 1)
    want("removed field refused", run(_fp(base_rows[:-1])), 1)
    want("changed constraint refused", run(_fp(base_rows[:-1] + ["ComputeFlavor v2-1 spec.flavor.ram type=integer minimum=2"])), 1)
    want("stamp change refused", run(_fp(base_rows, stamp=f"{STAMP_PREFIX} a,b")), 1)

    # Classification: default vs shape must come out in the right bucket.
    dc, sc, _ = classify(parse_fingerprint(base, "b")[1], parse_fingerprint(withdef, "h")[1])
    if not (len(dc) == 1 and not sc and "NEW default=0" in dc[0]):
        problems.append(f"classify: a new default must be DEFAULT class only, got {dc!r} / {sc!r}")
    dc, sc, _ = classify(parse_fingerprint(base, "b")[1],
                         parse_fingerprint(_fp(base_rows[:-1] + ["ComputeFlavor v2-1 spec.flavor.ram type=integer minimum=2"]), "h")[1])
    if dc or len(sc) != 1:
        problems.append(f"classify: a minimum change must be SHAPE only, got {dc!r} / {sc!r}")
    dc, _, _ = classify(parse_fingerprint(base, "b")[1],
                        parse_fingerprint(_fp(base_rows[:2] + ["ComputeFlavor v2-1 spec.flavor.default type=boolean", "ComputeFlavor v2-1 spec.flavor.ram type=integer minimum=1"]), "h")[1])
    if dc:
        problems.append(f"classify: a property NAMED default is not a default: {dc!r}")

    # INSTRUMENT FAILURES: each must be VOID (2), never 0.
    want("empty baseline", run(base, base_text=""), 2)
    want("whitespace baseline", run(base, base_text="\n  \n"), 2)
    want("empty head", run("", base_text=base), 2)
    want("garbage baseline", run(base, base_text="<html>rate limited</html>"), 2)
    want("no-stamp", run(base, base_text="\n".join(base.splitlines()[1:])), 2)
    want("zero fields declared", run(base, base_text=f"{STAMP_PREFIX} a\n# 0 CRDs in {GROUP}, 0 constrained fields\n"), 2)
    want("truncated body", run(base, base_text="\n".join(base.splitlines()[:-1]) + "\n"), 2)
    want("wrong group", run(base, base_text=base.replace(GROUP, "other.io")), 2)
    want("duplicate key", run(base, base_text=base + base_rows[0] + "\n"), 2)

    # ACKS: a matching ack passes; every way to misuse one refuses.
    _, _, canon = classify(parse_fingerprint(base, "b")[1], parse_fingerprint(withdef, "h")[1])
    k = ("floor", "1.0.0", "1.1.0")
    good = {"patch_sha256": sha256(canon), "finding": "intended", "default_class": "reviewed"}
    want("matching ack passes", run(withdef, {k: good}), 0)
    want("stale ack refused", run(withdef, {k: dict(good, patch_sha256="0" * 64)}), 1)
    want("default without default_class refused", run(withdef, {k: {"patch_sha256": sha256(canon), "finding": "intended"}}), 1)
    want("blank default_class refused", run(withdef, {k: dict(good, default_class="  ")}), 1)
    want("empty finding refused", run(withdef, {k: dict(good, finding="")}), 1)
    want("ack for another pair does not apply", run(withdef, {("floor", "1.0.0", "9.9.9"): good}), 1)
    want("ack for another arm does not apply", run(withdef, {("platform", "1.0.0", "1.1.0"): good}), 1)
    # An ACK for the NON-default diff must not cover a diff that also adds a default.
    only_shape = _fp(base_rows + ["ComputeServer v2-1 spec.server.x type=string"])
    _, _, canon2 = classify(parse_fingerprint(base, "b")[1], parse_fingerprint(only_shape, "h")[1])
    both = _fp(base_rows + ["ComputeServer v2-1 spec.server.x type=string default='z'"])
    want("shape ack cannot smuggle a default", run(both, {k: {"patch_sha256": sha256(canon2), "finding": "x"}}), 1)

    # ci-mode baseline fetch with a stub gh: each failure must be VOID.
    class Stub(Gh):
        def __init__(self, runs, arts, smoke_yaml, dl=True):
            self.runs, self.arts, self.yaml, self.dl = runs, arts, smoke_yaml, dl

        def run(self, *a):
            if a[0] == "api" and "Accept: application/vnd.github.raw" in a:
                return self.yaml
            if a[0] == "run" and a[1] == "download":
                if self.dl:
                    with open(os.path.join(a[a.index("-D") + 1], "crd-shape.txt"), "w") as f:
                        f.write(base)
                return ""
            raise AssertionError(a)

        def json(self, *a):
            return self.runs if "/runs?" in a[1] else self.arts

    yml = "jobs:\n  smoke:\n    strategy:\n      matrix:\n        include:\n          - {arm: floor, oasgen: '1.0.0'}\n"
    okrun = {"workflow_runs": [{"id": 7, "head_sha": "S", "status": "completed", "conclusion": "success", "run_number": 1}]}
    okart = {"artifacts": [{"name": "crd-shape-1.0.0", "expired": False}]}

    def fetch(runs=okrun, arts=okart, y=yml, dl=True, arm="floor"):
        try:
            gh = Stub(runs, arts, y, dl)
            v = baseline_version(gh, "o/r", "S", arm)
            with tempfile.TemporaryDirectory() as d:
                text, _ = fetch_baseline(gh, "o/r", "S", v, d)
            return 0 if text == base else 5
        except Void:
            return 2
    want("fetch happy path (control)", fetch(), 0)
    want("no run for the sha", fetch(runs={"workflow_runs": []}), 2)
    want("run still in progress", fetch(runs={"workflow_runs": [dict(okrun["workflow_runs"][0], status="in_progress", conclusion=None)]}), 2)
    want("run failed", fetch(runs={"workflow_runs": [dict(okrun["workflow_runs"][0], conclusion="failure")]}), 2)
    want("run for a different sha", fetch(runs={"workflow_runs": [dict(okrun["workflow_runs"][0], head_sha="OTHER")]}), 2)
    want("artifact absent", fetch(arts={"artifacts": []}), 2)
    want("artifact expired", fetch(arts={"artifacts": [{"name": "crd-shape-1.0.0", "expired": True}]}), 2)
    want("download wrote nothing", fetch(dl=False), 2)
    want("arm unknown to main", fetch(arm="platform"), 2)
    want("unparseable main smoke.yaml", fetch(y="{{{"), 2)
    os.environ["GITHUB_RUN_ID"] = "7"
    want("baseline run is this run", fetch(), 2)
    del os.environ["GITHUB_RUN_ID"]

    if problems:
        print("SELF-TEST FAILED:", file=sys.stderr)
        for p in problems:
            print("  " + p, file=sys.stderr)
        return 4
    print("self-test: every default/shape change, instrument failure and ack misuse "
          "behaved (and the identical-input control passed)")
    return 0


def main(argv):
    if argv[:1] == ["--self-test"]:
        return self_test()
    try:
        if argv[:1] == ["compare"] and len(argv) >= 3:
            opts = dict(zip(argv[3::2], argv[4::2]))
            with open(argv[1], encoding="utf-8") as f:
                b = f.read()
            with open(argv[2], encoding="utf-8") as f:
                h = f.read()
            if os.path.abspath(argv[1]) == os.path.abspath(argv[2]):
                raise Void("baseline and head are the same file")
            return compare(b, h, opts.get("--arm", "?"), opts.get("--base-version", "?"),
                           opts.get("--head-version", "?"))
        if argv[:1] == ["ci"]:
            opts = dict(zip(argv[1::2], argv[2::2]))
            try:
                args = {"arm": opts["--arm"], "head_version": opts["--head-version"],
                        "head": opts["--head"]}
            except KeyError:
                print(__doc__, file=sys.stderr)
                return 64
            return ci(args)
    except Void as e:
        print(f"  VOID: {e}\n  This is the instrument failing, NOT 'nothing changed'. "
              f"The check does not pass.", file=sys.stderr)
        return 2
    except Exception as e:  # noqa: BLE001 -- a crash must not read as REFUSED (1) or a pass
        print(f"  VOID: unexpected {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    print(__doc__, file=sys.stderr)
    return 64


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
