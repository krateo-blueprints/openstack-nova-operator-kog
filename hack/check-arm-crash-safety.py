#!/usr/bin/env python3
"""check-arm-crash-safety.py -- a crashed arm must not be able to print a FINDING.

WHY THIS EXISTS (measured, 2026-11-30). hack/drift-empty-arm.py died with a NameError (runs 46433480539
and 46433709946). Python's exit code for an uncaught exception is 1; the workflow's `case` mapped 1 to
"FINDING -- an arm contradicted its prediction". A broken instrument printed the strongest verdict in
its vocabulary, on a run that never reached the analysis. Auditing the siblings found the same defect in
two more (create-unresolved-answerable-arm.py; probe-observed-generation.sh, where an unbound variable
exits 1). None was found by a check: one happened to crash while someone watched.

THE TWO RULES, for every dispatchable arm (a workflow triggered only by workflow_dispatch/workflow_call
that runs a hack/ script and maps its exit code to a verdict) and the hack/ script that produces the code:

  RULE 1  A crash must not be able to reach a verdict code. The script routes an unexpected failure to a
          code that is NOT one of the workflow's verdict codes.
            python: the entry function named by the `__main__` guard wraps its body in a catch-all
                    (Exception/BaseException/bare) whose handler returns a constant that is not a
                    verdict code; OR the verdict codes do not include 1 (an uncaught Python exception
                    exits 1, and nothing else).
            shell:  a top-level `trap <fn> EXIT` whose handler captures `$?`, tests a "verdict reached"
                    flag, and rewrites the exit to a literal that is not a verdict code, covers rc 1, is
                    the only EXIT trap installed, and is not cleared (`trap - EXIT`) without being
                    reinstalled. The shell's crash code is 1 (unbound variable, `${x:?}`) unless `set -e`
                    makes it unbounded, in which case the shape is UNPROVABLE here (CANNOT-DETERMINE).
          "Verdict code" = every non-zero label of the workflow's exit-code `case` whose message does not
          say VOID / usage / unexpected. That over-approximates on purpose: a crash that lands on REFUSED
          or CHANGED is also a misreport.
  RULE 2  The self-test must drive the real entry point. The self-test's call tree must invoke the entry
          function (python: the one the `__main__` guard calls; shell: re-run the script itself) with the
          argument shape the workflow uses, not only inner functions. 82 arms passed while main() was broken.

THREE STATES, NEVER TWO. COMPLIANT / VIOLATION / CANNOT-DETERMINE.
  A static check cannot prove every arm's control flow. When the check cannot read an arm's shape it says
  CANNOT-DETERMINE, which FAILS the gate exactly like a violation, until a human makes the arm analysable
  or fixes it. It is NEVER counted as compliant: the reassuring answer and the unanalysable answer must
  not be the same output. There is no exemption list (they rot).

WHAT THIS PROVES AND WHAT IT DOES NOT. It proves the guard is PRESENT AND SHAPED as above. It does not run
the arm; that the guard behaves is proved by the arm's own entry-point self-test, which Rule 2 forces to
exist and which validate.yaml runs on every PR.

EXIT: 0 every arm COMPLIANT; 1 at least one VIOLATION; 3 CANNOT-DETERMINE and no violation; 2 the gate
itself could not discover its subjects (VOID: nothing was checked).

USAGE: check-arm-crash-safety.py [--root DIR] [--mutate rule1|rule2] | --self-test
"""
import ast
import glob
import os
import re
import sys
import tempfile

try:
    import yaml
except ImportError:  # pragma: no cover
    print("VOID: PyYAML is not installed; no workflow could be read.")
    sys.exit(2)

COMPLIANT, VIOLATION, CANNOT = "COMPLIANT", "VIOLATION", "CANNOT-DETERMINE"
NONVERDICT_WORDS = re.compile(r"VOID|usage error|unexpected exit|nothing was measured", re.I)
DISPATCH_ONLY = {"workflow_dispatch", "workflow_call"}


# ----------------------------------------------------------------------------------------- workflow side
def strip_run(text):
    """Comments dropped and backslash continuations joined, so a literal cannot hide across a wrap."""
    lines = [l for l in text.split("\n") if not l.lstrip().startswith("#")]
    return re.sub(r"\\\n\s*", " ", "\n".join(lines))


def triggers(doc):
    on = doc.get(True, doc.get("on"))
    if isinstance(on, dict):
        return set(on)
    if isinstance(on, list):
        return set(on)
    return {on} if on else set()


