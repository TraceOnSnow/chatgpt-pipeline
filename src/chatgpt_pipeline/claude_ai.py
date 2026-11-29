"""claude.ai packages from the same browser bridge: verification hooks and current-branch normalization.

The bridge keeps claude.ai's own conversation JSON as ``raw`` (``chat_messages`` with parent links
and ``current_leaf_message_uuid``) and its current branch as ``messages``. This module rebuilds that
branch from ``raw`` independently, then emits the same normalized shape as the ChatGPT path, so
planning, selection and notes need no source-specific logic.
"""
from datetime import datetime

from .verify import encoded, sha

SOURCE = "claude"
URL_PREFIX = "https://claude.ai/chat/"
ROOT_PREFIX = "00000000-0000-"
KNOWN_BLOCKS = {"text", "thinking", "tool_use", "tool_result", "image"}


def content_basis(raw):
    """What the exporter's ``content_sha256`` covers for this source."""
    return raw.get("chat_messages")


def raw_identity(raw):
    return raw.get("uuid")


def epoch(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp.timestamp() if stamp.tzinfo else None


def raw_branch(raw, issues):
    """Messages from the root to the current leaf, rebuilt from parent links only."""
    messages = raw.get("chat_messages")
    if not isinstance(messages, list):
        issues.append("missing_branch")
        return []
    by_id = {}
    for message in messages:
        if not isinstance(message, dict) or not isinstance(message.get("uuid"), str):
            issues.append("invalid_raw_message")
            continue
        by_id[message["uuid"]] = message
    if not by_id:
        return []
    leaf = raw.get("current_leaf_message_uuid")
    if leaf not in by_id:
        # A chat with one unanswered message has no leaf pointer; only a unique leaf is safe.
        parents = {m.get("parent_message_uuid") for m in by_id.values()}
        leaves = [identity for identity in by_id if identity not in parents]
        if len(leaves) != 1:
            issues.append("ambiguous_current_branch")
            return []
        leaf = leaves[0]
    chain, seen, node = [], set(), leaf
    while node in by_id:
        if node in seen:
            issues.append("broken_branch")
            return []
        seen.add(node)
        chain.append(by_id[node])
        node = by_id[node].get("parent_message_uuid")
    if not (isinstance(node, str) and node.startswith(ROOT_PREFIX)):
        issues.append("broken_branch")
    chain.reverse()
    return [m for m in chain if m.get("sender") in ("human", "assistant")]


def message_text(message, local):
    """Visible text: text blocks, plus pasted text that claude.ai turns into an unnamed attachment."""
    blocks = message.get("content")
    if not isinstance(blocks, list):
        local.append("invalid_content")
        return [], [], set()
    text, attachments, kinds = [], [], set()
    for block in blocks:
        kind = block.get("type") if isinstance(block, dict) else None
        kinds.add(kind)
        if kind not in KNOWN_BLOCKS:
            local.append("unknown_content_type")
        elif kind == "text":
            if isinstance(block.get("text"), str):
                if block["text"].strip():
                    text.append(block["text"])
            else:
                local.append("invalid_text_block")
        elif kind == "image":
            attachments.append({"content_type": "image", "file_uuid": block.get("file_uuid")})
    for item in message.get("attachments") or []:
        if not isinstance(item, dict):
            local.append("invalid_attachment")
            continue
        extracted = item.get("extracted_content")
        reference = {"content_type": "attachment", "file_name": item.get("file_name"),
                     "file_type": item.get("file_type"), "file_size": item.get("file_size")}
        if message.get("sender") == "human" and not item.get("file_name") and isinstance(extracted, str) and extracted.strip():
            text.append(extracted)
            reference["inlined_as_text"] = True
        attachments.append(reference)
    for item in message.get("files") or []:
        if isinstance(item, dict):
            attachments.append({"content_type": "file", "file_name": item.get("file_name"),
                                "file_kind": item.get("file_kind"), "file_uuid": item.get("file_uuid")})
        else:
            local.append("invalid_file")
    return text, attachments, kinds


def normalize(package, version):
    issues = []
    raw = package["raw"]
    branch = raw_branch(raw, issues)
    messages = package.get("messages")
    if not isinstance(messages, list):
        issues.append("invalid_messages")
        messages = []
    if package.get("readable_status") != "complete_current_branch":
        issues.append("incomplete_readable_branch")
    if [m.get("id") if isinstance(m, dict) else None for m in messages] != [m["uuid"] for m in branch]:
        issues.append("branch_message_mismatch")
    by_id = {m["uuid"]: m for m in branch}
    normalized, ids = [], set()
    for position, message in enumerate(messages):
        local = []
        if not isinstance(message, dict) or not isinstance(message.get("id"), str) or not message["id"]:
            issues.append(f"invalid_message:{position}")
            continue
        identity = message["id"]
        if identity in ids:
            issues.append(f"duplicate_message:{identity}")
        ids.add(identity)
        source = by_id.get(identity, {})
        role = message.get("role")
        expected_role = {"human": "user", "assistant": "assistant"}.get(source.get("sender"))
        if source.get("content") != message.get("content") or expected_role != role:
            local.append("raw_message_mismatch")
        if source.get("truncated"):
            local.append("truncated_message")
        text, attachments, kinds = message_text(source or {"content": message.get("content")}, local)
        exclusion = None
        if role not in ("user", "assistant"):
            exclusion = "unknown_role"
            local.append(exclusion)
        elif not text:
            exclusion = ("tool_call" if kinds & {"tool_use", "tool_result"}
                         else "reasoning" if "thinking" in kinds else "no_available_text")
        normalized.append({"id": identity, "position": position, "role": role, "node_id": None,
                           "channel": None, "recipient": None, "content_type": "claude_blocks",
                           "text": "\n\n".join(text), "attachments": attachments,
                           "metadata": message.get("metadata"), "created": epoch(message.get("created")),
                           "source_content": message.get("content"), "exclusion": exclusion, "issues": local})
        issues.extend(f"{identity}:{item}" for item in local)
    analysis = [{"id": m["id"], "role": m["role"], "text": m["text"]}
                for m in normalized if not m["exclusion"]]
    fingerprint = sha(encoded({"version": version, "source": SOURCE, "messages": analysis}, sort=True))
    return {"version": version, "branch": "current", "current_node": raw.get("current_leaf_message_uuid"),
            "messages": normalized, "analysis_messages": analysis, "input_fingerprint": fingerprint,
            "issues": issues, "state": "blocked" if issues else "ready" if analysis else "empty"}
