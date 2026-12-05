#!/usr/bin/env python3
"""Validate retracted-versions.yaml, the shape installer's retraction gate reads.

Run by .github/workflows/lint.yaml, as two steps:
  check_retracted_versions.py --self-test   every rule must accept good input and reject bad
  check_retracted_versions.py               the real file at the repo root

Ported from krateo-agentiko/authn-agent's check, with its measured defects fixed
(use == retracted version, unvalidated versions elements, duplicates, a traceback
on a nested list in charts, a misleading message for an unquoted version, and one
message shared by two different faults) and one adaptation: the published chart
NAME is read from Chart.yaml's `name:`, not taken from the directory, because
this repo's chart lives in `chart/` and is published as openstack-nova-operator-kog.

NOT CHECKABLE BY CODE, and deliberately left to retracted-versions.yaml's header:
  - superseded versions do not belong in the list;
  - a reason must separate what was measured from what was inferred;
  - `use` must name a version that actually lacks the defect. `1.0.1` retracted with
    `use: 1.0.0` is syntactically perfect, yet if the behaviour it was retracted for is live
    in 1.1.0 through 1.8.4 the remedy points backward into a version the fleet already left.
    A retraction withdraws the version, not the change; only the author can check this.

Published charts are discovered the way release-oci does: every Chart.yaml that is
not a vendored subchart (parent dir named `charts` whose grandparent is itself a chart).
"""
import os
import sys
import tempfile

import yaml

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
ENTRY_KEYS = {"version", "versions", "charts", "use", "reason"}


def published_charts(root):
    """Names (from Chart.yaml `name:`) of every first-class chart under root."""
    out = set()
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x != ".git"]
        if "Chart.yaml" not in files:
            continue
        parent = os.path.dirname(d)
        if os.path.basename(parent) == "charts" and os.path.isfile(
            os.path.join(os.path.dirname(parent), "Chart.yaml")
        ):
            continue
        with open(os.path.join(d, "Chart.yaml")) as f:
            meta = yaml.safe_load(f)
        name = meta.get("name") if isinstance(meta, dict) else None
        if isinstance(name, str) and name:
            out.add(name)
    return out


def blank(v):
    return not isinstance(v, str) or not v.strip()


def validate(raw, published):
    """One message per violation."""
    try:
        doc = yaml.safe_load(raw)
    except yaml.YAMLError as e:
        return ["unparseable: %s" % e]
    if not isinstance(doc, dict) or "retracted" not in doc or doc["retracted"] is None:
        return ["the retracted key is absent or null; an empty list must be written as `retracted: []`"]
    if set(doc) != {"retracted"}:
        return ["unknown top-level keys: %s" % sorted(set(doc) - {"retracted"}, key=repr)]
    if not isinstance(doc["retracted"], list):
        return ["unparseable: retracted must be a list"]
    errs = []
    seen = {}  # (version, chart) -> index of the entry that first retracted it
    for i, e in enumerate(doc["retracted"]):
        p = "entry %d: " % i
        if not isinstance(e, dict):
            errs.append(p + "not a mapping")
            continue
        if set(e) - ENTRY_KEYS:
            errs.append(p + "unknown keys %s" % sorted(set(e) - ENTRY_KEYS, key=repr))

        charts = e.get("charts")
        valid_charts = []
        if not isinstance(charts, list) or not charts:
            errs.append(p + "names no chart")
        else:
            for c in charts:
                if not isinstance(c, str):
                    errs.append(p + "chart %r is not a string" % (c,))
                elif c not in published:
                    errs.append(p + "chart %r is not published by this repo" % (c,))
                else:
                    valid_charts.append(c)

        # The versions this entry retracts, collected only from well-formed values.
        mine = []
        if "version" in e and "versions" in e:
            errs.append(p + "both version and versions are present; give exactly one")
        elif "version" not in e and "versions" not in e:
            errs.append(p + "neither version nor versions is present; give exactly one")
        elif "version" in e:
            v = e["version"]
            if not isinstance(v, str):
                errs.append(
                    p + "version %r is not a string (YAML parsed it as %s; quote it)"
                    % (v, type(v).__name__)
                )
            elif not v.strip():
                errs.append(p + "version is empty")
            else:
                mine.append(v)
        else:
            vs = e["versions"]
            if not isinstance(vs, list):
                errs.append(p + "versions is not a list")
            elif not vs:
                errs.append(p + "versions is empty")
            else:
                for j, v in enumerate(vs):
                    if blank(v):
                        errs.append(p + "versions[%d] %r is not a non-empty string" % (j, v))
                    elif v in mine:
                        errs.append(p + "duplicate version %r within the entry" % (v,))
                    else:
                        mine.append(v)
        # Keyed on the PAIR: the same version retracted for two different charts, with
        # different remedies, is legitimate; the same pair twice is not.
        for v in mine:
            for c in valid_charts:
                if (v, c) in seen:
                    errs.append(
                        p + "version %r is already retracted for chart %r by entry %d"
                        % (v, c, seen[(v, c)])
                    )
                else:
                    seen[(v, c)] = i

        use = e.get("use")
        if use is None or (isinstance(use, str) and not use.strip()):
            errs.append(p + "no use")
        elif not isinstance(use, str):
            errs.append(
                p + "use %r is not a string (YAML parsed it as %s; quote it)"
                % (use, type(use).__name__)
            )
        elif use in mine:
            errs.append(p + "use %r is a version this entry retracts" % (use,))
        if blank(e.get("reason")):
            errs.append(p + "no reason")
    return errs


