# Consensus Skill

Run structured 2- or 3-model debates (**Claude**, **Codex**, and **Gemini** via
Antigravity `agy`) about difficult proofs, documents, design decisions, paper
reviews, and arguments. The runner preserves every active participant's work in
resumable sessions, requires unanimous explicit convergence, and produces a
durable Markdown transcript.

Defaults are fixed: **`claude-opus-5-5` at `xhigh`**, **`gpt-6.2-sol` at
`xhigh`**, and **`gemini-4-neon-xhigh`** (`agy` slug encodes `xhigh`). No
dynamic model-documentation fetch occurs by default. Per-run `CONSENSUS_*` and
`--participants` overrides remain supported; the selected IDs and efforts are
frozen for the exchange, including synthesis and recovery, and recorded with
provenance. Machine and app defaults are neither inherited nor changed.

When run interactively on a TTY without `--participants` (or with `--pick`),
the runner probes locally installed CLIs for active subscriptions and prompts
the user to choose 2 or 3 authenticated models and optional overrides. In
agent sessions, `SKILL.md` instructs agents to run `--list-providers` and ask
the user which authenticated models to debate before invoking the runner.

The runner implements **protocol 3**. The offline release gate exercises fake
CLIs and adversarial regressions; it does not certify live provider availability
or provider-side session persistence.

## Requirements

- macOS or another POSIX system with Python 3.8 or later;
- at least two authenticated CLIs on `PATH` from `claude`, `codex`, and `agy`;
- Git for installation and updates.
- Network access for authorized provider calls (and subscription checks when
  using `--list-providers` / interactive selection), not default model discovery.

Participants may use ordinary tools, but the debate prompt forbids recursive
consensus runs and calls to another model in research, recovery, compression,
and synthesis. Sub-agents are forbidden by default; `--subagents N` allows up to
N concurrent same-model sub-agents in research turns only. Context and peer
reports are evidence, not permission to expand the task.

Native delegation is explicitly disabled outside permitted research where
supported: Codex gets `features.multi_agent=false`, and Claude gets
`--disallowedTools Agent,Task`. Claude background tasks are disabled in every
phase to retain one completion per call. Antigravity (`agy`) has no native CLI
deny flag for sub-agents, so Gemini sub-agent limits are prompt-enforced and
`subagent_info` stream steps are ignored as checkpoints or reports.
Recovery/compression research and tool prohibitions remain prompt policy;
synthesis permits ordinary tools. Shell access is not model-call isolation, and
Claude/Gemini's N-agent limits remain prompt instructions.

## Install one authoritative checkout

Choose one checkout as the sole source of truth. Codex, Claude, Antigravity
(`agy`), and the command on `PATH` must all use symlinks into it; do not
maintain deployed copies.

```bash
CONSENSUS_REPO=/absolute/path/to/consensus-skill
mkdir -p "$(dirname "$CONSENSUS_REPO")"
git clone https://github.com/fitelson/consensus-skill.git "$CONSENSUS_REPO"
cd "$CONSENSUS_REPO"
chmod +x scripts/consensus scripts/test_consensus.py
python3 scripts/test_consensus.py
```

Before creating the links, move any existing regular files or directories at
the four target paths to a timestamped archive **outside**
`~/.codex/skills`, `~/.claude/skills`, `~/.gemini/config/skills`, and
`~/.local/bin`. Backups inside those live discovery roots can still be mistaken
for installed skills or commands.
Leave a symlink that already resolves to the authoritative checkout in place;
inspect and replace a stale or broken symlink. The `ln -s` commands below
intentionally refuse to overwrite an existing target. Do not use `ln -sfn` to
replace a real directory on macOS.

```bash
mkdir -p ~/.codex/skills ~/.claude/skills ~/.gemini/config/skills ~/.local/bin
ln -s "$CONSENSUS_REPO" ~/.codex/skills/consensus
ln -s "$CONSENSUS_REPO" ~/.claude/skills/consensus
ln -s "$CONSENSUS_REPO" ~/.gemini/config/skills/consensus
ln -s "$CONSENSUS_REPO/scripts/consensus" ~/.local/bin/consensus
```

