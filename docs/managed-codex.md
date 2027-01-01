# Managed Codex worker for accepted Core tasks

This Windows launcher connects the existing Core coordination API to a dedicated
Codex App Server process on the PC. It uses the installed Codex CLI under the
existing ChatGPT subscription. Its scope is one explicitly approved
`record_read` task for one enrolled record UUID. The read-only tool returns the
record's bounded `content.result` and keeps the source digest for verification.
There is no scheduler change, desktop hook, or permission to operate other chats.

## Install on the PC

Run the installer from a clean checkout at the reviewed commit. Supply the
existing Python interpreter and exact installed Codex executable. The install
directory defaults to the current Windows user's Local AppData. Use a private
local volume for the state directory and release files.

```powershell
pwsh -File deploy/managed-codex.ps1 install -Revision VERIFIED_SHA -Python ABS_PYTHON -Codex ABS_CODEX
```

The installer stages the runtime at an immutable revision directory, verifies
each file and switches the manifest atomically. The entry point is
`%LOCALAPPDATA%/CognitiveCore/managed-codex/managed-codex.ps1`. Reinstall the
previous reviewed revision for a rollback. Finish or pause active tasks before
switching revisions, retaining the state directory for reconciliation.

Pass the existing owner-scoped Core credential and its exact agent identity
through the authorized operator environment. The launcher expects
`COGCORE_COORD_AGENT_ID` and `COGCORE_COORD_API_KEY` (or `COGCORE_API_KEY`).
It defaults to the Cognitive Core HTTPS origin and project, with optional
`COGCORE_COORD_API_URL` and `COGCORE_COORD_PROJECT` for explicitly allowed test
environments. The launcher stores no credential and starts no scheduled task.

## Normal intake

1. Run `managed-codex.ps1 allocate RECORD_UUID -Ttl 900`. It allocates a private
   managed App Server thread and persists its enrollment without making a model
   request. The UUID is required when the coordinator creates the task.
2. Create the task through the existing Core intake with
   `execution: {"handler":"record_read","record_id":"RECORD_UUID"}`. Use the
   approved Core agent and the returned thread UUID as `assigned_agent_id` and
   `assigned_session_id`. Omit the worktree.
3. Run `managed-codex.ps1 accept TASK_UUID` as the explicitly designated
   operator. It claims the exact Core assignment and verifies its receipt. A
   registration can bind to just one task.
4. Run `managed-codex.ps1 serve` under the same operator or use
   `managed-codex.ps1 run TASK_UUID` for a single task. The dispatcher sees only
   its locally accepted enrollments. No Core queue scan runs while idle.
   `serve -Once` runs one dispatch pass. The original task moves to review.
   A separate reviewer verifies the artifact and accepts it.

Root and per-thread files named `paused` stop the worker. A local `hold` records
a stopped dispatch for reconciliation. The worker verifies assignment, active
lease, version, attempt, source and the registration deadline before proceeding,
and checks the local pause while waiting for the model. The `archive THREAD_UUID`
command is limited to this worker's own unused or submitted enrollments.

## Recovery

The worker saves the result, effect ID and exact Core receipt request before
transmitting. A missing response is resolved using the exact ledger version,
attempt, actor and effect digest. If Core advanced without that evidence, the
operation stops. A submission has its own stable key and independent readback.

When two confirmed transport losses precede a still-unsubmitted prepared
receipt, the controller can terminate only its own App Server child. It saves
the exit confirmation before connecting a replacement. The replacement verifies
the same active Core attempt and the terminated turn in the original thread.
It sends one continuation turn for the only remaining step, the structured
final result. The original read is unavailable for another execution. A
completed old turn or an unexplained termination fails closed. When the receipt
was actually committed, the live client uses the verified result in the current
turn without a child restart.

The route uses per-process Codex settings and an authenticated loopback endpoint
with one enrolled read tool. Other MCP servers, shell tools, hooks and memories
are disabled for the dedicated process; existing desktop settings are preserved.
The working Core service and its existing DBOS worker are unchanged.
