# Serverless `/bug` inbox (no VPS)

Users send reports to a Cloudflare Worker. The Worker creates an issue in a separate private GitHub repository and returns the issue number. Only the operator needs GitHub and Cloudflare accounts. Both services process the description and diagnostics. Do not submit secrets.

## One-time operator setup

1. Create a **separate private** GitHub repository with Issues enabled and no automations triggered on incoming issues. Never switch it to public: that would expose past reports.
2. Create an expiring [fine-grained token](https://github.com/settings/personal-access-tokens/new). Choose **Only select repositories** → only this repository. Permissions: **Issues: Read and write**, **Metadata: Read-only**. Never share the token with users or commit it to repository files.
3. Create a Cloudflare account and choose a `workers.dev` subdomain in Workers & Pages. Requires Node.js 22 with npm. From the repository root:

```sh
cd deploy/bug-inbox
node --test worker.test.mjs
npx wrangler@4 login
npx wrangler@4 deploy
npx wrangler@4 secret put GITHUB_REPO
# At the prompt, enter OWNER/REPO without https:// or .git
npx wrangler@4 secret put GITHUB_TOKEN
# At the prompt, paste the token. Re-run this command to rotate it.
```

The Worker rejects reports until both secrets are set. Requires Wrangler ≥ 4.36.0. If `namespace_id` 7319 is already used in your account, choose another free integer in `wrangler.json` before deploying.

## Connect a client

By default, Entity uses the project's inbox. To use your own, take the URL from `deploy` output and append `/bugs`. Set the environment variable **before launching** Entity in each client environment (or export it in your shell profile). The URL is public; clients never need a token.

```sh
export AGENTOS_BUG_URL='https://entity-bug-inbox.YOUR-SUBDOMAIN.workers.dev/bugs'
entity bug 'Inbox test'
```

Verify that the returned issue number matches the newly created issue. In interactive chat, use `/bug description`, `/bug --logs description` to include recent run metadata, or `/bug --local description` for a local draft without sending. `export AGENTOS_BUG_URL=''` disables delivery for new processes; `unset AGENTOS_BUG_URL` restores the default project inbox. Automatic crash reports require separate opt-in in `/settings`. Repeated crashes increment the counter in the open issue title; keep the title unchanged to preserve grouping. Counts are approximate under concurrent requests.

## Boundaries

- Anonymous `POST /bugs`, write-only. Max 64 KiB including formatting. The 5 requests / 60s per-IP limit is approximate and enforced per Cloudflare edge location; it does not prevent distributed spam. Monitor quotas and token expiration.
- Incoming reports are untrusted text. The Worker checks repository visibility before every write, never echoes report contents in responses, and never retries on error. If delivery is unconfirmed, check Issues before resending.
- To stop receiving reports, disable the Worker and revoke the token. Delete old reports according to your own retention policy.
