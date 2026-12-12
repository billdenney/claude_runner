"""Tests for the Task-YAML authoring help (queue template / friendly errors)."""

from __future__ import annotations

import yaml
from pydantic import ValidationError

from claude_task_runner.queue.help import (
    _EXAMPLES,
    _FEATURED,
    explain_validation_error,
    field_reference,
    task_template,
)
from claude_task_runner.queue.schema import Task, TaskState


def test_template_covers_every_field():
    # Drift guard: adding a Task field without updating the template fails here.
    tpl = task_template()
    assert [name for name in Task.model_fields if f"{name}:" not in tpl] == []


def test_template_is_itself_a_valid_task():
    data = yaml.safe_load(task_template())
    task = Task.model_validate(data)
    assert task.id and task.title and task.prompt


def test_field_reference_lists_all_fields_with_descriptions():
    ref = field_reference()
    for name in Task.model_fields:
        assert name in ref, f"{name} missing from field reference"
    # description text is lifted from the model's attribute docstrings
    assert "filename stem" in ref  # from id's docstring


def test_explain_unknown_field_suggests_closest_and_points_to_template():
    msg = ""
    try:
        Task.model_validate(
            {"schema_version": 2, "id": "x", "title": "t", "prompt": "p", "idd": "y"}
        )
    except ValidationError as exc:
        msg = explain_validation_error(exc, "todo/x.yaml")
    assert "unknown field 'idd'" in msg
    assert "did you mean 'id'" in msg
    assert "queue template" in msg


def test_explain_missing_required_and_bad_enum():
    msg = ""
    try:
        Task.model_validate({"schema_version": 2, "title": "t", "priority": "urgent"})
    except ValidationError as exc:
        msg = explain_validation_error(exc)
    assert "required field 'id' is missing" in msg
    assert "required field 'prompt' is missing" in msg
    assert "invalid value 'urgent'" in msg
    assert "low" in msg and "high" in msg


def test_curated_tables_reference_only_real_fields():
    # The two curated tables are keyed by field name; a rename must not leave a
    # stale entry. (Structure/types/defaults/descriptions come from the model.)
    fields = set(Task.model_fields)
    assert set(_EXAMPLES) <= fields, set(_EXAMPLES) - fields
    assert set(_FEATURED) <= fields, set(_FEATURED) - fields


def _explain(model, payload, path="todo/x.yaml") -> str:
    try:
        model.model_validate(payload)
    except ValidationError as exc:
        return explain_validation_error(exc, path, model)
    raise AssertionError("the payload was valid")


TASK = {"schema_version": 2, "id": "x", "title": "t", "prompt": "p"}


def test_the_message_starts_with_the_path_of_the_file():
    msg = _explain(Task, {**TASK, "idd": "y"})
    assert msg.startswith("todo/x.yaml: invalid task YAML:\n")
    assert _explain(Task, {**TASK, "idd": "y"}, path=None).startswith("invalid task YAML:\n")


def test_a_misspelt_nested_key_is_matched_against_the_keys_of_its_own_model():
    """`requires.0.paht` is a requirement's `path`, not a suggestion from the task's keys."""
    msg = _explain(Task, {**TASK, "requires": [{"kind": "file", "paht": "/tmp/a"}]})
    assert (
        "  unknown field 'requires.0.paht' (did you mean 'path'?) -- not a valid "
        "ReadinessRequirement key" in msg
    )
    assert "did you mean 'requires'" not in msg


def test_a_nested_key_with_no_close_match_gets_no_suggestion():
    msg = _explain(Task, {**TASK, "requires": [{"kind": "file", "zzzzzz": 1}]})
    assert "  unknown field 'requires.0.zzzzzz' -- not a valid ReadinessRequirement key" in msg


def test_a_top_level_key_is_still_matched_against_the_tasks_keys():
    msg = _explain(Task, {**TASK, "idd": "y"})
    assert "  unknown field 'idd' (did you mean 'id'?) -- not a valid Task key" in msg


def test_another_model_is_named_by_its_own_class_and_has_no_template_hint():
    msg = _explain(TaskState, {"task_id": "x", "status": "pending", "statuss": "pending"})
    assert msg.startswith("todo/x.yaml: invalid TaskState YAML:\n")
    assert "  unknown field 'statuss' (did you mean 'status'?) -- not a valid TaskState key" in msg
    assert "Valid TaskState fields: " in msg
    assert "Valid Task fields" not in msg
    assert "queue template" not in msg