GOOD = """retracted:
  - version: 0.1.0
    charts: [openstack-nova-operator-kog]
    use: 0.1.1
    reason: measured
"""
CH = "openstack-nova-operator-kog"


def self_test():
    pub = {CH, "other-chart"}

    # ARM 1, FIRST AND ALONE. If the validator refuses a valid entry or the empty
    # list, every rejection below passes vacuously, so stop here and say so.
    with open(os.path.join(ROOT, "retracted-versions.yaml")) as f:
        real = f.read()
    valid = [
        ("empty list", "retracted: []\n"),
        ("valid single entry", GOOD),
        ("valid versions list", GOOD.replace("version: 0.1.0", "versions: [0.1.0, 0.1.2]")),
        ("same version for two charts, different remedies", GOOD + GOOD.split("\n", 1)[1]
         .replace(CH, "other-chart").replace("use: 0.1.1", "use: 0.1.2")),
    ]
    refused = [(n, validate(t, pub)) for n, t in valid if validate(t, pub)]
    for n, errs in refused:
        print("VOID: valid input refused (%s): %s" % (n, errs))
    if refused:
        print("every rejection case would pass vacuously; not running them")
        return 1
    for n, _ in valid:
        print("ok   (accepts) %s" % n)
    if validate(real, pub) != [] or yaml.safe_load(real) != {"retracted": []}:
        print("the real file is not a valid `retracted: []`; fix it or this test")
        return 1
    print("ok   (accepts) the real file, retracted: []")

    def sub(a, b):
        assert a in GOOD, a
        return GOOD.replace(a, b)

    cases = [
        ("key absent", "# nothing\n",
         ["the retracted key is absent or null; an empty list must be written as `retracted: []`"]),
        ("key null", "retracted:\n",
         ["the retracted key is absent or null; an empty list must be written as `retracted: []`"]),
        ("not a list", "retracted: {}\n", ["unparseable: retracted must be a list"]),
        ("unknown top-level key", "retracted: []\nextra: 1\n", ["unknown top-level keys: ['extra']"]),
        ("entry not a mapping", "retracted: [x]\n", ["entry 0: not a mapping"]),
        ("unknown key", GOOD + "    extra: x\n", ["entry 0: unknown keys ['extra']"]),
        # defect 6: arms 2 and 3 now differ
        ("version and versions", sub("    charts", "    versions: [0.1.2]\n    charts"),
         ["entry 0: both version and versions are present; give exactly one"]),
        ("neither", sub("  - version: 0.1.0\n    charts", "  - charts"),
         ["entry 0: neither version nor versions is present; give exactly one"]),
        ("empty versions", sub("version: 0.1.0", "versions: []"), ["entry 0: versions is empty"]),
        ("versions not a list", sub("version: 0.1.0", "versions: 0.1.0"), ["entry 0: versions is not a list"]),
        ("empty version", sub("version: 0.1.0", "version: ''"), ["entry 0: version is empty"]),
        # defect 5
        ("unquoted float version", sub("version: 0.1.0", "version: 0.1"),
         ["entry 0: version 0.1 is not a string (YAML parsed it as float; quote it)"]),
        # defect 2
        ("versions elements", sub("version: 0.1.0", "versions: [null, 5, '', [1]]"),
         ["entry 0: versions[0] None is not a non-empty string",
          "entry 0: versions[1] 5 is not a non-empty string",
          "entry 0: versions[2] '' is not a non-empty string",
          "entry 0: versions[3] [1] is not a non-empty string"]),
        # defect 1
        ("use equals version", sub("use: 0.1.1", "use: 0.1.0"),
         ["entry 0: use '0.1.0' is a version this entry retracts"]),
        ("use in versions list", sub("version: 0.1.0", "versions: [0.1.0, 0.1.1]"),
         ["entry 0: use '0.1.1' is a version this entry retracts"]),
        # defect 3
        ("duplicate within versions", sub("version: 0.1.0", "versions: [0.1.0, 0.1.0]"),
         ["entry 0: duplicate version '0.1.0' within the entry"]),
        ("duplicate across entries", GOOD + GOOD.split("\n", 1)[1],
         ["entry 1: version '0.1.0' is already retracted for chart '%s' by entry 0" % CH]),
        ("duplicate across entries, one shared chart",
         GOOD + GOOD.split("\n", 1)[1].replace("[" + CH + "]", "[other-chart, " + CH + "]"),
         ["entry 1: version '0.1.0' is already retracted for chart '%s' by entry 0" % CH]),
        ("mixed-type unknown keys in an entry", GOOD + "    1: x\n    b: y\n",
         ["entry 0: unknown keys ['b', 1]"]),
        ("mixed-type unknown top-level keys", "retracted: []\n1: x\nb: y\n",
         ["unknown top-level keys: ['b', 1]"]),
        # defect 4
        ("nested list in charts", sub("[" + CH + "]", "[[a]]"), ["entry 0: chart ['a'] is not a string"]),
        ("unknown chart", sub("[" + CH + "]", "[" + CH + ", frontend]"),
         ["entry 0: chart 'frontend' is not published by this repo"]),
        ("no charts", sub("[" + CH + "]", "[]"), ["entry 0: names no chart"]),
        ("missing use", sub("    use: 0.1.1\n", ""), ["entry 0: no use"]),
        ("non-string use", sub("use: 0.1.1", "use: 0.2"),
         ["entry 0: use 0.2 is not a string (YAML parsed it as float; quote it)"]),
        ("missing reason", sub("    reason: measured\n", ""), ["entry 0: no reason"]),
    ]
    bad = 0
    for name, text, want in cases:
        try:
            got = validate(text, pub)
        except Exception as ex:  # a traceback is a failure, never a pass
            got = ["RAISED %s: %s" % (type(ex).__name__, ex)]
        ok = got == want
        print("%s: %s" % ("ok" if ok else "FAIL", name))
        if not ok:
            print("   want %s\n   got  %s" % (want, got))
        bad += not ok

    # Discovery: name comes from Chart.yaml, dir name differs, vendored subchart excluded.
    with tempfile.TemporaryDirectory() as t:
        for path, name in (("chart", CH), ("chart/charts/dep", "vendored-dep"), ("other/x", "second")):
            os.makedirs(os.path.join(t, path))
            with open(os.path.join(t, path, "Chart.yaml"), "w") as f:
                f.write("name: %s\nversion: 1\n" % name)
        got = published_charts(t)
    ok = got == {CH, "second"}
    print("%s: discovery reads name, skips vendored (got %s)" % ("ok" if ok else "FAIL", sorted(got)))
    bad += not ok
    return bad


def main():
    if "--self-test" in sys.argv:
        return 1 if self_test() else 0
    pub = published_charts(ROOT)
    if not pub:
        print("no Chart.yaml found")
        return 1
    with open(os.path.join(ROOT, "retracted-versions.yaml")) as f:
        errs = validate(f.read(), pub)
    for m in errs:
        print("retracted-versions.yaml: " + m)
    print("published charts: %s" % sorted(pub))
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main())
