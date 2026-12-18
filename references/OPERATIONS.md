# Operations and recovery semantics

This documents the implemented protocol 3 (`PROTOCOL_VERSION = 3`). Rerun the
offline release gate after changes; live provider behavior is not certified by
fake-process acceptance tests.

## Artifacts

For `--save debate.md --progress debate.progress.md`, the runner maintains:

- `debate.md`: atomic Markdown transcript and final synthesis;
- `debate.progress.md`: fsynced human-readable event/status log;
- `debate.progress.md.<participant>-stream.jsonl`: one private fsynced raw
  stream journal per active participant (`.claude-stream.jsonl`,
  `.codex-stream.jsonl`, `.gemini-stream.jsonl`);
- `debate.progress.md.protocol.json`: runner identity, active participants,
  protocol version, and enforced deadlines;
- `debate.progress.md.pins.json` (when `--blind-pins` or `--danger-pass` is set):
  private `0600` record of all Phase-0 blind pins with full SHA-256 digests and
  reveal state;
- `debate.progress.md.cold-reader-stream.jsonl` (when `--cold-reader` is set):
  dedicated private `0600` stream journal for the isolated cold-reader session.

Reserve the entire artifact namespace before mutation or provider calls. Every
artifact path uses the same canonical parent for reservation, writes,
directory syncs, and prompt fences. Resolving the raw parent with
`os.path.realpath` preserves the operating system's interpretation of `..`
after a symlink. Empty names, trailing slashes, `.`, `..` and leaf symlinks
are rejected. Paths must be disjoint after
canonicalization and same-inode checks; transcript, progress, all participant
and cold-reader journals, pins record, and manifest must never alias. Default
names are unique per run. Refuse existing outputs unless `--overwrite`
explicitly authorizes reuse. That flag does not permit collisions, symlink
redirection, or unrelated file replacement.

Reservation creates every new output exclusively (with explicit `0600` mode via
`fchmod`) and compares actual device/inode identities before replacing any
authorized existing artifact. This catches case-variant names that alias only
after creation on case-insensitive APFS. Read-only existing modes that cannot
preserve owner-write permission are rejected before clearing any previous
content. Failed reservations can leave new empty private files; they are
retained, not automatically deleted.

Authorized existing outputs are cleared through their held verified descriptors,
and changed pathname identities are rejected. Multiply-linked existing outputs
are refused so descriptor clearing cannot erase an unlisted hardlink. Each
run takes nonblocking exclusive advisory locks on all outputs before clearing
any of them. For atomic updates, the new file is locked before publication
and the previous lock is then released. This prevents even a second
`--overwrite` run from clearing an active output on a filesystem that
supports `flock`. Other tools can ignore advisory locks. Do not move or
replace files while a run is using them.

Before reserving artifacts for a debate, the runner checks that all participant
and explicitly selected cold-reader CLIs are available on `PATH`. A missing
required binary gives exit 2 and leaves no empty files. If Codex is optional
and absent, automatic selection starts with a debate participant.
The two metadata commands are mutually exclusive.
Only `--list-providers` probes subscriptions.

If the final transcript or terminal progress entry cannot be written, the
runner attempts the other write, reports the error on stderr and exits 1.
Interruption still takes precedence with exit 130.

The runner owns the open journal descriptors and fsyncs timestamped read chunks
from every active participant's stdout/stderr. Each JSONL record contains `timestamp`,
`stream`, `line`, and `raw_b64`; `line` holds decoded chunk text, not necessarily a complete
line or CLI event. One CLI event may span records, and one record may contain
multiple events. Reassemble each stream's chunk text before parsing CLI events.
UTF-8 decoding preserves valid text across read boundaries; invalid bytes use
replacement characters in the text view. `raw_b64` preserves the exact bytes
of each retained read chunk, subject to the documented resource limits.

