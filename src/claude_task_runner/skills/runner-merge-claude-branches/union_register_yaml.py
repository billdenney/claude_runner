#!/usr/bin/env python3
"""Rebuild every YAML register entry a merged branch touched from all branches' changes.

nlmixr2lib keeps each register entry in a file of its own,
``data-raw/registers/<register>/<name>.yaml``, so two branches collide only
when they touch the same entry. There ``-X theirs`` still keeps one side of
each conflicting hunk: of two branches that add the same new canonical, or
append a model to the same list, the later merge's wording survives, and
hunks of two copies can interleave into a file that is not valid YAML.

This script takes nothing from the merge result. For each entry file a member
of the merge set (merge_set.py) changed in its own diff, it starts from the
base's entry and applies each member's change, fork point to merged commit:

* ``names``, ``pattern``, ``example_models``: what the member added is added
  and what it removed is removed. A one-for-one replacement (a rename) keeps
  the old item's place.
* ``source_aliases``: the same, item by item; an item with the same alias as
  one already there but another note is a second item.
* ``name_notes``: the same, name by name.
* prose (``description``, ``role``, ``notes``, ``reference_category``): a
  field only one side changed takes that side's text. Otherwise the sentences
  the member added are appended, or replace the ones it removed. When the
  sentences it removed are no longer there, both sides reworded the same
  text: the entry keeps its wording and the member's goes to the report.
  Of two texts written independently for a new entry, ``notes`` keeps every
  sentence of both, and any other field keeps the longer and reports the
  other. Where the base has a text and the branch, which never saw it, wrote
  its own, the base's is kept and the branch's reported.
* any other field: a value only one side changed takes that side's. When both
  changed it the entry keeps the base's (or the first member's) and the
  other goes to the report; ``gloss`` and ``section`` only classify and
  title the entry, so for them it is printed, not reported.

An entry file the base has since renamed is found under its new path, which is
printed. Git pairs a removed file with an added one by the similarity of their
text, and two entries share much of theirs, so a pair counts as a rename only
when the entries also share a name, an alias or half their example models. An
entry the base removed stays removed, and one a member removed is removed
unless the base or another member changed it; a change dropped either way is
reported.
A new file whose names another file already registers is folded into that
file, since the package refuses a name registered twice; a partial overlap is
reported.

``_schema*.yaml`` and ``_policies.yaml`` hold no entry. They keep the merge's
text, and one that two sides changed is reported.

A file is rewritten only when its parsed content differs from the union, in
the format R's yaml package writes (block lists at the parent's indent, 80
columns), so an entry the merge got right is left byte for byte.

``--check`` changes nothing and verifies the worktree as it stands, for the
gates after a hand union: every entry file parses, no name is registered
twice in a register, and every model a merged branch filed in a register is
still in one of its entries. Names are not compared there, because a hand
edit after the union may rename them on purpose.

Exit codes: 0 done, or ``--check`` found nothing; 1 ``--check`` found a loss
or a duplicate, listed; 2 it could not run: a bad argument, a ref that does
not resolve, an entry of the base or of a merged branch that is not a YAML
mapping, no worktree with ``--branch`` checked out, an empty merge set, no
PyYAML, or a crash.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import traceback
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import merge_set
from register_lines import sentence_list

try:
    import yaml
except ImportError:
    print("ERROR: (yaml) python3 has no PyYAML; install python3-yaml", file=sys.stderr)
    sys.exit(2)

DEFAULT_ROOT = "data-raw/registers"
LIST_FIELDS = ("names", "pattern", "example_models")
PROSE_FIELDS = ("description", "role", "notes", "reference_category")
QUIET_FIELDS = ("gloss", "section")
NOT_ENTRIES = re.compile(r"^(_schema.*|_policies)\.yaml$")
# libyaml's, which R's yaml package writes with too, so an entry this script
# rewrites wraps as R would; the Python ones where PyYAML was built without it.
LOADER: Any = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
DUMPER = getattr(yaml, "CSafeDumper", yaml.SafeDumper)
YAML11_BOOLEANS = frozenset(("y", "Y", "n", "N"))

Entry = dict[str, Any]


def fail(message: str) -> int:
    print(f"ERROR: (yaml) {message}", file=sys.stderr)
    return 2


_Dumper: Any = type("_Dumper", (DUMPER,), {})


def _represent_str(dumper: Any, value: str) -> Any:
    """R's yaml writer quotes a bare y or n, which YAML 1.1 reads as a boolean."""
    style = "'" if value in YAML11_BOOLEANS else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


