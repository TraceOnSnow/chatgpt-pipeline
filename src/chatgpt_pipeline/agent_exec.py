"""Run sealed selection jobs with an agent instead of the HTTP provider.

The job, its frozen request (system prompt, rendered chat, refs) and the validator are unchanged;
only the executor differs. An agent reads the exported task, writes the JSON answer, and
``record`` validates it with ``bulk.validate`` before saving. Nothing here sends network requests.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from . import bulk
from .index import now
from .verify import loads, require, sha

EXECUTOR = re.compile(r"[A-Za-z0-9_.:/-]{1,100}")
RECEIPT = bulk.AGENT_RECEIPT
RESPONSE = bulk.AGENT_RESPONSE
CONTRACT = ("Reply with exactly one JSON object and nothing else: "
            '{"disposition":"keep|review|skip","reason":"...","items":[{"title":"...","summary":"...",'
            '"user_message_ids":["m001"],"related_message_ids":[]}]}. Message IDs are the m### labels in the '
            "user content; user_message_ids must point at user messages and every item needs at least one "
            "[本段] reference. skip means zero items; keep/review need 1-6 items.")


@contextmanager
def _runner_lock(store, wait=False):
    lock_file = (store / "runner.lock").open("a")
    try:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            raise ValueError("A selection runner already holds the global lock")
        yield
    finally:
        fcntl.flock(lock_file, fcntl.LOCK_UN)
        lock_file.close()


def _open(directory):
    return {name: (directory / name).exists() for name in ("attempt.json", RECEIPT)}


def tasks(output, out_dir):
    """Export every unattempted job of the batch (screen, then reviews of finished screens) as task files."""
    output, manifest, store = bulk.batch(output)
    out_dir = Path(out_dir)
    with _runner_lock(store):
        jobs, reviews = bulk.member_jobs(manifest, store, create_reviews=True)
        out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        listed = []
        for job_id in jobs:
            directory, definition, data, request = bulk.load_job(store, job_id)
            state = bulk.read(directory / "state.json")
            if state["state"] != "prepared" or any(_open(directory).values()):
                continue
            stage = definition["identity"]["stage"]
            task = {"job_id": job_id, "stage": stage, "conversation_id": data["source"]["conversation_id"],
                    "title": data["source"].get("title", ""), "request_sha256": definition["request_sha256"],
                    "system": request["messages"][0]["content"], "user": request["messages"][1]["content"],
                    "output_contract": CONTRACT}
            bulk.save(out_dir / f"{job_id}.json", task)
            listed.append({"job_id": job_id, "stage": stage, "conversation_id": task["conversation_id"],
                           "title": task["title"], "characters": len(task["system"]) + len(task["user"])})
        index = {"batch": str(output), "created_at": now(), "tasks": listed,
                 "review_jobs_known": len(reviews), "network_requests": 0}
        bulk.save(out_dir / "tasks.json", index)
    return {"tasks": len(listed), "screen": sum(t["stage"] == "screen" for t in listed),
            "review": sum(t["stage"] == "review" for t in listed), "out": str(out_dir)}


def record(output, job_id, response_path, executor, check_only=False):
    """Validate an agent answer for one job and, unless check_only, save it as the job's result."""
    require(EXECUTOR.fullmatch(executor or "") is not None, "Executor must name the agent and model")
    output, manifest, store = bulk.batch(output)
    raw = Path(response_path).read_bytes()
    # Concurrent agents queue on the same lock that excludes the HTTP runner.
    with _runner_lock(store, wait=True):
        jobs, _ = bulk.member_jobs(manifest, store)
        require(job_id in jobs, "Job is not a member of this batch")
        directory, definition, data, request = bulk.load_job(store, job_id)
        state = bulk.read(directory / "state.json")
        opened = _open(directory)
        require(state["state"] == "prepared" and not any(opened.values()),
                "Job already attempted or finished; results are never replaced")
        result = bulk.validate(loads(raw), data["messages"])
        summary = {"job_id": job_id, "stage": definition["identity"]["stage"],
                   "disposition": result["disposition"], "items": len(result["items"]), "recorded": False}
        if check_only:
            return summary
        # Order matters for bulk.recover: the receipt is written after the result, the state last.
        bulk.atomic_bytes(directory / RESPONSE, raw)
        bulk.save(directory / "result.json", result)
        bulk.save(directory / RECEIPT, {
            "at": now(), "executor": executor, "request_sha256": definition["request_sha256"],
            "response_sha256": sha(raw), "prompt": "request.json system and user messages, unchanged",
            "pipeline_network_requests": 0, "provider_cost_usd": None,
            "cost_note": "Agent executor; not billed per call to the selection ledger"})
        bulk.save(directory / "state.json", {
            **state, "state": "complete", "disposition": result["disposition"], "executor": executor,
            "semantic_review": "agent review only; not verified external facts", "finished_at": now()})
        return {**summary, "recorded": True}


CLI_OUTPUT = "agent-cli.json"
CLI_TIMEOUT = 900
FENCE = re.compile(r"\A\s*```(?:json)?\s*\n(.*)\n```\s*\Z", re.S)


def _pending(output):
    """Prepared, unattempted jobs; creating review jobs for finished screens as the HTTP runner does."""
    output, manifest, store = bulk.batch(output)
    with _runner_lock(store, wait=True):
        jobs, _ = bulk.member_jobs(manifest, store, create_reviews=True)
        found = []
        for job_id in jobs:
            directory, definition, data, request = bulk.load_job(store, job_id)
            if bulk.read(directory / "state.json")["state"] == "prepared" and not any(_open(directory).values()):
                found.append(job_id)
        return found


