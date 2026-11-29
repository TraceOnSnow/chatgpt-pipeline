import copy
from pathlib import Path
import sqlite3
import tempfile
import unittest

from chatgpt_pipeline.incremental import plan
from chatgpt_pipeline.index import ingest
from chatgpt_pipeline.normalize import normalize
from chatgpt_pipeline.verify import encoded, mapping_hash, sha, verify

CHAT = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
ROOT = "00000000-0000-4000-8000-000000000000"


def raw_message(uuid, sender, parent, content, **extra):
    return {"uuid": uuid, "sender": sender, "parent_message_uuid": parent, "text": "", "content": content,
            "created_at": "2026-11-20T08:00:00.000000Z", "attachments": [], "files": [], "truncated": False, **extra}


def claude_raw(leaf="a2"):
    paste = {"id": "p1", "file_name": "", "file_type": "txt", "file_size": 20,
             "extracted_content": "粘贴的长段原文", "created_at": "2026-11-20T08:00:00Z"}
    messages = [
        raw_message("u1", "human", ROOT, [{"type": "text", "text": "帮我复盘面试"}], attachments=[paste]),
        raw_message("a1", "assistant", "u1", [{"type": "thinking", "thinking": "..."},
                                              {"type": "text", "text": "旧回答"}]),
        raw_message("a2", "assistant", "u1", [{"type": "thinking", "thinking": "..."},
                                              {"type": "tool_use", "name": "search", "input": {}},
                                              {"type": "tool_result", "content": []},
                                              {"type": "text", "text": "第一段"},
                                              {"type": "text", "text": "第二段"}]),
        raw_message("u2", "human", "a2", [{"type": "text", "text": "继续"}]),
        raw_message("a3", "assistant", "u2", [{"type": "tool_use", "name": "search", "input": {}},
                                              {"type": "tool_result", "content": []}]),
    ]
    chain = {"a2": ["u1", "a2"], "a3": ["u1", "a2", "u2", "a3"]}[leaf]
    return {"uuid": CHAT, "name": "复盘", "current_leaf_message_uuid": leaf, "chat_messages": messages}, chain


def claude_package(leaf="a2"):
    """Mirrors chatgpt-organizer's ClaudeStore export: raw JSON plus the page's current branch."""
    raw, chain = claude_raw(leaf)
    by_id = {m["uuid"]: m for m in raw["chat_messages"]}
    messages = [{"id": i, "role": "user" if by_id[i]["sender"] == "human" else "assistant",
                 "created": by_id[i]["created_at"], "content": copy.deepcopy(by_id[i]["content"]),
                 "text": "", "metadata": {"attachments": by_id[i]["attachments"]} if by_id[i]["attachments"] else {}}
                for i in chain]
    return {"schema_version": 1, "source": "claude", "untrusted_data": True, "conversation_id": CHAT,
            "url": "https://claude.ai/chat/" + CHAT, "raw": raw, "raw_sha256": sha(encoded(raw)),
            "content_sha256": mapping_hash(raw["chat_messages"]), "readable_status": "complete_current_branch",
            "messages": messages}


def publish(root, body, catalog_source="claude"):
    body["raw_sha256"] = sha(encoded(body["raw"]))
    obj = f"objects/{CHAT}/{body['raw_sha256']}.json"
    data = encoded(body)
    (root / obj).parent.mkdir(parents=True, exist_ok=True)
    (root / obj).write_bytes(data)
    entry = {"id": CHAT, "title": "复盘", "body_status": "current", "object": obj,
             "raw_sha256": body["raw_sha256"], "content_sha256": body["content_sha256"],
             "created": 1795000000.0, "updated": 1795000000.0}
    catalog = {"schema_version": 1, "account_key": root.name, "listing_complete": True,
               "bodies_complete": True, "body_count": 1, "conversations": [entry]}
    if catalog_source:
        catalog = {"source": catalog_source, **catalog}
    cat_data = encoded(catalog)
    (root / "catalogs").mkdir(exist_ok=True)
    (root / f"catalogs/{sha(cat_data)}.json").write_bytes(cat_data)
    (root / "catalog.json").write_bytes(cat_data)
    commit = {"schema_version": 1, "type": "chatgpt-upload-commit", "account_key": root.name,
              "catalog": f"catalogs/{sha(cat_data)}.json", "catalog_sha256": sha(cat_data), "object_count": 1,
              "objects": [{"path": obj, "size": len(data), "sha256": sha(data)}]}
    commit_data = encoded(commit)
    (root / "commits").mkdir(exist_ok=True)
    path = root / "commits" / (sha(commit_data) + ".commit.json")
    path.write_bytes(commit_data)
    return path


