#!/usr/bin/env python3
"""Assert the oasgen-provider charts helm actually installed are the version asked for.

THE GAP: smoke.yaml's job name ("smoke (platform / oasgen 1.5.1)") is derived from
the requested version, so it is a LABEL, not a measurement. If an install resolved
a different chart, the run stayed green under the requested label and
docs/configuration.md recorded a field count against the wrong version. The
reassuring output and the broken-instrument output were the same string.

This reads the installed chart back out of `helm list -o json` (the mechanism
observed-generation-arm.yaml's "Prove which oasgen-provider is installed" uses)
and compares it EXACTLY to `<release>-<requested>`. Exact, not startswith: 1.5.1
must not be satisfied by 1.5.10.

usage:
  assert-installed-oasgen.py --requested VER --helm-list FILE
  assert-installed-oasgen.py --self-test
exit: 0 proven, 1 mismatch or release missing, 2 unreadable input / usage.
"""
import json
import os
import subprocess
import sys
import tempfile

RELEASES = ("oasgen-provider-crds", "oasgen-provider")


def check(requested, releases, compare=None):
    """Return (problems, proof). `releases` is parsed `helm list -o json`."""
    compare = compare or (lambda got, want: got == want)
    problems = []
    for rel in RELEASES:
        hits = [r.get("chart") for r in releases if r.get("name") == rel]
        want = "%s-%s" % (rel, requested)
        if len(hits) != 1:
            problems.append("%s: expected exactly one release, found %d" % (rel, len(hits)))
        elif not compare(hits[0], want):
            problems.append("%s: requested chart %r, INSTALLED chart %r" % (rel, want, hits[0]))
        else:
            print("INSTALLED: release=%s chart=%s" % (rel, hits[0]))
    proof = None if problems else "OASGEN-VERSION-PROVEN: oasgen-provider-%s" % requested
    return problems, proof


def run(requested, path):
    try:
        with open(path) as f:
            releases = json.load(f)
        if not isinstance(releases, list):
            raise ValueError("not a list")
    except Exception as e:  # noqa: BLE001 -- unreadable input is not a pass
        print("::error::cannot read helm list output %s: %s" % (path, e))
        return 2
    if not requested:
        print("::error::no requested version given; nothing to prove against")
        return 2
    problems, proof = check(requested, releases)
    if problems:
        for p in problems:
            print("::error::%s" % p)
        return 1
    print(proof)
    return 0


def _doc(crds, prov):
    return [{"name": "oasgen-provider-crds", "chart": "oasgen-provider-crds-" + crds},
            {"name": "oasgen-provider", "chart": "oasgen-provider-" + prov},
            {"name": "unrelated", "chart": "x-9.9.9"}]


def _self_test():
    ok = True
    me = os.path.abspath(__file__)
    d = tempfile.mkdtemp()

    def cli(requested, doc):
        p = os.path.join(d, "l.json")
        with open(p, "w") as f:
            json.dump(doc, f)
        r = subprocess.run([sys.executable, me, "--requested", requested, "--helm-list", p],
                           capture_output=True, text=True)
        return r.returncode, r.stdout

    def expect(name, got, want):
        nonlocal ok
        good = got == want
        ok = ok and good
        print("  %s %s (got %s, want %s)" % ("ok  " if good else "FAIL", name, got, want))

    rc, out = cli("1.5.1", _doc("1.5.1", "1.5.1"))
    expect("matched pair exits 0", rc, 0)
    expect("matched pair prints proof line", "OASGEN-VERSION-PROVEN: oasgen-provider-1.5.1" in out, True)
    rc, out = cli("1.5.1", _doc("1.5.1", "1.5.0"))
    expect("mismatched provider exits non-zero", rc, 1)
    expect("mismatch prints requested and installed",
           "'oasgen-provider-1.5.1'" in out and "'oasgen-provider-1.5.0'" in out, True)
    expect("mismatch prints NO proof line", "PROVEN" in out, False)
    rc, _ = cli("1.5.1", _doc("1.4.0", "1.5.1"))
    expect("mismatched crds chart exits non-zero", rc, 1)
    rc, _ = cli("1.5.1", _doc("1.5.10", "1.5.10"))
    expect("1.5.10 does not satisfy 1.5.1 (no prefix match)", rc, 1)
    rc, _ = cli("1.5.1", [{"name": "oasgen-provider", "chart": "oasgen-provider-1.5.1"}])
    expect("missing release exits non-zero", rc, 1)
    # The instrument must be able to fail: with the comparison replaced by a no-op
    # the same mismatched pair is (wrongly) accepted. That shows the mismatched
    # arms above are exercising the comparison and not failing for another reason.
    problems, _ = check("1.5.1", _doc("1.5.1", "1.5.0"), compare=lambda g, w: True)
    expect("a no-op comparison would pass the mismatch (arms can discriminate)", problems, [])
    problems, _ = check("1.5.1", _doc("1.5.1", "1.5.0"))
    expect("the real comparison rejects it", len(problems), 1)
    return ok


def main(argv):
    if "--self-test" in argv:
        ok = _self_test()
        print("self-test: %s" % ("all arms discriminate" if ok else "FAILED"))
        return 0 if ok else 1
    a = dict(zip(argv[::2], argv[1::2]))
    if "--requested" not in a or "--helm-list" not in a:
        print(__doc__)
        return 2
    return run(a["--requested"], a["--helm-list"])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
