"""Offline routing-profile evaluation on held-out data.

This module never activates a profile automatically and never touches finance.
An owner must explicitly activate a proposal; activation returns a profile for
trusted callers and does not persist or spend anything.
"""

from __future__ import annotations

MODES = ("free_only", "cost", "quality", "speed", "balanced")
CATEGORIES = frozenset({"quality", "cost", "speed", "reliability"})
MAX_RECORDS = 10000

PROFILES = {
    "free_only": {"quality": 0, "cost": 1000, "speed": 0, "reliability": 0},
    "cost": {"quality": 100, "cost": 800, "speed": 0, "reliability": 100},
    "quality": {"quality": 700, "cost": 0, "speed": 100, "reliability": 200},
    "speed": {"quality": 100, "cost": 0, "speed": 800, "reliability": 100},
    "balanced": {"quality": 400, "cost": 300, "speed": 200, "reliability": 100},
}


class LearningError(ValueError):
    pass


def validate_profile(profile):
    if not isinstance(profile, dict) or set(profile) != CATEGORIES:
        raise LearningError("invalid routing profile")
    total = 0
    for name, value in profile.items():
        if type(value) is not int or not 0 <= value <= 1000:
            raise LearningError("invalid profile weight")
        total += value
    if total != 1000:
        raise LearningError("profile weights must sum to 1000")
    return dict(profile)


def _record(value):
    if not isinstance(value, dict):
        raise LearningError("invalid learning record")
    required = {"model_id", "success", "cost_kopecks", "duration_ms"}
    if set(value) != required:
        raise LearningError("invalid learning record fields")
    model_id = value["model_id"]
    if not isinstance(model_id, str) or not model_id or len(model_id) > 128:
        raise LearningError("invalid model id")
    if type(value["success"]) is not bool:
        raise LearningError("invalid success flag")
    for name in ("cost_kopecks", "duration_ms"):
        if type(value[name]) is not int or value[name] < 0:
            raise LearningError("invalid measurement")
    return {"model_id": model_id, "success": value["success"],
            "cost_kopecks": value["cost_kopecks"], "duration_ms": value["duration_ms"]}


def _split(records, holdout_every):
    if type(holdout_every) is not int or not 2 <= holdout_every <= 10:
        raise LearningError("invalid holdout interval")
    if not isinstance(records, (tuple, list)) or not 2 <= len(records) <= MAX_RECORDS:
        raise LearningError("invalid learning records")
    prepared = [_record(value) for value in records]
    train, holdout = [], []
    for index, item in enumerate(prepared):
        (holdout if index % holdout_every == 0 else train).append(item)
    if not train or not holdout:
        raise LearningError("insufficient held-out records")
    return train, holdout


def split_records(records, *, holdout_every=3):
    """Public deterministic split; the two sides are always disjoint."""
    train, holdout = _split(records, holdout_every)
    return {"train": train, "holdout": holdout, "disjoint": True}


def _metrics(records):
    count = len(records)
    success = sum(1 for item in records if item["success"])
    cost = sum(item["cost_kopecks"] for item in records)
    duration = sum(item["duration_ms"] for item in records)
    return {
        "count": count,
        "success_rate_ppm": success * 1000000 // count,
        "mean_cost_kopecks": cost // count,
        "mean_duration_ms": duration // count,
    }


def _score(metrics, profile, max_cost, max_duration):
    quality = metrics["success_rate_ppm"]
    cost_score = 1000000 if max_cost == 0 else 1000000 - min(
        1000000, metrics["mean_cost_kopecks"] * 1000000 // max_cost,
    )
    speed_score = 1000000 if max_duration == 0 else 1000000 - min(
        1000000, metrics["mean_duration_ms"] * 1000000 // max_duration,
    )
    reliability = quality
    return (
        profile["quality"] * quality + profile["cost"] * cost_score
        + profile["speed"] * speed_score + profile["reliability"] * reliability
    ) // 1000


