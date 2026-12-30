# Confirmed audience of a protected project: the client side

**Checked on 2026-12-30 with a synthetic server, stub models and invented text. No real server,
model or native client ran. Nothing here enables a new source.**

A protected project accepts an entry only after a person confirms who reads the project. The client
shows the readers, asks the person, and holds the work until then. The server decides.

## Use

```bash
loom audience                # who reads the project of this repo, and the state
loom audience --confirm      # the same, then it asks for a typed "yes"
loom audience --client codex --profile p1 [--confirm]
```

- With no option, the client is `claude` and the profile is `default`: the scheduled capture.
- `--confirm` needs a terminal. Only the exact answer `yes` confirms. No option answers for the person.
- The command sends the revision that it printed. If the readers changed at the prompt, the server
  refuses it, and the command does not try the new revision.
- `loom audience` compares the remote with the project listing first. It does not send the remote of
  a repo that is not registered.

## API that the client expects

| Request | Answer |
|---|---|
| `GET /api/audience?remote=R&client=C&profile=P` | `{"protected": false}`, or `{"protected": true, "readers": ["name <email>"], "revision": "opaque", "confirmed": bool}`. 404 if the project is hidden or absent |
| `POST /api/audience/confirm` with `{remote, client, profile, revision}` | 200 `{"confirmed": true}`. 412 `audience_confirmation_required` if the revision is old or the protection is off |
| `GET /api/projects` | `audience_protected: true` on protected projects only |
| `POST /api/entries` with `audience: {client, profile, revision}` | 412 `audience_confirmation_required` if the field is absent, old or not confirmed |

`C` is `[a-z][a-z0-9-]{0,31}` and `P` is `[a-z0-9]{1,64}`. `audience` is not part of `content_hash`.

## What a capture pass does

| When | Then |
|---|---|
| the listing does not mark the project | no audience request, and the same entry as before |
| the project is protected | the pass asks **before the model** and again **before each send**, also for a summary that waited |
| not confirmed, or the readers changed | `paused_audience`, `reason=not_confirmed` |
| the entry gets a 412 | `paused_audience`, `reason=refused_by_server`. The scheduled capture also expires its cached listing |
| the audience answer is a 401, 403, 404, 5xx or unreadable, or does not arrive | the same outcome as that answer to an entry. An unreadable answer is never "open" |

In all these stops the marker, the pointer or checkpoint, and the prepared summary stay. No attempt is
counted, so the work is not parked. After the confirmation, the next pass sends the stored summary
with no second model call. A pass never confirms.

`loom status` shows `CAPTURE WAITS FOR YOU`, the project and the number of sessions.
`loom process` shows `paused_audience`, and `--quiet` counts it as an error. `loom enable` says that
capture waits. `loom push-quarantine` has the same gate for a Claude entry, also with `--force`.

A portable engine gets the protected projects in `PortableCapture(protected=...)`. Each client and
profile needs its own confirmation. A portable source named `claude:default` stays paused
(`reason=reserved_identity`), because that confirmation is for the scheduled capture.

## What `loom curate` does

A curation pass uses the identity of the scheduled capture, `claude` and `default`: it is the same
Claude profile. One confirmation is for both. A pass never confirms.

| When | Then |
|---|---|
| the listing does not mark the project | no audience request, and the same digest as before |
| the project is protected | the pass asks **before each model call** (verdicts, digest) and again **before it sends the digest** |
| not confirmed, or the readers changed | the pass stops with `paused_audience`, `reason=not_confirmed` |
| the digest gets a 412 | the pass stops with `paused_audience`, `reason=refused_by_server`, also if the listing did not mark the project |
| the audience answer is not a 200, is unreadable or does not arrive | the pass stops and says so |

In all these stops the exit code is 1, no attempt is counted, and the digest watermark does not move.
The message says what to run.

- **A digest that is written waits** in `curation_state.json` (`pending_digest`, mode 0600), with no
  `audience`. The next pass after the confirmation scans it again and sends it with no second digest
  call. It covers its first range only. Later entries wait for the next digest.
- **If the send fails for another reason**, the attempt counts as before. The digest of a protected
  project stays.
- **`loom curate --redigest`** drops the digest that waits, and writes a new one.
- **Links carry no `audience`.** If the readers change during the verdict call, the links still go to
  the server, and the pass asks again before a digest. A replay of interrupted links calls no model
  and does not ask.

## Not supported

- **`loom status` for a curation pass that waits.** Only the output of `loom curate` shows the pause.
- **`loom push-quarantine` of a portable entry** to a protected project. The command refuses and keeps
  the file.
- **Client plugins (D23).** They run after the server stored the entry. Their own model calls and
  requests have no second audience check.
- **`loom status` for portable sources.** Their pauses are in the `PassReport` and in the `log/` of
  the source only.
- **`loom doctor` and `loom register`** say nothing about the audience.

## Limits

- **Old clients** do not know the field or the command. The server answers 412. The scheduled capture
  before this change keeps the marker and the summary as `error: unexpected status 412`, after one
  model call for each delta. It cannot confirm or send: update it.
- **Cached listing.** The scheduled capture reads the listing for up to `cache_ttl_s` (3600 s by
  default). If a project becomes protected in that time, one session can reach the local model, and
  its entry can reach the server, which refuses it. The rest of the pass asks first. A portable
  engine has the same limit until its caller gives it a new listing.
- **A change between the check and the send** is visible to the server only. The 412 covers it.
- **`loom curate` with no project name** reads `GET /api/projects?remote=R`. If that answer does not
  have `audience_protected`, the first digest is refused after the model call, and then waits.
- **A digest step that an older client parked** (3 refusals) stays parked. Run `loom curate --reset`.
- **A digest that waits can be old when it is sent.** An entry that it calls current can have a
  replacement by then. The next digest corrects it.
- **Any change of readers needs a new confirmation**, also when a reader leaves.
- **A confirmation controls new entries.** The client does not know what a new reader can see of the
  entries that the server already has.

## What a confirmation proves

It proves that a process with the user's token sent the current revision for one client and profile.
It does not prove:

- **a human decision.** A program can open a terminal and type `yes`.
- **a physical device.** The record has a user, a project, a client, a profile and a revision. The
  same user on another machine has the same confirmation.
- **that the person read the names**, or that the server's list is complete.

## Run the checks again

```bash
PYTHONPATH="$PWD/client:$PWD" python -m pytest \
  client/tests/integration/test_audience_capture.py \
  client/tests/integration/test_audience_curate.py \
  client/tests/integration/test_cli_audience.py \
  client/tests/unit/test_portable_audience.py
```

The test server follows the table above. A run against the real server is still necessary.
