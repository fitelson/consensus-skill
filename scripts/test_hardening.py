#!/usr/bin/env python3
"""Offline hardening regressions against the adjacent live consensus runner.

Run with ``python3 -B scripts/test_hardening.py -v``. Missing runtime helpers
are failures, not skips. All fixtures live in system temporary directories;
provider subprocess creation and documentation fetching are blocked.

Validation helpers are expected to raise ValueError on invalid input (or return
None/False for report validation). CheckpointMonitor uses observe(checkpoint)
and tick(), with time.monotonic patched so no deadline test needs to sleep.
"""

from contextlib import ExitStack, redirect_stderr, redirect_stdout
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import signal
import stat
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock


RUNNER = Path(__file__).with_name("consensus")
FIELDS = (
    "elapsed", "tentative_verdict", "new_results", "current_obstruction",
    "next_bounded_step", "token_cost",
)
ANSWER = "The checked counterexample refutes the universal claim."
REPORT_BYTE_LIMIT = 40000


def checkpoint(new_results="NEW: verified a counterexample", **changes):
    values = dict(zip(FIELDS, (
        "1 second", "AGREE", new_results, "none", "done", "unavailable",
    )))
    values.update(changes)
    return "\n".join(
        ["CHECKPOINT"]
        + [f"{key}: {value}" for key, value in values.items()]
        + ["END CHECKPOINT"]
    )


def report(body=ANSWER, *, verdict="AGREE", new_results="NEW: checked fact"):
    return f"{checkpoint(new_results)}\n\n{body}\nVERDICT: {verdict}"


def metadata(value="gpt-6.2-sol"):
    return f"---\nlatestModelInfo:\n  model: {value}\n---\nGuide body.\n"


def assistant_event(text):
    return {
        "type": "assistant",
        "message": {"content": [{"type": "text", "text": text}]},
    }


def terminal_event(**changes):
    event = {"type": "result", "subtype": "success", "is_error": False}
    event.update(changes)
    return event


class RunnerCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Compile in memory rather than importing the extensionless runner in a
        # way that can leave bytecode or call its CLI entry point.
        cls.runner = types.ModuleType("consensus_hardening_runtime")
        cls.runner.__file__ = str(RUNNER)
        sys.modules[cls.runner.__name__] = cls.runner
        with ExitStack() as stack:
            for target in (
                "subprocess.Popen", "subprocess.run", "urllib.request.urlopen",
            ):
                stack.enter_context(mock.patch(
                    target, side_effect=AssertionError("offline test attempted I/O"),
                ))
            exec(compile(RUNNER.read_bytes(), str(RUNNER), "exec"),
                 cls.runner.__dict__)

    def setUp(self):
        self.guards = ExitStack()
        self.addCleanup(self.guards.close)
        for target in (
            "subprocess.Popen", "subprocess.run", "urllib.request.urlopen",
        ):
            self.guards.enter_context(mock.patch(
                target, side_effect=AssertionError("offline test attempted I/O"),
            ))
        if hasattr(self.runner, "urlopen"):
            self.guards.enter_context(mock.patch.object(
                self.runner, "urlopen",
                side_effect=AssertionError("offline test attempted network access"),
            ))
        temporary = tempfile.TemporaryDirectory(prefix="consensus-hardening-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        state = self.runner._SHUTDOWN
        saved = dict(state)

        def restore_shutdown():
            state.clear()
            state.update(saved)
        self.addCleanup(restore_shutdown)
        state.update({"requested": False, "signal": None, "completed": False})

    def helper(self, name):
        function = getattr(self.runner, name, None)
        self.assertTrue(callable(function), f"required runtime helper missing: {name}")
        return function

    def assert_report_valid(self, text, *, synthesis=False):
        result = self.helper("validate_report")(text, synthesis=synthesis)
        self.assertIsNotNone(result, "valid completed report was rejected")
        self.assertIsNot(result, False, "valid completed report was rejected")
        return result

    def assert_report_invalid(self, text, *, synthesis=False):
        try:
            result = self.helper("validate_report")(text, synthesis=synthesis)
        except ValueError:
            return
        self.assertTrue(result is None or result is False,
                        f"invalid completed report was accepted: {result!r}")


class AtomicWriteTests(RunnerCase):
    def test_fixed_tmp_symlink_does_not_overwrite_victim(self):
        victim = self.root / "private-input.txt"
        victim.write_text("original private input", encoding="utf-8")
        destination = self.root / "report.md"
        destination.write_text("old report", encoding="utf-8")
        unsafe_tmp = Path(str(destination) + ".tmp")
        unsafe_tmp.symlink_to(victim)
        try:
            self.helper("atomic_write")(destination, "new report")
        except (OSError, ValueError):
            self.assertEqual(destination.read_text(), "old report")
        else:
            self.assertFalse(destination.is_symlink())
            self.assertEqual(destination.read_text(), "new report")
        self.assertEqual(victim.read_text(), "original private input")
        self.assertTrue(unsafe_tmp.is_symlink(), "unowned temporary was consumed")
        self.assertEqual(Path(os.readlink(unsafe_tmp)), victim)

    def test_dangling_fixed_tmp_symlink_does_not_create_victim(self):
        destination = self.root / "report.md"
        victim = self.root / "must-not-be-created.txt"
        unsafe_tmp = Path(str(destination) + ".tmp")
        unsafe_tmp.symlink_to(victim)
        try:
            self.helper("atomic_write")(destination, "safe report")
        except (OSError, ValueError):
            self.assertFalse(destination.exists())
        else:
            self.assertFalse(destination.is_symlink())
            self.assertEqual(destination.read_text(), "safe report")
        self.assertFalse(victim.exists())
        self.assertTrue(unsafe_tmp.is_symlink())

    def test_fixed_tmp_regular_file_is_not_truncated_or_consumed(self):
        destination = self.root / "report.md"
        unowned = Path(str(destination) + ".tmp")
        unowned.write_text("another writer owns this", encoding="utf-8")
        try:
            self.helper("atomic_write")(destination, "safe report")
        except (OSError, ValueError):
            self.assertFalse(destination.exists())
        else:
            self.assertEqual(destination.read_text(), "safe report")
        self.assertEqual(unowned.read_text(), "another writer owns this")

    def test_replacement_preserves_0600_under_umask_022(self):
        destination = self.root / "private-report.md"
        destination.write_text("old", encoding="utf-8")
        destination.chmod(0o600)
        previous = os.umask(0o022)
        try:
            self.helper("atomic_write")(destination, "replacement")
        finally:
            os.umask(previous)
        self.assertEqual(destination.read_text(), "replacement")
        self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o600)

    def test_explicit_private_creation_under_umask_000(self):
        destination = self.root / "new-private-report.md"
        previous = os.umask(0)
        try:
            self.helper("atomic_write")(destination, "private", mode=0o600)
        finally:
            os.umask(previous)
        self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o600)

    def test_destination_symlink_is_rejected_without_mutating_target(self):
        victim = self.root / "private-input.txt"
        victim.write_text("preserve", encoding="utf-8")
        destination = self.root / "report.md"
        destination.symlink_to(victim)
        with self.assertRaises((OSError, ValueError)):
            self.helper("atomic_write")(destination, "replacement")
        self.assertTrue(destination.is_symlink())
        self.assertEqual(victim.read_text(), "preserve")

    def test_concurrent_writers_succeed_with_distinct_atomic_temporaries(self):
        destination = self.root / "shared-report.md"
        destination.write_text("initial report", encoding="utf-8")
        destination.chmod(0o600)
        payloads = [f"writer={index}\n" + chr(65 + index) * 131072 + "\nEND\n"
                    for index in range(4)]
        barrier = threading.Barrier(len(payloads))
        lock = threading.Lock()
        temporaries = []
        replacements = []
        real_mkstemp = self.runner.tempfile.mkstemp
        real_replace = self.runner.os.replace
        write = self.helper("atomic_write")

        def recorded_mkstemp(*args, **kwargs):
            descriptor, path = real_mkstemp(*args, **kwargs)
            with lock:
                temporaries.append(Path(path))
            return descriptor, path

        def synchronized_replace(source, target):
            with lock:
                replacements.append((Path(source), Path(target)))
            # All writers finish their own temporary before any can replace the
            # shared destination. A fixed temporary cannot survive this race.
            barrier.wait(timeout=10)
            return real_replace(source, target)

        def write_and_read(payload):
            write(destination, payload)
            return destination.read_text(encoding="utf-8")

        with mock.patch.object(self.runner.tempfile, "mkstemp", recorded_mkstemp), \
                mock.patch.object(self.runner.os, "replace", synchronized_replace), \
                ThreadPoolExecutor(max_workers=len(payloads)) as executor:
            futures = [executor.submit(write_and_read, payload) for payload in payloads]
            observations = [future.result(timeout=15) for future in futures]

        self.assertEqual(len(temporaries), len(payloads))
        self.assertEqual(len(set(temporaries)), len(payloads))
        self.assertEqual({source for source, _ in replacements}, set(temporaries))
        self.assertEqual({target for _, target in replacements}, {destination.resolve()})
        for temporary in temporaries:
            self.assertEqual(temporary.parent, self.root.resolve())
            self.assertFalse(temporary.exists(), "successful replacement left its temporary")
        for observed in observations:
            self.assertIn(observed, payloads, "reader observed a torn or mixed report")
        self.assertIn(destination.read_text(encoding="utf-8"), payloads)
        self.assertFalse(destination.is_symlink())
        self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o600)
        self.assertEqual(list(self.root.iterdir()), [destination])