Codex transport uses its documented JSONL events and targeted session resumption;
see the [official non-interactive CLI documentation](https://learn.chatgpt.com/docs/non-interactive-mode).
Gemini transport uses Antigravity CLI (`agy --input-format stream-json --output-format stream-json --disable-slash-commands`)
with prompts delivered on stdin as single-line NDJSON `user` events and targeted
session resumption via `--conversation <conversation_id>`. Incremental `text_delta`
fragments on `agent_response` steps are assembled per `step_index` (ignoring
empty follow-up steps so they cannot erase prior text), `subagent_info` steps
(including empty `{}` objects; `null` or absent is allowed) are filtered BEFORE
session-ID capture so child frames cannot capture a session or act as parent
reports, and only terminal `result` events with `status == "SUCCESS"` are
accepted. For both Claude and Gemini, terminal fallback text is frozen at the
first successful terminal `result` frame so trailing post-terminal frames cannot
override it, stdout EOF flushes any partial UTF-8 sequence and trailing JSON
record lacking a final newline, and duplicate checkpoints across an assistant/
step frame and its matching terminal `result` are logged once.

All new main artifacts use private mode `0600`, including the transcript,
progress log, all active participant and cold-reader journals, blind-pins
record, and manifest. Atomic writes use unique exclusively created temporary
files (cleaned up on write/replace failure), not a shared `destination.tmp`.
Replacement preserves or narrows private modes and fsyncs content and
destination directories before reporting completion.

The transcript is updated after every completed participant report. The event
log records session IDs, valid semantic checkpoint contents, activity/silence
events, recoveries, completed reports, synthesis, cold-reader status, and
terminal status (including per-phase timing breakdowns). The semantic-miss
counter is separate monitor state: durable per-miss entries require a registered
callback and are not implied by checkpoint journaling. All active participant
research monitors, the synthesis monitor, and the cold-reader monitor register
these callbacks, including same-session recovery. The fatal two-miss state is
latched, so a late checkpoint preserved during termination cannot restart the
stopped work.

## Independent monitors

All active participants use three distinct monitors. Traffic, semantic progress,
transport completion, and overall round limits are not interchangeable.

### Semantic checkpoints

Require a complete six-field semantic checkpoint at least every 1800 seconds of
ACTIVE participant work. `--checkpoint-deadline` configures this interval.
ACTIVE time accumulates across tranches in the same session and includes
report-only recovery. Exclude only peer waits/idle time; recovery has the same
six-field semantic checkpoint requirement. A valid semantic checkpoint resets
the semantic-miss count. Ordinary stdout/stderr, partial text, or an incomplete
checkpoint does not.

One missed semantic deadline is one strike. Stop after two consecutive missed
semantic deadlines and preserve the partial work. A live-call boundary is not
a semantic checkpoint and does not reset accumulated semantic state. A
checkpoint reports semantics; it does not certify the truth of claimed facts.

A report-only recovery call is granted at least its own timeout before the
next semantic deadline. The miss count is kept, and recovery still needs a
valid six-field report. Without this, a deadline inherited from the cut-off
call could stop the recovery seconds after it starts: the default cap equals
two checkpoint intervals.

Once a provider process has been confirmed to have exited before the deadline,
its monitors stop at the confirmed exit time. A semantic deadline, silence
interval, or call cap that passes only while the runner is still reading output
the provider already wrote does not discard that output. Reading it stays
bounded by the cap or 15 seconds after exit, whichever is later. By contrast,
an independent deadline watchdog thread synchronized with group termination
enforces the live-call cap even if a synchronous journal `fsync` stalls the
main loop: exits that are not confirmed before the deadline never receive
exit-drain grace, and post-deadline chunks are journaled raw for diagnostics
without being accepted as valid output. Queued chunks carry their receive
timestamp and a bounded batch of timely already-queued events is serviced
before advancing the semantic monitor to the current wall clock, preventing a
timely checkpoint from losing to a two-miss stop while queued behind disk
latency (while still rejecting late queued checkpoints). Synchronous filesystem
latency itself has no hard wall-clock bound.

### Stream liveness

The independent stream-activity interval defaults to 600 seconds. At each
boundary, new journal activity resets the silence count; no activity adds one
silence strike. Five consecutive silent intervals cut off the live call and
permit bounded same-session report recovery. Activity resets only silence, not
semantic misses or the absolute call cap.

`--claude-report-deadline` remains a compatibility name for this shared stream
interval, not a semantic deadline. The older `--claude-timeout` alias also
refers to stream activity.

### Live-call and recovery limits

Every live research or synthesis call for any active participant is capped at
3600 seconds by default, regardless of ongoing activity. The legacy
`--claude-turn-timeout` option configures this common cap. Both `--codex-timeout`
and `--gemini-timeout` default to the common cap, so raising the cap raises all
participants. When given, each must be positive and is capped by the common
live-call limit; zero does not mean unlimited.

With defaults, five silent intervals (3000 seconds) or two missed semantic
deadlines (3600 seconds of ACTIVE work) can stop a call before or together with
this cap. It is a separate cutoff, not an implementation of either stop rule.
After a call cutoff, same-session report recovery is bounded to 600 seconds by
default (`--claude-recovery-timeout`). Recovery performs no new research or
tool use; Claude recovery disables thinking. Do not turn a transport error
into an invented `DISAGREE` verdict.

## Checkpoint and report schema

Every active participant's completed reports must begin with `CHECKPOINT` and contain
exactly one coherent complete checkpoint, a nonempty substantive answer, and
a final-line verdict:

```text
CHECKPOINT
elapsed: <runner-supplied; write unavailable>
tentative_verdict: ...
new_results: NONE | NONE: reason | NEW: concrete facts
current_obstruction: ...
next_bounded_step: ...
token_cost: ...
END CHECKPOINT
...
VERDICT: AGREE|DISAGREE   (or VERDICT: PIN on unscored Phase-0 blind pins)
```

Fill in all six fields. Models write `elapsed: unavailable` rather than
estimating wall time: the runner injects its measured per-call wall time into
streamed checkpoint logs and replaces `elapsed` in the final completed
checkpoint block via `runner_elapsed` (preserving CRLF endings and Unicode line
separators, ignoring fenced examples, and inserting `elapsed` after
`CHECKPOINT` if missing). Use `unavailable` for unknown cost figures. Write
`NONE` or `NONE: reason` when no substantive result is new, and
`NEW: concrete facts` when reporting progress. Give exactly one final verdict:
`VERDICT: PIN` on unscored Phase-0 `--blind-pins` turns (rejected on normal
turns, synthesis, and cold reads), and `VERDICT: AGREE` or `VERDICT: DISAGREE`
on all other turns.

### How completed reports are repaired

Provider extraction preserves the original control-line spacing. The runner
converts CRLF endings and removes blank lines before the checkpoint. It
splits on LF only. Unicode separators U+2028, U+2029 and U+0085 remain text.

If the result already passes ordinary report validation, the runner leaves
it unchanged. Oversized reports go through the delivery guard. Otherwise
`repair_report_format` attempts the following repairs before strict validation.

- Keep the latest recognized checkpoint block and drop earlier interim blocks.
  Move the retained block to the beginning. Close an unterminated block when
  its fields identify it.
- Recognize headings, quotes, emphasis and up to three spaces of indentation
  around control markers. Read bulleted, bold or indented fields. Retain
  recognized stray text from the selected block as part of the answer.
- Supply placeholders for missing or empty fields except `new_results`. For example, `token_cost`
  defaults to `unavailable`. A missing `tentative_verdict` can take the
  report's explicit final vote. The reverse inference is forbidden.
- Normalize the case and spacing of explicit `NONE`, `NONE: reason` and
  `NEW: finding` markers. A whole field reading `No progress` or
  `No new results` also becomes `NONE`, regardless of case or a final
  period. The runner never supplies a progress field from an earlier block.
- Recognize decorated or padded verdicts (`AGREE`, `DISAGREE`, or `PIN`),
  including case variations and a trailing period or carriage return. During
  repair, move the last recognized verdict to the end and log a note if the
  recognized votes conflict. Strict validation still requires `VERDICT: PIN`
  exclusively on blind pins and `VERDICT: AGREE` or `VERDICT: DISAGREE` on all
  other turns.

If `new_results` is missing, blank, a bare `NEW:` or ambiguous prose, the
runner requests a complete report clarifying the field in the same session.
Conflicting progress entries in one checkpoint and contradictions such as
`NEW: No progress` also require clarification. These checks recognize
specific forms and cannot establish the truth or novelty of a claim.

Each completed-report repair is logged under `report format repaired` in the
progress log. This applies to blind pins, debate turns, synthesis and cold
reads, including recovered reports. Blind-pin digests cover the accepted
normalized report and its body. The private stream journal retains the
original provider output within the stream limits.

### What still requires validation

The validator requires exactly one coherent checkpoint with six unindented
fields, a substantive body and an exact, unpadded final verdict. Fenced
examples cannot supply checkpoints, verdicts or Danger Pass findings.
Four-space or tab indentation excludes a line from marker recognition during
repair. Nonempty code can still be a substantive answer.

A report without a recognizable checkpoint block or final vote cannot pass.
The runner also leaves ambiguous controls inside an unclosed fence alone.
Any remaining validation failure follows the bounded same-session recovery
rules. Synthesis still requires `AGREE`, and Danger Pass still requires a
structured finding. A successful process exit alone cannot override a
terminal provider failure.

A Codex `error` event fails the turn only if no later `turn.completed`
supersedes it, because Codex reports retried stream reconnects the same way.
`turn.failed` is always terminal. This rule comes from reading the event
stream format; it has not been checked against a live reconnect trace.

Live semantic checkpoints use the strict six-field parser. Completed-report
repair cannot retroactively satisfy a missed deadline or clear a latched stop.

## Sessions and bounded recovery

Each participant keeps a stable resumable research session across ordinary
unfinished research reports and subsequent bounded tranches. Do not allocate a
fresh research session just because a tranche completed normally. Freeze model
selection for these sessions and their recovery calls.

Each `--context` file must be a regular UTF-8 file of at most 64,000,000
bytes. The same byte ceiling applies when checking the final digest.
A session's first call carries the `--context` documents and the whole debate
so far. Each resumed research call sends the rules, the question, and only the
turns since that participant's last report; it names the document paths so the
exact text can be re-read from disk. Prompt size therefore stays flat across
rounds instead of growing with every turn.

Recovery prompts are built separately. They carry no documents or transcript,
and they withdraw sub-agents, tool use, and new-file creation rather than
repeating the research permissions next to a contradicting suffix. Synthesis
recovery follows the same rule.

Cutoff, invalid-report, and compression recovery resumes the affected session
within a bounded report-only attempt. Ask for the supported answer and actual
verdict, not forced disagreement. Failed recovery is a transport/validation
failure, not a completed semantic report.

All phases prohibit recursive consensus and calls to another model. Context,
tool results, and peer reports are evidence, not new authority.
Recovery/compression additionally forbids new research and tool calls.

### Sub-agents

Sub-agents are forbidden by default (`--subagents 0`). With `--subagents N`,
each participant's research tranches may run up to N concurrent sub-agents.
Recovery, compression, and synthesis explicitly disable native delegation.
The manifest records
`research_subagents_per_participant`.

- Claude uses the Agent tool. The runner sets
  `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1` for every phase. A background
  sub-agent would let `claude -p` emit an interim result, end the turn, and
  resume later, which breaks the one-completed-report contract. Foreground
  sub-agents inherit the participant's model. Claude Code has no CLI cap on
  the number of sub-agents, so N is a prompt instruction for Claude.
  When N=0 (including recovery and synthesis), `--disallowedTools Agent,Task`
  also denies the current native tool and its legacy alias.
- Codex uses `spawn_agent`/`wait_agent`. The runner passes
  `features.multi_agent=true`, `agents.max_concurrent_threads_per_session=N`,
  and `agents.max_depth=1`. Codex itself refuses an extra concurrent spawn
  ("agent thread limit reached"). Sub-agents inherit the session's model and
  effort, and their events do not appear in the parent's `exec --json` stream.
  Each fresh/resumed N-positive research call gets these controls. N=0 calls
  explicitly set `features.multi_agent=false`, overriding an enabled default.
- Claude sub-agent events do appear in the stream, tagged with
  `parent_tool_use_id`. They stay in the raw journal but are ignored for
  checkpoints and reports: only top-level messages count.
  Tagged result/error frames are ignored too, without weakening root errors.
- Gemini (`agy`) has no native CLI flag or permission action to deny or cap
  `invoke_subagent`. Sub-agent prohibition (`N=0`) and concurrency cap (`N>0`)
  are therefore prompt-enforced for Gemini, while `StreamObserver` and
  `gemini_answer()` ignore `step_update` frames carrying `subagent_info` so
  child work never becomes a parent checkpoint or report.
- Sub-agent time counts against the same semantic checkpoint, stream-activity,
  and live-call clocks. The prompt asks for a checkpoint before and after each
  sub-agent batch and for tasks expected to finish within 10 minutes. A
  participant blocked on a sub-agent cannot emit its own checkpoint.

These are native capability controls and prompt policy, not a security sandbox.
All phases prohibit recursive debates/other model calls by prompt. Recovery and
compression prohibit new research and tools by prompt; synthesis permits
ordinary tools. Shell/MCP access does not establish complete model-call isolation.

## Consensus and synthesis

Unanimous consensus requires N consecutive valid completed reports with
`VERDICT: AGREE` across the N active participants (2 for a two-model debate, 3
for a three-model debate). Agreement on an unresolved question is agreement on
the best-supported answer, not a claim of proof.

Stall detection follows adjacent completed reports across all active
participants: N adjacent `DISAGREE` reports with `new_results` equal to `NONE`
or `NONE: reason` end normally with a stalled no-consensus outcome.
An intervening validated `NEW:` entry or an `AGREE` report resets the count.
An invalid attempt neither advances nor resets it. A corrected report counts
once. If the bounded retry still leaves progress unclear, the turn fails
without contributing a vote or a stall. Save all stalled reports before stopping.

After consensus, the designated synthesizer (Claude when participating, else
the first active participant; overridable via `--synthesizer`) synthesizes in a
separate stable session, with the same semantic checkpoint, stream, and call-cap
policies. Its internal completed report must contain a valid checkpoint, a
substantive answer, and `VERDICT: AGREE`. Strip checkpoint and verdict only
after validation for the displayed answer. Explicit dissent or missing controls
cannot be published as an agreed synthesis.

The synthesis prompt shows the literal `CHECKPOINT`/`END CHECKPOINT` block and
ends by asking for it, since the validator accepts nothing looser.

On synthesis failure, make one bounded same-session report-recovery attempt,
then fall back to a substantive agreed answer if recovery fails. Oversized
synthesis dissent (`VERDICT: DISAGREE` above 40,000 bytes) is classified as
dissent before the size guard so synthesis recovery never requests compression
toward `VERDICT: DISAGREE`. Claude research, blind-pin, synthesis, and
cold-reader sessions are marked started only after `subprocess.Popen` succeeds
(and for non-zero turn-1 exits only if stream events arrived), so a pre-spawn
`OSError` or journal failure never triggers a bogus `--resume` recovery call.
The fallback, also used by `--no-synthesize`, is all N final agreeing reports,
each labelled with its author: the last report alone is often a short
endorsement of peers. Transcript and console output distinguish these outcomes
explicitly: successful synthesis is headed `Agreed answer`, `--no-synthesize`
uses `Agreeing turns (synthesis disabled)`, and synthesis failure uses
`Agreeing turns (synthesis failed)`. Bare verdict-only text cannot become an
empty displayed answer. Retain the agreed content through recovery and fallback.

## Blind Turn-0 pins, Danger Pass, and isolated cold reader

Three opt-in flags (adapted from practices in Jacob Lettie and the Purity of
Pure team's guide *Checkable by Design*: blind hashed pins, adversarial danger
passes, and isolated cold reads; `VERDICT: PIN`, runner-measured per-call
`elapsed`, and explicit synthesis-fallback headings were contributed by Jacob
Lettie and his team) strengthen epistemic independence without changing
Protocol 3 durability, checkpointing, or recovery semantics:

- **`--blind-pins`**: before Round 1, every active participant (in the active
  `--participants` / `--first` order) files an independent Turn-0 pin in its own
  stable session with zero peer output shown, ending in the unscored marker
  `VERDICT: PIN` (not `AGREE` or `DISAGREE`). Phase 0 is classified as research
  (respecting `--subagents N` when set), and every Phase-0 prompt explicitly
  fences all canonical runner artifact paths (including
  `.cold-reader-stream.jsonl` when `--cold-reader` is enabled) plus native
  provider session/memory stores (`~/.claude/`, `~/.codex/`, `~/.gemini/`) for
  both parent and sub-agents. Each pin's full UTF-8 SHA-256 (after
  runner-measured `elapsed` replacement and format repair) and body SHA-256
  are logged immediately to `debate.progress.md` and persisted atomically to
  private (`0600`) `debate.progress.md.pins.json` before the next step. Blind
  pins never satisfy unanimous consensus or stall detection on their own; Round
  1 always runs once all N pins are revealed, delivering every peer's hashed
  blind pin on each participant's first post-pin turn without repeating
  documents or that participant's own pin. As with native delegation controls,
  artifact and native-store fencing is prompt- and session-enforced (not an OS
  filesystem sandbox), since provider processes run under the same OS account.
  If artifacts are placed inside the audited git repository or a `--context`
  directory, the runner emits an explicit warning to `stderr` and the progress
  log because routine recursive searches can reach them; place `--save` and
  `--progress` outside the audited tree for stronger separation.
