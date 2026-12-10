"""Claude Code session logs as a third source: a read-only, verifiable snapshot in the export layout.

The live logs (``<project>/<session>.jsonl``) are append-only, grow while sessions run and mix the
user's own words with tool output, injected context and agent traffic. This module streams them once,
keeps only

* the user's own messages (``type=user`` with ``origin.kind=human``, and ``queued_command``
  interjections typed mid-turn), classified with the rules in :mod:`claude_code`, and
* one assistant reply per human turn (the last assistant text before the next human message,
  capped), as context;

redacts secrets (:mod:`redact`) and writes the result as an upload commit with a catalog and one
package per session, exactly like the browser bridge does for ChatGPT and claude.ai. ``verify``,
``normalize`` (``current-branch-v1`` output shape), ``incremental-plan``/``incremental-prepare`` and
the selection stages then run unchanged. Subagent transcripts (subdirectories) are never read.
Nothing here calls a model or writes outside the snapshot root.
"""
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re

from . import claude_code, redact
from .verify import encoded, loads, mapping_hash, require, sha

SOURCE = "claude-code"
PROJECTION = "claude-code-projection-v1"
KINDS = ("human", "queued", "assistant")
ASSISTANT_CHARS = 800
MESSAGE_CHARS = 20000
DEFAULT_PROJECT = Path("/home/trace/.claude/projects/-home-trace-projects")
SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")
_REMINDER_SPAN = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
# Excluded user records after which the agent answers someone else (a background task or another session).
FREEZING = {"task_notification", "peer", "host_synthetic_or_agent_start", "non_human_origin", "host_injected"}


def account_key(project_dir):
    """Stable account identity for one Claude Code project directory."""
    return sha(("claude-code:" + str(Path(project_dir).absolute())).encode())


def _time(value):
    return claude_code._parse_time(value)


def _iso(moment):
    return claude_code._utc_text(moment)


def _cap(text, limit, label):
    if len(text) <= limit:
        return text, None
    return text[:limit] + f"\n…[{label}：原文 {len(text)} 字，此处只保留前 {limit} 字]", len(text)


