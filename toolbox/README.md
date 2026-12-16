# Stage 3 · Operator guide

Use the trusted matching **source tree** (Git checkout or extracted sdist).
These operator tools are not worker skills. The small wheel by itself has
the service and search boundary but not the dashboard, recovery tools or Forge.
Use a private Linux filesystem, Python 3.12+, SQLite FTS5, OpenSSL 3, Git and
bubblewrap with user namespaces. No Node or browser build is required.

To add a worker tool, see [Custom tools, Agent Skills and MCP](TOOLS.md) (Russian). To capture a pilot case, see [Pilot diagnostics](../README.md#pilot-diagnostics).

## First start

From the repository root, using a fresh disposable home:

```bash
uv sync --frozen
export AGENTOS_HOME="$(mktemp -d)/node"
.venv/bin/agentos init
.venv/bin/agentos up --mission
```

Open **http://127.0.0.1:7700** and paste the contents of
`$AGENTOS_HOME/runtime/mission.token` into the login form. Use the exact host
and port (the port is configurable in `[node].listen`). This is the **same**
foreground owner as `agentos up`, not a second daemon. Ordinary `agentos up`
opens no web port. TLS termination, LAN binding and remote ingress are not
supported. Do not forward the port. The bearer is owner-only, rotates per
startup and is never part of a URL. EventSource receives only invalidations
through a short-lived single-use ticket. Closing the page does not stop work.

Stop with Ctrl+C. A fresh home needs one start before its first backup.
Use an explicitly chosen persistent private home for real use. Never put it in
a checkout, a workbench, or a synchronized folder. Mission Control and enrolled
nodes refuse host shell access and trusted local workers. Keep the node, all
mounts, keys and backup directories separate. Host broker skills are trusted
code: review them and do not give them backup, key or memory access.

## Optional backup and recovery setup

1. Obtain a separate verified public RSA certificate and corresponding
   owner-only PEM key per node. Keep two protected copies of the key offline,
   independently of the archive. The private key need only be attached for a
   drill. Keep passwords and storage credentials outside the node and workbenches.
2. Create `$AGENTOS_HOME/continuity.toml` with permissions **0600**.
   Use actual absolute paths, no links or environment substitutions.
   The following shows all three target types. Remove unneeded entries.
   No target directory is created automatically.

```toml
certificate = "/secure/public/node.crt"
key = "/recovery/keys/node.key"
workbenches = []  # Only explicitly reviewed IDs. Dialogue and node memory are always private.

[targets.disk]
kind = "local"
directory = "/mnt/second-disk/node"
every = 3600

[targets.offsite]
kind = "offsite"
url = "https://objects.example.invalid/node"
token_file = "/secure/access/object-token"

[targets.usb]
kind = "removable"
directory = "/mnt/usb/node"
every = 604800
```

3. With the owner stopped, initialize the node binding **once**:

```bash
.venv/bin/python -m scripts.vault "$AGENTOS_HOME" enroll
```

   On each intended target create an object or plain text file named
   `aos-target` containing just its matching value from the output, not the
   JSON quotes. Never create it on an empty fallback mount point. Each value
   binds a random node ID, certificate fingerprint and target name. Keep the
   node's `runtime/continuity.id`, receipts from `history`, and the target
   mapping independently protected. Do not copy enrollment between homes.
   Missing or foreign markers stop writes. A certificate change requires
   deliberate re-enrollment and preservation of old keys and receipts.
   Stop the owner before changing mounts or recovery locations. Enrolled
   nodes reject new mounts overlapping keys, storage or gateway credentials,
   even when storage is disconnected. Keep the enrollment policy in place.

   The offsite interface is a private **HTTPS object gateway**, not an AWS
   signing client. It must support GET of the marker, conditional PUT of a
   new object with `If-None-Match: *`, and GET of that exact object for
   readback. Use a scoped bearer in a 0600 file, with no overwrite/delete
   permission. No redirects, listing or remote deletion. Require versioning,
   object lock and retention at the store itself; the client cannot guarantee
   physical independence or enforce provider lock settings.

4. Make a copy and actually restore it. Save trusted digests apart from storage.

```bash
.venv/bin/python -m scripts.vault "$AGENTOS_HOME" backup --pin pre-upgrade
.venv/bin/python -m scripts.vault "$AGENTOS_HOME" drill disk
.venv/bin/python -m scripts.vault "$AGENTOS_HOME" status
.venv/bin/python -m scripts.vault "$AGENTOS_HOME" history
```

   The object name is the generation ID plus `.cms`. Use `drill disk
   --generation ID` to test an older generation. Copy failures are per target;
   inspect **written**, **integrity** (readback versus trusted SHA-256), and
   **restored** (decrypt, validate graph, SQLite and history, rebuild MMU in
   an empty temporary directory) separately. A remote drill fetches encrypted
   bytes first; recovery itself uses no network, LLM, service or replay.
   A changed engine may reject a previous build: verify the independent
   receipt, unpack with the [capsule reader](../README.md#portable-encrypted-capsule)
   and inspect the enclosed engine before using it offline. No drill replaces
   a running home. Reconfigure credentials, mounts, grants and channels manually.

5. To check for due copies once on a stopped home, run `scripts.vault` as
   above with `due`. To authorize periodic transfers during service operation:

```bash
.venv/bin/agentos up --mission --memory --schedule
```

   Without `--schedule` there are no scheduled uploads. The owner checks
   deadlines about once a minute and requests drills every 30 days. Missing
   media and overdue tests remain visible. Attach removable media, verify,
   then disconnect it. Live capture waits for an owner safe point, refuses
   active workers and fails on source drift. Capture and SQLite backup may
   briefly delay turns; encryption and transfers run outside the owner loop.
   Do not edit external sources during capture. Backup Now sends to all
   configured targets. Export Capsule only downloads an encrypted file;
   retain the SHA-256 displayed **separately**.

All generations are full, independent capsules. Storage consumption depends on
node size and frequency. Pruning is manual, local-only and never a model action.
Preview with `prune disk`, then use `prune disk --apply` only after review.
The policy selects the newest version per UTC hour (72 hours), day (90 days),
week (365 days), month (5 years), and year indefinitely, preserving pins,
the newest verified copy and the newest successful recovery. It checks retained
objects before deletion. Failed or unknown writes require manual inspection.
Never count a schedule, the live node, or two folders on one disk as independent copies.

## Memory and reflection

Local memory does not require enrollment or a recovery drill. Until you have tested
recovery, do not rely on being able to restore it. Set `--memory` alongside `--mission`
for idle indexing/reflection; neither installation nor plain chat classifies
historical messages. Use **Identity → Record episode** or pass JSON on stdin.
Choose a real scope (`global` is reserved for explicitly global evidence) and
use actual message numbers from Chat. Example, only if the cited assistant
message contains the recorded choice:

```bash
.venv/bin/python -m toolbox.memory "$AGENTOS_HOME" episode global <<'JSON'
{"case":"prototype-1","events":[1,2],"context":"Two options were available",
 "topic":"planning","layer":"Personality","basis":"choice","alternatives":["sketch","build"],
 "choice":"sketch","outcome":"One constraint surfaced early"}
JSON
.venv/bin/python -m toolbox.memory "$AGENTOS_HOME" reflect
.venv/bin/python -m toolbox.memory "$AGENTOS_HOME" portrait
.venv/bin/python -m toolbox.memory "$AGENTOS_HOME" focus global
```

- Group one incident under **one case** with all its primary event IDs.
  The operator supplies scope, case, outcomes and whether alternatives were
  real. This is not a classifier of free text. Mirrors and epoch copies are
  never independent evidence. Old events lacking model provenance can be
  memories but cannot establish a preference. Workbench scopes include the
  canonical mount path; a moved mount does not inherit private recall.
- The separate offline evaluator receives a small projection without the
  ledger, live session or credentials. Only independent unprompted choices
  for the same topic, layer and model count. Assignments, instructions,
  self-descriptions, Pilot preferences and prior recall do not. At least two
  supporting cases are required. Counterexamples can weaken or retire a
  version. An alternative needs a strict majority in direct comparisons
  with the original choice to replace it; contrary cases remain visible.
  `portrait --at ISO_TIMESTAMP` reads historical versions. A date alone
  includes the entire UTC day.
  Talk, Later and a Pilot interpretation never approve a trait or create a job.
- `reindex` rebuilds FTS5 from shared `AGENTS.md` and `state.md` (up to 16,000
  bytes per document) and the private ledger. ROOT's `mem_search` combines
  BM25 with normalized float32 character trigrams for spelling variation;
  it is not a remote semantic embedding API. Optional `--vec /absolute/library.so`
  loads operator-trusted sqlite-vec on the ROOT connection only. Never load a
  library from an untrusted source. Workers may use
  `agentos-ctl mem-search QUERY [--from DATE] [--to DATE]` for their own
  shared documents only. Date limits refer to the document modification time.
- Private recall requires **Allow recall this epoch** (or `focus`) in the
  selected scope. A private result goes into Zone C, so it can reach the
  configured ROOT provider. Consent is bound to the displayed epoch. Before
  first use, select **Revoke access** to withdraw it without affecting the cache.
  Once used, the epoch allows only same-scope recall and rotation. Select
  **Rotate epoch** in the banner to unlock other tools without another model
  turn or a change to global state. Its UI tail is not copied into
  future prefixes. Rotate before returning to delegation. Node clients
  represent one trusted Pilot, not separate accounts or access domains.

## Operator controls

- Identity saves are revision checked. Next Epoch leaves the active prefix
  untouched. Hot-Rotate archives the current epoch first. Token counts are
  estimates. The private identity history keeps snapshots; if enabled and
  available, Git also records patches in a separate local repository.
- Engines stages ROOT changes for restart. New keys are write-only private
  files; retire superseded keys separately. **Test cache** asks for confirmation
  before two potentially billable calls using synthetic context, not history.
- Approval resumes a currently blocked worker once, without checking file revisions. Pause stops a
  live CLI process tree on Linux without extending its deadline. Quarantine
  is read-only. Promotion of skills belongs to Stage 4.
- For local cron ingress, create `$AGENTOS_HOME/triggers.toml` (0600) with
  `[triggers]` and an entry such as `digest = "Summarize pending decisions"`.
  An external scheduler under the same UID may run `agentos trigger digest`.
  Only names in that file are accepted on `runtime/cron.sock`; callers cannot
  supply a prompt, priority or recipient. Duplicate pending requests are rejected.
  P3 is a real ROOT turn, subject to normal permissions and potential API cost.
