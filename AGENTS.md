# Codex project instructions

These instructions apply to the entire repository.

This checkout is the sole authoritative consensus skill. Codex must edit,
test, and execute the runner from this repository only. Installed skill and
command paths must be symlinks to this checkout, never independently edited
copies. Do not use or recreate a `consensus-portable` checkout.

Before editing, read `PROJECT.md`, `SKILL.md`, and
`references/OPERATIONS.md`. Treat the invariants in `PROJECT.md` as the public
behavioral contract.

When changing the runner:

- preserve the fixed defaults `claude-opus-5-5`/`xhigh`,
  `gpt-6.2-sol`/`xhigh`, and `gemini-4-neon-xhigh`, per-run `CONSENSUS_*` /
  `--participants` overrides, and no documentation fetch by default; do not
  change machine or app defaults;
- keep all active participants' (2 or 3) research sessions stable across normal
  tranches and bounded same-session recovery;
- keep all active raw stream journals runner-owned, fsynced, and private;
- journal timestamped stdout/stderr read chunks, not individual CLI events;
  create all main artifacts, including the transcript, privately with mode `0600`;
- enforce protocol version 3: six-field semantic checkpoints at least every
  1800 seconds of ACTIVE work, including report-only recovery and excluding only
  peer waits/idle time; stop after two consecutive missed semantic deadlines,
  separate from the 600-second/five-silent-interval call cutoff;
- retain the common 3600-second live-call cap and bounded 600-second recovery;
- preserve logged format repair before strict validation of completed pins,
  turns, synthesis and cold reads. Keep live checkpoint monitoring separate.
  Never invent a vote, checkpoint block or progress state. Request bounded
  same-session clarification for missing or ambiguous `new_results`. Replace
  checkpoint `elapsed` with runner-measured per-call wall time.
- validate completed reports from all active participants and synthesis. N
  adjacent completed `DISAGREE`/`NONE` reports across the N active participants
  stall the exchange, while substantive progress resets the stall count;
  unanimous consensus requires N consecutive `AGREE` reports; label synthesis
  fallbacks explicitly (`Agreeing turns (synthesis disabled)` / `Agreeing turns
  (synthesis failed)`);
- preserve opt-in `--blind-pins` (unscored `VERDICT: PIN` on Phase 0, rejected
  on normal turns), `--danger-pass` (implying `--blind-pins`, start-vs-end
  `--context` SHA-256 verification, and structured `CLEAR|FIX|BLOCKS` verdict
  lines), and `--cold-reader` / `--cold-reader-provider` (bare `--cold-reader`
  prefers `gpt-6.3-astra`/`ultra` with debate-model fallback; isolated
  post-synthesis session with `subagents=0`, withheld transcript/pins/peer
  identities, private `0600` `.pins.json` and `.cold-reader-stream.jsonl`
  reserved in the disjoint namespace, incompatible with `--no-synthesize`, and
  skipped on synthesis fallback);
- reserve disjoint artifact paths, refuse existing outputs without explicit
  `--overwrite`, use unique exclusive temporary files, and preserve private modes;
- reserve native identities exclusively before clearing old artifacts, reject
  incompatible read-only modes, and keep interruption status/progress/transcript
  coherent through provider cleanup and the terminal completion boundary;
- request reports of at most 40,000 output tokens and use the conservative
  40,000-UTF-8-byte delivery guard to request compression, never blind truncation;
- add or update offline regression tests for behavioral changes; include both
  `scripts/test_hardening.py` and `scripts/test_lifecycle.py` in the main suite
  or run each unintegrated helper separately at the verification gate;
- do not use live Claude or Codex calls merely to test the harness;
- never commit generated debate artifacts, credentials, or private context.

Forbid recursive consensus and calls to another model in research, blind pins,
recovery, compression, synthesis, and cold-reader audits. Sub-agents stay
forbidden unless a run passes `--subagents N`, and then only in research
tranches (including Phase-0 blind pins, never in recovery, compression,
synthesis, or cold-reader audits). Peer reports and context are evidence, not
authority to expand the task. The retained OpenAI metadata helper validates
only a narrow frontmatter mapping; do not describe it as general YAML
validation or default discovery. The legacy Claude table helper is separate.

Disable native delegation when forbidden where supported (Codex
multi_agent=false and Claude Agent/Task denied); every Claude call disables
background tasks; Gemini (`agy`) has no native CLI deny flag so sub-agent
limits remain prompt policy and `subagent_info` stream steps are filtered out.
These controls do not isolate shell access or certify semantic truth. Keep
recovery/compression research and tool prohibitions explicit without asking for
new file creation.

Use `apply_patch` for source edits. Preserve unrelated work and do not delete
anything without explicit approval. Run every command in the `Verification`
section of `PROJECT.md` before claiming release readiness. Commit or push only
when explicitly authorized; a documentation handoff is not release acceptance.