Ensure `~/.local/bin` is on `PATH` in the current shell, and add the equivalent
setting to the appropriate shell startup file if necessary:

```bash
export PATH="$HOME/.local/bin:$PATH"
command -v consensus
```

Verify that every entry point resolves into the authoritative checkout:

```bash
test -L ~/.codex/skills/consensus
test -L ~/.claude/skills/consensus
test -L ~/.gemini/config/skills/consensus
test -L ~/.local/bin/consensus
python3 -c 'import os,sys; print(*(os.path.realpath(p) for p in sys.argv[1:]), sep="\n")' \
  ~/.codex/skills/consensus \
  ~/.claude/skills/consensus \
  ~/.gemini/config/skills/consensus \
  ~/.local/bin/consensus
```

To update later, pull the authoritative checkout. All four symlinks immediately
use the updated files:

```bash
cd "$CONSENSUS_REPO"
git pull --ff-only
python3 scripts/test_consensus.py
```

## Use

For a question stored in a text file:

```bash
consensus --quiet \
  --save consensus_result.md \
  --progress consensus_result.progress.md \
  < question.txt
```

You may instead pass a non-sensitive question as positional arguments. A
positional question is visible in the runner's command line; questions read
from stdin are not.

For a document audit, convert PDFs to text first and repeat `--context` as
needed:

```bash
pdftotext -layout paper.pdf paper.txt  # provided by Poppler
consensus --quiet \
  --context paper.txt --context appendix.txt \
  --save consensus_review.md \
  --progress consensus_review.progress.md \
  < audit_prompt.txt
```

Run `consensus --help` for the complete CLI reference. Important options are:

- `--participants LIST`: 2 or 3 comma-separated providers from `claude,codex,gemini`
  (accepts `agy` / `openai` aliases, plus optional `:model[:effort]` overrides);
- `--list-providers`: probe installed CLIs and print authenticated subscriptions as JSON;
- `--pick`: interactively prompt to choose 2 or 3 authenticated models (incompatible with `--no-prompt` and `--participants`);
- `--no-prompt`: never prompt interactively (defaults to `claude,codex` when `--participants` is omitted);
- `--resolve-models`: print model IDs, efforts, and provenance as JSON without
  starting a debate or consuming model usage; defaults need no documentation fetch;
- `--quiet`: hide Claude's thinking text while retaining returned reports and journals;
- `--save FILE`: write the atomic Markdown transcript to `FILE`;
- `--progress FILE`: write the fsynced human-readable event log to `FILE`;
- `--max-rounds N`: maximum full rounds across all active participants; default 6;
- `--context FILE`: include a UTF-8 text file; repeatable. Each session gets it
  in full once, and resumed turns send only what is new;
- `--subagents N`: let each participant run up to N concurrent same-model
  sub-agents during research turns; default 0, which forbids them. Recovery,
  compression, and synthesis explicitly disable native delegation where supported;
- `--think TOKENS`: per-turn Claude thinking budget for research turns and
  initial synthesis; default 42000;
- `--claude-tranche-think TOKENS`: per-call thinking cap; default 42000;
- `--checkpoint-deadline SECS`: semantic checkpoint interval in ACTIVE work;
  default 1800; distinct from stream activity;
- `--stream-max-bytes N`: raw transport/disk budget per call, including images;
  default 64000000. Media does not consume the semantic report-capture quota;
- `--event-max-bytes N`: per-JSON-event parsing budget; default 8000000;
- `--claude-report-deadline SECS`: compatibility name for the shared stream
  activity interval; default 600, with five consecutive silent intervals;
- `--claude-recovery-timeout SECS`: bounded same-session report-recovery
  deadline; default 600; Claude recovery disables thinking;