def _represent_bool(dumper: Any, value: bool) -> Any:
    """R's yaml writer spells a logical yes or no."""
    return dumper.represent_scalar("tag:yaml.org,2002:bool", "yes" if value else "no")


_Dumper.add_representer(str, _represent_str)
_Dumper.add_representer(bool, _represent_bool)


def heading_lists(entry: Entry) -> Entry:
    """``entry`` with its names and patterns as lists, as the register schema
    has them; a branch that wrote its entry from R has a single one as a scalar."""
    return {k: as_list(v) if k in ("names", "pattern") else v for k, v in entry.items()}


def dump(entry: Entry) -> str:
    text: str = yaml.dump(entry, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=80)
    return text


_Loader: Any = type("_Loader", (LOADER,), {})


def _construct_mapping(loader: Any, node: Any) -> dict[Any, Any]:
    """A mapping, refusing a repeated key as R's yaml reader does; PyYAML keeps
    the last value and drops the others silently."""
    pairs = loader.construct_pairs(node, deep=True)
    out: dict[Any, Any] = {}
    for key, value in pairs:
        if key in out:
            raise yaml.constructor.ConstructorError(
                None, None, f"found the key {key!r} twice", node.start_mark
            )
        out[key] = value
    return out


_Loader.add_constructor("tag:yaml.org,2002:map", _construct_mapping)


def parse(text: str, where: str) -> Entry:
    try:
        entry = yaml.load(text, Loader=_Loader)
    except (yaml.YAMLError, ValueError) as err:
        raise ValueError(f"{where} is not valid YAML: {err}") from err
    if not isinstance(entry, dict):
        raise ValueError(f"{where} is not a YAML mapping")
    return entry


def is_entry(path: str, root: str) -> bool:
    """Whether ``path`` is ``<root>/<register>/<entry>.yaml``."""
    parts = path[len(root) + 1 :].split("/")
    return len(parts) == 2 and parts[1].endswith(".yaml") and not NOT_ENTRIES.match(parts[1])


def as_list(value: Any) -> list[Any]:
    """A field as a list: R writes a vector of one as a scalar."""
    if value is None:
        return []
    return list(value) if isinstance(value, list) else [value]


@dataclass
class Change:
    """What one member did to one path."""

    ref: str
    fork: str
    path: str
    old: Entry | None
    new: Entry | None


@dataclass
class Aside:
    """Wording the union kept out of an entry."""

    path: str
    field: str
    ref: str
    kept: Any
    other: Any
    why: str


@dataclass
class Result:
    entries: dict[str, Entry | None] = field(default_factory=dict)
    asides: list[Aside] = field(default_factory=list)
    printed: list[str] = field(default_factory=list)


