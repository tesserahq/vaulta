# Personal space

Status: Draft for review
Date: 31 December 2026
Builds on: [PRD 0006, Project scoped document authorization](0006-account-scoped-document-authorization.md)

## Problem

Every file belongs to a project. Some files belong to a person instead: a profile photo should stay with them whichever projects they join or leave. Today such an upload has no valid `project_id`. Ordinary users can't use the global scope, and putting the file in one of the person's projects gives it to that project's members and takes it away from the person when they leave.

## Decision

Everyone has a personal space: **the project whose ID is their own user ID**. The person may always add, read, list and delete files there. Custos isn't asked.

- **No new concept in the API or the database.** Clients send `project_id=<user id>`. The file is stored, listed, searched, downloaded and deleted like any other project file.
- **Nothing to grant.** The rule depends only on the authenticated user's ID, so it covers every existing and future user, with no role, membership or backfill to keep in step.
- **Nobody else gets in through this rule.** For any other caller the space is an ordinary project ID and Custos decides. Administrators with a wildcard grant can therefore reach it, as they can any project.

## Limits

Everyone who can sign in has a space without being granted anything, so it only stores files.

| | Project | Own personal space |
| --- | --- | --- |
| Upload, read, list, delete | Custos | Always allowed |
| `visibility=shareable` | Custos `publish` | Images that can't run scripts (not SVG); anything else is 400 |
| `extract_data`, `summarize` | Allowed on upload | 400 |
| `POST /assets/from-url` | Allowed on upload | 400 |

A shareable image works as in PRD 0006: whoever holds its signed link can open it until the link expires. That suits a profile photo, which other people must see. Files are private unless the upload asks otherwise.

## Why this is safe

The user ID comes from the identity service through the validated token, never from the request. A caller can't choose to be someone else, and the uploader recorded on a file gives no access.

It relies on user IDs and project IDs never being equal. Both are random UUIDs created by the service that owns them. **A product must never let a client choose a new project's ID**: someone could then create a project with another person's user ID, and be granted access to it in Custos.

## What products must do

- A product that stores a person's file by asset ID (a profile photo, for example) must check that the asset's `project_id`, returned by `GET /assets/{id}`, is that person's user ID before accepting it. PRD 0006 asks the same for project attachments.
- When a user is deleted, whoever deletes them must also delete the files in their space. Vaulta doesn't do this: deleting a user row keeps their uploads (PRD 0006).

## Alternatives considered

- **A Custos membership for each person in their own space.** It keeps every decision in Custos, but needs a role, a grant at sign-up, a backfill, and repair when a grant is missed, all to express something that is always true.
- **A separate `scope=personal` field stored on the asset.** Every route and client would have to handle a second kind of owner. An ID in `project_id` does the same with what exists.
- **The identity service uploads profile photos itself.** Solves only photos.

## Out of scope

- Sharing a private personal file with chosen people. A Custos grant in the space's domain would work without changes here; nothing needs it yet.
- Moving existing files into personal spaces. Files uploaded without a project keep working as they do today.
- Per-person storage quotas. The upload size limit applies as everywhere else.
