<p align="center">
  <img src="docs/krateo-loves-nova.png" alt="Krateo loves OpenStack Nova" width="900"/>
</p>

# openstack-nova-operator-kog

## What is this

A Krateo Operator Generator (KOG) blueprint that turns OpenStack **Nova** compute
resources into native Kubernetes custom resources — validated against
[OVH Public Cloud](https://www.ovhcloud.com/en/public-cloud/) as the managed OpenStack
target.

`kubectl apply` an `Instance` CR → KOG's
[`oasgen-provider`](https://github.com/krateo-platformops/oasgen-provider) and
[`rest-dynamic-controller`](https://github.com/krateo-platformops/rest-dynamic-controller)
reconcile it into a real VM. The chart ships **no controller code of its own**: it
bundles a curated subset of the Nova OpenAPI (one file per resource under
`chart/assets/`) and, for each resource you toggle, emits a `RestDefinition` that KOG
turns into a CRD plus controller. The generated kinds are `Instance` (Servers),
`ComputeFlavor`, `ComputeKeypair`, `ComputeServerGroup`, `ComputeAggregate`, and
`ComputeQuota`.

Nova authenticates with a Keystone token in `X-Auth-Token`, and the OpenAPI subsets
declare exactly that as an `apiKey` security scheme. oasgen-provider (**>= 0.54.1**, see
[configuration](./docs/configuration.md)) turns
it into `spec.authentication.apiKey.{tokenRef,header}` on the generated
`<Kind>Configuration` CRD, and rest-dynamic-controller sets the header on every
request. The controllers therefore call Nova **directly** — there is no proxy in the
request path. See [docs/architecture.md](docs/architecture.md).

<!-- THE MACHINE-READABLE FORM OF THIS REPOSITORY'S oasgen-provider FLOOR.
     Read by verify_provider_floor_declaration in scripts/validate.py, which
     requires exactly ONE such declaration, in the plain form `>= X.Y.Z`, and
     refuses a floor below 0.54.1. An `except` clause is not accepted: the floor
     is contiguous.

     WHY 0.54.1 AND NOT 0.52.0. All six of this chart's documents are apiKey.
       - 0.53.0 and 0.54.0 are BROKEN for apiKey: the provider's per-Secret RBAC
         (internal/tools/deploy/authsecretrbac.go) only knew basic.usernameRef,
         basic.passwordRef and bearer.tokenRef, and 0.53.0 removed the
         cluster-wide `secrets` read that had been covering the gap.
       - 0.52.0 worked ONLY because that cluster-wide read was still there. It
         was never correct on its own.
       - 0.54.1 is the first release that derives the apiKey paths itself, so
         every version at or above it reads the Secret through a properly scoped
         Role and needs no cluster-wide grant.
     So `>= 0.54.1` excludes 0.53.0 and 0.54.0 by being above them, and the old
     `>= 0.52.0 except 0.53.0, 0.54.0` form is retired. These readings are from
     upstream SOURCE at those tags, with the quoted lines and the two bounded
     gaps, in docs/configuration.md ("Why the floor is 0.54.1"). -->

**Minimum provider version:** `oasgen-provider >= 0.54.1`

## Install

KOG's `oasgen-provider` must already be in the cluster:

```bash
# SKIP both commands if oasgen-provider is already installed at a NEWER version
# than 0.98.0: it is cluster-scoped and shared, and re-running this would
# downgrade it for every other Krateo component. Match the installer's pin;
# never lower it.
helm upgrade --install oasgen-provider-crds \
  oci://ghcr.io/krateo-platformops/charts/oasgen-provider-crds \
  --version 0.98.0 -n krateo-system --create-namespace --wait
helm upgrade --install oasgen-provider \
  oci://ghcr.io/krateo-platformops/charts/oasgen-provider \
  --version 0.98.0 -n krateo-system --wait
```

> [!IMPORTANT]
> **If this cluster already runs Krateo, do not run the two commands above
> blind — check what is there first.** `restdefinitions.ogen.krateo.io` is
> cluster-scoped and singleton: one object per cluster, shared by every KOG in
> it, so `helm upgrade --install` of the provider is not a local act. A newer
> CRD is a superset of an older one — **39 field paths present at `0.74.0` and
> absent at `0.52.0`, and 0 the other way** (measured 2026-11-18) — so naming
> an older version can only lower it, and pruning is silent with a green apply.
>
> The commands above install `0.98.0`, which is what the Krateo installer at
> release `0.3.728` pins (read 2026-11-29), so on a platform cluster they change
> nothing. **If the provider is already installed at a NEWER version than
> `0.98.0`, skip this step**: it is cluster-scoped and shared, so naming `0.98.0`
> there downgrades it for every other Krateo component, and that is exactly as
> silent. The installer's pin is the number to match and never to lower; if it
> moves ahead of this page, it is this page that is stale. The one-command preflight, the
> measured list and the one thing about it that has NOT been measured are in
> [configuration](docs/configuration.md#installing-this-pin-onto-a-cluster-that-already-has-a-provider).
> On a cluster you created yourself moments ago there is nothing to check.
>
> **The snippet version and the floor are two different claims, deliberately.**
> The platform ships `0.98.0` (Krateo installer `0.3.728`, read 2026-11-29); the
> snippet above installs it, and the smoke `platform` arm exercises it alongside
> the `floor` arm. The floor below is the oldest provider this chart is correct
> on. A cluster already holding anything in the declared range is fine
> as it stands — the floor is a minimum, not a target.

> **Use the OCI charts, not `charts.krateo.io`.** That repo still serves
> oasgen-provider appVersion `0.10.0`, which predates `apiKey` support and will
> reject this chart's security scheme. `apiKey` arrived in **0.19.0**, but use
> **0.54.1 or later**. Four independent reasons, the highest governing: below **0.26.1**
> the verbose request dump wrote credential headers to pod logs in cleartext and
> `X-Auth-Token` is a credential header; below **0.50.0** a credentialed
> request's destination host was never validated; below **0.52.0** this
> chart's `ComputeQuota` generates three verbs that read a spec property the
> generator deleted (oasgen-provider#419); and below **0.54.1** the provider
> cannot read an apiKey Secret except through a cluster-wide `secrets` grant that
> 0.53.0 removed, so every kind this chart ships fails to reconcile on 0.53.0 and
> 0.54.0 ([configuration](./docs/configuration.md#why-the-floor-is-0541)).


Then install this chart, supplying the upstream Nova endpoint (required — the chart
hard-fails on an empty value):

```bash
# Discover the Nova URL + a Keystone token (OVH example)
export OS_AUTH_URL=https://auth.cloud.ovh.net/v3
export OS_USERNAME=... OS_PASSWORD=... OS_PROJECT_ID=... OS_REGION_NAME=GRA11
./scripts/get-token.sh --upstream
# NOVA_URL=https://compute.gra11.cloud.ovh.net/v2.1/<projectId>

helm install nova oci://ghcr.io/krateo-blueprints/charts/openstack-nova-operator-kog --version 0.1.13 \
  -n krateo-system --create-namespace \
  --set nova.url="$NOVA_URL"
```

> [!NOTE]
> **Install by OCI reference with an explicit `--version`, as above, and the
> portal Marketplace index does not come into it.** The index does serve the
> current chart: the index URL, its three entries for this chart and why
> `sources` is the load-bearing field are measured and recorded once, in
> [usage](docs/usage.md#install-the-chart). A second copy of that measurement
> lived here until 2026-11-18 — and both copies sat inside the code fence above,
> rendering as shell script with no callout, from #57 onward. One copy is
> enough, and `scripts/validate.py` now fails on the shape that hid them.

Or install it as a Krateo Composition — apply the `CompositionDefinition`
(`chart/compositiondefinition.yaml`) and drive it through an `OpenstackNovaOperatorKog` CR
(see [Examples](#examples)).

## Configure

Everything is `chart/values.yaml`, fully typed by `chart/values.schema.json`. The two
runtime inputs you always supply are `nova.url` (the region-specific Nova endpoint) and
a Keystone token stored in the `nova-token` Secret. Toggle which Nova resources are
exposed with `restdefinitions.<name>.enabled` (`server` and `flavor` on by default,
`quota` off). The whole surface is documented in
[docs/configuration.md](docs/configuration.md).

Keystone tokens expire (~1h on OVH). **Rotating that Secret is a secret-manager's
job** — point External Secrets Operator or Vault Agent at it. This chart ships no
refresh logic of its own; the Secret holds the raw token value only, so a rotation
path never has to know about HTTP framing.

You are responsible for keeping the Keystone token fresh (OVH default lifetime ~1h);
`./scripts/get-token.sh --secret | kubectl apply -f -` is the supported refresh path.

## Examples

- [examples/nova-composition](examples/nova-composition/README.md) — install the
  blueprint as a Krateo Composition (an `OpenstackNovaOperatorKog` CR).
- `chart/samples/` — worked CRs: `nova-auth.yaml` (the `apiKey` `InstanceConfiguration`),
  `test-server.yaml` (a sample `Instance`), `extra-resources.yaml`
  (`ComputeFlavor` / `ComputeKeypair` / `ComputeServerGroup` / `ComputeAggregate`).

```bash
./scripts/get-token.sh --secret | kubectl apply -f -
kubectl apply -f chart/samples/nova-auth.yaml
# edit chart/samples/test-server.yaml: flavorRef / imageRef / network UUID
kubectl apply -f chart/samples/test-server.yaml
kubectl -n krateo-system get instances.nova.openstack.krateo.io -w
```

## Ask an agent about this bundle (optional, not in the chart)

`kagent/` holds a [kagent](https://kagent.dev) `Agent` that answers questions about
this bundle's CRDs, samples and failure modes using the cluster's own state.

**It does not ship with the chart, and installing the chart does not give you one.**
It is a `kagent.dev/v1alpha2` resource you apply yourself, and it needs kagent in the
cluster plus a `ModelConfig` for whichever provider you use:

```bash
kubectl apply -f kagent/modelconfig-vertex-gemini.yaml   # edit projectID/location first
kubectl apply -f kagent/agent-nova-expert.yaml
kubectl -n kagent get agent nova-kog-expert
```

Install steps, the provider/secret matrix and the example questions are in
[kagent/README.md](kagent/README.md) — verified against kagent v0.9.6.

> [!NOTE]
> The Agent's own text states an `oasgen-provider` version (`>= 0.54.1` today).
> `scripts/validate.py` screens that it never drops **below the 0.26.1 hard
> security floor** — that screen exists *because* this file once advised
> `>= 0.20.0` — but it does **not** tie the number to the chart's current pin.
> So treat it as a floor claim, not a mirror of the pin: bumping the pin does
> not make this file fail CI. Update it in the same PR.

## Docs

Full documentation lives in [docs/](docs/):

- [docs/index.md](docs/index.md) — the map of the whole bundle.
- [docs/overview.md](docs/overview.md) — what the blueprint builds and the request flow.
- [docs/usage.md](docs/usage.md) — install, token, create Nova CRs, refresh the token.
- [docs/configuration.md](docs/configuration.md) — the whole values surface.
- [docs/api.md](docs/api.md) — the `CompositionDefinition` and the generated CRDs.
- [docs/examples.md](docs/examples.md) — the runnable examples and sample CRs.
- [docs/release.md](docs/release.md) — how a tag publishes the chart.
- [docs/architecture.md](docs/architecture.md) — diagram and the authentication design.
- [docs/quickstart.md](docs/quickstart.md) — the short path to a VM in Horizon.
- [docs/e2e.md](docs/e2e.md) — the full OVH Public Cloud walkthrough on `kind`.
- [docs/e2e-krateo-openstack.md](docs/e2e-krateo-openstack.md) — the same against a
  self-hosted [Krateo-blueprint](https://github.com/krateo-blueprints/krateo-openstack-blueprint)
  OpenStack, with screenshots.

## Develop & release

A single plain-SemVer tag (`X.Y.Z`, no `v` prefix) publishes the chart. **Nothing
is bumped by hand** — `chart/Chart.yaml` keeps `version: CHART_VERSION`, which the
tag stamps. Merge whatever the release should contain, then:

```bash
git tag X.Y.Z && git push origin X.Y.Z
```

`release.yaml` calls the org's shared `release-oci` workflow, which stamps the
`CHART_VERSION` placeholder from the tag, packages `chart/`, pushes it to
`oci://ghcr.io/krateo-blueprints/charts/openstack-nova-operator-kog:X.Y.Z` — the
artifact the `CompositionDefinition`'s `spec.chart.url` points at — and publishes it
to the `blueprints` index the portal marketplace reads. This repo's own `assets` job
attaches the stamped `chart/compositiondefinition.yaml` as a release asset (always named `compositiondefinition.yaml`; a consumer applies it by name). Nothing is bumped by hand: the tag
is the only source of the version. On every PR, `lint.yaml` (`shellcheck` over
`scripts/` and `hack/`, `kubeconform` over the rendered **built-in** kinds, an
*informational* `helm template` + `helm lint`, plus the shared `lint-docs`),
`validate.yaml` (repo guards and the `get-token.sh` refusals), `smoke.yaml` (a kind
cluster, twelve generated CRDs, every sample applied), `preflight-refs.yaml` and
`security.yml` run. Full runbook in
[docs/release.md](docs/release.md).

## License

Apache-2.0 — see [LICENSE](LICENSE).
