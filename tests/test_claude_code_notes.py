"""Claude Code snapshots through the selection batch and notes-init path.

Live session logs keep growing, so every snapshot has a new commit and catalog even when a session's
own messages are unchanged. A later batch then reuses the sealed jobs of the earlier one, whose
input.json still names the earlier snapshot. notes.initialize must accept that, and must still refuse a
candidate whose source is another conversation or whose referenced messages changed.
"""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from chatgpt_pipeline import bulk, notes
from chatgpt_pipeline.incremental import latest_commit, prepare_batch
from chatgpt_pipeline.verify import encoded
from test_claude_code_snapshot import S1, S2, Fixture, human, write_session, session_two


class ClaudeCodeNotesInitTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture()
        self.addCleanup(self.fixture.close)
        self.base = Path(self.fixture.tmp.name)
        module = patch.object(bulk, "__file__", str(self.base / "src/chatgpt_pipeline/bulk.py"))
        module.start()
        self.addCleanup(module.stop)
        self.root = self.fixture.build()["account_root"]
        self.first_commit = latest_commit(self.root)
        self.first = self.base / "runtime/batch-first"
        prepare_batch(self.root, self.first, new_source=True, commit=self.first_commit)
        self.selection = self.keep_first_user_message(self.first)
        bulk.export(self.first)

    def respond(self, directory, result):
        response = {"id": "test-response", "model": bulk.MODEL, "usage": {"cost": 0.001, "prompt_tokens": 20},
                    "choices": [{"finish_reason": "stop", "message": {"content": encoded(result).decode()}}]}
        bulk.save(directory / "attempt.json", {"reserved_usd": "0.01"})
        bulk.save(directory / "receipt.json", {"http_status": 200})
        bulk.atomic_bytes(directory / "response.raw", encoded(response))
        bulk.recover(directory)

    def entry(self, batch, conversation=S1):
        _, manifest, store = bulk.batch(batch)
        return next(e for e in manifest["conversations"] if e["source"]["conversation_id"] == conversation), manifest, store

    def keep_first_user_message(self, batch):
        entry, manifest, store = self.entry(batch)
        job = entry["jobs"][0]
        ref = next(r for r in bulk.read(store / job / "input.json")["messages"] if r["primary"] and r["role"] == "user")
        selection = {"disposition": "keep", "reason": "Own interview reflection", "items": [
            {"title": "面试复盘", "summary": "一致性哈希没答好。", "user_message_ids": [ref["id"]], "related_message_ids": []}]}
        self.respond(store / job, selection)
        _, reviews = bulk.member_jobs(manifest, store, create_reviews=True)
        self.respond(store / reviews[job], selection)
        return selection

    def snapshot_again(self):
        """A later snapshot after another session grew; the selected session's bytes are unchanged."""
        write_session(self.fixture.logs, S2, session_two() + [human("k3", "k2", "后来又补充了一句", 50, session=S2)])
        self.fixture.build()
        commit = latest_commit(self.root)
        self.assertNotEqual(commit, self.first_commit)
        return commit

    def test_later_snapshot_reuses_jobs_and_initializes(self):
        second = self.base / "runtime/batch-second"
        prepare_batch(self.root, second, new_source=True, commit=self.snapshot_again())
        first_entry, _, _ = self.entry(self.first)
        second_entry, _, _ = self.entry(second)
        self.assertEqual(second_entry["jobs"], first_entry["jobs"])
        self.assertNotEqual(second_entry["source"]["commit_sha256"], first_entry["source"]["commit_sha256"])
        self.assertEqual(second_entry["source"]["byte_sha256"], first_entry["source"]["byte_sha256"])
        bulk.export(second)
        directory = self.base / "runtime/workbench-second"
        notes.initialize(second, directory)
        workspace = notes.Workspace(directory)
        items = workspace.list()["items"]
        self.assertEqual(len(items), 1)
        candidate = json.loads(workspace.item(items[0]["id"])["candidate"])
        self.assertEqual(candidate["source"], second_entry["source"])
        bundle = notes.prepare_bundle(workspace, items[0]["id"], {"bundle_item_ids": [items[0]["id"]]})
        self.assertEqual(bundle["sources"], [second_entry["source"]])

    def test_candidate_pointing_at_another_conversation_is_refused(self):
        second = self.base / "runtime/batch-second"
        prepare_batch(self.root, second, new_source=True, commit=self.snapshot_again())
        bulk.export(second)
        other, _, _ = self.entry(second, S2)
        path = second / "selection.json"
        selected = bulk.read(path)
        self.assertEqual(len(selected), 1)
        selected[0] = {**selected[0], "source": other["source"], "conversation_id": S2}
        bulk.save(path, selected)
        with self.assertRaisesRegex(ValueError, "Selection content/source mismatch"):
            notes.initialize(second, self.base / "runtime/workbench-forged")

    def test_candidate_pointing_at_a_snapshot_with_changed_messages_is_refused(self):
        # The selected message is edited in the live log: the new snapshot no longer matches the sealed refs.
        path = self.fixture.logs / f"{S1}.jsonl"
        path.write_text(path.read_text(encoding="utf-8").replace("答得不好", "答得还行"), encoding="utf-8")
        self.fixture.build()
        changed = self.base / "runtime/batch-changed"
        prepare_batch(self.root, changed, new_source=True, commit=latest_commit(self.root))
        changed_entry, _, _ = self.entry(changed)
        first_entry, _, _ = self.entry(self.first)
        self.assertNotEqual(changed_entry["jobs"][0], first_entry["jobs"][0])  # different content, new job
        # A candidate of the first batch re-pointed at the edited snapshot is refused by content, not by snapshot.
        selection = self.first / "selection.json"
        selected = bulk.read(selection)
        selected[0] = {**selected[0], "source": changed_entry["source"]}
        bulk.save(selection, selected)
        with self.assertRaisesRegex(ValueError, "Source message/role/content mismatch"):
            notes.initialize(self.first, self.base / "runtime/workbench-changed")


if __name__ == "__main__":
    unittest.main()