class _FileScan:
    """Stream one session file up to a fixed byte size; collect projected records and counts."""

    def __init__(self, path, size, cutoff):
        self.path, self.size, self.cutoff = path, size, cutoff
        self.records, self.excluded, self.first_seen = [], {}, {}
        self.titles = {}
        self.sessions = Counter()
        self.turn_assistant = None
        self.turn_frozen = False
        self.turn_labels = None
        self.digest = hashlib.sha256()
        self.malformed = 0
        self.lines = 0

    def _close_turn(self, emit):
        """A later human message closes a turn; only then is its reply final, so snapshots stay stable."""
        if emit and self.turn_assistant is not None:
            self.records.append(self.turn_assistant)
        self.turn_assistant = None
        self.turn_frozen = False

    def _source(self, number, line):
        return {"file": self.path.name, "line": number, "line_sha256": hashlib.sha256(line).hexdigest()}

    def run(self):
        with open(self.path, "rb") as handle:
            remaining, number = self.size, 0
            for line in handle:
                if remaining <= 0:
                    break
                if len(line) > remaining or not line.endswith(b"\n"):
                    break  # a partial last line is left for the next snapshot
                remaining -= len(line)
                self.digest.update(line)
                number += 1
                self.lines = number
                self._line(number, line)
        self._close_turn(emit=False)  # a turn still open at the read limit gets its reply next time
        return self

    def _line(self, number, line):
        if not line.strip():
            return
        try:
            record = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            self.malformed += 1
            return
        if not isinstance(record, dict):
            self.malformed += 1
            return
        kind = record.get("type")
        session = record.get("sessionId")
        if kind == "custom-title" and isinstance(record.get("customTitle"), str) and isinstance(session, str):
            self.titles[session] = record["customTitle"]
            return
        moment = _time(record.get("timestamp")) if record.get("timestamp") else None
        if isinstance(session, str) and moment is not None:
            if self.cutoff is not None and moment >= self.cutoff:
                return
            if session not in self.first_seen or moment < self.first_seen[session]:
                self.first_seen[session] = moment
        if record.get("isSidechain"):
            return
        if kind == "assistant":
            self._assistant(number, line, record, moment)
        elif kind == "user":
            reason, _ = claude_code._classify_user(record)
            if reason:
                self.excluded.setdefault(session, Counter())[reason] += 1
                if reason in FREEZING and record.get("turnOrigin") not in (None, "human"):
                    # It started a turn of its own: later replies answer a notification or peer, not the user.
                    self.turn_frozen = True
                return
            self._human(number, line, record, moment, "human")
        elif kind == "attachment" and claude_code._queued_human(record):
            # Queued notifications are folded into the running turn, so they do not freeze it.
            self._human(number, line, record, moment, "queued")

    def _assistant(self, number, line, record, moment):
        if moment is None or record.get("isApiErrorMessage"):
            return
        blocks = claude_code._blocks((record.get("message") or {}).get("content"))
        for block in blocks:
            if block.get("type") == "tool_use" and str(block.get("name", "")).endswith("wrap_up"):
                actions = (block.get("input") or {}).get("actions") or []
                if isinstance(actions, str):
                    try:
                        actions = json.loads(actions)
                    except json.JSONDecodeError:
                        actions = []
                self.turn_labels = [claude_code._norm_label(a["label"]) for a in actions
                                    if isinstance(a, dict) and isinstance(a.get("label"), str) and a["label"].strip()]
        text = "\n\n".join(b["text"] for b in blocks if b.get("type") == "text"
                           and isinstance(b.get("text"), str) and b["text"].strip()).strip()
        if not text or not isinstance(record.get("uuid"), str) or self.turn_frozen:
            return
        text, found = redact.redact(text)
        text, original = _cap(text, ASSISTANT_CHARS, "助手回复较长")
        self.turn_assistant = {
            "uuid": record["uuid"], "parent_uuid": record.get("parentUuid"), "session_id": record.get("sessionId"),
            "kind": "assistant", "timestamp": _iso(moment), "source": self._source(number, line), "text": text,
            "truncated_from_chars": original, "redactions": dict(sorted(found.items())),
            "slash_command": None, "has_image": False, "paste_chars": 0, "is_button_reply": False,
            "client_platform": None}

    def _human(self, number, line, record, moment, kind):
        session = record.get("sessionId")
        if not isinstance(record.get("uuid"), str) or not isinstance(session, str):
            self.excluded.setdefault(session, Counter())["missing_identity"] += 1
            return
        if kind == "queued":
            attachment = record["attachment"]
            prompt = attachment.get("prompt")
            raw = claude_code._text(prompt)
            image = not isinstance(prompt, str) and any(b.get("type") == "image" for b in claude_code._blocks(prompt))
            moment = _time(attachment.get("timestamp")) or moment
        else:
            content = (record.get("message") or {}).get("content")
            raw = claude_code._text(content)
            image = (any(b.get("type") == "image" for b in claude_code._blocks(content))
                     or bool(record.get("imagePasteIds")))
        if moment is None:
            self.excluded.setdefault(session, Counter())["invalid_timestamp"] += 1
            return
        if self.cutoff is not None and moment >= self.cutoff:
            return
        text, _spans, slash = claude_code.clean_text(raw)
        text = _REMINDER_SPAN.sub("", text).strip()  # reminders injected inside the text, not only at the ends
        if kind == "queued":
            reason = next((r for prefix, r in claude_code._NON_HUMAN_PREFIXES if text.startswith(prefix)), None)
            if reason:
                self.excluded.setdefault(session, Counter())[reason] += 1
                return
        labels = self.turn_labels
        if kind == "human":
            # A new human turn closes the previous one: its last assistant text is the context reply.
            self._close_turn(emit=True)
            self.turn_labels = None
        text, found = redact.redact(text)
        text, original = _cap(text, MESSAGE_CHARS, "本人消息较长")
        self.records.append({
            "uuid": record["uuid"], "parent_uuid": record.get("parentUuid"), "session_id": session, "kind": kind,
            "timestamp": _iso(moment), "source": self._source(number, line), "text": text,
            "truncated_from_chars": original, "redactions": dict(sorted(found.items())),
            "slash_command": slash, "has_image": image,
            "paste_chars": sum(span["end"] - span["start"] for span in claude_code.paste_spans(text)),
            "is_button_reply": bool(labels) and bool(text) and claude_code._norm_label(text) in labels,
            "client_platform": record.get("clientPlatform") if isinstance(record.get("clientPlatform"), str) else None})