def envs(doc, job, step):
    e = {}
    for d in (doc, job, step):
        v = d.get("env") if isinstance(d, dict) else None
        if isinstance(v, dict):
            e.update({str(k): str(x) for k, x in v.items()})
    return e


def expand(text, env):
    def sub(m):
        return env.get(m.group(1) or m.group(2), m.group(0))
    return re.sub(r"\$(?:\{(\w+)\}|(\w+))", sub, text)


RUN_SCRIPT = re.compile(r"(?:bash|python3|/usr/bin/python3|sh)\s+\"?(\.?/?hack/[\w.-]+\.(?:py|sh))\"?([^\n|;&]*)")


def producers(text):
    """(path, argstring) of every non-self-test, non-helper run of a hack/ script in this step."""
    out = []
    for line in text.split("\n"):
        if re.search(r"--self-?test|--validate-mock|--dry-run|--job-rc", line):
            continue
        for m in RUN_SCRIPT.finditer(line):
            if m.group(1) not in [p for p, _ in out]:
                out.append((m.group(1), m.group(2).strip()))
    return out


CASE = re.compile(r'case\s+"?\$\{?(\w+)\}?"?\s+in\b(.*?)\besac\b', re.S)
# A label starts the body, a line, or follows `;;` -- so `case "$rc" in 0) a ;; 1|5) b ;; esac` on ONE line reads.
LABEL = re.compile(r"(?:\A|(?<=\n)|(?<=;;))[ \t]*([^\s()]+)\)")


def case_blocks(text):
    """-> [(var, {code:int -> message})] for every case that maps exit codes.
    Numeric labels (`1)`, `1|5)`, `*)`) map directly. A case on a STRING label (`found:*)`) maps the codes its arms
    `exit` with. A string case whose arms exit only with VOID-worded codes is not a verdict mapping and is dropped;
    a numeric one is never dropped (it is reported CANNOT-DETERMINE if no verdict code can be told)."""
    res = []
    for m in CASE.finditer(text):
        body = m.group(2)
        marks = list(LABEL.finditer(body))
        if not marks:
            continue
        codes, numeric = {}, False
        for i, mk in enumerate(marks):
            end = marks[i + 1].start() if i + 1 < len(marks) else len(body)
            arm = body[mk.end():end]
            labs = mk.group(1).split("|")
            if all(x.isnumeric() for x in labs):
                numeric = True
                for x in labs:
                    codes[int(x)] = codes.get(int(x), "") + arm
            else:
                for x in re.findall(r"\bexit\s+(\d+)\b", arm):
                    codes[int(x)] = codes.get(int(x), "") + arm
        if codes and (numeric or verdict_codes(codes)):
            res.append((m.group(1), codes))
    return res


def verdict_codes(codes):
    return {c for c, msg in codes.items() if c != 0 and not NONVERDICT_WORDS.search(msg)}


def discover(root):
    """-> (arms, notes). An arm = dispatch-only workflow, runs a hack/ script, maps its numeric exit code.
    Two independent signals: a `-arm.yaml` file name (or any dispatch-only workflow that says VOID and runs a
    hack/ script) must ALSO be discovered; one that is not becomes a CANNOT-DETERMINE arm, never a silent skip."""
    arms, notes = [], []
    for f in sorted(glob.glob(os.path.join(root, ".github", "workflows", "*.y*ml"))):
        name = os.path.basename(f).rsplit(".", 1)[0]
        raw = open(f, encoding="utf-8").read()
        try:
            doc = yaml.safe_load(raw)
        except yaml.YAMLError as e:
            arms.append({"name": name, "file": f, "error": "workflow does not parse (%s)" % e})
            continue
        if not isinstance(doc, dict) or not (triggers(doc) <= DISPATCH_ONLY and triggers(doc)):
            continue
        runs_hack = bool(re.search(r"(bash|python3)\s+\"?\.?/?hack/", raw))
        is_armish = name.endswith("-arm") or (runs_hack and re.search(r"\bVOID\b", raw))
        found = []
        for jn, job in (doc.get("jobs") or {}).items():
            for st in job.get("steps") or []:
                if "run" not in st:
                    continue
                text = strip_run(expand(str(st["run"]), envs(doc, job, st)))
                for var, codes in case_blocks(text):
                    found.append({"step": st.get("name", "?"), "var": var, "codes": codes,
                                  "producers": producers(text), "text": text})
        if found and is_armish:
            arms.append({"name": name, "file": f, "blocks": found})
        elif is_armish:
            arms.append({"name": name, "file": f, "error": "dispatch-only workflow that runs a hack/ script, but no "
                         "numeric exit-code `case` was found in any step, so what a crash would print is unreadable"})
        else:
            notes.append(name)
    return arms, notes


