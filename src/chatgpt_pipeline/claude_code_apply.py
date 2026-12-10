"""Apply the rows of a Claude Code batch's filing plan that a person approved.

The plan is the batch's ``classify/<row>.json`` files (one per kept item), each with a category:

- ``a``: already written into the Library during the session; register the source on each covering note
  (``cover-source``, guarded by the note's SHA256 recorded in the plan);
- ``b``/``c``: import the reviewed draft as a new Inbox note with source id ``claude-code:<session>:<first
  message>``; ``b`` rows may also register already covered parts on existing notes;
- ``d``: skipped.

Without ``--apply`` nothing is written: covers are previewed with the Library's own token check and imports
are checked against the source registry, the draft's secret scan and its title. With ``--apply`` each
row is written and read back, and one line per step is appended to ``<batch>/apply-log.jsonl``.
A note edited since the plan was made fails its hash guard and is reported, never overwritten.
"""
from datetime import datetime, timezone
import json
from pathlib import Path
import re

from . import archive, redact
from .verify import require

ACTOR = "claude-code-agent"
ROW = re.compile(r"(?:\d+|p\d+)")
ACTIONS = {"a": "cover-source", "b": "import-inbox", "c": "import-inbox", "d": "skip"}


def _label(value):
    return str(value) if isinstance(value, str) else f"{int(value):02d}"


def load_plan(batch):
    rows = {}
    for path in sorted((Path(batch) / "classify").glob("*.json")):
        row = json.loads(path.read_text(encoding="utf-8"))
        require(path.stem == _label(row.get("position")), f"Row file name does not match its position: {path.name}")
        require(row.get("category") in ACTIONS and row.get("action") == ACTIONS[row["category"]],
                f"Row {path.stem}: category and action disagree")
        rows[path.stem] = row
    require(rows, "No classify/*.json rows in the batch")
    return rows


def select(rows, wanted):
    """Row labels from tokens: 4, 04, p1, or a whole category a/b/c."""
    chosen = []
    for token in wanted:
        token = token.strip()
        if token in ("a", "b", "c"):
            chosen += [label for label, row in rows.items() if row["category"] == token]
            continue
        require(ROW.fullmatch(token), f"Unknown row: {token}")
        label = token if token.startswith("p") else f"{int(token):02d}"
        require(label in rows, f"No such row: {token}")
        chosen.append(label)
    return list(dict.fromkeys(chosen))


def _selection_item(batch, row):
    if isinstance(row["position"], int):
        items = json.loads((Path(batch) / "selection.json").read_bytes())
        return items[row["position"]]
    return None


def _conversation(batch, row):
    item = _selection_item(batch, row)
    if item is not None:
        allowed = {e["source_message_id"] for e in item["evidence"] if e.get("role") == "user"}
        require(set(row.get("messages") or []) <= allowed, f"Row {_label(row['position'])}: messages outside the item")
        return item["conversation_id"]
    require(isinstance(row.get("conversation_id"), str), f"Row {row['position']}: needs conversation_id")
    return row["conversation_id"]


def _draft(batch, row):
    path = (Path(batch) / row["draft"]).resolve()
    require(path.is_relative_to((Path(batch) / "drafts").resolve()), "Draft outside the batch drafts directory")
    markdown = path.read_text(encoding="utf-8")
    require(not redact.scan(markdown) and "[REDACTED" not in markdown, f"Draft {row['draft']} contains secret-like text")
    require(markdown.lstrip().startswith("# "), f"Draft {row['draft']} must start with its title heading")
    return markdown


def _now():
    return datetime.now(timezone.utc).isoformat()


