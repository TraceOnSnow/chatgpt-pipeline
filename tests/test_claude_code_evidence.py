import io
import json
from pathlib import Path
from unittest.mock import patch

from chatgpt_pipeline import claude_code, claude_code_evidence
from chatgpt_pipeline.cli import main

from test_claude_code import (NOTE_A, NOTE_B, SESSION, VAULT, SessionDirTest, assistant, human, other_user,
                              tool_call)

CLI = f".venv/bin/markdown-library --vault {VAULT}"
NOTE_C = "cccccccc-dddd-4eee-8fff-000000000000"


def result(uuid, parent, tool_use, content, error=False):
    return other_user(uuid, parent, [{"type": "tool_result", "tool_use_id": "tu-" + tool_use, "content": content,
                                      "is_error": error}])


def item(*uuids, title="T"):
    return {"conversation_id": SESSION, "title": title, "job_id": "j",
            "evidence": [{"role": "user", "source_message_id": u} for u in uuids]
            + [{"role": "assistant", "source_message_id": "ignored"}]}


class ToolResultTests(SessionDirTest):
    def test_result_ids_paths_and_errors(self):
        found = claude_code.tool_result_evidence(
            {"content": [{"type": "text", "text": f"{NOTE_A} 00_收件箱/草稿 一.md\n$V/10_个人记录/x.md; "
                                                  f"{VAULT}/20_项目/y.md"}], "is_error": False})
        self.assertEqual(found, {"error": False, "ids": [NOTE_A],
                                 "paths": ["00_收件箱/草稿 一.md", "10_个人记录/x.md", "20_项目/y.md"]})
        self.assertTrue(claude_code.tool_result_evidence({"content": "Exit code 1", "is_error": True})["error"])

    def test_command_paths_with_a_shell_variable(self):
        found = claude_code.bash_library_writes(f'{CLI} replace {NOTE_A} "$V/10_个人记录/x.md" --expected-hash h')
        self.assertEqual(found[0]["vault_paths"], ["10_个人记录/x.md"])

    def test_results_attach_to_their_writes(self):
        self.write(SESSION, [
            human("u1", None, "Save this idea.", "2026-02-01T01:00:00Z"),
            tool_call("t1", "u1", "Bash", {"command": f"{CLI} create --title T /tmp/x.md | python3 -c 'print(1)'"}),
            result("r1", "t1", "t1", f"{NOTE_A} 00_收件箱/T.md"),
        ])
        write = self.by_uuid(self.extract(library_writes=True)[0])["u1"]["library_writes_heuristic"][0]
        self.assertEqual(write["result"], {"error": False, "ids": [NOTE_A], "paths": ["00_收件箱/T.md"]})