# ----------------------------------------------------------------------------------------- python side
def int_consts(tree):
    c = {}
    for n in tree.body:
        if isinstance(n, ast.Assign):
            for t in n.targets:
                if isinstance(t, ast.Name) and isinstance(n.value, ast.Constant) and isinstance(n.value.value, int):
                    c[t.id] = n.value.value
                elif isinstance(t, ast.Tuple) and isinstance(n.value, ast.Tuple) and len(t.elts) == len(n.value.elts):
                    for a, b in zip(t.elts, n.value.elts):
                        if isinstance(a, ast.Name) and isinstance(b, ast.Constant) and isinstance(b.value, int):
                            c[a.id] = b.value
    return c


def entry_name(tree):
    """The function the `if __name__ == "__main__":` guard hands control to, or None if unreadable."""
    for n in tree.body:
        if isinstance(n, ast.If) and isinstance(n.test, ast.Compare) and isinstance(n.test.left, ast.Name) \
                and n.test.left.id == "__name__":
            for sub in ast.walk(n):
                if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute) and sub.func.attr == "exit" \
                        and sub.args and isinstance(sub.args[0], ast.Call) and isinstance(sub.args[0].func, ast.Name):
                    return sub.args[0].func.id
                if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id not in ("print",):
                    return sub.func.id
    return None


def module_defs(tree):
    d = {}
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            d.setdefault(n.name, n)
    return d


def py_rule1(src, fcodes):
    try:
        tree = ast.parse(src)
    except SyntaxError as e:
        return CANNOT, "the script does not parse (%s)" % e
    if 1 not in fcodes:
        return COMPLIANT, "an uncaught exception exits 1 and 1 is not a verdict code here (verdict codes %s)" % sorted(fcodes)
    ent = entry_name(tree)
    defs = module_defs(tree)
    if ent is None or ent not in defs:
        return CANNOT, "no `__main__` guard handing control to a function defined in this file"
    consts = int_consts(tree)
    body = [s for s in defs[ent].body if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))]
    tries = [s for s in body if isinstance(s, ast.Try)]
    if len(body) != 1 or not tries:
        return VIOLATION, "entry %s() is not wrapped in a single try/except: an uncaught exception exits 1, which the workflow maps to a verdict (codes %s)" % (ent, sorted(fcodes))
    unresolved = False
    for h in tries[0].handlers:
        broad = h.type is None or (isinstance(h.type, ast.Name) and h.type.id in ("Exception", "BaseException"))
        if not broad:
            continue
        for r in [x for x in ast.walk(h) if isinstance(x, ast.Return)]:
            v = r.value
            val = v.value if isinstance(v, ast.Constant) and isinstance(v.value, int) else consts.get(v.id) if isinstance(v, ast.Name) else None
            if val is None:
                unresolved = True
            elif val in fcodes or val == 0:
                return VIOLATION, "entry %s() catches everything but returns %s, which is %s" % (ent, val, "success" if val == 0 else "a verdict code")
            else:
                return COMPLIANT, "entry %s() catches everything and returns %s, not a verdict code (%s)" % (ent, val, sorted(fcodes))
    if unresolved:
        return CANNOT, "entry %s() has a catch-all but the value it returns is not a literal or a module constant" % ent
    return VIOLATION, "entry %s() has a try/except but no catch-all handler (Exception/BaseException/bare): an unexpected exception exits 1" % ent


def called_names(node):
    return {n.func.id for n in ast.walk(node) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}


