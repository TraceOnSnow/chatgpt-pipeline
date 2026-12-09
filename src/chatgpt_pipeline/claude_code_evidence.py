"""Read-only evidence that a kept Claude Code item was already written into the Library during its session.

For every kept item of a sealed batch (``selection.json``) this looks at the library-write heuristic of
``claude_code.extract``: writes attributed to the item's own user messages (``direct``) and to the next
few user messages of the same session (``following``; people often say "save it" one or two turns later).
Each write names notes by ID or Vault path, from its command and from what its tool result printed; with
``--vault`` these are resolved against the Library state file, read only.

The result is evidence for a person (or an agent) deciding between "register the source on the existing
note" and "draft a new note"; it never proves an item is covered, and "none" never proves it is not.
"""
from collections import Counter
import json
from pathlib import Path

from . import claude_code

FOLLOW_USER_MESSAGES = 3
CONTENT_WRITES = ("create", "replace", "edit", "import", "merge", "create_note", "replace_note", "edit_note",
                  "merge_notes", "write")


def vault_notes(vault):
    """Note id -> {path, deleted} from the Library state file (read only)."""
    state = json.loads((Path(vault) / ".markdown-library" / "state.json").read_bytes())
    return {note_id: {"path": record.get("path"), "deleted": bool(record.get("deleted"))}
            for note_id, record in (state.get("notes") or {}).items() if isinstance(record, dict)}


def _resolve(write, notes, by_path):
    """Existing notes a write names: IDs in its command or result, or Vault paths that are current notes."""
    result = write.get("result") or {}
    ids = list(dict.fromkeys(list(write.get("note_ids") or []) + list(result.get("ids") or [])))
    paths = list(dict.fromkeys(list(write.get("vault_paths") or []) + list(result.get("paths") or [])))
    if notes is None:
        return [{"id": i} for i in ids] + [{"path": p} for p in paths]
    found = {}
    for note_id in ids:
        if note_id in notes:
            found[note_id] = notes[note_id]
    for path in paths:
        note_id = by_path.get(path)
        if note_id:
            found[note_id] = notes[note_id]
    return [{"id": i, "path": n["path"], "deleted": n["deleted"]} for i, n in sorted(found.items())]


def _confirmed(write):
    """An applied content write whose tool result was not an error."""
    return (write["applied"] and write["operation"] in CONTENT_WRITES
            and not (write.get("result") or {}).get("error"))


def item_user_message_ids(item):
    """Source ids of the item's own user messages, from its evidence entries."""
    return list(dict.fromkeys(e["source_message_id"] for e in item.get("evidence") or []
                              if isinstance(e, dict) and e.get("role") == "user"
                              and isinstance(e.get("source_message_id"), str)))


def library_evidence(directory, items, *, vault=None, follow=FOLLOW_USER_MESSAGES):
    messages, _ = claude_code.extract(directory, include_context=False, library_writes=True)
    by_uuid = {m["message_uuid"]: m for m in messages}
    order = {}
    for message in messages:  # already sorted by time
        order.setdefault(message["session_id"], []).append(message["message_uuid"])
    notes = vault_notes(vault) if vault else None
    by_path = {n["path"]: i for i, n in (notes or {}).items() if n["path"] and not n["deleted"]}
    results = []
    for position, item in enumerate(items):
        uuids = [u for u in item_user_message_ids(item) if u in by_uuid]
        entry = {"position": position, "conversation_id": item.get("conversation_id"), "title": item.get("title"),
                 "job_id": item.get("job_id"), "user_messages": len(item_user_message_ids(item)),
                 "user_messages_found": len(uuids)}
        if not uuids:
            entry.update(state="messages_not_found", direct=[], following=[], notes=[])
            results.append(entry)
            continue
        session = by_uuid[uuids[0]]["session_id"]
        sequence = order[session]
        last = max(sequence.index(u) for u in uuids if u in sequence)
        later = [u for u in sequence[last + 1:last + 1 + follow] if u not in uuids]
        groups = {}
        for name, owners in (("direct", uuids), ("following", later)):
            groups[name] = []
            for owner in owners:
                for write in by_uuid[owner].get("library_writes_heuristic") or []:
                    groups[name].append({"message": owner, "operation": write["operation"], "via": write["via"],
                                         "applied": write["applied"], "confirmed": _confirmed(write),
                                         "result_error": (write.get("result") or {}).get("error"),
                                         "notes": _resolve(write, notes, by_path)})
        touched = {}
        for name in ("direct", "following"):
            for write in groups[name]:
                if write["confirmed"]:
                    for note in write["notes"]:
                        touched.setdefault(note.get("id") or note.get("path"), dict(note, via=name))
        if any(w["confirmed"] and w["notes"] for w in groups["direct"]):
            state = "written_direct"
        elif any(w["confirmed"] and w["notes"] for w in groups["following"]):
            state = "written_following"
        elif any(w["confirmed"] for name in groups for w in groups[name]):
            state = "write_without_note"
        elif any(groups[name] for name in groups):
            state = "preview_or_failed_only"
        else:
            state = "none"
        entry.update(state=state, direct=groups["direct"], following=groups["following"],
                     notes=sorted(touched.values(), key=lambda n: (n.get("path") or "", n.get("id") or "")))
        results.append(entry)
    summary = {"items": len(results), "follow_user_messages": follow, "vault_resolved": bool(vault),
               "states": dict(sorted(Counter(r["state"] for r in results).items()))}
    return results, summary


def run(batch, out, *, directory=None, vault=None, follow=FOLLOW_USER_MESSAGES):
    """Write the evidence for every kept item of ``batch`` to a new JSON file; returns the summary."""
    from .claude_code_snapshot import DEFAULT_PROJECT
    items = json.loads((Path(batch) / "selection.json").read_bytes())
    results, summary = library_evidence(directory or DEFAULT_PROJECT, items, vault=vault, follow=follow)
    claude_code.write_new(out, (json.dumps({"batch": str(Path(batch).resolve()), "summary": summary,
                                            "items": results}, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    return dict(summary, out=str(out))