class LibraryEvidenceTests(SessionDirTest):
    def setUp(self):
        super().setUp()
        self.vault = self.base / "vault"
        (self.vault / ".markdown-library").mkdir(parents=True)
        (self.vault / ".markdown-library" / "state.json").write_text(json.dumps({"notes": {
            NOTE_A: {"path": "00_收件箱/T.md", "deleted": False},
            NOTE_B: {"path": "10_个人记录/moved.md", "deleted": False},
            NOTE_C: {"path": "90_归档/gone.md", "deleted": True}}}), encoding="utf-8")
        self.write(SESSION, [
            human("u1", None, "An idea worth keeping.", "2026-02-01T01:00:00Z"),
            assistant("a1", "u1", "Noted."),
            human("u2", "a1", "Now save it.", "2026-02-01T01:05:00Z"),
            tool_call("t1", "u2", "Bash", {"command": f"{CLI} create --title T /tmp/x.md"}),
            result("r1", "t1", "t1", f'{{"id": "{NOTE_A}", "path": "00_收件箱/T.md"}}'),
            human("u3", "r1", "Another thought.", "2026-02-01T02:00:00Z"),
            tool_call("t2", "u3", "Bash", {"command": f"{CLI} replace {NOTE_B} /tmp/y.md --expected-hash h"}),
            result("r2", "t2", "t2", "Exit code 1\nhash mismatch", error=True),
            human("u4", "r2", "Tidy things.", "2026-02-01T03:00:00Z"),
            tool_call("t3", "u4", "Bash", {"command": f"{CLI} organize --request /tmp/o.json"}),
            human("u5", "t3", "Fix the moved note.", "2026-02-01T04:00:00Z"),
            tool_call("t4", "u5", "mcp__lib__edit_note", {"note_id": NOTE_B, "edits": [], "expected_hash": "h"}),
            result("r4", "t4", "t4", "ok"),
            human("u6", "r4", "Unrelated chat.", "2026-02-01T05:00:00Z"),
            human("u7", "u6", "More chat.", "2026-02-01T05:01:00Z"),
            human("u8", "u7", "Even more.", "2026-02-01T05:02:00Z"),
            human("u9", "u8", "Update the archived one.", "2026-02-01T05:03:00Z"),
            tool_call("t5", "u9", "Bash", {"command": f"{CLI} replace {NOTE_C} /tmp/z.md --expected-hash h"}),
            result("r5", "t5", "t5", "ok"),
        ])

    def evidence(self, items, **kwargs):
        return claude_code_evidence.library_evidence(self.sessions, items, vault=self.vault, **kwargs)

    def test_direct_following_failed_and_none(self):
        results, summary = self.evidence([item("u2"), item("u1"), item("u3"), item("u4"), item("u6"),
                                          item("missing"), item("u7")], follow=1)
        states = [r["state"] for r in results]
        self.assertEqual(states, ["written_direct", "written_following", "preview_or_failed_only",
                                  "written_following", "none", "messages_not_found", "none"])
        self.assertEqual(results[0]["notes"], [{"id": NOTE_A, "path": "00_收件箱/T.md", "deleted": False,
                                                "via": "direct"}])
        self.assertEqual(results[1]["notes"][0]["id"], NOTE_A)
        self.assertEqual(results[1]["following"][0]["message"], "u2")
        # A failed write never counts, but stays visible.
        self.assertEqual(results[2]["direct"][0]["result_error"], True)
        self.assertFalse(results[2]["direct"][0]["confirmed"])
        # The organize preview is not a content write; the next message's edit is.
        self.assertEqual(results[3]["notes"][0]["id"], NOTE_B)
        self.assertEqual(summary["states"]["written_direct"], 1)

    def test_follow_window_and_deleted_notes(self):
        results, _ = self.evidence([item("u6")], follow=3)
        self.assertEqual(results[0]["state"], "written_following")
        self.assertEqual(results[0]["notes"], [{"id": NOTE_C, "path": "90_归档/gone.md", "deleted": True,
                                                "via": "following"}])
        results, _ = self.evidence([item("u6")], follow=0)
        self.assertEqual(results[0]["state"], "none")

    def test_without_vault_ids_and_paths_are_unresolved(self):
        results, summary = claude_code_evidence.library_evidence(self.sessions, [item("u2")])
        self.assertFalse(summary["vault_resolved"])
        self.assertIn({"id": NOTE_A, "via": "direct"}, results[0]["notes"])
        self.assertIn({"path": "00_收件箱/T.md", "via": "direct"}, results[0]["notes"])

    def test_cli_writes_a_new_file_and_refuses_overwrite(self):
        batch = self.base / "batch"
        batch.mkdir()
        (batch / "selection.json").write_text(json.dumps([item("u2")]), encoding="utf-8")
        out = self.base / "evidence.json"
        argv = ["chatgpt-pipeline", "claude-code-library-evidence", "--batch", str(batch), "--dir", str(self.sessions),
                "--vault", str(self.vault), "--out", str(out)]
        with patch("sys.argv", argv), patch("sys.stdout", io.StringIO()):
            main()
        data = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(data["items"][0]["state"], "written_direct")
        before = out.read_bytes()
        with patch("sys.argv", argv), patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SystemExit):
                main()
        self.assertEqual(out.read_bytes(), before)