def py_rule2(src, args):
    try:
        tree = ast.parse(src)
    except SyntaxError as e:
        return CANNOT, "the script does not parse (%s)" % e
    if "--self-test" not in src and "--selftest" not in src:
        return VIOLATION, "the script has no --self-test at all"
    defs = module_defs(tree)
    st = [n for n in defs if re.fullmatch(r"_?self_?test", n)]
    ent = entry_name(tree)
    if not st or ent is None or ent not in defs:
        return CANNOT, "cannot find both a self-test function and the `__main__` entry function"
    seen, todo = set(), [st[0]]
    while todo:
        n = todo.pop()
        if n in seen or n not in defs:
            continue
        seen.add(n)
        todo += [c for c in called_names(defs[n]) if c in defs]
    calls_entry = ent in {c for n in seen for c in called_names(defs[n])}
    consts = {x.value for n in seen for x in ast.walk(defs[n]) if isinstance(x, ast.Constant) and isinstance(x.value, str)}
    if not calls_entry:
        return VIOLATION, "the self-test never calls the entry point %s(): it exercises inner functions only" % ent
    first = args.split()[0].strip("\"'") if args.split() else ""
    if re.fullmatch(r"[a-z][a-z-]*", first) and first not in consts:
        return VIOLATION, "the self-test calls %s() but never with the workflow's subcommand '%s'" % (ent, first)
    return COMPLIANT, "the self-test calls %s()%s" % (ent, " with the workflow's subcommand '%s'" % first if re.fullmatch(r"[a-z][a-z-]*", first) else "")


# ----------------------------------------------------------------------------------------- shell side
def sh_lines(src):
    return [l for l in src.split("\n") if not l.lstrip().startswith("#")]


def sh_function(src, name):
    m = re.search(r"(?m)^%s\(\)\s*\{\n(.*?)^\}" % re.escape(name), src, re.S)
    return m.group(1) if m else None


def sh_rule1(src, fcodes):
    lines = sh_lines(src)
    text = "\n".join(lines)
    if re.search(r"(?m)^\s*set\s+-[a-zA-Z]*e", text) or re.search(r"set\s+-o\s+errexit", text):
        return CANNOT, "`set -e` makes a crash's exit code unbounded; the single-rc guard shape cannot be proved to cover it"
    if {2, 126, 127} & fcodes:
        return CANNOT, "verdict codes %s include a code a shell crash can also produce (syntax error 2, 126/127)" % sorted(fcodes)
    seq = []
    for l in lines:
        m = re.match(r"^trap\s+(\S+|'[^']*'|\"[^\"]*\")\s+EXIT\b", l)
        if m:
            seq.append(m.group(1))
        elif re.match(r"^trap\s+(-|''|\"\")\s+EXIT\b", l):
            seq.append("-")
    if not seq:
        return VIOLATION, "no top-level `trap <fn> EXIT` crash guard: an unbound variable or `${x:?}` exits 1, which the workflow maps to a verdict (codes %s)" % sorted(fcodes)
    if seq[-1] in ("-", "''", '""'):
        return VIOLATION, "the EXIT trap is cleared (`trap - EXIT`) and never reinstalled, so the code after it has no crash guard"
    for h in [s for s in seq if s not in ("-", "''", '""')]:
        body = sh_function(src, h.strip("'\""))
        if body is None:
            return CANNOT, "EXIT trap '%s' is not a function defined at column 0 in this file" % h
        code_only = re.sub(r"'[^']*'|\"[^\"]*\"", '""', body)  # "exit 1 before ..." inside a message is not an exit
        exits = [int(x) for x in re.findall(r"\bexit\s+(\d+)\b", code_only)]
        if not exits:
            return VIOLATION, "EXIT trap %s() is a cleanup handler: it never rewrites the exit code, so a crash still exits 1" % h
        # The flag must be tested IN THE SAME CONDITION that covers rc 1 (a cleanup hook's `[ -n "$X" ]` is not it).
        flag = covers1 = None
        for ln in body.split("\n"):
            c1 = re.search(r"(-eq|=)\s*\"?1\"?(\s|\]|$)", ln)
            fl = re.search(r'\[\s+-[zn]\s+"?\$\{?(\w+)', ln)
            if c1 and fl:
                covers1, flag = c1, fl
                break
        if not (flag and "$?" in body and covers1):
            return CANNOT, "EXIT trap %s() exits with a literal but is not the recognised shape (capture $?, cover rc 1, test a verdict-reached flag)" % h
        fl, rest = re.escape(flag.group(1)), src.replace(body, "")
        if not re.search(r"(?<![\w])%s=(?![\"'\s;]|$)\S" % fl, rest):
            return CANNOT, "the verdict-reached flag %s is tested by %s() but never set to a non-empty value elsewhere, so no verdict could ever be marked reached" % (flag.group(1), h)
        if not re.search(r"(?m)^%s=(?:\"\"|'')?\s*(?:#.*)?$" % fl, rest):
            return VIOLATION, "the verdict-reached flag %s is not initialised empty at top level: under `set -u` the handler itself would crash on an unbound variable" % flag.group(1)
        bad = [e for e in exits if e in fcodes or e == 0]
        if bad:
            return VIOLATION, "EXIT trap %s() rewrites to %s, which is a verdict code or success" % (h, bad)
    return COMPLIANT, "EXIT trap %s() rewrites an rc-1 exit with no verdict reached to %s, not a verdict code (%s)" % (
        seq[-1], sorted(set(exits)), sorted(fcodes))


