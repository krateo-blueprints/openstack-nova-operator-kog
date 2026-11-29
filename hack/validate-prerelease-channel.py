#!/usr/bin/env python3
"""A pre-release never reaches the Marketplace index, and a release is never a pre-release version.

    hack/validate-prerelease-channel.py [repo-root]

Adapted from krateo-blueprints/openstack-nova-provider-kog hack/validate-prerelease-channel.py, itself adapted from
krateo-blueprints/rook-ceph-blueprint at 2f4ce94.

prerelease.yaml publishes a commit's chart to GHCR at X.Y.Z-main.g<sha7>, with the stamped CompositionDefinition and
example as a run artifact, so a live test (krateo-openstack-blueprint #308 run B) installs a commit through its
CompositionDefinition before any tag. That is safe only while these hold, and each is a one-line edit away from
breaking, so each is checked on every pull request:

  1. THE PRE-RELEASE CANNOT WRITE THE INDEX, A RELEASE OR A TAG. prerelease.yaml: triggered by workflow_dispatch only,
     with a required `ref` input; permissions exactly `contents: read` and `packages: write`, with no job-level
     override; no reusable workflow called; no secret but GITHUB_TOKEN; only the checkout (keeping no credential),
     Helm and upload-artifact actions and the organisation's chart-push action pinned by commit
     (krateo-platformops/.github, charts PUBLISHING.md rule 14); no step that writes the index, pushes git, tags or
     creates a release. No workflow calls krateo-blueprints/charts publish-chart.yaml directly, and none but
     release.yaml calls the shared release-oci (which is what indexes).
  2. IT PUBLISHES A PRE-RELEASE, STAMPED AND AGREEING. It derives its version with hack/release-version.sh, checks the
     pre-release shape before the step that stamps and pushes, and inside that step before it runs
     `bash "${CHART_PUSH}"`, the push.sh of an earlier chart-push step; it stamps CHART_VERSION and SOURCE_REF in chart/Chart.yaml and
     chart/compositiondefinition.yaml and asserts no placeholder survived; it fills the <APIVERSION> placeholder of
     examples/nova-composition with the served apiVersion and checks that the CompositionDefinition's version serves
     exactly that; it asks validate.yaml for a successful run on the commit; it uploads the artifact.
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
ALLOWED_ACTIONS = ("actions/checkout@", "azure/setup-helm@", "actions/upload-artifact@")
RELEASE_OCI = "krateo-platformops/.github/.github/workflows/release-oci.yaml"
# The one chart push (charts PUBLISHING.md rule 14): allowed only pinned to a commit.
CHART_PUSH_ACTION = re.compile(r"^krateo-platformops/\.github/\.github/actions/chart-push@[0-9a-f]{40}$")
PUSH_CALL = 'bash "${CHART_PUSH}"'
FORBIDDEN = ("publish-chart", "krateo-blueprints.github.io/charts", "gh-pages", "gh release", "git tag", "git push",
             "CHARTS_PUBLISH_TOKEN", "/releases/", "releases/download", "release-oci", "index_channel",
             "charts_publish_token", "/git/refs")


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
        if "uses" in job:
            out.append("job %s calls a reusable workflow (%s)" % (name, job["uses"]))
    for s in strings(wf):
        for m in re.finditer(r"secrets\.([A-Za-z0-9_]+)", s):
            if m.group(1) != "GITHUB_TOKEN":
                out.append("references secrets.%s; only GITHUB_TOKEN is allowed" % m.group(1))
        for f in FORBIDDEN:
            if f in s:
                out.append("contains %r, which writes the index, git or a release" % f)
    steps = [st for job in jobs.values() for st in job.get("steps") or []]
    for st in steps:
        if str(st.get("uses") or "").startswith("actions/checkout@") and \
                (st.get("with") or {}).get("persist-credentials") is not False:
            out.append("checks out with persist-credentials not false, leaving a token in .git for a later step")
        u = st.get("uses")
        if u and not u.startswith(ALLOWED_ACTIONS) and not CHART_PUSH_ACTION.match(u):
            out.append("uses %s; only checkout, setup-helm, upload-artifact and chart-push pinned by commit are allowed" % u)
    locators = [i for i, st in enumerate(steps) if CHART_PUSH_ACTION.match(str(st.get("uses") or "")) and st.get("id")]
    runs = [str(st.get("run") or "") for st in steps]
    derive = [i for i, r in enumerate(runs) if "hack/release-version.sh derive" in r]
    checks = [i for i, r in enumerate(runs) if "hack/release-version.sh check prerelease" in r]
    pushes = [i for i, r in enumerate(runs) if PUSH_CALL in r]
    pre = [i for i, r in enumerate(runs) if "predates the pre-release channel" in r]
    if not pre:
        out.append("never refuses a ref without the channel scripts with a message (it would die with exit 127)")
    else:
        if derive and min(pre) > min(derive):
            out.append("requires the channel scripts after it has already run them")
        for i in pre:
            out.extend(precondition_problems(runs[i]))
    if not derive:
        out.append("never derives its version with hack/release-version.sh derive")
    if not pushes:
        out.append("never pushes a chart")
    for i in pushes:
        r = runs[i]
        want = ["${{ steps.%s.outputs.path }}" % steps[k]["id"] for k in locators if k < i]
        if str((steps[i].get("env") or {}).get("CHART_PUSH")) not in want:
            out.append("step %d runs ${CHART_PUSH} without CHART_PUSH set from an earlier chart-push step's path output" % i)
        if not any(c < i for c in checks) or "check prerelease" not in r \
                or r.index("check prerelease") > r.index(PUSH_CALL):
            out.append("step %d pushes without checking the pre-release shape first, in an earlier step and in the step "
                       "itself" % i)
    # The package step: stamps both placeholders in both files, refuses a survivor, and packages. The push is a separate
    # step (the only one a dry run skips), so the stamp is checked here, and it must come before the push.
    packages = [i for i, r in enumerate(runs) if "helm package" in r]
    if not packages:
        out.append("never packages the chart")
    for i in packages:
        r = runs[i]
        if not re.search(r"s/CHART_VERSION/\$\{VERSION\}/g; s/SOURCE_REF/\$\{VERSION\}/g\" chart/Chart\.yaml chart/compositiondefinition\.yaml", r):
            out.append("step %d does not stamp CHART_VERSION and SOURCE_REF in chart/Chart.yaml and "
                       "chart/compositiondefinition.yaml" % i)
        if not re.search(r"grep -q CHART_VERSION chart/Chart\.yaml chart/compositiondefinition\.yaml", r) \
                or not re.search(r"grep -q SOURCE_REF chart/Chart\.yaml chart/compositiondefinition\.yaml", r):
            out.append("step %d does not assert that no placeholder survived stamping" % i)
        if pushes and i > min(pushes):
            out.append("packages after it has pushed")
    # DRY RUN. The input defaults to true and is boolean; the push step, and only it, is skipped by it; the derive step
    # carries it into the environment; the artifact is named by a value that differs on a dry run.
    inp = (((on.get("workflow_dispatch") or {}).get("inputs") or {}).get("dry_run") or {}) if isinstance(on, dict) else {}
    if inp.get("default") is not True or inp.get("type") != "boolean":
        out.append("dry_run input must be a boolean defaulting to true, got %s" % inp)
    for i in pushes:
        if str(steps[i].get("if") or "").replace(" ", "") != "${{!inputs.dry_run}}":
            out.append("the push step is not skipped by `if: ${{ !inputs.dry_run }}` (got %r)" % steps[i].get("if"))
    for i, st in enumerate(steps):
        if i not in pushes and "if" in st and "dry_run" in str(st["if"]):
            out.append("step %d is skipped by dry_run; only the push may be" % i)
    wiring = [i for i in derive if str((steps[i].get("env") or {}).get("DRY_RUN")).replace(" ", "") == "${{inputs.dry_run}}"
              and 'echo "DRY_RUN=${DRY_RUN}"' in runs[i] and 'echo "ARTIFACT=dryrun-${version}"' in runs[i]
              and 'echo "ARTIFACT=prerelease-${version}"' in runs[i]]
    if not wiring:
        out.append("the derive step does not carry inputs.dry_run into DRY_RUN and name a dry run's artifact dryrun-<version>")
    for i, st in enumerate(steps):
        if str(st.get("uses", "")).startswith("actions/upload-artifact@") and \
                str((st.get("with") or {}).get("name")).replace(" ", "") != "${{env.ARTIFACT}}":
            out.append("the artifact is not named by ${{ env.ARTIFACT }}, so a dry run's is not distinguishable by name")
    stages = [i for i, r in enumerate(runs) if "dist/PRERELEASE.txt" in r]
    if not stages:
        out.append("never writes dist/PRERELEASE.txt")
    for i in stages:
        out.extend(stage_problems(runs[i]))
    # The restamp itself: a sed that rewrites the composition.krateo.io apiVersion to ${SERVED}, in a step that loops
    # over examples/composition. A step that only greps for ${SERVED} afterwards is not one.
    restamp = [i for i, r in enumerate(runs) if "examples/nova-composition/*.yaml" in r and re.search(
        r'sed -E "s\|\^apiVersion: composition\\\.krateo\\\.io/<APIVERSION>\[\[:space:\]\]\*\(#\.\*\)\?\\\$\|apiVersion: \$\{SERVED\}\|"', r)]
    survivor = [i for i, r in enumerate(runs) if "grep -Eq '^apiVersion:.*<APIVERSION>'" in r]
    gate = [i for i, r in enumerate(runs) if "need=(validate.yaml)" in r and "workflows/${wf}/runs" in r
            and 'conclusion == "success"' in r and '-eq 0' in r]
    for i in gate:
        out.extend(gate_problems(runs[i]))
    agree = [i for i, r in enumerate(runs) if 'composition.krateo.io/v${cd_version//./-}" = "${SERVED}"' in r]
    if not restamp:
        out.append("never restamps examples/nova-composition to the served apiVersion ${SERVED}")
    derived = [i for i, r in enumerate(runs) if "name=$(sed -n 's/^name:[[:space:]]*//p' chart/Chart.yaml" in r]
    for i, r in enumerate(runs):
        if re.search(r"^\s*name=[A-Za-z]", r, re.M):
            out.append("step %d hard-codes the chart name; it must be read from chart/Chart.yaml" % i)
        if "${name}" in r and (i not in derived or '[ -n "${name}" ]' not in r):
            out.append("step %d uses ${name} without deriving it from chart/Chart.yaml and asserting it is non-empty" % i)
    if not survivor:
        out.append("never refuses an example that still carries the <APIVERSION> placeholder")
    if not gate:
        out.append("never requires a successful validate.yaml run on the commit")
    elif pushes and min(gate) > min(pushes):
        out.append("checks that validate passed after the chart is pushed")
    if not agree:
        out.append("never checks that the stamped CompositionDefinition's version serves ${SERVED}")
    uploads = [i for i, st in enumerate(steps) if str(st.get("uses", "")).startswith("actions/upload-artifact@")]
    if uploads and (restamp + agree + survivor) and max(restamp + agree + survivor) > min(uploads):
        out.append("uploads the artifact before the examples are restamped and checked")
    if not any(str(st.get("uses", "")).startswith("actions/upload-artifact@") for st in steps):
        out.append("uploads no artifact, so the stamped CompositionDefinitions and examples are nowhere")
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
    # This repository's release.yaml is the caller of the shared release-oci (the cinder sibling's own file is the
    # reusable workflow); prerelease.yaml is held out of it by FORBIDDEN and by the no-reusable-workflow rule.
    if fn != "release.yaml" and RELEASE_OCI in text:
        failures.append("1: %s calls %s; only release.yaml may" % (fn, RELEASE_OCI))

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

MUTATE = [
    ("contents: write", "permissions:\n  contents: read\n  packages: write\n",
     "permissions:\n  contents: write\n  packages: write\n"),
    ("an extra permission", "permissions:\n  contents: read\n  packages: write\n",
     "permissions:\n  contents: read\n  packages: write\n  id-token: write\n"),
    ("a missing packages: write", "permissions:\n  contents: read\n  packages: write\n",
     "permissions:\n  contents: read\n"),
    ("a push trigger", "on:\n  workflow_dispatch:\n", "on:\n  push:\n    branches:\n      - main\n  workflow_dispatch:\n"),
    ("a tag trigger", "on:\n  workflow_dispatch:\n", "on:\n  push:\n    tags:\n      - '*'\n  workflow_dispatch:\n"),
    ("a job-level permission", "  publish:\n    runs-on: ubuntu-latest\n",
     "  publish:\n    permissions:\n      contents: write\n    runs-on: ubuntu-latest\n"),
    ("a call to the publisher", "jobs:\n",
     "jobs:\n  index:\n    uses: %s@5825f8963e30193120c0460f6c6f31b596bf1ed8 # 1.13.2\n" % PUBLISHER),
    ("a call to release-oci", "jobs:\n",
     "jobs:\n  release:\n    uses: %s@aa90d48e1a101d5e9b3e547bca116b97c49513b5 # 2.1.0\n" % RELEASE_OCI),
    ("the publish token", "          GH_TOKEN: ${{ github.token }}\n",
     "          GH_TOKEN: ${{ github.token }}\n          T: ${{ secrets.CHARTS_PUBLISH_TOKEN }}\n"),
    ("a git tag", '          echo "pre-release ${version} of ${sha} (dry_run=${DRY_RUN})"\n',
     '          echo "pre-release ${version} of ${sha} (dry_run=${DRY_RUN})"\n          git tag "${version}"\n'),
    ("a GitHub release", '          echo "pushed ${OCI_REPO}/${name}:${VERSION}"\n',
     '          echo "pushed ${OCI_REPO}/${name}:${VERSION}"\n          gh release create "${VERSION}" --prerelease\n'),
    ("a tag through the API", '          echo "pushed ${OCI_REPO}/${name}:${VERSION}"\n',
     '          echo "pushed ${OCI_REPO}/${name}:${VERSION}"\n'
     '          gh api "repos/${GITHUB_REPOSITORY}/git/refs" -f ref="refs/tags/${VERSION}" -f sha="${SHA}"\n'),
    ("a gh-pages push", "      - name: Summary\n",
     "      - name: Index\n        run: git push origin HEAD:gh-pages\n      - name: Summary\n"),
    ("a persisted checkout credential", "          fetch-depth: 0\n          persist-credentials: false\n",
     "          fetch-depth: 0\n"),
    ("no shape check before push",
     '          bash hack/release-version.sh check prerelease "${VERSION}"\n          name=$(sed -n \'s/^name:[[:space:]]*//p\' chart/Chart.yaml | head -n1)\n          [ -n "${name}" ] || { echo "::error::no name: in chart/Chart.yaml"; exit 1; }\n          bash "${CHART_PUSH}"',
     '          name=$(sed -n \'s/^name:[[:space:]]*//p\' chart/Chart.yaml | head -n1)\n          [ -n "${name}" ] || { echo "::error::no name: in chart/Chart.yaml"; exit 1; }\n          bash "${CHART_PUSH}"'),
    ("a dry run that leaves line 1 as the PRE-RELEASE form", 'first="DRY RUN ${VERSION}. NOT PUBLISHED, NOT A RELEASE, NOT IN THE MARKETPLACE."',
     'first="PRE-RELEASE ${VERSION}. NOT A RELEASE, NOT IN THE MARKETPLACE."'),
    ("a dry run with an installable chart line", 'chartline="chart: NOT PUSHED (dry run), nothing to install"',
     'chartline="chart: ${OCI_REPO}/${name} --version ${VERSION}"'),
    ("a dry run decided by the wrong variable", 'if [ "${DRY_RUN}" = "true" ]; then\n            first=', 'if [ "${DRY_RUN}" = "never" ]; then\n            first='),
    ("a real run labelled as a dry run", 'first="PRE-RELEASE ${VERSION}. NOT A RELEASE, NOT IN THE MARKETPLACE."\n            chartline="chart: ${OCI_REPO}',
     'first="DRY RUN ${VERSION}. NOT PUBLISHED, NOT A RELEASE, NOT IN THE MARKETPLACE."\n            chartline="chart: ${OCI_REPO}'),
    ("a push that ignores dry_run", "        if: ${{ !inputs.dry_run }}\n", ""),
    ("a push skipped on a real run (inverted)", "        if: ${{ !inputs.dry_run }}\n", "        if: ${{ inputs.dry_run }}\n"),
    ("dry_run defaulting to false", "        type: boolean\n        default: true\n", "        type: boolean\n        default: false\n"),
    ("dry_run not carried into DRY_RUN", "          DRY_RUN: ${{ inputs.dry_run }}\n", '          DRY_RUN: "false"\n'),
    ("a dry run's artifact named like a pre-release", "          name: ${{ env.ARTIFACT }}\n", "          name: prerelease-${{ env.VERSION }}\n"),
    ("a step other than the push skipped by dry_run", "      - name: Install Helm\n", "      - name: Install Helm\n        if: ${{ !inputs.dry_run }}\n"),
    ("a gate that does not say which branch it took", '            *-main.g*) echo "required: ${need[*]} (lint exempt: main commit)" ;;\n',
     "            *-main.g*) true ;;\n"),
    ("no stamping", 'sed -i "s/CHART_VERSION/${VERSION}/g; s/SOURCE_REF/${VERSION}/g" chart/Chart.yaml chart/compositiondefinition.yaml', "true"),
    ("no CompositionDefinition stamping", 'sed -i "s/CHART_VERSION/${VERSION}/g; s/SOURCE_REF/${VERSION}/g" chart/Chart.yaml chart/compositiondefinition.yaml',
     'sed -i "s/CHART_VERSION/${VERSION}/g; s/SOURCE_REF/${VERSION}/g" chart/Chart.yaml'),
    ("no SOURCE_REF stamping", 'sed -i "s/CHART_VERSION/${VERSION}/g; s/SOURCE_REF/${VERSION}/g" chart/Chart.yaml chart/compositiondefinition.yaml',
     'sed -i "s/CHART_VERSION/${VERSION}/g" chart/Chart.yaml chart/compositiondefinition.yaml'),
    ("no survivor assertion on the stamped chart", "if grep -q CHART_VERSION chart/Chart.yaml", "if grep -q NEVERPRESENT chart/Chart.yaml"),
    ("no SOURCE_REF survivor assertion", "if grep -q SOURCE_REF chart/Chart.yaml", "if grep -q NEVERPRESENT chart/Chart.yaml"),
    ("no example restamp", 'sed -E "s|^apiVersion: composition\\.krateo\\.io/<APIVERSION>[[:space:]]*(#.*)?\\$|apiVersion: ${SERVED}|" "$f" > "dist/examples/$(basename "$f")"\n',
     'cp "$f" "dist/examples/$(basename "$f")"\n'),
    ("the stale comment kept in the staged example", "[[:space:]]*(#.*)?\\$|apiVersion: ${SERVED}|", "[[:space:]]*\\$|apiVersion: ${SERVED}|"),
    ("a hard-coded chart name", "          name=$(sed -n 's/^name:[[:space:]]*//p' chart/Chart.yaml | head -n1)\n",
     "          name=openstack-nova-operator-kog\n"),
    ("no non-empty assertion on the chart name", '[ -n "${name}" ] || { echo "::error::no name: in chart/Chart.yaml"; exit 1; }\n          mkdir',
     'mkdir'),
    ("no example survivor assertion", "if grep -Eq '^apiVersion:.*<APIVERSION>'", "if grep -Eq '^apiVersion:.*<NEVERPRESENT>'"),
    ("no validate gate", 'if [ "${ok}" -eq 0 ]; then', 'if false; then'),
    ("lint exempt for every ref", "            *) need+=(lint.yaml) ;;\n", "            *) ;;\n"),
    ("lint required for main commits too", "            *-main.g*) ;;\n", "            *-main.g*) need+=(lint.yaml) ;;\n"),
    ("lint required only when a lint run exists", "            *) need+=(lint.yaml) ;;\n", "            *) ls=$(gh api \"repos/${GITHUB_REPOSITORY}/actions/workflows/lint.yaml/runs?head_sha=${SHA}\" --jq '.total_count'); [ \"$ls\" = 0 ] || need+=(lint.yaml) ;;\n"),
    ("no agreement check", '[ "composition.krateo.io/v${cd_version//./-}" = "${SERVED}" ]', "true"),
    ("no artifact", "        uses: actions/upload-artifact@", "        uses: actions/cache@"),
    ("an upload before the restamp", "      - name: Stage the files a live test applies\n",
     "      - name: Early upload\n        uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2\n"
     "        with:\n          name: early\n          path: dist/\n"
     "      - name: Stage the files a live test applies\n"),
    # The pin as the workflow has it, whatever commit it names, so a bump of the pin does not break the mutant.
    ("the chart push at @main", (re.search(r"actions/chart-push@[0-9a-f]{40}", pre_text) or re.match("", "")).group(0) or
     "actions/chart-push@<no pinned chart-push in prerelease.yaml>", "actions/chart-push@main"),
    ("CHART_PUSH from nowhere", "          CHART_PUSH: ${{ steps.chart-push.outputs.path }}\n",
     "          CHART_PUSH: /tmp/push.sh\n"),
    ("a bare helm push", 'bash "${CHART_PUSH}" "pkg/${name}-${VERSION}.tgz" "${OCI_REPO}"',
     'helm push "pkg/${name}-${VERSION}.tgz" "${OCI_REPO}"'),
    ("a literal version", 'version=$(bash hack/release-version.sh derive "$sha" "$BASE")', 'version="0.1.0"'),
    ("an optional ref", "        required: true\n        default: main\n", "        required: false\n        default: main\n"),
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
      "reusable workflow, no secret but GITHUB_TOKEN, no persisted credential, shape checked before push, stamped, "
      "examples agreeing with the CompositionDefinition, artifact); %d version(s) in "
      "the table; derive measured in %d cases (%s-main.g<sha7> on main); %d loosened pattern(s) and %d workflow "
      "mutation(s) all caught" % (len(TABLE), len(cases), BASE, len(LOOSEN), caught))