def scan(project_dir, *, cutoff=None, sizes=None):
    """Read every top-level session file once (bounded by ``sizes``) and group records by session.

    Ownership: a record copied into several files (resume/fork) keeps its record-level sessionId;
    copies inside the file named after that session win, and if several sessions carry the same uuid
    the earliest-started session owns it. Returns (sessions, files, totals).
    """
    root = Path(project_dir).absolute()
    require(root.is_dir(), f"Not a directory: {root}")
    paths = sorted(p for p in root.iterdir() if p.is_file() and p.suffix == ".jsonl" and not p.is_symlink())
    sizes = dict(sizes or {})
    native_files = {p.stem for p in paths}
    copies, first_seen, titles, excluded, files = {}, {}, {}, {}, []
    totals = Counter()
    for path in paths:
        size = sizes.get(path.name, path.stat().st_size)
        scanned = _FileScan(path, size, cutoff).run()
        files.append({"name": path.name, "bytes_read": size, "complete_lines": scanned.lines,
                      "prefix_sha256": scanned.digest.hexdigest(), "malformed_lines": scanned.malformed})
        totals["malformed_lines"] += scanned.malformed
        for session, moment in scanned.first_seen.items():
            if session not in first_seen or moment < first_seen[session]:
                first_seen[session] = moment
        for session, title in scanned.titles.items():
            if session == path.stem or session not in titles:
                titles[session] = title
        for session, counts in scanned.excluded.items():
            if session == path.stem:
                excluded.setdefault(session, Counter()).update(counts)
        for record in scanned.records:
            if not (isinstance(record["session_id"], str) and SESSION_ID.fullmatch(record["session_id"])):
                totals["invalid_session_id"] += 1  # it names a snapshot path; never trust it unchecked
                continue
            native = record["session_id"] == path.stem
            copies.setdefault(record["uuid"], []).append((native, record))
    sessions = {}
    for uuid, found in copies.items():
        natives = [r for native, r in found if native]
        if not natives:
            # Copies only (resume/fork prefix). Use them only when the owning session's own file is gone;
            # otherwise its own file decides which records exist (a copied turn may be cut differently).
            natives = [r for _native, r in found if r["session_id"] not in native_files]
            if not natives:
                totals["fork_copies_dropped"] += 1
                continue
        owner = min(natives, key=lambda r: (first_seen.get(r["session_id"], datetime.max.replace(tzinfo=timezone.utc)),
                                            r["session_id"]))
        totals["copies_merged"] += len(found) - 1
        if len({r["session_id"] for _n, r in found}) > 1:
            totals["uuids_in_several_sessions"] += 1
        sessions.setdefault(owner["session_id"], []).append(owner)
    result = {}
    for session, records in sessions.items():
        if not any(r["kind"] != "assistant" for r in records):
            continue
        records.sort(key=lambda r: (r["timestamp"], r["source"]["file"], r["source"]["line"]))
        result[session] = {"records": records, "first": first_seen.get(session),
                           "title": titles.get(session), "excluded": dict(sorted(excluded.get(session, {}).items()))}
    totals["sessions_without_user_messages"] = len(set(first_seen) - set(result))
    return result, files, totals


def messages_from_records(records):
    """The readable message list a package carries; ``normalize`` rebuilds it from ``raw`` and compares."""
    return [{"id": r["uuid"], "role": "assistant" if r["kind"] == "assistant" else "user", "text": r["text"],
             "created": r["timestamp"], "content": r["text"],
             "metadata": {"kind": r["kind"], "slash_command": r["slash_command"], "has_image": r["has_image"],
                          "is_button_reply": r["is_button_reply"], "client_platform": r["client_platform"],
                          "paste_chars": r["paste_chars"],
                          "redactions": r["redactions"], "truncated_from_chars": r["truncated_from_chars"]}}
            for r in records]


def package(session, data, project_dir):
    raw = {"projection": PROJECTION, "redaction_rules": redact.RULES_VERSION, "session_id": session,
           "project_dir": str(Path(project_dir).absolute()), "excluded_user_records": data["excluded"],
           "records": data["records"]}
    return {"schema_version": 1, "source": SOURCE, "untrusted_data": True, "conversation_id": session,
            "url": None, "raw": raw, "raw_sha256": sha(encoded(raw)), "content_sha256": mapping_hash(raw["records"]),
            "readable_status": "complete_current_branch", "messages": messages_from_records(data["records"])}


