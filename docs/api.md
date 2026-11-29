---
type: API
title: openstack-nova-operator-kog — API
description: The contract this blueprint exposes — the CompositionDefinition that registers it, the generated OpenstackNovaOperatorKog Composition CRD and how its GVK is derived, and the per-resource Nova CRD kinds (Instance, ComputeFlavor, ...) with their Configuration objects.
resource: oci://ghcr.io/krateo-blueprints/charts/openstack-nova-operator-kog
tags: [api, compositiondefinition, crd, instance, restdefinition]
timestamp: 2026-08-11T00:00:00Z
---

# API

This blueprint has two API surfaces: the **Composition** surface (how Krateo installs
the chart) and the **generated Nova** surface (the CRDs oasgen-provider derives from
the chart's `RestDefinition`s).

## The `CompositionDefinition` (registration)

`chart/compositiondefinition.yaml` registers the blueprint with Krateo. It is a
`core.krateo.io/v1alpha1` `CompositionDefinition` pointing at the published chart:

```yaml
apiVersion: core.krateo.io/v1alpha1
kind: CompositionDefinition
metadata:
  name: openstack-nova-operator-kog
  namespace: krateo-system
spec:
  chart:
    url: oci://ghcr.io/krateo-blueprints/charts/openstack-nova-operator-kog
    version: "0.1.0"
```

| field | meaning |
|---|---|
| `spec.chart.url` | the OCI location of the packaged chart. Resolves only once a release workflow has pushed the chart to the `charts/` namespace. |
| `spec.chart.version` | the published chart version; must match a released `Chart.yaml` `version`. |

## The generated `OpenstackNovaOperatorKog` CRD

Applying the `CompositionDefinition` makes core-provider generate a Composition CRD
from the chart's `values.schema.json`. The GVK is derived as:

- **group** — `composition.krateo.io`
- **version** — `"v"` + the **full** chart version with dots replaced by dashes
  (`"v" + strings.ReplaceAll(chartVersion, ".", "-")`). Note this includes the
  patch: chart `0.1.3` → `v0-1-3`, and a patch bump therefore changes the served
  apiVersion. Stale versions are pruned once no Composition still uses them, so an
  older apiVersion will not stay addressable as a fallback.
- **kind** — PascalCase of the CompositionDefinition `metadata.name`:
  `openstack-nova-operator-kog` → `OpenstackNovaOperatorKog`

A CR of that kind carries the chart's values as its spec. **No literal apiVersion is
correct here**: `chart/Chart.yaml` carries `version: CHART_VERSION`, substituted at
release time, so at no commit in this repo does a correct literal exist to write.
Substitute the value you read back:

> **Do not hardcode this version — read it off the object, and treat it as served only when `Ready` is `True`.** Verified by the core-provider session on 2026-11-10: those status fields name the CRD the apiserver **accepted**, not one it is **serving**. `RefreshCompositionDefinitionStatus` (`helpers/status/status.go:68-79`) writes them, and the code says so itself at `compositiondefinitions.go:1252-1260` ([#269](https://github.com/krateo-platformops/core-provider/issues/269)) — those fields "were correct before this change and the API they name could still 404". What makes "the API answers" true is the **`Ready=True`/`Available` gate on `crdclient.IsReady(crd)`** (Established), present from `2.13.46` and so in the `.68`/`.71` this page prefers. **The window I worried about does not exist:** during a bump `Observe` returns before the refresh, so the fields keep naming the previous, still-created GVK rather than an intended-but-uncreated one. core-provider
> publishes the GVK it actually created on the CompositionDefinition's status:
>
> ```bash
> # Wait on the CONDITION first: an unresolvable chart sets Ready=False with
> # reason Unavailable and the registry error in the message, so this fails
> # fast and says why. Polling for a non-empty field explains nothing.
> kubectl wait compositiondefinition/openstack-nova-operator-kog -n krateo-system \
>   --for=condition=Ready --timeout=300s
> ```
>
> **`Ready=False` with reason `Unavailable` HAS TWO CAUSES AND THE SIGNAL CANNOT
> TELL YOU WHICH.** The comment above names one — an unresolvable chart, which is
> terminal and worth failing fast on. The other is transient and has nothing to do
> with your composition: during a **core-provider rollout** chart-inspector refuses
> connections despite running two replicas, so every composition whose reconcile
> lands in that window flips to `Ready=False`/`Unavailable` for about **35 seconds**
> and recovers on its own
> ([core-provider#577](https://github.com/krateo-platformops/core-provider/issues/577),
> open; the installer session measured **52 of 90** compositions affected on one
> cluster on 2026-11-17).
>
> Same condition, same reason string, opposite meanings. So `kubectl wait` with a
> timeout is right and **a single `kubectl get -o jsonpath` of that condition is
> not**: sampled once inside the window it reports a healthy composition as broken,
> and the registry error the comment promises will not be in the message, because
> there is no registry error. Keep the `wait` — it polls, which is what makes it
> survive a roll — and read the message, not only the status, when it does fail.
>
> This repo's smoke job is unaffected, and not by luck: it never gates on a
> CompositionDefinition's `Ready` at all, because core-provider#269 had already
> shown `Ready` cannot distinguish a CRD the apiserver *accepted* from one it is
> *serving*. It polls `.status.resource`, then gates on the CRD's own
> `Established`, then on discovery actually serving the kind.
>
>
> **`Ready`/`Available` on a CompositionDefinition did NOT mean the generated CRD
> answers — BELOW 2.13.46. At our documented floor and above, it is gated.**
> Measured in `internal/controllers/compositiondefinitions/compositiondefinitions.go`,
> with `rtv1.Available()` in the same file as the control so a zero is an answer
> rather than a failed read:
>
> ```
> tag        crdclient.IsReady(crd)     rtv1.Available()  (control)
> 2.13.44              0                        1
> 2.13.45              0                        1
> 2.13.46              1                        1
> ```
>
> At 2.13.46 this sits immediately before `SetConditions(Available())`:
>
> ```go
> if !crdclient.IsReady(crd) {
>     cr.SetConditions(rtv1.Creating().
>         WithMessage("crd for '…' is accepted but not yet Established"))
>     return
> }
> ```
>
> It arrived in `5830e94` — **the same commit as the drain-wait RBAC fix**, which
> is why both of this chart's 2.13.46 floor reasons land on one tag.
>
> An earlier version of this note claimed `IsReady` had "zero callers". That
> citation was wrong twice over and is corrected here: it counted the wrong call
> site (`crd.go`'s install/update watchers, which exist at every tag and were
> never what #269 was about), and the issue's own evidence —
> `deployment.go:85:// if IsReady(dep) {` — is a commented reference to a
> **different** `IsReady` taking a `*appsv1.Deployment`. The defect was real
> below .46; only the evidence was mismatched.
>
> **So on a pin at or above 2.13.46 you do not need this gate for first install.**
>
> **And that holds at every tag since.** The core-provider session walked
> `2.13.44`–`2.13.80` with a go/ast probe: `crdclient.IsReady` is absent at `.44`
> and `.45` — which reproduces the 0/0/1 we recorded, and is the probe's own
> calibration — then present in all 35 tags from `.46` to `.80`, sitting in
> `Observe` exactly 12 lines before `SetConditions(rtv1.Available())` at every
> one of them, with exactly one call of each per tag. So the `.46` pin in
> `smoke.yaml` and `released.yaml` still means what it says.
>
> **These measurements are of each tag's SOURCE. Tagged and released are
> different claims, and a source-level probe cannot tell them apart.** The probe
> reads `git show <tag>:<file>`, which answers whatever is in git whether or not
> the images were ever built and pushed. When these measurements were taken,
> `2.13.80`'s release workflow was still running and its artifacts had not been
> checked — so the upper end of the range was measured but **not installable**.
> The core-provider session flagged that limit on its own measurement before this
> page could print it wrong, and has since confirmed `2.13.80` **is** released:
> the workflow completed, the three images on ghcr carry revision `98e967c5`
> (`2.13.79` carries `55f23ff9`) and the three charts are at `2.13.80`, whose only
> change from `.79` is a logging fix. **Keep the distinction when reading any
> future row here**: a tag existing in git is not a version you can run.
> It still costs nothing, and the real reason to keep it is below:
>
> ```bash
> kubectl wait --for=condition=Established \
>   crd/$(kubectl get compositiondefinition openstack-nova-operator-kog \
>           -n krateo-system -o jsonpath='{.status.resource}').composition.krateo.io \
>   --timeout=300s
> ```
>
> **THE HAZARD THAT SURVIVES THE .46 FIX IS AN UPGRADE, AND `Established` CANNOT
> COVER IT.** On the update path the gate is *vacuous*: the CRD already exists,
> so `Established` is already `True` and never goes back to `False` across a
> version bump — it returns immediately and attests nothing.
> core-provider's own comment says exactly this, and the fix is a different
> predicate, `servesVersion`, which **first appears in 2.13.63**. Before that, a
> CRD version bump passes a gate that cannot fail.
>
> Earlier versions of this page said "between 2.13.60 and 2.13.65" from two
> measurements of ours — absent at `.60`, present at `.65`. That bracketed the
> truth without naming it. The core-provider session has since walked every tag
> from `2.13.44` to `2.13.81` with a **go/ast probe rather than grep**, recording
> which function each call sits in: absent through `.62`, present from `.63`, as
> `servesVersion(gvr.Version)` passed as the watcher predicate in
> `ApplyOrUpdateCRD` at line 280 at every tag `.63`–`.81`.
>
> **And it is consulted, not merely present** — a distinction worth insisting on,
> since presence is the cheaper thing to measure and the two get conflated. The
> branch runs after `kube.Apply` of a CRD that already existed and was mutated
> (a version appended, or a column backfilled); an unmutated CRD returns earlier,
> so no wait is needed there, and the create path keeps `IsReady` deliberately.
> The surrounding 61 lines are byte-identical by md5 from `.63` to `.80`, so the
> branch has not moved (source again — see the tagged-versus-released note above;
> `.80`'s artifacts have since been verified). Stated scope, theirs: branch structure and position after
> `Apply` were read, not runtime behaviour at each tag.
>
> This matters here specifically because oasgen-provider 0.53.0 carries
> `feat(restdefinition): re-render a CRD when the generator that made it was
> upgraded` (#460), so a provider bump *is* an update-path event. If you are
> bumping, check the version is actually **served**, not merely Established:
>
> ```bash
> kubectl get crd "$CRD" -o jsonpath='{range .spec.versions[*]}{.name}{"="}{.served}{"\n"}{end}'
> ```
>
> On core-provider ≥ 2.13.63 the update path waits until the version is actually
> served, so this check has a truthful answer to read rather than an
> `Established` that cannot fail (`a3b1956`, `crd.go:265`). That is the reason to
> prefer **2.13.68 or 2.13.71** over the 2.13.46 floor: .46 fixes first install,
> not upgrade.
>
> **NOT "or later", and this page used to say exactly that.** A floor is a claim
> about every version above it, and that set grew two members this page would not
> have wanted:
>
> | version | why it matters |
> |---|---|
> | **2.13.77** | **Avoid. Go straight to `2.13.78` or later if you go past `.71` at all.** It moves every local composition controller into core-provider's own namespace ([#313](https://github.com/krateo-platformops/core-provider/issues/313)) and **that migration is one-way** — dropping back below `.77` afterwards means deleting the moved Deployments by hand. It *also* tried, on undeploy, to delete a **retired** controller's authn `clientconfig` Secret (`cdc-<ns>-<sa>-clientconfig`) **without the RBAC to do so**, which **wedged retirements and definition deletes** ([#416](https://github.com/krateo-platformops/core-provider/issues/416)); `2.13.78` stopped touching it. **Corrected 2026-11-10 by the authn session: an earlier version of this row said `.77` *deleted* that Secret.** It did not — the delete failed for lack of permission, so the symptom is a stuck undeploy, not a controller losing its credential. The blast radius is per-controller: only the retired controller's `cdc-<ns>-<sa>` mapping and Secret are named, and since authn 0.40.0 the Secret is owned by its mapping and garbage-collected with it, so nothing needs delete rights on Secrets. Even had one been deleted, a **live** controller recovers by itself — its next `/serviceaccount/login` re-mints and writes it synchronously. **What this row does NOT claim:** that an undeploy already wedged under `.77` resumes on its own after upgrading to `.78`. That is core-provider's to confirm and **remains unclaimed by them too**: by code, a `.77` undeploy wedged on the forbidden delete returned the error and was **requeued**, so each retry after the roll runs `.78`'s path without that delete — making it **expected by code (the error is requeued, not recorded terminally) and not observed on a wedged object**. They also note they did not re-verify authn's half of this row. |
> | `2.13.72`–`2.13.76` | **Unaudited for regressions** the way `.64`/`.65` were checked. Not known-bad; not known-good. The three properties this page actually relies on **have** been measured in the *source* of `.72`–`.81`, so this means "nobody has looked for anything else", not "nobody has looked". |
> | `2.13.79`–`2.13.81` | Released. `.79` adds opt-in delegation, a node-local OTLP default and [#414](https://github.com/krateo-platformops/core-provider/issues/414) dry run; `.80` is a logging fix; `.81` bounds helm operations at 15m per hook ([#410](https://github.com/krateo-platformops/core-provider/issues/410)) and sweeps the Delete-path RBAC. **That sweep is NOT bindings-only — and my saying so was an error I imported from a mention count rather than a scope read — but it is still not related to the `.77` Secret story above**, which is worth saying because the two read as adjacent: confirmed from source at `2.13.80` and `main` by the core-provider session, [#414](https://github.com/krateo-platformops/core-provider/issues/414) deletes only RoleBindings and ClusterRoleBindings whose subjects are all ServiceAccounts, plus unreferenced non-Helm Roles, and [#426](https://github.com/krateo-platformops/core-provider/issues/426) adds that same sweep to the Delete path. **Corrected 2026-11-10 by the core-provider session, who named their own phrasing as the source:** `RemoveDanglingControllerBindings` (`tools/deploy/danglingrbac.go:195-249`, same code at `.79`–`.82`) deletes the dangling RoleBindings/ClusterRoleBindings **and then, for each Role or ClusterRole one of them referenced, deletes that role too** when no remaining binding references it and it carries no helm release annotation. Accurate form: **"dangling controller bindings, and the roles only they referenced — never Secrets, never authn mappings"**. **And it removes nothing by default:** deletion requires `danglingControllerRBAC.remove` to be true, and the chart ships `false`, which only logs a dry run. **Confirmed at the `2.13.81` tag itself** by the core-provider session (`git show 2.13.81:…`, not `.80` and not `main`): `danglingrbac.go` has exactly two `Delete` calls — one on RoleBindings/ClusterRoleBindings, one on Roles/ClusterRoles that no remaining binding references and Helm does not own — and the subject filter admits a binding only when **every** subject is a ServiceAccount. Mentions of `secret|authn|serviceaccountmapping` in those files: **0** — and the control I previously quoted for that zero is **withdrawn by its author**: `rolebinding` counting 10 was a *mention* count, not a proof of scope. The zero stands on the code read above, not on that ratio. And for the `.77` hazard specifically, lines mentioning both `clientconfig` and `Delete` number **1** at `.81` — a comment reading `// NOT deleted here: authn's clientconfig Secret for this identity` — against **4** at `.77`, which had the delete. That contrast is the control that makes the 1 readable.

> **But the Delete path is not only the sweep, and this is the distinction to carry away.** Undeploy *does* delete the controller's authn **mapping**, via `deleteAuthnServiceAccountMapping` — deliberately **in every version since tag `2.3.0`** — the core-provider session placed it: present at `2.3.0`, absent at `2.2.0`, called unconditionally from undeploy (`deploy.go:739-741` as of `.82`), and a no-op when the mapping or the authn CRD is absent — and **not** as part of #414's sweep. authn's `clientconfig` Secret then disappears **by garbage collection**, through the ownerReference authn 0.40.0 puts on it. **That half is authn's claim, not core-provider's**, who state they have not verified it. So "core-provider does not delete the Secret" is true and is not the same as "nothing removes it": the mapping is removed on purpose and the Secret follows. #416 was never about that path — it was `.77` reaching for the Secret *directly*, without the rights to do it.

> **Tags above `.71` are logged with their dates below rather than ranked**, because this page's preference does not depend on which is newest and the superlative does not survive an afternoon (it went stale twice on 2026-11-10 — see the snapshot table). The `.68`/`.71` preference is unchanged: nothing above has been audited for the three properties this page rests on. The core-provider session reports the three properties unchanged through `.81` and **declines to recommend any of them over `.68`/`.71`**, on the explicit ground that "runs on one cluster" is not the property this table rests on. This page keeps the `.68`/`.71` preference. |
>
> **This page no longer says which tag is newest, and the reason is that the
> sentence rotted twice in one day.** It said `.81` at 12:xx, `.82` by 15:xx, and
> `.83` was published before 18:00 — so two present-tense claims about "newest"
> were simultaneously on this page and both were false. That is not a pace
> problem to be fixed by editing faster; a present-tense superlative about a
> moving registry is a claim this page cannot keep. **What the page relies on is
> the `.68`/`.71` preference and the three properties behind it, neither of which
> moves when upstream tags.** Observations below are dated snapshots, not
> assertions about now.
>
> | observed (2026-11-10) | tags | newest | note |
> |---|---|---|---|
> | ~12:00 | 88 | `2.13.81` | first probe of this run |
> | ~15:00 | 89 | `2.13.82` | `.82`'s only sweep change is a tighter subject check ([#433](https://github.com/krateo-platformops/core-provider/issues/433)) |
> | ~18:00 | 90 | `2.13.83` | **drops composition `status.lastReconcileTime`** ([#439](https://github.com/krateo-platformops/core-provider/issues/439)) |
>
> **`.83` dropping `status.lastReconcileTime` is the only one of the three that
> could break a runbook**, so it is measured rather than noted: nothing in this
> repository reads that field. `grep -rn lastReconcileTime` over every `.md`,
> `.yaml`, `.yml`, `.sh`, `.py` and `.json` returns **no matches**, with controls
> that must match — `status.server` and `ComputeFlavor` both found. The
> composition status fields this repo does gate on are `status.resource`,
> `status.apiVersion`, `status.kind`, `status.server`, `status.generatorBuild`
> and `status.conditions`. A runbook reading a
> dropped field fails in the reassuring direction — empty reads as "not
> reconciled yet" — which is why this is asserted and not assumed.
>
> **`status.observedGeneration` is deliberately NOT in that list, and must not be added
> as a readiness gate.** This repo does not gate on it: measured on `main`, whole-tree,
> the string appears only in `docs/api.md`, `docs/configuration.md`, `docs/release.md`
> and one comment in `hack/probe-590-restart.sh` -- no workflow, no chart template, no
> script -- while the two controls (`generatorBuild`, `status.server`) do appear in
> workflows and templates (issue #309). More importantly, **nothing stamps it on an oasgen-generated CR** (census below). The field
> is in the generated schema from `0.53.0` (the plumbing bump v1.14.2 -> v1.27.0) but is
> schema-only, so a gate such as `.status.observedGeneration == .metadata.generation`
> compares against an absent field: no error, silently never equal, never fires, and
> nothing says why. Same class as a declared field the vendor omits.
>
> *Attribution:*
>
> - **Measured here:** the local grep above, and the negative arm of the stamping
  behaviour (run `46318989206`, recorded in the sub-bullets below). Nothing else.
> - **Third-hand, not verified here:** a cluster census of oasgen-generated CRs found
>   **439 status samples across 23 kinds, none carrying the `observedGeneration` key**.
>   The azuredevops-provider-kog fleet measured it; the github-provider-kog session
>   relayed it to us. We have not re-run it, and it is a census of those fleets' kinds,
>   not of this chart's.
> - **Verified here (opened the commit):** oasgen-provider PR #1003 is merged to `main` as
>   `71bf0ecb1c2629239957b5b09e014e6fe84c866c`, committed 2026-11-29T20:46:06Z, subject
>   "feat(rdc): stamp status.observedGeneration on a converged observe pass (issue 466)
>   (#1003)". **It is in the `1.3.0` tag, and in no earlier release.** *Tagged is not installable:* as of 2026-11-29 ~22:05Z the published `1.3.0` charts did not pull (see the `1.3.0` row in `docs/configuration.md`), so nothing here says `1.3.0` is available to run.
>   - **Verified here, 2026-11-29:** the `1.3.0` tag exists: commit `45407236f065`, cut
>     2026-11-29T21:32:05Z, subject "docs(log): cut the 1.3.0 section and move the README
>     pin (#1004)". Comparing `71bf0ecb1c2` against `1.3.0` gave `behind_by=1, ahead_by=0`
>     (#1003 is an ancestor of the tag). Control: the same comparison against `1.2.0` gave
>     `ahead_by=2` (#1003 is not in it), so the check discriminates.
>   - **Bound:** releases **before `1.3.0`** leave the field unstamped. **`1.2.0` (cut
>     19:05:26Z, before the 20:46:06Z merge) is the newest release that does.** It was the
>     latest release when #1003 merged, so for about 2.5 hours "the latest release" and "the
>     release with #1003" were different things.
>   - **Dated record, kept as measured then (superseded above, not erased):** the `1.3.0`
>     tag returned 404 at 2026-11-29 ~20:53Z (the `1.1.0` tag resolved, as control). That
>     was true at that time and is no longer; the tag appeared at 21:32:05Z.
>   - **Only the NEGATIVE half of the stamping behaviour is measured here; the POSITIVE
    half is not, and cannot be by this repo's harness.** The expected shape
    (peer-reported) is: present on a **converged** observe pass; still absent on a CR
    that never converged, on one whose last converged Observe predates its last
    generation change, and on one younger than a single resync. This repo's harness
    installs against an unroutable endpoint, so **no CR here ever converges**: we can
    observe the absent cases and structurally cannot observe the present one. That
    is a limit of our instrument, not an unmeasured oversight, and it is why the arm
    below exists. That the field IS stamped on a converged pass remains upstream's
    claim (#1003), unmeasured here.
  - **Measured here (negative arm), 2026-11-29:** the dispatch-only
    `.github/workflows/observed-generation-arm.yaml` + `hack/probe-observed-generation.sh`
    (#320), run `46318989206` on `main` at `4f2e0d3`, conclusion success, at
    oasgen-provider `1.3.0`. Verdict `0 ALL-ABSENT(12)`: `status.observedGeneration`
    **absent on all six Kinds at two reading instants 300s apart** (six Kinds x two
    instants), with no stamp and no literal `0` (classified separately; either would
    have failed the run). The version is proven from the cluster, not the dispatch
    input: the log carries `OASGEN-VERSION-PROVEN: oasgen-provider-1.3.0` and the
    controller's startup log reads `"build":"1.3.0-45407236f06520234c44b649f9b3f042ec912130"`,
    whose commit prefix `45407236f065` is the `1.3.0` tag verified above to contain #1003.
    Kinds were checked against the cluster's RestDefinitions and matched, so nothing was
    silently narrowed; `ComputeVolumeAttachment` is excluded (ships `enabled: false`, no
    CRD). The measured resync is 180s (`"resyncInterval":180000000000` in the startup
    log), shorter than the 300s window.
  - **Why this is a measurement and not a coincidence:** the `has("conditions")` control
    does double duty. It proves the read worked **and** that a status write actually
    happened (conditions appeared about a second after apply). Had the convergence gate
    been wrong and the stamp unconditional, it would have ridden along in that same
    status write. So "conditions present, `observedGeneration` absent" is the
    discriminating observation, not merely an absence. `has("conditions")` was true on
    every CR.
  - **A limit on a claim we did not make (not a hole in the one we did):** we did not
    count observe passes between t0 and t1, and did not prove one occurred there. At the
    default log level only startup lines were visible. That matters only for a *different,
    weaker* proposition, that the gate *keeps* holding over time. The claim made here is
    that the gate exists, and the discriminating observation is within a **single** pass:
    the status write that produced `conditions` is the same write an unconditional stamp
    would have ridden along in. One pass establishes it, so the result is not provisional.
    (This reasoning is the upstream maintainers'; we accepted it.)
    The t1 reading 300s later is reported as "still absent", with the resync measured at 180s.
  - **Two distinct failure modes, not six samples of one (measured here, by a separate
    read from the `has("conditions")` control):** `Ready` is present on all six Kinds,
    and the raw conditions from the same run split as follows.

    | Kind | `Ready` | reason |
    |---|---|---|
    | `Instance`, `ComputeFlavor`, `ComputeServerGroup`, `ComputeAggregate` | present, `False` | `CreateOutcomeUnknown` |
    | `ComputeKeypair`, `ComputeQuota` | present, `Unknown` | `ObserveFailed` |

    All six also carry `Synced: False` / `ReconcileError`. The two `Unknown`s are
    deliberate and carry a reason; they are not an apiserver default for an unwritten
    condition. Four fail after attempting a create, two fail at Observe itself. So the
    ALL-ABSENT reading spans two code paths: a gate wrong in only one of them could have
    been missed by a single-mode sample. Note `has("conditions")` being true does not by
    itself imply a `Ready` condition exists; the control proved conditions exist, and this
    separate extraction proves `Ready` is among them.
- **Verified here (opened the file):** Composition CRs are a different population
>   from the oasgen-generated CRs this page is about, and they do get the field:
>   `statusprojection.SetObservedGeneration(mg)` is called at
>   `go/composition-dynamic-controller/internal/composition/support.go:389` in
>   `krateo-platformops/core-provider` (739 lines; `main` at
>   `b82718f5ac69f6c32b3c61aa9740e1c1281a64f6` when read). So "nothing stamps it" is scoped
>   to oasgen-generated CRs, not to Krateo in general. Untested explanation for why this
>   does not conflict with the census: its samples may all be oasgen-generated CRs. We
>   have not checked that.
>
> *Citing Krateo source:* a component's name is often an archived repository while the live
> code sits in a monorepo (`rest-dynamic-controller` now lives inside oasgen-provider).
> Before citing any `krateo-platformops/<component>` path, check `archived` and
> `pushed_at`; an archive serves content happily and a frozen file reads like a current one.
>
> *Correction:* an earlier version of this paragraph carried a source-level premise
> about the runtime library from the oasgen-provider maintainers. They withdrew it, so
> it has been removed and is not evidence for anything above. The recommendation does not
> rest on it.
>
> Note the registry path: a first probe of the dead org — the same name
> with the hyphen removed — answered with 118 tags topping out at `1.0.1` and no
> `2.13.x` at all, which reads exactly like "those versions do not exist". The
> dead org returns **more** tags than the live one, so volume is not evidence of
> being the right repository. Always probe the hyphenated path CI itself uses.
>
> This paragraph cannot name that org, and the reason is the second half of the
> lesson. `lint-docs` (org-level,
> `krateo-platformops/.github/.github/workflows/lint-docs.yaml@main`) bans the
> dead org's name as a literal in any doc, and it **failed this very commit** —
> a guard cannot distinguish documenting a trap from falling into it, and
> should not try. So the repository already held a guard against the exact
> mistake above. It did not help, because it gates committed files and the
> mistake was an ad-hoc `curl` in a shell. **A guard protects the artifact, not
> the operator**; the measurement that goes into a doc is made before the doc
> exists.
>
> **Past `.81`, property 3 must be re-measured before it is relied on:**
> `childhealth.go` changed on `main` in
> [#428](https://github.com/krateo-platformops/core-provider/issues/428) and
> [#432](https://github.com/krateo-platformops/core-provider/issues/432), both
> landing *after* `.81`. The byte-identical finding below is a statement about
> `.71` vs the `55f23ff` snapshot, not about whatever `main` is now.
>
> Reported by the core-provider session on 2026-11-10, measured at
> `kp/main 55f23ff`. The parts this page relies on are **unchanged**: the reason
> classification in `childhealth.go` is byte-identical between `2.13.71` and
> `main` — with a control, because an empty diff is also what a broken instrument
> produces: the same command reports 231 added and 16 removed lines between
> `2.13.60` and `2.13.71`. `servesVersion` is still present (4 non-test
> references at `main`).
>
> This is the same defect as oasgen-provider#314 for RestDefinitions, in a
> different component: a readiness signal that attests the write rather than the
> service. For a Composition *instance* the distinction IS carried — gate on
> `.status.conditions[Ready].reason`, where `ZeroEvidence` (`Status: Unknown`)
> means "not evaluated" and cannot be mistaken for healthy.
>
> ```bash
> kubectl get compositiondefinition openstack-nova-operator-kog -n krateo-system \
>   -o jsonpath='{.status.apiVersion}'   # e.g. v0-1-3 for chart 0.1.3
> kubectl get compositiondefinition openstack-nova-operator-kog -n krateo-system \
>   -o jsonpath='{.status.kind}'         # served too - no need to read the CRD
> kubectl get compositiondefinition openstack-nova-operator-kog -n krateo-system \
>   -o jsonpath='{.status.resource}'     # the plural, which you cannot reliably compute
> ```
>
> The plural genuinely is not derivable: core-provider resolves it through
> `plumbing/kubeutil/plurals`, not a string rule. One counterexample is enough
> to show why `strings.ToLower(kind)+"s"` is a guess rather than a rule — a
> kind like `Kaas` pluralises to `kaas`, not `kaass` — and a wrong plural
> fails silently, by matching nothing, rather than by erroring.
>
> These fields are populated once the CompositionDefinition reconciles
> successfully; they are absent while the Composition CRD does not yet exist.

```yaml
apiVersion: composition.krateo.io/<APIVERSION>   # substitute, do not hardcode
kind: OpenstackNovaOperatorKog
metadata:
  name: openstack-nova-operator-kog
  namespace: openstack
spec:
  nova:
    enabled: true
    upstreamUrl: https://compute.gra11.cloud.ovh.net/v2.1/<projectId>
  restdefinitions:
    server:
      enabled: true
    flavor:
      enabled: true
    keypair:
      enabled: false
    server_group:
      enabled: false
    aggregate:
      enabled: false
    quota:
      enabled: false
```

The full spec schema is `chart/values.schema.json`, documented field by field in
[configuration](./configuration.md). Applying this CR installs the operator packaging
(the toggled RestDefinitions); it does not create individual Nova resources.

## The generated Nova CRDs

Each enabled `restdefinitions.<name>` block produces a `RestDefinition`
(`ogen.krateo.io/v1alpha1`) that oasgen-provider turns into a CRD in group
`nova.openstack.krateo.io`. **The resource CRDs are served at `v2-1`, derived
from the OAS `info.version`; only the `<Kind>Configuration` halves are
`v1alpha1`.** An earlier version of this line said `v1alpha1` for both, which
would send a reader to a version the API server does not serve for these kinds
-- measured on 0.52.0, all twelve CRDs, in [configuration](./configuration.md):

| resource | Kind | Nova API |
|---|---|---|
| server | `Instance` | Servers (compute instances) |
| flavor | `ComputeFlavor` | Flavors |
| keypair | `ComputeKeypair` | Keypairs |
| server_group | `ComputeServerGroup` | Server Groups |
| aggregate | `ComputeAggregate` | Host Aggregates |
| quota | `ComputeQuota` | Quota Sets (Nova admin-only; 403 on a project-scoped credential) |

### Authentication: the `<Kind>Configuration` object

Because each OAS declares an `apiKey` security scheme (`in: header`,
`name: X-Auth-Token`), oasgen-provider also generates a companion
`<Kind>Configuration` CRD per resource (`InstanceConfiguration`,
`ComputeFlavorConfiguration`, ...). It carries the Keystone token reference; a
resource CR points at it via `spec.configurationRef`:

```yaml
apiVersion: nova.openstack.krateo.io/v1alpha1
kind: InstanceConfiguration
metadata:
  name: nova-config
  namespace: krateo-system
spec:
  authentication:
    apiKey:
      tokenRef:
        name: nova-token
        namespace: krateo-system
        key: token
      header: X-Auth-Token
```

### An `Instance` CR

The request body is envelope-wrapped, so the spec has a `server` block (hence the kind
is `Instance`, not `Server`):

```yaml
apiVersion: nova.openstack.krateo.io/v2-1
kind: Instance
metadata:
  name: kog-demo-1
  namespace: krateo-system
spec:
  configurationRef:
    name: nova-config
    namespace: krateo-system
  server:
    name: kog-demo-1
    flavorRef: "b2-7"
    imageRef: "00000000-0000-0000-0000-000000000000"
    networks:
      - uuid: "00000000-0000-0000-0000-000000000000"
```

Worked CRs for every kind live in `chart/samples/` (`nova-auth.yaml`,
`test-server.yaml`, `extra-resources.yaml`); see [examples](./examples.md).