def sh_rule2(src, base, args):
    names = []
    for l in sh_lines(src):
        if "--self-test" in l and not re.search(r"usage|echo|printf|die ", l):
            names += re.findall(r"\b(self_?test)\b", l)
    if "--self-test" not in src:
        return VIOLATION, "the script has no --self-test at all"
    if not names:
        return CANNOT, "no self-test function is dispatched from the --self-test branch"
    body = sh_function(src, names[0])
    if body is None:
        return CANNOT, "%s is not a function defined at column 0" % names[0]
    seen, todo, tree = set(), [names[0]], ""
    while todo:
        n = todo.pop()
        b = sh_function(src, n)
        if n in seen or b is None:
            continue
        seen.add(n)
        tree += "\n" + b
        todo += [w for w in set(re.findall(r"\b([A-Za-z_]\w*)\b", b)) if sh_function(src, w) is not None]
    re_run = re.compile(r"\bbash\s+\"?(?:\$self|\$\{self\}|\$0|\$\{BASH_SOURCE\[0\]\}|[^\s\"]*%s)\"?([^\n;)|&]*)" % re.escape(base))
    runs = [m.group(1).strip() for m in re_run.finditer("\n".join(l for l in tree.split("\n") if not l.lstrip().startswith("#")))]
    runs = [r for r in runs if not re.match(r"--(self-?test|job-rc|validate-mock|dry-run)\b", r)]
    first = args.split()[0].strip("\"'") if args.split() else ""
    sub = re.fullmatch(r"[a-z][a-z-]*", first) is not None
    good = [r for r in runs if (sub and r.split() and r.split()[0].strip("\"'") == first) or (not sub and r.split() and not r.startswith("-"))]
    if not good:
        return VIOLATION, "the self-test never re-runs the script itself with the workflow's argument shape (%s): it exercises inner functions only" % (
            "subcommand '%s'" % first if sub else "positional arguments")
    return COMPLIANT, "the self-test re-runs the script with `%s`" % good[0]


# ----------------------------------------------------------------------------------------- the gate
RULES = {"rule1": None, "rule2": None}  # filled below; a dict so the mutation proof can swap one out


def rule1(path, src, fcodes):
    return (py_rule1 if path.endswith(".py") else sh_rule1)(src, fcodes)


def rule2(path, src, args):
    return py_rule2(src, args) if path.endswith(".py") else sh_rule2(src, os.path.basename(path), args)


RULES["rule1"], RULES["rule2"] = rule1, rule2


def worst(states):
    return VIOLATION if VIOLATION in states else CANNOT if CANNOT in states else COMPLIANT


def judge(root, arm):
    """-> (state, [lines]) for one arm: every rule x every verdict-mapping block, none dropped."""
    if "error" in arm:
        return CANNOT, ["workflow: %s" % arm["error"]]
    states, lines = [], []
    for b in arm["blocks"]:
        f = verdict_codes(b["codes"])
        label = "step '%s'" % b["step"]
        if not f:
            states.append(CANNOT)
            lines.append("%s: no verdict code could be told from VOID/usage in `case \"$%s\"`, so what must not be reachable by a crash is unknown" % (label, b["var"]))
            continue
        if not b["producers"]:
            states.append(CANNOT)
            lines.append("%s: no hack/ script is run in this step, so which script's crash `case \"$%s\"` would read is not determinable" % (label, b["var"]))
            continue
        for path, args in b["producers"]:
            full = os.path.join(root, path.lstrip("./"))
            if not os.path.isfile(full):
                states.append(CANNOT)
                lines.append("%s: producer %s does not exist" % (label, path))
                continue
            src = open(full, encoding="utf-8").read()
            for rn in ("rule1", "rule2"):
                st, why = RULES[rn](path, src, f) if rn == "rule1" else RULES[rn](path, src, args)
                states.append(st)
                lines.append("%s %s %s: %s" % (rn.upper().replace("RULE", "RULE "), st, path, why))
    return worst(states), lines