class Blobs:
    """Parsed entries by blob id, each read once."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.cache: dict[str, Entry] = {}

    def fetch(self, wanted: dict[str, str]) -> None:
        """Read the blobs of ``wanted`` (id -> where it is) in one git process."""
        oids = [oid for oid in wanted if oid not in self.cache]
        proc = subprocess.run(
            ["git", "cat-file", "--batch"],
            cwd=self.repo, input="\n".join(oids).encode(), capture_output=True, check=False,
        )  # fmt: skip
        if proc.returncode != 0:
            raise merge_set.GitError(f"git cat-file --batch failed: {proc.stderr.decode()[:400]}")
        at = 0
        for oid in oids:
            end = proc.stdout.index(b"\n", at)
            head = proc.stdout[at:end].split()
            if len(head) != 3 or head[1] != b"blob":
                raise merge_set.GitError(f"cannot read {wanted[oid]} ({oid})")
            size = int(head[2])
            text = proc.stdout[end + 1 : end + 1 + size].decode("utf-8")
            self.cache[oid] = parse(text, wanted[oid])
            at = end + size + 2

    def entry(self, oid: str, where: str) -> Entry:
        if oid not in self.cache:
            self.cache[oid] = parse(merge_set.git(self.repo, "cat-file", "blob", oid), where)
        return self.cache[oid]


def tree(repo: Path, commit: str, root: str) -> dict[str, str]:
    """``path -> blob id`` for every file under ``root`` at ``commit``."""
    listed = merge_set.git(repo, "ls-tree", "-r", "-z", "--full-tree", commit, "--", root)
    found = {}
    for item in listed.split("\0"):
        meta, _, path = item.partition("\t")
        if path:
            found[path] = meta.split()[2]
    return found


def own_diff(repo: Path, member: merge_set.Member, root: str) -> list[tuple[str, str, str]]:
    """``(path, old blob, new blob)`` for each file of ``root`` the member's own
    diff changed; an id of zeros is a side that lacks the file."""
    raw = merge_set.git(
        repo, "diff", "--raw", "--no-renames", "--no-abbrev", "-z",
        member.fork, member.merged, "--", root,
    )  # fmt: skip
    parts = raw.split("\0")
    out = []
    for meta, path in zip(parts[0::2], parts[1::2], strict=False):
        _, _, old, new, _ = meta.split()
        out.append((path, old, new))
    return out


class Renames:
    """Where the base keeps an entry file that a fork point had at another path."""

    def __init__(self, repo: Path, base: str, root: str) -> None:
        self.repo, self.base, self.root = repo, base, root
        self.by_fork: dict[str, dict[str, str]] = {}

    def of(self, fork: str, path: str) -> str | None:
        if fork not in self.by_fork:
            raw = merge_set.git(
                self.repo, "diff", "-M30%", "-l0", "--diff-filter=R", "--name-status", "-z",
                fork, self.base, "--", self.root,
            )  # fmt: skip
            parts = raw.split("\0")
            self.by_fork[fork] = dict(zip(parts[1::3], parts[2::3], strict=False))
        return self.by_fork[fork].get(path)


def same_entry(old: Entry, new: Entry) -> bool:
    """Whether ``new`` is ``old`` renamed, not another entry of similar text."""
    for key in ("names", "pattern"):
        if set(map(str, as_list(old.get(key)))) & set(map(str, as_list(new.get(key)))):
            return True
    if aliases(old) & aliases(new):
        return True
    models = set(map(str, as_list(old.get("example_models"))))
    kept = models & set(map(str, as_list(new.get("example_models"))))
    return bool(models) and 2 * len(kept) >= len(models)


def aliases(entry: Entry) -> set[str]:
    items = as_list(entry.get("source_aliases"))
    return {str(item.get("alias") if isinstance(item, dict) else item) for item in items}


def merge_items(current: list[Any], old: list[Any], new: list[Any]) -> list[Any]:
    """``current`` with what ``new`` adds to ``old`` added, and what it removes removed."""
    removed = [item for item in old if item not in new]
    added = [item for item in new if item not in old]
    out = list(current)
    if len(removed) == len(added):
        for gone, come in zip(removed, added, strict=True):
            if gone in out and come not in out:
                out[out.index(gone)] = come
    out = [item for item in out if item not in removed]
    return out + [item for item in added if item not in out]


def merge_prose(current: str, old: str, new: str) -> str | None:
    """``current`` with the sentences ``new`` changed in ``old``; None when it
    no longer has a sentence ``new`` removed."""
    now, was, will = sentence_list(current), sentence_list(old), sentence_list(new)
    removed = [s for s in was if s not in will]
    added = [s for s in will if s not in was and s not in now]
    if any(s not in now for s in removed):
        return None
    if not removed:
        return " ".join([current, *added]) if added else current
    at = now.index(removed[0])
    kept_before = [s for s in now[:at] if s not in removed]
    kept_after = [s for s in now[at:] if s not in removed]
    return " ".join([*kept_before, *added, *kept_after])


def insert_key(entry: Entry, key: str, value: Any, like: Entry) -> Entry:
    """``entry`` with ``key`` after the nearest key that precedes it in ``like``."""
    before = list(like)[: list(like).index(key)]
    after = next((k for k in reversed(before) if k in entry), None)
    out: Entry = {}
    if after is None:
        out[key] = value
    for k, v in entry.items():
        out[k] = v
        if k == after:
            out[key] = value
    return out


class Union:
    """The entries of the base with every member's changes applied."""

    def __init__(self) -> None:
        self.result = Result()
        self.base: dict[str, Entry] = {}

    def aside(self, change_path: str, name: str, ref: str, kept: Any, other: Any, why: str) -> None:
        if name in QUIET_FIELDS:
            self.result.printed.append(
                f"{change_path}: {name} kept as {kept!r}; {ref} has {other!r}"
            )
        else:
            self.result.asides.append(Aside(change_path, name, ref, kept, other, why))

    def apply(self, path: str, change: Change) -> None:
        """Apply one member's change to the entry at ``path``."""
        entries = self.result.entries
        current = entries[path]
        if current is None:
            if change.old is None:
                assert change.new is not None
                entries[path] = change.new
            elif change.new is not None:
                self.aside(path, "(whole entry)", change.ref, None, change.new,
                           "the entry was removed, and this branch changed it")  # fmt: skip
            return
        if change.new is None:
            if current == change.old:
                entries[path] = None
            else:
                self.aside(path, "(whole entry)", change.ref, current, None,
                           "this branch removed the entry, and the base or another branch"
                           " changed it")  # fmt: skip
            return
        entries[path] = self.fields(path, current, change.old, change.new, change.ref)

    def fields(self, path: str, current: Entry, old: Entry | None, new: Entry, ref: str) -> Entry:
        out = dict(current)
        was = old or {}
        for key in dict.fromkeys([*new, *was]):
            before, after = was.get(key), new.get(key)
            if before == after:
                continue
            have = out.get(key)
            if (
                key == "reference_category"
                and have is None
                and old is None
                and out.get("type") in ("continuous", "count")
            ):
                self.aside(path, key, ref, None, after,
                           "a continuous or count covariate has no reference category")  # fmt: skip
                continue
            value = self.value(path, key, have, before, after, ref)
            if value == have:
                continue
            if value is None:
                out.pop(key, None)
            elif key in out:
                out[key] = value
            else:
                out = insert_key(out, key, value, new)
        return out

    def value(self, path: str, key: str, have: Any, before: Any, after: Any, ref: str) -> Any:
        """The field's value once ``ref``'s change ``before`` -> ``after`` is on ``have``."""
        if have == after:
            return have
        if have == before:
            return after
        if key in LIST_FIELDS or key == "source_aliases":
            items = merge_items(as_list(have), as_list(before), as_list(after))
            if not items:
                return None
            scalar = len(items) == 1 and not any(isinstance(v, list) for v in (have, before, after))
            return items[0] if scalar else items
        if key == "name_notes" and all(isinstance(v, dict | None) for v in (have, before, after)):
            return self.name_notes(path, have or {}, before or {}, after or {}, ref)
        if key in PROSE_FIELDS and isinstance(have, str) and isinstance(after, str):
            return self.prose(path, key, have, before, after, ref)
        self.aside(path, key, ref, have, after, "both sides set this field")
        return have

    def name_notes(
        self, path: str, have: Entry, before: Entry, after: Entry, ref: str
    ) -> Entry | None:
        out = dict(have)
        for name in dict.fromkeys([*after, *before]):
            if before.get(name) == after.get(name) or out.get(name) == after.get(name):
                continue
            if out.get(name) != before.get(name):
                self.aside(path, f"name_notes: {name}", ref, out.get(name), after.get(name),
                           "both sides set this note")  # fmt: skip
            elif after.get(name) is None:
                out.pop(name, None)
            else:
                out[name] = after[name]
        return out or None

    def prose(self, path: str, key: str, have: str, before: Any, after: str, ref: str) -> str:
        if isinstance(before, str):
            merged = merge_prose(have, before, after)
            if merged is not None:
                return merged
            self.aside(path, key, ref, have, after, "both sides reworded this text")
            return have
        now, will = sentence_list(have), sentence_list(after)
        extra = [s for s in will if s not in now]
        if not extra:
            return have
        if all(s in will for s in now):
            return after
        if key == "notes":
            return " ".join([have, *extra])
        if self.base.get(path, {}).get(key) == have:
            self.aside(path, key, ref, have, after,
                       "the base has this text and the branch wrote its own")  # fmt: skip
            return have
        kept, other = (have, after) if len(have) >= len(after) else (after, have)
        self.aside(path, key, ref, kept, other,
                   "two branches wrote this field independently; the longer is kept")  # fmt: skip
        return kept

    def fold_duplicates(self, others: dict[str, Entry], new_paths: Iterable[str]) -> None:
        """Fold each new file whose names another file registers into that file.

        ``others`` holds the base's entries no member touched."""
        entries = self.result.entries
        fresh = set(new_paths)
        owner: dict[tuple[str, str], str] = {}
        live = {**others, **{p: e for p, e in entries.items() if e is not None}}
        # The base's files own their names first, then the new files that
        # register the most, so a one-name file folds into a family's.
        order = sorted(live, key=lambda p: (p in fresh, -len(as_list(live[p].get("names"))), p))
        for path in order:
            register = path.rsplit("/", 1)[0]
            names = [str(name) for name in as_list(live[path].get("names"))]
            taken = {name: owner[register, name] for name in names if (register, name) in owner}
            if not taken:
                for name in names:
                    owner[register, name] = path
                continue
            targets = sorted(set(taken.values()))
            if path in fresh and len(targets) == 1 and len(taken) == len(names):
                target = targets[0]
                self.result.printed.append(f"{path}: folded into {target}, which has its name(s)")
                folded = {k: v for k, v in live[path].items() if k != "names"}
                live[target] = self.fields(target, live[target], None, folded, f"({path})")
                entries[target] = live[target]
                entries[path] = None
            else:
                self.aside(path, "names", "(merge result)", ", ".join(targets), sorted(taken),
                           "these names are also registered by the file(s) shown as kept,"
                           " and the package refuses a name registered twice")  # fmt: skip
                for name in names:
                    owner.setdefault((register, name), path)