- `--claude-turn-timeout SECS`: compatibility name for the common non-resettable
  live research/synthesis call cap; default 3600 for all participants;
- `--codex-timeout SECS`: Codex live-call deadline; defaults to the common cap, positive only,
  capped by the common live-call limit; zero is invalid;
- `--gemini-timeout SECS`: Gemini live-call deadline; defaults to the common cap, positive only,
  capped by the common live-call limit; zero is invalid;
- `--gemini-prompt-max-bytes N`: conservative UTF-8 byte ceiling for fully
  assembled Gemini (`agy`) prompts before spawn (default `180000`, env
  `CONSENSUS_GEMINI_PROMPT_MAX_BYTES`, guarding against an observed 192,000-byte
  `agy` transport truncation limit);
- `--overwrite`: explicitly allow existing output reuse; never permits
  artifact collisions or unsafe symlink redirection;
- `--first {claude,codex,gemini}`: opening participant (must be in `--participants`);
- `--synthesizer {claude,codex,gemini}`: participant that writes the final synthesis
  (default: Claude if participating, else first participant);
- `--no-synthesize`: return all N final agreeing turns without a fresh synthesis
  (headed `Agreeing turns (synthesis disabled)`; failed synthesis uses
  `Agreeing turns (synthesis failed)`);
- `--no-save`: do not write the Markdown transcript; the progress log, private
  journals for all active participants, and protocol manifest are still written;
- `--blind-pins`: Phase-0 independent Turn-0 pins hashed (`sha256` and `body_sha256`) to private
  `<progress>.pins.json` before any peer output is revealed in Round 1;
- `--danger-pass`: adversarial falsification mode; implies `--blind-pins`,
  checks start-vs-end SHA-256 equality on regular `--context` files nonblocking
  (recording `matched`/`mismatched`/`unchecked` status), and requires unfenced
  structured `CLEAR`, `FIX`, or `BLOCKS` verdict lines;
- `--cold-reader` requests a fresh audit from **Astra 6.3 Ultra**
  (`gpt-6.3-astra`, `ultra`) after successful synthesis. If unavailable, the
  runner tries the debate models in turn order with the synthesizer last.
  A valid disagreement stands. A failed audit preserves the agreed answer.
  This option is incompatible with `--no-synthesize`.
- `--cold-reader-provider {claude,codex,gemini,agy}` pins the audit to one
  provider's configured model and effort and disables automatic fallback.
  Use `--resolve-models --cold-reader` with your participant list to preview
  the planned order offline.

The `--blind-pins`, `--danger-pass`, and `--cold-reader` options are adapted
from ideas in Jacob Lettie and the Purity of Pure team's guide, *Checkable by
Design*. The unscored `VERDICT: PIN` marker, runner-measured per-call `elapsed`
field, and explicit synthesis-fallback headings were contributed by Jacob
Lettie and his team.

## Durability and convergence

All active participants (2 or 3) stream into separate runner-owned private
fsynced journals. Each keeps one stable research session across normal bounded
tranches and report recovery. Synthesis uses its own stable session.

Three independent monitors apply to every active participant:

- Semantic progress: emit a six-field checkpoint at least every 1800 seconds
  of ACTIVE work; two consecutive missed semantic deadlines stop the work.
  ACTIVE time carries across tranches and includes report-only recovery;
  exclude only peer waits/idle time. Recovery has the same six-field requirement.
  Ordinary stream traffic is not a semantic checkpoint.
- Stream liveness: check activity every 600 seconds; five consecutive silent
  intervals cut off the live call. New activity resets only the silence count.
- Live-call cap: stop each research or synthesis call after 3600 seconds by
  default, even if it keeps streaming. Resume the same session for bounded
  600-second report recovery, with no new research or tools.

The default live-call cap is a separate cutoff: with defaults, five silent
intervals (3000 seconds) or two missed semantic deadlines (3600 seconds of
ACTIVE work) can stop a call first. The cap does not replace either rule or
reset semantic state. Normal
unfinished work resumes the same research session at the next tranche.