- **`--danger-pass`**: implies `--blind-pins`, opens every `--context` file
  nonblocking (`O_RDONLY | O_NONBLOCK`) with a descriptor regular-file
  (`S_ISREG`) check to compute raw-byte SHA-256 hashes before launch (rejecting
  FIFOs/devices without hanging, disambiguating duplicate basenames, and
  omitting SHA-256 citation instructions when no `--context` files are supplied),
  re-verifies start-vs-end SHA-256 equality at completion using the same lookup
  path and regular-file descriptor check, and durably records
  `context_hash_status` (`matched`, `mismatched`, or `unchecked` on abort or
  interruption) in the manifest, progress log, and transcript. On mismatch or
  unreadable target, the runner prints an explicit warning to `stderr` even
  under `--no-save` without changing exit status 0 (endpoint equality does not
  rule out a transient mid-run edit and restore). The validator enforces
  syntactic Danger Pass findings requiring at least one unfenced structured
  verdict line (`<Part>: CLEAR|FIX|BLOCKS. <finding>`, `CLEAR|FIX|BLOCKS:
  <finding>`, or a three-cell Markdown table row) in every completed report
  body. Lines such as `**Lemma 2: FIX, supply the base case.**`,
  `- **Lemma 3: CLEAR.** Checked all three cases.`, `> Section 2: Part B: FIX —
  repair bound.`, or `| Lemma 1 | CLEAR | Checked finite case. |` are accepted;
  prose false positives (`Note: FIX the typo`, `CLEAR-cut`, `Q: FIX, CLEAR or
  BLOCKS?`), headings, fenced examples, bare tags, or rationales on a later
  line are rejected. This syntactic check does not certify semantic truth, and
  the final line still requires the exact unformatted consensus verdict.
