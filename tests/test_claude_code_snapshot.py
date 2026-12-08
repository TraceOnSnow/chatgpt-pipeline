from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from chatgpt_pipeline import bulk, claude_code_snapshot as snap, redact
from chatgpt_pipeline.incremental import latest_commit, plan
from chatgpt_pipeline.normalize import normalize
from chatgpt_pipeline.verify import encoded, loads, verify

S1 = "00000000-0000-4000-8000-0000000000a1"
S2 = "00000000-0000-4000-8000-0000000000a2"   # resumed/forked from S1
AGENT = "00000000-0000-4000-8000-0000000000a3"  # started by another agent, no human turn
# Synthetic credentials built at run time, so no secret-shaped literal sits in the repository.
FAKE_ANTHROPIC = "sk-ant-" + "api03-" + "Zx7Qw2Er5Ty8Ui1Op4As6Df9Gh3Jk0Lm" + "Nb2Vc5Xz8"
FAKE_OAUTH_CODE = "4/" + "0Ab" + "Cd3Ef6Gh9Ij2Kl5Mn8Op1Qr4St7Uv0Wx3"


def t(minute):
    return f"2026-01-01T00:{minute:02d}:00.000Z"


def human(uuid, parent, text, minute, session=S1, **extra):
    return {"type": "user", "uuid": uuid, "parentUuid": parent, "sessionId": session, "timestamp": t(minute),
            "origin": {"kind": "human"}, "turnOrigin": "human", "clientPlatform": "desktop_app",
            "message": {"role": "user", "content": text}, **extra}


def user(uuid, parent, content, minute, session=S1, **extra):
    return {"type": "user", "uuid": uuid, "parentUuid": parent, "sessionId": session, "timestamp": t(minute),
            "message": {"role": "user", "content": content}, **extra}


def assistant(uuid, parent, minute, text=None, tool=None, session=S1, labels=None, thinking=False, **extra):
    content = []
    if thinking:
        content.append({"type": "thinking", "thinking": "private reasoning"})
    if text:
        content.append({"type": "text", "text": text})
    if tool:
        content.append({"type": "tool_use", "id": "tu-" + uuid, "name": tool, "input": {"command": "ls"}})
    if labels is not None:
        content.append({"type": "tool_use", "id": "w-" + uuid, "name": "mcp__ccd_turn__wrap_up",
                        "input": {"recap": "r", "actions": [{"label": label} for label in labels]}})
    return {"type": "assistant", "uuid": uuid, "parentUuid": parent, "sessionId": session, "timestamp": t(minute),
            "message": {"role": "assistant", "content": content}, **extra}


def queued(uuid, parent, prompt, minute, session=S1, kind="human"):
    return {"type": "attachment", "uuid": uuid, "parentUuid": parent, "sessionId": session, "timestamp": t(minute),
            "attachment": {"type": "queued_command", "prompt": prompt, "origin": {"kind": kind},
                           "humanTurn": kind == "human", "commandMode": "prompt"}}


def session_one():
    return [
        {"type": "custom-title", "customTitle": "Synthetic session", "sessionId": S1},
        human("h1", None, "<system-reminder>injected context</system-reminder>\n我今天面试被问到了一致性哈希，答得不好", 1),
        assistant("a1", "h1", 2, thinking=True, tool="Bash"),
        user("r1", "a1", [{"type": "tool_result", "tool_use_id": "tu-a1", "content": "file list"}], 2,
             toolUseResult={"stdout": "x"}),
        assistant("a2", "r1", 3, text="中间说明：我先看一下文件。"),
        queued("q1", "a2", "顺便记一下：我更喜欢先写测试", 3),
        queued("q2", "a2", "<task-notification>done</task-notification>", 3, kind="task-notification"),
        user("n1", "a2", "<task-notification>agent finished</task-notification>", 4,
             origin={"kind": "task-notification"}),
        user("p1", "a2", "peer says the user wants X", 4, origin={"kind": "peer"}, isMeta=True),
        user("m1", "a2", [{"type": "text", "text": "Base directory for this skill: /x\nSkill body"}], 4, isMeta=True),
        assistant("a3", "m1", 5, text="最终回复：" + "很长" * 600, labels=["提交并推送", "先不提交"]),
        human("h2", "a3", "提交并推送", 6),
        assistant("a4", "h2", 7, text="已提交。"),
        human("h3", "a4", "我的 key 是 " + FAKE_ANTHROPIC + " 帮我配上", 8),
        assistant("a5", "h3", 9, text="好的，已配置（不会回显密钥）。"),
        human("h4", "a5", FAKE_OAUTH_CODE, 10),
        user("c1", "a5", "This session is being continued from a previous conversation. 本人说过要记下面试", 11,
             isCompactSummary=True, isVisibleInTranscriptOnly=True),
        human("h5", "c1", "<command-message>long-run</command-message>\n<command-name>/long-run</command-name>\n"
                          "<command-args>做到三点</command-args>", 12),
        user("i1", "h5", [{"type": "text", "text": "[Request interrupted by user]"}], 12),
        human("h6", "i1", "<command-message>compact</command-message>\n<command-name>/compact</command-name>", 13),
        human("h7", "h6", [{"type": "image", "source": {"type": "base64", "data": "AAAA"}}], 14),
        assistant("a6", "h7", 15, text="看到了截图。"),
        user("n2", "a6", "<task-notification>background job done</task-notification>", 16,
             origin={"kind": "task-notification"}, turnOrigin="task_notification"),
        assistant("a7", "n2", 17, text="后台任务完成了（这是回复通知，不是回复本人）。"),
        human("h8", "a7", [{"type": "text", "text": "前半句<system-reminder>mid injection</system-reminder>后半句"}], 18),
        human("b1", "h8", "<bash-input>env</bash-input>", 19),
        human("b2", "b1", "<bash-stdout>HOME=/x\nSECRET_THING=1</bash-stdout><bash-stderr></bash-stderr>", 19),
        assistant("a8", "b2", 20, text="这是最后一轮还没结束时的回复。"),
        {"type": "last-prompt", "lastPrompt": "copy of a human prompt that must not be read", "sessionId": S1},
        assistant("s1", "h7", 15, text="sidechain text", isSidechain=True),
    ]