def shown(value: Any) -> str:
    if value is None:
        return "(removed)"
    if isinstance(value, str):
        return value
    return dump(value).rstrip("\n") if isinstance(value, dict) else ", ".join(map(str, value))


def write_report(path: Path, asides: Sequence[Aside]) -> None:
    lines = [
        "# YAML register wording set aside",
        "",
        "Two sides of the merge changed one field of a register entry in ways no rule",
        "combines. Each entry holds the kept text below; union the other into it by",
        "hand where it adds something, keeping each source's attribution.",
        "",
    ]
    for item in asides:
        lines += [f"## {item.path}: {item.field}", "", f"From {item.ref}: {item.why}.", ""]
        lines += ["Kept:", "", "````", shown(item.kept), "````", ""]
        lines += ["Set aside:", "", "````", shown(item.other), "````", ""]
    with path.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def on_disk(path: Path) -> Entry | None:
    """The entry the merge left at ``path``; None when absent or not an entry."""
    try:
        return parse(path.read_text(encoding="utf-8"), str(path))
    except (FileNotFoundError, UnicodeDecodeError, ValueError):
        return None


def union(
    repo: Path, base: str, members: Sequence[merge_set.Member], root: str
) -> tuple[Result, dict[str, list[str]]]:
    """The union, and who touched each file under ``root`` that is no entry."""
    blobs, renames = Blobs(repo), Renames(repo, base, root)
    base_tree = tree(repo, base, root)
    changes: dict[str, list[Change]] = defaultdict(list)
    unmerged: dict[str, list[str]] = defaultdict(list)
    renamed: dict[str, str] = {}
    for member in members:
        for path, old, new in own_diff(repo, member, root):
            if not is_entry(path, root):
                unmerged[path].append(member.ref)
                if merge_set.blob_id(repo, base, path) != merge_set.blob_id(
                    repo, member.fork, path
                ):
                    unmerged[path].append(base)
                continue
            where = f"{path} of {member.ref}"
            before = blobs.entry(old, f"{where} at its fork") if old.strip("0") else None
            after = blobs.entry(new, where) if new.strip("0") else None
            target = path
            if before is not None and path not in base_tree:
                moved = renames.of(member.fork, path)
                if moved is not None and same_entry(
                    before, blobs.entry(base_tree[moved], f"{base}:{moved}")
                ):
                    target = moved
                    renamed[path] = moved
                elif moved is not None:
                    # git merge pairs them too, and writes this branch's edit
                    # into the other entry; list it, so the base's comes back.
                    changes.setdefault(moved, [])
            changes[target].append(Change(member.ref, member.fork, path, before, after))
    work = Union()
    entries = work.result.entries
    for path, moved in sorted(renamed.items()):
        work.result.printed.append(f"{path}: the base has renamed it to {moved}")
    blobs.fetch({oid: path for path, oid in base_tree.items() if is_entry(path, root)})
    work.base = {
        path: blobs.entry(oid, f"{base}:{path}")
        for path, oid in base_tree.items()
        if is_entry(path, root)
    }
    for path in sorted(changes):
        entries[path] = work.base.get(path)
        # A removal goes last, so it is dropped whenever another member changed
        # the entry, whichever branch's name sorts first.
        for change in sorted(changes[path], key=lambda change: change.new is None):
            # The member's own path goes when the base keeps the entry elsewhere.
            if change.path != path:
                entries.setdefault(change.path, None)
            work.apply(path, change)
    others = {path: entry for path, entry in work.base.items() if path not in entries}
    work.fold_duplicates(others, [path for path in entries if path not in base_tree])
    for path, entry in entries.items():
        if entry is not None:
            entries[path] = heading_lists(entry)
    return work.result, unmerged


