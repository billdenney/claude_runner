"""``dedup_canonical_headers``: where a register field ends, and where an entry's note does.

Both are read by ``union_merge_lines.py`` and the verifiers through the same parser, so a line
read as part of the wrong field, or a note cut in the wrong place, is edited or deleted by them.
"""

from __future__ import annotations

from types import ModuleType

import pytest

from ._merge_skill_repo import load_helper

dd: ModuleType = load_helper("dedup_canonical_headers")
HEAD = "## Body size\n\n### WT (**canonical for weight**)\n\n"


def _examples(*lines: str) -> object:
    return dd._examples(dd._Field("Example models", ["- **Example models:**", *lines]))


class TestASemicolonInASubBullet:
    """Inline, ``;`` separates an entry from the next clause. In a sub-bullet it is part of
    what the line says about its model."""

    def test_a_sub_bullet_note_runs_past_a_semicolon(self) -> None:
        examples = _examples("  - `Smith_2025.R` -- 2-compartment PK; oral and IV dosing")
        assert [(e.model, e.note) for e in examples.entries] == [
            ("Smith_2025.R", "-- 2-compartment PK; oral and IV dosing")
        ]
        assert examples.prose == []

    def test_an_inline_entry_still_ends_at_a_semicolon(self) -> None:
        field = dd._Field("Example models", ["- **Example models:** `A.R` (x); closing remark"])
        examples = dd._examples(field)
        assert [(e.model, e.note) for e in examples.entries] == [("A.R", "(x)")]
        assert examples.prose == ["closing remark"]

    def test_a_sub_bullet_still_ends_an_entry_at_the_next_entry_and_at_a_sentence(self) -> None:
        examples = _examples(
            "  - `A.R` (x); with more; `B.R` (y). Extra sentence.",
        )
        assert [(e.model, e.note) for e in examples.entries] == [
            ("A.R", "(x); with more"),
            ("B.R", "(y)"),
        ]
        assert examples.prose == ["Extra sentence"]

    def test_the_union_does_not_copy_the_tail_of_a_note_a_second_time(self) -> None:
        """One branch words the note in parentheses, the one merged last with ``--`` and a ``;``:
        the longer note replaces the shorter, and the text after the ``;`` appears once."""
        u = load_helper("union_merge_lines")
        base = HEAD + "- **Example models:**\n  - `Smith_2025.R` -- plain\n"
        longer = HEAD + (
            "- **Example models:**\n"
            "  - `Smith_2025.R` (2-compartment PK; oral and IV dosing, adult)\n"
        )
        merged_last = HEAD + (
            "- **Example models:**\n  - `Smith_2025.R` -- 2-compartment PK; oral and IV dosing\n"
        )
        fork = u.entry_map(base)
        union = u.collect_entries(base, [(longer, fork), (merged_last, fork)])

        once = u.emit_merged(merged_last, union)

        assert once.text == longer
        assert u.emit_merged(once.text, union).text == once.text


class TestTextAfterTheFields:
    """A line that is no continuation of a field is not part of it, so a new entry is not put
    below it and deleting the field's last entry does not take it away."""

    PARAGRAPH = "Pathway names follow the enzyme suffix."

    def _block(self, *after: str) -> list[str]:
        return [
            "### WT (**canonical for weight**)",
            "- **Description:** body weight",
            "- **Example models:**",
            "  - `A.R` (a)",
            "",
            *after,
        ]

    @pytest.mark.parametrize(
        "after",
        [
            ["Pathway names follow the enzyme suffix."],
            ["---"],
            ["#### Notes", "Pathway names follow the enzyme suffix."],
            ["- Not a field, a list item."],
        ],
        ids=["paragraph", "rule", "subsection", "list item"],
    )
    def test_it_is_its_own_text_and_the_block_reads_back_whole(self, after: list[str]) -> None:
        lines = self._block(*after)
        block = dd._parse_block(lines)
        assert [f.name for f in block.fields] == [
            "Description",
            "Example models",
            dd.AFTER_FIELDS,
        ]
        assert block.lines() == lines
        examples = dd._examples(block.named("Example models")[0])
        assert [e.model for e in examples.entries] == ["A.R"]
        assert examples.prose == []

    def test_a_field_a_rule_separates_from_its_text_is_a_field_again_after_it(self) -> None:
        lines = [*self._block("---"), "- **Source aliases:**", "  - `x`"]
        block = dd._parse_block(lines)
        assert [f.name for f in block.fields] == [
            "Description",
            "Example models",
            dd.AFTER_FIELDS,
            "Source aliases",
        ]
        assert block.lines() == lines

    def test_a_wrapped_line_directly_after_the_label_stays_in_its_field(self) -> None:
        """Markdown continues a paragraph without indenting it, and only a blank line ends one."""
        lines = [
            "### WT",
            "- **Example models:** `A.R` (a),",
            "`B.R` (b)",
        ]
        block = dd._parse_block(lines)
        assert [f.name for f in block.fields] == ["Example models"]
        examples = dd._examples(block.fields[0])
        assert [e.model for e in examples.entries] == ["A.R", "B.R"]

    def test_an_entry_a_duplicate_adds_goes_above_the_text_after_the_fields(self) -> None:
        longer = self._block(self.PARAGRAPH)
        shorter = [
            "### WT (**canonical for weight**)",
            "- **Description:** body weight",
            "- **Example models:**",
            "  - `A.R` (a)",
            "  - `B.R` (b)",
        ]
        out, collapsed, hand = dd.dedup([*longer, "", *shorter])
        assert hand == []
        assert [(c.name, c.copies, c.examples) for c in collapsed] == [("WT", 2, ["B.R"])]
        assert [ln for ln in out if ln.strip()] == [
            "### WT (**canonical for weight**)",
            "- **Description:** body weight",
            "- **Example models:**",
            "  - `A.R` (a)",
            "  - `B.R` (b)",
            self.PARAGRAPH,
        ]

    def test_a_dropped_copys_paragraph_is_reported_not_lost(self) -> None:
        kept = [*self._block(self.PARAGRAPH)]
        dropped = [
            "### WT (**canonical for weight**)",
            "- **Description:** body weight",
            "- **Example models:**",
            "  - `A.R` (a)",
            "",
            "A different closing paragraph.",
        ]
        _, _, hand = dd.dedup([*kept, *dropped])
        assert [(h.name, [d.what for d in h.differences]) for h in hand] == [
            ("WT", [dd.AFTER_FIELDS])
        ]

    def test_a_field_a_copy_lacks_is_added_before_the_text_after_the_fields(self) -> None:
        keeper = dd._parse_block(
            [
                "### WT",
                "- **Description:** body weight",
                "",
                self.PARAGRAPH,
            ]
        )
        other = dd._parse_block(
            [
                "### WT",
                "- **Description:** body weight",
                "- **Example models:**",
                "  - `A.R` (a)",
            ]
        )
        models, differences = dd._carry_examples(keeper, other)
        assert (models, differences) == (["A.R"], [])
        assert [f.name for f in keeper.fields] == [
            "Description",
            "Example models",
            dd.AFTER_FIELDS,
        ]
        assert keeper.lines()[-1] == self.PARAGRAPH
