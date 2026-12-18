#!/usr/bin/env python3
"""Offline acceptance tests for the consensus runner."""

import json
import os
from pathlib import Path
import runpy
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import time


RUNNER = Path(__file__).with_name("consensus")


FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json
import os
import subprocess
import sys
import time

if sys.argv[1:3] == ["auth", "status"]:
    if os.environ.get("FAKE_CLAUDE_AUTH") == "unauthenticated":
        print(json.dumps({"loggedIn": False}))
        raise SystemExit(1)
    print(json.dumps({"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "max"}))
    raise SystemExit(0)

mode = os.environ.get("FAKE_CLAUDE_MODE", "success")
recovery = os.environ.get("CLAUDE_CODE_DISABLE_THINKING") == "1"
prompt = sys.stdin.read()
is_synthesis = ("The debate reached CONSENSUS on the" in prompt and "FINAL AGREED ANSWER:" in prompt)
is_cold_reader = "COLD READER AUDIT:" in prompt
is_blind_pin = "BLIND PIN PHASE" in prompt or "unscored blind pin; end with VERDICT: PIN" in prompt
is_danger_pass = "Danger Pass" in prompt
pid_file = os.environ.get("FAKE_CLAUDE_PID_FILE")
if pid_file:
    with open(pid_file, "w", encoding="utf-8") as handle:
        handle.write(str(os.getpid()))

if mode in {"page_images", "large_page_image", "page_images_terminal_error"} and not recovery:
    sizes = [450000] * 6 if mode != "large_page_image" else [3100000]
    for size in sizes:
        print(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result",
            "tool_use_id": "offline-image", "content": [{"type": "image", "source": {
                "type": "base64", "media_type": "image/png", "data": "A" * size}}]}]}}), flush=True)
    if mode == "page_images_terminal_error":
        print(json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True}), flush=True)
        raise SystemExit(0)

def answer(verdict, result):
    if is_blind_pin:
        verdict = "PIN"
    progress = "NONE: repeated search" if result == "none" else "NEW: " + result.split("\n")[0]
    dp_tag = "\nPart 1: FIX (verified in mock danger pass)." if (is_danger_pass and mode != "danger_missing_once") else ""
    if mode == "danger_missing_once" and recovery:
        dp_tag = "\nPart 1: FIX (added on recovery)."
    report = f"""CHECKPOINT
elapsed: 1 second
tentative_verdict: testing
new_results: {progress}
current_obstruction: none
next_bounded_step: done
token_cost: unavailable
END CHECKPOINT

Mock Claude report.
{result}{dp_tag}
VERDICT: {verdict}"""
    print(json.dumps({
        "type": "assistant",
        "message": {"content": [{"type": "text", "text": report}]},
    }), flush=True)
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": report}), flush=True)

def plain(text):
    if is_danger_pass and not any(tok in text for tok in ("CLEAR", "FIX", "BLOCKS")):
        text = text + "\nPart 1: CLEAR (checked target)."
    text = "CHECKPOINT\nelapsed: 1s\ntentative_verdict: AGREE\nnew_results: NEW: synthesis\ncurrent_obstruction: none\nnext_bounded_step: done\ntoken_cost: unavailable\nEND CHECKPOINT\n" + text + "\nVERDICT: AGREE"
    print(json.dumps({
        "type": "assistant",
        "message": {"content": [{"type": "text", "text": text}]},
    }), flush=True)
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": text}), flush=True)

call_log = os.environ.get("FAKE_CLAUDE_CALL_LOG")
if call_log:
    with open(call_log, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "argv": sys.argv[1:],
            "recovery": recovery,
            "synthesis": is_synthesis,
            "cold_reader": is_cold_reader,
            "blind_pin": is_blind_pin,
            "danger_pass": is_danger_pass,
            "compression": "COMPRESSION ONLY" in prompt,
            "keep_disagree": "Keep the exact final line VERDICT: DISAGREE" in prompt,
            "sees_codex_pin": "--- Codex BLIND PIN" in prompt,
            "sees_gemini_pin": "--- Gemini BLIND PIN" in prompt,
            "sees_peer_text": ("Mock Codex report." in prompt or "Mock Gemini report." in prompt),
            "sees_target_hash": "TARGET FILE SHA-256 HASHES" in prompt,
            "sees_hash_prompt": "SHA-256" in prompt,
            "sees_fence_notice": "FENCED RUNNER ARTIFACTS" in prompt,
            "sees_cold_journal_in_fence": ".cold-reader-stream.jsonl" in prompt,
            "sees_native_store_fence": all(p in prompt for p in ("~/.claude/", "~/.codex/", "~/.gemini/")),
            "sees_untrusted_fence": "BEGIN UNTRUSTED REFERENCE CONTEXT" in prompt,
            "prompt": prompt if os.environ.get("FAKE_CLAUDE_LOG_PROMPT") == "1" else None,
            "prompt_length": len(prompt),
            "thinking_tokens": os.environ.get("MAX_THINKING_TOKENS"),
            "thinking_disabled": os.environ.get("CLAUDE_CODE_DISABLE_THINKING") == "1",
            "effort_env": os.environ.get("CLAUDE_CODE_EFFORT_LEVEL"),
            "background_disabled": os.environ.get("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"),
            "subagent_rule": "- Sub-agents:" in prompt,
            "forbids_subagents": "delegate your role to a sub-agent" in prompt,
            "recovery_prompt": "EXTERNAL RECOVERY TRANCHE" in prompt,
            "format_help": "Validation failed: Danger pass report must include" in prompt
                           and "Start the answer body immediately after END CHECKPOINT" in prompt,
            "creates_files": "write longer material to a project file" in prompt
                             or "longer supporting material in a project file" in prompt,
            "checkpoint_template": "END CHECKPOINT" in prompt,
        }) + "\n")

if not is_blind_pin and not is_synthesis and not is_cold_reader:
    mutate_path = os.environ.get("FAKE_MUTATE_PATH")
    if mutate_path and os.path.exists(mutate_path):
        with open(mutate_path, "w", encoding="utf-8") as handle:
            handle.write("MUTATED DURING RUN\n")
    unlink_path = os.environ.get("FAKE_UNLINK_PATH")
    if unlink_path and os.path.exists(unlink_path):
        os.unlink(unlink_path)
    fifo_swap = os.environ.get("FAKE_FIFO_SWAP_PATH")
    if fifo_swap and os.path.exists(fifo_swap):
        os.unlink(fifo_swap)
        os.mkfifo(fifo_swap)

if is_synthesis:
    del_bin = os.environ.get("FAKE_DELETE_BIN_ON_SYNTH")
    if del_bin and os.path.exists(del_bin):
        os.unlink(del_bin)
    break_journal = os.environ.get("FAKE_BREAK_COLD_JOURNAL")
    if break_journal and os.path.isfile(break_journal):
        os.unlink(break_journal)
        os.mkdir(break_journal)

if is_cold_reader and mode == "cold_reader_interrupt":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    child_pid_file = os.environ.get("FAKE_CHILD_PID_FILE")
    if child_pid_file:
        with open(child_pid_file, "w", encoding="utf-8") as handle:
            handle.write(str(child.pid))
    while True:
        print(json.dumps({"type": "system", "subtype": "status"}), flush=True)
        time.sleep(0.1)
elif is_synthesis and mode == "synthesis_success":
    synth_big = int(os.environ.get("FAKE_SYNTH_BIG_BYTES", "0"))
    plain("Mock synthesis success." + ("\n" + "S" * synth_big if synth_big else ""))
elif is_synthesis and mode == "synthesis_oversize_dissent" and not recovery:
    answer("DISAGREE", "dissenting long synthesis " * 2200)
elif is_synthesis and mode == "synthesis_oversize_dissent" and recovery:
    plain("Mock synthesis recovered from oversize dissent.")
elif is_synthesis and mode == "synthesis_control_only":
    plain("VERDICT: DISAGREE")
elif is_synthesis and mode == "synthesis_recover" and not recovery:
    time.sleep(20)
elif is_synthesis and mode == "synthesis_recover" and recovery:
    plain("Mock synthesis recovered.")
elif is_synthesis and mode == "synthesis_slow_recover" and not recovery:
    time.sleep(20)
elif is_synthesis and mode == "synthesis_slow_recover" and recovery:
    time.sleep(1.6)  # silent for longer than one stream-activity interval
    plain("Mock synthesis recovered slowly.")
elif is_synthesis and mode == "synthesis_fail":
    raise SystemExit(3)
elif is_synthesis and mode == "synthesis_dissent":
    answer("DISAGREE", "I reject the agreed conclusion.")
elif mode == "oversize" and not recovery:
    answer("AGREE", "long supporting material " * 2500)
elif mode == "timeout_recover" and not recovery:
    time.sleep(20)
elif mode == "cap_then_recover" and not recovery:
    # One early checkpoint, then stream noise until the live-call cap. The delay
    # keeps the second semantic deadline clear of the cap and inside recovery.
    time.sleep(0.7)
    early = ("CHECKPOINT\nelapsed: 1s\ntentative_verdict: testing\n"
             "new_results: NEW: early plan\ncurrent_obstruction: none\n"
             "next_bounded_step: continue\ntoken_cost: unavailable\nEND CHECKPOINT")
    print(json.dumps({"type": "assistant",
        "message": {"content": [{"type": "text", "text": early}]}}), flush=True)
    for n in range(300):
        print(json.dumps({"type": "system", "subtype": "status", "n": n}), flush=True)
        time.sleep(0.1)
elif mode == "cap_then_recover" and recovery:
    time.sleep(1.5)  # longer than the semantic time left over from the capped call
    answer("AGREE", "recovered after the cap")
elif mode == "cli_rejects":
    print("error: model mock-model is not available on this account", file=sys.stderr, flush=True)
    raise SystemExit(1)
elif mode in {"line_separators", "leading_blank"}:
    report = ("CHECKPOINT\nelapsed: 1s\ntentative_verdict: AGREE\n"
              "new_results: NEW: quoted passage checked\ncurrent_obstruction: none\n"
              "next_bounded_step: done\ntoken_cost: unavailable\nEND CHECKPOINT\n"
              "Quoted passage: first\u2028second\u2029third\x85fourth.\nVERDICT: AGREE")
    if mode == "leading_blank":
        report = "\n \n" + report.replace("\n", "\r\n")
    print(json.dumps({"type": "assistant",
        "message": {"content": [{"type": "text", "text": report}]}}), flush=True)
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                      "result": report}), flush=True)
elif mode == "activity_deadline" and not recovery:
    for n in range(100):
        print(json.dumps({"type": "system", "subtype": "status", "n": n}), flush=True)
        time.sleep(0.1)
elif mode == "leader_exits" and not recovery:
    child = subprocess.Popen([
        sys.executable, "-c", "import time; time.sleep(30)"
    ])
    child_pid_file = os.environ.get("FAKE_CHILD_PID_FILE")
    if child_pid_file:
        with open(child_pid_file, "w", encoding="utf-8") as handle:
            handle.write(str(child.pid))
    raise SystemExit(0)
elif mode == "interrupt" and not recovery:
    child = subprocess.Popen([
        sys.executable, "-c", "import time; time.sleep(30)"
    ])
    child_pid_file = os.environ.get("FAKE_CHILD_PID_FILE")
    if child_pid_file:
        with open(child_pid_file, "w", encoding="utf-8") as handle:
            handle.write(str(child.pid))
    while True:
        print(json.dumps({"type": "system", "subtype": "status"}), flush=True)
        time.sleep(0.1)
elif mode == "die_on_term" and not recovery:
    # Like a real CLI hit by a supervisor's process-tree SIGTERM: exit at once.
    import signal
    signal.signal(signal.SIGTERM, lambda *_: os._exit(143))
    ready_file = os.environ.get("FAKE_CLAUDE_READY_FILE")
    if ready_file:
        open(ready_file, "w", encoding="utf-8").close()
    while True:
        print(json.dumps({"type": "system", "subtype": "status"}), flush=True)
        time.sleep(0.1)
elif mode == "activity":
    for n in range(7):
        print(json.dumps({"type": "system", "subtype": "status", "n": n}), flush=True)
        time.sleep(0.7)
    answer("AGREE", "activity reset exercised")
elif mode == "subagent_stream" and not recovery:
    leak = ("CHECKPOINT\nelapsed: 1s\ntentative_verdict: DISAGREE\n"
            "new_results: NEW: SUBAGENT-LEAK\ncurrent_obstruction: none\n"
            "next_bounded_step: done\ntoken_cost: unavailable\nEND CHECKPOINT\n"
            "SUBAGENT-LEAK\nVERDICT: DISAGREE")
    def subagent_message():
        print(json.dumps({"type": "assistant", "parent_tool_use_id": "offline-agent",
            "message": {"content": [{"type": "text", "text": leak}]}}), flush=True)
    subagent_message()
    report = ("CHECKPOINT\nelapsed: 1s\ntentative_verdict: AGREE\n"
              "new_results: NEW: parent verified sub-agent evidence\n"
              "current_obstruction: none\nnext_bounded_step: done\n"
              "token_cost: unavailable\nEND CHECKPOINT\nMock parent report.\nVERDICT: AGREE")
    print(json.dumps({"type": "assistant",
        "message": {"content": [{"type": "text", "text": report}]}}), flush=True)
    subagent_message()
    # An empty result string makes the runner fall back to the last parent message.
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                      "result": ""}), flush=True)
elif mode == "stalled":
    answer("DISAGREE", "none")
elif mode == "disagree":
    answer("DISAGREE", "substantive continuing result")
elif mode == "danger_missing_once":
    answer("AGREE", "danger pass check")
else:
    if mode == "page_images_terminal_error":
        print(json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True}), flush=True)
    else:
        peer_big = int(os.environ.get("FAKE_PEER_BIG_BYTES", "0"))
        payload = ("checkpoint exercised\n" + "P" * peer_big) if (peer_big and not is_synthesis and not is_cold_reader) else "checkpoint exercised"
        answer("DISAGREE" if recovery and mode != "oversize" else "AGREE", payload)
'''


FAKE_CODEX = r'''#!/usr/bin/env python3
import json
import os
import subprocess
import sys
import time
import uuid

if sys.argv[1:3] == ["login", "status"]:
    if os.environ.get("FAKE_CODEX_AUTH") == "unauthenticated":
        print("Not logged in", file=sys.stderr)
        raise SystemExit(1)
    print("Logged in using ChatGPT")
    raise SystemExit(0)

out = sys.argv[sys.argv.index("-o") + 1]
prompt = sys.stdin.read()
mode = os.environ.get("FAKE_CODEX_MODE", "success")
is_synthesis = ("The debate reached CONSENSUS on the" in prompt and "FINAL AGREED ANSWER:" in prompt)
is_cold_reader = "COLD READER AUDIT:" in prompt
is_blind_pin = "BLIND PIN PHASE" in prompt or "unscored blind pin; end with VERDICT: PIN" in prompt
is_danger_pass = "Danger Pass" in prompt
thread_id = "00000000-0000-4000-8000-000000000001"
if is_cold_reader:
    thread_id = sys.argv[-2] if "resume" in sys.argv else str(uuid.uuid4())
print(json.dumps({"type": "thread.started", "thread_id": thread_id}), flush=True)
if mode == "activity":
    for _ in range(12):
        print(json.dumps({"type": "turn.started"}), flush=True)
        time.sleep(0.1)
call_log = os.environ.get("FAKE_CODEX_CALL_LOG")
if call_log:
    with open(call_log, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "argv": sys.argv[1:],
            "thread_id": thread_id,
            "prompt_length": len(prompt),
            "synthesis": is_synthesis,
            "cold_reader": is_cold_reader,
            "blind_pin": is_blind_pin,
            "danger_pass": is_danger_pass,
            "sees_claude_pin": "--- Claude BLIND PIN" in prompt,
            "sees_gemini_pin": "--- Gemini BLIND PIN" in prompt,
            "sees_claude_turn": "--- Claude said ---" in prompt,
            "sees_peer_text": ("Mock Claude report." in prompt or "Mock Gemini report." in prompt),
            "sees_debate_transcript": "DEBATE TRANSCRIPT:" in prompt,
            "sees_candidate": "CANDIDATE FINAL ANSWER TO AUDIT" in prompt,
            "sees_native_store_fence": all(p in prompt for p in ("~/.claude/", "~/.codex/", "~/.gemini/")),
            "sees_participant_journal_name": any(
                f".{p}-stream.jsonl" in prompt for p in ("claude", "codex", "gemini")
            ),
            "subagent_rule": "- Sub-agents:" in prompt,
            "recovery": "EXTERNAL RECOVERY TRANCHE" in prompt or "COLD READER RECOVERY:" in prompt or "SYNTHESIS RECOVERY:" in prompt,
            "compression": "COMPRESSION ONLY" in prompt,
            "keep_disagree": "Keep the exact final line VERDICT: DISAGREE" in prompt,
            "creates_files": "write longer material to a project file" in prompt,
        }) + "\n")
if is_cold_reader:
    model = sys.argv[sys.argv.index("--model") + 1]
    if mode == "cold_denied":
        print("not logged in", file=sys.stderr)
        raise SystemExit(1)
    if mode == "astra_capacity" and model == "gpt-6.3-astra":
        print(json.dumps({"type": "turn.failed", "error": {"message": "Model is at capacity"}}), flush=True)
        raise SystemExit(1)
pid_file = os.environ.get("FAKE_CODEX_PID_FILE")
if pid_file:
    with open(pid_file, "w", encoding="utf-8") as handle:
        handle.write(str(os.getpid()))
if is_blind_pin and os.environ.get("FAKE_CODEX_WAIT_ON_PIN") == "1":
    ready_file = os.environ.get("FAKE_CODEX_READY_FILE")
    if ready_file:
        open(ready_file, "w", encoding="utf-8").close()
    while True:
        time.sleep(0.1)
if mode == "leader_exits":
    child = subprocess.Popen([
        sys.executable, "-c", "import time; time.sleep(30)"
    ])
    child_pid_file = os.environ.get("FAKE_CHILD_PID_FILE")
    if child_pid_file:
        with open(child_pid_file, "w", encoding="utf-8") as handle:
            handle.write(str(child.pid))
    raise SystemExit(0)