def _token(path):
    path = Path(path)
    require(path.stat().st_mode & 0o077 == 0, "Token file must not be readable by others (chmod 600)")
    value = path.read_text().strip()
    require(value and not any(c.isspace() for c in value), "Token file is empty or malformed")
    return value


def _call(cli, model, token, home, system, user):
    """One stateless print-mode call: replaced system prompt, no tools, MCP, settings, CLAUDE.md or memory."""
    env = {"HOME": home, "PATH": "/usr/bin:/bin", "CLAUDE_CODE_OAUTH_TOKEN": token, "LANG": "C.UTF-8"}
    with tempfile.TemporaryDirectory(dir=home) as cwd:
        completed = subprocess.run(
            [str(cli), "-p", "--model", model, "--system-prompt", system, "--tools", "",
             "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence",
             "--output-format", "json"],
            input=user.encode(), capture_output=True, env=env, cwd=cwd, timeout=CLI_TIMEOUT)
    try:
        envelope = json.loads(completed.stdout)
    except ValueError:
        raise ValueError(f"CLI exit {completed.returncode}: no JSON envelope")
    require(isinstance(envelope, dict) and envelope.get("type") == "result", "Unexpected CLI envelope")
    return envelope


def resolve_cli(path):
    """An executable file as given, or the newest executable file in a directory of CLI versions.

    The desktop app keeps each Claude Code CLI under a version-named file and removes old ones,
    so pointing at the directory survives updates. Partial downloads are never executable.
    """
    path = Path(path)
    if path.is_dir():
        found = [item for item in path.iterdir() if item.is_file() and os.access(item, os.X_OK)]
        require(found, "No executable CLI in directory")
        path = max(found, key=lambda item: (item.stat().st_mtime, item.name))
    require(path.is_file() and os.access(path, os.X_OK), "CLI is not an executable file")
    return path


def _log(output, job_id, record):
    folder = Path(output) / "cli-runs"
    folder.mkdir(exist_ok=True, mode=0o700)
    index = len(list(folder.glob(job_id + ".*.json"))) + 1
    bulk.save(folder / f"{job_id}.{index}.json", record)


def run_cli(output, cli, token_file, model="claude-opus-5-5", workers=3, limit=None, rounds=3, home=None):
    """Run every prepared job of a batch through ``claude -p``; answers go through ``record`` unchanged.

    The frozen request's system and user messages are passed byte for byte. A failed or invalid
    call is logged under ``cli-runs/`` and the job stays prepared; nothing is retried in the same
    round, and a job is never recorded twice.
    """
    require(1 <= workers <= 4, "Worker bound exceeded")
    require(re.fullmatch(r"claude-[a-z0-9-]{1,60}", model) is not None, "Unexpected model name")
    cli = resolve_cli(cli)
    token = _token(token_file)
    output, manifest, store = bulk.batch(output)
    executor = f"claude-cli:{model}"
    totals = {"recorded": 0, "invalid": 0, "failed": 0, "dispositions": {}, "rounds": 0}
    budget = limit
    owned = home is None
    home = tempfile.mkdtemp(prefix="agent-cli-") if owned else str(home)
    try:
        for _ in range(rounds):
            pending = _pending(output)
            if budget is not None:
                pending = pending[:budget]
            if not pending:
                break
            totals["rounds"] += 1

            def one(job_id):
                directory, definition, data, request = bulk.load_job(store, job_id)
                system, user = request["messages"][0]["content"], request["messages"][1]["content"]
                started = now()
                try:
                    envelope = _call(cli, model, token, home, system, user)
                except (OSError, ValueError, subprocess.TimeoutExpired) as error:
                    _log(output, job_id, {"at": started, "state": "failed", "error": f"{type(error).__name__}: {error}"})
                    return "failed", None
                meta = {key: envelope.get(key) for key in ("subtype", "is_error", "num_turns", "stop_reason", "duration_ms",
                                                            "usage", "modelUsage", "session_id", "total_cost_usd")}
                meta["total_cost_usd_note"] = "CLI estimate at API prices; billed to the subscription, not the ledgers"
                text = envelope.get("result") if isinstance(envelope.get("result"), str) else ""
                if envelope.get("is_error") or not text:
                    _log(output, job_id, {"at": started, "state": "failed", "cli": meta, "result": text})
                    return "failed", None
                fenced = FENCE.match(text)
                answer = (fenced.group(1) if fenced else text).strip()
                with tempfile.NamedTemporaryFile("w", dir=home, suffix=".json", delete=False) as handle:
                    handle.write(answer)
                try:
                    summary = record(output, job_id, handle.name, executor)
                except (ValueError, KeyError, TypeError) as error:
                    _log(output, job_id, {"at": started, "state": "invalid", "error": str(error), "cli": meta, "result": text})
                    return "invalid", None
                finally:
                    os.unlink(handle.name)
                bulk.save(directory / CLI_OUTPUT, {"at": started, "executor": executor, "unwrapped_code_fence": bool(fenced),
                                                   "request_sha256": definition["request_sha256"], "cli": meta})
                return "recorded", summary["disposition"]

            with ThreadPoolExecutor(workers) as pool:
                for outcome, disposition in pool.map(one, pending):
                    totals[outcome] += 1
                    if disposition:
                        totals["dispositions"][disposition] = totals["dispositions"].get(disposition, 0) + 1
            if budget is not None:
                budget -= len(pending)
                if budget <= 0:
                    break
            if not totals["recorded"]:
                break
    finally:
        if owned:
            shutil.rmtree(home, ignore_errors=True)
    progress = bulk.export(output)
    return {**totals, "remaining_prepared": len(_pending(output)), "executor": executor, "cli_path": str(cli),
            "progress": {k: progress.get(k) for k in ("states", "kept_items", "kept_conversations", "pending_chunks",
                                                      "finished", "agent_executed_jobs")}}