class ClaudeNormalizeTests(unittest.TestCase):
    def test_current_branch_text_paste_and_exclusions(self):
        result = normalize(claude_package("a3"))
        self.assertEqual(result["state"], "ready", result["issues"])
        self.assertEqual([m["id"] for m in result["messages"]], ["u1", "a2", "u2", "a3"])
        first, answer, _, tools = result["messages"]
        # Pasted text becomes part of the user's own message; named files stay references only.
        self.assertEqual(first["text"], "帮我复盘面试\n\n粘贴的长段原文")
        self.assertTrue(first["attachments"][0]["inlined_as_text"])
        self.assertEqual(answer["text"], "第一段\n\n第二段")  # thinking and tool blocks never reach the text
        self.assertIsNone(answer["exclusion"])
        self.assertEqual(tools["exclusion"], "tool_call")
        self.assertEqual(first["created"], 1795161600.0)  # 2026-11-20T08:00Z
        self.assertEqual([m["id"] for m in result["analysis_messages"]], ["u1", "a2", "u2"])
        # The other answer to u1 stays in raw but is not on the analysed branch.
        self.assertNotIn("a1", [m["id"] for m in result["messages"]])

    def test_fingerprint_is_source_scoped_and_content_sensitive(self):
        base = normalize(claude_package())["input_fingerprint"]
        changed = claude_package()
        changed["raw"]["chat_messages"][3]["content"][0]["text"] = "改过"
        self.assertEqual(normalize(changed)["input_fingerprint"], base)  # u2 is off the a2 branch
        changed = claude_package()
        changed["messages"][0]["content"][0]["text"] = "改过"
        self.assertEqual(normalize(changed)["state"], "blocked")  # page branch disagrees with raw

    def test_broken_or_mismatched_branches_block(self):
        broken = claude_package()
        broken["raw"]["chat_messages"][0]["parent_message_uuid"] = "deleted"
        self.assertIn("broken_branch", normalize(broken)["issues"])
        other = claude_package()
        other["raw"]["current_leaf_message_uuid"] = "a1"
        self.assertIn("branch_message_mismatch", normalize(other)["issues"])
        truncated = claude_package()
        truncated["raw"]["chat_messages"][2]["truncated"] = True
        self.assertIn("a2:truncated_message", normalize(truncated)["issues"])
        unknown = claude_package()
        for target in (unknown["raw"]["chat_messages"][2], {"content": unknown["messages"][1]["content"]}):
            target["content"].append({"type": "voice_note"})
        self.assertIn("a2:unknown_content_type", normalize(unknown)["issues"])

    def test_lone_message_without_leaf_pointer(self):
        package = claude_package()
        raw = package["raw"]
        raw["chat_messages"] = raw["chat_messages"][:1]
        del raw["current_leaf_message_uuid"]
        package["messages"] = package["messages"][:1]
        result = normalize(package)
        self.assertEqual(result["state"], "ready", result["issues"])


class ClaudeVerifyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.exports = Path(self.temp.name) / "exports"
        self.root = self.exports / ("c" * 64)
        self.root.mkdir(parents=True)

    def test_verifies_and_indexes(self):
        commit = publish(self.root, claude_package())
        self.assertEqual(verify(self.root, commit)["catalog"]["source"], "claude")
        report = ingest(self.exports, Path(self.temp.name) / "index.sqlite3")
        self.assertTrue(report["accounts"][0]["current_updated"], report)
        with sqlite3.connect(Path(self.temp.name) / "index.sqlite3") as db:
            self.assertEqual(db.execute("SELECT state FROM normalizations").fetchall(), [("ready",)])
            self.assertEqual(db.execute("SELECT url FROM objects").fetchone()[0], "https://claude.ai/chat/" + CHAT)

    def test_rejects_mixed_or_tampered_sources(self):
        cases = {"Unsupported package": (claude_package(), None),
                 "Unsupported catalog source": (claude_package(), "gemini")}
        changed = claude_package()
        changed["raw"]["chat_messages"][0]["content"][0]["text"] = "改过"
        cases["Content checksum mismatch"] = (changed, "claude")
        changed = claude_package()
        changed["url"] = "https://example.com/chat/" + CHAT
        cases["Unexpected source URL"] = (changed, "claude")
        changed = claude_package()
        changed["raw"]["uuid"] = "bbbbbbbb-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        cases["Raw conversation mismatch"] = (changed, "claude")
        for expected, (body, source) in cases.items():
            with self.subTest(expected), tempfile.TemporaryDirectory() as temp:
                root = Path(temp) / ("c" * 64)
                root.mkdir()
                commit = publish(root, body, source)
                with self.assertRaisesRegex(ValueError, expected):
                    verify(root, commit)

    def test_new_source_plan_counts_everything_once(self):
        publish(self.root, claude_package("a3"))
        with self.assertRaisesRegex(ValueError, "No processed baseline"):
            plan(self.root)
        result = plan(self.root, new_source=True)
        self.assertEqual(result["baseline"]["treated_as_processed"], "nothing")
        self.assertEqual(result["counts"]["new_conversations"], 1)
        self.assertEqual(result["counts"]["unprocessed_user_messages"], 2)
        self.assertEqual(result["model_calls"], 0)
        self.assertEqual(result["gaps"], [])
        with self.assertRaisesRegex(ValueError, "excludes --baseline-catalog"):
            plan(self.root, new_source=True, baseline_catalogs=[self.root / "catalog.json"])


if __name__ == "__main__":
    unittest.main()