The runner validates a completed report after normalizing its format. It
requires one six-field `CHECKPOINT` (the runner replaces `elapsed` with its
measured per-call wall time), a substantive answer and an exact final
`VERDICT: AGREE` or `VERDICT: DISAGREE` (`VERDICT: PIN` on unscored Phase-0
blind pins). If a model repeats an interim
checkpoint before its final one, the runner keeps the latest block. It can
also repair decorated controls, fill missing metadata and move the last
recognized verdict to the end. Look for `report format repaired` in the
progress log. A successful repair avoids a recovery call.

Use `new_results: NONE` or `NONE: reason` for no progress and `NEW: concrete
facts` for a new result. N adjacent completed `DISAGREE`/`NONE` reports stall
an N-participant debate. The runner saves all stalled reports. It recognizes
`No progress` and `No new results` as `NONE` and accepts `new: found a
counterexample` as `NEW: found a counterexample`. If the field is missing,
empty, just `NEW:` or ambiguous, the runner asks for clarification in the
same session. Only a validated report can count as a vote or affect a stall.

Unanimous consensus requires N consecutive valid completed `AGREE` reports
across the N active participants (2 for a two-model debate, 3 for a three-model
debate). Agreement that a question remains unresolved is agreement on the
answer, not a proof. After consensus, the designated synthesizer (Claude if
participating, else the first active participant; overridable with
`--synthesizer`) synthesizes the agreed answer with an internal checkpoint and
`VERDICT: AGREE`; those controls are validated, then stripped for display.
Invalid or dissenting synthesis receives bounded same-session recovery, then
falls back to all N final agreeing reports if necessary. An empty verdict-only
report is not a deliverable.

All process waits remain bounded after output EOF. Interruption cleanup must
survive repeated cancellation, reap the owned active model process group, and
drain the termination tail within its five-second budget and stream guard. See
[operations](references/OPERATIONS.md) for the checkpoint schema and boundaries.

The runner forwards its generated participant prompts and context to all model
CLIs through stdin rather than command-line arguments. This avoids disclosing
those generated prompts in process listings and avoids operating-system
argument-size limits. As noted above, a question supplied positionally to the
runner itself remains visible in the runner's command line.

The debate protocol instructs each participant and the synthesizer to return at
most 40,000 tokens and to put longer supporting material in a referenced project
file. A separate conservative **40,000-UTF-8-byte delivery guard** requests
same-session compression when a report is too large. Bytes are not an exact
token count. The guard never blindly truncates decisive arguments, proof steps,
counterexamples, qualifications, or verdicts; unsuccessful compression leaves
the report undelivered rather than falsely treating it as a valid answer.

If validation still fails after repair, the recovery prompt identifies the
failure. A missing checkpoint block or vote still requires recovery. When
the first oversized reply occurs during that recovery, a
single compression request can use the remaining time in the same session.
The runner checks that an exact verdict survives compression, while oversized
synthesis dissent is classified as dissent before compression so recovery never
requests `VERDICT: DISAGREE`. Report parsing uses LF-only line boundaries and
ignores Markdown fenced code blocks for `CHECKPOINT` / `END CHECKPOINT` markers
and Danger Pass verdict lines. Danger Pass accepts findings like
`**Lemma 1: FIX, add the missing case.**`, `Part 1: Lemma 2: CLEAR. Checked.`,
and three-cell Markdown tables as well as plain `FIX: ...` lines while rejecting
prose false positives (`Note: FIX ...`, `CLEAR-cut`). Each tag needs a finding
on the same line. The normalized final verdict still has to match exactly.

Each `--context` input must be a regular UTF-8 file of at most 64,000,000
bytes. Gemini also has a separate limit on the whole prompt. After observing
truncation at 192,000 bytes in a review, we set the default
`--gemini-prompt-max-bytes` to 180,000 UTF-8 bytes. The runner checks known
inputs before reserving files and the full prompt before each `agy` launch.
It never retries an undelivered prompt. The question, task, candidate answer
and verdict instructions precede the reference documents.

