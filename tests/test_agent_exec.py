"""Synthetic-only tests: agent executor for sealed jobs and the incremental batch preparation."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from chatgpt_pipeline import agent_exec, bulk
from chatgpt_pipeline.incremental import prepare_batch
from chatgpt_pipeline.index import ingest
from test_incremental import BASE, LATEST, publish
from test_ingestion import package, write_batch

EXECUTOR = "claude-code:synthetic-model"


class AgentExecutorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        module = patch.object(bulk, "__file__", str(self.base / "src/chatgpt_pipeline/bulk.py"))
        module.start()
        self.addCleanup(module.stop)
        root = self.base / "exports/account-a"
        root.mkdir(parents=True)
        database = self.base / "index.sqlite3"
        self.output = self.base / "runtime/batches/test"
        write_batch(root, package("My experiment failed twice; I compared three hypotheses."))
        ingest(root.parent, database)
        bulk.prepare(database, self.output)
        _, manifest, self.store = bulk.batch(self.output)
        self.job = manifest["conversations"][0]["jobs"][0]
        self.tasks = self.base / "tasks"

    def answer(self, disposition="keep", name="answer.json"):
        result = {"disposition": disposition, "reason": "Personal experiment evidence.", "items": [] if disposition == "skip"
                  else [{"title": "An experiment", "summary": "The user compared hypotheses; outcome open.",
                         "user_message_ids": ["m001"], "related_message_ids": []}]}
        path = self.base / name
        path.write_text(json.dumps(result))
        return path

    def test_tasks_carry_the_frozen_request_unchanged(self):
        summary = agent_exec.tasks(self.output, self.tasks)
        self.assertEqual((summary["tasks"], summary["screen"], summary["review"]), (1, 1, 0))
        task = bulk.read(self.tasks / f"{self.job}.json")
        request = bulk.read(self.store / self.job / "request.json")
        self.assertEqual(task["system"], request["messages"][0]["content"])
        self.assertEqual(task["user"], request["messages"][1]["content"])
        self.assertEqual(task["request_sha256"], bulk.digest(request))

    def test_check_validates_without_writing_and_record_saves_once(self):
        state_before = bulk.read(self.store / self.job / "state.json")
        checked = agent_exec.record(self.output, self.job, self.answer(), EXECUTOR, check_only=True)
        self.assertFalse(checked["recorded"])
        self.assertEqual(bulk.read(self.store / self.job / "state.json"), state_before)
        self.assertFalse((self.store / self.job / "result.json").exists())
        recorded = agent_exec.record(self.output, self.job, self.answer(), EXECUTOR)
        self.assertTrue(recorded["recorded"])
        state = bulk.read(self.store / self.job / "state.json")
        self.assertEqual((state["state"], state["disposition"], state["executor"]), ("complete", "keep", EXECUTOR))
        receipt = bulk.read(self.store / self.job / agent_exec.RECEIPT)
        self.assertEqual(receipt["pipeline_network_requests"], 0)
        self.assertFalse((self.store / self.job / "attempt.json").exists())
        with self.assertRaisesRegex(ValueError, "never replaced"):
            agent_exec.record(self.output, self.job, self.answer("skip", "other.json"), EXECUTOR)
        progress = bulk.export(self.output)
        self.assertEqual((progress["agent_executed_jobs"], progress["attempted_calls"]), (1, 0))
        self.assertEqual(progress["unpriced_or_ambiguous_attempts"], 0)

    def test_invalid_answers_and_foreign_jobs_are_refused_without_writes(self):
        bad = self.base / "bad.json"
        bad.write_text(json.dumps({"disposition": "keep", "reason": "x", "items": [
            {"title": "t", "summary": "s", "user_message_ids": ["m999"], "related_message_ids": []}]}))
        with self.assertRaisesRegex(ValueError, "Unknown message reference"):
            agent_exec.record(self.output, self.job, bad, EXECUTOR)
        self.assertEqual(bulk.read(self.store / self.job / "state.json")["state"], "prepared")
        with self.assertRaisesRegex(ValueError, "not a member"):
            agent_exec.record(self.output, "0" * 64, self.answer(), EXECUTOR)
        with self.assertRaisesRegex(ValueError, "Executor"):
            agent_exec.record(self.output, self.job, self.answer(), "has spaces")

    def test_reviews_follow_kept_screens_and_reach_the_selection(self):
        agent_exec.record(self.output, self.job, self.answer(), EXECUTOR)
        summary = agent_exec.tasks(self.output, self.tasks)
        self.assertEqual((summary["screen"], summary["review"]), (0, 1))
        review = next(t["job_id"] for t in bulk.read(self.tasks / "tasks.json")["tasks"])
        self.assertIn("待复核的不可信候选", bulk.read(self.tasks / f"{review}.json")["user"])
        agent_exec.record(self.output, review, self.answer(), EXECUTOR)
        progress = bulk.export(self.output)
        self.assertEqual((progress["kept_items"], progress["review_jobs"], progress["agent_executed_jobs"]), (1, 1, 2))
        self.assertEqual(agent_exec.tasks(self.output, self.tasks)["tasks"], 0)


    def test_an_interrupted_record_is_never_sent_to_the_paid_runner(self):
        """record stopped by a crash after its receipt: the job must not look unattempted to bulk.run."""
        real_save = bulk.save

        def crash_on_state(path, value):
            if Path(path).name == "state.json":
                raise OSError("disk full")
            return real_save(path, value)

        with patch.object(bulk, "save", crash_on_state), self.assertRaises(OSError):
            agent_exec.record(self.output, self.job, self.answer(), EXECUTOR)
        # bulk.run recovers every job before it queues the still-prepared ones.
        state = bulk.recover(self.store / self.job)
        self.assertEqual((state["state"], state["disposition"], state["executor"]), ("complete", "keep", EXECUTOR))
        self.assertEqual(bulk.export(self.output)["agent_executed_jobs"], 1)

    def test_a_record_stopped_before_its_receipt_can_be_recorded_again_but_is_not_paid_for(self):
        real_save = bulk.save

        def crash_on_receipt(path, value):
            if Path(path).name == agent_exec.RECEIPT:
                raise OSError("disk full")
            return real_save(path, value)

        with patch.object(bulk, "save", crash_on_receipt), self.assertRaises(OSError):
            agent_exec.record(self.output, self.job, self.answer(), EXECUTOR)
        self.assertEqual(bulk.recover(self.store / self.job)["state"], "prepared")
        self.assertTrue(bulk.agent_claimed(self.store / self.job))
        self.assertEqual(agent_exec.tasks(self.output, self.tasks)["tasks"], 1)
        self.assertTrue(agent_exec.record(self.output, self.job, self.answer(), EXECUTOR)["recorded"])


class IncrementalPrepareTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        module = patch.object(bulk, "__file__", str(self.base / "src/chatgpt_pipeline/bulk.py"))
        module.start()
        self.addCleanup(module.stop)
        self.root = self.base / "exports" / "account-x"
        self.root.mkdir(parents=True)
        _, self.base_catalog = publish(self.root, BASE, live=False)
        publish(self.root, LATEST)

    def test_batch_covers_exactly_the_unprocessed_messages_with_prior_context(self):
        output = self.base / "runtime/batches/incremental"
        result = prepare_batch(self.root, output, baseline_catalogs=[self.base_catalog])
        self.assertEqual((result["conversations"], result["screen_jobs"], result["model_calls"]), (2, 2, 0))
        _, manifest, store = bulk.batch(output)
        primaries, contexts = {}, {}
        for entry in manifest["conversations"]:
            for job in entry["jobs"]:
                refs = bulk.read(store / job / "input.json")["messages"]
                primaries[entry["source"]["conversation_id"]] = [r["source_message_id"] for r in refs if r["primary"]]
                contexts[entry["source"]["conversation_id"]] = [r["source_message_id"] for r in refs if not r["primary"]]
        self.assertEqual(primaries, {"conv-a": ["a3", "a4"], "conv-c": ["c1", "c2", "c3"]})
        self.assertEqual(contexts, {"conv-a": ["a1", "a2"], "conv-c": []})
        self.assertEqual(manifest["scope"]["type"], "incremental-plan")
        self.assertEqual(manifest["max_calls"], 4)
        source = manifest["conversations"][0]["source"]
        self.assertTrue(source["incremental_scope"]["old_context_only"])
        with self.assertRaisesRegex(ValueError, "already exists"):
            prepare_batch(self.root, output, baseline_catalogs=[self.base_catalog])


if __name__ == "__main__":
    unittest.main()


FAKE_CLI = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
log = Path(os.environ["HOME"]).parent / "calls.jsonl"
args = sys.argv[1:]
user = sys.stdin.read()
with log.open("a") as handle:
    handle.write(json.dumps({"args": args, "user": user, "env": sorted(os.environ), "cwd": os.getcwd()}) + "\n")
mode = Path(__file__).with_suffix(".mode").read_text().strip()
answer = {"disposition": "keep", "reason": "Personal experiment evidence.",
          "items": [{"title": "An experiment", "summary": "The user compared hypotheses; outcome open.",
                     "user_message_ids": ["m001"], "related_message_ids": []}]}
text = {"fenced": "```json\n" + json.dumps(answer) + "\n```", "bad": "not json", "ok": json.dumps(answer)}[mode]
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 1, "result": text,
                  "usage": {"input_tokens": 10, "output_tokens": 5}, "total_cost_usd": 0.01, "session_id": "s"}))
'''


class CliExecutorTests(unittest.TestCase):
    setUp = AgentExecutorTests.setUp

    def cli(self, mode):
        path = self.base / "bin/claude"
        path.parent.mkdir(exist_ok=True)
        path.write_text(FAKE_CLI)
        path.chmod(0o755)
        path.with_suffix(".mode").write_text(mode)
        token = self.base / "token"
        token.write_text("synthetic-token\n")
        token.chmod(0o600)
        return path, token

    def test_stateless_call_records_through_validator(self):
        cli, token = self.cli("fenced")
        result = agent_exec.run_cli(self.output, cli, token, model="claude-test-model", workers=1, home=self._home())
        self.assertEqual(result["failed"] + result["invalid"], 0, result)
        self.assertGreaterEqual(result["recorded"], 2)  # screen, then the review it created
        self.assertEqual(result["remaining_prepared"], 0)
        calls = [json.loads(line) for line in (self.base / "calls.jsonl").read_text().splitlines()]
        request = bulk.read(self.store / self.job / "request.json")
        first = calls[0]
        self.assertEqual(first["user"], request["messages"][1]["content"])
        args = first["args"]
        self.assertEqual(args[args.index("--system-prompt") + 1], request["messages"][0]["content"])
        self.assertEqual(args[args.index("--tools") + 1], "")
        for flag in ("-p", "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence"):
            self.assertIn(flag, args)
        self.assertEqual(set(first["env"]) - {"PWD", "SHLVL", "_", "LC_CTYPE"},
                         {"HOME", "PATH", "CLAUDE_CODE_OAUTH_TOKEN", "LANG"})
        self.assertNotIn(str(Path.cwd()), first["cwd"])
        state = bulk.read(self.store / self.job / "state.json")
        self.assertEqual(state["executor"], "claude-cli:claude-test-model")
        meta = bulk.read(self.store / self.job / agent_exec.CLI_OUTPUT)
        self.assertTrue(meta["unwrapped_code_fence"])
        self.assertNotIn("synthetic-token", json.dumps(meta))
        # A second run finds nothing to do and never records twice.
        again = agent_exec.run_cli(self.output, cli, token, model="claude-test-model", workers=1, home=self._home())
        self.assertEqual(again["recorded"], 0)

    def test_invalid_answer_is_logged_and_job_stays_prepared(self):
        cli, token = self.cli("bad")
        result = agent_exec.run_cli(self.output, cli, token, model="claude-test-model", workers=1, home=self._home())
        self.assertEqual((result["recorded"], result["invalid"]), (0, 1))
        self.assertEqual(bulk.read(self.store / self.job / "state.json")["state"], "prepared")
        logged = bulk.read(self.output / "cli-runs" / f"{self.job}.1.json")
        self.assertEqual(logged["state"], "invalid")

    def test_token_file_must_be_private(self):
        cli, token = self.cli("ok")
        token.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "chmod 600"):
            agent_exec.run_cli(self.output, cli, token)

    def test_cli_directory_uses_newest_executable_version(self):
        versions = self.base / "ccd-cli"
        versions.mkdir()
        with self.assertRaisesRegex(ValueError, "No executable CLI"):
            agent_exec.resolve_cli(versions)
        old, new, partial = versions / "2.1.1-aaa", versions / "2.1.2-bbb", versions / "2.1.3-ccc.zst.part"
        for index, path in enumerate((old, new, partial)):
            path.write_text("#!/bin/sh\n")
            os.utime(path, (1000 + index, 1000 + index))
        old.chmod(0o755)
        new.chmod(0o755)
        self.assertEqual(agent_exec.resolve_cli(versions), new)  # the newer download is not executable yet
        self.assertEqual(agent_exec.resolve_cli(old), old)
        with self.assertRaisesRegex(ValueError, "not an executable"):
            agent_exec.resolve_cli(partial)
        cli, token = self.cli("fenced")
        result = agent_exec.run_cli(self.output, cli.parent, token, model="claude-test-model", workers=1, home=self._home())
        self.assertEqual(result["cli_path"], str(cli))

    def _home(self):
        home = self.base / "home"
        home.mkdir(exist_ok=True)
        return home