def write_entries(worktree: Path, entries: dict[str, Entry | None]) -> list[str]:
    """Write what the worktree's entries lack; the paths changed."""
    changed = []
    for path, entry in sorted(entries.items()):
        file = worktree / path
        if entry is None:
            if file.exists():
                file.unlink()
                changed.append(path)
        elif on_disk(file) != entry:
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(dump(entry), encoding="utf-8", newline="\n")
            changed.append(path)
    return changed


def check(repo: Path, worktree: Path, members: Sequence[merge_set.Member], root: str) -> list[str]:
    """What ``--check`` finds wrong with the worktree's registers."""
    problems = []
    owner: dict[tuple[str, str], str] = {}
    models: dict[str, set[str]] = defaultdict(set)
    for file in sorted((worktree / root).glob("*/*.yaml")):
        path = file.relative_to(worktree).as_posix()
        if not is_entry(path, root):
            continue
        try:
            entry = parse(file.read_text(encoding="utf-8"), path)
        except (UnicodeDecodeError, ValueError) as err:
            problems.append(str(err))
            continue
        register = file.parent.name
        models[register].update(map(str, as_list(entry.get("example_models"))))
        for name in map(str, as_list(entry.get("names"))):
            first = owner.setdefault((register, name), path)
            if first != path:
                problems.append(f"{name} is registered by both {first} and {path}")
    blobs = Blobs(repo)
    lost: dict[tuple[str, str], list[str]] = defaultdict(list)
    for member in members:
        for path, old, new in own_diff(repo, member, root):
            if not is_entry(path, root) or not new.strip("0"):
                continue
            where = f"{path} of {member.ref}"
            after = blobs.entry(new, where)
            before = blobs.entry(old, f"{where} at its fork") if old.strip("0") else {}
            register = path.split("/")[-2]
            had = as_list(before.get("example_models"))
            for model in map(str, as_list(after.get("example_models"))):
                if model not in had and model not in models[register]:
                    lost[register, model].append(f"{member.ref} ({path})")
    for (register, model), refs in sorted(lost.items()):
        problems.append(f"{model} is in no {register} entry; added by {', '.join(refs)}")
    return problems


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        description="Rebuild every YAML register entry a merged branch touched."
    )
    ap.add_argument("--repo", required=True)
    ap.add_argument(
        "--branch", required=True, help="the consolidation branch (worktree checked out)"
    )
    ap.add_argument("--base", default="origin/main")
    ap.add_argument("--pattern", default="origin/claude/*")
    ap.add_argument("--extra-ref", action="append", default=[], help="additional ref (repeatable)")
    ap.add_argument("--root", default=DEFAULT_ROOT, help="the directory of the registers")
    ap.add_argument("--report", metavar="FILE", help="append the wording set aside to FILE")
    ap.add_argument("--check", action="store_true", help="verify the worktree; change nothing")
    merge_set.add_record_argument(ap)
    args = ap.parse_args(argv)
    try:
        root = merge_set.normalise_path(args.root)
    except merge_set.GitError as err:
        return fail(f"--root: {err}")
    repo = Path(args.repo)
    if not repo.is_dir():
        return fail(f"--repo {repo} is not a directory")
    named = [("--base", args.base), ("--branch", args.branch)]
    named += [("--extra-ref", ref) for ref in args.extra_ref if ref]
    for flag, ref in named:
        if not merge_set.resolves(repo, ref):
            return fail(f"{flag} {ref!r} does not resolve to a commit in {repo}")
    worktree = merge_set.worktree_of(repo, args.branch)
    if worktree is None:
        return fail(f"no worktree of {repo} has --branch {args.branch!r} checked out")
    refs = merge_set.candidate_refs(repo, args.pattern, args.extra_ref)
    record = merge_set.read_record(args.merged_record) if args.merged_record else None
    found = merge_set.compute(repo, args.branch, args.base, refs, record)
    for line in found.summary():
        print(f"    (yaml) {line}")
    if not found.members:
        return fail(merge_set.empty_message(args.pattern, args.branch, args.base))
    if args.check:
        problems = check(repo, worktree, found.members, root)
        for problem in problems:
            print(f"    LOST OR DUPLICATED: {problem}")
        if not problems:
            print(f"    (yaml) every model filed by {len(found.members)} branch(es) is in {root}")
        return 1 if problems else 0

    result, unmerged = union(repo, args.base, found.members, root)
    for path, sides in sorted(unmerged.items()):
        if len(set(sides)) > 1:
            result.asides.append(
                Aside(path, "(whole file)", ", ".join(dict.fromkeys(sides)),
                      "the merge's text, unchecked", "see each side's own diff",
                      "several sides changed this file, and only entries are unioned")
            )  # fmt: skip
    changed = write_entries(worktree, result.entries)
    for note in result.printed:
        print(f"    (yaml) {note}")
    print(
        f"    (yaml) {len(result.entries)} entry file(s) touched by {len(found.members)}"
        f" branch(es); {len(changed)} differed from the union and were rewritten"
    )
    for path in changed:
        print(f"      {path}")
    if result.asides:
        print(f"    HAND UNION NEEDED: {len(result.asides)} field(s) set aside")
        for item in result.asides:
            print(f"      {item.path}: {item.field} ({item.ref})")
        if args.report:
            write_report(Path(args.report), result.asides)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (merge_set.GitError, ValueError, subprocess.SubprocessError) as err:
        sys.exit(fail(str(err)))
    except Exception:
        traceback.print_exc()
        sys.exit(2)
