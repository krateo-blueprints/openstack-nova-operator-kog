#!/usr/bin/env python3
"""Assert a release's CompositionDefinition asset is stamped and coherent.

Usage:  assert-release-cd.py <path-to-compositiondefinition.yaml> <version>
        assert-release-cd.py --self-test      # offline, no registry, no cluster, no credential

Checks four things, each of which has a concrete failure behind it:

1. `spec.chart.version` is the released version, not the `CHART_VERSION`
   placeholder. The retired release-tag.yaml's own comment recorded that a
   hand-maintained CompositionDefinition once registered 0.1.0 -- a version that
   was never published -- and that core-provider accepts a stale registration
   SILENTLY.
   A placeholder would be worse still: it is not valid semver, so whatever read
   it would fail somewhere unrelated.

2. `spec.chart.url` is an `oci://` url. This asset is the one a user applies, so
   it must point at the registry rather than at a tgz left over from a CI run.

3. The url's chart NAME matches this repo's chart. A CD that reconciles against
   somebody else's chart would still reach Available.

4. apiVersion/kind are what core-provider expects. If those drift, the apply
   fails with `no matches for kind`, which is also what a missing CRD says, so
   the reader debugs the wrong layer.

Exits 0 only if all four hold; prints what it checked either way, because a
guard that passes silently teaches nobody what it covers.

--self-test RUNS THIS ON EVERY PULL REQUEST (validate.yaml), because the only
other execution is released.yaml, after a release, against the asset already
published -- the one moment a wrong assertion cannot be undone quietly. It runs the
real command line against one PASSING fixture and one FAILING fixture per check.
The passing fixture is the repo's own chart/compositiondefinition.yaml, stamped the
way release.yaml's assets job stamps it, so it tracks the real file; it is what
proves the script can DISTINGUISH, not merely refuse. Each failing fixture must be
refused for ITS OWN reason and no other, so a script that rejects everything cannot
pass. (Checks 1 and 2's placeholder half are ALSO guaranteed before upload by
release.yaml's assets job, which refuses a surviving placeholder; those fixtures are
belt-and-braces against a guarantee made there. Checks 3 and 4, and "the stamped
version IS the release's", are asserted nowhere else.)
"""
import os
import subprocess
import sys
import tempfile

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def assess(doc, version):
    """(problems, api, kind, url, got_version) for a parsed CompositionDefinition."""
    problems = []

    api = doc.get("apiVersion")
    kind = doc.get("kind")
    if api != "core.krateo.io/v1alpha1":
        problems.append(f"apiVersion is {api!r}, expected core.krateo.io/v1alpha1")
    if kind != "CompositionDefinition":
        problems.append(f"kind is {kind!r}, expected CompositionDefinition")

    chart = (doc.get("spec") or {}).get("chart") or {}
    got_version = chart.get("version")
    url = chart.get("url") or ""

    if got_version == "CHART_VERSION":
        problems.append("spec.chart.version is still the CHART_VERSION "
                        "placeholder -- the release did not stamp this asset")
    elif got_version != version:
        problems.append(f"spec.chart.version is {got_version!r} but the release "
                        f"is {version!r}; core-provider accepts a stale "
                        f"registration silently, so this would reconcile against "
                        f"the wrong chart")

    if not url.startswith("oci://"):
        problems.append(f"spec.chart.url is {url!r}; the asset a user applies "
                        f"must point at the registry, not at a tgz or a local "
                        f"path left over from CI")
    elif not url.rstrip("/").endswith("/openstack-nova-operator-kog"):
        problems.append(f"spec.chart.url is {url!r}, which does not name this "
                        f"repo's chart -- a CD pointing at another chart would "
                        f"still reach Available")
    return problems, api, kind, url, got_version


def main():
    if len(sys.argv) == 2 and sys.argv[1] == "--self-test":
        return self_test()
    if len(sys.argv) != 3:
        print(__doc__, file=sys.stderr)
        return 64
    path, version = sys.argv[1], sys.argv[2]

    with open(path, encoding="utf-8") as fh:
        doc = yaml.safe_load(fh)
    if not isinstance(doc, dict):
        print(f"{path}: not a YAML mapping", file=sys.stderr)
        return 1

    problems, api, kind, url, got_version = assess(doc, version)

    print(f"  asset:        {path}")
    print(f"  apiVersion:   {api}")
    print(f"  kind:         {kind}")
    print(f"  chart.url:    {url}")
    print(f"  chart.version: {got_version}  (release: {version})")
    if problems:
        print("\n".join(f"  PROBLEM: {p}" for p in problems), file=sys.stderr)
        return 1
    print("  OK: stamped, oci, names this chart, and the GVK is as expected")
    return 0