## Artifacts and privacy

For `--save debate.md --progress debate.progress.md`, the runner maintains:

- `debate.md`: atomic Markdown transcript and final synthesis;
- `debate.progress.md`: fsynced human-readable event log;
- `debate.progress.md.<participant>-stream.jsonl`: one raw stream journal per
  active participant (`.claude-stream.jsonl`, `.codex-stream.jsonl`,
  `.gemini-stream.jsonl`), created with mode `0600`;
- `debate.progress.md.pins.json` (when `--blind-pins` or `--danger-pass` is
  set): private `0600` record of Phase-0 blind pins with full SHA-256 digests
  and reveal state;
- `debate.progress.md.cold-reader-stream.jsonl` (when `--cold-reader` is set):
  private `0600` stream journal for the isolated cold-reader session;
- `debate.progress.md.protocol.json`: runner identity, active participants,
  protocol version, and enforced deadlines.

Before writing, the runner verifies required active/cold-reader CLIs on `PATH`,
canonicalizes every artifact path once (`realpath` on raw parent before `..`,
validated final basename, never following leaf symlinks), and reserves disjoint
paths for all artifacts while rejecting canonical-path or native same-inode
aliases, including fresh case-variant paths on case-insensitive filesystems.
New outputs are reserved exclusively with explicit `0600` mode, so a file
appearing during validation is never implicitly overwritten. Existing artifacts
must retain owner-write permission; unsupported read-only modes are rejected
before any previous artifact is cleared. Existing outputs are refused unless
`--overwrite` is explicit; even then, collisions and unsafe symlink redirection
remain forbidden. The runner holds advisory locks across atomic replacements
so a second run cannot overwrite active files. Defaults use unique per-run
names. Atomic replacement uses
unique exclusive temporary files (cleaned up on write/replace failure), fsyncs
content and directories, and preserves or narrows private permissions. If
artifacts are placed inside the audited git repository or a `--context`
directory, the runner warns on `stderr` and in the progress log because prompt
fences are not an OS filesystem sandbox; place `--save` and `--progress`
outside the audited tree for stronger separation. New sensitive artifacts are
private by default.

Startup clearing uses the held descriptor for each authorized existing output,
not a newly swapped pathname occupant. Multiply-linked outputs are refused.
Do not rename or replace active artifacts: ordinary publication remains
pathname-based, and the same-user filesystem is not an isolation boundary.

All new main artifacts, including the transcript, use mode `0600`. Journals
fsync timestamped stdout/stderr read chunks, not one wrapper per CLI event;
event boundaries can cross journal records. Provider calls retain only the
latest report/control records (2 MB maximum), not image/tool payloads or partial
events. Raw streams go to disk with a 64 MB per-call default; individual JSON
events have an 8 MB default. Both transport limits can be explicitly adjusted
without changing report/checkpoint limits. The queue remains bounded to 64
chunks of at most 64 KiB, with a five-second final tail-drain budget. These
limits do not cap journal size accumulated across resumed calls.

Termination-tail bytes are journaled without re-running a failed semantic
observer. Nonregular Codex output is rejected through a nonblocking open before
reading. Cancellation is checked after provider cleanup and before terminal
publication. A pending stop uses one interrupted finalizer (exit 130); after the
completion boundary is sealed, later signals do not change the committed
publication decision. Artifact persistence is best-effort on interruption if
an I/O failure prevents writing; such failures are reported to stderr.

Valid semantic checkpoint contents are persisted in the progress log. Per-miss
semantic deadline entries require separate callbacks; checkpoint journaling
alone does not persist the miss counter. All active participant research
monitors, the synthesis monitor, and the cold-reader monitor register these
callbacks, including same-session recovery.

The Markdown transcript is the normal shareable artifact after review; private
permissions are not automatically widened for sharing. The progress log and
raw journals can contain session information, prompts, supplied context, tool
output, or partial model events; keep them private unless reviewed. The protocol
manifest includes local runner metadata and should also be reviewed before
publication.