if mode == "interrupt":
    child = subprocess.Popen([
        sys.executable, "-c", "import time; time.sleep(30)"
    ])
    child_pid_file = os.environ.get("FAKE_CHILD_PID_FILE")
    if child_pid_file:
        with open(child_pid_file, "w", encoding="utf-8") as handle:
            handle.write(str(child.pid))
    while True:
        time.sleep(0.1)
with open(out, "w", encoding="utf-8") as handle:
    verdict = "VERDICT: NOT AGREE" if mode == "malformed" else ("VERDICT: PIN" if is_blind_pin else "VERDICT: AGREE")
    stalled = os.environ.get("FAKE_CLAUDE_MODE") == "stalled" and mode != "progress"
    if stalled and not is_blind_pin:
        verdict = "VERDICT: DISAGREE"
    progress = "NONE: repeated search" if stalled else "NEW: independently checked answer"
    dp_tag = "\nPart 1: CLEAR (codex danger pass)." if is_danger_pass else ""
    report = f"CHECKPOINT\nelapsed: 1s\ntentative_verdict: testing\nnew_results: {progress}\ncurrent_obstruction: none\nnext_bounded_step: done\ntoken_cost: unavailable\nEND CHECKPOINT\nMock Codex report.{dp_tag}\n{verdict}\n"
    if is_cold_reader:
        cr_verdict = "VERDICT: DISAGREE" if mode == "cold_reader_disagree" else "VERDICT: AGREE"
        cr_body = "Mock Codex cold-reader audit." + ("\nPart 1: CLEAR (cold read)." if is_danger_pass else "")
        report = (
            "CHECKPOINT\nelapsed: 1s\ntentative_verdict: AGREE\n"
            "new_results: NEW: cold read complete\ncurrent_obstruction: none\n"
            f"next_bounded_step: done\ntoken_cost: unavailable\nEND CHECKPOINT\n{cr_body}\n{cr_verdict}\n"
        )
        if mode == "cold_compress" and "resume" not in sys.argv:
            report = report.replace(cr_verdict, "missing final verdict")
        elif mode == "cold_compress" and "COMPRESSION ONLY" not in prompt:
            report = report.replace(cr_body, "x" * 45000)
    if mode == "missing_checkpoint":
        report = "I endorse the answer.\nVERDICT: AGREE\n"
    if mode == "oversize_once" and "resume" not in sys.argv:
        report = report.replace("Mock Codex report.", "x" * 50000)
    if mode == "line_separators":
        report = report.replace("Mock Codex report.", "Mock Codex report: a\u2028b\u2029c\x85d.")
    if is_synthesis:
        if mode == "synthesis_oversize_dissent" and "resume" not in sys.argv:
            report = (
                "CHECKPOINT\nelapsed: 1s\ntentative_verdict: DISAGREE\n"
                "new_results: NEW: codex dissent\ncurrent_obstruction: none\n"
                "next_bounded_step: done\ntoken_cost: unavailable\nEND CHECKPOINT\n"
                + ("D" * 45000) + "\nVERDICT: DISAGREE\n"
            )
        elif mode == "synthesis_oversize_dissent" and "resume" in sys.argv:
            report = (
                "CHECKPOINT\nelapsed: 1s\ntentative_verdict: AGREE\n"
                "new_results: NEW: codex synthesis recovered\ncurrent_obstruction: none\n"
                "next_bounded_step: done\ntoken_cost: unavailable\nEND CHECKPOINT\n"
                "Mock Codex synthesis recovered from oversize dissent.\nVERDICT: AGREE\n"
            )
        else:
            report = (
                "CHECKPOINT\nelapsed: 1s\ntentative_verdict: AGREE\n"
                "new_results: NEW: codex synthesis\ncurrent_obstruction: none\n"
                "next_bounded_step: done\ntoken_cost: unavailable\nEND CHECKPOINT\n"
                "Mock Codex synthesis.\nVERDICT: AGREE\n"
            )
    handle.write(report)
if mode == "retried_error":
    # Codex reports a retried stream reconnect as a top-level error event.
    print(json.dumps({"type": "error", "message": "Reconnecting... 1/5"}), flush=True)
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": report}}), flush=True)
print(json.dumps({"type": "turn.completed"}), flush=True)
'''


FAKE_AGY = r'''#!/usr/bin/env python3
import json
import os
import subprocess
import sys
import time
import uuid

if sys.argv[1:2] == ["usage"]:
    if os.environ.get("FAKE_AGY_AUTH") == "unauthenticated":
        print("authentication required", file=sys.stderr)
        raise SystemExit(1)
    print("Quota:\nGemini Models          Weekly Limit Remaining     90%   2026-12-17 13:10 EST")
    raise SystemExit(0)

raw_stdin = sys.stdin.read().strip()
msg = json.loads(raw_stdin.splitlines()[0]) if raw_stdin else {}
prompt = msg.get("message", {}).get("content", "")
raw_prompt_bytes = len(prompt.encode("utf-8"))
trunc_limit = int(os.environ.get("FAKE_AGY_TRUNCATE_BYTES", "0"))
truncated = False
if trunc_limit > 0 and raw_prompt_bytes > trunc_limit:
    truncated = True
    prompt = prompt.encode("utf-8")[:trunc_limit].decode("utf-8", errors="ignore")
mode = os.environ.get("FAKE_AGY_MODE", "success")
is_synthesis = ("The debate reached CONSENSUS on the" in prompt and "FINAL AGREED ANSWER:" in prompt)
is_cold_reader = "COLD READER AUDIT:" in prompt
is_blind_pin = "BLIND PIN PHASE" in prompt or "unscored blind pin; end with VERDICT: PIN" in prompt
is_danger_pass = "Danger Pass" in prompt
is_recovery = ("EXTERNAL RECOVERY TRANCHE" in prompt
               or "SYNTHESIS RECOVERY:" in prompt
               or "COLD READER RECOVERY:" in prompt)
resumed = "--conversation" in sys.argv
cid = sys.argv[sys.argv.index("--conversation") + 1] if resumed else str(uuid.uuid4())

call_log = os.environ.get("FAKE_AGY_CALL_LOG")
if call_log:
    with open(call_log, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "argv": sys.argv[1:],
            "conversation_id": cid,
            "resumed": resumed,
            "prompt_length": len(prompt),
            "prompt_bytes": raw_prompt_bytes,
            "truncated": truncated,
            "synthesis": is_synthesis,
            "cold_reader": is_cold_reader,
            "blind_pin": is_blind_pin,
            "danger_pass": is_danger_pass,
            "recovery": is_recovery,
            "compression": "COMPRESSION ONLY" in prompt,
            "delivery_reason": "Validation failed: Report exceeds conservative" in prompt,
            "missing_controls": "Validation failed: Missing or malformed final verdict" in prompt,
            "progress_reason": any(line.startswith("Validation failed:") and "new_results" in line
                                   for line in prompt.split("\n")),
            "sees_question": "QUESTION:" in prompt,
            "sees_task": ("YOUR TASK THIS TURN:" in prompt or "FINAL AGREED ANSWER:" in prompt or "COLD READER AUDIT:" in prompt),
            "sees_verdict_cue": "VERDICT: AGREE" in prompt,
            "sees_untrusted_fence": "BEGIN UNTRUSTED REFERENCE CONTEXT" in prompt,
            "sees_cold_journal_in_fence": ".cold-reader-stream.jsonl" in prompt,
            "sees_native_store_fence": all(p in prompt for p in ("~/.claude/", "~/.codex/", "~/.gemini/")),
            "sees_claude_pin": "--- Claude BLIND PIN" in prompt,
            "sees_codex_pin": "--- Codex BLIND PIN" in prompt,
            "sees_claude_turn": "--- Claude said ---" in prompt,
            "sees_codex_turn": "--- Codex said ---" in prompt,
            "sees_peer_text": ("Mock Claude report." in prompt or "Mock Codex report." in prompt),
            "sees_debate_transcript": "DEBATE TRANSCRIPT:" in prompt,
            "sees_candidate": "CANDIDATE FINAL ANSWER TO AUDIT" in prompt,
            "sees_context_doc": "SECRET-CONTEXT-DOC" in prompt,
            "sees_participant_journal_name": any(
                f".{p}-stream.jsonl" in prompt for p in ("claude", "codex", "gemini")
            ),
            "sees_neutral_journal_fence": ".*-stream.jsonl" in prompt,
            "subagent_rule": "- Sub-agents:" in prompt,
            "forbids_subagents": "delegate your role to a sub-agent" in prompt,
            "creates_files": "write longer material to a project file" in prompt
                             or "longer supporting material in a project file" in prompt,
            "checkpoint_template": "END CHECKPOINT" in prompt,
        }) + "\n")

pid_file = os.environ.get("FAKE_AGY_PID_FILE")
if pid_file:
    with open(pid_file, "w", encoding="utf-8") as handle:
        handle.write(str(os.getpid()))

print(json.dumps({"event": "init", "conversation_id": cid, "init": {"cwd": os.getcwd(), "tools": []}}), flush=True)