def self_test():
    version = "0.1.99"
    with open(os.path.join(ROOT, "chart", "compositiondefinition.yaml"), encoding="utf-8") as fh:
        source = fh.read()
    with open(os.path.join(ROOT, "chart", "Chart.yaml"), encoding="utf-8") as fh:
        chart_name = next(l.split(":", 1)[1].strip() for l in fh if l.startswith("name:"))
    stamped = source.replace("CHART_VERSION", version).replace("SOURCE_REF", version)
    results = []

    def ok(name, cond, detail=""):
        results.append(cond)
        print(f"  {'ok  ' if cond else 'FAIL'} {name}" + ("" if cond else f"   <- {detail}"))

    def run(text, ver=version):
        with tempfile.TemporaryDirectory() as tmp:
            f = os.path.join(tmp, "cd.yaml")
            with open(f, "w", encoding="utf-8") as fh:
                fh.write(text)
            r = subprocess.run([sys.executable, os.path.abspath(__file__), f, ver],
                               capture_output=True, text=True)
        return r.returncode, r.stderr

    def refused_only_for(name, text, needle, ver=version):
        rc, err = run(text, ver)
        probs = [l for l in err.splitlines() if l.strip().startswith("PROBLEM:")]
        ok(name, rc == 1 and len(probs) == 1 and needle in probs[0],
           f"rc={rc}, problems={probs}")

    # Sanity: the source really carries what the fixtures mutate, or a mutation is a no-op.
    ok("the repo's CD has the placeholder, the chart's url and the GVK the fixtures mutate",
       "version: CHART_VERSION" in source and f"/{chart_name}" in source
       and "kind: CompositionDefinition" in source and "apiVersion: core.krateo.io/v1alpha1" in source)

    # The stamped fixture itself must be clean, or the passing fixture would prove nothing about stamping.
    ok("the stamped fixture carries no placeholder of either kind",
       not ("CHART_VERSION" in stamped or "SOURCE_REF" in stamped))

    # THE PASSING FIXTURE: it is what shows the script can distinguish.
    rc, err = run(stamped)
    ok("PASS: a correctly stamped CompositionDefinition is accepted", rc == 0, f"rc={rc} {err.strip()}")
    rc, err = run(stamped.replace(f"/{chart_name}\n", f"/{chart_name}/\n"))
    ok("PASS: a trailing slash on the url is still accepted", rc == 0, f"rc={rc} {err.strip()}")
    ok("the url the script requires names the chart in chart/Chart.yaml (a chart rename must reach this file)",
       chart_name == "openstack-nova-operator-kog", f"Chart.yaml name is {chart_name!r}")

    # FOUR FAILING FIXTURES, one per check; each is refused for its own reason ONLY.
    refused_only_for("FAIL 1: the placeholder survived (belt-and-braces with release.yaml's assets job)",
                     source.replace("SOURCE_REF", version), "CHART_VERSION placeholder")
    refused_only_for("FAIL 1: a stale version (the release is 0.1.99, the asset says 0.1.12)",
                     stamped.replace(f"version: {version}", "version: 0.1.12"), "0.1.12")
    refused_only_for("FAIL 2: a non-oci url (a tgz path left over from CI; belt-and-braces)",
                     stamped.replace("oci://ghcr.io/krateo-blueprints/charts/" + chart_name,
                                     "/tmp/pkg/" + chart_name + ".tgz"), "not at a tgz")
    refused_only_for("FAIL 2: an https url",
                     stamped.replace("oci://", "https://"), "must point at the registry")
    refused_only_for("FAIL 3: another chart's name behind a valid oci url",
                     stamped.replace("/" + chart_name + "\n", "/some-other-chart\n"), "does not name this")
    refused_only_for("FAIL 3: a chart whose name merely CONTAINS ours (a substring match would accept it)",
                     stamped.replace("/" + chart_name + "\n", "/" + chart_name + "-two\n"), "does not name this")
    refused_only_for("FAIL 4: the wrong apiVersion",
                     stamped.replace("core.krateo.io/v1alpha1", "core.krateo.io/v1"), "apiVersion is")
    refused_only_for("FAIL 4: the wrong kind",
                     stamped.replace("kind: CompositionDefinition", "kind: Deployment"), "kind is")

    # Everything wrong at once reports every problem, so one fixture cannot hide another.
    rc, err = run("apiVersion: v1\nkind: Pod\nspec:\n  chart:\n    url: /x.tgz\n    version: CHART_VERSION\n")
    ok("a document wrong in every way reports all of its problems",
       rc == 1 and err.count("PROBLEM:") == 4, f"rc={rc}, count={err.count('PROBLEM:')}")
    rc, err = run("- a\n- list\n")
    ok("a YAML list is refused, not crashed on", rc == 1 and "not a YAML mapping" in err, f"rc={rc} {err.strip()}")
    r = subprocess.run([sys.executable, os.path.abspath(__file__)], capture_output=True, text=True)
    ok("no arguments is a usage error 64", r.returncode == 64, f"rc={r.returncode}")

    print(f"\n  {sum(results)}/{len(results)} assertions passed")
    if all(results):
        print("  --- all arms pass ---")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
