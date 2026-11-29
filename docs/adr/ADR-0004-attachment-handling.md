# ADR-0004: Attachments are uploaded before the message and served through a view

## Context

Two questions: when does the file arrive, and how is it read back?

Uploading with the message means the composer blocks on the transfer and the person cannot see
what they attached until after they send. Serving files from `MEDIA_URL` means the web server
hands out anything whose path is known, which for a product with private rooms is a data leak
waiting for a URL to escape.

## Decision

**Upload first, claim on send.** `POST /rooms/<id>/attachments/` validates and stores the file
immediately, returning a chip for the composer. The row has `message = NULL` until a send claims
it. `claim_attachments` only binds rows that the same uploader created, in the same room, and
that nothing else has claimed.

**Serve through an authorization check.** Every read goes through
`/attachments/<id>/`, which resolves the room's policy for the requester. There is no public
bucket and no signed-URL scheme.

**Trust the extension, not the browser.** The stored `content_type` comes from an allow-list
keyed on the file extension. The browser's `Content-Type` is discarded.

## Consequences

- Abandoned composers leave orphan rows; `purge_orphan_attachments` sweeps them daily. Without
  that sweep the table and the disk grow forever, so the command is not optional.
- An unauthorized fetch returns **404, not 403** — a 403 would confirm the file exists.
- Only images are served inline (`Content-Disposition: inline`). Everything else downloads, with
  `nosniff` and a sandboxing CSP, so nothing uploaded can execute as active content in our origin.
  SVG is excluded from the allow-list precisely because it is a script container.
- Serving through Django costs an application process per download. At volume this wants a
  signed-URL scheme with a short TTL — deliberately not built yet, because it trades a correct
  check for a bearer capability and that is a decision to make with real traffic numbers.
- Redacting a message 404s its attachments, so retention and moderation cover the files too.
