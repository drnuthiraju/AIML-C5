"""Task loading and schema validation for the AIML-C5 evaluation suite."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

REQUIRED_FIELDS = {
    "task_id", "department", "task_description", "input_parameters",
    "expected_output", "expected_outcome", "verification_criteria",
    "difficulty_level",
}
ALLOWED_DIFFICULTIES = {"Easy", "Medium", "Hard"}


def validate_task(task: dict[str, Any]) -> None:
    """Raise ValueError when a task does not match the project task schema."""
    if not isinstance(task, dict):
        raise ValueError("Each task must be a JSON object.")
    missing = REQUIRED_FIELDS - task.keys()
    if missing:
        raise ValueError(f"Task {task.get('task_id', '<unknown>')} is missing: {sorted(missing)}")
    if not isinstance(task["task_id"], str) or not task["task_id"].strip():
        raise ValueError("task_id must be a non-empty string.")
    for field in ("department", "task_description", "expected_outcome"):
        if not isinstance(task[field], str) or not task[field].strip():
            raise ValueError(f"{field} must be a non-empty string in {task['task_id']}.")
    for field in ("input_parameters", "expected_output", "verification_criteria"):
        if not isinstance(task[field], dict):
            raise ValueError(f"{field} must be an object in {task['task_id']}.")
    if task["difficulty_level"] not in ALLOWED_DIFFICULTIES:
        raise ValueError(f"Invalid difficulty_level in {task['task_id']}.")


def load_tasks(path: str | Path) -> list[dict[str, Any]]:
    """Load and validate a JSON list of benchmark tasks."""
    path = Path(path)
    with path.open("r", encoding="utf-8") as file:
        tasks = json.load(file)
    if not isinstance(tasks, list):
        raise ValueError("Task dataset must contain a JSON array.")
    seen: set[str] = set()
    for task in tasks:
        validate_task(task)
        task_id = task["task_id"]
        if task_id in seen:
            raise ValueError(f"Duplicate task_id: {task_id}")
        seen.add(task_id)
    return tasks


def load_default_tasks() -> list[dict[str, Any]]:
    """Load eval/tasks.json relative to this module."""
    return load_tasks(Path(__file__).with_name("tasks.json"))
