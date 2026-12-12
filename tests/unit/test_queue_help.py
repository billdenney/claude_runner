"""Tests for the Task-YAML authoring help (queue template / friendly errors)."""

from __future__ import annotations

import typing
from collections.abc import Iterator

import pytest
import yaml
from pydantic import BaseModel, ValidationError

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


def _typo(name: str) -> str:
    """``name`` with one letter changed (its first becomes another, so it is no field)."""
    return ("q" if name[0] != "q" else "z") + name[1:]


def _nested_models(
    model: type[BaseModel], path: tuple[int | str, ...] = (), seen: frozenset[type] = frozenset()
) -> Iterator[tuple[type[BaseModel], tuple[int | str, ...]]]:
    """Every model held by a field of ``model``, with the loc that reaches one of its fields.

    Knows lists, tuples and optionals; a field that holds a model in any other container (a
    mapping, say) fails here, so that a new kind of nesting is looked at, not skipped.
    """
    for name, field in model.model_fields.items():
        stack = [(field.annotation, (name,))]
        while stack:
            annotation, loc = stack.pop()
            if isinstance(annotation, type) and issubclass(annotation, BaseModel):
                if annotation not in seen:
                    yield annotation, (*path, *loc)
                    yield from _nested_models(annotation, (*path, *loc), seen | {model, annotation})
                continue
            origin = typing.get_origin(annotation)
            args = typing.get_args(annotation)
            if origin in (list, tuple):
                stack += [(arg, (*loc, 0)) for arg in args if arg is not Ellipsis]
            elif origin is typing.Union or str(origin) == "<class 'types.UnionType'>":
                stack += [(arg, loc) for arg in args if arg is not type(None)]
            elif any(isinstance(a, type) and issubclass(a, BaseModel) for a in args):
                pytest.fail(f"{model.__name__}.{name}: a model inside {annotation!r}")


@pytest.mark.parametrize("root", [Task, TaskState], ids=lambda m: m.__name__)
def test_a_typo_in_every_nested_field_resolves_to_the_model_that_holds_it(root) -> None:
    """Enumerates every model reachable from the schema, so a nested model added later is
    covered without anyone remembering to write its case."""
    from claude_task_runner.queue import help as help_mod

    found = list(_nested_models(root))
    for owner, loc in found:
        for field_name in owner.model_fields:
            assert help_mod._owner_of(root, (*loc, _typo(field_name))) is owner, (
                root.__name__,
                loc,
                field_name,
            )
            near = f"unknown field '{'.'.join(map(str, (*loc, _typo(field_name))))}' (did you mean '{field_name}'?)"
            err = ValidationError.from_exception_data(
                root.__name__,
                [{"type": "extra_forbidden", "loc": (*loc, _typo(field_name)), "input": 1}],
            )
            assert near in explain_validation_error(err, model=root), (
                root.__name__,
                loc,
                field_name,
            )
    # The walk finds the models that exist today, so a loop over nothing cannot pass.
    assert {owner.__name__ for owner, _ in found} >= {
        Task: {"ReadinessRequirement"},
        TaskState: {"TaskHold", "InputFingerprint", "RunRecord", "TokenUsage"},
    }[root]


@pytest.mark.parametrize(
    "loc",
    [("nope", 0, "paht"), ("session_id", "x"), ("requires", 0, "path", "deeper", "x")],
    ids=["no such field", "a field that holds no model", "past a leaf"],
)
def test_a_key_whose_model_cannot_be_located_says_so_instead_of_guessing(loc) -> None:
    err = ValidationError.from_exception_data(
        "Task", [{"type": "extra_forbidden", "loc": loc, "input": 1}]
    )
    msg = explain_validation_error(err, model=Task)
    name = ".".join(map(str, loc))
    assert (
        f"  unknown field '{name}' -- not a valid key; the model that holds it could not be "
        "located, so no key is suggested"
    ) in msg
    assert "did you mean" not in msg
    assert "not a valid Task key" not in msg
