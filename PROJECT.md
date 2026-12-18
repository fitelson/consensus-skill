# Project context

## Purpose

This repository maintains a multi-agent skill and command-line runner for
structured 2- or 3-model debates among Claude, Codex, and Gemini (`agy`). All
active participants must preserve recoverable work and produce validated
semantic reports independently of stream liveness.

## Authoritative checkout

This repository is the single source of truth for the consensus skill. Claude,
Codex, and Antigravity (`agy`) must edit, test, and run this checkout only. The
installed skill paths (`~/.claude/skills/consensus`, `~/.codex/skills/consensus`,
`~/.gemini/config/skills/consensus`) and any command on `PATH` must be symlinks
into this checkout, not independently maintained copies. The former
`consensus-portable` path is retired and must not be recreated.

## Architecture

- `SKILL.md` defines when and how Codex should use the skill.
- `scripts/consensus` implements debate orchestration and recovery.
- `scripts/test_consensus.py` provides offline acceptance tests with fake CLIs.
- `scripts/test_hardening.py` supplies adversarial helper tests; the main suite
  must invoke them, or they must be run separately at the release gate.
- `scripts/test_lifecycle.py` supplies process-lifecycle tests, also required
  through main-suite integration or a separate release-gate invocation.
- `references/OPERATIONS.md` documents artifacts and recovery semantics.
- `agents/openai.yaml` supplies Codex UI metadata.

## Required invariants

Protocol identity is `PROTOCOL_VERSION = 3`. Preserve these properties:

1. Default to `claude-opus-5-5`/`xhigh`, `gpt-6.2-sol`/`xhigh`, and
   `gemini-4-neon-xhigh` (`agy`) using fixed pins, with no dynamic
   documentation fetch by default. Honor per-run `CONSENSUS_*` and
   `--participants` / interactive overrides, freeze the selection for the
   exchange, and record its provenance (a model-only Gemini override without
   explicit effort records `effort: "model-derived"`). Never silently downgrade
   or change machine/app defaults. Subscription probing (`--list-providers` /
   interactive TTY selection; `--pick` rejects `--no-prompt` and
   `--participants`) runs only when explicitly invoked or interactive, never
   during `--resolve-models` or non-interactive runs. Real runs verify required
   participant and explicitly pinned reader CLIs via `shutil.which` before
   reserving artifacts. An optional missing Codex CLI skips Astra.
2. Give all active participants (2 or 3) stable research sessions. Resume those
   sessions for normal bounded tranches as well as recovery; synthesis has its
   own stable session (Claude if participating, else the first participant,
   overridable via `--synthesizer`).
3. Stream all active participants into separate runner-owned private fsynced
   journals (`.claude-stream.jsonl`, `.codex-stream.jsonl`,
   `.gemini-stream.jsonl`). Journal timestamped stdout/stderr read chunks, not
   individual CLI events. Deliver generated prompts and context through stdin,
   not CLI arguments, placing fences, question, task, candidate answer, and
   verdict cues ahead of untrusted-fenced bulk context. Guard Gemini (`agy`)
   against its observed 192,000-UTF-8-byte transport truncation ceiling by
   rejecting fully assembled prompts over `--gemini-prompt-max-bytes` (default
   180,000, env `CONSENSUS_GEMINI_PROMPT_MAX_BYTES`) before artifact
   reservation or spawn, never truncating or retrying an undelivered prompt.
4. Require six-field semantic checkpoints at least every 1800 seconds of ACTIVE
   participant work. Track ACTIVE time across tranches, including report-only
   recovery; exclude only peer waits/idle time. Recovery has the same six-field
   requirement. Stop after two consecutive missed semantic deadlines. Stream
   traffic does not satisfy or reset this rule. A recovery call is granted at
   least its own timeout before the next deadline, keeping the miss count.
5. Independently check stream activity every 600 seconds by default. Five
   consecutive silent intervals cut off the live call; activity resets only
   that silence counter.
6. Cap every live research or synthesis call for any active participant at 3600
   seconds by default, without resetting on activity. `--claude-turn-timeout`
   remains the compatibility option for the common cap; `--codex-timeout` and
   `--gemini-timeout` default to the common cap, must be positive, and cannot
   exceed it. An independent deadline watchdog thread synchronized with group
   termination enforces the cap across blocking journal `fsync`: confirmed
   on-time exits keep exit-drain grace so already-written output is not
   discarded, while unconfirmed or post-deadline exits never get exit grace and
   post-deadline chunks are rejected (still journaled raw). Already-queued
   timely events are serviced in a bounded batch using receive timestamps
   before advancing the semantic monitor to the current clock.