class ArtifactPathTests(RunnerCase):
    def paths(self):
        return tuple(self.root / name for name in (
            "debate.md", "debate.progress.md", "debate.stream.jsonl",
            "debate.protocol.json",
        ))

    def test_disjoint_new_paths_are_accepted_without_creating_files(self):
        self.helper("validate_artifact_paths")(self.paths())
        self.assertEqual(list(self.root.iterdir()), [])

    def test_every_artifact_pair_rejects_identical_paths(self):
        validate = self.helper("validate_artifact_paths")
        for left in range(4):
            for right in range(left + 1, 4):
                with self.subTest(left=left, right=right):
                    paths = list(self.paths())
                    paths[right] = paths[left]
                    with self.assertRaises(ValueError):
                        validate(paths)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_canonical_dotdot_alias_is_rejected(self):
        (self.root / "subdirectory").mkdir()
        path = self.root / "debate.md"
        alias = self.root / "subdirectory" / ".." / "debate.md"
        with self.assertRaises(ValueError):
            self.helper("validate_artifact_paths")((path, alias))
        self.assertFalse(path.exists())

    def test_existing_file_requires_explicit_overwrite(self):
        existing = self.paths()[0]
        existing.write_text("previous transcript", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.helper("validate_artifact_paths")(self.paths())
        self.assertEqual(existing.read_text(), "previous transcript")
        self.assertEqual(list(self.root.iterdir()), [existing])

    def test_explicit_overwrite_allows_regular_file_without_mutating_it(self):
        existing = self.paths()[0]
        existing.write_text("previous transcript", encoding="utf-8")
        existing.chmod(0o640)
        before = existing.stat()
        self.helper("validate_artifact_paths")(self.paths(), overwrite=True)
        self.assertEqual(existing.read_text(), "previous transcript")
        after = existing.stat()
        self.assertEqual((after.st_ino, after.st_mode, after.st_mtime_ns),
                         (before.st_ino, before.st_mode, before.st_mtime_ns))
        self.assertEqual(list(self.root.iterdir()), [existing])

    def test_hardlink_collision_rejected_even_with_overwrite(self):
        first = self.root / "first.md"
        second = self.root / "second.md"
        first.write_text("preserve", encoding="utf-8")
        os.link(first, second)
        with self.assertRaises(ValueError):
            self.helper("validate_artifact_paths")((first, second), overwrite=True)
        self.assertEqual(first.read_text(), "preserve")
        self.assertEqual(second.read_text(), "preserve")

    def test_symlink_output_rejected_even_with_overwrite(self):
        victim = self.root / "victim.txt"
        victim.write_text("preserve", encoding="utf-8")
        output = self.root / "report.md"
        output.symlink_to(victim)
        with self.assertRaises(ValueError):
            self.helper("validate_artifact_paths")((output,), overwrite=True)
        self.assertTrue(output.is_symlink())
        self.assertEqual(victim.read_text(), "preserve")

    def test_dangling_symlink_output_rejected_without_mutation(self):
        output = self.root / "report.md"
        victim = self.root / "missing.txt"
        output.symlink_to(victim)
        with self.assertRaises(ValueError):
            self.helper("validate_artifact_paths")((output,))
        self.assertTrue(output.is_symlink())
        self.assertFalse(victim.exists())

    def test_input_output_collision_is_never_authorized_by_overwrite(self):
        source = self.root / "question.txt"
        source.write_text("private question", encoding="utf-8")
        for overwrite in (False, True):
            with self.subTest(overwrite=overwrite):
                with self.assertRaises(ValueError):
                    self.helper("validate_artifact_paths")(
                        (source,), input_paths=(source,), overwrite=overwrite,
                    )
        self.assertEqual(source.read_text(), "private question")

    def test_input_output_hardlink_collision_is_rejected(self):
        source = self.root / "question.txt"
        source.write_text("private question", encoding="utf-8")
        output = self.root / "report.md"
        os.link(source, output)
        with self.assertRaises(ValueError):
            self.helper("validate_artifact_paths")(
                (output,), input_paths=(source,), overwrite=True,
            )
        self.assertEqual(source.read_text(), "private question")

    def test_string_input_output_identity_is_rejected(self):
        source = self.root / "question.txt"
        source.write_text("private question", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.helper("validate_artifact_paths")(
                (str(source),), input_paths=(str(source),), overwrite=True,
            )
        self.assertEqual(source.read_text(), "private question")

    def test_directory_output_is_rejected(self):
        directory = self.root / "directory"
        directory.mkdir()
        with self.assertRaises(ValueError):
            self.helper("validate_artifact_paths")((directory,), overwrite=True)
        self.assertTrue(directory.is_dir())


class ArtifactReservationTests(RunnerCase):
    def test_new_reservations_are_empty_and_private_under_permissive_umask(self):
        paths = tuple(self.root / name for name in (
            "report.md", "progress.md", "claude.jsonl", "codex.jsonl", "protocol.json",
        ))
        previous = os.umask(0)
        try:
            self.helper("reserve_artifacts")(paths)
        finally:
            os.umask(previous)
        for path in paths:
            self.assertTrue(path.is_file())
            self.assertEqual(path.read_bytes(), b"")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_overwrite_clears_authorized_files_and_preserves_owner_write(self):
        old = self.root / "old.md"
        new = self.root / "new.md"
        old.write_text("previous report", encoding="utf-8")
        old.chmod(0o640)
        self.helper("reserve_artifacts")((old, new), overwrite=True)
        for path in (old, new):
            self.assertEqual(path.read_bytes(), b"")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_existing_output_without_overwrite_preserves_all_content(self):
        new = self.root / "new.md"
        old = self.root / "old.md"
        old.write_text("previous report", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.helper("reserve_artifacts")((new, old))
        self.assertFalse(new.exists())
        self.assertEqual(old.read_text(), "previous report")

    def test_readonly_last_output_fails_preflight_before_any_mutation(self):
        old, new, readonly = (self.root / name for name in (
            "old.md", "new.md", "readonly.md",
        ))
        old.write_text("previous report", encoding="utf-8")
        old.chmod(0o640)
        readonly.write_text("preserve readonly report", encoding="utf-8")
        for mode in (0o400, 0o440, 0o444, 0o460):
            with self.subTest(mode=oct(mode)):
                readonly.chmod(mode)
                with self.assertRaises(ValueError):
                    self.helper("reserve_artifacts")((old, new, readonly), overwrite=True)
                self.assertFalse(new.exists())
                self.assertEqual(old.read_text(), "previous report")
                self.assertEqual(stat.S_IMODE(old.stat().st_mode), 0o640)
                self.assertEqual(readonly.read_text(), "preserve readonly report")
                self.assertEqual(stat.S_IMODE(readonly.stat().st_mode), mode)

    def require_native_case_aliases(self):
        probe = self.root / "CaSeProbe"
        probe.write_text("case probe", encoding="utf-8")
        if not (self.root / "caseprobe").exists():
            self.skipTest("fixture filesystem is case-sensitive")
        self.assertTrue(os.path.samefile(probe, self.root / "caseprobe"))

    def test_native_case_aliases_never_clear_prior_output(self):
        self.require_native_case_aliases()
        old = self.root / "old.md"
        first, alias = self.root / "Report.md", self.root / "report.md"
        old.write_text("previous report", encoding="utf-8")
        old.chmod(0o640)
        with self.assertRaises((OSError, ValueError)):
            self.helper("reserve_artifacts")((old, first, alias), overwrite=True)
        self.assertEqual(old.read_text(), "previous report")
        self.assertEqual(stat.S_IMODE(old.stat().st_mode), 0o640)
        if first.exists():
            self.assertTrue(os.path.samefile(first, alias))
            self.assertEqual(first.read_bytes(), b"")
            self.assertEqual(stat.S_IMODE(first.stat().st_mode), 0o600)

    def test_native_case_input_alias_is_rejected_without_clearing_outputs(self):
        self.require_native_case_aliases()
        source, alias = self.root / "Question.txt", self.root / "question.txt"
        old = self.root / "old.md"
        source.write_text("private question", encoding="utf-8")
        old.write_text("previous report", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.helper("reserve_artifacts")(
                (old, alias), input_paths=(source,), overwrite=True,
            )
        self.assertEqual(source.read_text(), "private question")
        self.assertEqual(old.read_text(), "previous report")

    def test_file_appearing_at_exclusive_open_preserves_prior_and_reserved_files(self):
        old = self.root / "old.md"
        new_paths = (self.root / "first.md", self.root / "second.md")
        old.write_text("previous report", encoding="utf-8")
        old.chmod(0o640)
        real_open = self.runner.os.open
        attempts = []

        # Fail the second exclusive reservation so the first must survive.
        canonical_new = {p.resolve() for p in new_paths}

        def raced_open(path, flags, *args, **kwargs):
            if flags & os.O_EXCL and Path(path).resolve() in canonical_new:
                attempts.append(Path(path))
                if len(attempts) == 2:
                    descriptor = real_open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
                    try:
                        os.write(descriptor, b"another writer owns this")
                        os.fchmod(descriptor, 0o640)
                    finally:
                        os.close(descriptor)
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(self.runner.os, "open", side_effect=raced_open):
            with self.assertRaises((OSError, ValueError)):
                self.helper("reserve_artifacts")((old, *new_paths), overwrite=True)
        self.assertEqual(len(attempts), 2, "new paths were not reserved exclusively")
        reserved, raced = attempts
        self.assertEqual(reserved.read_bytes(), b"", "created reservation was removed")
        self.assertEqual(stat.S_IMODE(reserved.stat().st_mode), 0o600)
        self.assertEqual(raced.read_text(), "another writer owns this")
        self.assertEqual(stat.S_IMODE(raced.stat().st_mode), 0o640)
        self.assertEqual(old.read_text(), "previous report")
        self.assertEqual(stat.S_IMODE(old.stat().st_mode), 0o640)

    def test_file_appearing_after_validation_is_not_implicitly_overwritten(self):
        old, raced = self.root / "old.md", self.root / "raced.md"
        old.write_text("previous report", encoding="utf-8")
        old.chmod(0o640)
        real_validate = self.helper("validate_artifact_paths")
        injected = []

        def validate_then_race(*args, **kwargs):
            result = real_validate(*args, **kwargs)
            if not injected:
                raced.write_text("another writer owns this", encoding="utf-8")
                raced.chmod(0o640)
                injected.append(True)
            return result

        with mock.patch.object(self.runner, "validate_artifact_paths", side_effect=validate_then_race):
            with self.assertRaises((OSError, ValueError)):
                self.helper("reserve_artifacts")((old, raced), overwrite=True)
        self.assertEqual(injected, [True])
        self.assertEqual(raced.read_text(), "another writer owns this")
        self.assertEqual(stat.S_IMODE(raced.stat().st_mode), 0o640)
        self.assertEqual(old.read_text(), "previous report")
        self.assertEqual(stat.S_IMODE(old.stat().st_mode), 0o640)

    def test_late_path_swap_cannot_clear_a_new_regular_occupant(self):
        old = self.root / "old.md"
        moved = self.root / "authorized-old.md"
        old.write_text("authorized old output", encoding="utf-8")
        real_truncate = self.runner.os.ftruncate
        raced = []

        def swap_before_truncate(descriptor, size):
            if not raced:
                old.rename(moved)
                old.write_text("unrelated new occupant", encoding="utf-8")
                raced.append(True)
            return real_truncate(descriptor, size)

        with mock.patch.object(self.runner.os, "ftruncate", side_effect=swap_before_truncate):
            with self.assertRaisesRegex(ValueError, "changed during clearing"):
                self.helper("reserve_artifacts")((old,), overwrite=True)
        self.assertEqual(raced, [True])
        self.assertEqual(old.read_text(), "unrelated new occupant")
        self.assertEqual(moved.read_bytes(), b"", "only the authorized descriptor may be cleared")

    def test_unlisted_hardlink_is_rejected_before_authorized_reset(self):
        old, other = self.root / "old.md", self.root / "unlisted.txt"
        old.write_text("must preserve other link", encoding="utf-8")
        os.link(old, other)
        with self.assertRaisesRegex(ValueError, "multiply-linked"):
            self.helper("reserve_artifacts")((old,), overwrite=True)
        self.assertEqual(old.read_text(), "must preserve other link")
        self.assertEqual(other.read_text(), "must preserve other link")


class StructuredMetadataTests(RunnerCase):
    def test_direct_scalar_model_variants(self):
        parser = self.helper("parse_openai_model")
        for value in ("gpt-6.2-sol", "'gpt-6.2-sol'", '"gpt-6.2-sol"'):
            with self.subTest(value=value):
                self.assertEqual(parser(metadata(value)), "gpt-6.2-sol")

    def test_body_examples_do_not_override_direct_metadata(self):
        document = metadata() + (
            "```yaml\nlatestModelInfo:\n  model: gpt-old-example\n```\n"
        )
        self.assertEqual(self.helper("parse_openai_model")(document), "gpt-6.2-sol")

    def test_nested_example_is_not_selected_over_direct_model(self):
        document = (
            "---\nlatestModelInfo:\n  example:\n    model: gpt-old-example\n"
            "  model: gpt-6.2-sol\n---\n"
        )
        try:
            model = self.helper("parse_openai_model")(document)
        except ValueError:
            return  # Rejecting unsupported nested structure is also fail-closed.
        self.assertEqual(model, "gpt-6.2-sol")

    def test_rejects_ambiguous_or_nonstructured_metadata(self):
        cases = {
            "duplicate model key":
                "---\nlatestModelInfo:\n  model: gpt-old\n  model: gpt-new\n---\n",
            "duplicate identical key":
                "---\nlatestModelInfo:\n  model: gpt-new\n  model: gpt-new\n---\n",
            "duplicate metadata block":
                "---\nlatestModelInfo:\n  model: gpt-old\n"
                "latestModelInfo:\n  model: gpt-new\n---\n",
            "nested model only":
                "---\nlatestModelInfo:\n  example:\n    model: gpt-example\n---\n",
            "body field only": "latestModelInfo:\n  model: gpt-example\n",
            "fenced example only":
                "# Guide\n```yaml\nlatestModelInfo:\n  model: gpt-example\n```\n",
            "missing model": "---\nlatestModelInfo:\n  title: New model\n---\n",
            "missing closing delimiter": "---\nlatestModelInfo:\n  model: gpt-new\n",
            "unmatched double quote": metadata('"gpt-new'),
            "unmatched single quote": metadata("'gpt-new"),
            "mismatched quotes": metadata("'gpt-new\""),
            "sequence instead of scalar": metadata("[gpt-new, gpt-old]"),
            "mapping instead of scalar": metadata("{id: gpt-new}"),
            "null instead of scalar": metadata("null"),
            "boolean instead of scalar": metadata("true"),
            "numeric instead of scalar": metadata("42"),
            "block scalar": metadata("|\n    gpt-new"),
            "wrong provider": metadata("claude-opus-5-5"),
        }
        parser = self.helper("parse_openai_model")
        for name, document in cases.items():
            with self.subTest(case=name):
                with self.assertRaises(ValueError):
                    parser(document)


class CheckpointTests(RunnerCase):
    def test_latest_complete_checkpoint_wins_in_both_orders(self):
        parse = self.helper("checkpoint_of")
        stalled = checkpoint("NONE: repeated searches")
        productive = checkpoint("NEW: proved the missing lemma")
        for first, last, expected in (
            (stalled, productive, "NEW: proved the missing lemma"),
            (productive, stalled, "NONE: repeated searches"),
        ):
            with self.subTest(expected=expected):
                result = parse(f"{first}\nIntermediate report.\n{last}\n{ANSWER}")
                self.assertIsNotNone(result)
                self.assertEqual(result["new_results"], expected)
                self.assertEqual(set(result), set(FIELDS))

    def test_invalid_latest_checkpoint_does_not_fall_back_to_earlier(self):
        malformed = checkpoint().replace("token_cost: unavailable\n", "")
        self.assertIsNone(self.helper("checkpoint_of")(
            f"{checkpoint()}\nEarlier answer.\n{malformed}\nFinal answer.",
        ))

    def test_canonical_none_states_are_no_progress(self):
        for value in ("NONE", "NONE: all searches repeated"):
            with self.subTest(value=value):
                parsed = self.helper("checkpoint_of")(checkpoint(value))
                self.assertIsNotNone(parsed)
                self.assertTrue(self.helper("no_substantive_progress")(parsed))

    def test_canonical_new_fact_is_progress(self):
        parsed = self.helper("checkpoint_of")(checkpoint("NEW: a verified new fact"))
        self.assertIsNotNone(parsed)
        self.assertFalse(self.helper("no_substantive_progress")(parsed))

    def test_unrecognized_progress_states_are_rejected(self):
        for value in (
            "No substantive new result", "None (all searches repeated)",
            "no new result", "unchanged",
            "NEW", "NEW:", "NEW:   ", "NONE:", "NONE:   ",
            "MAYBE: fact", "true", "some facts", "NONEISH", "NEWNESS: fact",
            "none", "none: repeated search", "None", "None: repeated search",
            "new: verified fact", "New: verified fact", "nEw: verified fact",
        ):
            with self.subTest(value=value):
                self.assertIsNone(self.helper("checkpoint_of")(checkpoint(value)))

    def test_each_field_is_required_and_nonempty(self):
        parse = self.helper("checkpoint_of")
        for field in FIELDS:
            for empty in (False, True):
                with self.subTest(field=field, empty=empty):
                    block = checkpoint()
                    line = next(line for line in block.splitlines()
                                if line.startswith(field + ":"))
                    replacement = field + ":   " if empty else ""
                    self.assertIsNone(parse(block.replace(line, replacement)))

    def test_duplicate_checkpoint_field_is_rejected(self):
        block = checkpoint().replace(
            "END CHECKPOINT", "new_results: NONE\nEND CHECKPOINT",
        )
        self.assertIsNone(self.helper("checkpoint_of")(block))


class ReportRecoveryTests(RunnerCase):
    def setUp(self):
        super().setUp()
        self.recover = self.helper("recover_report")
        self.monitor = self.helper("CheckpointMonitor")(interval=100)
        self.notice = mock.Mock()
        self.large = report(body="λ" * 21000, verdict="DISAGREE")

    def test_oversized_recovery_uses_only_remaining_time_and_keeps_verdict(self):
        valid = report(body="FIX: Supply the omitted case.", verdict="DISAGREE")
        invoke = mock.Mock(side_effect=[("", self.large), ("", valid)])
        with mock.patch.object(self.runner.time, "monotonic", side_effect=[0, 0, 3, 4]):
            result = self.recover(invoke, "Recovery.", 10, self.monitor,
                                  RuntimeError("private stderr"), self.notice)
        self.assertEqual(result, ("", valid))
        self.assertEqual([args[1] for args, _ in invoke.call_args_list], [10, 6])
        self.notice.assert_called_once()
        first, second = (args[0] for args, _ in invoke.call_args_list)
        self.assertNotIn("private stderr", first + second)
        self.assertNotIn("COMPRESSION ONLY", first)
        self.assertIn("COMPRESSION ONLY", second)
        self.assertIn(str(len(self.large.encode())), second)
        self.assertNotIn("λλ", second)

    def test_no_recompression_and_no_changed_verdict(self):
        for second in (self.large, report(verdict="AGREE"), "missing verdict"):
            with self.subTest(ending=second[-18:]), self.assertRaises(ValueError):
                invoke = mock.Mock(side_effect=[("", self.large), ("", second)])
                self.recover(invoke, "Recovery.", 5, self.monitor, None, self.notice)
            self.assertEqual(invoke.call_count, 2)
        invoke = mock.Mock(return_value=("", self.large))
        with self.assertRaises(self.runner.ReportTooLong):
            self.recover(invoke, "Recovery.", 5, self.monitor,
                         self.runner.ReportTooLong(50000, "DISAGREE"), self.notice)
        invoke.assert_called_once()

    def test_first_oversize_also_requires_an_unchanged_vote(self):
        with self.assertRaises(self.runner.ReportTooLong) as error:
            self.runner.validate_report(self.large)
        invoke = mock.Mock(return_value=("", report(verdict="AGREE")))
        with self.assertRaisesRegex(ValueError, "preserve"):
            self.recover(invoke, "Recovery.", 5, self.monitor, error.exception, self.notice)
        invoke.assert_called_once()
        self.assertIn("Keep the exact final line VERDICT: DISAGREE", invoke.call_args.args[0])
        self.notice.assert_not_called()

    def test_oversize_without_a_vote_cannot_start_a_third_call(self):
        invoke = mock.Mock(return_value=("", self.large.split("VERDICT:")[0]))
        with self.assertRaises(self.runner.ReportTooLong):
            self.recover(invoke, "Recovery.", 5, self.monitor, None, self.notice)
        invoke.assert_called_once()
        self.notice.assert_not_called()

    def test_oversized_recovery_does_not_extend_deadline(self):
        invoke = mock.Mock(return_value=("", self.large))
        with mock.patch.object(self.runner.time, "monotonic", side_effect=[0, 0, 6]):
            with self.assertRaises(self.runner.ReportTooLong):
                self.recover(invoke, "Recovery.", 5, self.monitor, None, self.notice)
        self.notice.assert_not_called()
        invoke.assert_called_once()

    def test_no_compression_at_semantic_or_cancellation_stop(self):
        for event in ("cancel", "miss"):
            def invoke_once(*args):
                if event == "miss":
                    self.monitor.failed = True
                else:
                    self.runner._SHUTDOWN["requested"] = True
                return "", self.large
            invoke = mock.Mock(side_effect=invoke_once)
            expected = self.runner.ShutdownRequested if event == "cancel" else self.runner.ReportTooLong
            with self.subTest(event=event), mock.patch.dict(self.runner._SHUTDOWN):
                with self.assertRaises(expected):
                    self.recover(invoke, "Recovery.", 5, self.monitor, None, self.notice)
            self.notice.assert_not_called()
            invoke.assert_called_once()


class ReportValidationTests(RunnerCase):
    def test_danger_verdict_with_markdown_and_same_line_reason(self):
        validate = self.helper("validate_report")
        for line in (
            "- **Episode Theorem 1 + Appendix A: CLEAR.** Checked all three cases.",
            "**Theorem 3 sketch (p. 12): FIX, local error; theorem stands.**",
            "**Appendix A**: **FIX**, add the missing test.",
            "Lemma 4: BLOCKS. The extension fails.",
            "CLEAR: the constant case is covered.",
        ):
            for synthesis in (False, True):
                with self.subTest(line=line, synthesis=synthesis):
                    validate(report(body=line), synthesis=synthesis, danger_pass=True)

    def test_danger_requires_a_recognizable_tag_with_same_line_content(self):
        validate = self.helper("validate_report")
        for line in (
            "### Episode Theorem 1: CLEAR\nReason on next line.",
            "Part: FIX.**", "FIX: **", "Part: BLOCKS: ...",
            "Lemma: `CLEAR` ``",
            "Part: **CLEAR.**\nA reason follows.", "Part: CLEARLY correct.",
            "I cannot decide between CLEAR and BLOCKS.", "Part: fix a typo.",
        ):
            with self.subTest(line=line), self.assertRaisesRegex(ValueError, "structured verdict"):
                validate(report(body=line), danger_pass=True)

    def test_danger_does_not_relax_final_verdict(self):
        validate = self.helper("validate_report")
        for final in ("AGREE.", "AGREE ", "**AGREE**", "agree"):
            with self.subTest(final=final), self.assertRaises(ValueError):
                validate(report(body="Part: CLEAR. Tested the example.", verdict=final),
                         danger_pass=True)

    def test_indented_body_example_cannot_override_actual_checkpoint(self):
        example = "\n".join("  " + line for line in checkpoint("NONE").splitlines())
        text = report(body="Quoted example:\n" + example, new_results="NEW: proved the result")
        parsed, verdict = self.assert_report_valid(text)
        self.assertEqual(parsed["new_results"], "NEW: proved the result")
        self.assertEqual(verdict, "AGREE")
        self.assertFalse(self.helper("no_substantive_progress")(parsed))

    def test_body_sentence_mentioning_checkpoint_is_not_a_delimiter(self):
        self.assert_report_valid(report(body="The protocol token is CHECKPOINT\nThe claim was checked."))

    def test_valid_substantive_report_with_each_verdict(self):
        for verdict in ("AGREE", "DISAGREE"):
            with self.subTest(verdict=verdict):
                self.assert_report_valid(report(verdict=verdict))

    def test_empty_and_control_only_reports_are_rejected(self):
        for text in ("", " \n", "VERDICT: AGREE", report(body=""),
                     report(body=" \n\t")):
            with self.subTest(text=text):
                self.assert_report_invalid(text)

    def test_protocol_only_bodies_are_rejected_for_reports_and_synthesis(self):
        for body in (
            "VERDICT: AGREE", "VERDICT: DISAGREE", "VERDICT: MAYBE",
            "VERDICT: AGREE\nVERDICT: DISAGREE",
            "  CHECKPOINT\n\tEND CHECKPOINT\n  VERDICT: AGREE  ",
        ):
            for synthesis in (False, True):
                with self.subTest(body=body, synthesis=synthesis):
                    self.assert_report_invalid(report(body=body), synthesis=synthesis)

    def test_substantive_body_may_quote_verdict_examples(self):
        for body in (
            'The literal protocol example is "VERDICT: AGREE"; the counterexample was checked.',
            "The examples are protocol syntax, not the evidence:\n"
            "VERDICT: DISAGREE\nVERDICT: AGREE\n" + ANSWER,
            "The checked conclusion is quoted below.\n> VERDICT: AGREE",
        ):
            for synthesis in (False, True):
                with self.subTest(body=body, synthesis=synthesis):
                    self.assert_report_valid(report(body=body), synthesis=synthesis)

    def test_report_body_strips_checkpoint_and_verdict(self):
        self.assertEqual(self.helper("report_body")(report()), ANSWER)

    def test_completed_report_rejects_multiple_cumulative_checkpoint_blocks(self):
        text = f"{checkpoint('NONE')}\n{checkpoint()}\n{ANSWER}\nVERDICT: AGREE"
        self.assert_report_invalid(text)

    def test_missing_completed_report_checkpoint_is_invalid_for_both_models(self):
        for model in ("Claude", "Codex"):
            with self.subTest(model=model):
                self.assert_report_invalid(f"{model}: {ANSWER}\nVERDICT: AGREE")

    def test_every_checkpoint_field_is_required_for_both_models(self):
        for model in ("Claude", "Codex"):
            for field in FIELDS:
                with self.subTest(model=model, field=field):
                    text = report(body=f"{model}: {ANSWER}")
                    line = next(line for line in text.splitlines()
                                if line.startswith(field + ":"))
                    self.assert_report_invalid(text.replace(line + "\n", ""))

    def test_unknown_progress_state_invalidates_both_models(self):
        for model in ("Claude", "Codex"):
            with self.subTest(model=model):
                self.assert_report_invalid(report(
                    body=f"{model}: {ANSWER}", new_results="Unrecognized: maybe",
                ))

    def test_final_verdict_is_required_and_invalid_values_are_rejected(self):
        for ending in ("", "VERDICT: MAYBE", "VERDICT: NOT AGREE",
                       "VERDICT: AGREE\nTrailing qualification."):
            with self.subTest(ending=ending):
                self.assert_report_invalid(f"{checkpoint()}\n{ANSWER}\n{ending}")

    def test_verdict_parser_uses_last_nonempty_line(self):
        parse = self.helper("verdict_of")
        self.assertEqual(parse("VERDICT: DISAGREE\nBody\nVERDICT: AGREE\n\n"), "AGREE")
        self.assertEqual(parse("Body\nVERDICT: DISAGREE"), "DISAGREE")
        self.assertIsNone(parse("Body\nVERDICT: AGREE\nTrailing material"))
        self.assertIsNone(parse("Body\nVERDICT: NOT AGREE"))

    def test_default_conservative_guard_accepts_exactly_40000_bytes(self):
        base = report(body="")
        text = report(body="x" * (REPORT_BYTE_LIMIT - len(base.encode("utf-8"))))
        self.assertEqual(len(text.encode("utf-8")), REPORT_BYTE_LIMIT)
        self.assert_report_valid(text)

    def test_default_conservative_guard_rejects_40001_bytes(self):
        base = report(body="")
        text = report(body="x" * (REPORT_BYTE_LIMIT + 1 - len(base.encode("utf-8"))))
        self.assertEqual(len(text.encode("utf-8")), REPORT_BYTE_LIMIT + 1)
        self.assert_report_invalid(text)

    def test_report_guard_counts_utf8_bytes_not_characters(self):
        text = report(body="\u03bb" * 21000)
        self.assertLess(len(text), REPORT_BYTE_LIMIT)
        self.assertGreater(len(text.encode("utf-8")), REPORT_BYTE_LIMIT)
        self.assert_report_invalid(text)

    def test_synthesis_accepts_checkpoint_with_substantive_answer(self):
        self.assert_report_valid(report(), synthesis=True)

    def test_synthesis_rejects_empty_or_control_only_body(self):
        for text in ("", checkpoint(), report(body=""), "VERDICT: AGREE"):
            with self.subTest(text=text):
                self.assert_report_invalid(text, synthesis=True)

    def test_synthesis_rejects_explicit_terminal_dissent(self):
        self.assert_report_invalid(report(
            body="I reject the agreed conclusion.", verdict="DISAGREE",
        ), synthesis=True)

    def test_synthesis_requires_completed_checkpoint(self):
        self.assert_report_invalid(ANSWER, synthesis=True)

    def test_synthesis_uses_same_report_byte_guard(self):
        self.assert_report_invalid(f"{checkpoint()}\n" + "x" * 40000,
                                   synthesis=True)


    def test_normalization_repairs_formatting_without_changing_valid_reports(self):
        normalize = self.helper("normalize_report")
        self.assertEqual(normalize("\n \t\n" + report().replace("\n", "\r\n")), report())
        self.assert_report_valid(normalize("\r\n\r\n" + report()))
        # A valid report is returned byte-for-byte unchanged, with no repair notes.
        notes = []
        self.assertEqual(normalize(report(), notes), report())
        self.assertEqual(notes, [])
        # Indented checkpoint lines and padded or indented verdicts are repaired.
        for raw in ("  " + report(), report() + " ",
                    " " + report().replace("VERDICT", " VERDICT")):
            with self.subTest(raw=raw):
                notes = []
                repaired = normalize(raw, notes)
                self.assert_report_valid(repaired)
                self.assertEqual(self.helper("verdict_of")(repaired), "AGREE")
                self.assertTrue(notes)

    def test_multiple_checkpoint_blocks_keep_the_latest(self):
        # Gemini-style final report that repeats its interim checkpoint first.
        normalize = self.helper("normalize_report")
        raw = (f"{checkpoint('NEW: interim progress', elapsed='5m')}\n\nPlanning sub-agents.\n\n"
               f"{checkpoint('NEW: final finding', elapsed='18m')}\n\n{ANSWER}\nVERDICT: DISAGREE")
        self.assert_report_invalid(raw)
        notes = []
        repaired = normalize(raw, notes)
        cp, verdict = self.assert_report_valid(repaired)
        self.assertEqual(cp["new_results"], "NEW: final finding")
        self.assertEqual(cp["elapsed"], "18m")
        self.assertEqual(verdict, "DISAGREE")
        self.assertIn(ANSWER, repaired)
        self.assertTrue(any("latest of 2" in note for note in notes))

    def test_progress_repair_recognizes_only_explicit_states(self):
        for raw, canonical in (
            ("none", "NONE"), ("No progress", "NONE"), ("NO NEW RESULTS.", "NONE"),
            ("None: repeated the search", "NONE: repeated the search"),
            ("new: found a counterexample", "NEW: found a counterexample"),
            ("New : Case 2: verified", "NEW: Case 2: verified"),
        ):
            with self.subTest(raw=raw):
                original = report(new_results=raw, verdict="DISAGREE")
                self.assertIsNone(self.helper("checkpoint_of")(original))
                notes = []
                repaired = self.helper("normalize_report")(original, notes)
                cp, vote = self.assert_report_valid(repaired)
                self.assertEqual(cp["new_results"], canonical)
                self.assertEqual(vote, "DISAGREE")
                self.assertIn("canonicalized new_results", notes)
                self.assertEqual(self.helper("normalize_report")(repaired), repaired)

    def test_ambiguous_progress_cannot_supply_a_vote_or_stall(self):
        for value in (None, "", "   ", "NEW", "NEW:", "new:  ", "Verified case 4",
                      "New questions remain", "None of the premises is needed",
                      "No progress on A but found a proof of B", "NEW: No progress",
                      "NEW: not reported (runner-supplied)", "NEW: not specified",
                      "NONE\nnew_results: NEW: conflicting answer"):
            with self.subTest(value=value):
                raw = report(new_results=value or "")
                if value is None:
                    raw = raw.replace("new_results: \n", "")
                for original in (raw, checkpoint("NONE") + "\n" + raw):
                    repaired = self.helper("normalize_report")(original)
                    with self.assertRaisesRegex(self.runner.InvalidReport, "new_results"):
                        self.helper("validate_report")(repaired)

    def test_progress_clarification_requests_a_complete_report_without_echoing_input(self):
        raw = report(new_results="private ambiguous progress")
        with self.assertRaises(self.runner.InvalidReport) as problem:
            self.helper("validate_report")(self.helper("normalize_report")(raw))
        invoke = mock.Mock(return_value=("", report(new_results="NONE")))
        _, answer = self.helper("recover_report")(
            invoke, "report only", 10, self.runner.CheckpointMonitor(),
            problem.exception, mock.Mock())
        invoke.assert_called_once()
        prompt = invoke.call_args.args[0]
        self.assertIn("new_results", prompt)
        self.assertIn("NONE", prompt)
        self.assertIn("NEW:", prompt)
        self.assertNotIn("private ambiguous progress", prompt)
        self.assertEqual(self.assert_report_valid(answer)[0]["new_results"], "NONE")

    def test_decorated_and_misplaced_controls_are_repaired(self):
        normalize = self.helper("normalize_report")
        decorated = ("Preamble before the checkpoint.\n**CHECKPOINT**\n"
                     + "\n".join(f"- **{field}:** value {i}" for i, field in enumerate(FIELDS))
                     .replace("value 2", "new: found x")
                     + "\n**END CHECKPOINT**\n\n" + ANSWER + "\n\n**Verdict: agree.**")
        cp, verdict = self.assert_report_valid(normalize(decorated))
        self.assertEqual(verdict, "AGREE")
        self.assertEqual(cp["new_results"], "NEW: found x")
        # Verdict line not last: moved to the end.
        moved = report().replace("VERDICT: AGREE", "")
        moved = moved.replace(ANSWER, "VERDICT: AGREE\n" + ANSWER)
        self.assertEqual(self.assert_report_valid(normalize(moved))[1], "AGREE")
        # Missing END CHECKPOINT is closed; missing fields get explicit placeholders.
        unterminated = checkpoint().replace("END CHECKPOINT\n", "").replace("END CHECKPOINT", "")
        unterminated = unterminated.replace("token_cost: unavailable", "")
        cp, _ = self.assert_report_valid(normalize(unterminated + "\n" + ANSWER + "\nVERDICT: AGREE"))
        self.assertEqual(cp["token_cost"], "unavailable")

    def test_repair_never_invents_a_checkpoint_or_verdict(self):
        normalize = self.helper("normalize_report")
        self.assert_report_invalid(normalize(f"{ANSWER}\nVERDICT: AGREE"))
        self.assert_report_invalid(normalize(f"{checkpoint()}\n\n{ANSWER}"))

    def test_conflicting_verdict_lines_use_the_last_and_are_noted(self):
        normalize = self.helper("normalize_report")
        raw = report(body=f"VERDICT: AGREE\n{ANSWER}", verdict="DISAGREE").replace(
            "VERDICT: DISAGREE", "Verdict: DISAGREE")
        notes = []
        self.assertEqual(self.assert_report_valid(normalize(raw, notes))[1], "DISAGREE")
        self.assertTrue(any("conflicting" in note for note in notes))


class TerminalStreamTests(RunnerCase):
    def test_unicode_line_separators_inside_a_report_do_not_split_events(self):
        text = report(body="first\u2028second\u2029third\x85fourth")
        views, _observer, _monitor, _callback = self.claude_views(
            [assistant_event(text), terminal_event(result=text)])
        for index, stream in enumerate(views):
            with self.subTest(view=index):
                self.assertEqual(self.helper("claude_answer")(stream), ("", text))

    def claude_views(self, events):
        monitor, checkpoint_report = mock.Mock(), mock.Mock()
        observer = self.helper("stream_observer")(
            "Claude", monitor=monitor, checkpoint_report=checkpoint_report,
        )
        wire = "".join(json.dumps(event) + "\n" for event in events)
        for offset in range(0, len(wire), 31):
            observer("stdout", wire[offset:offset + 31])
        return (wire, observer.collected_stdout()), observer, monitor, checkpoint_report

    def test_tagged_success_cannot_complete_root_assistant_report(self):
        views, observer, monitor, callback = self.claude_views([
            assistant_event(report()),
            terminal_event(result=report(), parent_tool_use_id="child-agent"),
        ])
        for index, stream in enumerate(views):
            with self.subTest(view=index):
                with self.assertRaisesRegex(RuntimeError, "no successful completed report"):
                    self.helper("claude_answer")(stream)
        self.assertFalse(observer.terminal_error)
        monitor.observe.assert_called_once()
        callback.assert_called_once()

    def test_all_tagged_child_frames_are_ignored_without_checkpoint_credit(self):
        child = assistant_event(report())
        child["parent_tool_use_id"] = "child-agent"
        malformed = assistant_event(42)
        malformed["parent_tool_use_id"] = "child-agent"
        views, observer, monitor, callback = self.claude_views([
            child, malformed,
            terminal_event(result=report(), parent_tool_use_id="child-agent"),
            terminal_event(is_error=True, subtype="error_max_turns", parent_tool_use_id="child-agent"),
            {"type": "error", "parent_tool_use_id": "child-agent"},
        ])
        self.assertEqual(views[1], "")
        self.assertFalse(observer.terminal_error)
        monitor.observe.assert_not_called()
        callback.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, "no successful completed report"):
            self.helper("claude_answer")(views[0])

    def test_tagged_results_and_errors_cannot_replace_or_poison_root_completion(self):
        child_report = report(body="A child-only claim.", verdict="DISAGREE")
        for child in (
            terminal_event(result=child_report, parent_tool_use_id="child-agent"),
            terminal_event(is_error=True, subtype="error_max_turns", parent_tool_use_id="child-agent"),
            terminal_event(subtype="error_during_execution", parent_tool_use_id="child-agent"),
            {"type": "error", "parent_tool_use_id": "child-agent"},
        ):
            with self.subTest(child=child):
                views, observer, monitor, callback = self.claude_views([
                    child, assistant_event(report()), terminal_event(result=report()), child,
                ])
                for stream in views:
                    self.assertEqual(self.helper("claude_answer")(stream), ("", report()))
                self.assertFalse(observer.terminal_error)
                monitor.observe.assert_called_once()
                callback.assert_called_once()

    def test_root_error_remains_sticky_across_child_and_root_success(self):
        views, observer, _, _ = self.claude_views([
            assistant_event(report()), {"type": "error"},
            terminal_event(result=report(), parent_tool_use_id="child-agent"),
            terminal_event(result=report()),
        ])
        self.assertTrue(observer.terminal_error)
        for stream in views:
            with self.assertRaisesRegex(RuntimeError, "terminal failure"):
                self.helper("claude_answer")(stream)

    def test_empty_parent_tag_does_not_hide_root_completion(self):
        for tag in (None, ""):
            with self.subTest(tag=tag):
                message = assistant_event(report())
                message["parent_tool_use_id"] = tag
                views, observer, monitor, callback = self.claude_views([
                    message, terminal_event(result=report(), parent_tool_use_id=tag),
                ])
                for stream in views:
                    self.assertEqual(self.helper("claude_answer")(stream), ("", report()))
                self.assertFalse(observer.terminal_error)
                monitor.observe.assert_called_once()
                callback.assert_called_once()

    def test_many_image_events_do_not_consume_semantic_capture(self):
        monitor = mock.Mock()
        observer = self.helper("stream_observer")("Claude", monitor)
        image = {"type": "user", "message": {"content": [{"type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": "A" * 450000}}]}}
        wire = json.dumps(image) + "\n"
        for _ in range(6):
            for offset in range(0, len(wire), 65536):
                observer("stdout", wire[offset:offset + 65536])
        self.assertGreater(len(wire) * 6, self.runner.CAPTURE_MAX_BYTES)
        self.assertEqual(observer.collected_stdout(), "")
        monitor.observe.assert_not_called()
        for event in (assistant_event(report()), terminal_event(result=report())):
            observer("stdout", json.dumps(event) + "\n")
        _, answer = self.helper("claude_answer")(observer.collected_stdout())
        self.assertEqual(answer, report())
        self.assert_report_valid(answer)

    def test_single_image_larger_than_old_capture_limit_is_supported(self):
        observer = self.helper("stream_observer")("Claude")
        wire = json.dumps({"type": "user", "content": [{"type": "image",
            "source": {"type": "base64", "data": "A" * 3100000}}]}) + "\n"
        for offset in range(0, len(wire), 65536):
            observer("stdout", wire[offset:offset + 65536])
        self.assertEqual(observer.event_bytes, 0)
        self.assertEqual(observer.fragments, [])
        self.assertEqual(observer.collected_stdout(), "")

    def test_code_execution_and_mcp_payloads_do_not_consume_codex_capture(self):
        observer = self.helper("stream_observer")("Codex", session={})
        for kind in ("command_execution", "mcp_tool_call"):
            wire = json.dumps({"type": "item.completed", "item": {
                "type": kind, "result": {"image": "A" * 1100000}}}) + "\n"
            for offset in range(0, len(wire), 65536):
                observer("stdout", wire[offset:offset + 65536])
        self.assertEqual(observer.collected_stdout(), "")

    def test_superseded_reports_do_not_accumulate_in_memory(self):
        observer = self.helper("stream_observer")("Claude")
        for index in range(60):
            observer("stdout", json.dumps(assistant_event(str(index) + "x" * 39000)) + "\n")
        self.assertLess(len(observer.collected_stdout().encode()), 40000)
        self.assertIn("59", observer.collected_stdout())

    def test_thinking_and_tool_only_messages_preserve_last_text_without_crediting_it_again(self):
        monitor = mock.Mock()
        observer = self.helper("stream_observer")("Claude", monitor)
        for event in (assistant_event(report()),
                      {"type": "assistant", "message": {"content": [
                          {"type": "thinking", "thinking": "bounded diagnostic"}]}},
                      {"type": "assistant", "message": {"content": [
                          {"type": "tool_use", "name": "Read", "input": {}}]}},
                      terminal_event()):
            observer("stdout", json.dumps(event) + "\n")
        thinking, answer = self.helper("claude_answer")(observer.collected_stdout())
        self.assertEqual(thinking, "bounded diagnostic")
        self.assertEqual(answer, report())
        monitor.observe.assert_called_once()

    def test_malformed_text_is_not_erased_by_later_valid_report(self):
        observer = self.helper("stream_observer")("Claude")
        for event in (assistant_event(42), assistant_event(report()), terminal_event(result=report())):
            observer("stdout", json.dumps(event) + "\n")
        with self.assertRaisesRegex(RuntimeError, "terminal failure"):
            self.helper("claude_answer")(observer.collected_stdout())

    def test_single_event_guard_is_independent_of_report_capture(self):
        observer = self.helper("stream_observer")("Claude")
        with mock.patch.object(self.runner, "EVENT_MAX_BYTES", 4096):
            with self.assertRaisesRegex(RuntimeError, "individual JSON event"):
                observer("stdout", json.dumps({"type": "user", "data": "A" * 8192}) + "\n")

    def test_semantic_report_capture_guard_remains_enforced(self):
        observer = self.helper("stream_observer")("Claude")
        with self.assertRaisesRegex(RuntimeError, "semantic report capture"):
            observer("stdout", json.dumps(assistant_event("x" * 2100000)) + "\n")

    def test_terminal_error_remains_sticky_after_media_and_later_success(self):
        observer = self.helper("stream_observer")("Claude")
        events = [assistant_event(report()), terminal_event(is_error=True, subtype="error_max_turns"),
                  {"type": "user", "data": "A" * 1100000}, terminal_event(result=report())]
        for event in events:
            observer("stdout", json.dumps(event) + "\n")
        with self.assertRaisesRegex(RuntimeError, "terminal failure"):
            self.helper("claude_answer")(observer.collected_stdout())

    def extract(self, events, returncode=0):
        stream = "\n".join(json.dumps(event) for event in events) + "\n"
        with mock.patch.object(self.runner, "_run_streaming",
                               return_value=(returncode, stream, "")):
            return self.helper("run_claude")("offline fixture", 0, timeout=1)

    def test_successful_terminal_event_accepts_report(self):
        thinking, answer = self.extract([assistant_event(report()), terminal_event()])
        self.assertEqual(thinking, "")
        self.assertIn(ANSWER, answer)
        self.assertEqual(self.helper("verdict_of")(answer), "AGREE")

    def assert_literal_verdict_spaces(self, *, terminal_result):
        for verdict in ("AGREE", "DISAGREE"):
            for line in (f" VERDICT: {verdict}", f"VERDICT: {verdict} ",
                         f"\tVERDICT: {verdict}\t"):
                with self.subTest(terminal_result=terminal_result, line=line):
                    prefix = report(verdict=verdict).rsplit("\n", 1)[0]
                    literal = prefix + "\n" + line
                    events = (
                        [assistant_event(report()), terminal_event(result=literal + "\r\n")]
                        if terminal_result else
                        [assistant_event(literal + "\r\n"), terminal_event()]
                    )
                    _, extracted = self.extract(events)
                    self.assertEqual(extracted.rstrip("\r\n"), literal)
                    self.assertEqual(extracted.splitlines()[-1], line)
                    self.assertIsNone(self.helper("verdict_of")(extracted))
                    self.assert_report_invalid(extracted)

    def test_assistant_fallback_preserves_literal_verdict_spaces(self):
        self.assert_literal_verdict_spaces(terminal_result=False)

    def test_terminal_result_preserves_literal_verdict_spaces(self):
        self.assert_literal_verdict_spaces(terminal_result=True)

    def test_latest_completed_assistant_message_is_selected(self):
        first = report(body="Earlier incomplete result.", new_results="NONE")
        final = report(body=ANSWER, new_results="NEW: checked final counterexample")
        _, answer = self.extract([
            assistant_event(first), assistant_event(final), terminal_event(),
        ])
        self.assertEqual(answer, final)
        self.assertEqual(self.helper("checkpoint_of")(answer)["new_results"],
                         "NEW: checked final counterexample")

    def test_completed_terminal_result_takes_precedence_over_intermediate_report(self):
        final = report()
        _, answer = self.extract([
            assistant_event(report(body="Earlier position.", verdict="DISAGREE")),
            terminal_event(result=final),
        ])
        self.assertEqual(answer, final)

    def test_missing_terminal_completion_rejects_intermediate_agreement(self):
        with self.assertRaises((RuntimeError, ValueError)):
            self.extract([assistant_event(report())])

    def test_explicit_terminal_error_rejects_prior_valid_agreement(self):
        event = terminal_event(is_error=True, subtype="error_max_turns")
        with self.assertRaises((RuntimeError, ValueError)):
            self.extract([assistant_event(report()), event])

    def test_error_subtype_rejected_even_if_is_error_false(self):
        with self.assertRaises((RuntimeError, ValueError)):
            self.extract([assistant_event(report()),
                          terminal_event(subtype="error_during_execution")])

    def test_later_success_does_not_erase_explicit_terminal_error(self):
        with self.assertRaises((RuntimeError, ValueError)):
            self.extract([
                assistant_event(report()),
                terminal_event(is_error=True, subtype="error_max_turns"),
                terminal_event(),
            ])

    def test_nonboolean_terminal_error_flag_is_rejected(self):
        for value in ("false", "true", 0, 1, None):
            with self.subTest(value=value):
                with self.assertRaises((RuntimeError, ValueError)):
                    self.extract([assistant_event(report()),
                                  terminal_event(is_error=value)])

    def test_nonzero_exit_rejects_even_success_terminal_metadata(self):
        with self.assertRaises((RuntimeError, ValueError)):
            self.extract([assistant_event(report()), terminal_event()], returncode=3)

    def test_malformed_top_level_event_is_rejected_cleanly(self):
        with self.assertRaises((RuntimeError, ValueError)):
            self.extract([[], assistant_event(report()), terminal_event()])

    def test_nonstring_assistant_text_is_rejected_cleanly(self):
        event = {"type": "assistant", "message": {"content": [
            {"type": "text", "text": 42},
        ]}}
        with self.assertRaises((RuntimeError, ValueError)):
            self.extract([event, terminal_event()])


class CodexSessionTests(RunnerCase):
    ORIGINAL_ID = "11111111-1111-4111-8111-111111111111"
    CHANGED_ID = "22222222-2222-4222-8222-222222222222"

    def test_matching_resumed_thread_id_is_accepted_without_changing_state(self):
        session = {"id": self.ORIGINAL_ID, "started": True}
        original = dict(session)
        observer = self.helper("stream_observer")("Codex", session=session)
        event = json.dumps({"type": "thread.started", "thread_id": self.ORIGINAL_ID})
        observer("stdout", event + "\n")
        self.assertEqual(session, original)

    def test_changed_resumed_thread_id_is_rejected_before_crediting_progress(self):
        session = {"id": self.ORIGINAL_ID, "started": True}
        original = dict(session)
        monitor, checkpoint_report = mock.Mock(), mock.Mock()
        observer = self.helper("stream_observer")(
            "Codex", monitor=monitor, checkpoint_report=checkpoint_report, session=session,
        )
        event = json.dumps({"type": "thread.started", "thread_id": self.CHANGED_ID})
        observer("stdout", event[:17])
        observer("stdout", event[17:])
        self.assertEqual(session, original)
        later_report = json.dumps({"type": "item.completed", "item": {
            "type": "agent_message", "text": report(),
        }})
        with self.assertRaisesRegex(RuntimeError, "session"):
            observer("stdout", "\n" + later_report + "\n")
        self.assertEqual(session, original)
        monitor.observe.assert_not_called()
        checkpoint_report.assert_not_called()

    def test_run_codex_resume_rejects_changed_thread_id_with_otherwise_valid_report(self):
        session = {"id": self.ORIGINAL_ID}
        events = [
            {"type": "thread.started", "thread_id": self.CHANGED_ID},
            {"type": "item.completed", "item": {"type": "agent_message", "text": report()}},
            {"type": "turn.completed"},
        ]
        stream = "\n".join(json.dumps(event) for event in events) + "\n"

        def completed_stream(command, _environment, _timeout, **kwargs):
            output = Path(command[command.index("-o") + 1])
            output.write_text(report(), encoding="utf-8")
            kwargs["text_observer"]("stdout", stream)
            return 0, stream, ""

        with mock.patch.object(self.runner, "_run_streaming", side_effect=completed_stream) as run:
            with self.assertRaisesRegex(RuntimeError, "session"):
                self.helper("run_codex")("offline resumed fixture", session=session, timeout=1)
        command = run.call_args.args[0]
        self.assertEqual(command[:3], ["codex", "exec", "resume"])
        self.assertEqual(command[-2:], [self.ORIGINAL_ID, "-"])
        self.assertEqual(session, {"id": self.ORIGINAL_ID})


class CodexErrorEventTests(RunnerCase):
    SESSION = "11111111-1111-4111-8111-111111111111"
    STARTED = {"type": "thread.started", "thread_id": SESSION}
    MESSAGE = {"type": "item.completed", "item": {"type": "agent_message", "text": report()}}
    RETRY = {"type": "error", "message": "Reconnecting... 1/5"}

    def run_events(self, events, *, raw):
        stream = "\n".join(json.dumps(event) for event in events) + "\n"

        def completed_stream(command, _environment, _timeout, **kwargs):
            Path(command[command.index("-o") + 1]).write_text(report(), encoding="utf-8")
            kwargs["text_observer"]("stdout", stream)
            return 0, (stream if raw else ""), ""

        with mock.patch.object(self.runner, "_run_streaming", side_effect=completed_stream):
            return self.helper("run_codex")("offline fixture", session={}, timeout=1)

    def test_retried_error_does_not_fail_a_turn_that_then_completes(self):
        events = [self.STARTED, self.RETRY, self.MESSAGE, {"type": "turn.completed"}]
        for raw in (False, True):
            with self.subTest(raw=raw):
                self.assertEqual(self.run_events(events, raw=raw), report())

    def test_only_unresolved_provider_rejections_signal_unavailability(self):
        rejection = {"type": "error", "message": "Model is at capacity"}
        with self.assertRaises(self.runner.ProviderUnavailable):
            self.run_events([self.STARTED, rejection], raw=False)
        self.assertEqual(self.run_events([self.STARTED, rejection, self.MESSAGE,
                                         {"type": "turn.completed"}], raw=False), report())
        for error in (self.runner.InvalidReport("model not supported"),
                      FileNotFoundError(2, "no file", "/tmp/log.jsonl"),
                      self.runner.ProviderSignaled("signal"),
                      RuntimeError("two consecutive missed semantic checkpoint deadlines")):
            self.assertIsNone(self.runner.reader_unavailable(error, "Codex"))
        for detail in ("The model gpt-6.3-astra is not supported on this account",
                       "unsupported reasoning effort 'ultra'", "Not logged in", "quota exceeded"):
            error = self.runner.provider_exit_error("codex", 1, detail)
            self.assertTrue(self.runner.reader_unavailable(error, "Codex"), detail)

    def test_error_without_a_later_completion_is_terminal(self):
        for events in (
            [self.STARTED, self.MESSAGE, self.RETRY],
            [self.STARTED, self.MESSAGE, {"type": "turn.completed"}, self.RETRY],
        ):
            for raw in (False, True):
                with self.subTest(events=len(events), raw=raw):
                    with self.assertRaisesRegex(RuntimeError, "terminal failure|no successful"):
                        self.run_events(events, raw=raw)

    def test_turn_failed_is_terminal_even_if_a_completion_follows(self):
        events = [self.STARTED, self.MESSAGE, {"type": "turn.failed"}, {"type": "turn.completed"}]
        for raw in (False, True):
            with self.subTest(raw=raw):
                with self.assertRaisesRegex(RuntimeError, "terminal failure"):
                    self.run_events(events, raw=raw)


class ProviderControlTests(RunnerCase):
    def test_claude_always_disables_background_and_denies_agents_only_at_zero(self):
        for subagents in (0, 2):
            for think_budget in (0, 7000):
                with self.subTest(subagents=subagents, think_budget=think_budget):
                    stream = json.dumps(terminal_event(result=report())) + "\n"
                    with mock.patch.dict(os.environ, {"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "0"}), \
                            mock.patch.object(self.runner, "_run_streaming", return_value=(0, stream, "")) as run:
                        self.assertEqual(self.helper("run_claude")(
                            "offline fixture", think_budget, timeout=1, subagents=subagents,
                        ), ("", report()))
                    command, environment, _ = run.call_args.args
                    self.assertEqual(environment["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"], "1")
                    if subagents == 0:
                        self.assertEqual(command[command.index("--disallowedTools") + 1], "Agent,Task")
                    else:
                        self.assertNotIn("--disallowedTools", command)
                    self.assertEqual(command[command.index("--model") + 1], self.runner.CLAUDE_MODEL)
                    self.assertEqual(command[command.index("--effort") + 1], self.runner.CLAUDE_EFFORT)
                    self.assertEqual(run.call_args.kwargs["stdin_text"], "offline fixture")

    def test_codex_explicit_agent_feature_and_limits_for_fresh_and_resumed_calls(self):
        identity = CodexSessionTests.ORIGINAL_ID

        def completed_stream(command, _environment, _timeout, **kwargs):
            Path(command[command.index("-o") + 1]).write_text(report(), encoding="utf-8")
            events = [
                {"type": "thread.started", "thread_id": identity},
                {"type": "item.completed", "item": {"type": "agent_message", "text": report()}},
                {"type": "turn.completed"},
            ]
            for event in events:
                kwargs["text_observer"]("stdout", json.dumps(event) + "\n")
            return 0, "", ""

        for subagents in (0, 2):
            for resumed in (False, True):
                with self.subTest(subagents=subagents, resumed=resumed):
                    session = {"id": identity} if resumed else {}
                    with mock.patch.object(self.runner, "_run_streaming", side_effect=completed_stream) as run:
                        self.assertEqual(self.helper("run_codex")(
                            "offline fixture", session=session, timeout=1, subagents=subagents,
                        ), report())
                    command = run.call_args.args[0]
                    configs = [command[index + 1] for index, value in enumerate(command)
                               if value == "--config"]
                    enabled = "true" if subagents else "false"
                    self.assertIn("features.multi_agent=" + enabled, configs)
                    self.assertEqual(sum(value.startswith("features.multi_agent=") for value in configs), 1)
                    if subagents:
                        self.assertIn("agents.max_concurrent_threads_per_session=2", configs)
                        self.assertIn("agents.max_depth=1", configs)
                    else:
                        self.assertFalse(any(value.startswith("agents.") for value in configs))
                    self.assertEqual(command[command.index("--model") + 1], self.runner.CODEX_MODEL)
                    self.assertIn(f'model_reasoning_effort="{self.runner.CODEX_REASONING_EFFORT}"', configs)
                    self.assertEqual("resume" in command, resumed)
                    self.assertEqual(session["id"], identity)
                    self.assertEqual(run.call_args.kwargs["stdin_text"], "offline fixture")


class FixedDefaultsTests(RunnerCase):
    def test_defaults_match_latest_human_authorization(self):
        self.assertEqual(self.runner.DEFAULT_CLAUDE_MODEL, "claude-opus-5-5")
        self.assertEqual(getattr(self.runner, "DEFAULT_CODEX_MODEL", None), "gpt-6.2-sol")

    def test_default_time_limits_are_doubled(self):
        self.assertEqual(self.runner.CHECKPOINT_DEADLINE, 1800)
        self.assertEqual(self.runner.CLAUDE_REPORT_DEADLINE, 600)
        self.assertEqual(self.runner.CLAUDE_MAX_CONSECUTIVE_MISSES, 5)
        self.assertEqual(self.runner.CLAUDE_TURN_TIMEOUT, 3600)
        self.assertEqual(self.runner.CODEX_TIMEOUT, 3600)
        self.assertEqual(self.runner.CLAUDE_RECOVERY_TIMEOUT, 600)
        self.assertEqual(self.helper("CheckpointMonitor")().interval, 1800)

    def test_effort_override_is_recorded_separately_from_model_provenance(self):
        with mock.patch.dict(os.environ, {"CONSENSUS_CODEX_REASONING_EFFORT": "low"}, clear=True), \
                mock.patch.object(self.runner, "CLAUDE_MODEL", "claude-opus-5-5"), \
                mock.patch.object(self.runner, "CODEX_MODEL", "gpt-6.2-sol"), \
                mock.patch.object(self.runner, "CLAUDE_EFFORT", "xhigh"), \
                mock.patch.object(self.runner, "CODEX_REASONING_EFFORT", "low"):
            models = self.helper("resolve_models")()["models"]
        self.assertEqual(models["openai"]["source"], "skill default: gpt-6.2-sol")
        self.assertEqual(models["openai"]["effort_source"], "explicit CONSENSUS effort override")
        self.assertEqual(models["claude"]["effort_source"], "skill default: xhigh")

    def test_prompts_state_configured_intervals(self):
        build = self.helper("build_prompt")
        prompt = build("Claude", "Codex", "Check the claim.", [], True)
        self.assertIn("every 10 minutes", prompt)
        self.assertIn("at least every 30 minutes of active work", prompt)
        self.assertNotIn("15 minutes", prompt)
        self.assertNotIn("five-minute", prompt)
        with mock.patch.object(self.runner, "CHECKPOINT_DEADLINE", 90), \
                mock.patch.object(self.runner, "CLAUDE_REPORT_DEADLINE", 45), \
                mock.patch.object(self.runner, "SUBAGENTS", 2):
            prompt = build("Codex", "Claude", "Check the claim.", [], True)
        self.assertIn("every 45 seconds", prompt)
        self.assertIn("at least every 90 seconds of active work", prompt)
        self.assertIn("checkpoint deadline (90 seconds)", prompt)

    def test_default_resolution_is_fixed_xhigh_without_documentation_fetch(self):
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(self.runner, "CLAUDE_MODEL", "claude-opus-5-5"), \
                mock.patch.object(self.runner, "CODEX_MODEL", "gpt-6.2-sol"), \
                mock.patch.object(self.runner, "CLAUDE_EFFORT", "xhigh"), \
                mock.patch.object(self.runner, "CODEX_REASONING_EFFORT", "xhigh"), \
                mock.patch.object(self.runner, "read_model_doc",
                                  side_effect=AssertionError("default discovery is forbidden")):
            selection = self.helper("resolve_models")()
        for provider, expected in (("claude", "claude-opus-5-5"),
                                   ("openai", "gpt-6.2-sol")):
            with self.subTest(provider=provider):
                selected = selection["models"][provider]
                self.assertEqual(selected["model"], expected)
                self.assertEqual(selected["effort"], "xhigh")
                self.assertTrue(selected.get("source"))
                source = selected["source"].lower()
                self.assertNotIn("https://", source)
                self.assertNotIn("resolved metadata", source)
                self.assertNotIn("explicit consensus model override", source)
        self.assertTrue(selection.get("resolved_at"))

    def test_default_efforts_are_xhigh_in_clean_environment(self):
        module = types.ModuleType("consensus_clean_defaults")
        module.__file__ = str(RUNNER)
        with mock.patch.dict(os.environ, {}, clear=True):
            exec(compile(RUNNER.read_bytes(), str(RUNNER), "exec"), module.__dict__)
        self.assertEqual(module.CLAUDE_MODEL, "claude-opus-5-5")
        self.assertEqual(module.CODEX_MODEL, "gpt-6.2-sol")
        self.assertEqual(module.CLAUDE_EFFORT, "xhigh")
        self.assertEqual(module.CODEX_REASONING_EFFORT, "xhigh")

    def test_explicit_overrides_preserve_ids_efforts_and_local_provenance(self):
        environment = {
            "CONSENSUS_CLAUDE_MODEL": "claude-explicit-test",
            "CONSENSUS_CODEX_MODEL": "gpt-explicit-test",
            "CONSENSUS_CLAUDE_EFFORT": "high",
            "CONSENSUS_CODEX_REASONING_EFFORT": "high",
        }
        with mock.patch.dict(os.environ, environment, clear=True), \
                mock.patch.object(self.runner, "CLAUDE_MODEL", "claude-explicit-test"), \
                mock.patch.object(self.runner, "CODEX_MODEL", "gpt-explicit-test"), \
                mock.patch.object(self.runner, "CLAUDE_EFFORT", "high"), \
                mock.patch.object(self.runner, "CODEX_REASONING_EFFORT", "high"), \
                mock.patch.object(self.runner, "read_model_doc",
                                  side_effect=AssertionError("override discovery is forbidden")):
            selection = self.helper("resolve_models")()
        for provider, expected in (("claude", "claude-explicit-test"),
                                   ("openai", "gpt-explicit-test")):
            with self.subTest(provider=provider):
                selected = selection["models"][provider]
                self.assertEqual(selected["model"], expected)
                self.assertEqual(selected["effort"], "high")
                self.assertIn("override", selected["source"].lower())


class SymmetricProtocolTests(RunnerCase):
    def test_both_model_prompts_require_six_fields_and_canonical_progress(self):
        for me, other in (("Claude", "Codex"), ("Codex", "Claude")):
            with self.subTest(model=me):
                prompt = self.helper("build_prompt")(
                    me, other, "Check the claim.", [], True,
                )
                for field in FIELDS:
                    self.assertIn(field + ":", prompt)
                self.assertIn("NEW:", prompt)
                self.assertIn("NONE", prompt)
                self.assertNotIn("Claude checkpoint format:", prompt)

    def test_resumed_prompt_sends_only_new_turns_and_no_documents(self):
        build = self.helper("build_prompt")
        turns = [{"who": "Claude", "text": "CLAUDE-ONE"}, {"who": "Codex", "text": "CODEX-ONE"},
                 {"who": "Claude", "text": "CLAUDE-TWO"}]
        context = "REFERENCE DOCUMENT(S) UNDER DISCUSSION\nDOCUMENT-BODY\n\n"
        first = build("Codex", "Claude", "Q?", turns[:1], False, context)
        self.assertIn("DOCUMENT-BODY", first)
        self.assertIn("CLAUDE-ONE", first)
        resumed = build("Codex", "Claude", "Q?", turns, False, context, resumed=True,
                        context_paths=("/abs/paper.txt",))
        for absent in ("DOCUMENT-BODY", "CLAUDE-ONE", "CODEX-ONE"):
            self.assertNotIn(absent, resumed)
        for present in ("CLAUDE-TWO", "/abs/paper.txt", "Q?", "VERDICT: AGREE",
                        "write longer material to a project file"):
            self.assertIn(present, resumed)
        for field in FIELDS:
            self.assertIn(field + ":", resumed)

    def test_recovery_prompt_withdraws_subagents_tools_and_new_files(self):
        build = self.helper("build_prompt")
        with mock.patch.object(self.runner, "SUBAGENTS", 2):
            research = build("Claude", "Codex", "Q?", [], True)
            recovery = build("Claude", "Codex", "Q?", [{"who": "Codex", "text": "PEER-TEXT"}],
                             False, "DOCUMENT-BODY", recovery=True,
                             context_paths=("/abs/paper.txt",))
        self.assertIn("- Sub-agents:", research)
        self.assertIn("write longer material to a project file", research)
        for absent in ("- Sub-agents:", "to a project file", "All ordinary tools remain allowed",
                       "DOCUMENT-BODY", "PEER-TEXT", "/abs/paper.txt", "Re-read"):
            self.assertNotIn(absent, recovery)
        for present in ("EXTERNAL RECOVERY TRANCHE", "do not create new files",
                        "delegate your role to a sub-agent", "invoke no tools", "Q?"):
            self.assertIn(present, recovery)
        for field in FIELDS:
            self.assertIn(field + ":", recovery)

    def test_synthesis_prompts_show_the_literal_checkpoint_block(self):
        build_synth = self.helper("build_synthesis_prompt")
        for recovery in (False, True):
            with self.subTest(recovery=recovery):
                prompt = build_synth(
                    "Q?", transcript="TRANSCRIPT-BODY", context="CTX-BODY",
                    recovery=recovery, danger_pass=True, cold_reader=True,
                    has_context=False,
                )
                self.assertIn("\nCHECKPOINT\n", prompt)
                self.assertIn("\nEND CHECKPOINT\n", prompt)
                for field in FIELDS:
                    self.assertIn("\n" + field + ": ", prompt)
                self.assertIn("FINAL AGREED ANSWER:", prompt)
                self.assertTrue(prompt.endswith("VERDICT: AGREE alone on the last line."))
                self.assertEqual("TRANSCRIPT-BODY" in prompt, not recovery)
                self.assertEqual("in a project file" in prompt, not recovery)
                self.assertEqual("do not create new files" in prompt, recovery)
                self.assertEqual("invoke no tools" in prompt, recovery)
                self.assertNotIn("SHA-256", prompt)
                if not recovery:
                    self.assertLess(prompt.index("QUESTION:\nQ?"), prompt.index("DEBATE TRANSCRIPT:"))
                    self.assertLess(prompt.index("FINAL AGREED ANSWER:"), prompt.index("DEBATE TRANSCRIPT:"))
                    self.assertLess(prompt.index("DEBATE TRANSCRIPT:"), prompt.index("CTX-BODY"))
                    self.assertIn(self.runner.UNTRUSTED_CONTEXT_BEGIN, prompt)
                    self.assertIn(self.runner.UNTRUSTED_CONTEXT_END, prompt)

    def test_missing_checkpoint_cannot_converge_for_either_participant(self):
        for missing in ("Claude", "Codex"):
            with self.subTest(model=missing):
                progress = self.root / f"{missing}.progress.md"
                save = self.root / f"{missing}.md"
                claude = report() if missing != "Claude" else f"{ANSWER}\nVERDICT: AGREE"
                codex = report() if missing != "Codex" else f"{ANSWER}\nVERDICT: AGREE"
                selection = {
                    "resolved_at": "2026-10-07T00:00:00",
                    "selection_policy": "human-authorized fixed defaults",
                    "models": {
                        "claude": {"model": "claude-opus-5-5", "effort": "xhigh",
                                   "source": "fixed skill default"},
                        "openai": {"model": "gpt-6.2-sol", "effort": "xhigh",
                                   "source": "fixed skill default"},
                    },
                }
                output, errors = io.StringIO(), io.StringIO()
                argv = [str(RUNNER), "--quiet", "--max-rounds", "1",
                        "--no-synthesize", "--save", str(save),
                        "--progress", str(progress), "offline fixture"]
                with ExitStack() as stack:
                    stack.enter_context(mock.patch.object(sys, "argv", argv))
                    stack.enter_context(mock.patch.object(self.runner.shutil, "which",
                                                         side_effect=lambda name: f"/fake/{name}"))
                    stack.enter_context(mock.patch.object(self.runner, "resolve_models",
                                                         return_value=selection))
                    stack.enter_context(mock.patch.object(self.runner, "run_claude",
                                                         return_value=("", claude)))
                    stack.enter_context(mock.patch.object(self.runner, "run_codex",
                                                         return_value=codex))
                    stack.enter_context(redirect_stdout(output))
                    stack.enter_context(redirect_stderr(errors))
                    try:
                        self.helper("main")()
                    except SystemExit as error:
                        self.assertNotEqual(error.code, 0)
                self.assertNotIn("CONSENSUS REACHED", output.getvalue())
                if save.exists():
                    self.assertNotIn("CONSENSUS REACHED", save.read_text())


class CheckpointMonitorTests(RunnerCase):
    def test_identical_checkpoints_in_distinct_completed_messages_are_observed(self):
        clock = [0.0]
        monitor = self.monitor(clock)
        observe = self.helper("stream_observer")("Claude", monitor)
        for index in (1, 2):
            clock[0] += 900
            monitor.tick()
            self.assertEqual(monitor.misses, 1)
            event = assistant_event(checkpoint("NONE"))
            event["message"]["id"] = "message-" + str(index)
            observe("stdout", json.dumps(event) + "\n")
            self.assertEqual(monitor.misses, 0)

    def test_late_checkpoint_cannot_resurrect_two_miss_stop(self):
        clock = [0.0]
        monitor = self.monitor(clock)
        clock[0] = 1800.0
        with self.assertRaises(RuntimeError):
            monitor.tick()
        monitor.observe(self.helper("checkpoint_of")(checkpoint()))
        self.assertEqual(monitor.misses, 2)
        clock[0] = 1801.0
        with self.assertRaises(RuntimeError):
            monitor.tick()

    def monitor(self, clock):
        self.guards.enter_context(mock.patch.object(self.runner.time, "monotonic",
                                                   side_effect=lambda: clock[0]))
        monitor = self.helper("CheckpointMonitor")(interval=900)
        monitor.tick()
        return monitor

    def test_default_interval_follows_the_configured_deadline(self):
        with mock.patch.object(self.runner, "CHECKPOINT_DEADLINE", 77):
            self.assertEqual(self.helper("CheckpointMonitor")().interval, 77)

    def test_reserve_guarantees_a_recovery_window_but_keeps_the_miss_count(self):
        monitor = self.helper("CheckpointMonitor")(interval=100)
        monitor.tick(0)
        monitor.tick(190)
        self.assertEqual(monitor.misses, 1)  # ten seconds left before the second miss
        monitor.reserve(60)
        monitor.tick(249)
        self.assertEqual(monitor.misses, 1)
        with self.assertRaises(RuntimeError):
            monitor.tick(251)
        monitor.reserve(1000)  # a latched stop is never reopened
        with self.assertRaises(RuntimeError):
            monitor.tick(252)
        fresh = self.helper("CheckpointMonitor")(interval=100)
        fresh.reserve(10)  # never shortens the time already available
        self.assertEqual(fresh.remaining, 100)

    def test_one_missed_deadline_is_not_terminal(self):
        clock = [0.0]
        monitor = self.monitor(clock)
        clock[0] = 900.0
        monitor.tick()
        self.assertEqual(monitor.misses, 1)

    def test_two_consecutive_missed_deadlines_are_terminal(self):
        clock = [0.0]
        monitor = self.monitor(clock)
        clock[0] = 900.0
        monitor.tick()
        clock[0] = 1800.0
        with self.assertRaisesRegex(RuntimeError, "checkpoint|semantic"):
            monitor.tick()

    def test_arbitrary_stream_activity_does_not_satisfy_checkpoint_deadline(self):
        clock = [0.0]
        monitor = self.monitor(clock)
        clock[0] = 899.0
        monitor.observe(self.helper("checkpoint_of")("stdout status: still working"))
        clock[0] = 900.0
        monitor.tick()
        clock[0] = 1799.0
        monitor.observe(self.helper("checkpoint_of")("stderr heartbeat"))
        clock[0] = 1800.0
        with self.assertRaisesRegex(RuntimeError, "checkpoint|semantic"):
            monitor.tick()

    def test_valid_checkpoint_resets_consecutive_missed_deadlines(self):
        clock = [0.0]
        monitor = self.monitor(clock)
        clock[0] = 900.0
        monitor.tick()
        clock[0] = 901.0
        monitor.tick()
        monitor.observe(self.helper("checkpoint_of")(checkpoint()))
        clock[0] = 1801.0
        monitor.tick()
        self.assertEqual(monitor.misses, 1)
        clock[0] = 2701.0
        with self.assertRaisesRegex(RuntimeError, "checkpoint|semantic"):
            monitor.tick()

    def test_time_while_participant_paused_does_not_count_as_missed_deadlines(self):
        clock = [0.0]
        monitor = self.monitor(clock)
        clock[0] = 900.0
        monitor.pause()
        self.assertEqual(monitor.misses, 1)
        clock[0] = 9000.0
        monitor.tick()
        self.assertEqual(monitor.misses, 1)
        clock[0] = 9900.0
        with self.assertRaisesRegex(RuntimeError, "checkpoint|semantic"):
            monitor.tick()

    def test_invalid_checkpoint_does_not_reset_deadlines(self):
        clock = [0.0]
        monitor = self.monitor(clock)
        clock[0] = 900.0
        monitor.tick()
        clock[0] = 901.0
        monitor.observe(self.helper("checkpoint_of")(checkpoint("uncategorized progress")))
        clock[0] = 1800.0
        with self.assertRaisesRegex(RuntimeError, "checkpoint|semantic"):
            monitor.tick()


class ShutdownLatchTests(RunnerCase):
    """Termination signals latch a stop; they never raise asynchronously."""

    def setUp(self):
        super().setUp()
        self.helper("shutdown_requested")
        handlers = {s: signal.getsignal(s) for s in self.runner.TERMINATION_SIGNALS}

        def restore_handlers():
            for s, handler in handlers.items():
                signal.signal(s, handler)
        self.addCleanup(restore_handlers)

    def test_completion_rejects_preboundary_signals_without_clearing_stop(self):
        for signum in self.runner.TERMINATION_SIGNALS:
            with self.subTest(signum=signum):
                self.runner._SHUTDOWN.update({"requested": False, "signal": None, "completed": False})
                self.runner._latch_shutdown(signum)
                with self.assertRaises(self.runner.ShutdownRequested):
                    self.helper("seal_completion")()
                self.assertFalse(self.runner._SHUTDOWN["completed"])
                self.assertTrue(self.runner.shutdown_requested())
                self.assertEqual(self.runner._SHUTDOWN["signal"], signum)
                self.runner._latch_shutdown(signal.SIGTERM)
                self.assertEqual(self.runner._SHUTDOWN["signal"], signum)

    def test_sealed_completion_ignores_all_later_stop_signals(self):
        self.helper("seal_completion")()
        expected = dict(self.runner._SHUTDOWN)
        self.assertTrue(expected["completed"])
        for signum in self.runner.TERMINATION_SIGNALS:
            self.runner._latch_shutdown(signum)
            self.assertEqual(self.runner._SHUTDOWN, expected)
        self.assertFalse(self.runner.shutdown_requested())
        self.runner.check_shutdown()

    def test_completion_boundary_is_set_before_checking_pending_shutdown(self):
        real_check = self.helper("check_shutdown")

        def check_at_boundary():
            self.assertTrue(self.runner._SHUTDOWN["completed"])
            self.runner._latch_shutdown(signal.SIGTERM)
            real_check()

        with mock.patch.object(self.runner, "check_shutdown", side_effect=check_at_boundary) as check:
            self.helper("seal_completion")()
        check.assert_called_once_with()
        self.assertTrue(self.runner._SHUTDOWN["completed"])
        self.assertFalse(self.runner.shutdown_requested())

    def test_rejected_completion_restores_preboundary_signal_latching(self):
        with mock.patch.object(self.runner, "check_shutdown", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.helper("seal_completion")()
        self.assertFalse(self.runner._SHUTDOWN["completed"])
        self.runner._latch_shutdown(signal.SIGHUP)
        self.assertTrue(self.runner.shutdown_requested())
        self.assertEqual(self.runner._SHUTDOWN["signal"], signal.SIGHUP)

    def test_installed_handler_latches_without_raising(self):
        self.helper("install_shutdown_handlers")()
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(0.05)  # the handler runs at the next bytecode boundary
        self.assertTrue(self.runner.shutdown_requested())
        self.assertEqual(self.runner._SHUTDOWN["signal"], signal.SIGTERM)
        with self.assertRaises(KeyboardInterrupt) as raised:
            self.runner.check_shutdown()
        self.assertIsInstance(raised.exception, self.runner.ShutdownRequested)

    def test_signal_during_deferred_cleanup_is_latched_not_dropped(self):
        calls = []

        def original(*_):
            calls.append("original")
        signal.signal(signal.SIGTERM, original)
        with self.helper("deferred_interrupts")():
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(0.05)
        self.assertEqual(calls, [], "cleanup must not run the interrupting handler")
        self.assertTrue(self.runner.shutdown_requested())
        self.assertIs(signal.getsignal(signal.SIGTERM), original)

    def test_inherited_ignored_signals_stay_ignored(self):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)  # as under nohup
        self.helper("install_shutdown_handlers")()
        self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)
        self.assertIs(signal.getsignal(signal.SIGTERM), self.runner._latch_shutdown)
        with self.helper("deferred_interrupts")():
            self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)
            os.kill(os.getpid(), signal.SIGHUP)
            time.sleep(0.05)
        self.assertFalse(self.runner.shutdown_requested())
        self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)

    def test_provider_exit_error_carries_a_bounded_stderr_tail(self):
        exit_error = self.helper("provider_exit_error")
        error = str(exit_error("claude", 1, "x" * 5000 + "\nerror: model is not available\n"))
        self.assertTrue(error.startswith("claude exited with status 1: "))
        self.assertTrue(error.endswith("error: model is not available"))
        self.assertLess(len(error), 400)
        self.assertEqual(str(exit_error("codex", 2)), "codex exited with status 2")
        self.assertNotIn("detail", str(exit_error("claude", -signal.SIGTERM, "detail")))

    def test_streaming_refuses_to_spawn_after_stop(self):
        # setUp turns any Popen into an AssertionError, so reaching it fails.
        self.runner._latch_shutdown(signal.SIGTERM)
        with self.assertRaises(self.runner.ShutdownRequested):
            self.runner._run_streaming(["claude", "-p"], {}, 5)

    def test_signaled_provider_exit_codes_are_classified(self):
        exit_error = self.helper("provider_exit_error")
        signaled = self.runner.ProviderSignaled
        for code in (-signal.SIGTERM, -signal.SIGKILL, 128 + signal.SIGTERM,
                     128 + signal.SIGINT, 128 + signal.SIGHUP):
            self.assertIsInstance(exit_error("claude", code), signaled, code)
        for code in (1, 2, 3, 127):
            error = exit_error("codex", code)
            self.assertIsInstance(error, RuntimeError)
            self.assertNotIsInstance(error, signaled, code)
            self.assertIn("codex exited with status", str(error))

    def test_termination_pending_waits_briefly_only_for_signaled_providers(self):
        pending = self.helper("termination_pending")
        with mock.patch.object(self.runner, "PROVIDER_SIGNAL_GRACE", 0.1):
            started = time.monotonic()
            self.assertFalse(pending(RuntimeError("claude exited with status 1")))
            self.assertLess(time.monotonic() - started, 0.05)
            self.assertFalse(pending(self.runner.ProviderSignaled("claude exited")))
            self.assertGreaterEqual(time.monotonic() - started, 0.1)
            # The runner's own signal arriving inside the grace window counts.
            timer = threading.Timer(0.02, self.runner._latch_shutdown, (signal.SIGTERM,))
            self.addCleanup(timer.cancel)
            timer.start()
            self.assertTrue(pending(self.runner.ProviderSignaled("claude exited")))
            self.assertTrue(pending(ValueError("invalid report")))


class GeminiStreamTests(RunnerCase):
    def test_incremental_text_deltas_assemble_and_observe_checkpoints(self):
        seen = []
        session = {"id": None}
        observer = self.helper("stream_observer")("Gemini", checkpoint_report=seen.append, session=session)
        cid = "00000000-0000-4000-8000-000000000099"
        body = report()
        mid = len(body) // 2
        for event in (
            {"event": "init", "conversation_id": cid, "init": {"tools": []}},
            {"event": "step_update", "step_update": {
                "conversation_id": cid, "step_index": 2, "state": "ACTIVE",
                "step_type": "agent_response", "text_delta": body[:mid],
            }},
            {"event": "step_update", "step_update": {
                "conversation_id": cid, "step_index": 2, "state": "DONE",
                "step_type": "agent_response", "text_delta": body[mid:],
            }},
            {"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": body}},
        ):
            observer("stdout", json.dumps(event) + "\n")
        self.assertEqual(session["id"], cid)
        self.assertEqual(len(seen), 1)
        self.assertEqual(self.helper("gemini_answer")(observer.collected_stdout()), body)

    def test_subagent_info_steps_are_ignored_for_checkpoints_and_reports(self):
        seen = []
        observer = self.helper("stream_observer")("Gemini", checkpoint_report=seen.append)
        parent = report()
        leak = checkpoint("NEW: CHILD-LEAK") + "\nCHILD-LEAK\nVERDICT: DISAGREE"
        for event in (
            {"event": "step_update", "step_update": {
                "step_index": 1, "state": "DONE", "step_type": "agent_response",
                "text_delta": leak, "subagent_info": {"subagents": [{"role": "child"}]},
            }},
            {"event": "step_update", "step_update": {
                "step_index": 2, "state": "DONE", "step_type": "agent_response",
                "text_delta": parent,
            }},
            {"event": "result", "result": {"status": "SUCCESS", "response": ""}},
        ):
            observer("stdout", json.dumps(event) + "\n")
        self.assertTrue(seen)
        self.assertTrue(all("CHILD-LEAK" not in cp["new_results"] for cp in seen))
        self.assertEqual(self.helper("gemini_answer")(observer.collected_stdout()), parent)

    def test_changed_conversation_id_is_rejected(self):
        session = {"id": "00000000-0000-4000-8000-000000000010"}
        observer = self.helper("stream_observer")("Gemini", session=session)
        with self.assertRaisesRegex(RuntimeError, "changed its stable research session"):
            observer("stdout", json.dumps({
                "event": "init", "conversation_id": "00000000-0000-4000-8000-000000000011",
            }) + "\n")

    def test_non_success_terminal_statuses_are_rejected(self):
        for status in ("ERROR", "CANCELED", "INTERRUPTED", "INVALID", "WAITING", "RUNNING"):
            with self.subTest(status=status):
                observer = self.helper("stream_observer")("Gemini")
                observer("stdout", json.dumps({
                    "event": "result",
                    "result": {"status": status, "response": report(), "error": "boom"},
                }) + "\n")
                with self.assertRaisesRegex(RuntimeError, "terminal failure"):
                    self.helper("gemini_answer")(observer.collected_stdout())

    def test_unicode_line_separators_in_gemini_report_are_preserved(self):
        body = report(body="Line\u2028break\u2029next\x85end.")
        observer = self.helper("stream_observer")("Gemini")
        observer("stdout", json.dumps({
            "event": "result", "result": {"status": "SUCCESS", "response": body},
        }, ensure_ascii=False) + "\n")
        self.assertEqual(self.helper("gemini_answer")(observer.collected_stdout()), body)

    def test_run_gemini_passes_effort_only_on_explicit_override(self):
        calls = []

        def fake_stream(cmd, env, timeout, **kwargs):
            calls.append((cmd, kwargs.get("stdin_text")))
            obs = kwargs["text_observer"]
            cid = "00000000-0000-4000-8000-000000000077"
            obs("stdout", json.dumps({"event": "init", "conversation_id": cid}) + "\n")
            obs("stdout", json.dumps({"event": "result", "result": {
                "conversation_id": cid, "status": "SUCCESS", "response": report(),
            }}) + "\n")
            return 0, "", ""

        with mock.patch.object(self.runner, "_run_streaming", side_effect=fake_stream):
            with mock.patch.object(self.runner, "GEMINI_EFFORT_EXPLICIT", False):
                session = {"id": None}
                self.helper("run_gemini")("prompt 1", session=session)
                self.helper("run_gemini")("prompt 2", session=session)
            with mock.patch.object(self.runner, "GEMINI_EFFORT_EXPLICIT", True), \
                    mock.patch.object(self.runner, "GEMINI_EFFORT", "high"):
                self.helper("run_gemini")("prompt 3", session={"id": None})
        self.assertNotIn("--effort", calls[0][0])
        self.assertNotIn("--conversation", calls[0][0])
        self.assertEqual(json.loads(calls[0][1])["message"]["content"], "prompt 1")
        self.assertIn("--conversation", calls[1][0])
        self.assertEqual(calls[2][0][calls[2][0].index("--effort") + 1], "high")