def _write_once(path, data):
    """Content-addressed files: an existing file must already hold these exact bytes."""
    if path.exists():
        require(path.read_bytes() == data, "Existing snapshot file differs: " + str(path))
        return
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name("." + path.name + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def _runtime_root(value):
    from .bulk import runtime_root
    root = runtime_root()
    value = Path(value).resolve()
    require(value.is_relative_to(root) and value != root, "Snapshots must stay in the project runtime directory")
    return value


def snapshot(project_dir=DEFAULT_PROJECT, out_root=None, *, until=None, sessions_filter=None, sizes=None):
    """Write one upload commit for the project's sessions; returns a count summary.

    ``until`` (aware datetime) drops records at or after it; each file is read only up to its size at
    the start of the run (complete lines only), so a session still being written is cut at a fixed
    point. ``sessions_filter`` limits the catalog to the given session ids (``listing_complete`` false).
    """
    project_dir = Path(project_dir).absolute()
    key = account_key(project_dir)
    root = _runtime_root(out_root) / key
    sizes = sizes or {p.name: p.stat().st_size for p in project_dir.iterdir() if p.is_file() and p.suffix == ".jsonl"}
    sessions, files, totals = scan(project_dir, cutoff=until, sizes=sizes)
    wanted = set(sessions_filter) if sessions_filter else None
    if wanted is not None:
        require(wanted <= set(sessions), "Unknown session id(s): " + ", ".join(sorted(wanted - set(sessions))))
    entries, objects, counts = [], [], Counter()
    for session in sorted(sessions):
        if wanted is not None and session not in wanted:
            continue
        data = sessions[session]
        body = package(session, data, project_dir)
        data_bytes = encoded(body)
        name = f"objects/{session}/{body['raw_sha256']}.json"
        _write_once(root / name, data_bytes)
        objects.append({"path": name, "size": len(data_bytes), "sha256": sha(data_bytes)})
        title, _found = redact.redact(data["title"] or "")
        first = data["first"] or _time(data["records"][0]["timestamp"])
        entries.append({"id": session, "title": title, "body_status": "current", "object": name,
                        "raw_sha256": body["raw_sha256"], "content_sha256": body["content_sha256"],
                        "created": first.timestamp(), "updated": _time(data["records"][-1]["timestamp"]).timestamp()})
        for record in data["records"]:
            counts[record["kind"]] += 1
            counts["redacted_messages"] += bool(record["redactions"])
            for rule, number in record["redactions"].items():
                counts["redaction:" + rule] += number
    catalog = {"schema_version": 1, "source": SOURCE, "account_key": key,
               "listing_complete": wanted is None, "bodies_complete": True, "body_count": len(entries),
               "conversations": entries,
               "snapshot": {"projection": PROJECTION, "redaction_rules": redact.RULES_VERSION,
                            "project_dir": str(project_dir), "until_utc": _iso(until) if until else None,
                            "sessions_filter": sorted(wanted) if wanted is not None else None,
                            "assistant_chars": ASSISTANT_CHARS, "message_chars": MESSAGE_CHARS, "files": files}}
    catalog_bytes = encoded(catalog)
    catalog_name = f"catalogs/{sha(catalog_bytes)}.json"
    _write_once(root / catalog_name, catalog_bytes)
    commit = {"schema_version": 1, "type": "chatgpt-upload-commit", "account_key": key, "catalog": catalog_name,
              "catalog_sha256": sha(catalog_bytes), "object_count": len(objects), "objects": objects}
    commit_bytes = encoded(commit)
    commit_path = root / "commits" / (sha(commit_bytes) + ".commit.json")
    _write_once(commit_path, commit_bytes)
    pointer = root / "catalog.json"
    temporary = root / ".catalog.json.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(catalog_bytes)
    os.replace(temporary, pointer)
    return {"account_root": str(root), "account_key": key, "commit": str(commit_path),
            "catalog_sha256": sha(catalog_bytes), "sessions": len(entries),
            "sessions_scanned": len(sessions), "files_read": len(files),
            "human_messages": counts["human"], "queued_messages": counts["queued"],
            "assistant_context_messages": counts["assistant"], "redacted_messages": counts["redacted_messages"],
            "redactions": {k.split(":", 1)[1]: v for k, v in sorted(counts.items()) if k.startswith("redaction:")},
            "copies_merged": totals["copies_merged"], "uuids_in_several_sessions": totals["uuids_in_several_sessions"],
            "fork_copies_dropped": totals["fork_copies_dropped"], "invalid_session_ids": totals["invalid_session_id"],
            "sessions_without_user_messages": totals["sessions_without_user_messages"],
            "malformed_lines": totals["malformed_lines"], "model_calls": 0}


def check_origin(catalog, project_dir=None):
    """Re-hash the live log prefixes a snapshot read; logs are append-only, so a mismatch means rewriting."""
    info = catalog["snapshot"]
    root = Path(project_dir or info["project_dir"])
    result = []
    for entry in info["files"]:
        path = root / entry["name"]
        if not path.is_file():
            state = "missing"
        elif path.stat().st_size < entry["bytes_read"]:
            state = "shrunk"
        else:
            state = "unchanged" if _complete_prefix(path, entry["bytes_read"]) == entry["prefix_sha256"] else "changed"
        result.append({"file": entry["name"], "state": state})
    return result


def _complete_prefix(path, size):
    digest, remaining = hashlib.sha256(), size
    with open(path, "rb") as handle:
        for line in handle:
            if remaining <= 0 or len(line) > remaining or not line.endswith(b"\n"):
                break
            remaining -= len(line)
            digest.update(line)
    return digest.hexdigest()


# --- normalization (called from normalize.normalize for source == "claude-code") ---------------------

RECORD_FIELDS = {"uuid", "parent_uuid", "session_id", "kind", "timestamp", "source", "text", "truncated_from_chars",
                 "redactions", "slash_command", "has_image", "paste_chars", "is_button_reply", "client_platform"}


def content_basis(raw):
    return raw.get("records")


def raw_identity(raw):
    return raw.get("session_id")


def exclusion(record):
    """Why a projected record is not analysis text (None when it is)."""
    if record["kind"] == "assistant":
        return None if record["text"].strip() else "no_available_text"
    if record["is_button_reply"]:
        return "button_reply"  # the label of a suggested action the user clicked, written by the assistant
    if record["redactions"] and redact.remaining_without_marks(record["text"]) == 0:
        return "secret_only"
    if record["slash_command"] and record["text"].strip() == record["slash_command"]:
        return "slash_command_without_text"
    if not record["text"].strip():
        return "image_only" if record["has_image"] else "no_available_text"
    return None


def normalize(package, version):
    issues = []
    raw = package["raw"]
    records = raw.get("records")
    if raw.get("projection") != PROJECTION or not isinstance(records, list):
        issues.append("unknown_projection")
        records = []
    if raw.get("redaction_rules") != redact.RULES_VERSION:
        issues.append("redaction_rules_changed")  # rebuild the snapshot with the current rules
    messages = package.get("messages")
    if not isinstance(messages, list):
        issues.append("invalid_messages")
        messages = []
    if package.get("readable_status") != "complete_current_branch":
        issues.append("incomplete_readable_branch")
    valid = []
    for position, record in enumerate(records):
        if (not isinstance(record, dict) or set(record) != RECORD_FIELDS or record.get("kind") not in KINDS
                or not isinstance(record.get("uuid"), str) or not isinstance(record.get("text"), str)
                or _time(record.get("timestamp")) is None):
            issues.append(f"invalid_record:{position}")
            continue
        valid.append(record)
    keys = [(r["timestamp"], r["source"]["file"], r["source"]["line"]) for r in valid]
    if keys != sorted(keys):
        issues.append("records_out_of_order")
    if messages != messages_from_records(valid):
        issues.append("branch_message_mismatch")
    normalized, ids = [], set()
    for position, record in enumerate(valid):
        local = []
        identity = record["uuid"]
        if identity in ids:
            local.append("duplicate_message")
        ids.add(identity)
        if record["session_id"] != package.get("conversation_id"):
            local.append("foreign_session_record")
        if redact.scan(record["text"]):
            local.append("unredacted_secret")  # rules changed since the snapshot: rebuild it, never pass it on
        reason = exclusion(record)
        role = "assistant" if record["kind"] == "assistant" else "user"
        moment = _time(record["timestamp"])
        normalized.append({"id": identity, "position": position, "role": role, "node_id": None, "channel": None,
                           "recipient": None, "content_type": "claude_code_" + record["kind"],
                           "text": "" if reason == "secret_only" else record["text"], "attachments":
                           [{"content_type": "image"}] if record["has_image"] else [],
                           "metadata": {k: record[k] for k in ("kind", "slash_command", "is_button_reply",
                                                               "client_platform", "redactions", "truncated_from_chars",
                                                               "paste_chars")},
                           "created": moment.timestamp(), "source_content": None, "exclusion": reason,
                           "issues": local})
        issues.extend(f"{identity}:{item}" for item in local)
    analysis = [{"id": m["id"], "role": m["role"], "text": m["text"]} for m in normalized if not m["exclusion"]]
    fingerprint = sha(encoded({"version": version, "source": SOURCE, "messages": analysis}, sort=True))
    return {"version": version, "branch": "transcript", "current_node": None, "messages": normalized,
            "analysis_messages": analysis, "input_fingerprint": fingerprint, "issues": issues,
            "state": "blocked" if issues else "ready" if any(m["role"] == "user" for m in analysis) else "empty"}


def parse_until(value):
    """Same bounds as claude-code-messages: a date is an Asia/Shanghai day (exclusive end), naive times are Shanghai."""
    return claude_code.parse_bound(value, upper=True)


def read_catalog(account_root):
    return loads((Path(account_root) / "catalog.json").read_bytes())