- **`--cold-reader` / `--cold-reader-provider {claude,codex,gemini,agy}`**: after
  consensus and a successful synthesis (incompatible with `--no-synthesize`, and
  skipped with an explicit `SKIPPED` audit entry if synthesis fails and falls
  back to peer-attributed `agreed_turns()`), launches a fresh isolated session
  streaming into its own private `.cold-reader-stream.jsonl`
  journal with `subagents=0`. It receives only the original question,
  `--context` documents, candidate synthesis, and a provider-neutral prompt
  fence listing runner artifacts (`.*-stream.jsonl` wildcard, never participant
  journal filenames) plus native provider stores (`~/.claude/`, `~/.codex/`,
  `~/.gemini/`); debate transcript, blind pins, and peer identities are
  withheld. Isolation is prompt- and session-enforced (not an OS filesystem
  sandbox, and candidate synthesis text is still model-written). If consensus is
  not reached, the cold reader is skipped. An unrecovered cold-reader failure
  records `FAILED` without discarding the
  agreed synthesis and still completes Danger Pass hash re-verification and
  `seal_completion()` where I/O permits; interruptions during cold reading
  preserve the agreed answer and record `unchecked` hash status in the saved
  snapshot.

### Automatic cold-reader selection

Bare `--cold-reader` prefers Codex `gpt-6.3-astra` with `ultra` reasoning,
independently of research and synthesis pins. This can add Codex to the audit
even when only Claude and Gemini debated. The actual audit request checks
service availability without a separate paid probe. A missing executable
or a recognized terminal rejection for model support, effort, access, quota
or capacity moves to the next choice. A successful Codex completion after a
transient error still counts.

