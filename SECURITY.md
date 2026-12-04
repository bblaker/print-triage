# Security

## Deployment model

Print Triage is meant to run on a trusted home or workshop network.

- **It has no login.** Anyone who can reach the app can read every case, profile and photo.
- **Camera snapshots are fetched by the server.** Anyone who can reach the app can make it send
  HTTP requests to addresses on your network.
- **Your Anthropic API key is in the container's environment.** Chat usage is billed to that key.

If you expose it beyond your LAN, put it behind a reverse proxy with authentication (for
example Caddy or nginx with basic auth, or an identity-aware proxy).

## What the app protects

- Proposed setting changes are checked by `app/safety.py` and need your approval before they are
  included in an export.
- Printer host credentials and addresses in uploaded profiles are hidden from the assistant and
  from the profile viewer.
- Imports from slicer folders are limited to the folders you mount.

## Reporting a vulnerability

Please report security issues privately, using GitHub's **Report a vulnerability** button on the
repository's Security tab, rather than in a public issue. Include steps to reproduce, and remove
any API keys from attached files.
