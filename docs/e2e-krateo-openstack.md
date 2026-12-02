---
type: Runbook
title: openstack-nova-operator-kog — end-to-end against a Krateo-blueprint OpenStack
description: The walkthrough testing the operator against a self-hosted OpenStack stood up from the Krateo OpenStack blueprint (in-cluster Nova) rather than OVH — only the upstream endpoint and token source differ — with screenshots.
resource: oci://ghcr.io/krateo-blueprints/charts/openstack-nova-operator-kog
tags: [runbook, e2e, krateo-blueprint, openstack, walkthrough]
timestamp: 2026-08-11T00:00:00Z
---

# End-to-end walkthrough against a Krateo-blueprint OpenStack

This guide tests `openstack-nova-operator-kog` against an OpenStack that
was stood up from the
[Krateo OpenStack blueprint](https://github.com/krateo-blueprints/krateo-openstack-blueprint)
compositions (Nova/Neutron/Glance/etc.), rather than OVH Public Cloud.
The operator itself is unchanged — only the upstream Nova endpoint and the
token source differ.

> For the managed-OpenStack (OVH) version, see [`e2e.md`](./e2e.md).
> For the design, see [`architecture.md`](./architecture.md).

## What you'll prove

A Kubernetes `Instance` custom resource becomes a **real Nova VM** on the
blueprint-deployed cloud — and deleting the CR deletes the VM:

```
kubectl apply  Instance CR ─▶ rest-dynamic-controller ─▶ Nova ─▶ VM ACTIVE
kubectl delete Instance CR ─▶ rest-dynamic-controller ─▶ Nova ─▶ VM gone
```

## Prerequisites

> [!WARNING]
> **If you already run the blueprint at 0.3.35 or earlier, MIGRATE BEFORE
> UPGRADING IT.** Blueprint `0.3.36` moves mariadb and rabbitmq off node paths
> onto PVCs, and an existing install needs a migration step first. The
> instructions are in the blueprint's own README under *"Upgrading from 0.3.35
> or earlier: migrate first"*, together with the migration script
> [hack/migrate-to-pvc.py at tag 0.3.36](https://github.com/krateo-blueprints/krateo-openstack-blueprint/blob/0.3.36/README.md).
> (Deliberately a link rather than a backticked path: it is a file in *their*
> repo, and this repo's doc-filename screen is right to refuse a bare
> `hack/...` reference that no local file answers to.)
>
> This is **their** component and **their** instructions — nothing in this
> chart touches mariadb or rabbitmq, and this chart ships no StatefulSets or
> databases of its own. The pointer is here because this document tells you to
> install their blueprint, so a reader arriving from here is exactly the
> reader who would otherwise upgrade and discover the migration afterwards.
>
> **How far it has been verified, as they state it:** their CI exercises the
> migration on `kind` with real data for both components. **There has been no
> install or upgrade on a real cluster yet**, and the test plan for that is
> their issue #179. Do not read a green CI badge as "proven on a live
> cluster" — that distinction is theirs to close, not ours to paper over.

- A working OpenStack from the Krateo blueprint, with Nova reachable
  in-cluster (`nova-api` Service on `:8774`) and a CirrOS image, an
  `m1.tiny` flavor, and a tenant network already present. (The blueprint
  quickstart-gke gets you here; compute needs an amd64 node with software
  virt — QEMU TCG is fine.)

- The Krateo **OASGen Provider** installed (`oasgen-provider`). **This line used
  to read "the same one the blueprint cluster already runs".** That was an
  assertion about a cluster this repo cannot see, and nothing here checked it.
  **It has no referent.** The openstack-as-a-service session states
  (2026-11-18) that the OpenStack blueprint installs no `oasgen-provider` at
  all, that there is no standing blueprint cluster, and that their disposable
  test clusters install core-provider directly and are not installer-managed.
  So the rule is not "it already matches" but: **on an installer-managed
  cluster use the installer's provider** (installer `0.3.728` pins `0.98.0`, read 2026-11-29;
  `0.3.673` pinned `0.74.0` when this was first written — both satisfy this chart) and **hand-install only on a bare
  cluster**. Check which you have before running anything — see the box below
  the commands:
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
> nothing. **If the provider is already installed at a newer version, skip
> them** — the provider is cluster-scoped and shared, and installing `0.98.0`
> over a newer one downgrades it for every other Krateo component in the
> cluster. The installer's pin is the number to match and never to lower. This chart needs a provider
> **at or above** `0.54.1`, not one at exactly `0.54.1`, so an existing newer
> provider is already correct. The one-command preflight, the measured list and
> the one thing about it that has NOT been measured are in
> [configuration](./configuration.md#installing-this-pin-onto-a-cluster-that-already-has-a-provider).
> On a cluster you created yourself moments ago there is nothing to check.

> **Use the OCI charts, not `charts.krateo.io`.** That repo still serves
> oasgen-provider appVersion `0.10.0`, which predates `apiKey` support and will
> reject this chart's security scheme. `apiKey` arrived in **0.19.0**, but the
> floor is **0.54.1** and the commands above install the platform's `0.98.0` -
> see the security note in [configuration](./configuration.md).

- `kubectl` pointed at the cluster, plus the OpenStack CLI (this guide runs
  it from an in-cluster `osclient` pod scoped to the `admin` project).

Throughout, `osc` is the admin OpenStack CLI, e.g.:

```bash
osc() { kubectl exec -n openstack osclient -- openstack "$@"; }
```

## 1. Find the in-cluster Nova endpoint

The controllers call Nova directly. Prefer the **ClusterIP** over the DNS
name: an IP literal does not depend on cluster DNS being resolvable from the
controller pod. (The old nginx `resolver` caveat — a variable `proxy_pass`
host resolved through a public DNS that could not see `*.svc.cluster.local`
— died with the proxy, but the ClusterIP is still the safer default.)

```bash
NOVA_IP=$(kubectl get svc nova-api -n openstack -o jsonpath='{.spec.clusterIP}')
PROJECT_ID=$(osc project show admin -f value -c id)
echo "http://$NOVA_IP:8774/v2.1/$PROJECT_ID"
# e.g. http://34.118.228.130:8774/v2.1/e2eba1f2a9c94c46bb9c8337c37afd2f
```

## 2. Install the operator, pointed at that Nova

```bash
helm upgrade --install nova-kog oci://ghcr.io/krateo-blueprints/charts/openstack-nova-operator-kog --version 0.1.13 \
  -n krateo-system --create-namespace \
  --set nova.url="http://$NOVA_IP:8774/v2.1/$PROJECT_ID"
```

This emits a `RestDefinition`; the OASGen Provider reconciles it into the
`Instance` / `InstanceConfiguration` CRDs and a `rest-dynamic-controller`.
Wait for it:

```bash
kubectl wait restdefinition/nova-kog-server -n krateo-system --for=condition=Ready --timeout=300s
kubectl get crd | grep nova.openstack.krateo.io
# instanceconfigurations.nova.openstack.krateo.io
# instances.nova.openstack.krateo.io
```

## 3. Supply a Keystone token

The controller sends the token verbatim as `X-Auth-Token`, read from the
`nova-token` Secret the `InstanceConfiguration` references; it does **no**
token exchange. Keeping the Secret fresh is a **secret-manager's** job
(External Secrets Operator, Vault Agent, ...). For this walkthrough, fetch one
by hand:

```bash
TOKEN=$(osc token issue -f value -c id)
kubectl create secret generic nova-token -n krateo-system \
  --from-literal=token="$TOKEN" --dry-run=client -o yaml | kubectl apply -f -
```

> [!NOTE]
> **On a blueprint cluster that token lasts 12 hours, not the ~1h quoted in
> this repo's other docs.** The keystone chart sets Fernet
> `token.expiration: 43200` ([values.yaml](https://github.com/krateo-blueprints/krateo-openstack-blueprint/blob/main/blueprints/keystone/chart/values.yaml), read 2026-11-15).
> `~1h` is OVH's figure and belongs in the [OVH walkthrough](./e2e.md), where
> the other mentions live. Either number goes stale on its own, which is why
> rotation is a secret-manager's job and not this chart's.

> [!WARNING]
> **Keystone locks a user out after 5 failed password attempts, for 30
> minutes.** The blueprint's keystone chart sets `lockout_failure_attempts: 5`
> and `lockout_duration: 1800` under `conf.keystone.security_compliance`
> ([values.yaml](https://github.com/krateo-blueprints/krateo-openstack-blueprint/blob/main/blueprints/keystone/chart/values.yaml)), and they apply to every local Keystone
> user that does not carry the `ignore_lockout_failure_attempts` option.
>
> **The command above cannot trip it.** `osc` runs in the admin-scoped
> `osclient` pod, and the blueprint exempts the bootstrap admin user --
> `db-sync` sets that option before `bootstrap` resets the password
> ([_db-sync.sh.tpl](https://github.com/krateo-blueprints/krateo-openstack-blueprint/blob/main/blueprints/keystone/chart/templates/bin/_db-sync.sh.tpl)). Human and federated
> users keep lockout, so this matters the moment you authenticate as your own
> non-admin user instead: `scripts/get-token.sh` with
> `OS_USERNAME`/`OS_PASSWORD` is password authentication, and the fifth wrong
> try locks that user for 30 minutes. **Correcting the password does not clear
> it**, and the mechanism says why: `authenticate()` tests
> `_is_account_locked()` *before* it checks the password, so a correct password
> is never reached while the lock stands. Wait out the 30 minutes, or have an
> admin run `openstack user set --ignore-lockout-failure-attempts <user>`.
>
> What actually advances the counter, read in Keystone **2026.1** -- the tag
> on the image the chart actually runs
> (`quay.io/airshipit/keystone:2026.1-ubuntu_noble`). Do not take the version
> from `appVersion`: every blueprint chart still says `2025.1`, which has been
> stale since 0.3.46 and is their open issue #235. Reading the retired 2025.1
> branch was my first mistake here, and it is the same shape as the one this
> note fixes -- a number true somewhere else, read as a fact.
>
> | how you authenticate | counts toward lockout | why |
> | --- | --- | --- |
> | password | **yes** | [identity/backends/sql.py](https://github.com/openstack/keystone/blob/418792d9ea7bc2c8985de9ac94e6fa0c01ae1615/keystone/identity/backends/sql.py#L63) `authenticate()` calls `_record_failed_auth(user_id)` on a password mismatch |
> | a pre-minted token | no | token validation never reaches that `authenticate()` -- see the call-site measurement below |
> | an application credential | no | [application_credential/core.py](https://github.com/openstack/keystone/blob/418792d9ea7bc2c8985de9ac94e6fa0c01ae1615/keystone/application_credential/core.py#L110) `authenticate()` delegates to the driver, and the [SQL driver](https://github.com/openstack/keystone/blob/418792d9ea7bc2c8985de9ac94e6fa0c01ae1615/keystone/application_credential/backends/sql.py#L137) raises `AssertionError` without touching the counter |
>
> The token row rests on a measurement rather than on reading the token path:
> GitHub code search finds `_record_failed_auth` in **exactly one file** of
> `openstack/keystone`, with `def authenticate` in 19 files as the reach
> control -- so no validation path can reach it. That search indexes the
> default branch; the three files above were read at `stable/2026.1` directly,
> where the line numbers the links point at are the ones quoted here.
>
> This is the operator's own position too: it presents a pre-minted token on
> every call and never a password, so a 401 from an expired token cannot lock
> anything out. Only the step that *mints* the token can.

## 4. Apply the InstanceConfiguration and Instance

Get real IDs from your cloud:

```bash
FLAVOR=$(osc flavor show m1.tiny -f value -c id)
IMAGE=$(osc image list -f value -c ID -c Name | awk '/cirros/{print $1; exit}')
NET=$(osc network show demo-net -f value -c id)
```

```bash
cat <<EOF | kubectl apply -f -
apiVersion: nova.openstack.krateo.io/v1alpha1
kind: InstanceConfiguration
metadata:
  name: nova-config
  namespace: krateo-system
spec:
  authentication:
    apiKey:
      tokenRef: { name: nova-token, namespace: krateo-system, key: token }
      header: X-Auth-Token
---
apiVersion: nova.openstack.krateo.io/v2-1
kind: Instance
metadata:
  name: kog-demo-1
  namespace: krateo-system
  annotations: { krateo.io/connector-verbose: "true" }   # needs oasgen >= 0.26.1, see below
spec:
  configurationRef: { name: nova-config, namespace: krateo-system }
  server:
    name: kog-demo-1
    flavorRef: "$FLAVOR"
    imageRef: "$IMAGE"
    networks:
      - uuid: "$NET"
    metadata: { managed-by: krateo-kog }
EOF
```

## 5. Watch the operator create a real VM

```bash
kubectl get instances.nova.openstack.krateo.io -n krateo-system -w
# NAME         READY
# kog-demo-1   True
```

The Instance CR records the server it created in its status, and the VM is
ACTIVE in Nova:

```bash
kubectl get instances.nova.openstack.krateo.io kog-demo-1 -n krateo-system \
  -o jsonpath='{.status.server.id}{"\n"}'
osc server show kog-demo-1 -c id -c status -c addresses -c properties
# status     | ACTIVE
# properties | managed-by='krateo-kog'   ← exactly what the CR declared
```

Proof the request went **through the operator** — the controller's own log
shows the `POST /servers → 202` whose timestamp matches the VM's creation
time, then the polling `GET`s:

```bash
kubectl logs -n krateo-system deployments.apps/nova-kog-server-controller | grep '/servers'
# "POST /servers" 202 ...
# "GET /servers/<id>" 200 ...   (controller polling what it created)
```

### See it in OpenStack

Instances list — `kog-demo-1`/`kog-demo-2` ACTIVE, tagged by the operator:

![Horizon instances](images/krateo-openstack/horizon-instances.png)

Instance detail — the Nova **ID matches the CR's `status.server.id`** and
the **`managed-by: krateo-kog`** metadata matches the CR's spec:

![Horizon instance detail](images/krateo-openstack/horizon-detail.png)

The CirrOS guest really boots — serial console shows it pulling a Neutron
DHCP lease and reaching the login prompt (`osc console log show kog-demo-1`):

![CirrOS console](images/krateo-openstack/console-kog-demo-1.png)

> The two dashboard images are rendered from live `openstack server
> show/list` output for embedding; the console image is the raw
> `console log show`. All three are the same VM the operator created.

## 6. Delete the VM by deleting the CR

The reverse path: deleting the `Instance` CR makes the operator issue
`DELETE /servers/<id>` to Nova.

```bash
kubectl delete instances.nova.openstack.krateo.io kog-demo-1 -n krateo-system
# ...wait a few seconds...
osc server list --name kog-demo-1 -f value -c Name   # (empty — gone)
kubectl logs -n krateo-system deployments.apps/nova-kog-server-controller | grep 'DELETE /servers'
# "DELETE /servers/<id> HTTP/1.1" 204 ...
```

## Troubleshooting

- **Instance stuck `Ready=False` / `Pending`** while the VM is ACTIVE: the
  controller flips Ready on its next poll cycle (~3 min); its
  `GET /servers/<id>` cadence shows the polling.
- **Connection errors reaching Nova**: `nova.url` is unreachable from the
  controller pod. Use the Nova **ClusterIP** (see step 1).
- **`401` from Nova**: the `nova-token` Secret is missing or the token
  expired — re-run step 3.
- **VM goes `ERROR` immediately**: a Nova/compute problem on the cloud, not
  the operator. On a blueprint cluster, confirm `osc compute service list`
  shows `nova-compute` `up` and that messaging is healthy (see the
  blueprint's determinism notes on rabbitmq/memcache).


### Verbose logging and your token

`krateo.io/connector-verbose` dumps the full request and response to the
controller log. **It requires oasgen-provider >= 0.26.1.** Before that release the
verbose dump redacted only values it had been explicitly told were sensitive, so
credential *headers* were written in cleartext — and this chart's credential is a
header, `X-Auth-Token`. Turning verbose on to debug a 401 is exactly when an
apiKey user would have leaked their Keystone token. Since 0.26.1 credential
headers are redacted by name. Leave the annotation off in production.

**Two things worth knowing about how that redaction works at `0.56.0`**, confirmed
from source by the oasgen-provider session. They do not change the floor — pin
`>= 0.26.1` regardless — but they say what protects you.

```
by VALUE   every secretRef-resolved value, replaced with a FIXED-WIDTH placeholder
           (so a redacted dump does not leak the original length), registered both
           pre- and post-transform
by NAME    a closed list of nine headers, case-insensitive, per line, whatever the
           value: Authorization, Proxy-Authorization, Cookie, Set-Cookie,
           X-Api-Key, Api-Key, X-Auth-Token, X-Amz-Security-Token, Private-Token
```

**`X-Auth-Token` is on the by-name list**, so this chart's credential is redacted
whether or not its value was ever registered. That is the layer that matters here:
value-based redaction can only hide what it was told about, and a
Configuration-supplied token applied by `SetAuth` is not registered. The by-name
layer exists because a live cluster reported `Authorization: Bearer <token>` in
pod logs for exactly that reason.

> ### Both of those layers redact the REQUEST. Neither touches the response.
>
> **As of 2026-11-10, for every released oasgen-provider version up to and
> including `0.56.0` — this chart's pin included — the accurate statement is
> "requests are redacted, responses are not."** Reported by the oasgen-provider
> session; the response half was measured live on `0.56.0` by the
> keycloak-provider-kog session:
>
> - [**#566**](https://github.com/krateo-platformops/oasgen-provider/issues/566) — the
>   verbose **response** dump was *never* redacted. A vendor that echoes a secret
>   back puts it in the controller log in cleartext. Nova does not echo
>   `X-Auth-Token`, so this chart's own credential is not the exposure; anything
>   *else* sensitive in a Nova response body is.
> - [**#567**](https://github.com/krateo-platformops/oasgen-provider/issues/567) — the
>   vendor **error snippet** is logged at `Info` with **no verbose flag needed at
>   all**. This is the sharper one: everything above describes a risk an operator
>   opts into by annotating a CR, and this one is on by default.
>
> Both are fixed on a branch and land in **`0.57.0`**. Until that version is
> pinned here, read the paragraphs above as being about the request only, and
> treat "leave the annotation off in production" as necessary rather than
> sufficient.
>
> This row is dated on purpose. An earlier version of it said credential headers
> are redacted, full stop, which a reader debugging a 401 would reasonably take as
> "verbose is safe for me". It was never false about the request and it was never
> true about the response.

**And the same list protects a second, unrelated surface.** `IsCredentialHeader`
reads it to **refuse** populating a credential header from the CR *spec*. With
that refusal removed, oasgen measured a server receiving `X-Api-Key="s3cret"`
straight from a CR spec — which is **wider read access than a Secret**, since
anyone with `get` on the CR can see it. One list drives both, so they cannot
drift apart.

> [!NOTE]
> The list is closed by design, so a credential header **not** among those nine is
> still dumped in cleartext unless its value happens to be secretRef-resolved —
> `X-Subject-Token`, `X-Vault-Token`, a vendor's bare `token`. That does not affect
> this chart, whose header is on the list, and the oasgen-provider session has
> filed it. It is noted here because it is this chart's own floor one version
> family later, and the reason to check rather than assume.