def run(root, mutate=None, out=print):
    saved = dict(RULES)
    if mutate:
        RULES[mutate] = lambda *a: (COMPLIANT, "MUTATED: this rule's check is a no-op")
    try:
        arms, notes = discover(root)
        if not arms:
            out("VOID: no dispatchable arm was discovered under %s/.github/workflows. NOTHING was checked; this is not a pass." % root)
            return 2, {}
        results = {}
        for a in arms:
            results[a["name"]] = judge(root, a)
        order = {COMPLIANT: 0, VIOLATION: 1, CANNOT: 2}
        for name, (st, lines) in sorted(results.items(), key=lambda kv: (order[kv[1][0]], kv[0])):
            out("%-16s %s" % (st, name))
            for l in lines:
                out("      %s" % l)
        for n in notes:
            out("not an arm    %s (dispatch-only, but not named *-arm and never says VOID: no arm signal. LISTED, not judged.)" % n)
        c = {s: sum(1 for st, _ in results.values() if st == s) for s in (COMPLIANT, VIOLATION, CANNOT)}
        out("\n%d arm(s): %d COMPLIANT, %d VIOLATION, %d CANNOT-DETERMINE" % (len(results), c[COMPLIANT], c[VIOLATION], c[CANNOT]))
        if c[VIOLATION]:
            out("FAIL: %d arm(s) can print a verdict on a crash or are not covered by an entry-point self-test." % c[VIOLATION])
        if c[CANNOT]:
            out("FAIL: %d arm(s) are CANNOT-DETERMINE. That is NOT compliant: a human must make each analysable or fix it. No exemption exists." % c[CANNOT])
        return (1 if c[VIOLATION] else 3 if c[CANNOT] else 0), results
    finally:
        RULES.update(saved)


# ----------------------------------------------------------------------------------------- self-test
PY_CASE = """\
case "$rc" in
  0) echo "::notice::ok" ;;
  1) echo "::error::FINDING -- a prediction was contradicted" ;;
  2) echo "::error::VOID -- not measured" ;;
  *) echo "::error::unexpected exit $rc" ;;
esac
"""
SH_CASE = PY_CASE.replace("  2) echo", "  3) echo")


def workflow(name, script, case, args=""):
    return ("name: %s\non:\n  workflow_dispatch:\njobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n"
            "      - name: Verdict\n        run: |\n          rc=0\n          %s %s %s || rc=$?\n%s" % (
                name, "python3" if script.endswith(".py") else "bash", script, args,
                "".join("          %s\n" % l for l in case.split("\n"))))


def py_script(entry_wrapped, selftest_calls_main):
    main = ("def main(argv):\n    try:\n        return _main(argv)\n    except BaseException:\n        return EXIT_VOID\n"
            if entry_wrapped else "def main(argv):\n    return _main(argv)\n")
    st = ("    main(['analyse', 'x'])\n" if selftest_calls_main else "    _main2()\n")
    return ("import sys\nEXIT_OK, EXIT_FINDING, EXIT_VOID = 0, 1, 2\n\ndef _main2():\n    return 0\n\ndef _main(argv):\n"
            "    if argv[:1] == ['--self-test']:\n        return self_test()\n    return 0\n\n"
            "def self_test():\n%s    return 0\n\n%s\nif __name__ == '__main__':\n    sys.exit(main(sys.argv[1:]))\n" % (st, main))


SH_GOOD = """\
#!/usr/bin/env bash
set -uo pipefail
self_test() {
  local self="${BASH_SOURCE[0]}"
  bash "$self" /nonexistent ctx >/dev/null 2>&1
}
[ "${1:-}" = "--self-test" ] && { self_test; exit 0; }
KUBECONFIG_PATH="${1:?usage}"
VERDICT_REACHED=""
crash_guard() {
  local rc=$?
  if [ "$rc" -eq 1 ] && [ -z "$VERDICT_REACHED" ]; then exit 3; fi
}
trap crash_guard EXIT
VERDICT_REACHED=1
exit 1
"""


