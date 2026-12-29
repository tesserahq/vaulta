# Asset metadata authorization

Vaulta is a product-independent asset service. A consuming API owns its business
records, account membership, and resource-sharing decisions. Vaulta authorizes
asset operations using the asset's persisted scope and the authenticated caller.

## Findings that motivated this change

Before this change, authenticated metadata reads did not verify authorization.
DELETE checked the uploader, but that rule cannot support project collaboration:
other permitted project members and explicitly granted service identities may
need access to the same asset.

Assets already persist project and classification fields, and uploads check
Custos. That does not mean read authorization is implemented or that the required
read grants have been provisioned. Permission enforcement, role definitions, and
deployed memberships must be checked separately.

A NULL project is ambiguous. It can describe a personal avatar, an explicit
global upload, or an older project document whose scope was never recorded.
Neither uploader identity nor client-supplied labels establish personal ownership
for those older rows. Existing rows must not be silently reclassified.

Metadata retrieval and image/file display are separate paths. Consuming APIs may
sign serving URLs without fetching metadata. An avatar may be displayable to
someone who has no permission to read its full metadata, extracted data, or
summary. External sharing may permit a recipient who has no project membership.

## Metadata scope contract

| Stored scope | Authoritative scope | Access rule |
| --- | --- | --- |
| Project, including older rows with a project UUID | Persisted `project_id` | Custos action on `vaulta.asset` in that project |
| Explicit `personal` | Server-recorded uploader/owner | Owner access; other callers need an explicit action on `vaulta.personal_asset` in the owner's UUID domain |
| Explicit `global` | Global scope | Custos action on `vaulta.asset` in domain `*` |
| No scope and no project | Unclassified older data | Explicit action on `vaulta.legacy_asset` in domain `*` |

`read` and `delete` are separate actions. A project read grant does not imply
delete, personal delegation, or legacy access. A valid M2M token authenticates a
service; it does not itself grant any of these permissions. Service grants must
be explicitly provisioned for the projects or personal owners they may access.

Only an explicitly personal asset treats `user_id` as its owner. For project and
legacy rows it remains an uploader/audit attribute. The server records this ID
from the authenticated caller; `labels.user_id` never selects an owner.

## Requests

- Single metadata reads derive authorization from the row. A query parameter
  cannot substitute a different project. Forbidden and missing assets return
  404; Custos failures fail closed with a retryable 503.
- Lists and label searches require a project UUID, explicit global scope, or
  `scope=personal`/`scope=legacy`. Scope filters run in SQL before pagination.
- Metadata responses use `Cache-Control: private, no-store`. Extracted data and
  summaries are read directly from Postgres, and permission decisions are not
  cached across requests.
- Project uploads retain the explicit `project_id=<UUID>` contract; global
  uploads use `project_id=*` with the corresponding Custos grants. Personal
  uploads must explicitly send `scope=personal` and omit `project_id`.
- Personal owners may explicitly publish their own asset with
  `visibility=shareable`, for example for profile-image display. Project/global
  publication still needs its separate Custos `publish` action.
- Personal uploads in this release accept direct multipart files only. URL import
  and document processing retain their project/global permission contracts; a
  personal owner must not accidentally invoke those services with wildcard scope.

## Consumer responsibilities

A consuming API must authorize the acting user's business resource before
requesting metadata with its service identity. Before accepting an asset UUID
onto a product record, it must verify the source asset's scope and attachment
eligibility. Permission on a destination record does not prove permission on an
arbitrary source asset. Validate both attachment creation and replacement before
persisting or signing access URLs. Product-specific validation stays in the
consuming API; Vaulta does not learn its resource types or database schema.

## Display and external sharing

This metadata change does not change the existing signed serving route,
signature/payload format, secret derivation, or keys. Previously issued links,
including images embedded in emails, must retain their existing compatibility.
Do not treat this release as complete private-file delivery enforcement.

Existing signed serving checks a signature and expiry independently of a
consuming application's share record. Successful responses are publicly cacheable
for one year. Revoking a share therefore does not revoke already-issued generic
file URLs, and downloaded/cached bytes cannot be recalled.

[Issue #200](https://github.com/tesserahq/vaulta/issues/200) tracks an independent,
event-driven share-grant contract. A consuming API durably publishes revocation;
Vaulta consumes it and disables only that share's file grant. Other active
shares, account-member/service access, and independent avatar display must keep
working. Revocable responses need their own cache policy and propagation target.
Legacy generic URLs do not identify a share and need an explicit transition
policy. Tightening metadata GET cannot solve that delivery limitation.

## Migration and release order

The scope column is nullable with no server default. Old API/worker containers
may continue writing NULL during overlap. Existing project UUIDs remain
authoritative; unscoped rows require explicit legacy grants. No ownership or
project backfill is performed.

Before enabling the release in a shared environment:

1. Inventory consuming clients, personal-image upload paths, and legacy assets.
2. Provision project read/delete grants and the service identities' permitted
   project memberships. Grant legacy access only to explicitly selected service
   identities/operators that need the compatibility path; never to ordinary
   project roles by default.
3. Prepare resource image callers to use the owning project and collection callers
   to name a scope before enabling enforcement. Prepare personal avatar callers
   to send explicit personal scope; cut these over only once the new API supports
   it. An older API cannot support the personal upload contract.
4. Deploy the additive migration with the API before deploying workers that read
   the new column, then cut over the personal callers. Coordinate callers and
   enforcement; a role seed change alone does not synchronize deployed Custos grants.
5. Verify real user/service flows, same-project non-uploader access, foreign
   project denial, legacy compatibility, attachment validation, and avatar/share
   rendering. Keep share URL revocation on its separately coordinated rollout.

Related: [#126](https://github.com/tesserahq/vaulta/issues/126),
[PRD 0006](prds/0006-account-scoped-document-authorization.md), and
[#153](https://github.com/tesserahq/vaulta/issues/153).
