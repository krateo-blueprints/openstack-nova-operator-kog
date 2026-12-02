#!/usr/bin/env python3
"""A pre-release never reaches the Marketplace index, and a release is never a pre-release version.

    hack/validate-prerelease-channel.py [repo-root]

Adapted from krateo-blueprints/openstack-cinder-provider-kog hack/validate-prerelease-channel.py, itself adapted from
krateo-blueprints/rook-ceph-blueprint at 2f4ce94.

prerelease.yaml publishes a commit's chart to GHCR at X.Y.Z-main.g<sha7>, with the stamped CompositionDefinition and
example as a run artifact, so a live test (krateo-openstack-blueprint #308 run B) installs a commit through its
CompositionDefinition before any tag. That is safe only while these hold, and each is a one-line edit away from
breaking, so each is checked on every pull request:

  1. THE PRE-RELEASE CANNOT WRITE THE INDEX, A RELEASE OR A TAG. prerelease.yaml: triggered by workflow_dispatch only,
     with a required `ref` input; permissions exactly `contents: read` and `packages: write`, with no job-level
     override; EXACTLY ONE reusable-workflow call, to the shared release-oci pinned by a 40-hex commit, passing exactly
     ref, chart_version, index_channel `none`, oci_repo, chart_root and a dry_run that is the literal true or false
     (never auto, never empty), and no secret; no secret but GITHUB_TOKEN anywhere; only the checkout (keeping no
     credential) and upload-artifact actions; no chart-push, helm push or login (release-oci is the one push path); no
     step that writes the index, pushes git, tags or creates a release. No workflow calls krateo-blueprints/charts
     publish-chart.yaml directly, and none but release.yaml and prerelease.yaml calls the shared release-oci.
  2. IT PUBLISHES A PRE-RELEASE, STAMPED AND AGREEING. The derive job resolves the ref ONCE (`git rev-parse` occurs
     exactly once in the file), derives its version from that SHA with hack/release-version.sh, checks the
     pre-release shape, requires the version's g<sha7> to be that SHA, and asks validate.yaml (and lint.yaml unless on
     main) for a successful run; the call passes that SHA as `ref`; the stage job refuses to proceed unless
     release-oci's `resolved_sha` output equals it, checks the pushed commit out BY SHA, stamps CHART_VERSION and
     SOURCE_REF in the CompositionDefinition and asserts none survived, fills the <APIVERSION> placeholder of
     examples/nova-composition with the served apiVersion, checks that the CompositionDefinition serves exactly that,
     writes PRERELEASE.txt (DRY RUN form on a dry run, PRE-RELEASE form otherwise) and uploads an artifact named
     dryrun-<v> or prerelease-<v>. Each of those scripts is RUN here, not read.
  3. THE SHAPES ARE RIGHT. hack/release-version.sh `check` accepts and refuses a table of versions per channel; `derive`
     runs in a throwaway git repository: a commit on main gets -main.g<sha7>, one off it -dev.g<sha7>; the base is
     the newest tag's patch plus one; a base not newer than the newest tag is refused; no tag and no base is refused; a
     missing origin/main is refused, never taken for "dev". (The release side, refusing a pre-release version for its
     shape, is the shared release-preflight, measured by hack/validate-shared-preflight.py, not here.)
  4. THE CHECKS FIRE. The table runs against copies of release-version.sh with each pattern loosened, and the
     workflow checks against mutated copies of prerelease.yaml; a mutation not caught fails the gate.

(The SHA pinning of every `uses:` is the shared pinned-uses check, over every workflow.)

Fails when PyYAML or git is missing, and when a file it needs is missing.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile

try:
    import yaml
except ImportError:
    print("FAILED MEASUREMENT: PyYAML unavailable, so nothing was read")
    sys.exit(2)

ROOT = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else ".")
WF = os.path.join(ROOT, ".github", "workflows")
PRE = os.path.join(WF, "prerelease.yaml")
RV = os.path.join(ROOT, "hack", "release-version.sh")
PUBLISHER = "krateo-blueprints/charts/.github/workflows/publish-chart.yaml"
ALLOWED_ACTIONS = ("actions/checkout@", "actions/upload-artifact@")
RELEASE_OCI = "krateo-platformops/.github/.github/workflows/release-oci.yaml"
# The ONE reusable-workflow call this channel may make: the shared release-oci, pinned by a full commit.
RELEASE_OCI_CALL = re.compile(r"^krateo-platformops/\.github/\.github/workflows/release-oci\.yaml@[0-9a-f]{40}$")
# What it is called with, exactly. ref is the one resolved SHA; dry_run is the literal true/false, never auto or empty.
EXPECT_WITH = {
    "ref": "${{ needs.derive.outputs.sha40 }}",
    "chart_version": "${{ needs.derive.outputs.version }}",
    "index_channel": "none",
    "oci_repo": "oci://ghcr.io/krateo-blueprints/charts",
    "chart_root": "chart",
    "dry_run": "${{ inputs.dry_run && 'true' || 'false' }}",
}
# Outside the one call: nothing that writes the index, git or a release, and no second push path (chart-push, helm push).
FORBIDDEN = ("publish-chart", "krateo-blueprints.github.io/charts", "gh-pages", "gh release", "git tag", "git push",
             "CHARTS_PUBLISH_TOKEN", "/releases/", "releases/download", "workflows/release-oci.yaml", "index_channel",
             "charts_publish_token", "/git/refs", "chart-push", "CHART_PUSH", "helm push", "helm registry login")


def measurement_failed(msg):
    print("FAILED MEASUREMENT: " + msg)
    sys.exit(2)


for need in (PRE, RV, os.path.join(ROOT, "chart", "compositiondefinition.yaml")):
    if not os.path.isfile(need):
        measurement_failed("%s is missing" % os.path.relpath(need, ROOT))
if shutil.which("git") is None:
    measurement_failed("git not on PATH, so derive cannot be run")

failures = []


def strings(node):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for k, v in node.items():
            yield from strings(k)
            yield from strings(v)
    elif isinstance(node, list):
        for v in node:
            yield from strings(v)


def gate_problems(script):
    """Run the gate step's own shell against a stub `gh` and report every case it answers wrongly.

    The stub answers the count of successful runs per workflow from the environment, so the shell logic (which workflows
    are required for which version) is what is measured, not jq or the API. Cases: a PR head (-dev) whose lint run
    FAILED (no success) must be refused; a PR head with both succeeding must pass; a main commit (-main) with NO lint
    run at all must still pass, which is what proves the exemption is real; a main commit without validate must be
    refused; a PR head without validate must be refused.
    """
    cases = [
        ("a PR head whose lint run failed", "0.1.13-dev.gabc1234", 1, 0, False),
        ("a PR head with validate and lint passing", "0.1.13-dev.gabc1234", 1, 1, True),
        ("a main commit with no lint run at all", "0.1.13-main.gabc1234", 1, 0, True),
        ("a main commit with no validate run", "0.1.13-main.gabc1234", 0, 1, False),
        ("a PR head with no validate run", "0.1.13-dev.gabc1234", 0, 1, False),
    ]
    out = []
    with tempfile.TemporaryDirectory() as tmp:
        stub = os.path.join(tmp, "gh")
        open(stub, "w").write('#!/bin/bash\ncase "$2" in\n  *workflows/validate.yaml/*) echo "$STUB_VALIDATE" ;;\n'
                              '  *workflows/lint.yaml/*) echo "$STUB_LINT" ;;\n  *) echo "stub gh: unexpected $*" >&2; exit 9 ;;\nesac\n')
        os.chmod(stub, 0o755)
        for label, version, v, l, want_ok in cases:
            env = dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"], VERSION=version, SHA="abc", 
                       GITHUB_REPOSITORY="o/r", STUB_VALIDATE=str(v), STUB_LINT=str(l))
            r = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
            if (r.returncode == 0) != want_ok:
                out.append("the gate %s %s (rc %d)" % ("accepts" if r.returncode == 0 else "refuses", label, r.returncode))
            # The log must say which branch the gate took, or a -main run and a -dev run read the same.
            said = ("required: validate.yaml (lint exempt: main commit)" if "-main." in version
                    else "required: validate.yaml lint.yaml (lint required: not a main commit)")
            if want_ok and said not in r.stdout:
                out.append("the gate does not print %r for %s" % (said, label))
    return out


def stage_problems(script):
    """Run the staging step against the real example and CompositionDefinition, once as a dry run and once not.

    Line 1 of PRERELEASE.txt is what a consumer (openstack-as-a-service's preart()) matches EXACTLY. A dry run must not
    produce the PRE-RELEASE form there, nor an installable chart line, or a version that was never pushed passes the
    consumer's check; and a real run must produce exactly the PRE-RELEASE form.
    """
    out = []
    version = "0.1.13-main.gabc1234"
    served = "composition.krateo.io/v0-1-13-main-gabc1234"
    real_first = "PRE-RELEASE %s. NOT A RELEASE, NOT IN THE MARKETPLACE." % version
    for dry in ("true", "false"):
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copytree(os.path.join(ROOT, "examples"), os.path.join(tmp, "examples"))
            os.makedirs(os.path.join(tmp, "chart"))
            os.makedirs(os.path.join(tmp, "dist"))
            shutil.copy(os.path.join(ROOT, "chart", "Chart.yaml"), os.path.join(tmp, "chart"))
            cd = open(os.path.join(ROOT, "chart", "compositiondefinition.yaml")).read()
            cd = cd.replace("CHART_VERSION", version).replace("SOURCE_REF", version)
            name = re.search(r"^name:\s*(\S+)", open(os.path.join(ROOT, "chart", "Chart.yaml")).read(), re.M).group(1)
            open(os.path.join(tmp, "dist", "compositiondefinition-%s.yaml" % name), "w").write(cd)
            env = dict(os.environ, VERSION=version, SERVED=served, SHA="abc", DRY_RUN=dry, OCI_REPO="oci://x/charts",
                       GITHUB_SERVER_URL="https://github.com", GITHUB_REPOSITORY="o/r", GITHUB_RUN_ID="1")
            r = subprocess.run(["bash", "-c", script], cwd=tmp, env=env, capture_output=True, text=True)
            if r.returncode != 0:
                out.append("the staging step fails with dry_run=%s (rc %d: %s)" % (dry, r.returncode, (r.stdout + r.stderr)[-160:]))
                continue
            lines = open(os.path.join(tmp, "dist", "PRERELEASE.txt")).read().splitlines()
            if dry == "true":
                if lines[0] == real_first or not lines[0].startswith("DRY RUN %s." % version):
                    out.append("a dry run's PRERELEASE.txt line 1 is %r, which a consumer would accept as a pre-release" % lines[0])
                if any("--version" in l or l.startswith("chart: oci://") for l in lines):
                    out.append("a dry run's PRERELEASE.txt carries an installable chart line")
            else:
                if lines[0] != real_first:
                    out.append("a real run's PRERELEASE.txt line 1 is %r, want %r" % (lines[0], real_first))
                if not any(l == "chart: oci://x/charts/%s --version %s" % (name, version) for l in lines):
                    out.append("a real run's PRERELEASE.txt has no chart: oci://… --version line")
    return out


def precondition_problems(script):
    """Run the ref-precondition step's shell in an empty directory and in one holding the script."""
    out = []
    with tempfile.TemporaryDirectory() as empty, tempfile.TemporaryDirectory() as full:
        os.makedirs(os.path.join(full, "hack"))
        open(os.path.join(full, "hack", "release-version.sh"), "w").write("#!/bin/bash\n")
        r = subprocess.run(["bash", "-c", script], cwd=empty, capture_output=True, text=True)
        if r.returncode != 1 or "predates the pre-release channel" not in r.stdout + r.stderr:
            out.append("the ref precondition does not refuse a ref without hack/release-version.sh with its message "
                       "(rc %d, not the 127 of the bare failure)" % r.returncode)
        r = subprocess.run(["bash", "-c", script], cwd=full, capture_output=True, text=True)
        if r.returncode != 0:
            out.append("the ref precondition refuses a ref that has hack/release-version.sh (rc %d)" % r.returncode)
    return out


def sha_assert_problems(script):
    """Run the stage job's resolved_sha comparison: equal passes; different, empty, or BOTH empty refuse.

    Both-empty is the case an `-z` guard exists for: two empty strings compare equal, and an unset output and an unset
    SHA must not read as agreement.
    """
    out = []
    sha = "a" * 40
    for label, have, resolved, want_ok in (("equal", sha, sha, True), ("different", sha, "b" * 40, False),
                                           ("empty", sha, "", False), ("both empty", "", "", False)):
        env = dict(os.environ, SHA=have, RESOLVED_SHA=resolved, VERSION="0.1.13-dev.gaaaaaaa")
        r = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
        if (r.returncode == 0) != want_ok:
            out.append("the resolved_sha assertion %s a %s resolved_sha (rc %d)" % (
                "accepts" if r.returncode == 0 else "refuses", label, r.returncode))
    return out


def stamp_problems(script):
    """Run the CompositionDefinition stamp against this tree's real chart: no placeholder may survive in the artifact."""
    out = []
    with tempfile.TemporaryDirectory() as tmp:
        os.makedirs(os.path.join(tmp, "chart"))
        os.makedirs(os.path.join(tmp, "hack"))
        shutil.copy(os.path.join(ROOT, "chart", "Chart.yaml"), os.path.join(tmp, "chart"))
        shutil.copy(os.path.join(ROOT, "chart", "compositiondefinition.yaml"), os.path.join(tmp, "chart"))
        shutil.copy(RV, os.path.join(tmp, "hack", "release-version.sh"))
        version = "0.1.13-dev.gabc1234"
        r = subprocess.run(["bash", "-c", script], cwd=tmp, env=dict(os.environ, VERSION=version),
                           capture_output=True, text=True)
        name = re.search(r"^name:\s*(\S+)", open(os.path.join(ROOT, "chart", "Chart.yaml")).read(), re.M).group(1)
        dst = os.path.join(tmp, "dist", "compositiondefinition-%s.yaml" % name)
        if r.returncode != 0:
            return ["the CompositionDefinition stamp fails on this tree's real chart (rc %d: %s)" % (r.returncode, (r.stdout + r.stderr)[-160:])]
        body = open(dst).read() if os.path.isfile(dst) else ""
        if not body:
            out.append("the stamp does not write dist/compositiondefinition-<chart name>.yaml")
        if "CHART_VERSION" in body or "SOURCE_REF" in body:
            out.append("a version placeholder survives in the staged CompositionDefinition")
        if "    version: %s" % version not in body.splitlines():
            out.append("the staged CompositionDefinition does not install %s" % version)
        if "CHART_VERSION" not in open(os.path.join(tmp, "chart", "compositiondefinition.yaml")).read():
            out.append("the stamp edited the source chart/compositiondefinition.yaml in place")
        # CONTROL, in the same environment: with a sed that leaves the placeholders in place, the survivor assertions
        # must REFUSE. Otherwise "no placeholder survived" is a sentence the script cannot fail.
        shim = os.path.join(tmp, "shim")
        os.makedirs(shim)
        real_sed = shutil.which("sed")
        open(os.path.join(shim, "sed"), "w").write(
            '#!/bin/bash\ncase "$*" in *s/CHART_VERSION/*) cat "${@: -1}" ;; *) exec %s "$@" ;; esac\n' % real_sed)
        os.chmod(os.path.join(shim, "sed"), 0o755)
        r2 = subprocess.run(["bash", "-c", script], cwd=tmp,
                            env=dict(os.environ, VERSION=version, PATH=shim + os.pathsep + os.environ["PATH"]),
                            capture_output=True, text=True)
        if r2.returncode == 0:
            out.append("the stamp accepts a CompositionDefinition whose placeholders were NOT replaced")
    return out


def workflow_problems(text):
    """Every reason prerelease.yaml (as text) breaks parts 1 and 2. Empty: it holds."""
    out = []
    try:
        wf = yaml.safe_load(text)
    except yaml.YAMLError as e:
        return ["does not parse: %s" % e]
    on = wf.get("on", wf.get(True))
    if not isinstance(on, dict) or set(on) != {"workflow_dispatch"}:
        out.append("triggers %s; only workflow_dispatch is allowed" % (sorted(on) if isinstance(on, dict) else on))
    else:
        ref = ((on.get("workflow_dispatch") or {}).get("inputs") or {}).get("ref") or {}
        if not ref.get("required"):
            out.append("has no required `ref` input")
    if wf.get("permissions") != {"contents": "read", "packages": "write"}:
        out.append("permissions %s, want exactly contents: read and packages: write" % wf.get("permissions"))
    jobs = wf.get("jobs") or {}
    if not jobs:
        out.append("has no job")
    for name, job in jobs.items():
        if "permissions" in job:
            out.append("job %s overrides permissions" % name)
    # ONE reusable-workflow call, and it is the shared release-oci, pinned by commit, with exactly these inputs. This is
    # the original "calls no reusable workflow" property NARROWED, not dropped: a second call, a different workflow, an
    # unpinned one, an indexed channel or an extra input each still fails.
    calls = {n: j for n, j in jobs.items() if "uses" in j}
    if len(calls) != 1:
        out.append("makes %d reusable-workflow calls (%s); exactly one, to release-oci, is allowed" % (len(calls), sorted(calls)))
    for n, j in calls.items():
        if not RELEASE_OCI_CALL.match(str(j["uses"])):
            out.append("job %s calls %s; only release-oci.yaml pinned by a 40-hex commit is allowed" % (n, j["uses"]))
        w = j.get("with") or {}
        if set(w) != set(EXPECT_WITH):
            out.append("job %s passes inputs %s, want exactly %s" % (n, sorted(w), sorted(EXPECT_WITH)))
        for k, want in EXPECT_WITH.items():
            if k in w and str(w[k]).replace(" ", "") != want.replace(" ", ""):
                out.append("job %s passes %s: %r, want %r%s" % (n, k, w[k], want,
                           " (index_channel must be none: the index is never reached)" if k == "index_channel" else
                           " (dry_run must be exactly the literal true or false, never auto or empty)" if k == "dry_run" else ""))
        for extra in ("secrets", "permissions", "if", "steps"):
            if extra in j:
                out.append("job %s sets %s; the call takes no secret, widens nothing and is not conditional" % (n, extra))
        if "derive" not in ((j.get("needs") if isinstance(j.get("needs"), list) else [j.get("needs")])):
            out.append("job %s does not need derive, so it could push before the gate and the derivation" % n)
    rest = {n: j for n, j in jobs.items() if n not in calls}
    for s in strings({"on": on, "jobs": rest}):
        for m in re.finditer(r"secrets\.([A-Za-z0-9_]+)", s):
            if m.group(1) != "GITHUB_TOKEN":
                out.append("references secrets.%s; only GITHUB_TOKEN is allowed" % m.group(1))
        for f in FORBIDDEN:
            if f in s:
                out.append("contains %r, which writes the index, git or a release, or is a second push path" % f)
    for s in strings({n: j for n, j in calls.items()}):
        for m in re.finditer(r"secrets\.([A-Za-z0-9_]+)", s):
            out.append("the release-oci call references secrets.%s; it is passed none" % m.group(1))
    steps = [st for job in rest.values() for st in job.get("steps") or []]
    for st in steps:
        u = str(st.get("uses") or "")
        if u.startswith("actions/checkout@") and (st.get("with") or {}).get("persist-credentials") is not False:
            out.append("checks out with persist-credentials not false, leaving a token in .git for a later step")
        if u and not u.startswith(ALLOWED_ACTIONS):
            out.append("uses %s; only checkout and upload-artifact are allowed" % u)
        if "if" in st and "dry_run" in str(st["if"]):
            out.append("a step is skipped by dry_run; release-oci alone decides whether anything is pushed")
    runs = [str(st.get("run") or "") for st in steps]
    # --- the derive job --------------------------------------------------------------------------------------------
    derive_job = rest.get("derive") or {}
    dsteps = derive_job.get("steps") or []
    druns = [str(s.get("run") or "") for s in dsteps]
    derive = [i for i, r in enumerate(runs) if "hack/release-version.sh derive" in r]
    if not derive:
        out.append("never derives its version with hack/release-version.sh derive")
    for i in derive:
        r = runs[i]
        if "check prerelease" not in r or r.index("check prerelease") < r.index("release-version.sh derive"):
            out.append("the derive step does not check the pre-release shape of what it derived")
        if 'derive "$sha"' not in r:
            out.append("the derive step derives from something other than the one resolved $sha")
        if '*".g${sha:0:7}")' not in r:
            out.append("the derive step does not require the version's g<sha7> to be the resolved commit")
        if 'echo "sha40=${sha}"' not in r or 'echo "version=${version}"' not in r:
            out.append("the derive step does not output sha40 and version")
        if str((steps[i].get("env") or {}).get("DRY_RUN")).replace(" ", "") != "${{inputs.dry_run}}" \
                or 'artifact="dryrun-${version}"' not in r or 'artifact="prerelease-${version}"' not in r \
                or 'echo "artifact=${artifact}"' not in r:
            out.append("the derive step does not carry inputs.dry_run into the artifact name (dryrun-<v> vs prerelease-<v>)")
    resolutions = sum(r.count("git rev-parse") for r in runs)
    if resolutions != 1:
        out.append("resolves a ref %d times (git rev-parse); it must be exactly once, so the label and the bytes cannot differ" % resolutions)
    pre = [i for i, r in enumerate(runs) if "predates the pre-release channel" in r]
    if not pre:
        out.append("never refuses a ref without the channel scripts with a message (it would die with exit 127)")
    else:
        if derive and min(pre) > min(derive):
            out.append("requires the channel scripts after it has already run them")
        for i in pre:
            out.extend(precondition_problems(runs[i]))
    gate = [i for i, r in enumerate(runs) if "need=(validate.yaml)" in r and "workflows/${wf}/runs" in r
            and 'conclusion == "success"' in r and '-eq 0' in r]
    if not gate:
        out.append("never requires a successful validate.yaml run on the commit")
    for i in gate:
        out.extend(gate_problems(runs[i]))
        if i >= len([s for s in dsteps]) and derive_job:
            out.append("the gate is not in the derive job, which the publish job needs")
    # --- the stage job ----------------------------------------------------------------------------------------------
    stage_job = rest.get("stage") or {}
    need = stage_job.get("needs")
    if not isinstance(need, list) or set(need) != {"derive", "publish"}:
        out.append("the stage job must need exactly derive and publish, so it runs after the push and reads both")
    senv = stage_job.get("env") or {}
    for k, want in (("RESOLVED_SHA", "${{needs.publish.outputs.resolved_sha}}"), ("SHA", "${{needs.derive.outputs.sha40}}"),
                    ("VERSION", "${{needs.derive.outputs.version}}"), ("ARTIFACT", "${{needs.derive.outputs.artifact}}"),
                    ("DRY_RUN", "${{inputs.dry_run}}")):
        if str(senv.get(k)).replace(" ", "") != want:
            out.append("the stage job's %s is %r, want %s" % (k, senv.get(k), want))
    ssteps = stage_job.get("steps") or []
    sres = [i for i, s in enumerate(ssteps) if '"${RESOLVED_SHA}" != "${SHA}"' in str(s.get("run") or "")]
    if not sres:
        out.append("never asserts that release-oci's resolved_sha equals the commit the version was derived from")
    else:
        for i in sres:
            out.extend(sha_assert_problems(str(ssteps[i]["run"])))
        first_use = [i for i, s in enumerate(ssteps) if "dist/" in str(s.get("run") or "") or "upload-artifact" in str(s.get("uses") or "")]
        if first_use and min(first_use) < min(sres):
            out.append("stages or attaches something before asserting resolved_sha")
    sck = [s for s in ssteps if str(s.get("uses") or "").startswith("actions/checkout@")]
    if not sck or any(str((s.get("with") or {}).get("ref")).replace(" ", "") != "${{needs.derive.outputs.sha40}}" for s in sck):
        out.append("the stage job does not check out the pushed commit by its SHA (needs.derive.outputs.sha40)")
    dck = [s for s in dsteps if str(s.get("uses") or "").startswith("actions/checkout@")]
    if not dck or any(str((s.get("with") or {}).get("ref")).replace(" ", "") != "${{github.event.inputs.ref}}" for s in dck):
        out.append("the derive job does not check out the requested ref")
    # --- stamping ----------------------------------------------------------------------------------------------------
    stamps = [i for i, r in enumerate(runs) if 's/CHART_VERSION/${VERSION}/g; s/SOURCE_REF/${VERSION}/g"' in r]
    if not stamps:
        out.append("never stamps CHART_VERSION and SOURCE_REF in the CompositionDefinition")
    for i in stamps:
        r = runs[i]
        if "chart/compositiondefinition.yaml >" not in r or '"dist/compositiondefinition-${name}.yaml"' not in r:
            out.append("the stamp does not write dist/compositiondefinition-${name}.yaml from chart/compositiondefinition.yaml")
        if 'grep -q CHART_VERSION "dist/compositiondefinition-${name}.yaml"' not in r \
                or 'grep -q SOURCE_REF "dist/compositiondefinition-${name}.yaml"' not in r:
            out.append("the stamp does not assert that no placeholder survived")
        out.extend(stamp_problems(r))
    # --- the example, agreement, the consumer file ---------------------------------------------------------------------
    restamp = [i for i, r in enumerate(runs) if "examples/nova-composition/*.yaml" in r and re.search(
        r'sed -E "s\|\^apiVersion: composition\\\.krateo\\\.io/<APIVERSION>\[\[:space:\]\]\*\(#\.\*\)\?\\\$\|apiVersion: \$\{SERVED\}\|"', r)]
    survivor = [i for i, r in enumerate(runs) if "grep -Eq '^apiVersion:.*<APIVERSION>'" in r]
    agree = [i for i, r in enumerate(runs) if 'composition.krateo.io/v${cd_version//./-}" = "${SERVED}"' in r]
    if not restamp:
        out.append("never restamps examples/nova-composition to the served apiVersion ${SERVED}")
    if not survivor:
        out.append("never refuses an example that still carries the <APIVERSION> placeholder")
    if not agree:
        out.append("never checks that the stamped CompositionDefinition's version serves ${SERVED}")
    derived = [i for i, r in enumerate(runs) if "name=$(sed -n 's/^name:[[:space:]]*//p' chart/Chart.yaml" in r]
    for i, r in enumerate(runs):
        if re.search(r"^\s*name=[A-Za-z]", r, re.M):
            out.append("step %d hard-codes the chart name; it must be read from chart/Chart.yaml" % i)
        if "${name}" in r and (i not in derived or '[ -n "${name}" ]' not in r):
            out.append("step %d uses ${name} without deriving it from chart/Chart.yaml and asserting it is non-empty" % i)
    uploads = [i for i, st in enumerate(steps) if str(st.get("uses", "")).startswith("actions/upload-artifact@")]
    if not uploads:
        out.append("uploads no artifact, so the stamped CompositionDefinition and examples are nowhere")
    elif (restamp + agree + survivor + stamps) and max(restamp + agree + survivor + stamps) > min(uploads):
        out.append("uploads the artifact before the examples are restamped and checked")
    for i in uploads:
        if str((steps[i].get("with") or {}).get("name")).replace(" ", "") != "${{env.ARTIFACT}}":
            out.append("the artifact is not named by ${{ env.ARTIFACT }}, so a dry run's is not distinguishable by name")
    # The input: boolean, default true.
    inp = (((on.get("workflow_dispatch") or {}).get("inputs") or {}).get("dry_run") or {}) if isinstance(on, dict) else {}
    if inp.get("default") is not True or inp.get("type") != "boolean":
        out.append("dry_run input must be a boolean defaulting to true, got %s" % inp)
    stages = [i for i, r in enumerate(runs) if "dist/PRERELEASE.txt" in r]
    if not stages:
        out.append("never writes dist/PRERELEASE.txt")
    for i in stages:
        out.extend(stage_problems(runs[i]))
    return out


# --- 1 and 2 -------------------------------------------------------------------------------------------------------
pre_text = open(PRE).read()
for p in workflow_problems(pre_text):
    failures.append("1/2: prerelease.yaml " + p)
for fn in sorted(os.listdir(WF)):
    if not fn.endswith((".yaml", ".yml")):
        continue
    text = open(os.path.join(WF, fn)).read()
    if PUBLISHER in text:
        failures.append("1: %s calls %s; no workflow here may call it directly (the shared release-oci does, from release.yaml)" % (fn, PUBLISHER))
    # release.yaml (releases) and prerelease.yaml (pre-releases, index_channel none, checked in workflow_problems) are
    # the only callers of the shared release-oci.
    if fn not in ("release.yaml", "prerelease.yaml") and RELEASE_OCI in text:
        failures.append("1: %s calls %s; only release.yaml and prerelease.yaml may" % (fn, RELEASE_OCI))

# The chart name is READ, so renaming the chart must rename the artifact: run the workflow's own derivation line
# against a Chart.yaml whose name is not ours.
_line = next((l.strip() for l in pre_text.splitlines() if l.strip().startswith("name=$(sed -n 's/^name:")), None)
if _line is None:
    failures.append("2: no chart-name derivation line in prerelease.yaml to run")
else:
    with tempfile.TemporaryDirectory() as _tmp:
        os.makedirs(os.path.join(_tmp, "chart"))
        for _nm in ("renamed-chart-x", "another-one"):
            open(os.path.join(_tmp, "chart", "Chart.yaml"), "w").write("apiVersion: v2\nname: %s\nversion: 1\n" % _nm)
            _r = subprocess.run(["bash", "-c", _line + '\nprintf "%s" "$name"'], cwd=_tmp, capture_output=True, text=True)
            if _r.stdout != _nm:
                failures.append("2: the derived chart name is %r after Chart.yaml's name became %r" % (_r.stdout, _nm))

# --- 3 -------------------------------------------------------------------------------------------------------------
TABLE = [
    ("release", "0.1.0", True), ("release", "10.20.30", True),
    ("release", "0.1.0-main.gabc1234", False), ("release", "v0.1.0", False), ("release", "0.1", False),
    ("release", "01.1.0", False), ("release", "0.1.0 ", False),
    ("prerelease", "0.1.0-main.gabc1234", True), ("prerelease", "0.1.0-dev.g0123456", True),
    ("prerelease", "0.1.0", False), ("prerelease", "0.1.0-main.abc1234", False),
    ("prerelease", "0.1.0-main.gabc123", False), ("prerelease", "0.1.0-main.gabc12345", False),
    ("prerelease", "0.1.0-feature.gabc1234", False), ("prerelease", "0.1.0-main.gABC1234", False),
    ("prerelease", "v0.1.0-main.gabc1234", False), ("prerelease", "0.1.0-main.gabc1234x", False),
]


def table_misses(script):
    miss = []
    for channel, version, ok in TABLE:
        r = subprocess.run(["bash", script, "check", channel, version], capture_output=True, text=True)
        if (r.returncode == 0) != ok:
            miss.append("check %s %r %s" % (channel, version, "refused" if ok else "accepted"))
    return miss


for m in table_misses(RV):
    failures.append("3: hack/release-version.sh " + m)


def git(cwd, *a):
    return subprocess.run(["git", "-c", "user.name=gate", "-c", "user.email=gate@example.invalid", *a], cwd=cwd,
                          capture_output=True, text=True, check=True).stdout.strip()


def derive_cases():
    """[(label, rc, stdout, stderr)] of derive in a throwaway repository holding this tree's CompositionDefinition."""
    out = []
    with tempfile.TemporaryDirectory() as tmp:
        repo = os.path.join(tmp, "r")
        os.makedirs(os.path.join(repo, "hack"))
        os.makedirs(os.path.join(repo, "chart"))
        shutil.copy(RV, os.path.join(repo, "hack", "release-version.sh"))
        shutil.copy(os.path.join(ROOT, "chart", "compositiondefinition.yaml"), os.path.join(repo, "chart"))
        git(repo, "init", "-q", "-b", "main")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "one")
        main_sha = git(repo, "rev-parse", "HEAD")

        def run(*a):
            r = subprocess.run(["bash", "hack/release-version.sh", "derive", *a], cwd=repo, capture_output=True, text=True)
            return r.returncode, r.stdout.strip(), r.stderr.strip()

        # An explicit base, so the refusal is origin/main's and not "no tag to derive from".
        out.append(("no origin/main", *run(main_sha, "0.1.0")))
        git(repo, "update-ref", "refs/remotes/origin/main", main_sha)
        out.append(("no tag and no base", *run(main_sha)))
        git(repo, "tag", "0.1.9", main_sha)
        git(repo, "tag", "0.1.10", main_sha)
        out.append(("on main", *run(main_sha)))
        git(repo, "checkout", "-q", "-b", "topic")
        open(os.path.join(repo, "x"), "w").write("x")
        git(repo, "add", "x")
        git(repo, "commit", "-q", "-m", "two")
        out.append(("off main", *run(git(repo, "rev-parse", "HEAD"))))
        out.append(("explicit base", *run(main_sha, "0.2.0")))
        out.append(("base already tagged", *run(main_sha, "0.1.10")))
        out.append(("base older than a tag", *run(main_sha, "0.1.9")))
        return main_sha, out