class MultiParticipantAndPromptingTests(RunnerCase):
    def test_gemini_and_per_turn_claude_thinking_defaults(self):
        self.assertEqual(self.runner.DEFAULT_GEMINI_MODEL, "gemini-4-neon-xhigh")
        self.assertEqual(self.runner.CLAUDE_TRANCHE_THINK, 42000)
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(self.runner, "GEMINI_MODEL", "gemini-4-neon-xhigh"), \
                mock.patch.object(self.runner, "GEMINI_EFFORT", "xhigh"):
            models = self.helper("resolve_models")()["models"]
        self.assertEqual(models["gemini"]["model"], "gemini-4-neon-xhigh")
        self.assertEqual(models["gemini"]["effort"], "xhigh")
        self.assertEqual(models["gemini"]["source"], "skill default: gemini-4-neon-xhigh")

    def test_parse_participants_spec_supports_two_three_aliases_and_overrides(self):
        parse = self.helper("parse_participants_spec")
        self.assertEqual(parse("claude,codex"), (["Claude", "Codex"], {}))
        self.assertEqual(parse("claude,openai,agy"), (["Claude", "Codex", "Gemini"], {}))
        self.assertEqual(
            parse("codex:gpt-6.2-astra:high,gemini:gemini-4-neon-high"),
            (["Codex", "Gemini"], {
                "Codex": {"model": "gpt-6.2-astra", "effort": "high"},
                "Gemini": {"model": "gemini-4-neon-high"},
            }),
        )
        for bad in ("", "claude", "claude,claude", "claude,codex,gemini,claude", "claude,unknown"):
            with self.subTest(spec=bad):
                with self.assertRaises(ValueError):
                    parse(bad)

    def test_interactive_prompt_selects_authenticated_models_and_overrides(self):
        prompt_fn = self.helper("prompt_user_for_participants")
        subs = {
            "providers": {
                "claude": {"participant": "Claude", "available": True, "auth_detail": "max",
                           "default_model": "claude-opus-5-5", "default_effort": "xhigh"},
                "codex": {"participant": "Codex", "available": True, "auth_detail": "ChatGPT",
                          "default_model": "gpt-6.2-sol", "default_effort": "xhigh"},
                "gemini": {"participant": "Gemini", "available": True, "auth_detail": "90% left",
                           "default_model": "gemini-4-neon-xhigh", "default_effort": "xhigh"},
            }
        }
        answers = iter(["1,2,3", "gemini=gemini-4-neon-high:high"])
        buf = io.StringIO()
        chosen, overrides = prompt_fn(subs, input_fn=lambda: next(answers), output=buf)
        self.assertEqual(chosen, ["Claude", "Codex", "Gemini"])
        self.assertEqual(overrides, {"Gemini": {"model": "gemini-4-neon-high", "effort": "high"}})

        # Rejects unavailable provider.
        subs_two = {
            "providers": {
                "claude": subs["providers"]["claude"],
                "codex": subs["providers"]["codex"],
                "gemini": dict(subs["providers"]["gemini"], available=False, auth_detail="not logged in"),
            }
        }
        bad_answers = iter(["claude,gemini", ""])
        with self.assertRaisesRegex(ValueError, "active subscription"):
            prompt_fn(subs_two, input_fn=lambda: next(bad_answers), output=io.StringIO())

        # Fails cleanly when fewer than 2 subscriptions exist.
        subs_one = {
            "providers": {
                "claude": subs["providers"]["claude"],
                "codex": dict(subs["providers"]["codex"], available=False),
                "gemini": dict(subs["providers"]["gemini"], available=False),
            }
        }
        with self.assertRaisesRegex(ValueError, "at least 2"):
            prompt_fn(subs_one, input_fn=lambda: "1,2", output=io.StringIO())

    def test_three_model_prompt_lists_both_peers_and_resumes_from_own_last_turn(self):
        build = self.helper("build_prompt")
        turns = [
            {"who": "Claude", "text": "C1"},
            {"who": "Codex", "text": "X1"},
            {"who": "Gemini", "text": "G1"},
        ]
        resumed = build(
            "Claude", ["Codex", "Gemini"], "Q?", turns, False, "DOC",
            resumed=True, participants=["Claude", "Codex", "Gemini"],
        )
        self.assertIn("one of three AI systems (Claude)", resumed)
        self.assertIn("Codex and Gemini", resumed)
        self.assertIn("three adjacent completed no-progress", resumed)
        self.assertNotIn("C1", resumed)
        self.assertIn("X1", resumed)
        self.assertIn("G1", resumed)