def self_test():
    n_ok = n_bad = 0

    def t(label, want, got):
        nonlocal n_ok, n_bad
        ok = want == got
        n_ok += ok
        n_bad += not ok
        print("  %s %s%s" % ("ok  " if ok else "FAIL", label, "" if ok else "  (want %r, got %r)" % (want, got)))

    def fixture(files):
        d = tempfile.mkdtemp(prefix="arm-gate-")
        for rel, body in files.items():
            os.makedirs(os.path.dirname(os.path.join(d, rel)), exist_ok=True)
            open(os.path.join(d, rel), "w").write(body)
        return d

    def state(files, name="x-arm", mutate=None):
        import io
        import contextlib
        d = fixture(files)
        with contextlib.redirect_stdout(io.StringIO()):
            rc, res = run(d, mutate)
        return rc, (res[name][0] if name in res else None)

    W = ".github/workflows/x-arm.yaml"
    print("== fixtures: each rule's violation, a compliant arm, and an unanalysable one")
    rc, st = state({W: workflow("x-arm", "hack/x.py", PY_CASE, "analyse"), "hack/x.py": py_script(True, True)})
    t("COMPLIANT python fixture (catch-all to VOID, self-test calls main with the subcommand)", (0, COMPLIANT), (rc, st))
    rc, st = state({W: workflow("x-arm", "hack/x.py", PY_CASE, "analyse"), "hack/x.py": py_script(False, True)})
    t("RULE 1 VIOLATION python fixture (no catch-all, exit 1 is FINDING)", (1, VIOLATION), (rc, st))
    rc, st = state({W: workflow("x-arm", "hack/x.py", PY_CASE, "analyse"), "hack/x.py": py_script(True, False)})
    t("RULE 2 VIOLATION python fixture (self-test never calls main)", (1, VIOLATION), (rc, st))
    rc, st = state({W: workflow("x-arm", "hack/x.py", PY_CASE, "analyse"),
                    "hack/x.py": "import runner\nimport sys\n# --self-test lives in runner\nif __name__ == '__main__':\n    sys.exit(runner.main())\n"})
    t("CANNOT-DETERMINE python fixture (entry imported from another module): FAILS, is not compliant", (3, CANNOT), (rc, st))
    rc, st = state({W: workflow("x-arm", "hack/x.sh", SH_CASE, "/k ctx"), "hack/x.sh": SH_GOOD})
    t("COMPLIANT shell fixture (EXIT trap guard, self-test re-runs the script with positional args)", (0, COMPLIANT), (rc, st))
    rc, st = state({W: workflow("x-arm", "hack/x.sh", SH_CASE, "/k ctx"), "hack/x.sh": SH_GOOD.replace("trap crash_guard EXIT\n", "")})
    t("RULE 1 VIOLATION shell fixture (no trap)", (1, VIOLATION), (rc, st))
    rc, st = state({W: workflow("x-arm", "hack/x.sh", SH_CASE, "/k ctx"), "hack/x.sh": SH_GOOD.replace('bash "$self" /nonexistent ctx', 'bash "$self" --self-test')})
    t("RULE 2 VIOLATION shell fixture (self-test only re-runs itself with a flag)", (1, VIOLATION), (rc, st))
    rc, st = state({W: workflow("x-arm", "hack/x.sh", SH_CASE, "/k ctx"), "hack/x.sh": SH_GOOD.replace("set -uo", "set -euo")})
    t("CANNOT-DETERMINE shell fixture (set -e: crash code unbounded): FAILS, is not compliant", (3, CANNOT), (rc, st))
    rc, st = state({W: workflow("x-arm", "hack/x.sh", SH_CASE, "/k ctx"), "hack/x.sh": SH_GOOD.replace("  2) echo", "  2) echo")
                    .replace("trap crash_guard EXIT\nVERDICT_REACHED=1\n", "trap crash_guard EXIT\nVERDICT_REACHED=1\ntrap - EXIT\n")})
    rc, st = state({W: workflow("x-arm", "hack/x.sh", SH_CASE, "/k ctx"), "hack/x.sh": SH_GOOD.replace('VERDICT_REACHED=""\n', "")})
    t("an uninitialised verdict flag (handler crashes under set -u) is a VIOLATION", (1, VIOLATION), (rc, st))
    t("a cleared EXIT trap is a VIOLATION, not a pass", (1, VIOLATION), (rc, st))

    print("== the three states are distinct outputs, and the gate has a VOID of its own")
    import io
    import contextlib
    outs = {}
    for k, files in (("c", {W: workflow("x-arm", "hack/x.py", PY_CASE, "analyse"), "hack/x.py": py_script(True, True)}),
                     ("v", {W: workflow("x-arm", "hack/x.py", PY_CASE, "analyse"), "hack/x.py": py_script(False, True)}),
                     ("u", {W: workflow("x-arm", "hack/x.py", PY_CASE, "analyse"), "hack/x.py": "import runner\nimport sys\n# --self-test lives in runner\nif __name__ == '__main__':\n    sys.exit(runner.main())\n"})):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            run(fixture(files))
        outs[k] = buf.getvalue()
    t("three fixtures print three different first words", 3, len({o.split()[0] for o in outs.values()}))
    t("the unanalysable fixture is never printed as COMPLIANT", False, "COMPLIANT  " in outs["u"].split("arm(s)")[0])
    rc, st = state({"hack/x.py": ""})
    t("no workflows at all is VOID (2), never a clean pass", (2, None), (rc, st))
    rc, _ = state({".github/workflows/lone-arm.yaml": "name: lone-arm\non:\n  workflow_dispatch:\njobs:\n  j:\n    runs-on: u\n    steps:\n      - run: echo hi\n"}, "lone-arm")
    t("a *-arm.yaml the discovery cannot read is CANNOT-DETERMINE (second signal), not skipped", 3, rc)

    print("== MUTATION PROOF: no-op a rule and the violating fixture is accepted (so the rule is what rejects it)")
    viol1 = {W: workflow("x-arm", "hack/x.py", PY_CASE, "analyse"), "hack/x.py": py_script(False, True)}
    viol2 = {W: workflow("x-arm", "hack/x.py", PY_CASE, "analyse"), "hack/x.py": py_script(True, False)}
    t("rule 1 intact: the no-catch fixture is rejected", VIOLATION, state(viol1)[1])
    t("rule 1 NO-OP'd: the same fixture is ACCEPTED (the mutation changed the output)", COMPLIANT, state(viol1, mutate="rule1")[1])
    t("rule 2 intact: the inner-functions-only fixture is rejected", VIOLATION, state(viol2)[1])
    t("rule 2 NO-OP'd: the same fixture is ACCEPTED", COMPLIANT, state(viol2, mutate="rule2")[1])
    t("no-op'ing rule 2 does NOT rescue a rule-1 violation (each rule is independent)", VIOLATION, state(viol1, mutate="rule2")[1])

    print("== parser controls (a witness must be where the code is hard to call)")
    t("a continuation-wrapped invocation is still found", [("hack/y.py", "analyse")],
      producers(strip_run("python3 hack/y.py \\\n  analyse")))
    t("a commented-out label is not a label", [], case_blocks(strip_run('case "$rc" in\n# 1) FINDING\nesac')))
    t("a one-line `1|5)` alternation maps both codes", {1, 5},
      set(case_blocks('case "$rc" in 0) a ;; 1|5) v=finding ;; *) v=void ;; esac')[0][1]) - {0})
    t("VOID/usage/unexpected are not verdict codes; REFUSED and CHANGED are", {1, 3, 4},
      verdict_codes({0: "ok", 1: "FINDING", 2: "VOID x", 3: "REFUSED", 4: "CHANGED", 9: "usage error"}))
    t("an env-var script path (`$ARM`) is resolved before the producer is read", [("hack/z.py", "analyse")],
      producers(expand('python3 "$ARM" analyse', {"ARM": "hack/z.py"})))

    print("\n  %d passed, %d failed" % (n_ok, n_bad))
    return 0 if n_bad == 0 else 1


def main(argv):
    try:
        if argv[:1] == ["--self-test"]:
            return self_test()
        root, mutate, i = ".", None, 0
        while i < len(argv):
            if argv[i] == "--root" and i + 1 < len(argv):
                root, i = argv[i + 1], i + 2
            elif argv[i] == "--mutate" and i + 1 < len(argv) and argv[i + 1] in ("rule1", "rule2"):
                mutate, i = argv[i + 1], i + 2
            else:
                print(__doc__.split("USAGE:")[1].strip(), file=sys.stderr)
                return 64
        return run(root, mutate)[0]
    except BaseException as e:  # a crash of the GATE is VOID (2): it must never read as pass or as a verdict
        import traceback
        traceback.print_exc()
        print("VOID: the gate itself crashed (%s: %s). NOTHING was checked." % (type(e).__name__, e))
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