def evaluate(records, profile, *, holdout_every=3):
    profile = validate_profile(profile)
    train, holdout = _split(records, holdout_every)
    max_cost = max(item["cost_kopecks"] for item in train)
    max_duration = max(item["duration_ms"] for item in train)
    train_metrics = _metrics(train)
    holdout_metrics = _metrics(holdout)
    return {
        "profile": profile,
        "train": {**train_metrics, "score_ppm": _score(train_metrics, profile, max_cost, max_duration)},
        "holdout": {**holdout_metrics, "score_ppm": _score(holdout_metrics, profile, max_cost, max_duration)},
        "holdout_disjoint": True,
        "active": False,
    }


def rank_candidates(candidates, observations, profile):
    """Deterministic profile ranking. Finance checks stay in the router."""
    profile = validate_profile(profile)
    if not isinstance(candidates, (tuple, list)) or not candidates:
        raise LearningError("candidates required")
    if not isinstance(observations, dict):
        raise LearningError("observations required")
    values = []
    for item in candidates:
        if not isinstance(item, dict) or not {"model_id", "max_cost_kopecks"} <= set(item):
            raise LearningError("invalid candidate")
        model_id = item["model_id"]
        cost = item["max_cost_kopecks"]
        if not isinstance(model_id, str) or not model_id:
            raise LearningError("invalid candidate model")
        if type(cost) is not int or cost < 0:
            raise LearningError("invalid candidate cost")
        evidence = observations.get(model_id) or {}
        if not isinstance(evidence, dict):
            raise LearningError("invalid observation")
        quality = evidence.get("success_rate_percent")
        if quality is None:
            quality = 0
        if type(quality) is not int or not 0 <= quality <= 100:
            raise LearningError("invalid quality observation")
        speed = evidence.get("average_duration_seconds")
        if speed is None:
            speed_ms = None
        elif isinstance(speed, (int, float)) and not isinstance(speed, bool) and speed >= 0:
            speed_ms = int(round(speed * 1000))
        else:
            raise LearningError("invalid speed observation")
        values.append((item, quality, speed_ms))
    max_cost = max(value[0]["max_cost_kopecks"] for value in values) or 1
    known_speeds = [value[2] for value in values if value[2] is not None]
    max_speed = max(known_speeds) if known_speeds else 1

    def score(value):
        item, quality, speed_ms = value
        cost_score = 1000000 - min(
            1000000, item["max_cost_kopecks"] * 1000000 // max_cost,
        )
        speed_value = max_speed if speed_ms is None else speed_ms
        speed_score = 1000000 - min(1000000, speed_value * 1000000 // max_speed)
        return (
            profile["quality"] * quality + profile["reliability"] * quality
            + profile["cost"] * cost_score + profile["speed"] * speed_score
        ) // 1000

    return min(values, key=lambda value: (
        -score(value), value[0]["max_cost_kopecks"], value[0]["model_id"],
    ))[0]


def propose(records, *, baseline, candidate, holdout_every=3):
    base = evaluate(records, baseline, holdout_every=holdout_every)
    proposed = evaluate(records, candidate, holdout_every=holdout_every)
    improvement = proposed["holdout"]["score_ppm"] - base["holdout"]["score_ppm"]
    return {
        "baseline": base,
        "candidate": proposed,
        "improvement_ppm": improvement,
        "recommended": improvement > 0,
        "activation_required": True,
        "active": False,
        "applied": False,
    }


def activate(proposal, *, owner=False):
    """Owner-only activation. Returns a profile; never persists or executes."""
    if owner is not True:
        raise PermissionError("Owner activation required")
    if not isinstance(proposal, dict) or proposal.get("recommended") is not True:
        raise LearningError("proposal without held-out improvement")
    if proposal.get("active") is not False or proposal.get("applied") is not False:
        raise LearningError("invalid activation state")
    profile = proposal.get("candidate", {}).get("profile")
    return {"active": True, "profile": validate_profile(profile), "source": "owner_activation"}