def session_two():
    # A resumed copy: S1's first turn copied with its own sessionId, then new S2 records.
    return [
        human("h1", None, "<system-reminder>injected context</system-reminder>\n我今天面试被问到了一致性哈希，答得不好", 1),
        assistant("a2", "h1", 3, text="中间说明：我先看一下文件。"),
        human("k1", "a2", "接着上次的说：我决定先投游戏公司", 30, session=S2),
        assistant("k2", "k1", 31, text="明白。", session=S2),
    ]


def write_session(directory, name, records, partial=None):
    data = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
    if partial is not None:
        data += json.dumps(partial, ensure_ascii=False)  # no trailing newline: still being written
    (directory / f"{name}.jsonl").write_text(data, encoding="utf-8")


class Fixture:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.logs = base / "logs"
        self.logs.mkdir()
        self.runtime = base / "runtime"
        self.runtime.mkdir()
        write_session(self.logs, S1, session_one(),
                      partial=human("late", "a6", "half written line", 40))
        write_session(self.logs, S2, session_two())
        write_session(self.logs, AGENT, [
            user("g1", None, "Agent-written task prompt", 1, session=AGENT, turnOrigin="host_synthetic"),
            assistant("g2", "g1", 2, text="done", session=AGENT)])
        sub = self.logs / S1 / "subagents"
        sub.mkdir(parents=True)
        write_session(sub, "agent-x", [human("z1", None, "subagent prompt from the main agent", 5)])
        self.patch = mock.patch.object(snap, "_runtime_root", lambda value: Path(value))

    def build(self, **options):
        with self.patch:
            return snap.snapshot(self.logs, self.runtime / "snapshots", **options)

    def close(self):
        self.tmp.cleanup()


def package_for(root, session):
    catalog = loads((Path(root) / "catalog.json").read_bytes())
    entry = next(e for e in catalog["conversations"] if e["id"] == session)
    return loads((Path(root) / entry["object"]).read_bytes()), entry, catalog


