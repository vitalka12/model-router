"""Single authorization layer for employees, memory, chat and execution.

Every agent carries an explicit scope set. A child agent can never receive a
scope that its parent does not have, so delegation cannot escalate rights.
Owner actions are performed through the trusted local panel and are not
subject to agent scopes, but they still respect project boundaries.
"""

from __future__ import annotations

import json

SCOPES = frozenset({
    "memory.read.own",
    "memory.write.own",
    "memory.read.project",
    "memory.write.project",
    "chat.read",
    "chat.send",
    "chat.send.project",
    "job.submit",
    "job.delegate",
})

DEFAULT_SCOPES = frozenset({
    "memory.read.own",
    "memory.write.own",
    "memory.read.project",
    "chat.read",
    "chat.send",
    "job.submit",
})

DIRECTOR_SCOPES = DEFAULT_SCOPES | {"chat.send.project", "job.delegate"}


class PermissionDenied(ValueError):
    pass


def normalize_scopes(value, *, parent=None):
    if value is None:
        raise PermissionDenied("scopes required")
    if isinstance(value, (str, bytes)) or not isinstance(value, (tuple, list, set, frozenset)):
        raise PermissionDenied("invalid scopes")
    scopes = frozenset(value)
    if not scopes <= SCOPES:
        raise PermissionDenied("unknown scope")
    if parent is not None and not scopes <= frozenset(parent):
        raise PermissionDenied("parent scope exceeded")
    return tuple(sorted(scopes))


def parse_scopes(encoded):
    try:
        value = json.loads(encoded) if isinstance(encoded, str) else encoded
    except ValueError:
        raise PermissionDenied("invalid scopes") from None
    return normalize_scopes(value)


def require_scope(agent, action):
    if action not in SCOPES:
        raise PermissionDenied("unknown action")
    if action not in parse_scopes(agent["scopes"]):
        raise PermissionDenied("permission denied")
    if agent.get("status") != "active" or not agent.get("active", True):
        raise PermissionDenied("agent inactive")
    return True


def lineage(conn, project_id, agent_id):
    """Return the agent and all its ancestors inside one project."""
    seen = set()
    current = agent_id
    while current:
        if current in seen:
            raise PermissionDenied("cyclic hierarchy")
        seen.add(current)
        row = conn.execute("SELECT parent_id FROM agents WHERE project_id=? AND agent_id=?",
                           (project_id, current)).fetchone()
        if row is None:
            break
        current = row["parent_id"] if not isinstance(row, tuple) else row[0]
    return seen


def descendants(conn, project_id, agent_id):
    rows = conn.execute("SELECT agent_id,parent_id FROM agents WHERE project_id=?",
                        (project_id,)).fetchall()
    parents = {row[0]: row[1] for row in rows}
    result = set()
    for candidate in parents:
        current, guard = candidate, 0
        while current and guard < 64:
            if current == agent_id and candidate != agent_id:
                result.add(candidate)
                break
            current = parents.get(current)
            guard += 1
    return result


def can_message(conn, project_id, sender, recipient):
    """Owner may address anybody; an agent only its hierarchy or the group."""
    if sender == "owner":
        return True
    if sender not in lineage(conn, project_id, sender):
        raise PermissionDenied("sender not in project")
    if recipient == "owner":
        return True
    if recipient == "group":
        return True
    related = lineage(conn, project_id, sender) | descendants(conn, project_id, sender)
    if recipient not in related:
        raise PermissionDenied("recipient outside authority")
    return True
