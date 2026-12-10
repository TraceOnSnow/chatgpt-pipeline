import json
from pathlib import Path
import unittest

from markdown_library import Library

from chatgpt_pipeline import claude_code_apply as apply_plan
from chatgpt_pipeline.verify import loads

from test_claude_code_snapshot import FAKE_ANTHROPIC, S1, Fixture


class ApplyPlanTest(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture()
        self.addCleanup(self.fixture.close)
        self.account_root = Path(self.fixture.build()["account_root"])
        base = Path(self.fixture.tmp.name)
        self.vault = base / "vault"
        self.library = Library.initialize(self.vault)
        self.note = self.library.create("# 面试记录\n\n一致性哈希没答好。\n", title="面试记录")
        self.batch = base / "batch"
        (self.batch / "classify").mkdir(parents=True)
        (self.batch / "drafts").mkdir()
        (self.batch / "selection.json").write_text(json.dumps([{
            "conversation_id": S1, "title": "t", "evidence": [
                {"role": "user", "source_message_id": "h1"}, {"role": "user", "source_message_id": "q1"},
                {"role": "assistant", "source_message_id": "a3"}]}] * 4), encoding="utf-8")
        self.row(0, "a", covers=[{"id": self.note["id"], "path": self.note["path"], "title": "面试记录",
                                  "sha256": self.note["sha256"], "messages": ["h1"]}], messages=["h1"])
        (self.batch / "drafts" / "01-test.md").write_text("# 先写测试\n\n我更喜欢先写测试。\n", encoding="utf-8")
        self.row(1, "c", messages=["q1"], draft="drafts/01-test.md", draft_title="先写测试")
        self.row(2, "d", messages=[])
        (self.batch / "drafts" / "03-leak.md").write_text("# 配置\n\nkey " + FAKE_ANTHROPIC + "\n", encoding="utf-8")
        self.row(3, "c", messages=["q1"], draft="drafts/03-leak.md", draft_title="配置")

    def row(self, position, category, **fields):
        data = {"position": position, "category": category, "action": apply_plan.ACTIONS[category], **fields}
        (self.batch / "classify" / f"{position:02d}.json").write_text(json.dumps(data), encoding="utf-8")

    def run_rows(self, tokens, apply=False):
        rows = apply_plan.load_plan(self.batch)
        return apply_plan.apply_rows(self.batch, apply_plan.select(rows, tokens), vault=self.vault,
                                     account_root=self.account_root, apply=apply)

    def state_bytes(self):
        return (self.vault / ".markdown-library" / "state.json").read_bytes()

    def test_selection_tokens(self):
        rows = apply_plan.load_plan(self.batch)
        self.assertEqual(apply_plan.select(rows, ["c", "0", "01"]), ["01", "03", "00"])
        with self.assertRaises(ValueError):
            apply_plan.select(rows, ["9"])

    def test_preview_writes_nothing(self):
        before = self.state_bytes()
        result = self.run_rows(["0", "1", "2"])
        self.assertEqual([(s["row"], s["step"], s.get("outcome")) for s in result["steps"]],
                         [("00", "cover-source", "new"), ("01", "import", "would_create"), ("02", "skip", None)])
        self.assertEqual(self.state_bytes(), before)
        self.assertFalse((self.batch / "apply-log.jsonl").exists())

    def test_apply_covers_imports_and_is_idempotent(self):
        result = self.run_rows(["0", "1"], apply=True)
        self.assertEqual(result["errors"], 0)
        cover, imported = result["steps"]
        self.assertEqual((cover["status"], cover["readback"]), ("completed", True))
        self.assertEqual((imported["outcome"], imported["readback"]), ("created", "match"))
        self.assertEqual(imported["source_id"], f"claude-code:{S1}:q1")
        note = self.library.get(imported["id"])
        self.assertIn("我更喜欢先写测试", note["markdown"])
        state = loads(self.state_bytes())
        self.assertEqual(state["sources"][imported["source_id"]]["source"]["evidence"][0]["source_message_id"], "q1")
        again = self.run_rows(["0", "1"], apply=True)
        self.assertEqual([s["outcome"] for s in again["steps"]], ["existing", "existing"])
        self.assertEqual(len((self.batch / "apply-log.jsonl").read_text().splitlines()), 4)

    def test_secret_in_draft_and_changed_note_are_refused(self):
        result = self.run_rows(["3"], apply=True)
        self.assertEqual(result["steps"][0]["step"], "error")
        self.assertIn("secret", result["steps"][0]["error"])
        self.library.replace(self.note["id"], self.note["markdown"] + "\n本人后来补了一句。\n",
                             expected_hash=self.note["sha256"])
        before = self.state_bytes()
        result = self.run_rows(["0"], apply=True)
        self.assertEqual(result["steps"][0]["step"], "error")
        self.assertEqual(self.state_bytes(), before)

    def test_messages_must_belong_to_the_item(self):
        self.row(1, "c", messages=["h8-not-in-item"], draft="drafts/01-test.md", draft_title="先写测试")
        result = self.run_rows(["1"])
        self.assertEqual(result["steps"][0]["step"], "error")

    def test_cli_preview(self):
        import io
        from unittest.mock import patch
        from chatgpt_pipeline.cli import main
        argv = ["chatgpt-pipeline", "claude-code-apply", "--batch", str(self.batch), "--rows", "a,1",
                "--vault", str(self.vault), "--account-root", str(self.account_root)]
        out = io.StringIO()
        with patch("sys.argv", argv), patch("sys.stdout", out):
            main()
        report = json.loads(out.getvalue())
        self.assertFalse(report["applied"])
        self.assertEqual([s["step"] for s in report["steps"]], ["cover-source", "import"])

    def test_summary_groups_rows(self):
        text = apply_plan.render_summary(self.batch, title="t")
        self.assertIn("共 4 条：a 1、b 0、c 2、d 1；草稿 2 篇。", text)
        self.assertIn("| 00 |", text)
        self.assertIn("cover-source", text)
        self.assertLess(text.index("## a"), text.index("## c"))