class RedactTest(unittest.TestCase):
    def test_provider_formats_and_keyword_values(self):
        cases = {
            FAKE_ANTHROPIC: "anthropic_key",
            FAKE_OAUTH_CODE: "google_oauth_code",
            "AIza" + "Sy" + "Ab3De6Gh9Jk2Mn5Pq8St1Vw4Yz7Bc0EfHi": "google_api_key",
            "gh" + "p_" + "Ab3De6Gh9Jk2Mn5Pq8St1Vw4Yz7Bc0EfHi12": "github_token",
            "ya29." + "a0Ab3De6Gh9Jk2Mn5Pq8St1Vw4Yz": "google_oauth_access_token",
            "https://bob:" + "s3cr3tpass" + "@example.com/x": "url_credentials",
            "Authorization: Bearer " + "Ab3De6Gh9Jk2Mn5Pq8": "bearer_token",
        }
        for secret, rule in cases.items():
            with self.subTest(rule=rule):
                text, found = redact.redact(f"前文 {secret} 后文")
                self.assertIn(rule, found)
                self.assertNotIn(secret.split("://")[-1].split("@")[0][-8:], text.replace("[REDACTED:" + rule + "]", ""))
        text, found = redact.redact("数据库密码是 Hx7kQ2pZ 别外传")
        self.assertEqual(found, {"keyword_assignment": 1})
        self.assertNotIn("Hx7kQ2pZ", text)

    def test_ordinary_text_is_untouched(self):
        samples = ["用 password manager 管理", "commit 0d75988 与 sha " + "ab12" * 16,
                   "会话 00000000-0000-4000-8000-00000000000a", "路径 /home/user/projects/Some_Long_Module_Name2.py",
                   "token=get_token(config)", "sk-ant- 开头的密钥要排除", "API_KEY=${API_KEY}",
                   "密码：\n   `sudo systemctl restart x`", "cacheCreationEphemeral1hInputTokens: 12",
                   "the password is used for login", "密码是多少", "这个token数量大概是 128000",
                   "pwd /home/user2/projects", "https://github.com/example/repo-name/pull/12"]
        for sample in samples:
            with self.subTest(sample=sample):
                self.assertEqual(redact.redact(sample), (sample, {}))

    def test_idempotent_for_every_rule(self):
        samples = [FAKE_ANTHROPIC, FAKE_OAUTH_CODE, "postgres://admin:" + "Hunter2pass" + "@db.local/x",
                   "Bearer " + "Ab3De6Gh9Jk2Mn5Pq8", "密码是 Hx7kQ2pZ", "the password is " + "Tr0ub4dor9.",
                   "SG." + "abcdefghijklmnopqrstuv" + "." + "ABCDEFGHIJKLMNOPQRSTUV12",
                   "aws " + "wJalrXUtnFEMI/K7MDENG/bPxRfiCY" + "EXAMPLEKEY", "id " + "aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1dF"]
        for sample in samples:
            with self.subTest(sample=sample[:12]):
                once, found = redact.redact(sample)
                self.assertTrue(found)
                self.assertEqual(redact.redact(once), (once, {}))


