#!/usr/bin/env python3
"""Does smoke.yaml's `platform` arm still track the installer's oasgen-provider pin?

WHY. The `platform` arm of the smoke matrix exists to assert this chart against
the oasgen-provider version THE PLATFORM ACTUALLY SHIPS. Its version is a
hand-copied literal. If the installer moves its pin and we do not, the arm keeps
passing against a version nobody runs, and nothing says so.

WHERE IT RUNS: the daily canary (upstream-watch.yaml), NON-BLOCKING and OFF the
per-PR path. An installer-side outage or rename must never redden an unrelated
pull request, so smoke.yaml is only READ here, never changed (and its
`matrix.include` stays a literal list, which crd-shape-diff.py reads
structurally).

THREE VERDICTS, DISTINCT IN THE LOG, IN THE EXIT PATH AND IN WHAT IS FILED:

  AGREE     the installer's pin at its newest tag == the platform arm's literal.
            Files nothing (closes an open drift issue, with a run link).
  MISMATCH  both were read and they differ. Files/updates ONE drift issue.
  VOID      one of the two could not be read (fetch failed, tag list empty, file
            moved, YAML unparseable, record missing/duplicated/ambiguous, or the
            parse failed its own positive control). Files NO drift issue, says
            VOID on every line that matters, exits 3.

THE WHOLE POINT IS THE THIRD ONE. "No drift found" and "could not read the file"
must never produce the same output; every unreadable input raises Void and
there is no path from an exception to AGREE.

READ AT THE NEWEST TAG, not the default branch: the default branch can carry a
pin that is not yet released. The pins file is not at the repo root; it is
chart/files/component-pins.yaml, a ~850 KB dict with the component list nested
inside, so it is parsed as YAML (records are separated by very long comments;
grepping near the name is wrong). The crds record's `name` is not its chart
name, so records are matched on `chart`.

Issue filing REUSES upstream-watch-report.py's decision tables and de-dup search
(state=all, exact title, reopen not duplicate, abstain when the search fails).

Exit codes: 0 verdict reached and reported (AGREE or MISMATCH), 2 usage,
            3 VOID, or a GitHub write/search failed.
"""

import importlib.util
import json
import os
import re
import subprocess
import sys
import time

INSTALLER = "krateo-platformops/installer"
PINS_PATH = "chart/files/component-pins.yaml"
SMOKE_PATH = ".github/workflows/smoke.yaml"
ARM = "platform"
PROVIDER_CHART = "oasgen-provider"
CRDS_CHART = "oasgen-provider-crds"
# Positive control on the parse: the real file has 93 records. A parse that
# yields a handful found some other list, not the component list.
MIN_RECORDS = 20

PLAIN = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")

DRIFT_TITLE = "smoke's platform arm no longer matches the installer's oasgen-provider pin"
VOID_TITLE = "installer-pin drift check could not read the pin"


class Void(Exception):
    """An input could not be read. NEVER converted to agreement or mismatch."""


def vkey(v):
    m = PLAIN.match(v or "")
    return tuple(int(p) for p in m.groups()) if m else None