if is_cold_reader and not is_recovery and os.environ.get("FAKE_DELETE_AGY_ON_COLD_FIRST"):
    del_path = os.environ["FAKE_DELETE_AGY_ON_COLD_FIRST"]
    if os.path.exists(del_path):
        os.unlink(del_path)
    bad = "CHECKPOINT\nelapsed: 1s\ntentative_verdict: AGREE\nnew_results: NEW: partial\ncurrent_obstruction: none\nnext_bounded_step: done\ntoken_cost: unavailable\nEND CHECKPOINT\nMissing verdict line."
    print(json.dumps({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": bad}}), flush=True)
    raise SystemExit(0)

if is_synthesis and mode == "synthesis_recover" and not is_recovery:
    time.sleep(20)
if is_cold_reader and mode == "cold_reader_recover" and not is_recovery:
    time.sleep(20)

if (mode == "interrupt" or (is_cold_reader and mode == "cold_reader_interrupt")) and not is_recovery:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    child_pid_file = os.environ.get("FAKE_CHILD_PID_FILE")
    if child_pid_file:
        with open(child_pid_file, "w", encoding="utf-8") as handle:
            handle.write(str(child.pid))
    while True:
        time.sleep(0.1)

if mode == "terminal_error":
    print(json.dumps({"event": "result", "result": {
        "conversation_id": cid, "status": "ERROR", "response": "",
        "error": "simulated gemini failure",
    }}), flush=True)
    raise SystemExit(0)

if mode == "disagree_once":
    count_file = os.environ.get("FAKE_AGY_COUNT_FILE")
    calls = 0
    if count_file and os.path.exists(count_file):
        calls = int(open(count_file, encoding="utf-8").read().strip() or "0")
    calls += 1
    if count_file:
        open(count_file, "w", encoding="utf-8").write(str(calls))
    verdict = "DISAGREE" if calls == 1 else "AGREE"
    progress = "NEW: round 1 objection" if calls == 1 else "NEW: round 2 agreement"
elif is_cold_reader:
    verdict = "DISAGREE" if mode == "cold_reader_disagree" else "AGREE"
    progress = "NEW: cold reader audit findings"
elif is_synthesis:
    verdict = "AGREE"
    progress = "NEW: gemini synthesis"
elif mode == "stalled":
    verdict = "DISAGREE"
    progress = "NONE: repeated search"
elif mode == "disagree":
    verdict = "DISAGREE"
    progress = "NEW: continuing gemini analysis"
else:
    verdict = "PIN" if is_blind_pin else "AGREE"
    progress = "NEW: independently checked by gemini"

if is_cold_reader:
    body = "Mock Gemini cold-reader recovered." if is_recovery else "Mock Gemini cold-reader audit."
else:
    body = "Mock Gemini synthesis recovered." if (is_synthesis and is_recovery) else (
        "Mock Gemini synthesis." if is_synthesis else "Mock Gemini report."
    )
if is_danger_pass:
    body = body + "\nPart 1: CLEAR (gemini danger pass)."
if mode == "oversize_once" and not is_recovery:
    body = "g" * 50000
elif mode == "line_separators":
    body = "Mock Gemini report: x\u2028y\u2029z\x85w."

report = (
    f"CHECKPOINT\nelapsed: 1s\ntentative_verdict: {verdict}\n"
    f"new_results: {progress}\ncurrent_obstruction: none\n"
    f"next_bounded_step: done\ntoken_cost: unavailable\nEND CHECKPOINT\n"
    f"{body}\nVERDICT: {verdict}"
)

field = os.environ.get("FAKE_AGY_RETRY_FIELD" if is_recovery else "FAKE_AGY_INITIAL_FIELD")
if field is not None:
    report = report.replace(f"new_results: {progress}\n", field, 1)

if mode == "bad_then_large":
    if not is_recovery:
        report = report.split("END CHECKPOINT")[0] + "END CHECKPOINT\nInterim activity only."
    elif "COMPRESSION ONLY" not in prompt:
        report = report.replace(body, "OVERSIZE-PAYLOAD " + "λ" * 1000)
        padding = "x" * (40872 - len(report.encode()))
        report = report.replace("OVERSIZE-PAYLOAD", padding + "OVERSIZE-PAYLOAD")
        assert len(report.encode()) == 40872

if mode == "subagent_stream" and not is_recovery:
    leak = (
        "CHECKPOINT\nelapsed: 1s\ntentative_verdict: DISAGREE\n"
        "new_results: NEW: SUBAGENT-LEAK\ncurrent_obstruction: none\n"
        "next_bounded_step: done\ntoken_cost: unavailable\nEND CHECKPOINT\n"
        "SUBAGENT-LEAK\nVERDICT: DISAGREE"
    )
    print(json.dumps({"event": "step_update", "step_update": {
        "conversation_id": cid, "step_index": 1, "state": "DONE",
        "step_type": "agent_response", "text_delta": leak,
        "subagent_info": {"subagents": [{"role": "helper"}]},
    }}), flush=True)
    # Stream parent response in two chunks; leave result.response empty to test fallback.
    half = len(report) // 2
    print(json.dumps({"event": "step_update", "step_update": {
        "conversation_id": cid, "step_index": 2, "state": "ACTIVE",
        "step_type": "agent_response", "text_delta": report[:half],
    }}), flush=True)
    print(json.dumps({"event": "step_update", "step_update": {
        "conversation_id": cid, "step_index": 2, "state": "DONE",
        "step_type": "agent_response", "text_delta": report[half:],
    }}), flush=True)
    print(json.dumps({"event": "result", "result": {
        "conversation_id": cid, "status": "SUCCESS", "response": "",
    }}), flush=True)
else:
    half = len(report) // 2
    print(json.dumps({"event": "step_update", "step_update": {
        "conversation_id": cid, "step_index": 2, "state": "ACTIVE",
        "step_type": "agent_response", "text_delta": report[:half],
    }}), flush=True)
    print(json.dumps({"event": "step_update", "step_update": {
        "conversation_id": cid, "step_index": 2, "state": "DONE",
        "step_type": "agent_response", "text_delta": report[half:],
    }}), flush=True)
    print(json.dumps({"event": "result", "result": {
        "conversation_id": cid, "status": "SUCCESS", "response": report,
    }}), flush=True)
'''


def write_executable(path, text):
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def assert_process_gone(pid):
    for _ in range(40):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    raise AssertionError(f"subprocess {pid} survived runner cleanup")


def run_case(root, fake_bin, name, mode, extra_args=None, *, synthesize=False,
             max_rounds=1, expected_code=0, extra_env=None, stderr_box=None, cwd=None):
    save = root / f"{name}.md"
    progress = root / f"{name}.progress.md"
    env = dict(os.environ)
    for key in (
        "CONSENSUS_CLAUDE_MODEL",
        "CONSENSUS_CLAUDE_EFFORT",
        "CONSENSUS_CODEX_MODEL",
        "CONSENSUS_CODEX_REASONING_EFFORT",
        "CONSENSUS_GEMINI_MODEL",
        "CONSENSUS_GEMINI_EFFORT",
        "CONSENSUS_GEMINI_PROMPT_MAX_BYTES",
    ):
        env.pop(key, None)
    env["PATH"] = str(fake_bin) + os.pathsep + env.get("PATH", "")
    env["FAKE_CLAUDE_MODE"] = mode
    if extra_env:
        env.update(extra_env)
    command = [
        sys.executable, str(RUNNER), "--quiet", "--max-rounds", str(max_rounds),
        "--claude-report-deadline", "1",
        "--claude-recovery-timeout", "2", "--save", str(save),
        "--progress", str(progress),
    ]
    if not synthesize:
        command.append("--no-synthesize")
    if extra_args:
        command.extend(extra_args)
    command.append(name)
    proc = subprocess.run(
        command,
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if stderr_box is not None:
        stderr_box.append(proc.stderr)
    if proc.returncode != expected_code:
        raise AssertionError(proc.stderr or proc.stdout)
    manifest = Path(str(progress) + ".protocol.json")
    protocol = json.loads(manifest.read_text(encoding="utf-8"))
    assert protocol["stream_activity_extends_absolute_deadline"] is False
    active = protocol.get("participants", ["Claude", "Codex"])
    first_journal = Path(str(progress) + f".{active[0].lower()}-stream.jsonl")
    for who in active:
        journal_path = Path(str(progress) + f".{who.lower()}-stream.jsonl")
        assert stat.S_IMODE(journal_path.stat().st_mode) == 0o600
        jrows = [json.loads(line) for line in journal_path.read_text().splitlines() if line]
        assert jrows and jrows[0]["type"] == "consensus_stream_journal"
    claude_journal = Path(str(progress) + ".claude-stream.jsonl")
    chosen_journal = claude_journal if claude_journal.exists() else first_journal
    rows = [json.loads(line) for line in chosen_journal.read_text().splitlines() if line]
    assert save.exists() and progress.exists()
    return (
        progress.read_text(encoding="utf-8"),
        rows,
        transcript.read_text(encoding="utf-8") if (transcript := save).exists() else "",
    )


def check_progress_clarification(root, fake_bin):
    """Only validated progress can complete a turn or affect a stall."""
    def run(label, field, *, participants="claude,gemini", mode="stalled", persistent=False):
        log = root / f"{label}-agy.jsonl"
        env = {"FAKE_AGY_MODE": mode, "FAKE_AGY_CALL_LOG": str(log),
               "FAKE_AGY_INITIAL_FIELD": field}
        if persistent:
            env["FAKE_AGY_RETRY_FIELD"] = field
        progress, _, transcript = run_case(
            root, fake_bin, label, mode, max_rounds=2, expected_code=1 if persistent else 0,
            extra_args=["--participants", participants], extra_env=env)
        calls = [json.loads(row) for row in log.read_text().splitlines()]
        assert not calls[0]["resumed"] and not calls[0]["recovery"]
        return progress, transcript, calls

    # The earlier participants give explicit NONE. A plain-language final
    # negative should finish the streak immediately, without a clarification.
    for participants, negative in (("claude,gemini", "No progress"),
                                   ("claude,codex,gemini", "NO NEW RESULTS.")):
        count = len(participants.split(","))
        progress, transcript, calls = run(
            f"negative-{count}", f"new_results: {negative}\n", participants=participants)
        assert "NO CONSENSUS — STALLED" in transcript and transcript.count("new_results: NONE") == count
        assert progress.count("turn completed") == count
        assert "Gemini report format repaired" in progress and "recovery: yes" not in progress
        assert len(calls) == 1

    progress, transcript, calls = run("explicit-progress", "new_results: new: verified case 4\n")
    assert len(calls) == 2 and not any(c["recovery"] for c in calls)
    assert "STALLED" not in transcript and transcript.count("new_results: NEW: verified case 4") == 2

    for label, field in (("missing", ""), ("blank", "new_results: \n"),
                         ("bare", "new_results: NEW:\n"), ("unclear", "new_results: Still checking\n")):
        progress, transcript, calls = run("clarify-" + label, field)
        assert len(calls) == 2, (label, calls)
        initial, retry = calls
        assert retry["recovery"] and retry["resumed"] and retry["progress_reason"]
        assert retry["conversation_id"] == initial["conversation_id"]
        assert "Gemini invalid report 1/2" in progress and progress.count("Gemini turn completed") == 1
        assert "NO CONSENSUS — STALLED" in transcript
        assert transcript.count("## Gemini") == 1 and transcript.count("new_results: NONE") == 2

    # Either unanimous agreement or a stall would follow if this last vote
    # were counted. The second invalid report must instead end the attempt.
    for mode in ("success", "stalled"):
        progress, transcript, calls = run("unclear-twice-" + mode, "new_results: Maybe\n",
                                          mode=mode, persistent=True)
        assert len(calls) == 2 and calls[1]["progress_reason"]
        assert "Gemini invalid report 2/2" in progress and "Gemini turn completed" not in progress
        assert "ABORTED" in transcript and "## Gemini" not in transcript
        assert "CONSENSUS REACHED" not in transcript and "STALLED" not in transcript


def check_cold_reader_selection(root, fake_bin):
    """Exercise the real Codex command line and distinguish votes from unavailability."""
    def run(label, participants, mode="success", extra=(), reader_args=("--cold-reader",)):
        log = root / f"{label}-codex.jsonl"
        progress, _, transcript = run_case(
            root, fake_bin, label, "synthesis_success", synthesize=True,
            extra_args=["--participants", participants, *reader_args, *extra],
            extra_env={"FAKE_CODEX_MODE": mode, "FAKE_CODEX_CALL_LOG": str(log)},
        )
        manifest = json.loads((root / f"{label}.progress.md.protocol.json").read_text())
        calls = [json.loads(row) for row in log.read_text().splitlines()]
        return calls, manifest, progress, transcript

    def check_settings(call, model, effort):
        argv = call["argv"]
        assert argv[argv.index("--model") + 1] == model, argv
        assert f'model_reasoning_effort="{effort}"' in argv, argv
        if call["cold_reader"]:
            assert "features.multi_agent=false" in argv
            assert not call["sees_debate_transcript"] and not call["sees_peer_text"]
            assert not call["sees_participant_journal_name"]

    # The main Codex model can even synthesize. Neither role inherits the
    # other's pins. A malformed cold report must recover in the Astra session.
    calls, manifest, progress, transcript = run(
        "astra-recovery", "claude,codex:custom-main:high", "cold_compress",
        extra=("--synthesizer", "codex", "--subagents", "2"))
    assert len(calls) == 5 and calls[1]["synthesis"], calls
    for call in calls[:2]:
        check_settings(call, "custom-main", "high")
    for call in calls[2:]:
        check_settings(call, "gpt-6.3-astra", "ultra")
        assert call["thread_id"] == calls[2]["thread_id"] != calls[0]["thread_id"]
    assert "resume" not in calls[2]["argv"] and calls[2]["sees_candidate"]
    assert all("resume" in c["argv"] and not c["sees_candidate"] for c in calls[3:])
    assert calls[-1]["compression"] and "Codex cold-reader recovered" in progress
    assert manifest["model_selection"]["models"]["openai"]["model"] == "custom-main"
    assert manifest["cold_reader_selection"]["model"] == "gpt-6.3-astra"
    assert "Cold reader (Codex): gpt-6.3-astra/ultra" in transcript

    # A valid dissent stands even when Codex did not debate.
    calls, manifest, progress, transcript = run("astra-only", "claude,gemini", "cold_reader_disagree")
    assert len(calls) == 1 and calls[0]["cold_reader"]
    check_settings(calls[0], "gpt-6.3-astra", "ultra")
    assert manifest["participants"] == ["Claude", "Gemini"]
    assert "Cold reader audit (Codex, verdict: DISAGREE" in transcript
    assert "Cold reader fallback" not in progress

    # A failed Astra request may use the active Codex model, in a fresh thread.
    calls, manifest, progress, transcript = run(
        "astra-busy", "claude,codex:custom-main:high,gemini", "astra_capacity")
    assert len(calls) == 3
    check_settings(calls[1], "gpt-6.3-astra", "ultra")
    check_settings(calls[2], "custom-main", "high")
    assert calls[1]["thread_id"] != calls[2]["thread_id"]
    assert "resume" not in calls[2]["argv"] and calls[2]["sees_candidate"]
    assert manifest["cold_reader_selection"]["model"] == "custom-main"
    assert manifest["cold_reader_unavailable"][0]["model"] == "gpt-6.3-astra"
    assert "Cold reader fallback" in progress and "Cold reader (Codex): custom-main/high" in transcript
    assert "Cold reader audit (Codex, verdict: AGREE" in transcript

    calls, manifest, progress, transcript = run(
        "astra-denied", "claude,gemini:custom-gemini:high", "cold_denied")
    assert len(calls) == 1 and manifest["cold_reader"] == "Gemini"
    assert "Cold reader (Gemini): custom-gemini/high" in transcript
    assert "Cold reader audit (Gemini, verdict: AGREE" in transcript

    # An explicit provider selection is binding, including when unavailable.
    calls, manifest, progress, transcript = run(
        "cold-pinned", "claude,codex:custom-main:high", "cold_denied",
        reader_args=("--cold-reader-provider", "codex"))
    assert len(calls) == 2 and calls[-1]["cold_reader"]
    for call in calls:
        check_settings(call, "custom-main", "high")
    assert "Cold reader fallback" not in progress
    assert "Cold reader audit (Codex, verdict: FAILED" in transcript


def main():
    # No inherited fake-provider actions or prompt budgets, especially
    # paths used by the mutation and missing-provider fixtures.
    for key in list(os.environ):
        if key.startswith("FAKE_") or key == "CONSENSUS_GEMINI_PROMPT_MAX_BYTES":
            os.environ.pop(key)
    with tempfile.TemporaryDirectory(prefix="consensus-skill-test-") as tmp:
        root = Path(tmp)
        docs = root / "model-docs"
        docs.mkdir()
        (docs / "openai.md").write_text(
            "---\nlatestModelInfo:\n  model: gpt-99-flagship\n---\n"
            "Old examples use gpt-6-astra.\n", encoding="utf-8")
        (docs / "claude.md").write_text(
            "## Compare models\n"
            "| Feature | New flagship | Cheaper model |\n"
            "| Description | For demanding reasoning and agentic work | Fast |\n"
            "| Claude API ID | " + chr(96) + "claude-next-99" + chr(96)
            + " | claude-haiku-100 |\n"
            "## Legacy\nclaude-fable-5-1\n", encoding="utf-8")
        # Every subprocess in this suite uses explicit offline doc fixtures.
        os.environ["CONSENSUS_MODEL_DOCS_DIR"] = str(docs)
        fake_bin = root / "bin"
        fake_bin.mkdir()
        write_executable(fake_bin / "claude", textwrap.dedent(FAKE_CLAUDE))
        write_executable(fake_bin / "codex", textwrap.dedent(FAKE_CODEX))
        write_executable(fake_bin / "agy", textwrap.dedent(FAKE_AGY))

        success, _, _ = run_case(root, fake_bin, "success", "success")
        assert "Run completed" in success

        for image_mode in ("page_images", "large_page_image"):
            image_progress, image_rows, image_transcript = run_case(root, fake_bin, image_mode, image_mode)
            assert "CONSENSUS REACHED" in image_transcript and "invalid report" not in image_progress
            assert sum(len(row.get("line", "").encode("utf-8")) for row in image_rows) > 2_000_000
            assert "image/png" in "".join(row.get("line", "") for row in image_rows)
        error_progress, _, error_transcript = run_case(
            root, fake_bin, "images-terminal-error", "page_images_terminal_error", expected_code=1,
        )
        assert "terminal failure" in error_progress and "CONSENSUS REACHED" not in error_transcript

        claude_log = root / "latest-claude.jsonl"
        codex_log = root / "latest-codex.jsonl"
        run_case(
            root,
            fake_bin,
            "latest-high-defaults",
            "success",
            extra_env={
                "FAKE_CLAUDE_CALL_LOG": str(claude_log),
                "FAKE_CODEX_CALL_LOG": str(codex_log),
            },
        )
        neutral_claude_args = json.loads(claude_log.read_text().splitlines()[0])["argv"]
        neutral_codex_args = json.loads(codex_log.read_text().splitlines()[0])["argv"]
        assert neutral_claude_args[neutral_claude_args.index("--model") + 1] == "claude-opus-5-5"
        assert neutral_claude_args[neutral_claude_args.index("--effort") + 1] == "xhigh"
        assert neutral_codex_args[neutral_codex_args.index("--model") + 1] == "gpt-6.2-sol"
        assert 'model_reasoning_effort="xhigh"' in neutral_codex_args
        assert json.loads(claude_log.read_text().splitlines()[0])["effort_env"] == "xhigh"
        protocol = json.loads((root / "latest-high-defaults.progress.md.protocol.json").read_text())
        assert protocol["model_selection"]["models"]["openai"]["model"] == "gpt-6.2-sol"
        assert protocol["model_selection"]["models"]["claude"] == {
            "model": "claude-opus-5-5", "effort": "xhigh",
            "source": "skill default: claude-opus-5-5",
            "effort_source": "skill default: xhigh",
        }

        resolver_env = dict(os.environ)
        for key in ("CONSENSUS_CLAUDE_MODEL", "CONSENSUS_CODEX_MODEL",
                    "CONSENSUS_CLAUDE_EFFORT", "CONSENSUS_CODEX_REASONING_EFFORT"):
            resolver_env.pop(key, None)
        resolved = subprocess.run([str(RUNNER), "--resolve-models"],
                                  env=resolver_env, capture_output=True, text=True, check=True)
        assert json.loads(resolved.stdout)["models"]["claude"]["effort"] == "xhigh"
        # A changing or missing Claude flagship table must not change the default.
        openai_only = root / "openai-only-docs"
        openai_only.mkdir()
        (openai_only / "openai.md").write_text((docs / "openai.md").read_text())
        resolver_env["CONSENSUS_MODEL_DOCS_DIR"] = str(openai_only)
        default_claude = subprocess.run([str(RUNNER), "--resolve-models"],
                                       env=resolver_env, capture_output=True,
                                       text=True, check=True)
        assert json.loads(default_claude.stdout)["models"]["claude"] == {
            "model": "claude-opus-5-5", "effort": "xhigh",
            "source": "skill default: claude-opus-5-5",
            "effort_source": "skill default: xhigh",
        }
        # Malformed documentation is never consulted, so resolution still succeeds.
        malformed = root / "malformed-docs"
        malformed.mkdir()
        (malformed / "openai.md").write_text("Historical mention: gpt-5.5\n")
        resolver_env["CONSENSUS_MODEL_DOCS_DIR"] = str(malformed)
        failed = subprocess.run([str(RUNNER), "--resolve-models"],
                                env=resolver_env, capture_output=True, text=True)
        assert failed.returncode == 0  # Fixed defaults never consult an incidental document snapshot.
        # Explicit pins work without readable current documentation.
        resolver_env.update(CONSENSUS_CODEX_MODEL="pinned-openai",
                            CONSENSUS_CLAUDE_MODEL="pinned-claude")
        pinned = subprocess.run([str(RUNNER), "--resolve-models"],
                                env=resolver_env, capture_output=True, text=True, check=True)
        assert json.loads(pinned.stdout)["models"]["claude"]["model"] == "pinned-claude"
        # An effort-only override is recorded as an override, not as a default.
        effort_env = dict(resolver_env, CONSENSUS_CLAUDE_EFFORT="low")
        effort_env.pop("CONSENSUS_CLAUDE_MODEL")
        effort_only = json.loads(subprocess.run(
            [str(RUNNER), "--resolve-models"], env=effort_env, capture_output=True,
            text=True, check=True).stdout)["models"]["claude"]
        assert effort_only["effort"] == "low"
        assert effort_only["source"] == "skill default: claude-opus-5-5"
        assert effort_only["effort_source"] == "explicit CONSENSUS effort override"
        symbols = runpy.run_path(str(RUNNER))
        for bad in (
            "## Compare models\n| Description | Fast |\n| Claude API ID | claude-cheap |\n",
            "## Compare models\n| Description | Most capable | Demanding reasoning |\n"
            "| Claude API ID | claude-one | claude-two |\n",
        ):
            try:
                symbols["parse_claude_model"](bad)
            except ValueError:
                pass
            else:
                raise AssertionError("ambiguous/nonflagship Claude table was accepted")

        claude_log = root / "override-claude.jsonl"
        codex_log = root / "override-codex.jsonl"
        run_case(
            root,
            fake_bin,
            "model-overrides",
            "success",
            extra_env={
                "FAKE_CLAUDE_CALL_LOG": str(claude_log),
                "FAKE_CODEX_CALL_LOG": str(codex_log),
                "CONSENSUS_CLAUDE_MODEL": "mock-claude",
                "CONSENSUS_CLAUDE_EFFORT": "high",
                "CONSENSUS_CODEX_MODEL": "mock-codex",
                "CONSENSUS_CODEX_REASONING_EFFORT": "high",
            },
        )
        override_claude_args = json.loads(claude_log.read_text().splitlines()[0])["argv"]
        override_codex_args = json.loads(codex_log.read_text().splitlines()[0])["argv"]
        assert override_claude_args[override_claude_args.index("--model") + 1] == "mock-claude"
        assert override_claude_args[override_claude_args.index("--effort") + 1] == "high"
        assert override_codex_args[override_codex_args.index("--model") + 1] == "mock-codex"
        assert 'model_reasoning_effort="high"' in override_codex_args

        # Sub-agents stay forbidden unless a run opts in with --subagents N.
        default_claude = json.loads((root / "latest-claude.jsonl").read_text().splitlines()[0])
        default_codex = json.loads((root / "latest-codex.jsonl").read_text().splitlines()[0])
        assert default_claude["background_disabled"] == "1"
        assert default_claude["argv"][default_claude["argv"].index("--disallowedTools") + 1] == "Agent,Task"
        assert default_claude["forbids_subagents"] and not default_claude["subagent_rule"]
        assert not default_codex["subagent_rule"]
        assert "features.multi_agent=false" in default_codex["argv"]
        assert "features.multi_agent=true" not in default_codex["argv"]
        assert not any(arg.startswith("agents.") for arg in default_codex["argv"])
        assert json.loads((root / "latest-high-defaults.progress.md.protocol.json")
                          .read_text())["research_subagents_per_participant"] == 0

        claude_log = root / "subagents-claude.jsonl"
        codex_log = root / "subagents-codex.jsonl"
        sub_progress, _, sub_transcript = run_case(
            root, fake_bin, "subagents", "subagent_stream", extra_args=["--subagents", "3"],
            extra_env={"FAKE_CLAUDE_CALL_LOG": str(claude_log),
                       "FAKE_CODEX_CALL_LOG": str(codex_log)},
        )
        sub_claude = json.loads(claude_log.read_text().splitlines()[0])
        sub_codex = json.loads(codex_log.read_text().splitlines()[0])
        assert sub_claude["background_disabled"] == "1"
        assert sub_claude["subagent_rule"] and not sub_claude["forbids_subagents"]
        assert "--disallowedTools" not in sub_claude["argv"]
        assert sub_codex["subagent_rule"]
        for flag in ("features.multi_agent=true",
                     "agents.max_concurrent_threads_per_session=3", "agents.max_depth=1"):
            assert flag in sub_codex["argv"]
        # Sub-agent text never becomes the participant's checkpoint or report.
        assert "CONSENSUS REACHED" in sub_transcript and "Mock parent report." in sub_transcript
        assert "SUBAGENT-LEAK" not in sub_progress + sub_transcript
        assert "up to 3 at a time" in sub_progress
        assert json.loads((root / "subagents.progress.md.protocol.json")
                          .read_text())["research_subagents_per_participant"] == 3

        # Recovery tranches never receive sub-agents, for either participant.
        claude_log = root / "subagents-recovery-claude.jsonl"
        codex_log = root / "subagents-recovery-codex.jsonl"
        sub_recovery, _, _ = run_case(
            root, fake_bin, "subagents-recovery", "timeout_recover",
            extra_args=["--subagents", "2"],
            extra_env={"FAKE_CLAUDE_CALL_LOG": str(claude_log),
                       "FAKE_CODEX_CALL_LOG": str(codex_log),
                       "FAKE_CODEX_MODE": "oversize_once"},
        )
        assert sub_recovery.count("recovery: yes") >= 2
        claude_calls = [json.loads(line) for line in claude_log.read_text().splitlines()]
        codex_records = [json.loads(line) for line in codex_log.read_text().splitlines()]
        codex_calls = [record["argv"] for record in codex_records]
        # The recovery prompt itself withdraws sub-agents and new-file creation.
        assert claude_calls[0]["subagent_rule"] and claude_calls[0]["creates_files"]
        assert claude_calls[1]["recovery_prompt"] and claude_calls[1]["forbids_subagents"]
        assert not claude_calls[1]["subagent_rule"] and not claude_calls[1]["creates_files"]
        assert codex_records[0]["subagent_rule"] and codex_records[0]["creates_files"]
        assert codex_records[1]["recovery"]
        assert not codex_records[1]["subagent_rule"] and not codex_records[1]["creates_files"]
        assert claude_calls[0]["background_disabled"] == "1"
        assert claude_calls[1]["background_disabled"] == "1"
        assert claude_calls[1]["argv"][claude_calls[1]["argv"].index("--disallowedTools") + 1] == "Agent,Task"
        assert "agents.max_concurrent_threads_per_session=2" in codex_calls[0]
        assert "resume" in codex_calls[1]
        assert not any(arg.startswith("agents.") for arg in codex_calls[1])
        assert "features.multi_agent=false" in codex_calls[1]
        assert "features.multi_agent=true" not in codex_calls[1]

        # Audit C8: enforce the flags on every ordinary resumed research tranche.
        claude_log = root / "subagents-rounds-claude.jsonl"
        codex_log = root / "subagents-rounds-codex.jsonl"
        run_case(root, fake_bin, "subagents-rounds", "disagree", max_rounds=3,
                 extra_args=["--subagents", "3"],
                 extra_env={"FAKE_CLAUDE_CALL_LOG": str(claude_log),
                            "FAKE_CODEX_CALL_LOG": str(codex_log)})
        claude_calls = [json.loads(line) for line in claude_log.read_text().splitlines()]
        codex_calls = [json.loads(line) for line in codex_log.read_text().splitlines()]
        assert len(claude_calls) == len(codex_calls) == 3
        for index, call in enumerate(claude_calls):
            assert call["background_disabled"] == "1" and call["subagent_rule"]
            assert "--disallowedTools" not in call["argv"]
            assert ("--resume" in call["argv"]) == (index > 0)
        for index, call in enumerate(codex_calls):
            assert call["subagent_rule"]
            assert ("resume" in call["argv"]) == (index > 0)
            for flag in ("features.multi_agent=true", "agents.max_concurrent_threads_per_session=3",
                         "agents.max_depth=1"):
                assert flag in call["argv"]
            assert "features.multi_agent=false" not in call["argv"]

        # Positive-N research must not leak native delegation into synthesis.
        claude_log = root / "subagents-synthesis-claude.jsonl"
        codex_log = root / "subagents-synthesis-codex.jsonl"
        synth_progress, _, _ = run_case(
            root, fake_bin, "subagents-synthesis", "synthesis_success", synthesize=True,
            extra_args=["--subagents", "3"],
            extra_env={"FAKE_CLAUDE_CALL_LOG": str(claude_log),
                       "FAKE_CODEX_CALL_LOG": str(codex_log)},
        )
        assert "Claude synthesis completed" in synth_progress
        calls = [json.loads(line) for line in claude_log.read_text().splitlines()]
        research = [call for call in calls if not call["synthesis"]]
        synth = [call for call in calls if call["synthesis"]]
        assert research and len(synth) == 1
        assert all("--disallowedTools" not in call["argv"] for call in research)
        assert synth[0]["background_disabled"] == "1"
        assert synth[0]["argv"][synth[0]["argv"].index("--disallowedTools") + 1] == "Agent,Task"
        assert not synth[0]["subagent_rule"]

        # Fake CLIs, a temporary directory, and a timeout: a regression in this
        # argument check must fail here, never start a live debate.
        offline_env = dict(os.environ, PATH=str(fake_bin) + os.pathsep + os.environ.get("PATH", ""))
        rejected = subprocess.run([str(RUNNER), "--subagents", "-1", "--no-save", "q"],
                                  capture_output=True, text=True, env=offline_env,
                                  cwd=root, timeout=30)
        assert rejected.returncode == 2 and "nonnegative" in rejected.stderr
        rejected = subprocess.run([str(RUNNER), "--codex-timeout", "0", "--no-save", "q"],
                                  capture_output=True, text=True, env=offline_env,
                                  cwd=root, timeout=30)
        assert rejected.returncode == 2 and "positive" in rejected.stderr
        mixed = "\n".join(json.dumps(event) for event in (
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "parent"}]}},
            {"type": "assistant", "parent_tool_use_id": "offline-agent",
             "message": {"content": [{"type": "text", "text": "sub-agent"}]}},
            {"type": "result", "subtype": "success", "is_error": False, "result": ""},
        ))
        assert symbols["claude_answer"](mixed)[1] == "parent"

        invalid_progress, _, invalid_transcript = run_case(
            root,
            fake_bin,
            "invalid-codex-verdict",
            "success",
            expected_code=1,
            extra_env={"FAKE_CODEX_MODE": "malformed"},
        )
        assert "Codex invalid report 1/2" in invalid_progress
        assert "Codex invalid report 2/2" in invalid_progress
        assert "ABORTED" in invalid_transcript

        parity, _, parity_transcript = run_case(
            root, fake_bin, "codex-checkpoint-required", "success", expected_code=1,
            extra_env={"FAKE_CODEX_MODE": "missing_checkpoint"},
        )
        assert "Codex invalid report 2/2" in parity
        assert "CONSENSUS REACHED" not in parity_transcript

        _, _, reused = run_case(root, fake_bin, "no-clobber", "success")
        _, _, untouched = run_case(root, fake_bin, "no-clobber", "success", expected_code=2)
        assert reused == untouched
        run_case(root, fake_bin, "no-clobber", "success", extra_args=["--overwrite"])

        recovery_log = root / "research-recovery-calls.jsonl"
        recovery, _, _ = run_case(
            root,
            fake_bin,
            "recovery",
            "timeout_recover",
            extra_env={"FAKE_CLAUDE_CALL_LOG": str(recovery_log)},
        )
        assert "silent 5/5" in recovery
        assert "five consecutive silent intervals" in recovery
        assert "recovery: yes" in recovery
        recovery_calls = [
            json.loads(line) for line in recovery_log.read_text().splitlines()
        ]
        initial_call, recovered_call = recovery_calls[0], recovery_calls[1]
        initial_args, recovered_args = initial_call["argv"], recovered_call["argv"]
        research_session = initial_args[initial_args.index("--session-id") + 1]
        assert recovered_args[recovered_args.index("--resume") + 1] == research_session
        assert initial_call["thinking_tokens"] == "42000"
        assert initial_call["thinking_disabled"] is False
        assert recovered_call["thinking_tokens"] is None
        assert recovered_call["thinking_disabled"] is True

        activity, rows, _ = run_case(root, fake_bin, "activity", "activity")
        assert "stream activity observed" in activity
        assert "five consecutive silent intervals" not in activity
        assert "silent 5/5" not in activity and "invalid report" not in activity
        assert len(rows) > 2

        codex_activity, _, _ = run_case(
            root, fake_bin, "codex-activity-log", "success",
            extra_env={"FAKE_CODEX_MODE": "activity"},
        )
        block = codex_activity.split("Codex stream activity observed", 1)[1].split("## ", 1)[0]
        assert ".codex-stream.jsonl" in block and ".claude-stream.jsonl" not in block

        hard_cap, _, _ = run_case(
            root,
            fake_bin,
            "activity-deadline",
            "activity_deadline",
            extra_args=["--claude-turn-timeout", "2"],
        )
        assert "hard deadline exceeded after 2s" in hard_cap
        assert "recovery: yes" in hard_cap

        runner_symbols = runpy.run_path(str(RUNNER))
        verdict_of = runner_symbols["verdict_of"]
        assert verdict_of("x\nVERDICT: AGREE\n") == "AGREE"
        assert verdict_of("x\nVERDICT: DISAGREE\n") == "DISAGREE"
        assert verdict_of("VERDICT: NOT AGREE") is None
        assert verdict_of("VERDICT: DISAGREEMENT") is None
        assert verdict_of("VERDICT: AGREE\ntrailing material") is None

        call_log = root / "synthesis-calls.jsonl"
        synth_progress, _, synth_transcript = run_case(
            root,
            fake_bin,
            "synthesis-success",
            "synthesis_success",
            synthesize=True,
            extra_env={"FAKE_CLAUDE_CALL_LOG": str(call_log)},
        )
        assert "Claude synthesis completed" in synth_progress
        assert "Mock synthesis success." in synth_transcript
        synth_call = next(json.loads(line) for line in call_log.read_text().splitlines()
                          if json.loads(line)["synthesis"])
        assert synth_call["checkpoint_template"] and synth_call["creates_files"]

        call_log.write_text("", encoding="utf-8")
        recovered_progress, _, recovered_transcript = run_case(
            root,
            fake_bin,
            "synthesis-recovered",
            "synthesis_recover",
            extra_args=["--claude-turn-timeout", "2"],
            synthesize=True,
            extra_env={"FAKE_CLAUDE_CALL_LOG": str(call_log)},
        )
        assert "Claude synthesis recovered" in recovered_progress
        assert "Mock synthesis recovered." in recovered_transcript
        calls = [json.loads(line) for line in call_log.read_text().splitlines()]
        synth_calls = [call for call in calls if call["synthesis"]]
        assert len(synth_calls) == 2
        first_args, recovered_args = synth_calls[0]["argv"], synth_calls[1]["argv"]
        session_id = first_args[first_args.index("--session-id") + 1]
        assert recovered_args[recovered_args.index("--resume") + 1] == session_id
        # Synthesis recovery resends neither the debate nor permission to write files.
        assert synth_calls[1]["checkpoint_template"] and not synth_calls[1]["creates_files"]
        assert synth_calls[1]["prompt_length"] < synth_calls[0]["prompt_length"]

        rejected_log = root / "rejected-synth-calls.jsonl"
        failed_progress, _, failed_transcript = run_case(
            root,
            fake_bin,
            "synthesis-fallback",
            "synthesis_fail",
            synthesize=True,
            extra_env={"FAKE_CLAUDE_CALL_LOG": str(rejected_log)},
        )
        assert "synthesis recovery skipped" in failed_progress
        assert "established no resumable synthesis session" in failed_progress
        assert sum(json.loads(row)["synthesis"] for row in rejected_log.read_text().splitlines()) == 1
        agreed_body = failed_transcript.split("## Agreeing turns (synthesis failed)", 1)[1].split("## Claude", 1)[0]
        assert "Claude (agreed):" in agreed_body and "Mock Claude report." in agreed_body
        assert "Codex (agreed):" in agreed_body and "Mock Codex report." in agreed_body
        _, _, plain_transcript = run_case(root, fake_bin, "no-synthesize-both-turns", "success")
        agreed_body = plain_transcript.split("## Agreeing turns (synthesis disabled)", 1)[1].split("## Claude", 1)[0]
        assert "Mock Claude report." in agreed_body and "Mock Codex report." in agreed_body

        dissent_progress, _, dissent_transcript = run_case(
            root, fake_bin, "synthesis-dissent", "synthesis_dissent", synthesize=True,
        )
        assert "synthesis recovery failed" in dissent_progress
        agreed_body = dissent_transcript.split("## Agreeing turns (synthesis failed)", 1)[1].split("## Claude", 1)[0]
        assert "Mock Codex report." in agreed_body and "I reject" not in agreed_body

        control_progress, _, control_transcript = run_case(
            root, fake_bin, "synthesis-control-only", "synthesis_control_only", synthesize=True,
        )
        assert "synthesis recovery failed" in control_progress
        agreed_body = control_transcript.split("## Agreeing turns (synthesis failed)", 1)[1].split("## Claude", 1)[0]
        assert "Mock Codex report." in agreed_body and "VERDICT: DISAGREE" not in agreed_body

        compression, _, compressed = run_case(root, fake_bin, "compressed-report", "oversize")
        assert "byte delivery limit" in compression
        assert "recovery: yes" in compression and "CONSENSUS REACHED" in compressed

        codex_compression, _, codex_compressed = run_case(
            root, fake_bin, "codex-compressed-report", "success",
            extra_env={"FAKE_CODEX_MODE": "oversize_once"},
        )
        assert "byte delivery limit" in codex_compression
        assert "recovery: yes" in codex_compression and "CONSENSUS REACHED" in codex_compressed

        stalled_progress, _, stalled_transcript = run_case(
            root,
            fake_bin,
            "stalled",
            "stalled",
            max_rounds=2,
        )
        assert "Debate stalled" in stalled_progress
        assert "NO CONSENSUS — STALLED" in stalled_transcript
        assert stalled_transcript.count("## Claude") == 1
        assert stalled_transcript.count("## Codex") == 1
        check_progress_clarification(root, fake_bin)

        _, _, progressing = run_case(
            root, fake_bin, "peer-progress-resets-stall", "stalled", max_rounds=2,
            extra_env={"FAKE_CODEX_MODE": "progress"},
        )
        assert "STALLED" not in progressing
        assert progressing.count("## Claude") == 2 and progressing.count("## Codex") == 2

        budget_log = root / "per-turn-thinking-calls.jsonl"
        codex_budget_log = root / "codex-continuation-calls.jsonl"
        run_case(
            root,
            fake_bin,
            "per-turn-thinking-budget",
            "disagree",
            max_rounds=7,
            extra_env={"FAKE_CLAUDE_CALL_LOG": str(budget_log),
                       "FAKE_CODEX_CALL_LOG": str(codex_budget_log)},
        )
        budget_calls = [
            json.loads(line) for line in budget_log.read_text().splitlines()
        ]
        fresh_allocations = [
            int(call["thinking_tokens"])
            for call in budget_calls
            if call["thinking_tokens"] is not None
        ]
        # 42,000 tokens per turn: never exhausted on turn 7+.
        assert fresh_allocations == [42000] * 7, fresh_allocations
        initial = budget_calls[0]["argv"]
        stable_id = initial[initial.index("--session-id") + 1]
        for call in budget_calls[1:]:
            assert call["argv"][call["argv"].index("--resume") + 1] == stable_id
        codex_calls = [json.loads(line)["argv"] for line in codex_budget_log.read_text().splitlines()]
        assert "resume" not in codex_calls[0]
        assert all("resume" in argv and "00000000-0000-4000-8000-000000000001" in argv
                   for argv in codex_calls[1:])

        # Explicit --claude-tranche-think still caps per-turn thinking.
        capped_think_log = root / "capped-thinking-calls.jsonl"
        run_case(
            root, fake_bin, "capped-per-turn-thinking", "disagree", max_rounds=2,
            extra_args=["--claude-tranche-think", "7000"],
            extra_env={"FAKE_CLAUDE_CALL_LOG": str(capped_think_log)},
        )
        capped_allocations = [
            int(json.loads(line)["thinking_tokens"])
            for line in capped_think_log.read_text().splitlines()
        ]
        assert capped_allocations == [7000, 7000], capped_allocations

        large_context = root / "large-context.txt"
        large_context.write_text("x" * 1_200_000, encoding="utf-8")
        claude_log = root / "large-context-claude.jsonl"
        codex_log = root / "large-context-codex.jsonl"
        run_case(
            root,
            fake_bin,
            "large-stdin-prompt",
            "disagree",
            max_rounds=3,
            extra_args=["--context", str(large_context)],
            extra_env={"FAKE_CLAUDE_CALL_LOG": str(claude_log),
                       "FAKE_CODEX_CALL_LOG": str(codex_log)},
        )
        # Only a session's first call carries the documents and whole debate;
        # resumed calls send what is new, so prompts do not grow each round.
        for log in (claude_log, codex_log):
            sizes = [json.loads(line)["prompt_length"] for line in log.read_text().splitlines()]
            assert len(sizes) == 3 and sizes[0] > 1_200_000, sizes
            assert all(size < 20_000 for size in sizes[1:]), sizes
            assert abs(sizes[2] - sizes[1]) < 500, sizes

        # A mistyped or undecodable --context file is rejected before any
        # artifact is reserved or cleared.
        previous = root / "context-guard.md"
        previous_progress = root / "context-guard.progress.md"
        previous.write_text("earlier transcript\n", encoding="utf-8")
        previous_progress.write_text("earlier progress\n", encoding="utf-8")
        binary_context = root / "binary-context.bin"
        binary_context.write_bytes(b"\xff\xfe\x00not utf-8")
        for bad_context in (root / "missing-context.txt", binary_context):
            guarded = subprocess.run(
                [str(RUNNER), "--overwrite", "--save", str(previous),
                 "--progress", str(previous_progress), "--context", str(bad_context), "q"],
                capture_output=True, text=True, env=offline_env, cwd=root, timeout=30)
            assert guarded.returncode == 2 and "--context" in guarded.stderr, guarded.stderr
            assert "Traceback" not in guarded.stderr
            assert previous.read_text(encoding="utf-8") == "earlier transcript\n"
            assert previous_progress.read_text(encoding="utf-8") == "earlier progress\n"
            assert not Path(str(previous_progress) + ".protocol.json").exists()
        fresh = root / "context-guard-fresh.md"
        guarded = subprocess.run(
            [str(RUNNER), "--save", str(fresh), "--context", str(root / "missing-context.txt"), "q"],
            capture_output=True, text=True, env=offline_env, cwd=root, timeout=30)
        assert guarded.returncode == 2 and not fresh.exists()
        assert not Path(str(fresh) + ".progress.md").exists()

        # Unicode line separators inside a report are not event boundaries.
        separator_progress, _, separator_transcript = run_case(
            root, fake_bin, "line-separators", "line_separators",
            extra_env={"FAKE_CODEX_MODE": "line_separators"},
        )
        assert "invalid report" not in separator_progress
        assert "CONSENSUS REACHED" in separator_transcript
        assert "first\u2028second\u2029third\x85fourth" in separator_transcript
        assert "a\u2028b\u2029c\x85d" in separator_transcript

        # Blank lines before the checkpoint and CRLF endings are tolerated.
        blank_progress, _, blank_transcript = run_case(root, fake_bin, "leading-blank", "leading_blank")
        assert "invalid report" not in blank_progress and "CONSENSUS REACHED" in blank_transcript

        # A retried Codex stream error does not fail a turn that then completes.
        retried_progress, _, retried_transcript = run_case(
            root, fake_bin, "codex-retried-error", "success",
            extra_env={"FAKE_CODEX_MODE": "retried_error"},
        )
        assert "invalid report" not in retried_progress and "CONSENSUS REACHED" in retried_transcript

        # A turn cut off at the live-call cap keeps its whole bounded recovery,
        # even when a semantic deadline inherited from that call falls inside it.
        capped_progress, _, capped_transcript = run_case(
            root, fake_bin, "cap-keeps-recovery", "cap_then_recover",
            extra_args=["--checkpoint-deadline", "2", "--claude-turn-timeout", "4",
                        "--claude-recovery-timeout", "6"],
        )
        assert "Claude semantic checkpoint deadline missed" in capped_progress
        assert "hard deadline exceeded after 4s" in capped_progress
        assert "consecutive_misses: 2/2" not in capped_progress, capped_progress
        assert "CONSENSUS REACHED" in capped_transcript
        assert "recovered after the cap" in capped_transcript

        # The CLI's own stderr explains a failed exit in the progress log, and
        # an immediate turn-1 CLI failure with no session skips wasted recovery.
        rejected_log = root / "cli-rejects-calls.jsonl"
        rejected_progress, _, _ = run_case(
            root, fake_bin, "cli-rejects", "cli_rejects", expected_code=1,
            extra_env={"FAKE_CLAUDE_CALL_LOG": str(rejected_log)},
        )
        assert "claude exited with status 1: error: model mock-model is not available" \
            in rejected_progress, rejected_progress
        assert len(rejected_log.read_text().splitlines()) == 1
        assert "Claude invalid report 2/2" not in rejected_progress

        # Raising the common live-call cap raises Codex's and Gemini's caps too.
        run_case(root, fake_bin, "common-cap", "success",
                 extra_args=["--claude-turn-timeout", "7200"])
        caps = json.loads((root / "common-cap.progress.md.protocol.json").read_text())
        assert caps["claude_turn_timeout_seconds"] == caps["codex_turn_timeout_seconds"] == caps["gemini_turn_timeout_seconds"] == 7200
        run_case(root, fake_bin, "codex-cap", "success",
                 extra_args=["--claude-turn-timeout", "7200", "--codex-timeout", "100", "--gemini-timeout", "200"])
        caps = json.loads((root / "codex-cap.progress.md.protocol.json").read_text())
        assert caps["codex_turn_timeout_seconds"] == 100
        assert caps["gemini_turn_timeout_seconds"] == 200

        # Explicitly disabling Claude thinking (--think 0) is logged, not silent.
        exhausted_progress, _, _ = run_case(
            root, fake_bin, "thinking-disabled", "disagree", max_rounds=2,
            extra_args=["--think", "0"],
        )
        assert exhausted_progress.count("Claude thinking disabled for this call") == 2

        # --- Three-model & Gemini (agy) acceptance tests ---
        agy_log = root / "three-model-agy.jsonl"
        three_progress, _, three_transcript = run_case(
            root, fake_bin, "three-model-consensus", "success",
            extra_args=["--participants", "claude,codex,gemini"],
            extra_env={"FAKE_AGY_CALL_LOG": str(agy_log)},
        )
        assert "CONSENSUS REACHED" in three_transcript
        assert three_transcript.count("## Claude") == 1
        assert three_transcript.count("## Codex") == 1
        assert three_transcript.count("## Gemini") == 1
        agreed_body = three_transcript.split("## Agreeing turns (synthesis disabled)", 1)[1].split("## Claude", 1)[0]
        assert "Claude (agreed):" in agreed_body and "Codex (agreed):" in agreed_body and "Gemini (agreed):" in agreed_body
        three_manifest = json.loads((root / "three-model-consensus.progress.md.protocol.json").read_text())
        assert three_manifest["participants"] == ["Claude", "Codex", "Gemini"]
        assert three_manifest["consensus_required_consecutive_agreements"] == 3
        assert three_manifest["stall_adjacent_no_progress_reports"] == 3
        assert three_manifest["model_selection"]["models"]["gemini"]["model"] == "gemini-4-neon-xhigh"
        agy_first_args = json.loads(agy_log.read_text().splitlines()[0])["argv"]
        assert agy_first_args[agy_first_args.index("--model") + 1] == "gemini-4-neon-xhigh"
        assert "--effort" not in agy_first_args
        assert "--disable-slash-commands" in agy_first_args

        # Explicit CONSENSUS_GEMINI_EFFORT passes --effort to agy.
        agy_eff_log = root / "gemini-effort-agy.jsonl"
        run_case(
            root, fake_bin, "gemini-explicit-effort", "success",
            extra_args=["--participants", "claude,gemini"],
            extra_env={"FAKE_AGY_CALL_LOG": str(agy_eff_log),
                       "CONSENSUS_GEMINI_MODEL": "gemini-4-neon-high",
                       "CONSENSUS_GEMINI_EFFORT": "xhigh"},
        )
        eff_args = json.loads(agy_eff_log.read_text().splitlines()[0])["argv"]
        assert eff_args[eff_args.index("--model") + 1] == "gemini-4-neon-high"
        assert eff_args[eff_args.index("--effort") + 1] == "xhigh"

        # 3-model consensus is unanimous: 2 AGREE + 1 DISAGREE does not stop early.
        agy_count = root / "disagree-once.count"
        _, _, unanimous_transcript = run_case(
            root, fake_bin, "three-model-unanimous", "success", max_rounds=2,
            extra_args=["--participants", "claude,codex,gemini"],
            extra_env={"FAKE_AGY_MODE": "disagree_once", "FAKE_AGY_COUNT_FILE": str(agy_count)},
        )
        assert "CONSENSUS REACHED" in unanimous_transcript
        assert unanimous_transcript.count("## Gemini") == 2

        # 3-model stall requires 3 adjacent DISAGREE/NONE reports.
        stalled3_progress, _, stalled3_transcript = run_case(
            root, fake_bin, "three-model-stalled", "stalled", max_rounds=2,
            extra_args=["--participants", "claude,codex,gemini"],
            extra_env={"FAKE_AGY_MODE": "stalled"},
        )
        assert "Three adjacent completed participant reports made no progress." in stalled3_progress
        assert "NO CONSENSUS — STALLED" in stalled3_transcript
        assert stalled3_transcript.count("## Claude") == 1
        assert stalled3_transcript.count("## Codex") == 1
        assert stalled3_transcript.count("## Gemini") == 1

        # 2-model subset without Claude uses first participant (Codex) for synthesis.
        cg_progress, _, cg_transcript = run_case(
            root, fake_bin, "codex-gemini-synth", "success", synthesize=True,
            extra_args=["--participants", "codex,gemini"],
        )
        assert "Codex synthesis completed" in cg_progress
        assert "Mock Codex synthesis." in cg_transcript
        assert not (root / "codex-gemini-synth.progress.md.claude-stream.jsonl").exists()

        # --synthesizer gemini runs Gemini synthesis + same-session recovery.
        gsynth_log = root / "gemini-synth-recovery.jsonl"
        gsynth_progress, _, gsynth_transcript = run_case(
            root, fake_bin, "gemini-synth-recover", "success", synthesize=True,
            extra_args=["--participants", "codex,gemini", "--synthesizer", "gemini",
                        "--claude-turn-timeout", "2", "--claude-recovery-timeout", "6"],
            extra_env={"FAKE_AGY_MODE": "synthesis_recover", "FAKE_AGY_CALL_LOG": str(gsynth_log)},
        )
        assert "Gemini synthesis recovered" in gsynth_progress
        assert "Mock Gemini synthesis recovered." in gsynth_transcript
        gsynth_calls = [json.loads(line) for line in gsynth_log.read_text().splitlines() if json.loads(line)["synthesis"]]
        assert len(gsynth_calls) == 2 and "--conversation" in gsynth_calls[1]["argv"]
        assert not gsynth_calls[1]["creates_files"]

        # Gemini transport parity: compression recovery, subagent filtering,
        # Unicode line separators, flat resumed context, and terminal error rejection.
        gcomp_progress, _, gcomp_transcript = run_case(
            root, fake_bin, "gemini-oversize", "success",
            extra_args=["--participants", "claude,gemini"],
            extra_env={"FAKE_AGY_MODE": "oversize_once"},
        )
        assert "byte delivery limit" in gcomp_progress and "CONSENSUS REACHED" in gcomp_transcript

        # A malformed response can consume the ordinary recovery before
        # the first oversized report. All phases share the same logic.
        delivery_log = root / "delivery-guard.jsonl"
        delivery, _, delivered = run_case(
            root, fake_bin, "guard-on-recovery", "success", synthesize=True,
            extra_args=["--participants", "claude,gemini", "--danger-pass",
                        "--synthesizer", "gemini", "--cold-reader-provider", "gemini",
                        "--claude-recovery-timeout", "5", "--subagents", "2"],
            extra_env={"FAKE_AGY_MODE": "bad_then_large",
                       "FAKE_AGY_CALL_LOG": str(delivery_log)},
        )
        deliveries = [json.loads(line) for line in delivery_log.read_text().splitlines()]
        assert len(deliveries) == 12, deliveries  # pin, debate, synthesis, cold read
        # Pin, synthesis, and cold reader must each start a DISTINCT fresh agy
        # session (no --conversation), while debate resumes the pin session and
        # every retry/compression resumes its own phase's conversation_id.
        pin_cid = deliveries[0]["conversation_id"]
        synth_cid = deliveries[6]["conversation_id"]
        cold_cid = deliveries[9]["conversation_id"]
        assert not deliveries[0]["resumed"]
        assert deliveries[3]["resumed"] and deliveries[3]["conversation_id"] == pin_cid
        assert not deliveries[6]["resumed"] and synth_cid != pin_cid
        assert not deliveries[9]["resumed"] and cold_cid not in {pin_cid, synth_cid}
        expected_cids = [pin_cid, pin_cid, synth_cid, cold_cid]
        for phase_idx, index in enumerate(range(0, 12, 3)):
            live, retry, compact = deliveries[index:index + 3]
            phase_cid = expected_cids[phase_idx]
            assert not live["recovery"] and retry["missing_controls"]
            assert retry["recovery"] and not retry["compression"]
            assert compact["recovery"] and compact["compression"] and compact["delivery_reason"]
            assert not compact["subagent_rule"] and not compact["creates_files"]
            assert not compact["sees_peer_text"] and not compact["sees_candidate"]
            for item in (retry, compact):
                argv = item["argv"]
                assert item["resumed"] and argv[argv.index("--conversation") + 1] == phase_cid
        assert delivery.count("compression requested") == 4
        assert delivery.count("40872 bytes") == 4
        assert "CONSENSUS REACHED" in delivered and "OVERSIZE-PAYLOAD" not in delivered
        assert "Gemini synthesis recovered" in delivery and "Gemini cold-reader recovered" in delivery

        gsub_progress, _, gsub_transcript = run_case(
            root, fake_bin, "gemini-subagent", "success",
            extra_args=["--participants", "claude,gemini", "--subagents", "2"],
            extra_env={"FAKE_AGY_MODE": "subagent_stream"},
        )
        assert "CONSENSUS REACHED" in gsub_transcript and "SUBAGENT-LEAK" not in gsub_progress + gsub_transcript

        gsep_progress, _, gsep_transcript = run_case(
            root, fake_bin, "gemini-separators", "success",
            extra_args=["--participants", "claude,gemini"],
            extra_env={"FAKE_AGY_MODE": "line_separators"},
        )
        assert "invalid report" not in gsep_progress and "x\u2028y\u2029z\x85w" in gsep_transcript

        gerr_progress, _, gerr_transcript = run_case(
            root, fake_bin, "gemini-terminal-error", "success", expected_code=1,
            extra_args=["--participants", "claude,gemini"],
            extra_env={"FAKE_AGY_MODE": "terminal_error"},
        )
        assert "simulated gemini failure" in gerr_progress and "CONSENSUS REACHED" not in gerr_transcript

        # Within-limit Gemini prompts preserve flat resumed context, place
        # question/task/verdict cues before fenced untrusted context, and avoid
        # hitting the observed 192,000-byte agy transport truncation ceiling.
        gemini_context = root / "gemini-context.txt"
        gemini_context.write_text("x" * 100_000, encoding="utf-8")
        agy_ctx_log = root / "gemini-context.jsonl"
        run_case(
            root, fake_bin, "gemini-flat-context", "disagree", max_rounds=3,
            extra_args=["--participants", "claude,gemini", "--context", str(gemini_context)],
            extra_env={"FAKE_AGY_MODE": "disagree", "FAKE_AGY_CALL_LOG": str(agy_ctx_log),
                       "FAKE_AGY_TRUNCATE_BYTES": "192000"},
        )
        g_records = [json.loads(line) for line in agy_ctx_log.read_text().splitlines()]
        assert len(g_records) == 3 and g_records[0]["prompt_bytes"] > 100_000
        assert g_records[0]["truncated"] is False
        assert g_records[0]["sees_question"] and g_records[0]["sees_task"]
        assert g_records[0]["sees_verdict_cue"] and g_records[0]["sees_untrusted_fence"]
        assert all(r["prompt_bytes"] < 20_000 for r in g_records[1:])
        assert all(r["resumed"] and r["conversation_id"] == g_records[0]["conversation_id"] for r in g_records[1:])

        # Verify both trailing peer messages reach the CLI within the safe
        # Gemini prompt limit without truncation.
        long_log = root / "long-peer-input.jsonl"
        run_case(
            root, fake_bin, "gemini-large-peer-input", "success",
            extra_args=["--participants", "claude,codex,gemini",
                        "--context", str(gemini_context)],
            extra_env={"FAKE_AGY_CALL_LOG": str(long_log),
                       "FAKE_AGY_TRUNCATE_BYTES": "192000"},
        )
        sent = json.loads(long_log.read_text())
        assert sent["prompt_bytes"] > 100_000 and sent["truncated"] is False
        assert sent["sees_claude_turn"] and sent["sees_codex_turn"]

        # --list-providers detects authenticated subscriptions offline.
        listed = json.loads(subprocess.run(
            [str(RUNNER), "--list-providers"], env=offline_env,
            capture_output=True, text=True, check=True, timeout=15,
        ).stdout)
        assert listed["available_participants"] == ["Claude", "Codex", "Gemini"]
        unauth_env = dict(offline_env, FAKE_AGY_AUTH="unauthenticated")
        listed_unauth = json.loads(subprocess.run(
            [str(RUNNER), "--list-providers"], env=unauth_env,
            capture_output=True, text=True, check=True, timeout=15,
        ).stdout)
        assert listed_unauth["available_participants"] == ["Claude", "Codex"]
        assert listed_unauth["providers"]["gemini"]["available"] is False

        # Invalid multi-participant CLI combinations fail with exit 2.
        for bad_args in (
            ["--resolve-models", "--list-providers"],
            ["--progress", "", "q"],
            ["--participants", "claude", "--no-save", "q"],
            ["--participants", "claude,codex,gemini,claude", "--no-save", "q"],
            ["--participants", "codex,gemini", "--first", "claude", "--no-save", "q"],
            ["--participants", "codex,gemini", "--synthesizer", "claude", "--no-save", "q"],
            ["--gemini-timeout", "0", "--no-save", "q"],
            ["--gemini-prompt-max-bytes", "0", "--no-save", "q"],
            ["--pick", "--no-prompt", "--no-save", "q"],
            ["--pick", "--participants", "claude,codex", "--no-save", "q"],
        ):
            bad_proc = subprocess.run(
                [str(RUNNER), *bad_args], capture_output=True, text=True,
                env=offline_env, cwd=root, timeout=15,
            )
            assert bad_proc.returncode == 2, (bad_args, bad_proc.returncode, bad_proc.stderr)

        # Stream silence during synthesis recovery is logged like every other phase.
        slow_progress, _, slow_transcript = run_case(
            root, fake_bin, "synthesis-slow-recovery", "synthesis_slow_recover",
            synthesize=True,
            extra_args=["--claude-turn-timeout", "2", "--claude-recovery-timeout", "6"],
        )
        assert "Mock synthesis recovered slowly." in slow_transcript
        assert "stream activity interval silent" in slow_progress.split(
            "Claude synthesis requires recovery", 1)[1]

        # Terminating the runner must reap the active model process group and
        # leave an INTERRUPTED transcript, even while the model is streaming.
        save = root / "interrupted.md"
        progress = root / "interrupted.progress.md"
        pid_file = root / "interrupted-model.pid"
        child_pid_file = root / "interrupted-child.pid"
        env = dict(os.environ)
        env["PATH"] = str(fake_bin) + os.pathsep + env.get("PATH", "")
        env["FAKE_CLAUDE_MODE"] = "interrupt"
        env["FAKE_CLAUDE_PID_FILE"] = str(pid_file)
        env["FAKE_CHILD_PID_FILE"] = str(child_pid_file)
        command = [
            str(RUNNER), "--quiet", "--max-rounds", "1", "--no-synthesize",
            "--claude-report-deadline", "1", "--claude-turn-timeout", "30",
            "--save", str(save), "--progress", str(progress),
            "interruption cleanup",
        ]
        running = subprocess.Popen(
            command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(100):
            if ((pid_file.exists() and child_pid_file.exists())
                    or running.poll() is not None):
                break
            time.sleep(0.05)
        assert pid_file.exists(), "fake Claude process never started"
        assert child_pid_file.exists(), "fake Claude child never started"
        model_pid = int(pid_file.read_text(encoding="utf-8"))
        child_pid = int(child_pid_file.read_text(encoding="utf-8"))
        running.terminate()
        stdout, stderr = running.communicate(timeout=10)
        assert running.returncode == 130, (stdout, stderr)
        assert "INTERRUPTED" in save.read_text(encoding="utf-8")
        assert_process_gone(model_pid)
        assert_process_gone(child_pid)

        # Regression for the original race: the group leader exits normally
        # before cleanup while its descendant remains alive.
        child_pid_file = root / "claude-leader-exits-child.pid"
        run_case(
            root,
            fake_bin,
            "claude-leader-exits",
            "leader_exits",
            extra_env={"FAKE_CHILD_PID_FILE": str(child_pid_file)},
        )
        assert child_pid_file.exists()
        assert_process_gone(int(child_pid_file.read_text(encoding="utf-8")))

        child_pid_file = root / "codex-leader-exits-child.pid"
        run_case(
            root,
            fake_bin,
            "codex-leader-exits",
            "success",
            expected_code=1,
            extra_env={
                "FAKE_CODEX_MODE": "leader_exits",
                "FAKE_CHILD_PID_FILE": str(child_pid_file),
            },
        )
        assert child_pid_file.exists()
        assert_process_gone(int(child_pid_file.read_text(encoding="utf-8")))

        # The same process-group guarantee applies when Codex is active.
        save = root / "interrupted-codex.md"
        progress = root / "interrupted-codex.progress.md"
        pid_file = root / "interrupted-codex-model.pid"
        child_pid_file = root / "interrupted-codex-child.pid"
        env = dict(os.environ)
        env["PATH"] = str(fake_bin) + os.pathsep + env.get("PATH", "")
        env["FAKE_CLAUDE_MODE"] = "success"
        env["FAKE_CODEX_MODE"] = "interrupt"
        env["FAKE_CODEX_PID_FILE"] = str(pid_file)
        env["FAKE_CHILD_PID_FILE"] = str(child_pid_file)
        command = [
            str(RUNNER), "--first", "codex", "--quiet", "--max-rounds", "1",
            "--no-synthesize", "--save", str(save), "--progress", str(progress),
            "Codex interruption cleanup",
        ]
        running = subprocess.Popen(
            command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(100):
            if ((pid_file.exists() and child_pid_file.exists())
                    or running.poll() is not None):
                break
            time.sleep(0.05)
        assert pid_file.exists(), "fake Codex process never started"
        assert child_pid_file.exists(), "fake Codex child never started"
        model_pid = int(pid_file.read_text(encoding="utf-8"))
        child_pid = int(child_pid_file.read_text(encoding="utf-8"))
        running.terminate()
        stdout, stderr = running.communicate(timeout=10)
        assert running.returncode == 130, (stdout, stderr)
        assert "INTERRUPTED" in save.read_text(encoding="utf-8")
        assert_process_gone(model_pid)
        assert_process_gone(child_pid)

        # Regression: a supervisor stopping the job signals the whole process
        # tree, so the provider can die before the runner sees its own SIGTERM.
        # The runner must not answer that death with a recovery call, which
        # would start after the supervisor enumerated the tree and be orphaned.
        save = root / "tree-kill.md"
        progress = root / "tree-kill.progress.md"
        pid_file = root / "tree-kill-model.pid"
        ready_file = root / "tree-kill-model.ready"
        call_log = root / "tree-kill-calls.jsonl"
        env = dict(os.environ)
        env["PATH"] = str(fake_bin) + os.pathsep + env.get("PATH", "")
        env["FAKE_CLAUDE_MODE"] = "die_on_term"
        env["FAKE_CLAUDE_PID_FILE"] = str(pid_file)
        env["FAKE_CLAUDE_READY_FILE"] = str(ready_file)
        env["FAKE_CLAUDE_CALL_LOG"] = str(call_log)
        command = [
            str(RUNNER), "--quiet", "--max-rounds", "1", "--no-synthesize",
            "--claude-turn-timeout", "30", "--claude-recovery-timeout", "30",
            "--save", str(save), "--progress", str(progress), "process-tree stop",
        ]
        running = subprocess.Popen(
            command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(100):
            if ready_file.exists() or running.poll() is not None:
                break
            time.sleep(0.05)
        assert ready_file.exists(), "fake Claude never became ready"
        model_pid = int(pid_file.read_text(encoding="utf-8"))
        os.kill(model_pid, signal.SIGTERM)  # provider first, as in a tree kill
        time.sleep(0.3)  # runner's copy of the signal arrives a little later
        running.terminate()
        stdout, stderr = running.communicate(timeout=15)
        assert running.returncode == 130, (stdout, stderr)
        tree_progress = progress.read_text(encoding="utf-8")
        assert "invalid report" not in tree_progress, tree_progress
        assert "recovery: yes" not in tree_progress, tree_progress
        calls = [json.loads(line) for line in call_log.read_text().splitlines() if line]
        assert len(calls) == 1 and not calls[0]["recovery"], calls
        assert "INTERRUPTED" in save.read_text(encoding="utf-8")
        assert_process_gone(model_pid)

        # ------------------------------------------------------------------
        # Feature tests: --blind-pins, --danger-pass, and --cold-reader
        # ------------------------------------------------------------------
        # 1. Three-model --blind-pins: every participant files an independent
        #    hashed Turn-0 pin with zero peer exposure, Phase 0 never ends the
        #    debate early, and Round 1 reveals all peer pins with exact SHA-256s.
        bp_claude_log = root / "bp3-claude.jsonl"
        bp_codex_log = root / "bp3-codex.jsonl"
        bp_agy_log = root / "bp3-agy.jsonl"
        bp_prog_text, _, bp_save_text = run_case(
            root,
            fake_bin,
            "blind-pins-three",
            "synthesis_success",
            synthesize=True,
            max_rounds=2,
            extra_args=["--participants", "claude,codex,gemini", "--blind-pins"],
            extra_env={
                "FAKE_CLAUDE_CALL_LOG": str(bp_claude_log),
                "FAKE_CODEX_CALL_LOG": str(bp_codex_log),
                "FAKE_AGY_CALL_LOG": str(bp_agy_log),
            },
        )
        bp_progress = root / "blind-pins-three.progress.md"
        bp_claude_calls = [json.loads(l) for l in bp_claude_log.read_text().splitlines() if l]
        bp_codex_calls = [json.loads(l) for l in bp_codex_log.read_text().splitlines() if l]
        bp_agy_calls = [json.loads(l) for l in bp_agy_log.read_text().splitlines() if l]
        # Each participant takes Turn 0 (blind pin) + Round 1 (reveal), plus Claude synthesis.
        assert len(bp_claude_calls) == 3, bp_claude_calls
        assert len(bp_codex_calls) == 2, bp_codex_calls
        assert len(bp_agy_calls) == 2, bp_agy_calls
        # Zero peer exposure during Phase 0.
        assert bp_claude_calls[0]["blind_pin"] and not bp_claude_calls[0]["sees_peer_text"]
        assert bp_codex_calls[0]["blind_pin"] and not bp_codex_calls[0]["sees_peer_text"]
        assert bp_agy_calls[0]["blind_pin"] and not bp_agy_calls[0]["sees_peer_text"]
        # Round 1 reveals ALL other participants' pins to every participant.
        assert not bp_claude_calls[1]["blind_pin"]
        assert bp_claude_calls[1]["sees_codex_pin"] and bp_claude_calls[1]["sees_gemini_pin"]
        assert not bp_codex_calls[1]["blind_pin"]
        assert bp_codex_calls[1]["sees_claude_pin"] and bp_codex_calls[1]["sees_gemini_pin"]
        assert bp_codex_calls[1]["sees_claude_turn"]
        assert not bp_agy_calls[1]["blind_pin"]
        assert bp_agy_calls[1]["sees_claude_pin"] and bp_agy_calls[1]["sees_codex_pin"]
        assert bp_agy_calls[1]["sees_claude_turn"] and bp_agy_calls[1]["sees_codex_turn"]
        # Verify private .pins.json hashes and permissions.
        pins_file = Path(str(bp_progress) + ".pins.json")
        assert pins_file.exists()
        assert stat.S_IMODE(pins_file.stat().st_mode) == 0o600
        pins_data = json.loads(pins_file.read_text(encoding="utf-8"))
        assert pins_data["revealed"] is True
        assert [p["participant"] for p in pins_data["blind_pins"]] == ["Claude", "Codex", "Gemini"]
        import hashlib
        for entry in pins_data["blind_pins"]:
            assert entry["text"].endswith("\nVERDICT: PIN"), entry["text"]
            assert "elapsed: 1 second" not in entry["text"]
            assert entry["sha256"] == hashlib.sha256(entry["text"].encode("utf-8")).hexdigest()
            expected_body_sha = hashlib.sha256(symbols["report_body"](entry["text"]).encode("utf-8")).hexdigest()
            assert entry["body_sha256"] == expected_body_sha
            assert f"body_sha256: {expected_body_sha}" in bp_prog_text
            assert entry["sha256"] in bp_save_text
        assert "1 pin + 1 turns" in bp_save_text and "synthesis (Claude):" in bp_save_text
        bp_manifest = json.loads(Path(str(bp_progress) + ".protocol.json").read_text(encoding="utf-8"))
        assert bp_manifest["blind_pins"] is True
        assert bp_manifest["danger_pass"] is False

        # 2. --danger-pass with --context file: implies --blind-pins, hashes target
        #    bytes before and after, rejects reports missing CLEAR/FIX/BLOCKS and
        #    recovers in the same session.
        ctx_doc = root / "target_proof.txt"
        ctx_doc.write_text("SECRET-CONTEXT-DOC: Theorem 1 proof sketch.\n", encoding="utf-8")
        expected_ctx_sha = hashlib.sha256(ctx_doc.read_bytes()).hexdigest()
        dp_claude_log = root / "dp-claude.jsonl"
        dp_prog_text, _, dp_save_text = run_case(
            root,
            fake_bin,
            "danger-pass-recovery",
            "danger_missing_once",
            max_rounds=2,
            extra_args=["--danger-pass", "--context", str(ctx_doc)],
            extra_env={"FAKE_CLAUDE_CALL_LOG": str(dp_claude_log)},
        )
        dp_progress = root / "danger-pass-recovery.progress.md"
        dp_calls = [json.loads(l) for l in dp_claude_log.read_text().splitlines() if l]
        assert dp_calls[0]["blind_pin"] and dp_calls[0]["danger_pass"] and dp_calls[0]["sees_target_hash"]
        assert dp_calls[1]["recovery"], "missing CLEAR/FIX/BLOCKS must trigger same-session recovery"
        assert dp_calls[1]["format_help"], "retry should explain the specific rejection"
        assert "invalid blind pin 1/2" in dp_prog_text
        assert "Danger-pass target hashes re-verified" in dp_prog_text
        dp_manifest = json.loads(Path(str(dp_progress) + ".protocol.json").read_text(encoding="utf-8"))
        assert dp_manifest["blind_pins"] is True and dp_manifest["danger_pass"] is True
        assert dp_manifest["context_hashes"][0]["sha256"] == expected_ctx_sha
        assert dp_manifest["context_files_unchanged"] is True
        assert expected_ctx_sha in dp_save_text
        assert "Start-vs-end SHA-256 equality verified for all context files." in dp_save_text

        # Unit checks on validate_report(danger_pass=True): reject prose mentioning
        # tags ("between CLEAR and BLOCKS"), bare tag lines, and lowercase; accept
        # structured '<Part>: CLEAR|FIX|BLOCKS <finding>' and 'FIX: <finding>' lines.
        runner_ns = runpy.run_path(str(RUNNER))
        for bad_body in (
            "Looks clear to me.",
            "I cannot decide between CLEAR and BLOCKS.",
            "CLEAR",
            "Part 1: CLEAR\nUnrelated next line.",
        ):
            bad_dp = ("CHECKPOINT\nelapsed: 1s\ntentative_verdict: AGREE\n"
                      "new_results: NEW: checked\ncurrent_obstruction: none\n"
                      "next_bounded_step: done\ntoken_cost: unavailable\nEND CHECKPOINT\n"
                      + bad_body + "\nVERDICT: AGREE")
            try:
                runner_ns["validate_report"](bad_dp, danger_pass=True)
            except ValueError as err:
                assert "structured verdict line" in str(err)
            else:
                raise AssertionError(f"validate_report(danger_pass=True) accepted invalid body: {bad_body!r}")
        for good_body in (
            "Lemma 1: BLOCKS (missing finiteness).",
            "- **Part 2**: FIX — add measurability hypothesis.",
            "CLEAR: verified Theorem 1 over finite domains.",
        ):
            good_dp = ("CHECKPOINT\nelapsed: 1s\ntentative_verdict: AGREE\n"
                       "new_results: NEW: checked\ncurrent_obstruction: none\n"
                       "next_bounded_step: done\ntoken_cost: unavailable\nEND CHECKPOINT\n"
                       + good_body + "\nVERDICT: AGREE")
            runner_ns["validate_report"](good_dp, danger_pass=True)

        # Regression B3: literal SYNTH_CUE inside --context must reach synthesis
        # verbatim (never rewritten by post-format .replace()).
        cue_doc = root / "cue_doc.txt"
        cue_literal = runner_ns["SYNTH_CUE"]
        cue_doc.write_text("VERBATIM-CUE-START\n" + cue_literal + "\nVERBATIM-CUE-END\n", encoding="utf-8")
        cue_log = root / "cue-claude.jsonl"
        run_case(
            root,
            fake_bin,
            "danger-pass-synth-cue-verbatim",
            "synthesis_success",
            synthesize=True,
            extra_args=["--danger-pass", "--context", str(cue_doc)],
            extra_env={
                "FAKE_CLAUDE_CALL_LOG": str(cue_log),
                "FAKE_CLAUDE_LOG_PROMPT": "1",
            },
        )
        cue_calls = [json.loads(l) for l in cue_log.read_text().splitlines() if l]
        synth_call = cue_calls[-1]
        assert synth_call["synthesis"] is True
        assert ("VERBATIM-CUE-START\n" + cue_literal + "\nVERBATIM-CUE-END\n") in synth_call["prompt"]
        assert synth_call["prompt"].count("DANGER PASS SYNTHESIS REQUIREMENT:") == 1
        assert cue_calls[0]["sees_fence_notice"] is True

        # Regression B1: --no-synthesize + --cold-reader rejected cleanly at CLI;
        # failed synthesis skips cold reader rather than leaking peer-attributed turns.
        ns_proc = subprocess.run(
            [str(RUNNER), "--no-synthesize", "--cold-reader", "incompat check"],
            env={**os.environ, "PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", "")},
            capture_output=True, text=True, timeout=15,
        )
        assert ns_proc.returncode != 0 and "--no-synthesize" in ns_proc.stderr
        cr_sf_agy_log = root / "cr-sf-agy.jsonl"
        cr_sf_prog, _, cr_sf_save = run_case(
            root,
            fake_bin,
            "cold-reader-synthesis-failed",
            "synthesis_fail",
            synthesize=True,
            extra_args=["--participants", "claude,codex", "--cold-reader-provider", "gemini"],
            extra_env={"FAKE_AGY_CALL_LOG": str(cr_sf_agy_log)},
        )
        assert not cr_sf_agy_log.exists(), "cold reader must not launch on peer-attributed fallback turns"
        assert "Gemini cold-reader skipped" in cr_sf_prog
        assert "## Cold reader audit (Gemini, verdict: SKIPPED" in cr_sf_save

        # Regression B4: two consecutive missed semantic deadlines in cold reader
        # must latch and NOT launch a recovery call.
        cr_2m_agy_log = root / "cr-2m-agy.jsonl"
        cr_2m_prog, _, cr_2m_save = run_case(
            root,
            fake_bin,
            "cold-reader-two-misses",
            "synthesis_success",
            synthesize=True,
            extra_args=[
                "--participants", "claude,codex",
                "--cold-reader-provider", "gemini",
                "--checkpoint-deadline", "1",
                "--claude-turn-timeout", "5",
                "--claude-recovery-timeout", "5",
            ],
            extra_env={
                "FAKE_AGY_CALL_LOG": str(cr_2m_agy_log),
                "FAKE_AGY_MODE": "cold_reader_recover",
            },
        )
        cr_2m_calls = [json.loads(l) for l in cr_2m_agy_log.read_text().splitlines() if l]
        assert len(cr_2m_calls) == 1, f"expected zero recovery calls after two semantic misses: {cr_2m_calls}"
        assert "Cold reader semantic checkpoint deadline missed" in cr_2m_prog
        assert "missed two consecutive semantic checkpoint deadlines" in cr_2m_prog
        assert "## Cold reader audit (Gemini, verdict: FAILED" in cr_2m_save

        # Regression F4: duplicate basenames disambiguated and REAL context mutation,
        # unlinking, FIFO handling, and --no-save stderr warnings verified.
        dir_a = root / "sub_a"
        dir_b = root / "sub_b"
        dir_a.mkdir()
        dir_b.mkdir()
        dup_a = dir_a / "proof.txt"
        dup_b = dir_b / "proof.txt"
        dup_a.write_text("Proof A content\n", encoding="utf-8")
        dup_b.write_text("Proof B content\n", encoding="utf-8")
        dup_stderr = []
        dup_prog, _, dup_save = run_case(
            root,
            fake_bin,
            "danger-pass-dup-basenames",
            "success",
            extra_args=["--danger-pass", "--context", str(dup_a), "--context", str(dup_b)],
            extra_env={"FAKE_MUTATE_PATH": str(dup_a)},
            stderr_box=dup_stderr,
        )
        assert str(dup_a) in dup_save and str(dup_b) in dup_save
        assert "(MISMATCH)" in dup_save and "(end-of-run match)" in dup_save
        assert "status: mismatched" in dup_save and "status: mismatched" in dup_prog
        assert "WARNING: Danger-pass context file(s) changed" in dup_stderr[0]
        dup_manifest = json.loads((root / "danger-pass-dup-basenames.progress.md.protocol.json").read_text())
        assert dup_manifest["context_hash_status"] == "mismatched"
        assert dup_manifest["context_files_unchanged"] is False
        by_raw = {item["raw_path"]: item for item in dup_manifest["context_hashes_after"]}
        assert by_raw[str(dup_a)]["unchanged"] is False and by_raw[str(dup_b)]["unchanged"] is True

        # Same real mutation under --no-save still warns on stderr and records mismatch.
        dup_a.write_text("Proof A content\n", encoding="utf-8")
        nosave_prog = root / "danger-nosave.progress.md"
        nosave_proc = subprocess.run(
            [str(RUNNER), "--quiet", "--max-rounds", "1", "--no-synthesize", "--no-save",
             "--progress", str(nosave_prog), "--danger-pass",
             "--context", str(dup_a), "--context", str(dup_b), "nosave mutation"],
            env={**offline_env, "FAKE_CLAUDE_MODE": "success", "FAKE_MUTATE_PATH": str(dup_a)},
            capture_output=True, text=True, timeout=30,
        )
        assert nosave_proc.returncode == 0, nosave_proc.stderr
        assert "WARNING: Danger-pass context file(s) changed" in nosave_proc.stderr
        assert str(dup_a) in nosave_proc.stderr
        nosave_manifest = json.loads(Path(str(nosave_prog) + ".protocol.json").read_text())
        assert nosave_manifest["context_hash_status"] == "mismatched"
        assert "status: mismatched" in nosave_prog.read_text(encoding="utf-8")

        # Mid-run unlink produces UNREADABLE + mismatched + stderr warning.
        unlinked_doc = root / "unlinked-target.txt"
        unlinked_doc.write_text("Will disappear mid-run.\n", encoding="utf-8")
        unlink_stderr = []
        _, _, unlink_save = run_case(
            root, fake_bin, "danger-pass-unlinked", "success",
            extra_args=["--danger-pass", "--context", str(unlinked_doc)],
            extra_env={"FAKE_UNLINK_PATH": str(unlinked_doc)},
            stderr_box=unlink_stderr,
        )
        assert "UNREADABLE" in unlink_save and "(MISMATCH)" in unlink_save
        assert "WARNING: Danger-pass context file(s) changed" in unlink_stderr[0]
        unlink_manifest = json.loads((root / "danger-pass-unlinked.progress.md.protocol.json").read_text())
        assert unlink_manifest["context_hash_status"] == "mismatched"
        assert unlink_manifest["context_hashes_after"][0]["sha256"] is None

        # FIFO --context at startup rejected nonblocking (exit 2, zero artifacts);
        # mid-run FIFO swap caught nonblocking on recheck as UNREADABLE/mismatched.
        startup_fifo = root / "startup.fifo"
        os.mkfifo(startup_fifo)
        fifo_save = root / "fifo-rejected.md"
        fifo_proc = subprocess.run(
            [str(RUNNER), "--danger-pass", "--save", str(fifo_save),
             "--context", str(startup_fifo), "fifo startup"],
            env=offline_env, capture_output=True, text=True, timeout=10,
        )
        assert fifo_proc.returncode == 2 and "regular file" in fifo_proc.stderr
        assert not fifo_save.exists()

        swap_target = root / "swap-to-fifo.txt"
        swap_target.write_text("Regular file initially.\n", encoding="utf-8")
        swap_stderr = []
        _, _, swap_save = run_case(
            root, fake_bin, "danger-pass-fifo-swap", "success",
            extra_args=["--danger-pass", "--context", str(swap_target)],
            extra_env={"FAKE_FIFO_SWAP_PATH": str(swap_target)},
            stderr_box=swap_stderr,
        )
        assert "UNREADABLE" in swap_save and "(MISMATCH)" in swap_save
        assert "WARNING: Danger-pass context file(s) changed" in swap_stderr[0]
        swap_manifest = json.loads((root / "danger-pass-fifo-swap.progress.md.protocol.json").read_text())
        assert swap_manifest["context_hash_status"] == "mismatched"
        assert swap_manifest["context_hashes_after"][0]["sha256"] is None

        # Aborted Danger Pass run records context_hash_status == "unchecked".
        abort_prog, _, abort_save = run_case(
            root, fake_bin, "danger-pass-abort-unchecked", "success", expected_code=1,
            extra_args=["--danger-pass", "--context", str(ctx_doc)],
            extra_env={"FAKE_CODEX_MODE": "malformed"},
        )
        abort_manifest = json.loads((root / "danger-pass-abort-unchecked.progress.md.protocol.json").read_text())
        assert abort_manifest["context_hash_status"] == "unchecked"
        assert "context_hash_status: unchecked" in abort_prog
        assert "(status: unchecked)" in abort_save

        # --danger-pass WITHOUT --context must omit SHA-256 hash citation prompts.
        noc_log = root / "danger-no-context-claude.jsonl"
        run_case(
            root, fake_bin, "danger-pass-no-context", "synthesis_success", synthesize=True,
            extra_args=["--danger-pass", "--cold-reader-provider", "claude"],
            extra_env={"FAKE_CLAUDE_CALL_LOG": str(noc_log)},
        )
        noc_calls = [json.loads(l) for l in noc_log.read_text().splitlines() if l]
        assert noc_calls and all(not c["sees_hash_prompt"] and not c["sees_target_hash"] for c in noc_calls)

        # 3. --cold-reader (explicit 3rd provider Gemini on a claude,codex debate):
        #    isolated fresh session, separate private journal, receives context +
        #    candidate answer ONLY (zero debate transcript or blind pins).
        cr_agy_log = root / "cr-agy.jsonl"
        _, _, cr_save_text = run_case(
            root,
            fake_bin,
            "cold-reader-third-provider",
            "synthesis_success",
            synthesize=True,
            extra_args=[
                "--participants", "claude,codex",
                "--blind-pins",
                "--cold-reader-provider", "gemini",
                "--context", str(ctx_doc),
            ],
            extra_env={
                "FAKE_AGY_CALL_LOG": str(cr_agy_log),
                "FAKE_AGY_MODE": "cold_reader_disagree",
            },
        )
        cr_progress = root / "cold-reader-third-provider.progress.md"
        cr_calls = [json.loads(l) for l in cr_agy_log.read_text().splitlines() if l]
        assert len(cr_calls) == 1, cr_calls
        assert cr_calls[0]["cold_reader"] is True
        assert cr_calls[0]["sees_candidate"] is True
        assert cr_calls[0]["sees_context_doc"] is True
        assert cr_calls[0]["sees_debate_transcript"] is False
        assert cr_calls[0]["sees_claude_pin"] is False and cr_calls[0]["sees_codex_pin"] is False
        assert cr_calls[0]["sees_peer_text"] is False
        assert cr_calls[0]["sees_participant_journal_name"] is False
        assert cr_calls[0]["sees_neutral_journal_fence"] is True
        assert cr_calls[0]["sees_native_store_fence"] is True
        cr_journal = Path(str(cr_progress) + ".cold-reader-stream.jsonl")
        assert cr_journal.exists() and stat.S_IMODE(cr_journal.stat().st_mode) == 0o600
        cr_manifest = json.loads(Path(str(cr_progress) + ".protocol.json").read_text(encoding="utf-8"))
        assert cr_manifest["cold_reader"] == "Gemini"
        assert "withholds debate transcript" in cr_manifest["cold_reader_isolation"]
        assert "not an OS filesystem sandbox" in cr_manifest["cold_reader_isolation"]
        assert "Cold reader (Gemini): gemini-4-neon-xhigh" in cr_save_text
        assert "cold reader (Gemini):" in cr_save_text and "synthesis (Claude):" in cr_save_text
        assert "## Cold reader audit (Gemini, verdict: DISAGREE" in cr_save_text

        # 4. Astra is a role-specific default, independent of active participants.
        check_cold_reader_selection(root, fake_bin)
        cr_auto_codex_log = root / "cr-auto-codex.jsonl"
        _, _, cr_auto_save_text = run_case(
            root,
            fake_bin,
            "cold-reader-auto",
            "synthesis_success",
            synthesize=True,
            extra_args=["--participants", "claude,codex", "--cold-reader"],
            extra_env={"FAKE_CODEX_CALL_LOG": str(cr_auto_codex_log)},
        )
        cr_auto_progress = root / "cold-reader-auto.progress.md"
        cr_auto_calls = [json.loads(l) for l in cr_auto_codex_log.read_text().splitlines() if l]
        assert "gpt-6.2-sol" in cr_auto_calls[0]["argv"]
        assert 'model_reasoning_effort="xhigh"' in cr_auto_calls[0]["argv"]
        assert "gpt-6.3-astra" in cr_auto_calls[-1]["argv"]
        assert 'model_reasoning_effort="ultra"' in cr_auto_calls[-1]["argv"]
        assert cr_auto_calls[-1]["cold_reader"] is True
        assert cr_auto_calls[-1]["sees_candidate"] is True
        assert cr_auto_calls[-1]["sees_debate_transcript"] is False
        assert json.loads(Path(str(cr_auto_progress) + ".protocol.json").read_text())["cold_reader"] == "Codex"
        assert "## Cold reader audit (Codex, verdict: AGREE" in cr_auto_save_text

        cr_rec_agy_log = root / "cr-rec-agy.jsonl"
        cr_rec_prog_text, _, cr_rec_save_text = run_case(
            root,
            fake_bin,
            "cold-reader-recovery",
            "synthesis_success",
            synthesize=True,
            extra_args=[
                "--participants", "claude,codex",
                "--cold-reader-provider", "gemini",
                "--claude-turn-timeout", "2",
                "--claude-recovery-timeout", "5",
            ],
            extra_env={
                "FAKE_AGY_CALL_LOG": str(cr_rec_agy_log),
                "FAKE_AGY_MODE": "cold_reader_recover",
            },
        )
        cr_rec_calls = [json.loads(l) for l in cr_rec_agy_log.read_text().splitlines() if l]
        assert len(cr_rec_calls) == 2 and cr_rec_calls[1]["recovery"] is True, cr_rec_calls
        assert "Mock Gemini cold-reader recovered." in cr_rec_save_text
        assert "Gemini cold-reader recovered" in cr_rec_prog_text

        # 5. --cold-reader skipped cleanly when consensus is not reached.
        cr_skip_agy_log = root / "cr-skip-agy.jsonl"
        cr_skip_prog_text, _, _ = run_case(
            root,
            fake_bin,
            "cold-reader-skipped",
            "disagree",
            synthesize=True,
            max_rounds=1,
            extra_args=["--participants", "claude,codex", "--cold-reader-provider", "gemini"],
            extra_env={"FAKE_AGY_CALL_LOG": str(cr_skip_agy_log)},
        )
        assert not cr_skip_agy_log.exists()
        assert "Cold reader skipped" in cr_skip_prog_text

        # ------------------------------------------------------------------
        # Audit repair regressions: B3, B2, B1, F3, F5, F6
        # ------------------------------------------------------------------
        def write_hermetic_bin(directory, names=("claude", "codex", "agy")):
            directory.mkdir(exist_ok=True)
            sources = {"claude": FAKE_CLAUDE, "codex": FAKE_CODEX, "agy": FAKE_AGY}
            for name in names:
                body = textwrap.dedent(sources[name]).replace(
                    "#!/usr/bin/env python3", f"#!{sys.executable}", 1
                )
                write_executable(directory / name, body)

        # B3: symlink parent with '..' canonicalizes once against OS parent lookup,
        # refuses existing target without --overwrite, writes exact canonical path
        # with 0600 on --overwrite, derives all artifacts in canonical parent,
        # fences canonical paths, and rejects invalid basenames.
        b3_root = root / "b3"
        (b3_root / "a" / "b").mkdir(parents=True)
        os.symlink(b3_root / "a" / "b", b3_root / "link")
        existing_target = b3_root / "a" / "p.md"
        existing_target.write_text("preserve original\n", encoding="utf-8")
        existing_target.chmod(0o644)
        decoy_target = b3_root / "p.md"
        b3_refused = subprocess.run(
            [str(RUNNER), "--quiet", "--max-rounds", "1", "--no-synthesize",
             "--save", "link/../p.md", "b3 refuse"],
            env=offline_env, cwd=b3_root, capture_output=True, text=True, timeout=30,
        )
        assert b3_refused.returncode == 2, b3_refused.stderr
        assert existing_target.read_text(encoding="utf-8") == "preserve original\n"
        assert stat.S_IMODE(existing_target.stat().st_mode) == 0o644
        assert not decoy_target.exists()
        assert not (b3_root / "a" / "p.md.progress.md").exists()

        b3_claude_log = root / "b3-claude.jsonl"
        b3_over = subprocess.run(
            [str(RUNNER), "--quiet", "--max-rounds", "1", "--overwrite",
             "--blind-pins", "--cold-reader-provider", "gemini",
             "--save", "link/../p.md", "b3 overwrite"],
            env={**offline_env, "FAKE_CLAUDE_MODE": "synthesis_success",
                 "FAKE_CLAUDE_CALL_LOG": str(b3_claude_log),
                 "FAKE_CLAUDE_LOG_PROMPT": "1"},
            cwd=b3_root, capture_output=True, text=True, timeout=30,
        )
        assert b3_over.returncode == 0, b3_over.stderr
        assert not decoy_target.exists()
        assert "CONSENSUS REACHED" in existing_target.read_text(encoding="utf-8")
        assert stat.S_IMODE(existing_target.stat().st_mode) == 0o600
        canon_a = existing_target.parent.resolve()
        for derived in (
            "p.md", "p.md.progress.md", "p.md.progress.md.protocol.json",
            "p.md.progress.md.pins.json", "p.md.progress.md.claude-stream.jsonl",
            "p.md.progress.md.codex-stream.jsonl", "p.md.progress.md.cold-reader-stream.jsonl",
        ):
            dpath = canon_a / derived
            assert dpath.exists(), f"missing canonical derived artifact: {dpath}"
            assert stat.S_IMODE(dpath.stat().st_mode) == 0o600
        b3_pin_prompt = json.loads(b3_claude_log.read_text().splitlines()[0])["prompt"]
        assert str(canon_a / "p.md") in b3_pin_prompt
        assert str(canon_a / "p.md.progress.md.cold-reader-stream.jsonl") in b3_pin_prompt
        assert "link/../p.md" not in b3_pin_prompt

        for bad_save in ("", "a/", "link/..", "link/."):
            bad_p = subprocess.run(
                [str(RUNNER), "--save", bad_save, "b3 invalid"],
                env=offline_env, cwd=b3_root, capture_output=True, text=True, timeout=15,
            )
            assert bad_p.returncode == 2, (bad_save, bad_p.returncode, bad_p.stderr)

        # B2: oversized Gemini prompts rejected BEFORE spawn or artifact creation
        # (preflight for participant/synthesizer/cold reader) and BEFORE runtime
        # peer-turn / synthesis / cold-reader spawns without bogus recovery.
        b2_pre_log = root / "b2-preflight-agy.jsonl"
        for label, extra in (
            ("participant", ["--participants", "claude,gemini"]),
            ("synthesizer", ["--participants", "codex,gemini", "--synthesizer", "gemini"]),
            ("cold-reader", ["--participants", "claude,codex", "--cold-reader-provider", "gemini"]),
        ):
            pre_save = root / f"b2-pre-{label}.md"
            pre_proc = subprocess.run(
                [str(RUNNER), "--quiet", "--save", str(pre_save),
                 "--context", str(large_context), *extra, f"b2 {label}"],
                env={**offline_env, "FAKE_AGY_CALL_LOG": str(b2_pre_log)},
                capture_output=True, text=True, timeout=15,
            )
            assert pre_proc.returncode == 2, (label, pre_proc.returncode, pre_proc.stderr)
            assert "192000" in pre_proc.stderr and "--gemini-prompt-max-bytes" in pre_proc.stderr
            assert not pre_save.exists()
            assert not Path(str(pre_save) + ".progress.md").exists()
        assert not b2_pre_log.exists(), "preflight oversized Gemini check must spawn zero agy calls"

        # Runtime peer-turn overflow for Gemini: Claude's large turn pushes
        # Gemini's prompt over the configured ceiling -> zero agy spawns, zero recovery.
        b2_peer_agy_log = root / "b2-peer-agy.jsonl"
        b2_peer_prog, _, b2_peer_save = run_case(
            root, fake_bin, "b2-runtime-peer-overflow", "success", expected_code=1,
            extra_args=["--participants", "claude,gemini", "--gemini-prompt-max-bytes", "18000"],
            extra_env={"FAKE_PEER_BIG_BYTES": "25000", "FAKE_AGY_CALL_LOG": str(b2_peer_agy_log),
                       "FAKE_AGY_TRUNCATE_BYTES": "192000"},
        )
        assert not b2_peer_agy_log.exists(), "oversized peer prompt must reject BEFORE spawning agy"
        assert "Gemini prompt rejected before spawn" in b2_peer_prog
        assert "Gemini invalid report" not in b2_peer_prog
        assert "ABORTED" in b2_peer_save

        # Runtime Gemini synthesis overflow: research succeeds, synthesis rejected
        # before spawn -> fallback to agreed turns, cold reader SKIPPED.
        b2_synth_agy_log = root / "b2-synth-agy.jsonl"
        b2_synth_prog, _, b2_synth_save = run_case(
            root, fake_bin, "b2-runtime-synth-overflow", "success", synthesize=True,
            extra_args=["--participants", "gemini,claude", "--synthesizer", "gemini",
                        "--cold-reader-provider", "codex", "--gemini-prompt-max-bytes", "18000"],
            extra_env={"FAKE_PEER_BIG_BYTES": "25000", "FAKE_AGY_CALL_LOG": str(b2_synth_agy_log)},
        )
        b2_synth_calls = [json.loads(l) for l in b2_synth_agy_log.read_text().splitlines() if l]
        assert len(b2_synth_calls) == 1 and not b2_synth_calls[0]["synthesis"], b2_synth_calls
        assert "synthesis recovery skipped; durable agreed turns used" in b2_synth_prog
        assert "Codex cold-reader skipped" in b2_synth_prog
        assert "Claude (agreed):" in b2_synth_save and "Gemini (agreed):" in b2_synth_save
        assert "## Cold reader audit (Codex, verdict: SKIPPED" in b2_synth_save

        # Runtime Gemini cold-reader overflow: agreed synthesis retained,
        # cold-reader rejected before spawn -> zero agy calls, verdict FAILED.
        b2_cold_agy_log = root / "b2-cold-agy.jsonl"
        b2_cold_prog, _, b2_cold_save = run_case(
            root, fake_bin, "b2-runtime-cold-overflow", "synthesis_success", synthesize=True,
            extra_args=["--participants", "claude,codex", "--cold-reader-provider", "gemini",
                        "--gemini-prompt-max-bytes", "14000"],
            extra_env={"FAKE_SYNTH_BIG_BYTES": "16000", "FAKE_AGY_CALL_LOG": str(b2_cold_agy_log)},
        )
        assert not b2_cold_agy_log.exists(), "oversized cold-reader prompt must reject BEFORE spawn"
        assert "Mock synthesis success." in b2_cold_save
        assert "## Cold reader audit (Gemini, verdict: FAILED" in b2_cold_save
        assert "Run completed" in b2_cold_prog

        # B1: CLI preflight checks active + cold-reader binaries before reserving
        # artifacts; offline metadata paths work with empty PATH.
        bin_no_agy = root / "bin-no-agy"
        write_hermetic_bin(bin_no_agy, names=("claude", "codex"))
        no_agy_env = dict(os.environ, PATH=str(bin_no_agy))
        for label, extra in (
            ("participant", ["--participants", "claude,gemini"]),
            ("cold-reader", ["--participants", "claude,codex", "--cold-reader-provider", "gemini"]),
        ):
            missing_save = root / f"b1-missing-{label}.md"
            miss_proc = subprocess.run(
                [sys.executable, str(RUNNER), "--save", str(missing_save), *extra, f"b1 {label}"],
                env=no_agy_env, capture_output=True, text=True, timeout=15,
            )
            assert miss_proc.returncode == 2 and "agy" in miss_proc.stderr
            assert not missing_save.exists()
            assert not Path(str(missing_save) + ".progress.md").exists()
        empty_path_env = dict(os.environ, PATH="")
        offline_plan = subprocess.run(
            [sys.executable, str(RUNNER), "--resolve-models", "--cold-reader",
             "--participants", "claude,codex:gpt-6.3-astra:ultra,gemini", "--first", "gemini"],
            env=empty_path_env, capture_output=True, text=True, check=True, timeout=15)
        choices = json.loads(offline_plan.stdout)["cold_reader_candidates"]
        assert [c["provider"] for c in choices] == ["Codex", "Gemini", "Claude"]
        assert choices[0]["model"] == "gpt-6.3-astra" and choices[0]["effort"] == "ultra"
        bin_no_codex = root / "bin-no-codex"
        write_hermetic_bin(bin_no_codex, names=("claude", "agy"))
        progress, _, transcript = run_case(
            root, bin_no_codex, "no-codex", "synthesis_success", synthesize=True,
            extra_args=["--participants", "gemini,claude", "--synthesizer", "gemini", "--cold-reader"],
            extra_env={"PATH": str(bin_no_codex)})
        assert "Astra unavailable" in progress
        assert "Cold reader audit (Claude, verdict: AGREE" in transcript
        for meta_flag in ("--resolve-models", "--list-providers"):
            meta_proc = subprocess.run(
                [sys.executable, str(RUNNER), meta_flag], env=empty_path_env,
                capture_output=True, text=True, timeout=15,
            )
            assert meta_proc.returncode == 0, (meta_flag, meta_proc.stderr)

        # B1 post-preflight spawn failure on Gemini cold reader: agreed synthesis
        # retained, verdict FAILED, Danger Pass hash recheck matched, Run completed.
        b1_bin_1 = root / "b1-bin-gem-cold"
        write_hermetic_bin(b1_bin_1)
        b1_env_1 = {
            "PATH": str(b1_bin_1),
            "FAKE_DELETE_BIN_ON_SYNTH": str(b1_bin_1 / "agy"),
        }
        b1_prog_1, _, b1_save_1 = run_case(
            root, b1_bin_1, "b1-cold-spawn-gem", "synthesis_success", synthesize=True,
            extra_args=["--participants", "claude,codex", "--danger-pass",
                        "--context", str(ctx_doc), "--cold-reader-provider", "gemini"],
            extra_env=b1_env_1,
        )
        assert "Mock synthesis success." in b1_save_1
        assert "## Cold reader audit (Gemini, verdict: FAILED" in b1_save_1
        assert "Start-vs-end SHA-256 equality verified" in b1_save_1
        assert "Run completed" in b1_prog_1
        assert json.loads((root / "b1-cold-spawn-gem.progress.md.protocol.json").read_text())["context_hash_status"] == "matched"

        # B1 post-preflight spawn failure on Claude cold reader: Claude is NOT
        # marked started, so ZERO bogus --resume recovery calls are attempted.
        b1_bin_2 = root / "b1-bin-claude-cold"
        write_hermetic_bin(b1_bin_2)
        b1_claude_log = root / "b1-claude-cold.jsonl"
        b1_prog_2, _, b1_save_2 = run_case(
            root, b1_bin_2, "b1-cold-spawn-claude", "synthesis_success", synthesize=True,
            extra_args=["--participants", "claude,codex", "--danger-pass",
                        "--context", str(ctx_doc), "--cold-reader-provider", "claude"],
            extra_env={"PATH": str(b1_bin_2),
                       "FAKE_CLAUDE_CALL_LOG": str(b1_claude_log),
                       "FAKE_DELETE_BIN_ON_SYNTH": str(b1_bin_2 / "claude")},
        )
        b1_claude_calls = [json.loads(l) for l in b1_claude_log.read_text().splitlines() if l]
        assert not any(c["cold_reader"] for c in b1_claude_calls)
        assert "established no resumable cold-reader session" in b1_prog_2
        assert "Mock synthesis success." in b1_save_2
        assert "## Cold reader audit (Claude, verdict: FAILED" in b1_save_2
        assert "Run completed" in b1_prog_2

        # B1 post-preflight missing binary on cold-reader RECOVERY attempt.
        b1_bin_3 = root / "b1-bin-cold-rec"
        write_hermetic_bin(b1_bin_3)
        b1_prog_3, _, b1_save_3 = run_case(
            root, b1_bin_3, "b1-cold-recovery-missing-bin", "synthesis_success", synthesize=True,
            extra_args=["--participants", "claude,codex", "--danger-pass",
                        "--context", str(ctx_doc), "--cold-reader-provider", "gemini"],
            extra_env={"PATH": str(b1_bin_3),
                       "FAKE_DELETE_AGY_ON_COLD_FIRST": str(b1_bin_3 / "agy")},
        )
        assert "Mock synthesis success." in b1_save_3
        assert "## Cold reader audit (Gemini, verdict: FAILED" in b1_save_3
        assert "Start-vs-end SHA-256 equality verified" in b1_save_3
        assert "Run completed" in b1_prog_3

        # B1 post-preflight cold-reader journal OSError (directory replaces journal).
        b1_journal_agy_log = root / "b1-journal-agy.jsonl"
        b1_broken_journal = root / "b1-cold-journal-fail.progress.md.cold-reader-stream.jsonl"
        b1_prog_4, _, b1_save_4 = run_case(
            root, fake_bin, "b1-cold-journal-fail", "synthesis_success", synthesize=True,
            extra_args=["--participants", "claude,codex", "--danger-pass",
                        "--context", str(ctx_doc), "--cold-reader-provider", "gemini"],
            extra_env={"FAKE_BREAK_COLD_JOURNAL": str(b1_broken_journal),
                       "FAKE_AGY_CALL_LOG": str(b1_journal_agy_log)},
        )
        assert not b1_journal_agy_log.exists(), "journal OSError must happen before spawning agy"
        assert "Mock synthesis success." in b1_save_4
        assert "## Cold reader audit (Gemini, verdict: FAILED" in b1_save_4
        assert "Start-vs-end SHA-256 equality verified" in b1_save_4
        assert "Run completed" in b1_prog_4

        # B1 interruption during cold reader preserves agreed synthesis, records
        # context_hash_status == "unchecked", and reaps agy + child PIDs.
        cr_int_save = root / "b1-cold-interrupted.md"
        cr_int_prog = root / "b1-cold-interrupted.progress.md"
        cr_int_pid = root / "b1-cold-int.pid"
        cr_int_child = root / "b1-cold-int-child.pid"
        cr_int_proc = subprocess.Popen(
            [str(RUNNER), "--quiet", "--max-rounds", "1", "--danger-pass",
             "--context", str(ctx_doc), "--participants", "claude,codex",
             "--cold-reader-provider", "gemini",
             "--save", str(cr_int_save), "--progress", str(cr_int_prog),
             "cold reader interrupt"],
            env={**offline_env, "FAKE_CLAUDE_MODE": "synthesis_success",
                 "FAKE_AGY_MODE": "cold_reader_interrupt",
                 "FAKE_AGY_PID_FILE": str(cr_int_pid),
                 "FAKE_CHILD_PID_FILE": str(cr_int_child)},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for _ in range(120):
            if ((cr_int_pid.exists() and cr_int_child.exists())
                    or cr_int_proc.poll() is not None):
                break
            time.sleep(0.05)
        assert cr_int_pid.exists() and cr_int_child.exists(), "cold reader never entered interrupt loop"
        cr_pid_val = int(cr_int_pid.read_text(encoding="utf-8"))
        cr_child_val = int(cr_int_child.read_text(encoding="utf-8"))
        cr_int_proc.terminate()
        _, cr_int_err = cr_int_proc.communicate(timeout=10)
        assert cr_int_proc.returncode == 130, cr_int_err
        cr_int_text = cr_int_save.read_text(encoding="utf-8")
        assert "INTERRUPTED DURING COLD READER" in cr_int_text
        assert "Mock synthesis success." in cr_int_text
        assert "(status: unchecked)" in cr_int_text
        assert json.loads(Path(str(cr_int_prog) + ".protocol.json").read_text())["context_hash_status"] == "unchecked"
        assert "context_hash_status: unchecked" in cr_int_prog.read_text(encoding="utf-8")
        assert_process_gone(cr_pid_val)
        assert_process_gone(cr_child_val)

        # F3: oversized synthesis dissent classified BEFORE compression for both
        # Claude and Codex; never sends COMPRESSION ONLY or Keep VERDICT: DISAGREE.
        f3_claude_log = root / "f3-claude-synth-dissent.jsonl"
        f3_c_prog, _, f3_c_save = run_case(
            root, fake_bin, "f3-claude-oversize-dissent", "synthesis_oversize_dissent",
            synthesize=True, extra_env={"FAKE_CLAUDE_CALL_LOG": str(f3_claude_log)},
        )
        f3_c_synth = [json.loads(l) for l in f3_claude_log.read_text().splitlines() if json.loads(l)["synthesis"]]
        assert len(f3_c_synth) == 2
        assert not f3_c_synth[1]["compression"] and not f3_c_synth[1]["keep_disagree"]
        assert "Mock synthesis recovered from oversize dissent." in f3_c_save
        assert "Claude synthesis recovered" in f3_c_prog

        f3_codex_log = root / "f3-codex-synth-dissent.jsonl"
        f3_x_prog, _, f3_x_save = run_case(
            root, fake_bin, "f3-codex-oversize-dissent", "success", synthesize=True,
            extra_args=["--participants", "codex,gemini", "--synthesizer", "codex"],
            extra_env={"FAKE_CODEX_MODE": "synthesis_oversize_dissent",
                       "FAKE_CODEX_CALL_LOG": str(f3_codex_log)},
        )
        f3_x_synth = [json.loads(l) for l in f3_codex_log.read_text().splitlines() if json.loads(l)["synthesis"]]
        assert len(f3_x_synth) == 2
        assert not f3_x_synth[1]["compression"] and not f3_x_synth[1]["keep_disagree"]
        assert "Mock Codex synthesis recovered from oversize dissent." in f3_x_save
        assert "Codex synthesis recovered" in f3_x_prog

        # F5: Phase-0 fence includes cold-reader journal + native stores;
        # artifacts placed inside an audited git repo trigger a stderr/progress
        # warning, while artifacts placed in a sibling directory do not.
        f5_claude_log = root / "f5-claude.jsonl"
        f5_agy_log = root / "f5-agy.jsonl"
        f5_codex_log = root / "f5-codex.jsonl"
        run_case(
            root, fake_bin, "f5-fences", "synthesis_success", synthesize=True,
            extra_args=["--participants", "claude,gemini", "--blind-pins",
                        "--cold-reader-provider", "codex"],
            extra_env={"FAKE_CLAUDE_CALL_LOG": str(f5_claude_log),
                       "FAKE_AGY_CALL_LOG": str(f5_agy_log),
                       "FAKE_CODEX_CALL_LOG": str(f5_codex_log)},
        )
        f5_c0 = json.loads(f5_claude_log.read_text().splitlines()[0])
        f5_g0 = json.loads(f5_agy_log.read_text().splitlines()[0])
        f5_x0 = json.loads(f5_codex_log.read_text().splitlines()[0])
        assert f5_c0["sees_cold_journal_in_fence"] and f5_c0["sees_native_store_fence"]
        assert f5_g0["sees_cold_journal_in_fence"] and f5_g0["sees_native_store_fence"]
        assert f5_x0["cold_reader"] and f5_x0["sees_native_store_fence"]
        assert not f5_x0["sees_participant_journal_name"]

        f5_repo = root / "f5-repo"
        (f5_repo / ".git").mkdir(parents=True)
        f5_doc = f5_repo / "spec.txt"
        f5_doc.write_text("Spec under audit.\n", encoding="utf-8")
        f5_outside = root / "f5-outside"
        f5_outside.mkdir()
        in_repo_stderr = []
        in_repo_prog, _, _ = run_case(
            f5_repo, fake_bin, "inside-repo", "success",
            extra_args=["--context", str(f5_doc)],
            stderr_box=in_repo_stderr, cwd=f5_repo,
        )
        assert "inside the audited workspace or context directory" in in_repo_stderr[0]
        assert "inside the audited workspace or context directory" in in_repo_prog
        out_repo_stderr = []
        out_repo_prog, _, _ = run_case(
            f5_outside, fake_bin, "outside-repo", "success",
            extra_args=["--context", str(f5_doc)],
            stderr_box=out_repo_stderr, cwd=f5_repo,
        )
        assert "inside the audited workspace or context directory" not in out_repo_stderr[0]
        assert "inside the audited workspace or context directory" not in out_repo_prog

        # F6: Phase-0 cancellation after Claude files a pin keeps the filed pin
        # with revealed=False and valid sha256/body_sha256.
        p0_save = root / "f6-phase0-cancel.md"
        p0_prog = root / "f6-phase0-cancel.progress.md"
        p0_ready = root / "f6-codex-pin.ready"
        p0_proc = subprocess.Popen(
            [str(RUNNER), "--quiet", "--max-rounds", "1", "--no-synthesize",
             "--blind-pins", "--save", str(p0_save), "--progress", str(p0_prog),
             "phase 0 cancel"],
            env={**offline_env, "FAKE_CLAUDE_MODE": "success",
                 "FAKE_CODEX_WAIT_ON_PIN": "1", "FAKE_CODEX_READY_FILE": str(p0_ready)},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for _ in range(120):
            if p0_ready.exists() or p0_proc.poll() is not None:
                break
            time.sleep(0.05)
        assert p0_ready.exists(), "Codex never entered Phase-0 wait"
        p0_proc.terminate()
        _, p0_err = p0_proc.communicate(timeout=10)
        assert p0_proc.returncode == 130, p0_err
        p0_pins = json.loads(Path(str(p0_prog) + ".pins.json").read_text(encoding="utf-8"))
        assert p0_pins["revealed"] is False
        assert len(p0_pins["blind_pins"]) == 1
        assert p0_pins["blind_pins"][0]["participant"] == "Claude"
        assert p0_pins["blind_pins"][0]["sha256"] == hashlib.sha256(
            p0_pins["blind_pins"][0]["text"].encode("utf-8")).hexdigest()
        assert p0_pins["blind_pins"][0]["body_sha256"] == hashlib.sha256(
            symbols["report_body"](p0_pins["blind_pins"][0]["text"]).encode("utf-8")).hexdigest()
        assert "INTERRUPTED" in p0_save.read_text(encoding="utf-8")

        # F6: Gemini interrupt mode reaps both agy and its descendant PID.
        gint_save = root / "f6-gemini-interrupt.md"
        gint_prog = root / "f6-gemini-interrupt.progress.md"
        gint_pid = root / "f6-gemini-model.pid"
        gint_child = root / "f6-gemini-child.pid"
        gint_proc = subprocess.Popen(
            [str(RUNNER), "--participants", "claude,gemini", "--first", "gemini",
             "--quiet", "--max-rounds", "1", "--no-synthesize",
             "--save", str(gint_save), "--progress", str(gint_prog),
             "gemini interrupt cleanup"],
            env={**offline_env, "FAKE_AGY_MODE": "interrupt",
                 "FAKE_AGY_PID_FILE": str(gint_pid),
                 "FAKE_CHILD_PID_FILE": str(gint_child)},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for _ in range(120):
            if ((gint_pid.exists() and gint_child.exists())
                    or gint_proc.poll() is not None):
                break
            time.sleep(0.05)
        assert gint_pid.exists() and gint_child.exists(), "fake agy never started child"
        g_pid_val = int(gint_pid.read_text(encoding="utf-8"))
        g_child_val = int(gint_child.read_text(encoding="utf-8"))
        gint_proc.terminate()
        _, gint_err = gint_proc.communicate(timeout=10)
        assert gint_proc.returncode == 130, gint_err
        assert "INTERRUPTED" in gint_save.read_text(encoding="utf-8")
        assert_process_gone(g_pid_val)
        assert_process_gone(g_child_val)

    for helper in ("test_hardening.py", "test_lifecycle.py"):
        subprocess.run([sys.executable, str(Path(__file__).with_name(helper)), "-q"], check=True)
    print("PASS: consensus skill offline acceptance tests (including hardening and lifecycle)")


if __name__ == "__main__":
    main()
