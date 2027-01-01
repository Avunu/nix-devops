---
title: "Plan: sanitized data for local development"
description: How a developer gets a sanitized copy of a production database as it is now, from the snapshot it is made of to the command that restores it, and which repository holds each part.
nav_title: "Plan: dev data"
order: 11
tags: [proposals, backups, oidc, odoo-nix]
updated: 2026-12-31
---

# Plan: sanitized data for local development

A developer of a project runs one command, signs in in the browser, and has the production database as it is now locally, without anyone's real data in it. They need no key, no S3 credential and no access to the cluster.

## What was decided

-   Sanitized data only. Nothing here gives out a real dump.
-   Sign-in is OpenID Connect, with whichever provider the site has, for staff and for outside developers alike. Being in a project's group is the whole permission, and it is not renewed. Someone taken out of the group is refused at their next sign-in. A pull they have already signed in for goes on working until its token expires, 15 minutes after the copy it waited for.
-   Access to the code, to a live instance and to previews are other questions, with their own controls.
-   Odoo first. A product joins when it has a sanitizer.
-   A copy is made when someone asks for one, of the database as it is then. A copy per app and night, which this began with, was up to a day old, and was made whether or not anybody wanted it.

## The path of a copy

```
the node the dev-data app is on               dev-data app (any node)              developer
───────────────────────────────               ───────────────────────              ─────────
                                              OpenID provider: who is this?  ←───  odoo db pull
newest snapshot of the app's state   ←─────   a member of the project's group
  → clone, database server on it, no network
  → neutralize, sanitize
  → dump, encrypted with age  ──→ bucket ──→  decrypts                       ───→  restores it
```

1.  **Ask for it.** The dev-data app signs the developer in through the site's OpenID provider and looks at their groups. Unless a copy was made minutes ago, it asks the node it is on for one: the project's name, on a Unix socket, is all it can say. One is made at a time per project, for everyone who asks meanwhile.
2.  **Make it.** Every node has each app's state, snapshotted every minute (ZFS). The node clones the newest snapshot and starts a throwaway database server on the clone, which comes up as after a power cut. The app's own server does nothing for it. That runs as a user of no account, with no network and none of the node's secrets. The product's sanitizer runs there. If it refuses (it found a real value in what the rules keep), nothing is uploaded, the developer is told, and it alerts.
3.  **Keep it.** The copy is encrypted to the dev-data app's post-quantum age recipient and goes to one bucket, `<prefix>-dev-data`, for 14 days. The provider, or anyone with the bucket's key alone, reads nothing.
4.  **Hand it out.** The dev-data app, which has kept the developer's session alive meanwhile, streams the decrypted copy.
5.  **Use it.** The product's command downloads it, checks its SHA-256 and restores it like any other backup. `odoo db fork` then makes one per branch.

## Signing in

The command cannot hold a client secret, so the service is the provider's client and the command is the service's:

1.  The command listens on a loopback port and opens `https://<service>/login` with that port and a PKCE challenge.
2.  The service sends the browser through the provider, and checks the ID token and the groups it names. The sign-in under way is kept in the browser's cookie, signed, so the service holds nothing for people who have not signed in.
3.  It sends the browser to `http://127.0.0.1:<port>/` with a code that works once, for a minute, and only with the command's PKCE verifier.
4.  The command trades the code for a token for that one project, good for 15 minutes. The token is never written to disk. The next pull signs in again, which is silent while the browser's session with the provider lasts.

The redirect goes to the loopback address and nowhere else, so a link sent to someone else hands the sender nothing.

## What the provider must do

Any OpenID Connect provider will do that:

-   publishes its discovery document (`<issuer>/.well-known/openid-configuration`);
-   takes a confidential client with a redirect URI of `https://<service>/callback`;
-   puts the user's groups in the ID token, as a list of strings. The claim is `groups` unless the service is told another, and it can ask for an extra scope if the provider wants one.

The service decides by group. The provider may let everyone it knows through to it, and those without a group are refused there.

## Outside developers

They need an account at the provider and a place in the project's group, however the provider does that. They need no account anywhere else. Where a provider copies its groups from a directory, a group it copies may take the directory's members alone, so give outside developers one of their own, such as `dev-shop-external`. A project can name several.

## Who holds what

| Repository | Part |
| --- | --- |
| nix-devops | `lib.devData`: the client, the service and their protocol, tested against each other |
| odoo-nix | `odoo db pull`, `odoo-nix.devData.url` and `.project` |
| nixos-cluster-orchestration | `clusterApps.<app>.devData` (what makes a copy, from PostgreSQL or MariaDB), the `devDataServer` kind, the bucket and its keys |
| cluster-ovh-01 | the `dev-data` app, `odoo-ab`'s groups |
| odoo-ab | its rules (`data/sanitize.toml`), the service's address, PostgreSQL 17 as in production |

## Later

-   **Frappe.** A record's name is its primary key and often a person's name, so its sanitizer has to rename records. The rules format and the leak search move here from odoo-nix then.
-   **WordPress.** Its options and metadata hold serialized PHP, which text replacement breaks. `wp restore` keeps using the encrypted dev-restore dumps until it has a sanitizer.
-   **Files.** A sanitized copy has no attachments.