main_sha, cases = derive_cases()
BASE = "0.1.11"  # 0.1.10 is the newest tag by version sort (0.1.9 sorts below it, which a string sort gets wrong)
want = {
    "no origin/main": (False, None),
    "no tag and no base": (False, None),
    "on main": (True, "%s-main.g%s" % (BASE, main_sha[:7])),
    "off main": (True, r"%s-dev\.g[0-9a-f]{7}" % re.escape(BASE)),
    "explicit base": (True, "0.2.0-main.g%s" % main_sha[:7]),
    "base already tagged": (False, None),
    "base older than a tag": (False, None),
}
for label, rc, outp, err in cases:
    ok, pattern = want[label]
    if ok and (rc != 0 or not re.fullmatch(pattern if label == "off main" else re.escape(pattern), outp)):
        failures.append("3: derive (%s) gives %r (rc %d, %s), want %s" % (label, outp, rc, err[-120:], pattern))
    if not ok and rc == 0:
        failures.append("3: derive (%s) succeeds with %r; it must refuse" % (label, outp))

# --- 4 -------------------------------------------------------------------------------------------------------------
LOOSEN = [
    ("PRERELEASE_RE end anchor", r'-(main|dev)\.g[0-9a-f]{7}\$"', r'-(main|dev)\.g[0-9a-f]{7}"'),
    ("any pre-release label", "(main|dev)", "[a-z]+"),
    ("any sha length", "g[0-9a-f]{7}", "g[0-9a-f]+"),
    ("RELEASE_RE end anchor", 'RELEASE_RE="^${CORE}\\$"', 'RELEASE_RE="^${CORE}"'),
    ("leading zeros", "(0|[1-9][0-9]*)", "[0-9]+"),
]
src = open(RV).read()
with tempfile.TemporaryDirectory() as tmp:
    for label, a, b in LOOSEN:
        if a not in src:
            failures.append("4: cannot loosen %s: %r is not in hack/release-version.sh" % (label, a))
            continue
        p = os.path.join(tmp, "rv.sh")
        open(p, "w").write(src.replace(a, b))
        if not table_misses(p):
            failures.append("4: the table does not notice hack/release-version.sh with %s loosened" % label)