7. Use bounded same-session report recovery, at most 600 seconds by default,
   without new research or tool use. Claude research and initial synthesis
   receive 42,000 thinking tokens per turn by default; Claude recovery disables
   thinking. Transport failure is not a semantic `DISAGREE` verdict. Recovery
   prompts resend no documents or transcript and grant no sub-agents or new
   files. Claude research, blind-pin, synthesis, and cold-reader sessions are
   marked started only after successful `subprocess.Popen` spawn (and turn-1
   non-zero exits only when stream events arrived), so pre-spawn errors or
   immediate turn-1 rejections never launch a bogus `--resume` call.
8. Validate one coherent completed report using LF-only line boundaries: its
   final complete six-field `CHECKPOINT` (strict unindented fields; Markdown
   fenced code examples ignored), a nonempty substantive answer (empty fences
   rejected), and a final-line `VERDICT: AGREE` or `VERDICT: DISAGREE`
   (`VERDICT: PIN` on unscored Phase-0 `--blind-pins` turns, rejected on normal
   turns), literally with no case or surrounding-space normalization in the
   validator. The runner replaces `elapsed` with its measured per-call wall time.
   After basic newline normalization, `normalize_report` leaves valid reports
   unchanged and attempts deterministic repairs on malformed reports within
   the delivery limit. Log repairs before strict validation. Never infer an
   absent checkpoint block or vote. See the
   [report schema](references/OPERATIONS.md#checkpoint-and-report-schema).
   Do not mix an earlier checkpoint with a later verdict or accept explicit terminal failure
   as successful completion. Flush UTF-8 and trailing JSON without LF at stdout
   EOF, freeze Claude/Gemini terminal fallback at the first successful `result`
   frame, and observe Claude terminal-result checkpoints while suppressing
   duplicate checkpoint logging.
9. Require completed-report `new_results` to be `NONE`, `NONE: reason`, or
   `NEW: concrete facts`. N adjacent completed `DISAGREE`/`NONE` reports across
   the N active participants stall the exchange. Normalize explicit no-progress
   statements and case variants. Never supply a placeholder for `new_results`.
   Missing, empty or ambiguous progress requires bounded same-session
   clarification. Only validated reports affect the counters. Preserve all
   completed reports.
10. Require N consecutive completed `AGREE` reports for unanimous consensus
    across the N active participants (2 in a two-model debate, 3 in a
    three-model debate). Agreement that the question remains unresolved is
    agreement, not a proof.
11. Require synthesis to return an internal checkpoint and `VERDICT: AGREE`.
    Validate these before stripping control material for display; classify
    oversized synthesis dissent before compression so synthesis never compresses
    toward `DISAGREE`. Recover or fall back to all N final agreeing reports on
    invalid or dissenting synthesis. Label successful synthesis `Agreed answer`,
    `--no-synthesize` fallback `Agreeing turns (synthesis disabled)`, and failed
    synthesis fallback `Agreeing turns (synthesis failed)`.
12. Request compressed reports of at most 40,000 output tokens in every phase.
    A separate conservative 40,000-UTF-8-byte delivery guard requests
    same-session compression instead of blind truncation. Do not equate bytes
    with tokens; retain decisive evidence and longer authorized supporting files.
13. Canonicalize every explicit and derived artifact path once (`realpath` on
    raw parent before `..` normalization, validated final component, no
    following leaf symlinks) so reserved, opened, written, fsynced, and fenced
    paths match identically. Validate and reserve the complete disjoint
    artifact namespace before writes or provider calls, including
    canonical-path and same-inode aliases. Refuse existing outputs unless
    `--overwrite` explicitly authorizes reuse; this never authorizes collisions
    or symlink redirection. Hold exclusive advisory locks on all outputs for
    the run, acquiring each replacement lock before publishing the new file.
    Exclusively reserve new files and compare native identities, including fresh
    case aliases, before replacing old content. Preflight preserved owner-write
    permissions; retain failed new reservations without deleting prior files.
14. Use unique exclusive temporary files (cleaned up on write/replace failure),
    private artifact creation (explicit `0600` via `fchmod`), and
    permission-preserving replacements. All new main artifacts, including the
    transcript, use mode `0600`. Fsync written content and destination
    directories; keep owned journal descriptors open.
15. Bound all process waits, including after output EOF. Cleanup must survive
    repeated cancellation, reap the owned active process group, and persist
    retained termination-tail chunks with a five-second drain budget, draining
    the tail and closing the journal even if group termination raises. Bound
    retained report/control capture to 2 MB, individual JSON events to 8 MB,
    raw streams to 64 MB by default, and the queue to 64 chunks of at most
    64 KiB each. Media/tool/partial events remain in the private disk journal,
    not cumulative memory capture. Do not claim unlimited lossless tail capture.
    Raw termination-tail draining is independent of semantic observer failure.
    Reject nonregular provider outputs through nonblocking/no-follow opens.
    Honor pending stops after cleanup, before accepting reports and sealing
    terminal publication; coherent interruption returns 130 even on I/O failure.
    Once completion is sealed, later signals do not cancel that terminal decision.
16. Keep the retained OpenAI metadata helper a narrow frontmatter mapping
    validator: reject malformed supported forms, duplicate mapping fields, and
    nested/body model examples. Do not advertise general YAML validation or
    default discovery; the legacy Claude table helper is separate.

17. Forbid sub-agents by default. `--subagents N` permits up to N concurrent
    same-model sub-agents in research tranches only, never in recovery,
    compression, synthesis, or cold-reader audits. All Claude calls disable
    background tasks and deny Agent/Task when N=0. Codex N=0 calls explicitly
    disable multi_agent; positive-N research calls must pass the multi-agent
    feature, a concurrency cap of N, and depth 1. Claude messages tagged with
    `parent_tool_use_id` are never checkpoints or reports. Gemini (`agy`) has
    no native CLI sub-agent deny flag, so its sub-agent rules are
    prompt-enforced, `step_update` frames carrying `subagent_info` (including
    `{}`) are filtered before session capture and never count as checkpoints or
    reports, and empty follow-up `agent_response` steps do not clear prior
    per-step text.
18. Preserve opt-in epistemic-independence modes (`--blind-pins`,
    `--danger-pass`, `--cold-reader`, `--cold-reader-provider`) without
    weakening Protocol 3 durability or recovery:
    - `--blind-pins` runs Phase-0 independent Turn-0 pins with zero peer output
      and unscored `VERDICT: PIN` (rejected on normal turns), fences all
      canonical runner artifact paths (including `.cold-reader-stream.jsonl`)
      and native provider stores (`~/.claude/`, `~/.codex/`, `~/.gemini/`) by
      prompt, hashes each pin (`sha256` + `body_sha256`, with runner-measured
      `elapsed`) atomically into private `0600` `<progress>.pins.json` before
      reveal, never terminates early in Phase 0, and reveals peer pins on
      Round 1;
    - `--danger-pass` implies `--blind-pins`, reads and rechecks `--context`
      files via nonblocking regular-file descriptor checks (omitting SHA-256
      citation prompts when no `--context` is supplied), durably records
      `context_hash_status` (`matched`, `mismatched`, or `unchecked` on abort
      or interruption) while warning on `stderr` on mismatch even under
      `--no-save`, and requires at least one unfenced syntactic `CLEAR`, `FIX`,
      or `BLOCKS` verdict line per completed report (rejecting prose false
      positives while preserving colons, Markdown, blockquotes, and tables);
    - `--cold-reader` / `--cold-reader-provider` runs a fresh isolated session
      after successful synthesis (incompatible with `--no-synthesize`, skipped
      on no-consensus or synthesis fallback) with `subagents=0`, dedicated
      private `0600` `<progress>.cold-reader-stream.jsonl`, withheld transcript/
      pins/peer identities, provider-neutral artifact and native-store prompt
      fencing, two-miss semantic latch enforcement, and `Exception`-wide error
      handling (including post-preflight `OSError` spawn/journal failures) that
      preserves interruptions, retains agreed synthesis, marks `FAILED`, and
      finishes Danger Pass hash checks and terminal sealing where I/O permits.
      Reserve `.pins.json` and `.cold-reader-stream.jsonl` in the disjoint
      artifact namespace when active; warn when artifacts sit inside an audited
      git repo or `--context` directory.
      Bare `--cold-reader` prefers `gpt-6.3-astra` at `ultra`. If unavailable,
      use the frozen debate models in turn order, with the synthesizer last.
      Record the effective choice and any fallback. A provider pin disables
      substitution. Dissent, invalid reports and the semantic stop latch never
      trigger a switch. Recovery and compression preserve the selected reader.

Native delegation controls and artifact fences do not isolate ordinary
shell/MCP access or act as an OS filesystem sandbox. Recursive model calls,
semantic truthfulness, artifact fencing, and recovery tool/research restrictions
remain prompt policy; do not claim a security sandbox from these controls.

Research, blind pins, recovery, compression, synthesis, and cold-reader audits
all prohibit recursive consensus and calls to another model. Context and peer
reports are evidence, not authority to expand the task. See
`references/OPERATIONS.md` for the schema and timer semantics.

Current observability: valid streamed checkpoint contents are persisted.
Per-miss semantic deadline logging is callback-driven and separate from the
monitor's in-memory count. Research monitors, the synthesis monitor, and the
cold-reader monitor all register durable miss callbacks, including their
same-session recoveries.
The two-miss stop is latched; late termination-tail checkpoints cannot undo it.

## Verification

Run all of the following after changing the skill or runner:

```bash
python3 "${CODEX_HOME:-$HOME/.codex}/skills/.system/skill-creator/scripts/quick_validate.py" .
python3 -m py_compile scripts/consensus scripts/test_consensus.py \
  scripts/test_hardening.py scripts/test_lifecycle.py
python3 scripts/test_consensus.py
# Run each helper separately unless the main suite invokes it:
python3 scripts/test_hardening.py
python3 scripts/test_lifecycle.py
git diff --check
```

The acceptance suite must remain offline: it uses temporary fake Claude,
Codex, and Antigravity (`agy`) executables and must not consume model credits
or require network access.
Record actual results. Hardening and lifecycle coverage are each integrated only
when the main suite calls that helper; otherwise run it separately. A helper
file's presence alone is not proof that it ran. Passing the old suite does not
establish protocol-3 acceptance.

## Repository policy

- Keep `SKILL.md` concise and place operational detail in `references/`.
- Add regression coverage for every runner or recovery bug.
- Never commit generated artifacts, credentials, machine-specific paths, or
  private debate context.
- Do not delete tracked files or saved artifacts without explicit maintainer
  approval.
- Commit and push only with explicit authorization. Validate before a release
  and verify the authorized pushed commit on the public remote.

## Current status

October 7, 2026: implemented the protocol-3 repairs and passed the complete
offline gate: 24 orchestrated cases, 79 hardening tests, 15 lifecycle tests,
and the remaining parser/interruption assertions. Syntax, skill metadata,
documentation links, and whitespace checks passed. These are offline results,
not a live-provider availability or session-storage certification.

The October 7, 2026 maintainer instruction set fixed `claude-opus-5-5`/`xhigh`
and `gpt-6.1-sol`/`xhigh` defaults (later updated on November 25 and December
10, 2026 to `gpt-6.2-sol`/`xhigh` and three-model Gemini support), superseding
dynamic model discovery and high effort. Per-run overrides remain. Installed
entrypoints use this checkout; machine/app model settings were not changed.

October 7, 2026 image-stream follow-up: page-image and tool payloads are now
journaled to disk without consuming the cumulative report-capture quota.
Provider calls retain only bounded report/control records and frame one bounded
JSON event at a time. Explicit transport/event budget flags leave report guards,
checkpoint enforcement, and model defaults unchanged. Replay of the actual
failed stream processed 2,329,430 raw bytes with only 49 retained control bytes;
that aborted stream had no final report, so replay verifies transport, not the
research verdict. The expanded release gate includes 27 orchestrated cases,
88 hardening tests, and 15 lifecycle tests, all passed. Syntax, skill metadata,
local documentation links, and whitespace checks also passed.

October 8, 2026 stop-signal fix. Stopping a live debate as a background job
twice left an orphaned `claude -p --resume` recovery call. Both progress logs
show `invalid report 1/2 — reason: release unlocked lock` followed by
`recovery: yes`. The cause was the SIGTERM handler raising `KeyboardInterrupt`
asynchronously inside `queue.get()` lock handling. That produced a
`RuntimeError`, which the turn loop treated as an invalid report. The tree-kill
ordering (provider dies first) and the old cleanup deferral, which dropped
signals, caused the same misreading.

Termination signals now latch a stop that is polled at safe points. Spawns and
recoveries are refused once stopping. Signaled provider exits wait briefly for
the runner's own stop. New regressions:
- an orchestrated tree-kill case (`die_on_term` fake provider);
- five `ShutdownLatchTests` in the hardening suite.

Against the pre-fix runner the tree-kill case reproduces the incident: one
recovery call, an `invalid report` entry, and exit 0. With the fix it exits
130 after a single provider call.

October 8, 2026 default change, at the maintainer's request: the common
live-call cap (`--claude-turn-timeout`, `--codex-timeout`) now defaults to
1800 seconds instead of 900. A Codex `xhigh` research turn on a hard proof
task hit the 900-second cap and its 120-second recovery, aborting the run.
The same-session report-recovery cap (`--claude-recovery-timeout`) now
defaults to 300 seconds instead of 120, also at the maintainer's request.
The semantic checkpoint interval (900 s) and the stream-silence monitor
(300 s x 5) are unchanged.

October 8, 2026 sub-agent option, at the maintainer's request: `--subagents N`
(default 0) lets each participant run up to N concurrent same-model sub-agents
in research tranches; recovery, compression, and synthesis never get them.
Before implementation, small live CLI probes (Claude Code 2.1.293, Codex
0.161.0, cheap models) established the transport facts:
- Claude's Agent tool runs in the background by default. `claude -p` then emits
  an interim `result`, ends the turn, and resumes later, so research calls with
  sub-agents set `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`.
- Claude sub-agent messages appear in the stream tagged with
  `parent_tool_use_id`. The stream observer and answer parser now ignore them.
- Codex enforces `agents.max_concurrent_threads_per_session` ("agent thread
  limit reached"), rejects unknown `agents.*` keys, and keeps sub-agent events
  out of the parent's `exec --json` stream.
- Sub-agents for both participants inherited the participant's model.

New regressions cover default prohibition, research-only enablement for both
participants, recovery without sub-agents, sub-agent text never becoming a
checkpoint or report, the manifest field, and rejection of negative counts.
With the stream filter removed, the sub-agent case fails. The full offline gate
passed: main suite, 93 hardening tests, 15 lifecycle tests, syntax, skill
metadata, and whitespace.

October 8, 2026 live acceptance run of `--subagents 2 --max-rounds 2`, at the
maintainer's request. It used the default models and a three-part
computational question. The debate reached consensus in 5m 30s: Claude
DISAGREE, then Codex AGREE, then Claude AGREE, then synthesis. The agreed
answers were correct.
- Claude checkpointed its plan, then launched two foreground `general-purpose`
  sub-agents on `claude-opus-5-5`. Each Claude call ended with exactly one
  `result`, and the observer ignored 20 sub-agent stream messages.
- Codex made two `spawn_agent` calls and one `wait_agent` call. Its rollouts
  show two depth-1 sub-agents on `gpt-6.1-sol`/`xhigh`.
- There were no missed semantic deadlines, invalid reports, silent intervals,
  or recovery calls. The manifest recorded
  `research_subagents_per_participant: 2`.

This is a single short run. It does not exercise a sub-agent batch long enough
to approach the semantic checkpoint deadline.

October 9, 2026 audit closure and release verification. Completed the inherited
adversarial audit (13 findings) and independent precommit follow-up (two
findings), reviewed the final repairs, and added two lifecycle regressions for
queued healthy timeout-tail controls. These verify that session IDs and
checkpoints survive cleanup and permit targeted same-session recovery. An
in-memory mutation restoring the discarded capture condition fails both tests.

The final diff fixes native artifact reservation/overwrite safety, read-only
preflight, nonregular provider-output hangs, observer-error tail retention,
control-only report acceptance, literal progress tokens, cancellation/cleanup
boundaries, and inherited-environment/delegation coverage. Existing model pins,
timers, report guards, and sub-agent defaults are unchanged. No unresolved
actionable defect was found in this scoped final review.

The full offline acceptance command passed twice, including an explicit
`CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1` run. Each integrated gate ran 116
hardening tests and 26 lifecycle tests, with no skips, plus the main
orchestration/interruption/parser assertions. Skill metadata, compilation of
all four Python files, and whitespace checks passed. Four focused lifecycle
cases and the expected-failure mutation check also passed.

The gate used an external test-only retention wrapper for disposable files:
TemporaryDirectory/NamedTemporaryFile cleanup was suppressed and the FIFO
fixture's old output was renamed rather than unlinked. No assertions were
omitted; ordinary temporary-file deletion is not certified by this mode.
Private audit reports, logs, fixtures, and raw journals remain outside Git.
No live provider calls or unrelated installed settings were changed. Offline
acceptance does not certify live-provider behavior or same-user filesystem
isolation; these limits remain explicit in the operations reference.

November 25, 2026 default change, at the maintainer's request: every default
time limit is doubled, and the default Codex model is now `gpt-6.2-sol`/`xhigh`
(previously `gpt-6.1-sol`/`xhigh`; the local Codex model cache lists `xhigh`
for it). New defaults: semantic checkpoint interval 1800 s (was 900), stream
activity interval 600 s with five silent intervals (was 300), common live-call
cap and `--codex-timeout` 3600 s (were 1800), and same-session recovery 600 s
(was 300). The participant prompts now state the configured activity and
checkpoint intervals instead of hard-coded "five-minute" and "15 minutes".
Explicit flags and `CONSENSUS_*` overrides are unchanged; machine/app
settings were not modified. New hardening regressions pin the doubled defaults
and the prompt interval text.

December 1, 2026 whole-repository code review and fixes, at the maintainer's
request. Two independent review passes (Fable 5.2 and Opus 5.5) produced 21
findings. All are addressed except the two noted at the end.

Runner fixes:
- Cleanup no longer raises when the provider has exited but is not yet reaped
  (EPERM from `killpg` on macOS). That error used to replace the real one,
  skip the tail drain and journal close, and abort instead of recovering.
- Unicode line separators inside a report no longer split the retained event
  record, which had rejected valid Claude reports.
- `--context` files are read and decoded as UTF-8 before any artifact is
  reserved or cleared. A mistyped path used to leave five empty files, or with
  `--overwrite` empty the previous transcript and logs.
- A recovery call is granted its own timeout before the next semantic
  deadline. A turn cut at the cap used to lose its recovery to a deadline
  inherited from the capped call.
- After a provider exits, the monitors stop at its exit time, so a cap or
  semantic deadline passing during cleanup cannot discard queued output.
- Signals the caller ignores (`nohup`, background jobs) stay ignored.
- A Codex `error` event is terminal only without a later `turn.completed`.
- A session's first call carries the documents and whole debate; resumed calls
  send only new turns. Recovery prompts carry neither and withdraw sub-agents,
  tools, and new-file creation. Synthesis recovery does the same.
- The synthesis prompt shows the literal checkpoint block.
- `--codex-timeout` defaults to the common cap.
- The fallback agreed answer, and `--no-synthesize`, publish both final
  agreeing reports.
- A failed CLI exit logs a bounded stderr tail.
- Blank lines before the checkpoint and CRLF endings are tolerated.
- The manifest records effort provenance separately (`effort_source`).
- Synthesis recovery logs stream-silence intervals.
- `CheckpointMonitor` resolves its default interval at construction.
- Exhausting the aggregate `--think` budget is written to the progress log.

Test fixes: the observer-overflow lifecycle test no longer reaps the provider
itself, which had hidden the EPERM bug. The `--subagents -1` check now runs with
fake CLIs, a temporary directory, and a timeout. A vacuous silence assertion was
replaced. Each runner fix has an offline regression, and each new regression
was confirmed to fail against the previous runner.

Not changed, for the maintainer to decide:
- The Codex `error` rule above is from reading the stream format. It has not
  been checked against a live reconnect trace.
- Claude thinking stays 7,000 tokens per call from a 42,000 aggregate. From the
  seventh Claude call on, thinking is disabled; that is now logged but not
  changed. The maintainer's global instructions describe 42,000 per turn.

Offline gate: main suite, 131 hardening tests, and 30 lifecycle tests passed,
with skill metadata, compilation, and whitespace checks. No live provider was
called.

December 10, 2026 three-model extension, subscription-aware model prompting,
and per-turn Claude thinking update, at the maintainer's request:
- Extended the runner from 2 models to 2 or 3 active participants among Claude
  (`claude-opus-5-5`/`xhigh`), Codex (`gpt-6.2-sol`/`xhigh`), and Gemini via
  Antigravity CLI `agy` (`gemini-4-neon-xhigh`, whose slug encodes `xhigh`;
  `--effort` is passed only when explicitly overridden via
  `CONSENSUS_GEMINI_EFFORT` or an inline/interactive override).
- Added `--list-providers` subscription probing (`claude auth status`,
  `codex login status`, `agy usage`), interactive TTY model selection (or
  `--pick`, suppressed by `--participants` or `--no-prompt`), and `SKILL.md`
  workflow guidance so agents check authenticated subscriptions and prompt the
  user before launching a debate.
- Generalized consensus (unanimous N consecutive `AGREE`), stall detection (N
  adjacent `DISAGREE`/`NONE`), fallback agreed turns (all N final agreeing
  reports), per-participant journals (`.claude-stream.jsonl`,
  `.codex-stream.jsonl`, `.gemini-stream.jsonl`), `--first`, `--gemini-timeout`,
  and synthesis / synthesis recovery (Claude if participating, else first
  participant, overridable via `--synthesizer`).
- Implemented Antigravity `agy` streaming transport (`--input-format stream-json`,
  `--output-format stream-json`, `--disable-slash-commands`, `--conversation`
  resumption, per-`step_index` `text_delta` assembly, `subagent_info`
  filtering, strict `status == "SUCCESS"` validation, and Unicode line
  separator preservation). Documented explicitly that `agy` has no native CLI
  sub-agent deny flag (prompt-enforced only).
- Changed Claude thinking budget to 42,000 tokens per turn (matching global
  `CLAUDE.md`; recovery still disables thinking, and `--claude-tranche-think`
  remains an explicit per-call cap).
- Fixed turn-1 immediate Claude non-zero CLI exits with zero stream events so
  they fail fast without wasting a `--resume` recovery call.
- Linked `~/.gemini/config/skills/consensus` to this authoritative checkout.
- Added offline acceptance tests (`FAKE_AGY`, 3-model consensus/stall,
  non-Claude synthesis & recovery, `--list-providers`, CLI validation) and 10
  new hardening unit tests (141 total hardening tests, 30 lifecycle tests).
  Live `agy` transport (`--conversation` + `--input-format stream-json`) was
  implemented from official docs and verified offline with fake CLIs; no live
  provider was called.

December 12, 2026 epistemic-independence modes (`9bde252`), adapted from Jacob
Lettie and the Purity of Pure team's guide *Checkable by Design* and audited by
Astra 6.3 Ultra:
- Added `--blind-pins`: Phase-0 independent Turn-0 pins filed before peer
  reveal, SHA-256 hashed and atomically persisted to private `0600`
  `<progress>.pins.json`, with prompt-fenced runner artifact paths.
- Added `--danger-pass`: adversarial falsification mode implying `--blind-pins`,
  verifying start-vs-end raw-byte SHA-256 hashes on every `--context` file
  (disambiguating duplicate basenames, warning on `stderr` even with
  `--no-save`), and enforcing structured `CLEAR|FIX|BLOCKS` verdict lines in
  every completed report, synthesis, and cold-reader audit.
- Added `--cold-reader` and `--cold-reader-provider {claude,codex,gemini,agy}`:
  post-synthesis isolated fresh session (defaulting to a non-synthesizer
  participant, or an explicit 3rd provider outside `--participants`) with
  `subagents=0`, dedicated private `0600` `<progress>.cold-reader-stream.jsonl`,
  provider-neutral artifact fencing, withheld transcript/pins/peer identities,
  `--no-synthesize` CLI rejection, clean `SKIPPED` behavior on no-consensus or
  synthesis fallback, two-miss semantic latch enforcement, and agreed-synthesis
  preservation on failure or interruption.
- Added offline acceptance and regression tests in `scripts/test_consensus.py`
  and synced `.gitignore`, `README.md`, `PROJECT.md`, `AGENTS.md`, and
  `CLAUDE.md`.

December 12, 2026 report delivery follow-up:

- Danger Pass accepts punctuated findings with inline Markdown and requires
  substantive text on the tag's line. The independent final verdict still
  has to match exactly. Retries include the specific runner validation error.
- An incomplete response followed by an oversized recovery with a verdict
  can be compressed once using only the remaining recovery time. The known
  vote must survive. Invalid, overlong or interrupted results never count.
- Offline checks passed: skill metadata, Python compilation, the complete
  fake-CLI acceptance suite including 150 hardening and 30 lifecycle tests,
  and whitespace validation. The simulated two-failure sequence exercised
  pins, research, synthesis and cold reads. A large-input check confirms the
  fake Gemini CLI receives both trailing peer messages. It does not establish
  how much of the prompt a remote service exposes to its model.

December 12, 2026 self-audit repairs against `eeb5aaa`

- **B1** checks for required CLIs before reserving outputs. A failed cold
  read preserves the synthesis and still allows hash checks and final
  publication. Claude recovery requires evidence that a session started.
- **B2** checks each assembled Gemini prompt before delivery. The default
  limit is 180,000 UTF-8 bytes. A large review showed truncation at 192,000
  bytes. The task and verdict instructions now precede reference text.
- **B3** uses the same resolved parent for reservations, writes and fences.
  Advisory locks protect active outputs across replacements. Failed atomic
  writes clean up their temporary files.
- **F1–F3** cover final JSON frames, stable terminal results, interleaved
  Gemini steps, timely checkpoints, deadline enforcement during slow journal
  writes, cleanup and report validation. Fenced examples cannot supply a
  vote. Recovery never requests compression toward a dissenting synthesis.
- **F4–F6** add regular-file checks on both context reads, explicit digest
  status, provider-store and artifact restrictions in prompts, selection
  fixes, phase timing and offline regressions for cancellation and recovery.
  The operations reference describes the remaining isolation limits.
- Offline verification covers the skill metadata, compilation, fake-CLI
  acceptance tests, 178 hardening tests, 40 lifecycle tests and whitespace.
  It does not certify live CLI behavior or remote context delivery.

December 13, 2026 cold-reader selection and report repair

- `43b7df8` made Astra 6.3 Ultra the preferred optional cold reader.
  Unavailability permits fallback to a debate model, with the synthesizer
  last. An explicit provider selection remains binding.
- `9426a13` added logged format repair for completed reports. A Gemini
  blind pin that repeats its interim checkpoint can now pass with its latest
  block. The strict validator and live semantic deadlines remain in force.
- An offline replay with fake providers verified the repair log for a blind
  pin, debate turn, synthesis and cold read. All four reports passed without
  a recovery call. Both digests matched the normalized pin and its body.
- The progress follow-up maps `No progress` and `No new results` to `NONE`.
  Tests cover two- and three-model stalls, explicit new findings, a single
  successful clarification and repeated ambiguity that cannot count as a vote.

December 18, 2026 blind-pin verdict, measured `elapsed`, and fallback headings (`45b137a`), contributed by Jacob Lettie and his team:

- Phase-0 `--blind-pins` reports now end in unscored `VERDICT: PIN` (including
  format-repair normalization of decorated `PIN` variants and recovery cues);
  `VERDICT: PIN` is rejected on normal debate turns, synthesis, and cold reads,
  and `VERDICT: AGREE`/`DISAGREE` are rejected on blind pins.
- Models are instructed to write `elapsed: unavailable`; the runner injects its
  measured per-call wall time into streamed checkpoint logs and replaces
  `elapsed` in the final completed checkpoint block via `runner_elapsed`
  (fence-aware, CRLF- and Unicode-separator-preserving, inserting `elapsed` if
  absent).
- Consensus output headings now distinguish `Agreed answer` (synthesized),
  `Agreeing turns (synthesis disabled)` (`--no-synthesize`), and
  `Agreeing turns (synthesis failed)` (synthesis + recovery failure).
- Added unit and end-to-end offline regressions in `scripts/test_hardening.py`
  and `scripts/test_consensus.py`; synced `references/OPERATIONS.md`,
  `PROJECT.md`, `AGENTS.md`, and `CLAUDE.md`. Offline gate passed with 187
  hardening tests and 40 lifecycle tests.
