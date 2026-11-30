"""Controller-rights wrapper exposing trusted task transfer over the owner channel."""

from __future__ import annotations

from pathlib import Path

from src.memory_adapter import MemoryAdapter
from src.task_handoff import TaskHandoff
from src.task_transfer import TaskTransfer, TransferDenied


class TransferService:
    def __init__(self, db_path, finance, memory_directory):
        self.db_path = Path(db_path)
        self.finance = finance
        self.memory_directory = Path(memory_directory) if memory_directory else None
        self.transfer = None
        if self.memory_directory is not None:
            memory = MemoryAdapter(self.memory_directory, role="controller")
            self.transfer = TaskTransfer(TaskHandoff(None, finance, memory))

    def prepare(self, task_id, source_attempt_id, *, goal,
                context_items=None, context_max_tokens=None):
        if self.transfer is None:
            raise TransferDenied("memory_directory_unavailable")
        return self.transfer.prepare(
            task_id, source_attempt_id, goal=goal,
            context_items=context_items, context_max_tokens=context_max_tokens,
        )