PERMS = "permissions:\n  contents: read\n  packages: write\n"
CALL = "krateo-platformops/.github/.github/workflows/release-oci.yaml@97f3532705f387c8c7700e5838fb19db0a95ba93 # 3.7.0\n"
DRY = "      dry_run: ${{ inputs.dry_run && 'true' || 'false' }}\n"
PUBLISH_NEEDS = "  publish:\n    needs: derive\n"
STAGE_FIRST = "      - name: The commit release-oci packaged is the commit the version names\n"
MUTATE = [
    # --- permissions, triggers, structure ---
    ("contents: write", PERMS, "permissions:\n  contents: write\n  packages: write\n"),
    ("an extra permission", PERMS, PERMS + "  id-token: write\n"),
    ("a missing packages: write", PERMS, "permissions:\n  contents: read\n"),
    ("a push trigger", "on:\n  workflow_dispatch:\n", "on:\n  push:\n    branches:\n      - main\n  workflow_dispatch:\n"),
    ("a tag trigger", "on:\n  workflow_dispatch:\n", "on:\n  push:\n    tags:\n      - '*'\n  workflow_dispatch:\n"),
    ("a job-level permission", "  derive:\n    runs-on: ubuntu-latest\n",
     "  derive:\n    permissions:\n      contents: write\n    runs-on: ubuntu-latest\n"),
    ("an optional ref", "        required: true\n        default: main\n", "        required: false\n        default: main\n"),
    # --- the ONE reusable-workflow call, narrowed ---
    ("a second reusable-workflow call", "jobs:\n", "jobs:\n  again:\n    needs: derive\n    uses: " + CALL),
    ("a call to a different workflow", "uses: " + CALL,
     "uses: %s@5825f8963e30193120c0460f6c6f31b596bf1ed8 # 1.13.2\n" % PUBLISHER),
    ("the index workflow called directly", "jobs:\n",
     "jobs:\n  index:\n    needs: derive\n    uses: %s@5825f8963e30193120c0460f6c6f31b596bf1ed8 # 1.13.2\n" % PUBLISHER),
    ("release-oci unpinned", "release-oci.yaml@97f3532705f387c8c7700e5838fb19db0a95ba93 # 3.7.0",
     "release-oci.yaml@main"),
    ("release-oci pinned by a tag", "release-oci.yaml@97f3532705f387c8c7700e5838fb19db0a95ba93 # 3.7.0",
     "release-oci.yaml@3.7.0"),
    ("an indexed channel", "      index_channel: none\n", "      index_channel: blueprints\n"),
    ("a secret passed to the call", DRY, DRY + "    secrets:\n      charts_publish_token: ${{ secrets.CHARTS_PUBLISH_TOKEN }}\n"),
    ("secrets: inherit", DRY, DRY + "    secrets: inherit\n"),
    ("an extra input to the call", DRY, DRY + "      app_version: latest\n"),
    ("the call made conditional", PUBLISH_NEEDS, PUBLISH_NEEDS + "    if: ${{ always() }}\n"),
    ("a push before the gate (publish needs nothing)", PUBLISH_NEEDS, "  publish:\n"),
    ("the call's permissions widened", PUBLISH_NEEDS, PUBLISH_NEEDS + "    permissions:\n      contents: write\n"),
    ("no ref to release-oci", "      ref: ${{ needs.derive.outputs.sha40 }}\n", ""),
    ("a branch name as ref", "      ref: ${{ needs.derive.outputs.sha40 }}\n", "      ref: ${{ github.event.inputs.ref }}\n"),
    ("no explicit chart_version", "      chart_version: ${{ needs.derive.outputs.version }}\n", ""),
    ("the default oci_repo (the wrong org)", "      oci_repo: oci://ghcr.io/krateo-blueprints/charts\n", ""),
    ("no chart_root", "      chart_root: chart\n", ""),
    # --- dry_run is the literal true or false ---
    ("dry_run passed as auto", DRY, "      dry_run: auto\n"),
    ("dry_run passed as empty", DRY, "      dry_run: ''\n"),
    ("dry_run omitted", DRY, ""),
    ("dry_run inverted", DRY, "      dry_run: ${{ !inputs.dry_run && 'true' || 'false' }}\n"),
    ("dry_run passed as the bare boolean", DRY, "      dry_run: ${{ inputs.dry_run }}\n"),
    ("dry_run defaulting to false", "        type: boolean\n        default: true\n", "        type: boolean\n        default: false\n"),
    # --- nothing outside the call writes the index, git or a release ---
    ("the publish token", "          GH_TOKEN: ${{ github.token }}\n",
     "          GH_TOKEN: ${{ github.token }}\n          T: ${{ secrets.CHARTS_PUBLISH_TOKEN }}\n"),
    ("a git tag", '          echo "pre-release ${version} of ${sha} (dry_run=${DRY_RUN})"\n',
     '          echo "pre-release ${version} of ${sha} (dry_run=${DRY_RUN})"\n          git tag "${version}"\n'),
    ("a GitHub release", '          echo "pre-release ${version} of ${sha} (dry_run=${DRY_RUN})"\n',
     '          echo "pre-release ${version} of ${sha} (dry_run=${DRY_RUN})"\n          gh release create "${version}" --prerelease\n'),
    ("a tag through the API", '          echo "pre-release ${version} of ${sha} (dry_run=${DRY_RUN})"\n',
     '          echo "pre-release ${version} of ${sha} (dry_run=${DRY_RUN})"\n'
     '          gh api "repos/${GITHUB_REPOSITORY}/git/refs" -f ref="refs/tags/${version}" -f sha="${sha}"\n'),
    ("a gh-pages push", "      - name: Summary\n",
     "      - name: Index\n        run: git push origin HEAD:gh-pages\n      - name: Summary\n"),
    ("a second push path: the chart-push action", "      - name: Summary\n",
     "      - name: Push\n        uses: krateo-platformops/.github/.github/actions/chart-push@4c6aebb6b1ec685ab77d7511ab32277ba0c3baf6 # 1.0.2\n"
     "      - name: Summary\n"),
    ("a second push path: a bare helm push", "      - name: Summary\n",
     "      - name: Push\n        run: helm push pkg/x.tgz oci://ghcr.io/x\n      - name: Summary\n"),
    ("a persisted checkout credential (derive)", "          fetch-depth: 0\n          persist-credentials: false\n",
     "          fetch-depth: 0\n"),
    ("a persisted checkout credential (stage)", "          ref: ${{ needs.derive.outputs.sha40 }}\n          persist-credentials: false\n",
     "          ref: ${{ needs.derive.outputs.sha40 }}\n"),
    ("an action that is not on the list", "      - name: Summary\n",
     "      - name: Cache\n        uses: actions/cache@0057852bfaa89a56745cba8c7296529d2fc39830 # v4.3.0\n      - name: Summary\n"),
    # --- ONE resolution of the ref, and the bytes agree with the label ---
    ("a second resolution of the ref", '          echo "pre-release ${version} of ${sha} (dry_run=${DRY_RUN})"\n',
     '          echo "pre-release ${version} of ${sha} (dry_run=${DRY_RUN})"\n          echo "$(git rev-parse HEAD)"\n'),
    ("a version derived from a name, not the resolved sha", 'version=$(bash hack/release-version.sh derive "$sha" "$BASE")',
     'version=$(bash hack/release-version.sh derive "${{ github.event.inputs.ref }}" "$BASE")'),
    ("a literal version", 'version=$(bash hack/release-version.sh derive "$sha" "$BASE")', 'version="0.1.0"'),
    ("a label that need not match the commit", '            *".g${sha:0:7}") ;;\n', '            *) ;;\n'),
    ("no shape check after derive", '          bash hack/release-version.sh check prerelease "$version"\n', ""),
    ("the resolved_sha comparison removed", 'if [ -z "${RESOLVED_SHA}" ] || [ "${RESOLVED_SHA}" != "${SHA}" ]; then',
     'if false; then'),
    ("the resolved_sha comparison against the wrong thing", '"${RESOLVED_SHA}" != "${SHA}"', '"${RESOLVED_SHA}" != "${RESOLVED_SHA}"'),
    ("an empty resolved_sha accepted", 'if [ -z "${RESOLVED_SHA}" ] || [ "${RESOLVED_SHA}" != "${SHA}" ]; then',
     'if [ "${RESOLVED_SHA}" != "${SHA}" ]; then'),
    ("resolved_sha read from the wrong output", "      RESOLVED_SHA: ${{ needs.publish.outputs.resolved_sha }}\n",
     "      RESOLVED_SHA: ${{ needs.derive.outputs.sha40 }}\n"),
    ("stage not waiting for the push", "    needs: [derive, publish]\n", "    needs: [derive]\n"),
    ("stage checking out a name, not the pushed sha", "          ref: ${{ needs.derive.outputs.sha40 }}\n          persist-credentials: false\n",
     "          ref: ${{ github.event.inputs.ref }}\n          persist-credentials: false\n"),
    ("the derive job not checking out the requested ref", "          ref: ${{ github.event.inputs.ref }}\n          fetch-depth: 0\n",
     "          ref: main\n          fetch-depth: 0\n"),
    ("something attached before the assertion", STAGE_FIRST,
     "      - name: Early\n        run: mkdir -p dist && echo x > dist/PRERELEASE.txt\n" + STAGE_FIRST),
    # --- stamping ---
    ("no stamping", 'sed "s/CHART_VERSION/${VERSION}/g; s/SOURCE_REF/${VERSION}/g" chart/compositiondefinition.yaml > "dist/compositiondefinition-${name}.yaml"',
     'cp chart/compositiondefinition.yaml "dist/compositiondefinition-${name}.yaml"'),
    ("no SOURCE_REF stamping", 'sed "s/CHART_VERSION/${VERSION}/g; s/SOURCE_REF/${VERSION}/g" chart/compositiondefinition.yaml >',
     'sed "s/CHART_VERSION/${VERSION}/g" chart/compositiondefinition.yaml >'),
    ("no CHART_VERSION stamping", 'sed "s/CHART_VERSION/${VERSION}/g; s/SOURCE_REF/${VERSION}/g" chart/compositiondefinition.yaml >',
     'sed "s/SOURCE_REF/${VERSION}/g" chart/compositiondefinition.yaml >'),
    ("no CHART_VERSION survivor assertion", 'if grep -q CHART_VERSION "dist/compositiondefinition-${name}.yaml"; then',
     'if grep -q NEVERPRESENT "dist/compositiondefinition-${name}.yaml"; then'),
    ("no SOURCE_REF survivor assertion", 'if grep -q SOURCE_REF "dist/compositiondefinition-${name}.yaml"; then',
     'if grep -q NEVERPRESENT "dist/compositiondefinition-${name}.yaml"; then'),
    ("the source edited in place", 'sed "s/CHART_VERSION/${VERSION}/g; s/SOURCE_REF/${VERSION}/g" chart/compositiondefinition.yaml > "dist/compositiondefinition-${name}.yaml"',
     'sed -i.bak "s/CHART_VERSION/${VERSION}/g; s/SOURCE_REF/${VERSION}/g" chart/compositiondefinition.yaml; cp chart/compositiondefinition.yaml "dist/compositiondefinition-${name}.yaml"'),
    # --- chart name derived, never typed ---
    ("a hard-coded chart name", "          name=$(sed -n 's/^name:[[:space:]]*//p' chart/Chart.yaml | head -n1)\n          [ -n \"${name}\" ] || { echo \"::error::no name: in chart/Chart.yaml\"; exit 1; }\n          mkdir -p dist\n",
     "          name=openstack-nova-operator-kog\n          mkdir -p dist\n"),
    ("no non-empty assertion on the chart name", '[ -n "${name}" ] || { echo "::error::no name: in chart/Chart.yaml"; exit 1; }\n          mkdir',
     'mkdir'),
    # --- example, agreement, artifact ---
    ("no example restamp", 'sed -E "s|^apiVersion: composition\\.krateo\\.io/<APIVERSION>[[:space:]]*(#.*)?\\$|apiVersion: ${SERVED}|" "$f" > "dist/examples/$(basename "$f")"\n',
     'cp "$f" "dist/examples/$(basename "$f")"\n'),
    ("the stale comment kept in the staged example", "[[:space:]]*(#.*)?\\$|apiVersion: ${SERVED}|", "[[:space:]]*\\$|apiVersion: ${SERVED}|"),
    ("no example survivor assertion", "if grep -Eq '^apiVersion:.*<APIVERSION>'", "if grep -Eq '^apiVersion:.*<NEVERPRESENT>'"),
    ("no agreement check", '[ "composition.krateo.io/v${cd_version//./-}" = "${SERVED}" ]', "true"),
    ("no artifact", "        uses: actions/upload-artifact@", "        uses: actions/cache@"),
    ("an upload before the restamp", "      - name: Stamp the CompositionDefinition\n",
     "      - name: Early upload\n        uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2\n"
     "        with:\n          name: early\n          path: dist/\n"
     "      - name: Stamp the CompositionDefinition\n"),
    ("a dry run's artifact named like a pre-release", "          name: ${{ env.ARTIFACT }}\n", "          name: prerelease-${{ env.VERSION }}\n"),
    ("a dry run named like a pre-release at the source", 'artifact="dryrun-${version}"', 'artifact="prerelease-${version}"'),
    ("dry_run not carried into the derive step", "          DRY_RUN: ${{ inputs.dry_run }}\n        run: |\n          set -euo pipefail\n          # THE ONE",
     '          DRY_RUN: "false"\n        run: |\n          set -euo pipefail\n          # THE ONE'),
    ("dry_run not carried into the stage job", "      DRY_RUN: ${{ inputs.dry_run }}\n      OCI_REPO", '      DRY_RUN: "false"\n      OCI_REPO'),
    ("a step skipped by dry_run", "      - name: Summary\n", "      - name: Summary\n        if: ${{ !inputs.dry_run }}\n"),
    # --- the consumer's line 1 ---
    ("a dry run that leaves line 1 as the PRE-RELEASE form", 'first="DRY RUN ${VERSION}. NOT PUBLISHED, NOT A RELEASE, NOT IN THE MARKETPLACE."',
     'first="PRE-RELEASE ${VERSION}. NOT A RELEASE, NOT IN THE MARKETPLACE."'),
    ("a dry run with an installable chart line", 'chartline="chart: NOT PUSHED (dry run), nothing to install"',
     'chartline="chart: ${OCI_REPO}/${name} --version ${VERSION}"'),
    ("a dry run decided by the wrong variable", 'if [ "${DRY_RUN}" = "true" ]; then\n            first=', 'if [ "${DRY_RUN}" = "never" ]; then\n            first='),
    ("a real run labelled as a dry run", 'first="PRE-RELEASE ${VERSION}. NOT A RELEASE, NOT IN THE MARKETPLACE."\n            chartline="chart: ${OCI_REPO}',
     'first="DRY RUN ${VERSION}. NOT PUBLISHED, NOT A RELEASE, NOT IN THE MARKETPLACE."\n            chartline="chart: ${OCI_REPO}'),
    # --- the validate / lint gate ---
    ("no validate gate", 'if [ "${ok}" -eq 0 ]; then', 'if false; then'),
    ("lint exempt for every ref", "            *) need+=(lint.yaml) ;;\n", "            *) ;;\n"),
    ("lint required for main commits too", "            *-main.g*) ;;\n", "            *-main.g*) need+=(lint.yaml) ;;\n"),
    ("lint required only when a lint run exists", "            *) need+=(lint.yaml) ;;\n",
     "            *) ls=$(gh api \"repos/${GITHUB_REPOSITORY}/actions/workflows/lint.yaml/runs?head_sha=${SHA}\" --jq '.total_count'); [ \"$ls\" = 0 ] || need+=(lint.yaml) ;;\n"),
    ("a gate that does not say which branch it took", '            *-main.g*) echo "required: ${need[*]} (lint exempt: main commit)" ;;\n',
     "            *-main.g*) true ;;\n"),
    # --- the ref precondition ---
    ("no ref precondition", "          if [ ! -f hack/release-version.sh ]; then\n", "          if false; then\n"),
    ("a ref precondition that checks the wrong file", "if [ ! -f hack/release-version.sh ]; then", "if [ ! -f hack/release-version.sh.bak ]; then"),
    ("a ref precondition after derive", "      - name: Require the channel scripts in this ref\n",
     "      - name: Derive after\n        run: echo bash hack/release-version.sh derive\n      - name: Require the channel scripts in this ref\n"),
    ("the ref precondition deleted", "predates the pre-release channel", "has a problem"),
]
caught = 0
for label, a, b in MUTATE:
    if a not in pre_text:
        failures.append("4: cannot plant %s: its anchor is not in prerelease.yaml" % label)
        continue
    if not workflow_problems(pre_text.replace(a, b, 1)):
        failures.append("4: the workflow check does not notice prerelease.yaml with %s" % label)
    else:
        caught += 1

if failures:
    for f in failures:
        print("FAIL: " + f)
    sys.exit(1)
print("OK: prerelease.yaml can publish only a pre-release to GHCR (dispatch only, contents: read + packages: write, no "
      "reusable workflow call but one, to release-oci with index_channel none and a literal true/false dry_run, no "
      "secret, no persisted credential, the ref resolved once, resolved_sha asserted, stamped, examples agreeing "
      "with the CompositionDefinition, artifact); %d version(s) in "
      "the table; derive measured in %d cases (%s-main.g<sha7> on main); %d loosened pattern(s) and %d workflow "
      "mutation(s) all caught" % (len(TABLE), len(cases), BASE, len(LOOSEN), caught))