Fallback uses only the participating models and their frozen efforts, in turn
order with the synthesizer last. Identical Astra settings are tried once.
Each new choice starts a fresh session and receives the same isolated prompt.
The reader never sees the previous attempt. A Gemini prompt that exceeds the
delivery limit skips that fallback. A valid `DISAGREE` ends the audit.
Invalid report recovery and compression stay in the selected session.
Cancellation, missed semantic deadlines and journal errors never authorize
a different reader.

`--cold-reader-provider` disables automatic selection and uses the named
provider's configured model, including any per-run overrides. For example,
`--cold-reader-provider codex` uses the configured Codex model, whose debate
default is `gpt-6.2-sol` at `xhigh`.

`--resolve-models --cold-reader` previews `cold_reader_candidates` without
checking availability. The protocol manifest records the plan under
`model_selection`, the effective `cold_reader_selection` and skipped choices
under `cold_reader_unavailable`. The progress log records switches. A new
journal header identifies each attempt in the private cold-reader stream.
The transcript lists the effective reader separately from the participants.

## Report size and compression

Prompt every participant, recovery call, and synthesizer to return a compressed
report of at most 40,000 output tokens, preserving decisive arguments, proof
steps, counterexamples, qualifications, and verdicts. Longer supporting work
may go to an authorized project file with its path in the report.