class AuditRepairHardeningTests(RunnerCase):
    def test_context_limit_applies_before_launch_and_on_recheck(self):
        path = self.root / "limit.txt"
        path.write_bytes(b"abcd")
        for method in ("read_context_file", "hash_regular_file"):
            with self.subTest(method=method):
                self.helper(method)(path, max_bytes=4)
                with self.assertRaisesRegex(ValueError, "exceeds maximum size"):
                    self.helper(method)(path, max_bytes=3)

    def test_final_transcript_write_failure_is_reported_and_progress_survives(self):
        save, progress = self.root / "out.md", self.root / "progress.md"
        argv = [str(RUNNER), "--participants", "claude,codex", "--no-synthesize",
                "--save", str(save), "--progress", str(progress), "offline fixture"]
        real_write = self.runner.atomic_write
        def fail_at_publication(path, content, **kwargs):
            if "## Outcome\nCONSENSUS REACHED" in content:
                raise OSError("test write failure")
            return real_write(path, content, **kwargs)
        errors = io.StringIO()
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(sys, "argv", argv))
            stack.enter_context(mock.patch.object(self.runner, "install_shutdown_handlers"))
            stack.enter_context(mock.patch.object(self.runner.shutil, "which", return_value="/fake"))
            stack.enter_context(mock.patch.object(self.runner, "run_claude", return_value=("", report())))
            stack.enter_context(mock.patch.object(self.runner, "run_codex", return_value=report()))
            stack.enter_context(mock.patch.object(self.runner, "atomic_write", side_effect=fail_at_publication))
            stack.enter_context(redirect_stdout(io.StringIO()))
            stack.enter_context(redirect_stderr(errors))
            self.assertEqual(self.runner.main(), 1)
        self.assertIn("test write failure", errors.getvalue())
        self.assertIn("Final transcript publication failed", progress.read_text())
        self.assertIn(ANSWER, save.read_text())

    def test_live_outputs_remain_locked_across_atomic_publication(self):
        reserve = self.helper("reserve_artifacts")
        publish = self.helper("atomic_write")
        locks = self.helper("artifact_locks")
        save, log, other = (self.root / name for name in ("out.md", "log.md", "other.md"))
        other.write_text("earlier report", encoding="utf-8")
        with locks() as active:
            reserve((save, log), locks=active)
            for version in ("first", "final"):
                publish(save, version, locks=active)
                for shared in (log, save):
                    with locks() as second, self.assertRaisesRegex(ValueError, "already in use"):
                        reserve((other, shared), overwrite=True, locks=second)
                self.assertEqual(save.read_text(), version)
                self.assertEqual(other.read_text(), "earlier report")
        with locks() as subsequent:
            reserve((save, log), overwrite=True, locks=subsequent)
            self.assertEqual(save.read_text(), "")

    """Offline hardening regressions covering B3, B2, B1, F1, F3, F4, F5, and Minor fixes."""

    # --- B3: Canonicalization, symlink-parent .., temp cleanup, explicit 0600 ---
    def test_canonicalize_artifact_path_resolves_symlink_parent_before_dotdot_and_rejects_bad_basenames(self):
        canon = self.helper("canonicalize_artifact_path")
        target_dir = self.root / "a" / "b"
        target_dir.mkdir(parents=True)
        link = self.root / "link"
        link.symlink_to(target_dir)
        # link/../p.md resolves link -> a/b, then .. -> a, so target is a/p.md (NOT root/p.md).
        resolved = canon(str(link) + "/../p.md")
        self.assertEqual(resolved, os.path.join(os.path.realpath(self.root / "a"), "p.md"))
        # Leaf symlinks must NOT be followed by canonicalize_artifact_path.
        victim = self.root / "victim.txt"
        victim.write_text("keep", encoding="utf-8")
        leaf_link = self.root / "a" / "leaf.md"
        leaf_link.symlink_to(victim)
        leaf_resolved = canon(str(link) + "/../leaf.md")
        self.assertEqual(leaf_resolved, os.path.join(os.path.realpath(self.root / "a"), "leaf.md"))
        self.assertTrue(os.path.islink(leaf_resolved))
        for bad in ("", ".", "..", "/", str(self.root) + "/", str(link) + "/..",
                    str(link) + "/.", str(self.root / "bad\x00name.md")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                canon(bad)

    def test_reserve_artifacts_symlink_parent_dotdot_refuses_preexisting_without_decoy(self):
        target_dir = self.root / "a" / "b"
        target_dir.mkdir(parents=True)
        link = self.root / "link"
        link.symlink_to(target_dir)
        preexisting = self.root / "a" / "p.md"
        preexisting.write_text("unrelated preexisting file\n", encoding="utf-8")
        preexisting.chmod(0o644)
        decoy = self.root / "p.md"
        raw_path = str(link) + "/../p.md"
        with self.assertRaises(ValueError):
            self.helper("reserve_artifacts")((raw_path,), overwrite=False)
        self.assertEqual(preexisting.read_text(encoding="utf-8"), "unrelated preexisting file\n")
        self.assertEqual(stat.S_IMODE(preexisting.stat().st_mode), 0o644)
        self.assertFalse(decoy.exists())
        # With --overwrite, clears the real a/p.md inode and narrows to 0600 without creating ./p.md.
        before_ino = preexisting.stat().st_ino
        reserved = self.helper("reserve_artifacts")((raw_path,), overwrite=True)
        self.assertEqual(reserved, [os.path.join(os.path.realpath(self.root / "a"), "p.md")])
        self.assertFalse(decoy.exists())
        self.assertEqual(preexisting.stat().st_ino, before_ino)
        self.assertEqual(preexisting.read_bytes(), b"")
        self.assertEqual(stat.S_IMODE(preexisting.stat().st_mode), 0o600)

    def test_atomic_write_cleans_up_temp_file_on_fsync_or_replace_failure(self):
        dest = self.root / "out.md"
        dest.write_text("original", encoding="utf-8")
        for target_attr in ("fsync", "replace"):
            with self.subTest(failing=target_attr):
                with mock.patch.object(self.runner.os, target_attr, side_effect=OSError("injected io failure")):
                    with self.assertRaises(OSError):
                        self.helper("atomic_write")(dest, "replacement")
                self.assertEqual(dest.read_text(encoding="utf-8"), "original")
                leftovers = [p.name for p in self.root.iterdir() if p.name.startswith(".consensus-")]
                self.assertEqual(leftovers, [], f"temp files leaked on {target_attr} failure: {leftovers}")

    def test_private_open_exclusive_enforces_literal_0600_under_restrictive_umask(self):
        dest = self.root / "private-new.jsonl"
        previous = os.umask(0o277)
        try:
            with self.helper("private_open")(dest, exclusive=True) as fh:
                fh.write("ok\n")
        finally:
            os.umask(previous)
        self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o600)

    # --- B2: Gemini prompt size guard, multibyte boundary, layout & untrusted fence ---
    def test_gemini_prompt_size_guard_exact_and_multibyte_boundaries(self):
        check = self.helper("check_gemini_prompt_size")
        limit = self.runner.DEFAULT_GEMINI_PROMPT_MAX_BYTES
        self.assertLess(limit, self.runner.GEMINI_OBSERVED_TRUNCATION_BYTES)
        self.assertEqual(self.runner.GEMINI_OBSERVED_TRUNCATION_BYTES, 192_000)
        self.assertEqual(check("a" * limit, stage="boundary"), limit)
        with self.assertRaises(self.runner.PromptTooLarge) as ctx:
            check("a" * (limit + 1), stage="research")
        msg = str(ctx.exception)
        self.assertIn(str(limit + 1), msg)
        self.assertIn(str(limit), msg)
        self.assertIn("192000", msg)
        self.assertIn("--context", msg)
        # Multibyte UTF-8: fewer characters than limit, more UTF-8 bytes than limit.
        with mock.patch.object(self.runner, "GEMINI_PROMPT_MAX_BYTES", 100):
            self.assertEqual(check("λ" * 50), 100)  # 50 chars * 2 bytes = 100
            with self.assertRaises(self.runner.PromptTooLarge):
                check("λ" * 51)  # 51 chars < 100, but 102 UTF-8 bytes > 100
            with self.assertRaises(self.runner.PromptTooLarge):
                check("😀" * 26)  # 26 chars < 100, but 104 UTF-8 bytes > 100

    def test_run_gemini_rejects_oversized_prompt_before_spawn_or_streaming(self):
        with mock.patch.object(self.runner, "GEMINI_PROMPT_MAX_BYTES", 200), \
                mock.patch.object(self.runner, "_run_streaming",
                                  side_effect=AssertionError("must not spawn agy on oversized prompt")):
            with self.assertRaises(self.runner.PromptTooLarge):
                self.helper("run_gemini")("x" * 201, session={"id": None}, stage="cold_reader")

    def test_all_prompt_builders_place_cues_ahead_of_fenced_untrusted_context(self):
        ctx = "BULK-UNTRUSTED-CONTEXT-PAYLOAD"
        p_res = self.helper("build_prompt")(
            "Gemini", "Claude", "THE-QUESTION", [], True, context=ctx,
            blind_pin=True, fenced_paths=("/fenced/a",),
        )
        self.assertLess(p_res.index("FENCED RUNNER ARTIFACTS"), p_res.index(ctx))
        self.assertLess(p_res.index("QUESTION:\nTHE-QUESTION"), p_res.index(ctx))
        self.assertLess(p_res.index("YOUR TASK THIS TURN:"), p_res.index(ctx))
        self.assertLess(p_res.index("VERDICT: AGREE"), p_res.index(ctx))
        self.assertLess(p_res.index(self.runner.UNTRUSTED_CONTEXT_BEGIN), p_res.index(ctx))
        self.assertLess(p_res.index(ctx), p_res.index(self.runner.UNTRUSTED_CONTEXT_END))

        p_syn = self.helper("build_synthesis_prompt")(
            "THE-QUESTION", transcript="PEER-TRANSCRIPT", context=ctx,
            danger_pass=True, cold_reader=True, has_context=True,
        )
        self.assertLess(p_syn.index("QUESTION:\nTHE-QUESTION"), p_syn.index("DEBATE TRANSCRIPT:"))
        self.assertLess(p_syn.index("FINAL AGREED ANSWER:"), p_syn.index("DEBATE TRANSCRIPT:"))
        self.assertLess(p_syn.index("DEBATE TRANSCRIPT:"), p_syn.index(self.runner.UNTRUSTED_CONTEXT_BEGIN))
        self.assertLess(p_syn.index(self.runner.UNTRUSTED_CONTEXT_BEGIN), p_syn.index(ctx))
        self.assertLess(p_syn.index(ctx), p_syn.index(self.runner.UNTRUSTED_CONTEXT_END))

        fence = self.helper("build_fence_notice")(("/fenced/p",), heading="FENCED RUNNER ARTIFACTS:")
        p_cold = self.helper("build_cold_reader_prompt")(
            "THE-QUESTION", candidate="CANDIDATE-ANSWER", context=ctx,
            fence_notice=fence, danger_pass=True, has_context=True,
        )
        self.assertLess(p_cold.index("QUESTION:\nTHE-QUESTION"), p_cold.index(ctx))
        self.assertLess(p_cold.index("CANDIDATE-ANSWER"), p_cold.index(ctx))
        self.assertLess(p_cold.index("COLD READER AUDIT:"), p_cold.index(ctx))
        self.assertLess(p_cold.index(self.runner.UNTRUSTED_CONTEXT_BEGIN), p_cold.index(ctx))
        self.assertLess(p_cold.index(ctx), p_cold.index(self.runner.UNTRUSTED_CONTEXT_END))

    # --- B1: Claude session started ONLY after actual spawn ---
    def test_run_claude_marks_started_only_after_actual_spawn(self):
        # Pre-spawn FileNotFoundError (Popen fails): started MUST stay False.
        state = {"id": "00000000-0000-4000-8000-0000000000aa", "started": False}
        with mock.patch.object(self.runner.subprocess, "Popen", side_effect=FileNotFoundError("no claude")):
            with self.assertRaises(FileNotFoundError):
                self.helper("run_claude")("hello", 0, timeout=1, session_id=state["id"], session_state=state)
        self.assertFalse(state["started"])
        # Pre-spawn journal open OSError: started MUST stay False.
        state2 = {"id": "00000000-0000-4000-8000-0000000000bb", "started": False}
        with mock.patch.object(self.runner, "private_open", side_effect=OSError("ENOSPC")):
            with self.assertRaises(OSError):
                self.helper("run_claude")(
                    "hello", 0, timeout=1, session_id=state2["id"],
                    stream_journal=str(self.root / "j.jsonl"), session_state=state2,
                )
        self.assertFalse(state2["started"])
        # Post-spawn TimeoutExpired (on_spawn fired): started MUST become True.
        state3 = {"id": "00000000-0000-4000-8000-0000000000cc", "started": False}

        def spawn_then_timeout(cmd, env, timeout, **kwargs):
            kwargs["on_spawn"](mock.Mock())
            raise self.runner.subprocess.TimeoutExpired(cmd, timeout)

        with mock.patch.object(self.runner, "_run_streaming", side_effect=spawn_then_timeout):
            with self.assertRaises(self.runner.subprocess.TimeoutExpired):
                self.helper("run_claude")("hello", 0, timeout=1, session_id=state3["id"], session_state=state3)
        self.assertTrue(state3["started"])

    # --- F1: EOF JSON without LF, frozen terminal fallback, subagent_info={}, empty step, dedup ---
    def test_stream_observer_finish_parses_final_json_without_trailing_lf(self):
        # Claude final success without trailing LF
        obs_c = self.helper("stream_observer")("Claude")
        obs_c("stdout", json.dumps(assistant_event(report())) + "\n")
        obs_c("stdout", json.dumps(terminal_event(result=report())))  # no trailing \n
        obs_c.finish()
        self.assertEqual(self.helper("claude_answer")(obs_c.collected_stdout()), ("", report()))

        # Claude final error without trailing LF must NOT be lost
        obs_ce = self.helper("stream_observer")("Claude")
        obs_ce("stdout", json.dumps(assistant_event(report())) + "\n")
        obs_ce("stdout", json.dumps(terminal_event(result=report())) + "\n")
        obs_ce("stdout", json.dumps({"type": "error"}))  # no trailing \n
        obs_ce.finish()
        self.assertTrue(obs_ce.terminal_error)
        with self.assertRaisesRegex(RuntimeError, "terminal failure"):
            self.helper("claude_answer")(obs_ce.collected_stdout())

        # Gemini final result without trailing LF
        session = {"id": None}
        obs_g = self.helper("stream_observer")("Gemini", session=session)
        cid = "00000000-0000-4000-8000-0000000000e1"
        obs_g("stdout", json.dumps({"event": "result", "result": {
            "conversation_id": cid, "status": "SUCCESS", "response": report(),
        }}))  # no trailing \n
        obs_g.finish()
        self.assertEqual(session["id"], cid)
        self.assertEqual(self.helper("gemini_answer")(obs_g.collected_stdout()), report())

    def test_terminal_fallback_is_frozen_against_post_terminal_messages(self):
        agree = report(body="Agreed text.", verdict="AGREE")
        disagree = report(body="Late disagree.", verdict="DISAGREE")
        # Claude: AGREE -> empty result -> late DISAGREE must return AGREE (not DISAGREE).
        claude_events = [assistant_event(agree), terminal_event(result=""), assistant_event(disagree)]
        obs_c = self.helper("stream_observer")("Claude")
        wire_c = "".join(json.dumps(e) + "\n" for e in claude_events)
        obs_c("stdout", wire_c)
        self.assertEqual(self.helper("claude_answer")(wire_c)[1], agree)
        self.assertEqual(self.helper("claude_answer")(obs_c.collected_stdout())[1], agree)

        # Claude: empty result BEFORE any assistant message -> late DISAGREE must be rejected.
        claude_empty_first = [terminal_event(result=""), assistant_event(disagree)]
        obs_c2 = self.helper("stream_observer")("Claude")
        wire_c2 = "".join(json.dumps(e) + "\n" for e in claude_empty_first)
        obs_c2("stdout", wire_c2)
        for view in (wire_c2, obs_c2.collected_stdout()):
            with self.assertRaisesRegex(RuntimeError, "no successful completed report"):
                self.helper("claude_answer")(view)

        # Gemini: AGREE step -> empty SUCCESS result -> late DISAGREE step must return AGREE.
        cid = "00000000-0000-4000-8000-0000000000f1"
        gemini_events = [
            {"event": "init", "conversation_id": cid},
            {"event": "step_update", "step_update": {
                "conversation_id": cid, "step_index": 1, "state": "DONE",
                "step_type": "agent_response", "text_delta": agree,
            }},
            {"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": ""}},
            {"event": "step_update", "step_update": {
                "conversation_id": cid, "step_index": 2, "state": "DONE",
                "step_type": "agent_response", "text_delta": disagree,
            }},
        ]
        obs_g = self.helper("stream_observer")("Gemini", session={"id": None})
        wire_g = "".join(json.dumps(e) + "\n" for e in gemini_events)
        obs_g("stdout", wire_g)
        self.assertEqual(self.helper("gemini_answer")(wire_g), agree)
        self.assertEqual(self.helper("gemini_answer")(obs_g.collected_stdout()), agree)

    def test_gemini_filters_empty_subagent_info_before_session_capture_and_handles_null(self):
        parent_cid = "00000000-0000-4000-8000-000000000101"
        child_cid = "00000000-0000-4000-8000-000000000102"
        session = {"id": None}
        seen = []
        obs = self.helper("stream_observer")("Gemini", checkpoint_report=seen.append, session=session)
        parent_rep = report(body="Parent text.")
        child_rep = report(body="Child text.", new_results="NEW: CHILD")
        events = [
            {"event": "init", "conversation_id": parent_cid},
            # Empty dict subagent_info={} with child conversation_id must be filtered BEFORE session capture!
            {"event": "step_update", "step_update": {
                "conversation_id": child_cid, "step_index": 1, "state": "DONE",
                "step_type": "agent_response", "text_delta": child_rep, "subagent_info": {},
            }},
            # Explicit null subagent_info is an unset optional field -> normal parent step.
            {"event": "step_update", "step_update": {
                "conversation_id": parent_cid, "step_index": 2, "state": "DONE",
                "step_type": "agent_response", "text_delta": parent_rep, "subagent_info": None,
            }},
            {"event": "result", "result": {"conversation_id": parent_cid, "status": "SUCCESS", "response": ""}},
        ]
        wire = "".join(json.dumps(e) + "\n" for e in events)
        obs("stdout", wire)
        self.assertEqual(session["id"], parent_cid)
        self.assertEqual(len(seen), 1)
        self.assertNotIn("CHILD", seen[0]["new_results"])
        self.assertEqual(self.helper("gemini_answer")(wire), parent_rep)
        self.assertEqual(self.helper("gemini_answer")(obs.collected_stdout()), parent_rep)

    def test_gemini_empty_followup_step_and_interleaved_steps(self):
        cid = "00000000-0000-4000-8000-000000000103"
        rep = report(body="Assembled interleaved parent report.")
        half = len(rep) // 2
        events = [
            {"event": "init", "conversation_id": cid},
            {"event": "step_update", "step_update": {
                "conversation_id": cid, "step_index": 1, "state": "ACTIVE",
                "step_type": "agent_response", "text_delta": rep[:half],
            }},
            {"event": "step_update", "step_update": {
                "conversation_id": cid, "step_index": 2, "state": "ACTIVE",
                "step_type": "agent_response", "text_delta": "side step",
            }},
            {"event": "step_update", "step_update": {
                "conversation_id": cid, "step_index": 1, "state": "DONE",
                "step_type": "agent_response", "text_delta": rep[half:],
            }},
            # Empty follow-up step must NOT wipe step 1's assembled text.
            {"event": "step_update", "step_update": {
                "conversation_id": cid, "step_index": 3, "state": "DONE",
                "step_type": "agent_response", "text_delta": "",
            }},
            {"event": "step_update", "step_update": {
                "conversation_id": cid, "step_index": 4, "state": "DONE",
                "step_type": "agent_response", "text_delta": None,
            }},
            {"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": ""}},
        ]
        wire = "".join(json.dumps(e) + "\n" for e in events)
        obs = self.helper("stream_observer")("Gemini", session={"id": None})
        obs("stdout", wire)
        self.assertEqual(self.helper("gemini_answer")(wire), rep)
        self.assertEqual(self.helper("gemini_answer")(obs.collected_stdout()), rep)

    def test_claude_terminal_result_checkpoint_observed_and_duplicates_suppressed(self):
        # Result-only checkpoint on Claude must observe and fire callback once.
        seen_only = []
        mon_only = mock.Mock()
        obs_only = self.helper("stream_observer")("Claude", monitor=mon_only, checkpoint_report=seen_only.append)
        obs_only("stdout", json.dumps(terminal_event(result=report())) + "\n")
        self.assertEqual(len(seen_only), 1)
        mon_only.observe.assert_called_once()

        # Assistant + identical terminal result must log only ONCE (no duplicate).
        seen_both = []
        mon_both = mock.Mock()
        obs_both = self.helper("stream_observer")("Claude", monitor=mon_both, checkpoint_report=seen_both.append)
        obs_both("stdout", json.dumps(assistant_event(report())) + "\n")
        obs_both("stdout", json.dumps(terminal_event(result=report())) + "\n")
        self.assertEqual(len(seen_both), 1)
        mon_both.observe.assert_called_once()

    # --- F3: LF-only grammar, strict checkpoints, fenced examples, Danger Pass, oversized synthesis dissent ---
    def test_lf_only_grammar_rejects_unicode_separators_as_verdict_or_checkpoint_boundaries(self):
        for sep in ("\u2028", "\u2029", "\x85", "\r"):
            with self.subTest(sep=repr(sep)):
                self.assertIsNone(self.helper("verdict_of")(f"Body{sep}VERDICT: AGREE"))
                self.assert_report_invalid(f"{checkpoint()}\nBody{sep}VERDICT: AGREE")
                self.assertIsNone(self.helper("checkpoint_of")(f"Prefix{sep}{checkpoint()}"))

    def test_fenced_or_double_cr_verdict_cannot_supply_a_vote(self):
        for raw in (report(body="I dissent.\nVERDICT: DISAGREE\n```text\n" + checkpoint()),
                    report(body="Example\n~~~")):
            with self.subTest(raw=raw):
                normalized = self.helper("normalize_report")(raw)
                self.assertIsNone(self.helper("verdict_of")(normalized))
                self.assert_report_invalid(normalized)
        # A stray trailing CR on the verdict line is formatting, repaired to
        # the canonical verdict; it is never treated as a different vote.
        repaired = self.helper("normalize_report")(report().rstrip("\n") + "\r\r\n")
        self.assertEqual(self.helper("verdict_of")(repaired), "AGREE")
        self.assert_report_valid(repaired)

    def test_interleaved_gemini_steps_never_discard_a_report_prefix(self):
        observer = self.helper("stream_observer")("Gemini")
        def step(index, delta):
            observer.process({"event": "step_update", "step_update": {
                "step_type": "agent_response", "step_index": index, "text_delta": delta}})
        with mock.patch.object(self.runner, "CAPTURE_MAX_BYTES", 2048):
            step(1, "x" * 1200)
            with self.assertRaises(self.runner.StreamLimitExceeded):
                step(2, "y" * 1200)

    def test_checkpoint_strict_fields_fenced_examples_and_empty_fence_body(self):
        parse_cp = self.helper("checkpoint_of")
        # Extra field, unstructured line, blank line, and indented key inside checkpoint are rejected.
        for bad_cp in (
            checkpoint().replace("END CHECKPOINT", "extra: nope\nEND CHECKPOINT"),
            checkpoint().replace("END CHECKPOINT", "unstructured note\nEND CHECKPOINT"),
            checkpoint().replace("END CHECKPOINT", "\nEND CHECKPOINT"),
            checkpoint().replace("elapsed:", "  elapsed:"),
        ):
            with self.subTest(bad_cp=bad_cp):
                self.assertIsNone(parse_cp(bad_cp))
        # Fenced example CHECKPOINT alone never satisfies checkpoint_of (cannot reset live miss).
        fenced_only = f"Example:\n```text\n{checkpoint()}\n```\n"
        self.assertIsNone(parse_cp(fenced_only))
        # Quoted CHECKPOINT inside fenced code in the body is NOT rejected as a duplicate checkpoint!
        for fence in ("```", "~~~"):
            with self.subTest(fence=fence):
                body = f"The protocol block looks like:\n{fence}text\n{checkpoint('NONE')}\n{fence}\nVerified."
                cp, verdict = self.assert_report_valid(report(body=body, new_results="NEW: audited runner"))
                self.assertEqual(cp["new_results"], "NEW: audited runner")
                self.assertEqual(verdict, "AGREE")
        # Empty Markdown fences are NOT substantive body content.
        for empty_fence in ("```\n```", "```python\n\n```", "~~~\n   \n~~~"):
            with self.subTest(empty_fence=empty_fence):
                self.assert_report_invalid(report(body=empty_fence))
        # Non-empty fenced code block IS substantive.
        self.assert_report_valid(report(body="```python\nassert True\n```"))

    def test_danger_pass_rejects_prose_false_positives_and_accepts_colons_tables_and_markdown(self):
        validate = self.helper("validate_report")
        for false_pos in (
            "Note: FIX the typo later",
            "Plan: CLEAR the cache first",
            "CLEAR-cut proof of Lemma 1.",
            "FIX-me note: check later.",
            "BLOCKS-style architecture.",
            "Q: FIX, CLEAR or BLOCKS? We decide later",
            "### Part 1: FIX: heading only",
            "| Part | CLEAR/FIX/BLOCKS | scope |",
            "| Part | CLEAR | --- |",
            "```text\nFIX: fenced example only\n```",
        ):
            with self.subTest(false_pos=false_pos), self.assertRaisesRegex(ValueError, "structured verdict"):
                validate(report(body=false_pos), danger_pass=True)
        for true_pos in (
            "Part 1: Proof of Theorem 2: CLEAR. Checked all edge cases.",
            "scripts/consensus:1954: FIX: tighten verdict regex.",
            "Part A — CLEAR: verified finite cases.",
            "**FIX** (Part A): supply base case.",
            "**Part:** FIX — supply base case.",
            "> FIX: supply the missing base case.",
            "| Part 1 | CLEAR | verified finite cases |",
            "| Section 2: Lemma | **FIX** | add finiteness hypothesis |",
        ):
            with self.subTest(true_pos=true_pos):
                validate(report(body=true_pos), danger_pass=True)

    def test_oversized_synthesis_dissent_is_classified_before_compression(self):
        large_disagree = report(body="x" * 45000, verdict="DISAGREE")
        with self.assertRaises(self.runner.InvalidReport) as ctx:
            self.helper("validate_report")(large_disagree, synthesis=True)
        self.assertNotIsInstance(ctx.exception, self.runner.ReportTooLong)
        self.assertIn("dissents", str(ctx.exception))

        # recover_report with synthesis=True never demands Keep VERDICT: DISAGREE.
        monitor = self.helper("CheckpointMonitor")(interval=100)
        notice = mock.Mock()
        invoke = mock.Mock(return_value=("", report(body="Clean agreed synthesis.", verdict="AGREE")))
        self.helper("recover_report")(
            invoke, "Synth recovery.", 10, monitor,
            self.runner.ReportTooLong(50000, "DISAGREE"), notice, synthesis=True,
        )
        sent_prompt = invoke.call_args.args[0]
        self.assertNotIn("COMPRESSION ONLY", sent_prompt)
        self.assertNotIn("VERDICT: DISAGREE", sent_prompt)
        self.assertIn("Synthesis dissents from the agreed result", sent_prompt)
        notice.assert_not_called()

        # If a synthesis recovery itself returns oversized DISAGREE, do NOT re-compress toward DISAGREE.
        invoke2 = mock.Mock(return_value=("", large_disagree))
        with self.assertRaisesRegex(self.runner.InvalidReport, "dissents"):
            self.helper("recover_report")(
                invoke2, "Synth recovery.", 10, monitor, None, notice, synthesis=True,
            )
        invoke2.assert_called_once()
        notice.assert_not_called()

    # --- F4: Nonblocking FIFO-safe context reading and no hash prompt without context ---
    def test_context_helpers_reject_fifo_and_directory_nonblocking(self):
        fifo = self.root / "input.fifo"
        os.mkfifo(fifo, 0o600)
        started = time.monotonic()
        with self.assertRaisesRegex(ValueError, "not a regular file"):
            self.helper("read_context_file")(str(fifo))
        with self.assertRaisesRegex(ValueError, "not a regular file"):
            self.helper("hash_regular_file")(str(fifo))
        self.assertLess(time.monotonic() - started, 1.0)
        sub = self.root / "subdir"
        sub.mkdir()
        with self.assertRaisesRegex(ValueError, "not a regular file"):
            self.helper("read_context_file")(str(sub))
        # Regular CRLF file hashes exact raw bytes while normalizing returned text.
        reg = self.root / "paper.txt"
        raw = b"line1\r\nline2\r\n"
        reg.write_bytes(raw)
        import hashlib
        text, sha = self.helper("read_context_file")(str(reg))
        self.assertEqual(text, "line1\nline2\n")
        self.assertEqual(sha, hashlib.sha256(raw).hexdigest())
        self.assertEqual(self.helper("hash_regular_file")(str(reg)), sha)

    def test_danger_pass_omits_hash_citation_instructions_when_no_context(self):
        p_pin = self.helper("build_prompt")(
            "Claude", "Codex", "Q?", [], True, context="", blind_pin=True, danger_pass=True,
        )
        p_syn = self.helper("build_synthesis_prompt")(
            "Q?", transcript="T", context="", danger_pass=True, has_context=False,
        )
        p_cold = self.helper("build_cold_reader_prompt")(
            "Q?", candidate="A", context="", danger_pass=True, has_context=False,
        )
        for label, prompt in (("pin", p_pin), ("synth", p_syn), ("cold", p_cold)):
            with self.subTest(phase=label):
                self.assertNotIn("SHA-256", prompt)
                self.assertNotIn("target file labels", prompt)
        # With context, all three include SHA-256 citation instructions.
        p_pin_c = self.helper("build_prompt")(
            "Claude", "Codex", "Q?", [], True, context="DOC", blind_pin=True, danger_pass=True,
        )
        p_syn_c = self.helper("build_synthesis_prompt")(
            "Q?", transcript="T", context="DOC", danger_pass=True, has_context=True,
        )
        p_cold_c = self.helper("build_cold_reader_prompt")(
            "Q?", candidate="A", context="DOC", danger_pass=True, has_context=True,
        )
        for label, prompt in (("pin", p_pin_c), ("synth", p_syn_c), ("cold", p_cold_c)):
            with self.subTest(phase=label):
                self.assertIn("SHA-256", prompt)

    # --- F5: Native store fences & audited-tree detection ---
    def test_fences_forbid_native_provider_stores_and_detect_artifacts_in_audited_tree(self):
        p0 = self.helper("build_prompt")(
            "Claude", "Codex", "Q?", [], True, blind_pin=True,
            fenced_paths=("/tmp/p.md", "/tmp/p.md.cold-reader-stream.jsonl"),
        )
        for store in ("~/.claude/", "~/.codex/", "~/.gemini/"):
            self.assertIn(store, p0)
        self.assertIn("cold-reader-stream.jsonl", p0)

        cold_fence = self.helper("build_fence_notice")(
            ("/tmp/p.md", "/tmp/p.md.*-stream.jsonl"),
            heading="FENCED RUNNER ARTIFACTS (DO NOT READ OR INSPECT — preserve cold isolation):",
        )
        for store in ("~/.claude/", "~/.codex/", "~/.gemini/"):
            self.assertIn(store, cold_fence)
        self.assertNotIn(".claude-stream.jsonl", cold_fence)
        self.assertNotIn(".codex-stream.jsonl", cold_fence)
        self.assertNotIn(".gemini-stream.jsonl", cold_fence)

        repo = self.root / "repo"
        (repo / ".git").mkdir(parents=True)
        outside = self.root / "outside"
        outside.mkdir()
        ctx_file = repo / "paper.txt"
        ctx_file.write_text("x", encoding="utf-8")
        detect = self.helper("find_artifacts_in_audited_tree")
        self.assertTrue(detect([str(repo / "debate.md")], [str(ctx_file)], cwd=str(repo)))
        self.assertEqual(detect([str(outside / "debate.md")], [str(ctx_file)], cwd=str(repo)), [])

    # --- Minor: Subscription probes and Gemini model-only provenance ---
    def test_subscription_probes_fix_claude_not_logged_in_json_array_codex_api_key_and_agy_last_sign_in(self):
        def fake_which(name):
            return f"/fake/{name}"

        def make_proc(code, out, err=""):
            return types.SimpleNamespace(returncode=code, stdout=out, stderr=err)

        responses = {
            "claude": make_proc(0, "Not logged in\n"),
            "codex": make_proc(0, "Logged in using an API key - sk-test\n"),
            "agy": make_proc(0, "Last sign in: 2026-12-12\nQuota:\nGemini Models 90%\n"),
        }

        def fake_run(cmd, **kwargs):
            return responses[Path(cmd[0]).name]

        with mock.patch.object(self.runner.shutil, "which", side_effect=fake_which), \
                mock.patch.object(self.runner.subprocess, "run", side_effect=fake_run):
            info = self.helper("detect_subscriptions")()
        self.assertFalse(info["providers"]["claude"]["available"])
        self.assertFalse(info["providers"]["codex"]["available"])
        self.assertIn("API key", info["providers"]["codex"]["auth_detail"])
        self.assertNotIn("sk-test", json.dumps(info))
        self.assertTrue(info["providers"]["gemini"]["available"])
        self.assertEqual(info["available_participants"], ["Gemini"])

        # JSON array from Claude auth status must NOT raise AttributeError.
        responses["claude"] = make_proc(0, "[]")
        responses["codex"] = make_proc(0, "Logged in using ChatGPT\n")
        responses["agy"] = make_proc(0, "Please sign in to view quota\n")
        with mock.patch.object(self.runner.shutil, "which", side_effect=fake_which), \
                mock.patch.object(self.runner.subprocess, "run", side_effect=fake_run):
            info2 = self.helper("detect_subscriptions")()
        self.assertFalse(info2["providers"]["claude"]["available"])
        self.assertTrue(info2["providers"]["codex"]["available"])
        self.assertFalse(info2["providers"]["gemini"]["available"])

    def test_gemini_model_only_override_records_model_derived_effort(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            sel = self.helper("resolve_models")({"Gemini": {"model": "gemini-4-neon-high"}})
        self.assertEqual(sel["models"]["gemini"]["model"], "gemini-4-neon-high")
        self.assertEqual(sel["models"]["gemini"]["effort"], "model-derived")
        self.assertIn("model-derived", sel["models"]["gemini"]["effort_source"])
        # Env-var Gemini model-only override also records model-derived effort.
        with mock.patch.dict(os.environ, {"CONSENSUS_GEMINI_MODEL": "gemini-4-neon-high"}, clear=True), \
                mock.patch.object(self.runner, "GEMINI_MODEL", "gemini-4-neon-high"):
            sel2 = self.helper("resolve_models")()
            with mock.patch.object(self.runner.shutil, "which", return_value=None):
                listed = self.helper("detect_subscriptions")()["providers"]["gemini"]
            self.assertEqual(listed["default_effort"], "model-derived")
        self.assertEqual(sel2["models"]["gemini"]["effort"], "model-derived")
        self.assertIn("model-derived", sel2["models"]["gemini"]["effort_source"])
        # Explicit effort override still records the explicit effort.
        with mock.patch.dict(os.environ, {}, clear=True):
            sel3 = self.helper("resolve_models")(
                {"Gemini": {"model": "gemini-4-neon-high", "effort": "high"}}
            )
        self.assertEqual(sel3["models"]["gemini"]["effort"], "high")
        self.assertIn("override", sel3["models"]["gemini"]["effort_source"])

    def test_codex_oversized_tail_uses_lf_only_boundaries_and_normalizes_crlf(self):
        identity = CodexSessionTests.ORIGINAL_ID

        def run_with_output(raw_text):
            def fake_stream(command, _env, _timeout, **kwargs):
                Path(command[command.index("-o") + 1]).write_bytes(raw_text.encode("utf-8"))
                obs = kwargs["text_observer"]
                obs("stdout", json.dumps({"type": "thread.started", "thread_id": identity}) + "\n")
                obs("stdout", json.dumps({"type": "turn.completed"}) + "\n")
                return 0, "", ""

            with mock.patch.object(self.runner, "_run_streaming", side_effect=fake_stream):
                return self.helper("run_codex")("fixture", session={}, timeout=1)

        # > 2 * REPORT_MAX_BYTES with U+2028 before VERDICT: DISAGREE -> verdict is None (LF-only!).
        with self.assertRaises(self.runner.ReportTooLong) as err_sep:
            run_with_output("x" * 90000 + "\u2028VERDICT: DISAGREE\n")
        self.assertIsNone(err_sep.exception.verdict)

        # > 2 * REPORT_MAX_BYTES with LF + CRLF ending -> pins DISAGREE cleanly.
        with self.assertRaises(self.runner.ReportTooLong) as err_lf:
            run_with_output("x" * 90000 + "\nVERDICT: DISAGREE\r\n")
        self.assertEqual(err_lf.exception.verdict, "DISAGREE")

        # Raw size slightly > 40000 only because of CRLF endings (normalized <= 40000) succeeds.
        base = report(body="")
        crlf_body = "a\r\n" * 13000  # 39000 bytes raw, 26000 bytes normalized
        text_crlf = f"{checkpoint()}\r\n\r\n{crlf_body}\r\nVERDICT: AGREE\r\n"
        # Pad raw bytes just over 40000 while keeping normalized bytes <= 40000.
        pad = "b\r\n" * 600
        text_crlf = f"{checkpoint()}\r\n\r\n{crlf_body}{pad}\r\nVERDICT: AGREE\r\n"
        self.assertGreater(len(text_crlf.encode("utf-8")), REPORT_BYTE_LIMIT)
        self.assertLessEqual(len(self.helper("normalize_report")(text_crlf).encode("utf-8")), REPORT_BYTE_LIMIT)
        returned = run_with_output(text_crlf)
        self.assertEqual(self.helper("verdict_of")(returned), "AGREE")

    def test_blind_pin_verdict_and_runner_elapsed(self):
        validate = self.helper("validate_report")
        normalize = self.helper("normalize_report")
        runner_elapsed = self.helper("runner_elapsed")
        fmt_dur = self.helper("fmt_dur")

        pin_report = report(verdict="PIN")
        agree_report = report(verdict="AGREE")
        disagree_report = report(verdict="DISAGREE")

        # Blind pins accept only VERDICT: PIN; normal turns reject VERDICT: PIN.
        validate(pin_report, blind_pin=True)
        for bad in (agree_report, disagree_report):
            with self.assertRaises(self.runner.InvalidReport) as err:
                validate(bad, blind_pin=True)
            self.assertIn("VERDICT: PIN", str(err.exception))
        with self.assertRaises(self.runner.InvalidReport) as err:
            validate(pin_report, blind_pin=False)
        self.assertIn("VERDICT: AGREE or VERDICT: DISAGREE", str(err.exception))

        # Normalization preserves decorated VERDICT: PIN.
        for raw_verdict in ("**VERDICT: pin.**", "VERDICT: **pin**", "final verdict: pin."):
            decorated = f"{checkpoint()}\n\nIndependent derivation.\n{raw_verdict}"
            norm = normalize(decorated)
            self.assertEqual(self.helper("verdict_of")(norm), "PIN", raw_verdict)
            validate(norm, blind_pin=True)

        # runner_elapsed replaces the last completed checkpoint, ignores fences,
        # preserves CRLF, inserts missing elapsed, and leaves Unicode separators intact.
        expected_dur = fmt_dur(12.4)
        sample = (
            "```\nCHECKPOINT\nelapsed: fenced\nEND CHECKPOINT\n```\n"
            "CHECKPOINT\nelapsed: 1s\ntentative_verdict: early\n"
            "new_results: NONE: interim\ncurrent_obstruction: none\n"
            "next_bounded_step: continue\ntoken_cost: unavailable\nEND CHECKPOINT\n"
            "Line\u2028with\u2029sep.\n"
            "CHECKPOINT\relapsed: 999s\r\n"
        )
        # No completed second block -> updates first real completed block only.
        out_partial = runner_elapsed(sample, 12.4)
        self.assertIn("elapsed: fenced", out_partial)
        self.assertIn(f"elapsed: {expected_dur}\n", out_partial)
        self.assertIn("Line\u2028with\u2029sep.", out_partial)

        # Two completed blocks -> updates only the last completed block, preserving CRLF.
        crlf_two = (
            "CHECKPOINT\r\nelapsed: 1s\r\nEND CHECKPOINT\r\n"
            "CHECKPOINT\r\nelapsed: unavailable\r\nEND CHECKPOINT\r\n"
        )
        out_two = runner_elapsed(crlf_two, 12.4)
        self.assertIn("elapsed: 1s\r\n", out_two)
        self.assertIn(f"elapsed: {expected_dur}\r\n", out_two)
        self.assertNotIn("unavailable", out_two)

        # Missing elapsed field -> inserted right after CHECKPOINT.
        missing_el = "CHECKPOINT\r\ntentative_verdict: testing\r\nEND CHECKPOINT\r\n"
        out_ins = runner_elapsed(missing_el, 12.4)
        self.assertIn(f"CHECKPOINT\r\nelapsed: {expected_dur}\r\n", out_ins)

        # No completed checkpoint -> unchanged.
        self.assertEqual(runner_elapsed("plain text", 12.4), "plain text")


if __name__ == "__main__":
    unittest.main()
