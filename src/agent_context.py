"""Bounded, relevant context for an employee task.

The builder never loads the whole memory store. It ranks a small candidate
window against the task goal, removes duplicates, truncates entries and stops
at a character budget that is converted to an approximate token budget.
Unknown quantities stay unknown rather than being reported as zero.
"""

from __future__ import annotations

import json
import re

from src.agent_permissions import PermissionDenied

DEFAULT_MAX_CHARS = 4000
DEFAULT_ENTRY_CHARS = 600


def _words(text):
    return {word for word in re.findall(r"[\w-]{3,}", text.lower())}


def _normalized(text):
    return " ".join(text.lower().split())


class AgentContextBuilder:
    def __init__(self, runtime, *, max_chars=DEFAULT_MAX_CHARS,
                 entry_chars=DEFAULT_ENTRY_CHARS, max_entries=16,
                 max_messages=6, max_jobs=3):
        if not 200 <= max_chars <= 64000:
            raise ValueError("invalid context budget")
        if not 50 <= entry_chars <= max_chars:
            raise ValueError("invalid entry size")
        if not 1 <= max_entries <= 64 or not 0 <= max_messages <= 32 or not 0 <= max_jobs <= 16:
            raise ValueError("invalid context limits")
        self.runtime = runtime
        self.max_chars = max_chars
        self.entry_chars = entry_chars
        self.max_entries = max_entries
        self.max_messages = max_messages
        self.max_jobs = max_jobs

    def _rank(self, rows, goal):
        words = _words(goal)
        scored = []
        for row in rows:
            overlap = len(words & _words(row["content"]))
            scored.append((overlap, row.get("created_at", 0), row))
        scored.sort(key=lambda item: (-item[0], -item[1]))
        return [item[2] for item in scored]

    def build(self, project_id, agent_id, goal, *, job=None):
        memory_rows = []
        try:
            memory_rows += self.runtime.recall(project_id, f"agent:{agent_id}",
                                               limit=100, actor=agent_id)
        except PermissionDenied:
            pass
        try:
            memory_rows += self.runtime.recall(project_id, "project", limit=100, actor=agent_id)
        except PermissionDenied:
            pass
        unique, seen = [], set()
        for row in self._rank(memory_rows, goal):
            digest = _normalized(row["content"])
            if digest in seen:
                continue
            seen.add(digest)
            unique.append(row)
            if len(unique) >= self.max_entries:
                break

        messages = self.runtime.pending_messages(project_id, agent_id,
                                                  limit=self.max_messages) if self.max_messages else []
        messages = list(reversed(messages))
        related = (self.runtime.related_jobs(project_id, agent_id, goal,
                                             exclude=job["job_id"] if job else None,
                                             limit=self.max_jobs)
                   if self.max_jobs else [])
        budget = self.max_chars
        blocks, used = [], 0

        def add(label, row_id, text):
            nonlocal used
            text = " ".join(str(text).split())[:self.entry_chars]
            if not text:
                return
            line = f"[{label}:{row_id}] {text}"
            if used + len(line) + 1 > budget:
                return
            blocks.append(line)
            used += len(line) + 1

        for row in unique:
            add("memory", row["memory_id"], row["content"])
        for row in messages:
            add("message", row["message_id"], f"{row['sender']} -> {row['recipient']}: {row['body']}")
        for row in related:
            try:
                result = json.loads(row["result"]) if row["result"] else {}
            except ValueError:
                result = {}
            text = result.get("text") if isinstance(result, dict) else None
            add("previous", row["job_id"], f"{row['goal']} => {text or 'нет текста'}")

        return {
            "memory": unique,
            "messages": messages,
            "related_jobs": related,
            "text": "\n".join(blocks),
            "used_chars": used,
            "approx_tokens": (used + 3) // 4,
        }

    def __call__(self, project_id, agent, job):
        agent_id = agent["agent_id"] if isinstance(agent, dict) else agent
        return self.build(project_id, agent_id, job["goal"], job=job)