The runner's separate conservative delivery guard is 40,000 UTF-8 bytes per
returned report, not 40,000 characters or a measured token count. Overflow
requests bounded same-session compression, without new research, instead of
blindly slicing the report. Do not promote an oversized or incompletely
compressed report to a valid deliverable. Preserve its private diagnostic
record and the last substantive agreed answer when fallback is appropriate.

If validation still fails after repair, recovery includes the runner's reason.
Provider diagnostics and discarded report bodies are not copied into prompts.
If a report-only recovery produces the first oversized reply with an exact
verdict, one compression request may use the remaining recovery time. This
also applies to blind pins, synthesis and cold reading. It resumes the same
session with the same monitor and journal, without tools, new research,
delegation, or a deadline reset. A compression request that itself overflows
does not get another attempt. A change to a known final verdict fails
validation. Only the validated report is counted and delivered. The runner
does not infer a vote from an interim checkpoint.

The delivery guard applies to output. During one large review Gemini reported
missing instructions, and the local `agy` record showed truncation at 192,000
UTF-8 bytes. This observation does not establish a universal service limit.
The runner defaults to 180,000 UTF-8 bytes per Gemini prompt. The manifest
records the limit selected by `--gemini-prompt-max-bytes` or
`CONSENSUS_GEMINI_PROMPT_MAX_BYTES`. Raise it only after verifying delivery.

Before reserving files, the runner checks the known inputs. Before each
`agy` launch, including recovery, it checks the complete message again.
Oversize requests are rejected without sending a partial prompt or
attempting recovery for an unsent turn. Synthesis overflow publishes the
final agreeing turns and skips the cold reader. Cold-reader overflow retains
the synthesis and marks the audit `FAILED`. Prompts place fences, question,
task, candidate answer, and verdict cues ahead of bulk `--context`, which is
wrapped in an explicit untrusted-data fence. For large reviews, pass only
primary documents via `--context` and reference large ancillary files by path.
Even within these guards, a CLI receiving a request on stdin does not certify
how much context a remote service exposes to its model.

## Process lifecycle

All post-spawn setup, normal completion, EOF-before-exit, timeout, recovery, and
synthesis paths must remain within bounded waits and owned cleanup. Repeated
cancellation must not interrupt process-group escalation and reaping. Do not
claim successful cleanup until the owned processes have been reaped.

A signal the caller already ignores stays ignored, so a debate started under
`nohup` survives hangup and a background job keeps ignoring SIGINT.

Cleanup tolerates a provider that has exited but is not yet reaped. On macOS,
signalling such a process group returns EPERM; the runner reaps it and goes on
to drain the tail and close the journal. Even if group termination itself
raises an unexpected error inside `_run_streaming`'s `finally` block, the
runner still runs the bounded tail drain, joins helper threads, closes pipes,
and closes the journal without masking the original call exception.

During a debate, SIGINT, SIGTERM, and SIGHUP only latch a stop request. The
runner acts on it at safe polling points: at most about 50 ms while streaming,
and before every provider spawn. Handlers never raise asynchronously, because
an exception landing inside queue or lock internals can surface as an unrelated
`RuntimeError` and be misread as an invalid report. Signals that arrive during
cleanup are latched rather than dropped.