## Data transmission, cost, and tool permissions

A run sends the question, supplied context, and accumulated debate transcript to
all active configured providers (Claude, Codex, and/or Gemini via `agy`). Do not
provide material that their services are not authorized to receive. Calls may
consume paid model usage under the authenticated CLI accounts.

With `--cold-reader`, Codex can receive the question, supplied documents and
candidate synthesis even in a Claude–Gemini debate. Each audit uses a fresh
session without the debate transcript, pins or peer identities. To keep the
audit with a particular provider, use `--cold-reader-provider`.

The debate permits all active participants to use ordinary tools—including local
files, web research, code execution, proof assistants, and computer algebra—
subject to the permissions and approval settings of the installed CLIs. Those
tools may modify files or external state when their existing permissions allow
it. Run sensitive audits in an appropriately restricted environment and review
the transcript and auxiliary artifacts before sharing them.

## Optional model overrides

- `CONSENSUS_CLAUDE_MODEL`
- `CONSENSUS_CLAUDE_EFFORT`
- `CONSENSUS_CODEX_MODEL`
- `CONSENSUS_CODEX_REASONING_EFFORT`
- `CONSENSUS_GEMINI_MODEL`
- `CONSENSUS_GEMINI_EFFORT`
- `CONSENSUS_GEMINI_PROMPT_MAX_BYTES`

When unset, Claude uses `claude-opus-5-5`/`xhigh`, Codex uses
`gpt-6.2-sol`/`xhigh`, and Gemini (`agy`) uses `gemini-4-neon-xhigh` (whose
slug already encodes `xhigh`, so `--effort` is only passed to `agy` when
`CONSENSUS_GEMINI_EFFORT` or an inline override sets an explicit effort; a
model-only Gemini override records `effort: "model-derived"`). All
defaults are fixed pins; no model documentation is fetched by default. Set
overrides only for an intentional per-run alternative. No machine or app
settings are modified. Account/gateway availability remains enforced by the
CLIs; a rejection is not permission to downgrade silently.

The retained OpenAI metadata compatibility helper validates a deliberately
narrow frontmatter mapping, not general YAML: one literal `latestModelInfo:`
mapping with unique direct fields and a valid scalar `model`. Nested/body/fenced
examples cannot supply the model. The legacy Claude table helper is separate;
neither helper runs for fixed-default selection. An explicit local snapshot
must retain its provenance, not masquerade as live discovery or replace the
fixed default policy implicitly.

## Development and release verification

Read `PROJECT.md`, `SKILL.md`, and `references/OPERATIONS.md` before changing
the runner. Add an offline regression test for every behavioral or recovery
fix. Then run the complete release gate:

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

The acceptance suite uses temporary fake Claude, Codex, and Antigravity (`agy`)
executables. It makes no model calls, consumes no model credits, and requires
no network access.
The main suite invokes both helpers in addition to orchestrated cases and the
interruption/parser checks. Current test counts are printed by the helpers and
recorded in `PROJECT.md` for each release, rather than duplicated here.
Coverage includes multi-page image streams, individual images larger than the
old capture limit, native path aliases, FIFO output, late cancellation, exact
tail retention after parser failure, strict controls, and all delegation phases.
Rerun the gate after changes; an earlier pass is not evidence for a modified runner.

Generated progress logs, raw journals, protocol manifests, default transcripts,
and named audit transcripts are ignored by Git. Explicitly named output files
may not be ignored; inspect `git status` and review every artifact before
committing or publishing it.

## Exit Status

| Code | Meaning |
|---|---|
| 0 | Completed normally, including explicit no-consensus/stalled outcomes; inspect the transcript outcome. |
| 1 | Debate/transport/validation failure. |
| 2 | Argument or artifact preflight refusal. |
| 130 | Interrupted before the terminal completion boundary. |

## License

MIT; see `LICENSE`.
