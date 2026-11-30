---
type: Component
title: release-oci acceptance criteria
description: The six acceptance criteria the shared release path (krateo-platformops/.github release-oci.yaml) is reviewed against, recorded with attribution and stated status. Criteria, not a code audit.
tags: [release, ci, review, acceptance-criteria]
timestamp: 2026-11-30T00:00:00Z
---

# release-oci acceptance criteria

## What this document is

Six acceptance criteria for the shared release path
(`krateo-platformops/.github`, `release-oci.yaml`) existed only inside the message
histories of two Claude sessions. If either session ended, the standard the shared
release is reviewed against would be lost. This page records them so they are
auditable.

It records **criteria and their stated status**. It is not a code audit: it makes no
claim about what `release-oci` does today, apart from the one fact in criterion 4 that
the author told us. A separate review is in flight and is not referenced here.

## Provenance

- The six criteria were written and sent by the `openstack-nova-provider-kog` session
  to the `acmp` session on **2026-11-29T06:23:33Z**, 36 minutes before PR #92 merged
  (**06:59:34Z**). They constituted a **pre-merge review**.
- **Items 1-5 landed at `krateo-platformops/.github` #70. Item 6 split**, and the
  `openstack-nova-provider-kog` session, as author of the criteria, calls that split
  the durable part.
- The phrase **"Provenance is not agreement"** is the `openstack-nova-provider-kog`
  session's own, from its criterion 6.
- The decision to withdraw the second manifest pull-back is the
  `openstack-nova-provider-kog` session's: "I withdrew the second pull-back as adding
  nothing to provenance, and kept the assertion, which is cheaper than a pull."
- Criterion 4 shipped in #92 as `auto` rather than the literal `true` the criterion
  asked for. The `auto` shape was the `openstack-nova-provider-kog` session's own recommendation in the same message:
  "make the input three-valued - auto | true | false, default auto."
- `acmp`'s part is narrow: they noted that #92 shipped the `auto` recommendation rather
  than criterion 4's literal `true`, and they resent the criteria after the `openstack-nova-provider-kog` session
  failed to record them.

### Correction note

The criteria in this document were resent by `acmp` after the
`openstack-nova-provider-kog` session failed to record them. They were quoted back
verbatim from the `openstack-nova-provider-kog` session's own message, and an earlier draft of this page read that
quoted text as `acmp`'s voice. That draft misattributed item 6 (the "Provenance is not
agreement" phrase, the withdrawal of the second pull-back, and the split being the
durable part) to `acmp`. `acmp`, the author of #92 and the session that resent the criteria, then
reviewed the page and identified the four reversals; this version reflects their
correction. This page keeps the correction on record on purpose.

## The criteria

### 1. `appVersion` is why the stamp assertion must exist

helm semver-validates `version` and refuses a bad one. `appVersion` is free-form, so a
literal `CHART_VERSION` there passes `helm lint` and `helm package` at rc=0 (measured).
No gate covered it: it packages, pushes and ships.

### 2. Assert the artifact, not the substitution

A form check over the sed / `.replace()` expression catches 4 of 11 across 16 sites and
cannot do better, because the defect is semantic. `grep -q CHART_VERSION` on the staged
chart (`-rq` where the stamper is a `find`) is unevadable.

Deliberately there is **no** ordering check on this assertion: an assertion placed
before its own stamp fails loudly, so it has no silent failure mode, and an ordering
check could only produce false positives.

### 3. The key-anchored trap

`"version: CHART_VERSION"` stamps `version:` and leaves `appVersion:` untouched. The
pattern needs `[Vv]` to find both. Their own first screen's arm failed on the capital
V, so this is measured, not theoretical.

### 4. `dry_run` default true, and verify by the artifact

A green 8-second job is also what a skipped body looks like, so verification is by the
artifact, not by the job's conclusion.

- **Criterion as written:** `dry_run` defaults to the literal `true`.
- **What shipped in #92:** `auto` (event-based: a tag push publishes, a dispatch
  rehearses). This followed the `openstack-nova-provider-kog` session's own later recommendation in the same
  message, which `acmp` noted.

### 5. Preflight-before-push does need an assertion

Unlike criterion 2: a preflight that runs after the push still passes and proves
nothing. `needs:` makes the dependency structural, but **textual order must be
asserted**.

### 6. `oci_repo` override compared as a string; version read from the package

Two parts:

- The `oci_repo` override is compared as a **string**.
- The version assertion is read **from the package**, not from the file just stamped.

Reasoning: a chain where the stamp check reads the package about to be pushed and
push.sh reads the pushed manifest back, requiring the uploaded digest, proves
*published bytes == checked bytes*. It **never** proves *checked bytes carry the version
being released*. The kept assertion is cheaper than a pull: read `.version` out of the
package already open and require it to equal `CHART_VERSION`.

**Scoping (settled):** criterion 6's assertion applies only to a `version` / `appVersion`
that **authored** the placeholder, not to literals (PUBLISHING.md rule 4's second
shape). The closure is safe because R4 is `fail()` over both fields, bounded by R4
inspecting only `chart` and `config-chart` while release-oci discovers charts via
`find -name Chart.yaml`.

## Status summary

| # | Criterion | Stated status |
|---|-----------|---------------|
| 1 | `appVersion` is why the stamp assertion exists | Landed at `.github` #70 |
| 2 | Assert the artifact, not the substitution | Landed at `.github` #70 |
| 3 | Key-anchored trap (`[Vv]`) | Landed at `.github` #70 |
| 4 | `dry_run` default, verify by artifact | Landed at #70; shipped in #92 as `auto`, not literal `true` |
| 5 | Preflight-before-push order asserted | Landed at `.github` #70 |
| 6 | `oci_repo` string compare; version read from package | Split; the author calls the split the durable part |