class SnapshotTest(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture()

    def tearDown(self):
        self.fixture.close()

    def test_snapshot_verifies_and_keeps_only_own_messages(self):
        summary = self.fixture.build()
        root = summary["account_root"]
        verified = verify(root, latest_commit(root))
        self.assertEqual(verified["catalog"]["source"], "claude-code")
        self.assertEqual(summary["sessions"], 2)  # the agent-started session has no human message
        self.assertEqual(summary["sessions_without_user_messages"], 1)
        package, entry, catalog = package_for(root, S1)
        self.assertEqual(entry["title"], "Synthetic session")
        normalized = normalize(package)
        self.assertEqual(normalized["state"], "ready", normalized["issues"])
        by_id = {m["id"]: m for m in normalized["messages"]}
        analysis_ids = [m["id"] for m in normalized["analysis_messages"]]
        # a6 answers h7, not the task notification after it; a7 is dropped; a8 closes no turn yet.
        self.assertEqual(analysis_ids, ["h1", "q1", "a3", "a4", "h3", "a5", "h5", "a6", "h8"])
        self.assertEqual(by_id["h8"]["text"], "前半句后半句")
        self.assertEqual(by_id["h1"]["text"], "我今天面试被问到了一致性哈希，答得不好")
        self.assertEqual(by_id["h2"]["exclusion"], "button_reply")
        self.assertEqual(by_id["h4"]["exclusion"], "secret_only")
        self.assertEqual(by_id["h4"]["text"], "")
        self.assertEqual(by_id["h6"]["exclusion"], "slash_command_without_text")
        self.assertEqual(by_id["h7"]["exclusion"], "image_only")
        self.assertEqual(by_id["h5"]["text"], "/long-run 做到三点")
        # One assistant reply per human turn: the last text before the next human message, capped.
        self.assertNotIn("a2", by_id)
        self.assertTrue(by_id["a3"]["text"].startswith("最终回复："))
        self.assertLessEqual(len(by_id["a3"]["text"]), snap.ASSISTANT_CHARS + 60)
        self.assertEqual(by_id["a3"]["metadata"]["truncated_from_chars"], len("最终回复：") + 1200)
        # Nothing from tool results, notifications, peers, skills, summaries, sidechains or subagents.
        everything = json.dumps(package, ensure_ascii=False)
        for leaked in ("file list", "agent finished", "peer says", "mid injection", "SECRET_THING", "最后一轮",
                       "回复通知", "Skill body", "本人说过要记下面试",
                       "sidechain text", "subagent prompt", "copy of a human prompt", "private reasoning",
                       "injected context", "half written line", FAKE_ANTHROPIC, FAKE_OAUTH_CODE):
            self.assertNotIn(leaked, everything)
        self.assertEqual(package["raw"]["excluded_user_records"],
                         {"bash_input": 1, "bash_output": 1, "compact_summary": 1, "interrupt": 1,
                          "meta_or_skill_injection": 1, "peer": 1, "task_notification": 2, "tool_result": 1})
        self.assertEqual(by_id["h3"]["metadata"]["redactions"], {"anthropic_key": 1})
        self.assertEqual(catalog["snapshot"]["files"][0]["name"], S1 + ".jsonl")

    def test_resumed_copies_stay_with_their_session(self):
        root = self.fixture.build()["account_root"]
        first = [m["id"] for m in normalize(package_for(root, S1)[0])["messages"]]
        second = [m["id"] for m in normalize(package_for(root, S2)[0])["messages"]]
        self.assertIn("h1", first)
        self.assertEqual(second, ["k1"])  # k2 answers a turn that is still open

    def test_snapshot_is_reproducible_and_plan_reads_it_like_any_source(self):
        first = self.fixture.build()
        again = self.fixture.build()
        self.assertEqual(first["commit"], again["commit"])
        root = first["account_root"]
        result = plan(root, new_source=True, profile_path=None)
        self.assertEqual(result["counts"]["new_conversations"], 2)
        self.assertEqual(result["counts"]["unprocessed_user_messages"], 6)
        self.assertEqual(result["gaps"], [])
        self.assertTrue(all(row["estimate"]["screen_calls"] >= 1 for row in result["conversations"]))
        # The request the screening stage would build carries no redacted secret and no tool output.
        package = package_for(root, S1)[0]
        messages = normalize(package)["analysis_messages"]
        context, primary = next(bulk.chunk_messages(messages))
        _refs, request = bulk.build_request(context, primary)
        self.assertNotIn(FAKE_ANTHROPIC, encoded(request).decode())
        self.assertIn("[REDACTED:anthropic_key]", request["messages"][1]["content"])

    def test_cutoff_and_session_filter(self):
        summary = self.fixture.build(until=datetime(2026, 1, 1, 0, 9, tzinfo=timezone.utc), sessions_filter=[S1])
        package, _entry, catalog = package_for(summary["account_root"], S1)
        self.assertFalse(catalog["listing_complete"])
        self.assertEqual([c["id"] for c in catalog["conversations"]], [S1])
        ids = [r["uuid"] for r in package["raw"]["records"]]
        self.assertIn("h3", ids)
        self.assertNotIn("h4", ids)

    def test_tampering_and_unredacted_text_are_caught(self):
        root = self.fixture.build()["account_root"]
        package, entry, _ = package_for(root, S1)
        package["raw"]["records"][0]["text"] = "changed"
        with self.assertRaises(ValueError):
            path = Path(root) / entry["object"]
            path.write_bytes(encoded(package))
            verify(root, latest_commit(root))
        # A record holding a secret (e.g. rules changed after the snapshot) blocks the conversation.
        package, _entry, _ = package_for(root, S2)
        package["raw"]["records"][0]["text"] = "key " + FAKE_ANTHROPIC
        package["messages"] = snap.messages_from_records(package["raw"]["records"])
        result = normalize(package)
        self.assertEqual(result["state"], "blocked")
        self.assertTrue(any(issue.endswith("unredacted_secret") for issue in result["issues"]))

    def test_check_origin_detects_rewrites(self):
        root = self.fixture.build()["account_root"]
        catalog = snap.read_catalog(root)
        self.assertEqual({s["state"] for s in snap.check_origin(catalog)}, {"unchanged"})
        with open(self.fixture.logs / f"{S2}.jsonl", "a", encoding="utf-8") as handle:
            handle.write(json.dumps(human("k3", "k2", "appended later", 50, session=S2)) + "\n")
        self.assertEqual({s["state"] for s in snap.check_origin(catalog)}, {"unchanged"})
        path = self.fixture.logs / f"{S2}.jsonl"
        path.write_text(path.read_text(encoding="utf-8").replace("游戏公司", "别的公司"), encoding="utf-8")
        states = {s["file"]: s["state"] for s in snap.check_origin(catalog)}
        self.assertEqual(states[f"{S2}.jsonl"], "changed")

    def test_untrusted_session_ids_never_become_paths(self):
        write_session(self.fixture.logs, "evil", [human("e1", None, "我今天写了一点东西", 1, session="../evil"),
                                                   human("e2", "e1", "再来一句", 2, session="../evil")])
        summary = self.fixture.build()
        self.assertEqual(summary["invalid_session_ids"], 2)
        self.assertFalse((Path(summary["account_root"]) / "evil").exists())
        self.assertEqual(summary["sessions"], 2)

    def test_until_accepts_a_shanghai_day(self):
        self.assertEqual(snap.parse_until("2026-01-01"), datetime(2026, 1, 1, 16, tzinfo=timezone.utc))
        self.assertEqual(snap.parse_until("2026-01-01T08:00:00+08:00"), datetime(2026, 1, 1, tzinfo=timezone.utc))

    def test_snapshot_refuses_paths_outside_runtime(self):
        with self.assertRaises(ValueError):
            snap.snapshot(self.fixture.logs, "/tmp/elsewhere")


if __name__ == "__main__":
    unittest.main()