Once a stop is latched, the runner starts no new provider call. That includes
same-session recovery and synthesis recovery. A supervisor that stops the job
usually signals the whole process tree, so the provider may die before the
runner sees its own signal. A provider that exits by signal (a negative status
or 128+INT/TERM/HUP) therefore gets a one-second grace for the runner's stop to
arrive before its failure counts as an invalid report. While stopping, owned
groups get SIGKILL two seconds after SIGTERM instead of five. This keeps cleanup
inside a supervisor's own escalation window. Interrupted runs exit 130 with an
`INTERRUPTED` transcript.

If stopping begins during ordinary cleanup, the five-second deadline is
shortened to two seconds from the original SIGTERM timestamp. Shutdown is checked
again after cleanup, before accepting a report, and before terminal publication.
Concurrent research I/O failures yield interruption when a stop is pending,
matching synthesis. The shared interrupted finalizer tries both progress and
transcript writes and returns 130 even if persistence fails; stderr records
that limitation.

The completion boundary is `seal_completion()` immediately before final
transcript/progress publication. It rejects any already-latched stop; after the
boundary, later signals do not cancel the committed terminal decision. Console
agreement may appear earlier, before synthesis: terminal status is determined
by the transcript outcome, progress entry, and exit code, not a success phrase.

Provider calls retain only bounded report/control data in memory (2,000,000
bytes), not the entire incoming stream. Input images, tool results, partial
messages, signatures, and stderr stay in the private disk journal. The one
exception is a 2,000-character stderr tail: when a CLI exits non-zero, up to
300 characters of it are appended to the logged failure reason, so a rejected
model or failed login is visible in the progress log. Each JSON
event is parsed separately within an 8,000,000-byte limit; completed reports
and explicit terminal errors are still validated. Superseded report records
are replaced, not accumulated. Printed thinking is a bounded diagnostic view;
the raw journal retains the original within its transport limits.

The raw-stream guard defaults to 64,000,000 bytes, counting stdout and stderr
together per call. `--stream-max-bytes` explicitly adjusts that disk/transport
budget; `--event-max-bytes` adjusts the individual JSON-event parsing budget.
Neither changes the returned-report byte guard or semantic checkpoint policy.
Limits count incoming bytes, not JSONL wrapper overhead or journal size across
calls. Exceeding a guard fails the call rather than delivering a truncated
answer. Generic unfiltered capture still has a cumulative 2 MB guard, but the
Claude, Codex, and Gemini wrappers use filtered streaming instead.

The reader queue holds at most 64 chunks, each at most 65,536 bytes (64 KiB).
After process cleanup, the final tail-drain loop has a five-second budget and
fsyncs retained chunks while bypassing only an already-failed observer, so a
parser failure cannot abort raw retention. Healthy control parsing remains active
during drain, preserving queued session IDs and checkpoints for targeted recovery;
the failed semantic-stop latch still cannot be reset by late checkpoints.
Nonregular Codex output paths are opened
nonblocking/no-follow and rejected before reading, avoiding FIFO open hangs.
Pending tail data beyond that budget or the raw-stream
guard is not guaranteed to be retained; this is bounded recovery, not an
unlimited lossless-capture guarantee. Deliberately escaped process groups and
provider-side session durability are outside the local owned-group guarantee.

## Privacy

All active raw JSONL journals may contain:

- full prompts and supplied documents;
- tool calls and tool results;
- partial stream events and protocol metadata;
- model-specific opaque signatures.

Treat it as private diagnostic/recovery material. Do not publish it without
review. The Markdown transcript is the intended shareable record.

All new main artifacts, including the Markdown transcript, use mode `0600`;
replacements must not widen private permissions. Progress logs, rejected
reports, manifests, and transcripts may also contain sensitive context and
must remain private until reviewed. File modes are not isolation from tools
running as the same user.

Prompts and context reach all active provider CLIs through stdin. A question supplied
positionally to the runner itself remains visible in its command line. No
private diagnostic material should enter public source or release artifacts.

## Fixed models, subscriptions, and overrides

Defaults are fixed `claude-opus-5-5`/`xhigh`, `gpt-6.2-sol`/`xhigh`, and
`gemini-4-neon-xhigh` (`agy` slug encodes `xhigh`). No dynamic
model-documentation fetch occurs by default. Do not substitute machine/app
defaults, older models, or cheaper models silently. Do not alter unrelated
local configuration.

Per-run `CONSENSUS_CLAUDE_MODEL`, `CONSENSUS_CLAUDE_EFFORT`,
`CONSENSUS_CODEX_MODEL`, `CONSENSUS_CODEX_REASONING_EFFORT`,
`CONSENSUS_GEMINI_MODEL`, `CONSENSUS_GEMINI_EFFORT`, and inline
`--participants provider[:model[:effort]]` overrides are supported.
For Gemini (`agy`), `--effort` is passed only when an explicit effort override
is supplied, avoiding CLI errors on effort-suffixed or fixed-effort slugs; a
model-only Gemini override without an explicit effort records `effort:
"model-derived"` instead of falsely reporting the default slug's `xhigh`.

