"""Базовые схемы провайдеров, моделей и задач."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class ProviderSchema:
    id: str
    name: str
    protocol: str
    base_url: Optional[str]
    is_active: bool
    priority: int
    daily_limit_kopecks: int
    individual_limit_kopecks: int
    backup_provider_id: Optional[str]
    verified: bool = False


@dataclass
class ModelSchema:
    id: str
    provider_id: str
    name: str
    complexity_level: str  # L1..L5
    cost_per_unit_kopecks: int
    context_window_tokens: int
    verified: bool = False


@dataclass
class TaskSchema:
    task_id: str
    user_query: str
    complexity_level: Optional[str] = None
    recommended_model_id: Optional[str] = None
    status: str = "pending"  # pending, in_progress, completed, blocked, escalated
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


@dataclass
class AttemptSchema:
    attempt_id: str
    task_id: str
    model_id: Optional[str]
    provider_id: Optional[str]
    status: str = "pending"  # pending, success, failed, blocked
    started_at: Optional[str] = None
    finished_at: Optional[str] = None


@dataclass
class ErrorEventSchema:
    error_id: str
    task_id: str
    attempt_id: str
    error_type: str
    message_hash: str
    created_at: Optional[str] = None


VALID_LEVELS = {"L1", "L2", "L3", "L4", "L5"}
VALID_PROTOCOLS = {"builtin", "openai_compatible", "openai_responses", "anthropic_messages", "google_gemini", "ollama"}
VALID_TASK_STATUSES = {"pending", "in_progress", "completed", "blocked", "escalated"}
VALID_ATTEMPT_STATUSES = {"pending", "success", "failed", "blocked"}
VALID_ERROR_TYPES = {
    "tool_error",
    "mcp_argument_error",
    "terminal_command_error",
    "context_exceeded",
    "no_progress",
    "duplicate_call",
    "repeated_error",
    "response_loop",
}


def validate_provider(provider: Dict[str, Any]) -> List[str]:
    errors: List[str] = []
    required = ["id", "name", "protocol", "is_active", "priority"]
    for key in required:
        if key not in provider:
            errors.append(f"provider missing required field: {key}")
    if provider.get("protocol") not in VALID_PROTOCOLS:
        errors.append(f"provider invalid protocol: {provider.get('protocol')}")
    return errors


def validate_model(model: Dict[str, Any]) -> List[str]:
    errors: List[str] = []
    required = ["id", "provider_id", "name", "complexity_level"]
    for key in required:
        if key not in model:
            errors.append(f"model missing required field: {key}")
    if model.get("complexity_level") not in VALID_LEVELS:
        errors.append(f"model invalid complexity_level: {model.get('complexity_level')}")
    return errors


def validate_task(task: Dict[str, Any]) -> List[str]:
    errors: List[str] = []
    if "task_id" not in task:
        errors.append("task missing required field: task_id")
    if "user_query" not in task:
        errors.append("task missing required field: user_query")
    if task.get("status") not in VALID_TASK_STATUSES:
        errors.append(f"task invalid status: {task.get('status')}")
    return errors