def apply_rows(batch, labels, *, vault, account_root, apply=False):
    from markdown_library import Library, LibraryError
    from markdown_library.source_coverage import cover_source
    rows = load_plan(batch)
    library = Library(vault).validate()
    state = json.loads((Path(vault) / ".markdown-library" / "state.json").read_bytes())
    batch_name = Path(batch).resolve().name
    log = Path(batch) / "apply-log.jsonl"
    report = []

    def record(entry):
        report.append(entry)
        if apply:
            with log.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(dict(entry, at=_now()), ensure_ascii=False) + "\n")

    for label in labels:
        row = rows[label]
        if row["category"] == "d":
            record({"row": label, "step": "skip"})
            continue
        try:
            conversation = _conversation(batch, row)
            for cover in row.get("covers") or []:
                messages = cover.get("messages") or row["messages"]
                evidence = archive.covered_evidence(
                    account_root, conversation=conversation, message_ids=messages, actor=ACTOR,
                    decision=f"{batch_name} 第 {label} 条：会话中已写入本篇，只登记来源")
                result = cover_source(library, cover["id"], evidence, expected_hash=cover["sha256"])
                if apply and result["outcome"] == "new":
                    result = cover_source(library, cover["id"], evidence, expected_hash=cover["sha256"],
                                          apply=True, expected_token=result["token"])
                record({"row": label, "step": "cover-source", "id": cover["id"], "path": result["path"],
                        "outcome": result["outcome"], "status": result.get("status"),
                        "readback": result.get("readback_verified")})
            if row["category"] in ("b", "c"):
                markdown = _draft(batch, row)
                source_id = f"claude-code:{conversation}:{row['messages'][0]}"
                merge = row.get("merge_into") or {}
                decision = f"{batch_name} 第 {label} 条：新建收件箱稿，待本人审" + (
                    f"；建议并入《{merge['title']}》（{merge['id']}）" if merge.get("id") else "")
                evidence = archive.covered_evidence(account_root, conversation=conversation,
                                                    message_ids=row["messages"], actor=ACTOR, decision=decision)
                existing = state.get("sources", {}).get(source_id)
                if not apply:
                    record({"row": label, "step": "import", "title": row["draft_title"], "source_id": source_id,
                            "outcome": "existing" if existing else "would_create",
                            **({"id": existing.get("id")} if isinstance(existing, dict) else {})})
                    continue
                result = library.import_note(markdown, source_id=source_id, title=row["draft_title"], source=evidence)
                current = library.get(result["id"])
                record({"row": label, "step": "import", "id": result["id"], "path": result["path"],
                        "outcome": result["outcome"], "source_id": source_id, "sha256": result["sha256"],
                        "readback": "match" if current["sha256"] == result["sha256"] else "changed"})
        except (LibraryError, ValueError, KeyError, OSError) as error:
            record({"row": label, "step": "error", "error": f"{type(error).__name__}: {error}"})
    return {"applied": apply, "rows": len(labels), "steps": report,
            "errors": sum(1 for entry in report if entry["step"] == "error"),
            **({"log": str(log)} if apply else {})}


CATEGORY_HEADINGS = {
    "a": "a 会话里已写进库：只登记来源（cover-source）",
    "b": "b 库里有相关笔记、但有新内容：新建收件箱稿，建议并入",
    "c": "c 库里没有：新建收件箱稿",
    "d": "d 对 Agent 的指令或工程过程：跳过",
}


def _cell(value):
    return str(value or "").replace("|", "｜").replace("\n", " ").strip()


def render_summary(batch, *, title=None):
    """A readable Markdown overview of the plan: totals, then one line per row grouped by category."""
    rows = load_plan(batch)
    counts = {c: sum(1 for r in rows.values() if r["category"] == c) for c in CATEGORY_HEADINGS}
    drafts = sum(1 for r in rows.values() if r.get("draft"))
    lines = [f"# {title or Path(batch).resolve().name} 入库建议", "",
             f"共 {len(rows)} 条：a {counts['a']}、b {counts['b']}、c {counts['c']}、d {counts['d']}；草稿 {drafts} 篇。", ""]
    for category, heading in CATEGORY_HEADINGS.items():
        chosen = sorted((label, row) for label, row in rows.items() if row["category"] == category)
        if not chosen:
            continue
        lines += [f"## {heading}（{len(chosen)}）", "", "| 行 | 日期 | 内容 | 建议 | 目标 |", "|---|---|---|---|---|"]
        for label, row in chosen:
            if category == "a":
                target = "；".join(f"《{c.get('title')}》`{c.get('id')}`" for c in row.get("covers") or [])
                action = "cover-source"
            elif category in ("b", "c"):
                merge = row.get("merge_into") or {}
                target = f"稿 `{row.get('draft')}`《{row.get('draft_title')}》"
                if merge.get("title"):
                    target += f"，建议并入《{merge['title']}》`{merge.get('id')}`"
                covered = "；".join(f"《{c.get('title')}》" for c in row.get("covers") or [])
                if covered:
                    target += f"；已覆盖部分登记到 {covered}"
                action = "新建收件箱稿"
            else:
                target, action = "", "跳过"
            lines.append(f"| {label} | {_cell(row.get('date'))} | {_cell(row.get('one_line'))} | {action} | {_cell(target)} |")
        lines.append("")
    return "\n".join(lines)