`--list-providers` probes installed CLIs (`claude auth status`,
`codex login status`, `agy usage`) with bounded timeouts to report active
subscriptions as JSON (treating Claude non-JSON `"Not logged in"` and non-dict
JSON as unavailable, excluding Codex API-key-only logins from subscription
availability, and accepting `agy` quota output containing `"Last sign in"`).
Interactive TTY runs without `--participants` (or with `--pick`) prompt the
user to select 2 or 3 authenticated providers and optional overrides; `--pick`
is rejected alongside `--no-prompt` or `--participants`, and EOF on `/dev/tty`
aborts cleanly instead of silently applying defaults. `--resolve-models` prints
the fixed/overridden selection without probing subscriptions or starting a
participant. The manifest records active
participants, synthesizer, consensus/stall counts, IDs, efforts, provenance
(`source`, `effort_source`), protocol version, and effective limits. Freeze
this selection through research, recovery, compression, and synthesis. CLI
rejection is surfaced, not permission to downgrade; an immediate turn-1 Claude
non-zero exit with zero stream events fails fast without wasting a `--resume`
recovery call.

The `--think` budget is per Claude research turn and initial synthesis call
(default 42000), separately capped by `--claude-tranche-think` (default 42000);
recovery calls disable thinking. If thinking is explicitly disabled (`--think 0`
or `--claude-tranche-think 0`), the progress log records
`Claude thinking disabled for this call`.

### Strict metadata parsing

The retained OpenAI compatibility helper is a deliberately narrow frontmatter
mapping validator, not a general YAML parser. It requires opening/closing
`---` delimiters, one literal top-level `latestModelInfo:` mapping, direct
two-space-indented fields with unique names, and a scalar `model` matching the
supported GPT ID syntax. Model quotes must be balanced. Nested examples,
duplicate mapping fields, and malformed supported forms are rejected; body
text and fenced examples cannot supply the model.

Do not claim full YAML validation of unrelated frontmatter, arbitrary YAML
features, or the entire document. The legacy Claude table helper is not this
frontmatter validator. Neither helper participates in fixed-default selection.
Keep explicit local-snapshot provenance; do not label a local source as a live
fetch or use it to change fixed defaults implicitly.

## Offline acceptance requirements

Use `scripts/test_consensus.py`, `scripts/test_hardening.py`, and
`scripts/test_lifecycle.py` for offline acceptance. The main suite must call
each helper, or that helper must be run separately. Compile all three test
files and the runner as specified in `PROJECT.md`, and record actual results;
the old baseline suite passing does not prove these repairs passed.

Required regression areas include:

- ordinary two-turn agreement;
- symmetric streamed journals, semantic deadlines, and ACTIVE-time carryover;
- separate silence resets/cutoffs and activity-independent common call caps;
- stable sessions across normal research tranches and bounded recovery;
- coherent final checkpoint/verdict parsing (including `VERDICT: PIN` on blind
  pins only, runner-measured `elapsed` injection, and explicit fallback headings
  for disabled/failed synthesis), canonical progress states, and stalls reset by
  intervening progress from any active participant;
- terminal-error rejection, nonempty agreed answers, synthesis control
  validation, same-session recovery, and substantive fallback;
- EOF-before-exit, startup exceptions, repeated cancellation, leader-exits-first
  cleanup, termination-tail persistence, and bounded backlog handling;
- unreadable or non-UTF-8 `--context` rejected before any artifact is reserved
  or cleared; flat resumed-prompt size; recovery prompts without sub-agent or
  file-creation grants;
- exited-but-unreaped leader cleanup, output read after exit despite a passing
  cap or semantic deadline, the full recovery window after a capped call,
  inherited ignored signals, and retried Codex `error` events;
- collisions, aliases, symlinks, output refusal/explicit overwrite, unique
  temporary files, private-mode preservation, and crash-durable writes;
- fresh native case aliases, validation/reservation races, read-only overwrite
  refusal without prior-content loss, FIFO output rejection, and late stop/I/O
  precedence with coherent interruption outcomes;
- fixed model/effort defaults, overrides, no default documentation fetch,
  provenance, and strict frontmatter metadata fixtures;
- no recursive/delegation instructions in every phase and size-guard
  compression instead of blind truncation;
- sub-agents forbidden by default; with `--subagents N`, research-only Claude
  foreground enforcement and Codex concurrency/depth flags, none in recovery,
  and sub-agent stream messages never accepted as checkpoints or reports;
- native delegation controls on every fresh/resumed research call, positive-N
  synthesis and recovery; ambient background-disable settings must not break
  the offline gate.

Tests must use temporary fake CLIs, not live providers or charged model calls.
Offline tests do not certify provider-side session storage, arbitrary semantic
claims, or physical power-loss durability.