def _load_reporter():
    here = os.path.dirname(os.path.abspath(__file__))
    spec = importlib.util.spec_from_file_location(
        "upstream_watch_report", os.path.join(here, "upstream-watch-report.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def gh_run(args):
    """(rc, stdout, stderr) of `gh <args>`. Injected in the self-test."""
    try:
        p = subprocess.run(["gh"] + list(args), capture_output=True, text=True, timeout=120)
    except Exception as exc:                                   # noqa: BLE001
        return 127, "", f"{type(exc).__name__}: {exc}"
    return p.returncode, p.stdout, p.stderr


# ---------------------------------------------------------------- readers ---

ATTEMPTS = 3
BACKOFF = (5, 15)          # seconds before attempt 2 and 3
sleep = time.sleep         # replaced in the self-test


def fetch(gh, args):
    """A NETWORK read, retried: only a non-zero rc is retried.

    "GitHub was briefly unreachable" and "the pins file is unreadable" are
    different facts, and only the second needs a human. Everything after a
    successful fetch (YAML, missing record, disagreement, matrix shape) is
    deterministic and is NOT retried; it voids on the first read.
    Returns the last (rc, out, err); the caller voids on a persistent rc != 0.
    """
    rc, out, err = 1, "", "no attempt made"
    for i in range(ATTEMPTS):
        rc, out, err = gh(args)
        if rc == 0:
            return rc, out, err
        if i < ATTEMPTS - 1:
            # ATTEMPTS and BACKOFF are independent: past the end of BACKOFF the
            # last delay is reused rather than indexing out of range.
            delay = BACKOFF[min(i, len(BACKOFF) - 1)]
            print(f"  fetch failed (rc={rc}), attempt {i + 1}/{ATTEMPTS}; "
                  f"retrying in {delay}s", file=sys.stderr)
            sleep(delay)
    return rc, out, f"{err} (after {ATTEMPTS} attempts)"

def newest_tag(gh):
    rc, out, err = fetch(gh, ["api", f"repos/{INSTALLER}/tags?per_page=100"])
    if rc != 0:
        raise Void(f"could not list {INSTALLER} tags (rc={rc}): {err.strip()[:160]}")
    try:
        names = [t["name"] for t in json.loads(out)]
    except Exception as exc:                                   # noqa: BLE001
        raise Void(f"tag list unparseable: {exc}")
    plain = [n for n in names if vkey(n)]
    if not plain:
        raise Void(f"no plain X.Y.Z tag among {len(names)} tags returned")
    return max(plain, key=vkey)      # numeric, never lexical: 0.3.10 > 0.3.9


def records(doc):
    """Every dict carrying a `chart` key, wherever it nests."""
    found = []

    def walk(n):
        if isinstance(n, dict):
            if "chart" in n:
                found.append(n)
            for v in n.values():
                walk(v)
        elif isinstance(n, list):
            for v in n:
                walk(v)
    walk(doc)
    return found


def parse_pins(text):
    """-> (provider_version, crds_version, n_records). Raises Void."""
    import yaml
    try:
        doc = yaml.safe_load(text)
    except Exception as exc:                                   # noqa: BLE001
        raise Void(f"{PINS_PATH} is not parseable YAML: {str(exc)[:120]}")
    recs = records(doc)
    if len(recs) < MIN_RECORDS:
        raise Void(f"parsed only {len(recs)} component records (expected ~93, "
                   f"floor {MIN_RECORDS}): the file moved, was truncated, or its "
                   f"shape changed. That is not 'no oasgen record'.")
    out = []
    for chart in (PROVIDER_CHART, CRDS_CHART):
        hits = [r for r in recs if r.get("chart") == chart]
        if len(hits) != 1:
            raise Void(f"{len(hits)} records with chart={chart!r} (need exactly 1)")
        v = hits[0].get("version")
        if not isinstance(v, str) or not vkey(v):
            raise Void(f"chart={chart!r} has version {v!r}, not a plain X.Y.Z string")
        out.append(v)
    if out[0] != out[1]:
        raise Void(f"the installer pins {PROVIDER_CHART} {out[0]} but {CRDS_CHART} "
                   f"{out[1]}: ambiguous which one the arm should track")
    return out[0], out[1], len(recs)


def read_installer(gh):
    """-> (tag, version). Reads the pins file AT the newest tag."""
    tag = newest_tag(gh)
    rc, out, err = fetch(gh, ["api", "-H", "Accept: application/vnd.github.raw",
                              f"repos/{INSTALLER}/contents/{PINS_PATH}?ref={tag}"])
    if rc != 0:
        raise Void(f"could not fetch {PINS_PATH} at {tag} (rc={rc}): {err.strip()[:160]}")
    if not out.strip():
        raise Void(f"{PINS_PATH} at {tag} came back empty")
    ver, _, _ = parse_pins(out)
    return tag, ver


def read_arm(text):
    """The `platform` arm's oasgen literal from smoke.yaml text. Raises Void."""
    import yaml
    try:
        doc = yaml.safe_load(text)
        inc = doc["jobs"]["smoke"]["strategy"]["matrix"]["include"]
    except Exception as exc:                                   # noqa: BLE001
        raise Void(f"could not read jobs.smoke.strategy.matrix.include: {str(exc)[:120]}")
    if not isinstance(inc, list):
        raise Void("matrix.include is not a literal list (crd-shape-diff.py also "
                   "needs it literal): " + type(inc).__name__)
    hits = [i.get("oasgen") for i in inc if isinstance(i, dict) and i.get("arm") == ARM]
    if len(hits) != 1:
        raise Void(f"{len(hits)} matrix arms named {ARM!r} (need exactly 1)")
    v = hits[0]
    if not isinstance(v, str) or not vkey(v):
        raise Void(f"the {ARM} arm's oasgen is {v!r}, not a plain X.Y.Z string")
    return v


def verdict(gh, smoke_text):
    """-> ('agree'|'mismatch', tag, installer_version, arm_version), or raises Void."""
    tag, pinned = read_installer(gh)
    arm = read_arm(smoke_text)
    return ("agree" if pinned == arm else "mismatch"), tag, pinned, arm


def to_outcome(kind):
    """verdict kind -> the reporter's outcome vocabulary. Total on purpose."""
    return {"agree": "pass", "mismatch": "fail", "void": "void"}[kind]


# ---------------------------------------------------------------- filing ----

def drift_body(tag, pinned, arm, run_url):
    return (
        f"The installer's newest tag **{tag}** pins `oasgen-provider` **{pinned}** "
        f"(`{PINS_PATH}`, read at that tag), but `.github/workflows/smoke.yaml`'s "
        f"`{ARM}` arm still asserts this chart against **{arm}**.\n\n"
        f"- run: {run_url}\n\n"
        f"That arm exists to test the version the platform ships; it is now testing "
        f"one nobody runs.\n\n"
        f"**To fix:** set the `{ARM}` arm's `oasgen:` to `\"{pinned}\"` in "
        f"`.github/workflows/smoke.yaml` and update the comment citing the installer tag "
        f"(`{tag}`). Leave `matrix.include` a literal list. Before bumping, read the new "
        f"version's release notes; the arm moving can change which CRD fingerprint it "
        f"produces.\n\n"
        f"Keyed on a standing title: later runs comment here, agreement closes it, and a "
        f"later drift reopens it rather than opening a second issue.")


def void_body(reason, run_url):
    return (
        f"The installer-pin drift check could not read one of its inputs, so **no "
        f"comparison was made**.\n\n- reason: `{reason}`\n- run: {run_url}\n\n"
        f"This is NOT 'the pin agrees' and NOT 'the pin moved'. Never closed "
        f"automatically; recovery is commented here.")


def report(kind, tag, pinned, arm, reason, run_url, dry, rep=None, gh=gh_run):
    rep = rep or _load_reporter()
    outcome = to_outcome(kind)

    def act(action, title, number, body, note):
        if action in ("open", "void-open"):
            rc, out, err = gh(rep.create_attempts(title=title, body=body)[0][1:])
            if rc != 0 and "label" in (err or "").lower():
                rc, out, err = gh(rep.create_attempts(title=title, body=body)[1][1:])
            if rc != 0:
                print(f"  could not create: {err.strip()[:160]}", file=sys.stderr)
                return 3
            print(f"  opened: {out.strip()}")
        elif action in ("comment", "void-comment", "void-recovered"):
            rc, _, err = gh(["issue", "comment", str(number), "--repo", rep.REPO, "--body", note])
        elif action in ("reopen", "void-reopen"):
            rc, _, err = gh(["issue", "reopen", str(number), "--repo", rep.REPO, "--comment", note])
        elif action == "close":
            rc, _, err = gh(["issue", "close", str(number), "--repo", rep.REPO, "--comment", note])
        else:
            print(f"  {action}: nothing to do")
            return 0
        if action not in ("open", "void-open"):
            if rc != 0:
                print(f"  could not {action}: {err.strip()[:160]}", file=sys.stderr)
                return 3
            print(f"  {action} #{number}")
        return 0

    worst = 0

    def find(title):
        # reuse the reporter's search command and parser, through our gh
        rc, out, err = gh(rep.search_cmd(title)[1:])
        if rc != 0:
            return None, None, err.strip()[:200]
        try:
            items = json.loads(out or "[]")
        except Exception as exc:                               # noqa: BLE001
            return None, None, f"unparseable: {exc}"
        exact = [i for i in items if i.get("title", "").strip() == title]
        for i in exact:
            if (i.get("state") or "").upper() == "OPEN":
                return "open", i.get("number"), None
        if exact:
            return "closed", exact[0].get("number"), None
        return "none", None, None

    if outcome != "void":                      # a void NEVER touches the drift issue
        st, num, err = find(DRIFT_TITLE)
        action = rep.decide(outcome=outcome, state=st)
        print(f"  drift issue: state={st} number={num} -> {action}")
        if action == "abstain":
            print(f"  ABSTAINING: the issue search failed ({err})")
            worst = 3
        elif dry:
            print(f"  DRY RUN -- would {action}")
        else:
            note = {"comment": f"Still drifted: installer {tag} pins {pinned}, smoke platform arm {arm}. {run_url}",
                    "reopen": f"Drifted again: installer {tag} pins {pinned}, smoke platform arm {arm}. {run_url}",
                    "close": f"Agreement: installer {tag} and the platform arm both at {pinned}. {run_url}"}.get(action, "")
            worst = max(worst, act(action, DRIFT_TITLE, num, drift_body(tag, pinned, arm, run_url), note))

    st, num, err = find(VOID_TITLE)
    zaction = rep.decide_void(outcome=outcome, state=st)
    print(f"  void issue: state={st} number={num} -> {zaction}")
    if zaction == "abstain":
        print(f"  ABSTAINING on the void issue ({err})")
        worst = max(worst, 3)
    elif dry:
        print(f"  DRY RUN -- would {zaction}")
    else:
        znote = {"void-comment": f"Still unreadable ({reason}) as of {run_url}",
                 "void-reopen": f"Unreadable again ({reason}) as of {run_url}",
                 "void-recovered": f"Check working again as of {run_url}. Not closed automatically."}.get(zaction, "")
        worst = max(worst, act(zaction, VOID_TITLE, num, void_body(reason, run_url), znote))
    return worst


# ------------------------------------------------------------- self-test ----

def _pins_yaml(provider="0.98.0", crds="0.98.0", n=30, extra=""):
    lines = ["# huge comment\ncomponents:\n  group:\n"]
    for i in range(n):
        lines.append(f"    - {{name: c{i}, chart: chart{i}, version: 1.0.{i}}}\n")
    lines.append(f"    - {{name: oasgen-provider, chart: oasgen-provider, version: {provider}}}\n")
    lines.append(f"    - {{name: oasgen-provider-crd, chart: oasgen-provider-crds, version: {crds}}}\n")
    return "".join(lines) + extra


def _smoke_yaml(arm="0.98.0", literal=True):
    inc = (f"        include:\n          - arm: floor\n            oasgen: \"0.54.1\"\n"
           f"          - arm: platform\n            oasgen: \"{arm}\"\n") if literal else \
          "        include: ${{ fromJSON(needs.x.outputs.m) }}\n"
    return ("jobs:\n  smoke:\n    strategy:\n      matrix:\n" + inc)


def _fake_gh(tags='[{"name":"0.3.9"},{"name":"0.3.10"},{"name":"junk"}]',
             pins=None, tags_rc=0, pins_rc=0, log=None, tags_fail_first=0,
             pins_fail_first=0, counts=None):
    pins = _pins_yaml() if pins is None else pins
    counts = counts if counts is not None else {}

    def gh(args):
        if log is not None:
            log.append(list(args))
        joined = " ".join(args)
        if "/tags" in joined:
            counts["tags"] = counts.get("tags", 0) + 1
            if counts["tags"] <= tags_fail_first:
                return 1, "", "502 transient"
            return tags_rc, tags, "boom" if tags_rc else ""
        if "/contents/" in joined:
            counts["pins"] = counts.get("pins", 0) + 1
            if counts["pins"] <= pins_fail_first:
                return 1, "", "502 transient"
            return pins_rc, pins, "boom" if pins_rc else ""
        return 1, "", "unexpected call " + joined
    return gh


def self_test():
    global sleep
    sleep = lambda _s: None                                    # no real waiting
    checks = []

    def t(name, want, got):
        checks.append((name, want, got, want == got))

    def v(gh, smoke):
        try:
            return verdict(gh, smoke)[0]
        except Void:
            return "void"

    smoke_ok = _smoke_yaml()
    t("AGREE: installer pin == platform arm", "agree", v(_fake_gh(), smoke_ok))
    t("MISMATCH: installer moved on", "mismatch",
      v(_fake_gh(pins=_pins_yaml("0.99.0", "0.99.0")), smoke_ok))
    t("MISMATCH: installer is BEHIND us", "mismatch",
      v(_fake_gh(pins=_pins_yaml("0.97.0", "0.97.0")), smoke_ok))
    t("0.98.10 vs 0.98.9 is a mismatch (no lexical compare)", "mismatch",
      v(_fake_gh(pins=_pins_yaml("0.98.10", "0.98.10")), _smoke_yaml("0.98.9")))

    log = []
    verdict(_fake_gh(log=log), smoke_ok)
    refs = [a for call in log for a in call if "/contents/" in a]
    t("the pins file is read AT the newest tag, numeric order (0.3.10 not 0.3.9)", True,
      len(refs) == 1 and refs[0].endswith("?ref=0.3.10"))

    # EVERY VOID CAUSE, separately. Each must be 'void', never agree/mismatch.
    void_cases = {
        "VOID: tag list fetch fails": (_fake_gh(tags_rc=1), smoke_ok),
        "VOID: tag list is not JSON": (_fake_gh(tags="<html>"), smoke_ok),
        "VOID: tag list has no plain tag": (_fake_gh(tags='[{"name":"latest"}]'), smoke_ok),
        "VOID: tag list is empty": (_fake_gh(tags="[]"), smoke_ok),
        "VOID: pins fetch fails": (_fake_gh(pins_rc=1), smoke_ok),
        "VOID: pins file empty": (_fake_gh(pins="  \n"), smoke_ok),
        "VOID: pins YAML unparseable": (_fake_gh(pins="a: [unclosed\n  - : :"), smoke_ok),
        "VOID: file moved (a different YAML shape, no records)": (_fake_gh(pins="foo: bar\n"), smoke_ok),
        "VOID: truncated file (few records, oasgen present)": (_fake_gh(pins=_pins_yaml(n=3)), smoke_ok),
        "VOID: oasgen-provider record absent": (
            _fake_gh(pins=_pins_yaml().replace("chart: oasgen-provider,", "chart: other,")), smoke_ok),
        "VOID: crds record absent": (
            _fake_gh(pins=_pins_yaml().replace("chart: oasgen-provider-crds", "chart: other-crds")), smoke_ok),
        "VOID: provider record duplicated": (
            _fake_gh(pins=_pins_yaml(extra="    - {name: dup, chart: oasgen-provider, version: 0.1.0}\n")), smoke_ok),
        "VOID: provider and crds disagree": (_fake_gh(pins=_pins_yaml("0.98.0", "0.97.0")), smoke_ok),
        "VOID: pinned version not plain": (_fake_gh(pins=_pins_yaml("v0.98.0", "v0.98.0")), smoke_ok),
        "VOID: smoke.yaml is not YAML": (_fake_gh(), "a: [unclosed"),
        "VOID: smoke.yaml empty": (_fake_gh(), ""),
        "VOID: smoke matrix not a literal list": (_fake_gh(), _smoke_yaml(literal=False)),
        "VOID: no platform arm": (_fake_gh(), smoke_ok.replace("arm: platform", "arm: other")),
        "VOID: two platform arms": (_fake_gh(), smoke_ok.replace("arm: floor", "arm: platform")),
        "VOID: arm version not plain": (_fake_gh(), _smoke_yaml("latest")),
    }
    for name, (gh, sm) in void_cases.items():
        t(name, "void", v(gh, sm))

    # RETRY. The first two arms are what prove the retry is REACHABLE; the rest
    # prove it is bounded and does not retry deterministic failures.
    c = {}
    t("tag list failing twice then succeeding reaches AGREE, not VOID", "agree",
      v(_fake_gh(tags_fail_first=2, counts=c), smoke_ok))
    t("  ...and it really took 3 tag fetches", 3, c.get("tags"))
    c = {}
    t("pins fetch failing twice then succeeding reaches MISMATCH, not VOID", "mismatch",
      v(_fake_gh(pins=_pins_yaml("0.99.0", "0.99.0"), pins_fail_first=2, counts=c), smoke_ok))
    t("  ...and it really took 3 pins fetches", 3, c.get("pins"))
    c = {}
    t("tag list failing ALL attempts still voids", "void",
      v(_fake_gh(tags_rc=1, counts=c), smoke_ok))
    t("  ...after exactly 3 attempts, no more", 3, c.get("tags"))
    c = {}
    t("pins fetch failing ALL attempts still voids", "void",
      v(_fake_gh(pins_rc=1, counts=c), smoke_ok))
    t("  ...after exactly 3 attempts, no more", 3, c.get("pins"))
    c = {}
    t("a persistent failure on the 3rd attempt boundary (fails 3 times) voids", "void",
      v(_fake_gh(pins_fail_first=3, counts=c), smoke_ok))
    c = {}
    v(_fake_gh(pins="a: [unclosed\n  - : :", counts=c), smoke_ok)
    t("a YAML parse failure is NOT retried (1 pins fetch)", 1, c.get("pins"))
    c = {}
    v(_fake_gh(tags="<html>", counts=c), smoke_ok)
    t("an unparseable tag list is NOT retried (1 tag fetch)", 1, c.get("tags"))
    c = {}
    v(_fake_gh(pins=_pins_yaml("0.98.0", "0.97.0"), counts=c), smoke_ok)
    t("a provider/crds disagreement is NOT retried (1 pins fetch)", 1, c.get("pins"))

    # The three outcomes must stay distinguishable all the way to the reporter,
    # and a void must NEVER map to something that files a drift issue.
    rep = _load_reporter()
    t("agree -> pass", "pass", to_outcome("agree"))
    t("mismatch -> fail", "fail", to_outcome("mismatch"))
    t("void -> void", "void", to_outcome("void"))
    t("a void touches no drift issue in any state", True,
      all(rep.decide(outcome=to_outcome("void"), state=s) == "noop" for s in ("none", "open", "closed")))
    t("a mismatch with no issue opens exactly one", "open", rep.decide(outcome="fail", state="none"))
    t("a mismatch with an open issue comments (no duplicate)", "comment", rep.decide(outcome="fail", state="open"))
    t("agreement with no issue files NOTHING", "noop", rep.decide(outcome="pass", state="none"))
    t("a failed issue search abstains rather than duplicating", "abstain",
      rep.decide(outcome="fail", state=None))

    # report(): drive the real filing path with a recording gh.
    def drive(kind, search_out="[]"):
        calls = []

        def gh(args):
            calls.append(list(args))
            if args[:2] == ["issue", "list"]:
                return 0, search_out, ""
            return 0, "https://example/issues/1", ""
        report(kind, "0.3.733", "0.99.0", "0.98.0", "why", "RUN", False, rep=rep, gh=gh)
        return [c for c in calls if c[:2] != ["issue", "list"]]

    w = drive("mismatch")
    t("report(mismatch) writes exactly one create, titled with the drift key", True,
      len(w) == 1 and w[0][:2] == ["issue", "create"] and DRIFT_TITLE in w[0])
    body = w[0][w[0].index("--body") + 1] if w and "--body" in w[0] else ""
    t("the drift issue names both versions and the tag", True,
      all(s in body for s in ("0.99.0", "0.98.0", "0.3.733")))
    w = drive("void")
    t("report(void) opens ONLY the void issue, never the drift one", True,
      len(w) == 1 and VOID_TITLE in w[0] and DRIFT_TITLE not in w[0])
    w = drive("agree")
    t("report(agree) with nothing open writes nothing at all", [], w)

    # The real smoke.yaml must still be readable by the reader.
    here = os.path.dirname(os.path.abspath(__file__))
    real = os.path.join(here, "..", SMOKE_PATH)
    try:
        arm = read_arm(open(real).read())
        ok = bool(vkey(arm))
    except Exception:                                          # noqa: BLE001
        ok = False
    t("the REAL smoke.yaml's platform arm is readable", True, ok)

    width = max(len(c[0]) for c in checks)
    failed = 0
    for name, want, got, good in checks:
        print("  {:<{w}}  {}".format(name, "PASS" if good else f"FAIL want={want!r} got={got!r}", w=width))
        failed += 0 if good else 1
    print(f"\n  {len(checks) - failed} passed, {failed} failed")
    if failed:
        print("\nFAIL: the drift checker's verdicts are not trustworthy", file=sys.stderr)
        return 1
    print("  OK: agreement, mismatch and every void cause are distinct")
    return 0


def main(argv):
    if len(argv) > 1 and argv[1] == "--self-test":
        return self_test()
    dry = "--dry-run" in argv[1:]
    args = [a for a in argv[1:] if a != "--dry-run"]
    run_url = args[0] if args else "(no run url)"
    smoke = os.environ.get("SMOKE_FILE", SMOKE_PATH)
    try:
        smoke_text = open(smoke).read()
    except OSError as exc:
        smoke_text = None
        kind, reason = "void", f"cannot read {smoke}: {exc}"
    if smoke_text is not None:
        try:
            kind, tag, pinned, arm = verdict(gh_run, smoke_text)
            reason = ""
        except Void as exc:
            kind, reason = "void", str(exc)
    if kind == "void":
        tag = pinned = arm = ""
        print(f"VOID: {reason}")
        print("VOID: NOT 'the pin agrees' and NOT 'the pin moved' -- no comparison was made.")
    elif kind == "agree":
        print(f"AGREE: installer {tag} pins oasgen-provider {pinned}; smoke platform arm is {arm}.")
    else:
        print(f"MISMATCH: installer {tag} pins oasgen-provider {pinned}; smoke platform arm is {arm}.")
        print(f"MISMATCH: set the platform arm's oasgen to \"{pinned}\" in {SMOKE_PATH}.")
    rc = report(kind, tag, pinned, arm, reason, run_url, dry)
    if kind == "void":
        return 3
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv))
