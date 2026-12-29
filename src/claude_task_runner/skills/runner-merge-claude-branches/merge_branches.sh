#!/bin/bash
# Consolidate per-task claude/* branches into one review-ready branch.
#
# End-to-end orchestrator for /runner-merge-claude-branches. Runs:
#   1. Pre-flight survey (which branches have unmerged commits, leaving out
#      each whose tip commit subject marks it WIP or held; stops if two
#      branches add one path with different content, or a branch adds a path
#      the base already has with other content)
#   2. Worktree creation off the configured base
#   3. Sequential merge with -X theirs
#   4. Resurrected-path guard (re-remove files the base deleted that a
#      stale branch brought back via -X theirs)
#   5. Register repairs: union-merge of the Example-models fields of
#      covariate-columns.md and of every register file (recovers the
#      annotations -X theirs would have lost), dedup of duplicate canonical
#      headers, restore of dropped canonical blocks, then the contribution
#      verifier: a loss it reports goes into the hand-union report and stops
#      the run before the push (step 10), unless --accept-verifier-losses.
#      A base with data-raw/registers/ keeps each entry as a YAML file and
#      its markdown registers frozen: those repairs and checks are replaced
#      by union_register_yaml.py, which rebuilds every entry a merged branch
#      touched from each branch's own change to it, and its --check.
#      Every repair and verify step reads only the merge set: the branches
#      this run merged, each at the commit it merged (merge_set.py).
#   6. Union-merge of NEWS.md, then the line check: a line a merged branch
#      added to a register or NEWS.md that the result lacks goes into the
#      hand-union report and stops the run before the push, unless
#      --accept-line-losses (verify_added_lines.py). Then the revert check:
#      register content the base has that the merge lost and no merged branch
#      removed stops the run, unless --accept-reverts
#      (verify_no_base_reverts.py)
#   7. R-side registry regeneration (buildModelDb + document), after the
#      rename of covariate effects that merged branches still spell with the
#      retired prefix (data-raw/rename-covariate-effect-prefix.R, when the
#      worktree has it) and a pre-check that stops the run early on what
#      buildModelDb would stop on: a canonical registered twice in any
#      register, or a convention error in a model the merge added or changed
#      (precheck_regen.R)
#   8. devtools::check pre-push gate, after the source-tree tests (8a): when
#      the worktree has .github/scripts/run-source-tree-tests.R, it runs the
#      tests R CMD check skips, since they read the checkout, not the
#      installed package. They run first because they fail sooner.
#   9. Parallel vignette validation pre-push gate
#  10. Push branch + print PR title/body. When a repair set wording aside
#      (copies of a canonical worded differently, a model annotated two ways,
#      a canonical two branches added in different words), or the verifier
#      reported a loss, the run stops first (exit 9): the register keeps one
#      wording, the others and the losses are in a hand-union report, and
#      after the hand union is committed --finish --hand-union-done pushes
#      and prints the PR text from the same worktree, once the gates pass
#      again. --finish completes any run whose repairs completed: one that
#      stopped for a hand union (exit 9), at the revert check (5), a failed
#      regeneration (5), check (6), push (7), vignette run (8) or source-tree
#      tests (10), or was
#      interrupted after its repairs; each of those prints the --finish
#      command, and every failure names a pending report. A run that
#      stopped before its repairs completed (a repair that crashed,
#      duplicates left after the dedup, a verifier that could not run)
#      cannot be completed: re-run it on a fresh --branch-name.
#
# A fold-in round (--fold-in) merges branches pushed since into the
# consolidation branch a run made, in its worktree, and runs steps 1 and 3-10
# again with the branch's tip as the base: the repairs rebuild NEWS.md and the
# registers from the consolidation's own copies plus what the new branches
# added, and the gates check the new branches' contributions and every line
# of the consolidation the round's merges lost.
#
# Usage:
#   merge_branches.sh [OPTIONS]
#
# Options:
#   --repo <path>           Target git repo (default: $PWD).
#   --base <ref>            Base branch to merge into (default: origin/main).
#   --pattern <glob>        Refspec pattern for source branches
#                           (default: origin/claude/*).
#   --extra-ref <refname>   Additional fully-qualified ref to include
#                           (repeatable). Use for hand-picked feature
#                           branches that don't match --pattern, e.g.
#                           --extra-ref origin/add-Fiedler-Kelly_2019_fremanezumab.
#                           Flows through to every repair and verify step.
#   --exclude-ref <refname> Fully-qualified ref to leave out even though the
#                           pattern matches it (repeatable), e.g. a branch that
#                           has its own PR:
#                           --exclude-ref origin/claude/oasweep_PMC6813168.
#   --include-wip-ref <refname>
#                           Fully-qualified ref to merge although its tip
#                           commit's subject marks it WIP or held (repeatable).
#                           Without it the survey leaves out every branch whose
#                           tip subject starts with WIP, or holds "held for",
#                           "on hold" or "DO NOT MERGE" as words; it prints each
#                           one it leaves out with the subject, and the PR text
#                           lists them under "Not included". Only the tip
#                           counts: a later commit on top of a WIP one makes
#                           the branch eligible again; a merge commit does not.
#   --branch-name <name>    New consolidation branch name
#                           (default: merge-all-claude-branches-<YYYY-MM-DD>).
#   --forbid-path <path>    Repo-relative path that must NOT come back if the
#                           BASE has deleted it. After merging, if the path is
#                           absent on --base but present in the merge result, a
#                           stale branch resurrected it via -X theirs; the guard
#                           re-removes it and commits. No-op while the base
#                           still has the path. Repeatable. Default:
#                           inst/modeldb.qs2. Pass "" to disable.
#   --union-file <path>     Structured markdown file requiring union merge
#                           (default: inst/references/covariate-columns.md).
#                           Pass "" to disable the union step. A base with
#                           YAML registers (data-raw/registers/) has no
#                           default union or register file.
#   --register-file <path>  Another '### CANONICAL' register that -X theirs
#                           can gut; it gets the restore, a per-## section
#                           dedup and the verifier (repeatable). Defaults:
#                           inst/references/compartment-names.md and
#                           inst/references/parameter-names.md.
#   --no-register-files     Clear the register list, defaults included; a
#                           later --register-file adds to the emptied list.
#   --accept-verifier-losses
#                           Accept the models, headers or source aliases the
#                           contribution verifier reports missing from a
#                           register. With --finish: push although the
#                           verifier, run again on the branch, still reports
#                           losses; a branch it finds whole needs no flag. On
#                           a run: print a WARNING for each instead of
#                           recording it and stopping before the push.
#   --accept-line-losses    Accept the lines a merged branch added that the line
#                           check reports missing from a register or NEWS.md,
#                           as --accept-verifier-losses does for the verifier's.
#   --accept-reverts        Accept the base register content the revert check
#                           reports the merge lost. For a deliberate rewording
#                           made on the consolidation, or by a branch cut from a
#                           base whose wording differs, which the check cannot
#                           tell from an -X theirs clobber: it excuses a removal
#                           only when a merge-set member's own fork-to-merged
#                           diff removed that same atom. The content goes into
#                           the hand-union report, so the PR still carries it.
#   --skip-r-regen          Skip step 7 (the rename, the pre-check,
#                           buildModelDb and document). Use when merging into a repo that
#                           doesn't have these.
#   --skip-source-tree      Skip step 8a (the source-tree tests). Use for fast
#                           iteration; CI runs them, and fails on any
#                           failure, error or skip.
#   --skip-check            Skip step 8 (devtools::check). Use for fast
#                           iteration; the operator runs check separately.
#   --skip-vignettes        Skip step 9 (parallel vignette validation).
#                           Use only when iterating; not recommended for
#                           the final pre-push run because pkgdown CI's
#                           sequential vignette build will surface the
#                           failures one at a time.
#   --vignette-jobs <N>     Parallel workers for vignette validation
#                           (default: max(1, ncpus - 2)).
#   --vignette-timeout <S>  Per-vignette wall-clock ceiling in seconds
#                           (default: 900). Increase if you have a model
#                           that legitimately needs >15 minutes.
#   --vignette-libs <path>  A library the vignette validation puts first on
#                           the library path, passed to
#                           verify_vignettes_parallel.R as --libs: one
#                           holding the rxode2 build CI renders with, say.
#                           Several are separated with ':'; a relative path
#                           is read from the current directory. Recorded with
#                           the run's inputs, so --finish and --fold-in use
#                           it; a different value given to either exits 2.
#   --vignette-host <host>  Render step 9 on that ssh host instead of here,
#                           with remote_vignette_gate.sh: the worktree is
#                           shipped as it is on disk, rendered in the host's
#                           gate image against the rxode2 build CI installs
#                           now (pinned and asserted), and the results come
#                           back to the same files a local run writes. The
#                           consolidation default is banksy (see the
#                           skill's step 8b). --vignette-jobs, when given,
#                           is the host's job count. Recorded with the run's
#                           inputs as --vignette-libs is; the two exclude
#                           each other (exit 2).
#   --skip-push             Don't push the branch (steps 1-9 only).
#   --finish                Complete a run that stopped (a hand union, exit 9,
#                           or a failed gate) once the fix is committed: run the
#                           gates again on the worktree's branch, run every R
#                           step the run did not complete, push, and print the
#                           PR text. Takes the run's --repo and
#                           --branch-name (every stop --finish can complete
#                           prints them, with any vignette settings) and reads
#                           the run's other inputs -- --base, --pattern,
#                           --extra-ref, --union-file, the register files and
#                           --vignette-libs -- from the worktree, refusing a
#                           conflicting one
#                           given here (exit 2). Its gates read every ref the
#                           run merged at the commit it merged, so a ref
#                           rewritten or pruned since changes nothing; a
#                           recorded commit missing from the objects stops it
#                           (exit 3). It refuses
#                           a worktree whose run stopped before its repairs
#                           completed (exit 3), and one with uncommitted
#                           changes or untracked files, listing them. It
#                           prints a pending hand-union report and stops
#                           (exit 9) unless --hand-union-done is given;
#                           runs the duplicate check, the revert check, the
#                           contribution verifier and the line check, stopping
#                           (exit 9) while either reports a loss unless
#                           --accept-verifier-losses or --accept-line-losses
#                           accepts it; then runs, each unless
#                           skipped, the regeneration, the source-tree tests
#                           and check if they never
#                           completed or HEAD has moved since they did, and
#                           the vignettes if they never completed or a commit
#                           since touched a file other than the run's
#                           registers. A step the run skipped stays skipped
#                           without the flag being given again; a --skip-*
#                           given to --finish skips that step if it is due.
#   --hand-union-done       With --finish: the hand-union report has been
#                           worked through -- its wording unioned into the
#                           register and committed, any contribution it lists
#                           as missing reconciled -- so --finish goes on to
#                           its gates rather than stopping at the report. With
#                           --fold-in: the same, for the report of the round
#                           before, when no --finish confirmed it.
#   --fold-in               Merge the branches pushed since into the existing
#                           consolidation worktree of --branch-name, as a new
#                           round whose base is the branch's tip: survey the
#                           --pattern branches with commits the branch lacks,
#                           merge them, run every repair and gate again
#                           against that tip, the R steps and the push. Reads
#                           --pattern, --union-file, the register files,
#                           --vignette-libs and --extra-ref from the round
#                           before (the given
#                           --extra-ref values are added; a conflicting other
#                           input exits 2); --base, when given, must be the
#                           base the PR text counts from. --exclude-ref
#                           and --include-wip-ref apply to this round only;
#                           the survey leaves out WIP and held tips as a
#                           first round's does. A round with nothing new to
#                           fold in -- no unmerged branch, none left after
#                           --exclude-ref, or only WIP and held ones, which
#                           the survey lists -- exits 0 without merging.
#                           Needs a clean worktree
#                           whose round completed its repairs and passed its
#                           revert check on the registers as they stand
#                           (exit 3), and
#                           stops (exit 9) while the round before left a
#                           hand-union report no --finish --hand-union-done
#                           confirmed, unless --hand-union-done is given. A
#                           round that stops is completed with --finish, as a
#                           run is.
#   --dry-run               Print the survey, the WIP and held branches it
#                           leaves out included, and exit before creating the
#                           worktree.
#   --yes                   Don't prompt; assume yes to "create worktree".
#                           Required when stdin is not a terminal, as in an
#                           agent's shell: without it the script stops at the
#                           prompt with exit 3 instead of merging.
#   -h, --help              Show this help.
#
# Exit codes:
#   0  success; also a completed --dry-run, no unmerged branches, or the
#      operator answering no at the prompt; on --fold-in, also nothing new to
#      fold in: no branch left after --exclude-ref, or every unmerged branch
#      WIP or held (the survey lists them)
#   1  an unexpected command failure
#   2  bad arguments: an unknown flag, a flag missing its value, a
#      non-numeric --vignette-jobs / --vignette-timeout, a --vignette-libs
#      path that is not a directory, --finish with
#      --fold-in, or, for --finish or --fold-in, an input that conflicts with
#      the one the run recorded
#   3  pre-flight failure: --repo is not a git working tree, python3 missing,
#      Rscript missing while an R step is enabled (the source-tree tests count
#      when --base has their script), git fetch failed, --base or
#      an --extra-ref does not resolve, no branch matched or, on a first
#      round, the tip of every unmerged branch is WIP or held, a survey diff
#      failed (no merge base, or a shallow clone), no --yes without a
#      terminal, or the worktree already exists; for --finish or --fold-in, no
#      worktree, a worktree on another branch, one with uncommitted changes or
#      untracked files, or a run that stopped before its repairs completed;
#      for --finish, no recorded inputs, a merged commit missing from the
#      objects, or no Rscript while an R step is still pending; for
#      --fold-in, a round before that has not passed its revert check on the
#      registers as they stand
#   4  nothing merged: two branches add one path with different content, or a
#      branch adds a path the base (on --fold-in, the consolidation) already
#      has with other content, or a branch edits a markdown register the
#      base keeps as YAML (the survey stops before merging), or every merge
#      failed
#   5  a repair or verification step failed: a union-merge, dedup or restore
#      script crashed, duplicate canonical headers survived dedup (or a
#      register on --base is missing from the worktree at --finish), the
#      verifier or the line check could not run, the revert check found base
#      content the merge reverted (or could not run), the pre-check found a
#      duplicate canonical or a convention error (or could not run), or the R
#      registry regeneration failed
#   6  devtools::check failed
#   7  push failed
#   8  parallel vignette validation failed, or the validator could not run
#   9  a hand union is needed: a repair set wording aside, or the verifier or
#      the line check reported a contribution missing, and every step but the
#      push ran; the message names the worktree, the report of what the
#      register lacks, and the --finish command to run once the hand union is
#      committed. --finish also exits 9 while that report holds anything and
#      --hand-union-done is not given, or while the verifier or the line check
#      it runs still reports a loss and --accept-verifier-losses or
#      --accept-line-losses is not given. --fold-in exits 9 before merging
#      while the round before left a report no --hand-union-done confirmed.
#  10  the source-tree tests failed; the message names the full log, in the
#      worktree's git directory, and the --finish command that runs them again
set -Eeuo pipefail
# errtrace (-E): functions and subshells inherit the ERR trap, so a command
# that fails inside a function is reported and exits 1 like one at the top
# level. In a subshell (a command substitution, a pipeline stage) the trap
# exits with the failing status and leaves the message to the shell that
# started it, so a failure is reported once, with that status. A command
# substitution therefore stops at its first failing command, not only its last.
trap 'err_rc=$?; (( BASH_SUBSHELL == 0 )) || exit "$err_rc"; echo "ERROR: unexpected failure (exit $err_rc) at line $LINENO" >&2; exit 1' ERR
trap 'on_exit $?' EXIT
# An interrupt or a kill exits with its own status, so the EXIT trap names a
# pending report then too, rather than seeing the status of the last command.
trap 'interrupted 130' INT
trap 'interrupted 143' TERM
HAND_UNION_REPORT=""
# The hand-union report as the repairs left it, before any gate added to it:
# what the line check leaves to the hand union (verify_lines).
REPAIRS_REPORT=""
# Which of steps 7-9 the run skipped, and the commit each completed at
# (stage_get); kept in the worktree's git directory for --finish.
STAGES_FILE=""
# Steps 7-9 in the order they run.
R_STAGES=(regen sourcetree check vignettes)
# The gates' inputs and the refs the run merged (record_inputs), for --finish.
INPUTS_FILE=""
MERGED_REFS=()
# With --finish, the gates read the merge set the run recorded (--merged-record).
RECORD_ARGS=()
BASE_GIVEN=0
PATTERN_GIVEN=0
UNION_FILE_GIVEN=0
REGISTERS_GIVEN=0
VERIFY_LOSS_FILES=()
LINE_LOSSES=0
HAND_UNION_DONE=0
# --fold-in: the consolidation's tip the round started from (the round's
# base), and the base the PR text counts the whole branch from.
FOLD_BASE=""
PR_BASE=""
# --fold-in, while its merges run: an exit puts the branch back at FOLD_BASE.
FOLD_MERGING=0
# A round's records in its worktree's git directory.
ROUND_RECORDS=(hand-union-report.md hand-union-report.repairs.md merge-inputs merge-stages)
# --fold-in, while its merges run: a file in the worktree's git directory
# holding FOLD_BASE, so a round killed then (no EXIT trap runs) is undone by
# the next --fold-in, and refused by --finish.
FOLD_MARKER_NAME=fold-in-merging
FOLD_MARKER=""

# Resolved once: the union-merger, the dedup, the dropped-section restore and
# the NEWS union all need it, and they no longer all live inside the same
# conditional block (see NOTE ON ORDER below).
PYTHON3="$(command -v python3 || true)"

REPO="${PWD}"
BASE="origin/main"
PATTERN="origin/claude/*"
BRANCH_NAME=""
DEFAULT_UNION_FILE="inst/references/covariate-columns.md"
UNION_FILE="$DEFAULT_UNION_FILE"
# Register files that are NOT the Example-models union file but are still
# structured '### CANONICAL' registers that -X theirs can silently gut.  The
# 2026-08-31 consolidation had 23 branches touching compartment-names.md and 11
# touching parameter-names.md while every repair ran only against UNION_FILE;
# 11 canonical blocks were lost.  These get restore + dedup + placement checks.
DEFAULT_REGISTER_FILES=("inst/references/compartment-names.md" "inst/references/parameter-names.md")
REGISTER_FILES=("${DEFAULT_REGISTER_FILES[@]}")
FORBID_PATHS=("inst/modeldb.qs2")
# nlmixr2lib's registers as one YAML file per entry. A base that has the
# directory generates (or has frozen) the markdown registers above, so its
# registers are unioned entry by entry (union_register_yaml.py) and the
# markdown repairs and gates have nothing to do (use_yaml_registers).
YAML_ROOT="data-raw/registers"
YAML_REGISTERS=0
# Compiles the YAML registers into package data, run from the worktree.
BUILD_REGISTERS="data-raw/build-registers.R"
# nlmixr2lib's script that brings files written before the covariate-effect
# prefix changed from e_ to cov_ up to date, run from the worktree.
RENAME_SCRIPT="data-raw/rename-covariate-effect-prefix.R"
SKIP_R_REGEN=0
SKIP_SOURCE_TREE=0
# Relative to the worktree, as nlmixr2lib's CI runs it.
SOURCE_TREE_SCRIPT=".github/scripts/run-source-tree-tests.R"
SKIP_CHECK=0
SKIP_VIGNETTES=0
VIGNETTE_JOBS=""
DEFAULT_VIGNETTE_TIMEOUT=900
VIGNETTE_TIMEOUT=$DEFAULT_VIGNETTE_TIMEOUT
VIGNETTE_JOBS_GIVEN=0
# --vignette-libs, as absolute paths joined with ':'.
VIGNETTE_LIBS=""
VIGNETTE_LIBS_GIVEN=0
# --vignette-host: the ssh host step 9 renders on; empty renders here.
VIGNETTE_HOST=""
VIGNETTE_HOST_GIVEN=0
SKIP_PUSH=0
ACCEPT_VERIFIER_LOSSES=0
ACCEPT_LINE_LOSSES=0
ACCEPT_REVERTS=0
FINISH=0
FOLD_IN=0
DRY_RUN=0
ASSUME_YES=0
EXTRA_REFS=()
EXCLUDE_REFS=()
INCLUDE_WIP_REFS=()
# A tip subject that marks a branch parked: WIP (or wip) at the start, or
# "held for", "on hold" or "DO NOT MERGE" as words anywhere. POSIX ERE has no
# \b, so each word boundary is spelled out.
WIP_RE='^(WIP|wip)([^[:alnum:]_]|$)|(^|[^[:alnum:]_])(held for|on hold|DO NOT MERGE)([^[:alnum:]_]|$)'
# The branches the survey left out for a WIP or held tip, and every surveyed
# branch's tip subject; --finish reads them back from the recorded inputs.
WIP_EXCLUDED=()
declare -A SUBJECT=()

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

usage() {
  # The whole header comment, however long it grows.
  awk 'NR == 1 { next } /^#/ { sub(/^# ?/, ""); print; next } { exit }' "$0"
}

die() {  # <exit code> <message>
  local code=$1
  shift
  echo "ERROR: $*" >&2
  exit "$code"
}

need_value() {
  [[ $# -ge 2 ]] || die 2 "$1 needs a value"
}

on_exit() {  # <status>: EXIT trap
  local rc=$1
  if (( FOLD_MERGING && rc != 0 )); then
    undo_fold_in_merges
    return 0
  fi
  remind_hand_union "$rc"
}

origin_tip() {  # <worktree>: the branch's tip on origin, fetched; nothing when origin has no such branch
  local wt=$1 listed=0
  if ! git -C "$wt" fetch -q origin "+refs/heads/$BRANCH_NAME:refs/remotes/origin/$BRANCH_NAME" 2>/dev/null; then
    git -C "$wt" ls-remote --exit-code --heads origin "refs/heads/$BRANCH_NAME" >/dev/null 2>&1 || listed=$?
    # 2: origin answered, and has no such branch.
    if (( listed == 2 )); then return 0; fi
    echo "    (fold-in) WARNING: cannot fetch $BRANCH_NAME from origin; comparing with origin/$BRANCH_NAME as last fetched, if it was." >&2
  fi
  git -C "$wt" rev-parse --verify --quiet "refs/remotes/origin/$BRANCH_NAME^{commit}" || :
}

reset_to_round_start() {  # <worktree> <round's base> <how it stopped>: the branch back at the tip a fold-in round started from
  local wt=$1 from=$2 how=$3 remote dropped
  git -C "$wt" merge-base --is-ancestor "$from" HEAD 2>/dev/null \
    || die 3 "--fold-in: the fold-in round from ${from:0:12} $how, and $BRANCH_NAME no longer contains ${from:0:12}; put it back by hand."
  # Put back behind origin, the branch could not be pushed again.
  remote="$(origin_tip "$wt")"
  if [[ -n "$remote" ]] && ! git -C "$wt" merge-base --is-ancestor "$remote" "$from" 2>/dev/null; then
    die 3 "--fold-in: the fold-in round from ${from:0:12} $how, but origin/$BRANCH_NAME, at ${remote:0:12}, has commits ${from:0:12} lacks: the stopped round was pushed, or other work was. Putting $BRANCH_NAME back at ${from:0:12} would leave it behind origin, so nothing was changed. Consolidate afresh on a new --branch-name, or reconcile $BRANCH_NAME with origin by hand."
  fi
  dropped="$(git -C "$wt" log --oneline --first-parent "$from..HEAD")"
  git -C "$wt" reset -q --keep "$from" \
    || die 3 "--fold-in: cannot put $BRANCH_NAME back at ${from:0:12} (git reset --keep refused)."
  echo "    (fold-in) the round from ${from:0:12} $how; $BRANCH_NAME"
  echo "    is back at ${from:0:12}, with the records of the round before it."
  if [[ -n "$dropped" ]]; then
    echo "    Its commits, still in the reflog:"
    printf '%s\n' "$dropped" | sed 's/^/      /'
  fi
}

restore_round_before() {  # <worktree> <round's base> <moved|all>: the round before's records back from their .before-<base> copies
  # "moved": only those a stop part-way through the moves had moved; "all":
  # the moves completed, so a record with no copy is the round's own.
  local wt=$1 from=$2 which=$3 name kept
  for name in "${ROUND_RECORDS[@]}"; do
    kept="$(git -C "$wt" rev-parse --path-format=absolute --git-path "$name")"
    if [[ -e "$(before_round "$kept" "$from")" ]]; then
      mv -f "$(before_round "$kept" "$from")" "$kept"
    elif [[ "$which" == all ]]; then
      rm -f "$kept"
    fi
  done
}

undo_unrepaired_fold_in() {  # <worktree>: a fold-in round that stopped before its repairs completed, undone
  local wt=$1 from
  from="$(stage_get fold-in-from)"
  reset_to_round_start "$wt" "$from" "stopped before its repairs completed"
  restore_round_before "$wt" "$from" all
}

undo_killed_fold_in() {  # <worktree> <marker>: a fold-in round killed while it merged, undone
  local wt=$1 marker=$2 from
  from="$(<"$marker")"
  reset_to_round_start "$wt" "$from" "was killed while it merged"
  restore_round_before "$wt" "$from" moved
  rm -f "$marker"
}

undo_fold_in_merges() {  # a fold-in round that stops while merging: the branch back at its tip
  git merge --abort >/dev/null 2>&1 || :
  if [[ "$(git rev-parse HEAD 2>/dev/null)" == "$FOLD_BASE" ]] \
    || git reset -q --keep "$FOLD_BASE" >/dev/null 2>&1; then
    restore_round_before "$WT_ABS" "$FOLD_BASE" moved
    rm -f "$FOLD_MARKER"
    echo "  The fold-in stopped while merging: $BRANCH_NAME is back at ${FOLD_BASE:0:12}, with the round before's records; run --fold-in again." >&2
  else
    # The marker stays, so --fold-in finishes the undo.
    echo "  The fold-in stopped while merging, and $BRANCH_NAME could not be put back at ${FOLD_BASE:0:12} (git reset --keep refused): discard what $WT_ABS has uncommitted, then run --fold-in again, which puts it back." >&2
  fi
}

before_round() {  # <record path> [round's base]: where a fold-in keeps the round before's copy
  local path=$1 tag=${2:-$FOLD_BASE}
  tag=${tag:0:12}
  if [[ "$path" == *.md ]]; then echo "${path%.md}.before-$tag.md"; else echo "$path.before-$tag"; fi
}

interrupted() {  # <status>: INT/TERM; says how to complete the run when --finish can
  if (( FOLD_MERGING )); then exit "$1"; fi
  if [[ -n "$STAGES_FILE" && -f "$STAGES_FILE" ]] && [[ "$(stage_get repairs)" != pending ]]; then
    {
      echo
      echo "Interrupted. The repairs had completed: commit or discard any partial output"
      echo "in $WT_ABS, then run"
      echo "     $(finish_command)$(given_flags)"
    } >&2
  fi
  exit "$1"
}

remind_hand_union() {  # EXIT trap: a failure after a repair set wording aside says so
  local rc=$1
  # This run's round only: not one the fold-in found stopped and could not undo.
  if (( FOLD_IN && rc != 0 && rc != 9 )) && [[ -n "$FOLD_BASE" && -n "$STAGES_FILE" && -f "$STAGES_FILE" ]] \
    && [[ "$(stage_get repairs)" == pending && "$(stage_get fold-in-from)" == "$FOLD_BASE" ]]; then
    {
      echo
      echo "NOTE: this fold-in round stopped before its repairs completed. Discard any partial"
      echo "  output in $WT_ABS, then run --fold-in again: it puts $BRANCH_NAME back at"
      echo "  ${FOLD_BASE:0:12}, with the round before's records, and folds in again."
    } >&2
    return 0
  fi
  # --hand-union-done: the operator has already unioned the report's wording.
  if (( rc == 0 || rc == 9 || HAND_UNION_DONE )) \
    || [[ -z "$HAND_UNION_REPORT" || ! -s "$HAND_UNION_REPORT" ]]; then
    return 0
  fi
  if [[ -n "$STAGES_FILE" && -f "$STAGES_FILE" ]] && [[ "$(stage_get repairs)" != pending ]]; then
    {
      echo
      echo "NOTE: a hand union is still pending. The wording the register lacks is in"
      echo "    $HAND_UNION_REPORT"
      echo "  Union it into the register and commit before the push; the report goes"
      echo "  with the worktree (git worktree remove), so copy it elsewhere to keep it."
    } >&2
  else
    {
      echo
      echo "NOTE: this run's repairs did not complete, so --finish cannot complete it;"
      echo "  re-run on a fresh --branch-name, copying its hand-union report first if you"
      echo "  want it:"
      echo "    $HAND_UNION_REPORT"
    } >&2
  fi
}

run_dedup() {  # <register> [flags]: fix duplicates, their differing wording to the report
  local file=$1 base_copy
  shift
  # The register as the base has it: of a canonical's copies, the dedup keeps
  # the one the base has, so the merge reverts none of the base's wording.
  base_copy="$(git rev-parse --path-format=absolute --git-path dedup-base-copy.md)"
  git show "$BASE:$file" > "$base_copy" 2>/dev/null || : > "$base_copy"
  "$PYTHON3" "$SCRIPT_DIR/dedup_canonical_headers.py" "$@" --report "$HAND_UNION_REPORT" \
    --prefer "$base_copy" "$file" \
    || die 5 "dedup_canonical_headers.py crashed on $file (exit $?); see its output above."
}

check_dedup() {  # <register> [flags]: dedup --check; exit 1 is the verdict, any other a crash
  local file=$1 rc=0
  shift
  "$PYTHON3" "$SCRIPT_DIR/dedup_canonical_headers.py" "$@" --check "$file" || rc=$?
  if (( rc == 1 )); then
    die 5 "duplicate canonical headers remain in $file."
  elif (( rc != 0 )); then
    die 5 "dedup_canonical_headers.py could not run on $file (exit $rc)."
  fi
}

check_no_duplicates() {  # gate: no duplicate canonical remains in any register
  local reg scope
  for reg in "$UNION_FILE" "${REGISTER_FILES[@]:-}"; do
    [[ -n "$reg" ]] || continue
    scope=()
    if [[ "$reg" == "$UNION_FILE" ]]; then scope=(--global); fi
    if [[ -f "$reg" ]]; then
      check_dedup "$reg" ${scope[@]+"${scope[@]}"}
    elif git cat-file -e "$BASE:$reg" 2>/dev/null; then
      die 5 "$reg is on $BASE but missing from the worktree; restore it before the push."
    else
      echo "    (duplicates) $reg is not in this repository; nothing to check."
    fi
  done
}

finish_command() {  # the --finish that completes this run: the worktree's identity; --finish reads the rest
  local cmd
  cmd="bash $(printf '%q' "$SCRIPT_DIR/merge_branches.sh") --repo $(printf '%q' "$REPO")"
  cmd+=" --branch-name $(printf '%q' "$BRANCH_NAME")"
  if (( VIGNETTE_JOBS_GIVEN )); then cmd+=" --vignette-jobs $VIGNETTE_JOBS"; fi
  if (( VIGNETTE_TIMEOUT != DEFAULT_VIGNETTE_TIMEOUT )); then
    cmd+=" --vignette-timeout $VIGNETTE_TIMEOUT"
  fi
  echo "$cmd --finish"
}

normalise_registers() {  # the union and register paths as git's trees name them (merge_set.normalise_path)
  local normalised line
  normalised="$("$PYTHON3" - "$SCRIPT_DIR" "$UNION_FILE" "${REGISTER_FILES[@]:-}" <<'PY'
import sys

sys.path.insert(0, sys.argv[1])
import merge_set

for path in sys.argv[2:]:
    try:
        print(merge_set.normalise_path(path) if path else "")
    except merge_set.GitError as err:
        sys.exit(f"ERROR: --union-file/--register-file: {err}")
PY
)" || exit 2
  UNION_FILE=""
  REGISTER_FILES=()
  local first=1
  while IFS= read -r line; do
    if (( first )); then UNION_FILE=$line; first=0; elif [[ -n "$line" ]]; then REGISTER_FILES+=("$line"); fi
  done <<< "$normalised"
}

use_yaml_registers() {  # a base with YAML registers: no markdown register is unioned unless one was named
  git cat-file -e "$BASE:$YAML_ROOT" 2>/dev/null || return 0
  YAML_REGISTERS=1
  if (( ! UNION_FILE_GIVEN )); then UNION_FILE=""; fi
  if (( ! REGISTERS_GIVEN )); then REGISTER_FILES=(); fi
}

is_yaml_entry() {  # <path>: a file of the YAML registers, which the union rebuilds
  # _schema.yaml and _policies.yaml hold no entry, and the union leaves them.
  (( YAML_REGISTERS )) && [[ "$1" == "$YAML_ROOT"/*.yaml && "${1##*/}" != _* ]]
}

union_yaml_registers() {  # every YAML entry a merged branch touched, rebuilt from all branches' changes
  (( YAML_REGISTERS )) || return 0
  echo
  echo "==> Union-merging the YAML registers in $YAML_ROOT"
  "$PYTHON3" "$SCRIPT_DIR/union_register_yaml.py" --repo "$REPO" --branch "$BRANCH_NAME" \
    --base "$BASE" --pattern "$PATTERN" "${EXTRA_REF_ARGS[@]}" --merged-record "$INPUTS_FILE" \
    --root "$YAML_ROOT" --report "$HAND_UNION_REPORT" \
    || die 5 "union_register_yaml.py failed on $YAML_ROOT"
  if [[ -n "$(git status --porcelain -- "$YAML_ROOT")" ]]; then
    git add -A -- "$YAML_ROOT"
    git commit -m "Reconstruct $YAML_ROOT: union of all branches' contributions

Two branches that touch one register entry leave only the later merge's
side under -X theirs. Each entry a merged branch changed is rebuilt from
the base's entry and every branch's own change to it." >/dev/null
    echo "    committed the YAML register union"
  fi
}

check_yaml_registers() {  # gate: every entry parses, no name twice, no merged branch's model lost
  local rc=0 out
  (( YAML_REGISTERS )) || return 0
  echo
  echo "==> Checking the YAML registers in $YAML_ROOT"
  out="$(git rev-parse --path-format=absolute --git-path yaml-check-output.txt)"
  "$PYTHON3" "$SCRIPT_DIR/union_register_yaml.py" --check --repo "$REPO" \
    --branch "$BRANCH_NAME" --base "$BASE" --pattern "$PATTERN" "${EXTRA_REF_ARGS[@]}" \
    --merged-record "$INPUTS_FILE" --root "$YAML_ROOT" | tee "$out" || rc=$?
  if (( rc == 1 && ACCEPT_VERIFIER_LOSSES )); then
    echo "WARNING: --accept-verifier-losses: the run goes on with the register problems above."
  elif (( rc == 1 )); then
    VERIFY_LOSS_FILES+=("$YAML_ROOT")
    if [[ "$1" == run ]]; then record_verifier_losses "$YAML_ROOT" "$out"; fi
  elif (( rc != 0 )); then
    die 5 "union_register_yaml.py --check could not run on $YAML_ROOT (exit $rc)."
  fi
}

record_inputs() {  # the gates' inputs and every ref merged, at the commit merged
  local item
  {
    printf 'base\t%s\n' "$BASE"
    printf 'pr-base\t%s\n' "$PR_BASE"
    printf 'pattern\t%s\n' "$PATTERN"
    if [[ -n "$VIGNETTE_LIBS" ]]; then printf 'vignette-libs\t%s\n' "$VIGNETTE_LIBS"; fi
    if [[ -n "$VIGNETTE_HOST" ]]; then printf 'vignette-host\t%s\n' "$VIGNETTE_HOST"; fi
    printf 'union-file\t%s\n' "$UNION_FILE"
    for item in "${EXTRA_REFS[@]:-}"; do
      if [[ -n "$item" ]]; then printf 'extra-ref\t%s\n' "$item"; fi
    done
    for item in "${REGISTER_FILES[@]:-}"; do
      if [[ -n "$item" ]]; then printf 'register-file\t%s\n' "$item"; fi
    done
    for item in "${MERGED_REFS[@]}"; do
      printf 'merged\t%s\t%s\n' "$item" "$(git rev-parse "$item^{commit}")"
    done
    for item in "${WIP_EXCLUDED[@]:-}"; do
      if [[ -n "$item" ]]; then printf 'wip-excluded\t%s\t%s\n' "$item" "${SUBJECT[$item]}"; fi
    done
  } > "$INPUTS_FILE"
}

same_list() {  # <a> <b>: two newline-separated lists hold the same items
  [[ "$(printf '%s\n' "$1" | sort)" == "$(printf '%s\n' "$2" | sort)" ]]
}

read_inputs() {  # <--finish|--fold-in>: the recorded inputs; a conflicting one given here is refused
  local mode=$1 key value sha base="" pr_base="" pattern="" union="" extras=() registers=() given
  local vlibs="" vhost=""
  if [[ ! -s "$INPUTS_FILE" ]]; then
    die 3 "$mode: $WT_ABS has no recorded inputs: its run stopped before its merges completed. Re-run on a fresh --branch-name."
  fi
  while IFS=$'\t' read -r key value sha; do
    case "$key" in
      base) base=$value ;;
      pr-base) pr_base=$value ;;
      pattern) pattern=$value ;;
      vignette-libs) vlibs=$value ;;
      vignette-host) vhost=$value ;;
      union-file) union=$value ;;
      extra-ref) extras+=("$value") ;;
      register-file) registers+=("$value") ;;
      merged)
        if [[ "$mode" == --finish ]] && ! git cat-file -e "$sha^{commit}" 2>/dev/null; then
          die 3 "--finish: the run merged $value at $sha, which is not in this repository's objects; fetch it, then run --finish again."
        fi ;;
      # The PR text --finish prints lists them; a fold-in surveys afresh.
      wip-excluded)
        if [[ "$mode" == --finish ]]; then
          WIP_EXCLUDED+=("$value")
          SUBJECT["$value"]=$sha
        fi ;;
    esac
  done < "$INPUTS_FILE"
  # A run recorded before the PR base was recorded counted from its base.
  pr_base=${pr_base:-$base}
  if [[ "$mode" == --finish ]] && (( BASE_GIVEN )) && [[ "$BASE" != "$base" ]]; then
    die 2 "--finish uses the run's --base '$base'; --base '$BASE' conflicts with it."
  fi
  if [[ "$mode" == --fold-in ]] && (( BASE_GIVEN )) && [[ "$BASE" != "$pr_base" ]]; then
    die 2 "--fold-in counts the branch from the run's --base '$pr_base'; --base '$BASE' conflicts with it."
  fi
  if (( PATTERN_GIVEN )) && [[ "$PATTERN" != "$pattern" ]]; then
    die 2 "$mode uses the run's --pattern '$pattern'; --pattern '$PATTERN' conflicts with it."
  fi
  if (( UNION_FILE_GIVEN )) && [[ "$UNION_FILE" != "$union" ]]; then
    die 2 "$mode uses the run's --union-file '$union'; --union-file '$UNION_FILE' conflicts with it."
  fi
  # The host a run named can be down by the time it is finished: a library given to --finish
  # renders here instead.
  if [[ "$mode" == --finish && -n "$vhost" ]] && (( VIGNETTE_LIBS_GIVEN )); then
    vhost=""
    vlibs=$VIGNETTE_LIBS
  fi
  if (( VIGNETTE_LIBS_GIVEN )) && [[ "$VIGNETTE_LIBS" != "$vlibs" ]]; then
    die 2 "$mode uses the run's --vignette-libs ${vlibs:-(none)}; --vignette-libs $VIGNETTE_LIBS conflicts with it."
  fi
  if (( VIGNETTE_HOST_GIVEN )) && [[ "$VIGNETTE_HOST" != "$vhost" ]]; then
    die 2 "$mode uses the run's --vignette-host ${vhost:-(none)}; --vignette-host $VIGNETTE_HOST conflicts with it."
  fi
  given="$(printf '%s\n' "${EXTRA_REFS[@]:-}")"
  if [[ "$mode" == --finish && -n "$given" ]] && ! same_list "$given" "$(printf '%s\n' "${extras[@]:-}")"; then
    die 2 "--finish uses the run's --extra-ref values ($(join_paths "${extras[@]:-}")); those given conflict with them."
  fi
  if (( REGISTERS_GIVEN )) \
    && ! same_list "$(printf '%s\n' "${REGISTER_FILES[@]:-}")" "$(printf '%s\n' "${registers[@]:-}")"; then
    die 2 "$mode uses the run's register files ($(join_paths "${registers[@]:-}")); those given conflict with them."
  fi
  PR_BASE=$pr_base
  PATTERN=$pattern
  UNION_FILE=$union
  VIGNETTE_LIBS=$vlibs
  VIGNETTE_HOST=$vhost
  REGISTER_FILES=("${registers[@]}")
  if [[ "$mode" == --fold-in ]]; then
    # The round before's extra refs that still resolve (one pruned since has
    # nothing new to fold in), then any given here. The round's base is the
    # branch's tip, set by the caller; the earlier rounds' refs are on it.
    local kept=()
    for value in "${extras[@]:-}"; do
      if [[ -n "$value" ]] && git rev-parse --verify --quiet "$value^{commit}" >/dev/null; then
        kept+=("$value")
      fi
    done
    for value in "${EXTRA_REFS[@]:-}"; do
      if [[ -n "$value" && " ${kept[*]:-} " != *" $value "* ]]; then kept+=("$value"); fi
    done
    EXTRA_REFS=()
    if (( ${#kept[@]} )); then EXTRA_REFS=("${kept[@]}"); fi
    EXTRA_REF_ARGS=()
    for value in "${EXTRA_REFS[@]:-}"; do
      if [[ -n "$value" ]]; then EXTRA_REF_ARGS+=(--extra-ref "$value"); fi
    done
    return 0
  fi
  BASE=$base
  EXTRA_REFS=("${extras[@]}")
  # The gates read each merged ref at the commit recorded for it, so a ref
  # rewritten or pruned since changes nothing; an extra ref gone since is left
  # out of the candidates the gates list.
  RECORD_ARGS=(--merged-record "$INPUTS_FILE")
  EXTRA_REF_ARGS=()
  for value in "${EXTRA_REFS[@]:-}"; do
    if [[ -n "$value" ]] && git rev-parse --verify --quiet "$value^{commit}" >/dev/null; then
      EXTRA_REF_ARGS+=(--extra-ref "$value")
    fi
  done
}

prepare_fold_in() {  # --fold-in: the consolidation's worktree, and its tip as the round's base
  local wt=$REPO/.worktrees/${BRANCH_NAME} dirty report stages inputs marker
  [[ -d "$wt" ]] \
    || die 3 "--fold-in: no worktree at $wt; a fold-in adds branches to the consolidation a run made there."
  [[ "$(git -C "$wt" rev-parse --abbrev-ref HEAD)" == "$BRANCH_NAME" ]] \
    || die 3 "--fold-in: $wt is not on branch $BRANCH_NAME."
  marker="$(git -C "$wt" rev-parse --path-format=absolute --git-path "$FOLD_MARKER_NAME")"
  # A round killed while it merged can leave its last merge half done.
  if [[ -f "$marker" ]] && git -C "$wt" rev-parse --quiet --verify MERGE_HEAD >/dev/null; then
    git -C "$wt" merge --abort \
      || die 3 "--fold-in: cannot abort the merge a fold-in round killed while merging left in $wt (git merge --abort failed)."
  fi
  dirty="$(git -C "$wt" status --porcelain)"
  if [[ -n "$dirty" ]]; then
    {
      echo "ERROR: --fold-in: $wt has uncommitted changes:"
      printf '%s\n' "$dirty" | sed 's/^/    /'
      echo "  Commit what belongs on the branch and discard the rest, then run --fold-in again."
    } >&2
    exit 3
  fi
  report="$(git -C "$wt" rev-parse --path-format=absolute --git-path hand-union-report.md)"
  stages="$(git -C "$wt" rev-parse --path-format=absolute --git-path merge-stages)"
  inputs="$(git -C "$wt" rev-parse --path-format=absolute --git-path merge-inputs)"
  WT_ABS=$wt
  STAGES_FILE=$stages
  INPUTS_FILE=$inputs
  if [[ -f "$marker" ]]; then undo_killed_fold_in "$wt" "$marker"; fi
  if [[ -f "$STAGES_FILE" && "$(stage_get repairs)" == pending ]]; then
    if [[ "$(stage_get fold-in-from)" == pending ]]; then
      die 3 "--fold-in: the run that made $wt stopped before its repairs completed, so its merges were never repaired; re-run it on a fresh --branch-name."
    fi
    undo_unrepaired_fold_in "$wt"
  fi
  read_inputs --fold-in
  require_reverts_passed
  if [[ -s "$report" && "$(stage_get hand-union)" != done ]] && (( ! HAND_UNION_DONE )); then
    {
      cat "$report"
      echo
      echo "STOP: the round before left the hand-union report above, and no"
      echo "  --finish --hand-union-done confirmed it:"
      echo "    $report"
      echo "  Work it through in $wt and commit (or finish that round first), then run"
      echo "  --fold-in again with --hand-union-done."
    } >&2
    exit 9
  fi
  FOLD_BASE="$(git -C "$wt" rev-parse HEAD)"
  BASE=$FOLD_BASE
  # The round before's records: until this round sets up its own, a stop says
  # nothing about finishing that round.
  STAGES_FILE=""
  INPUTS_FILE=""
}

given_flags() {  # the --finish flags given here, for a command printed to resume this one
  local flags=""
  if (( HAND_UNION_DONE )); then flags+=" --hand-union-done"; fi
  if (( ACCEPT_VERIFIER_LOSSES )); then flags+=" --accept-verifier-losses"; fi
  if (( ACCEPT_LINE_LOSSES )); then flags+=" --accept-line-losses"; fi
  if (( ACCEPT_REVERTS )); then flags+=" --accept-reverts"; fi
  echo "$flags"
}

loss_kinds() {  # the losses reported and not accepted, one "  - ..." line each
  if (( ${#VERIFY_LOSS_FILES[@]} )); then
    echo "  - the verifier: a model, header or source alias missing from"
    echo "    $(join_paths "${VERIFY_LOSS_FILES[@]}")"
  fi
  if (( LINE_LOSSES )); then
    echo "  - the line check: lines missing from the result"
  fi
}

accept_flags() {  # the flags that accept the losses reported and not accepted
  local flags=""
  if (( ${#VERIFY_LOSS_FILES[@]} )); then flags+=" --accept-verifier-losses"; fi
  if (( LINE_LOSSES )); then flags+=" --accept-line-losses"; fi
  echo "$flags"
}

join_paths() {  # <path>...: one line, ", " between
  local joined="" path
  for path in "$@"; do joined+="${joined:+, }$path"; done
  echo "$joined"
}

join_and() {  # <item>...: "a", "a and b", "a, b and c"
  if (( $# < 2 )); then echo "${1:-}"; return 0; fi
  echo "$(join_paths "${@:1:$#-1}") and ${!#}"
}

stage_get() {  # <stage>: "pending", "skip", or the commit it completed at
  local stage=$1 name value
  if [[ -f "$STAGES_FILE" ]]; then
    while read -r name value; do
      if [[ "$name" == "$stage" ]]; then
        echo "$value"
        return 0
      fi
    done < "$STAGES_FILE"
  fi
  echo pending
}

stage_set() {  # <stage> <value>
  local stage=$1 value=$2 name old kept=""
  if [[ -f "$STAGES_FILE" ]]; then
    while read -r name old; do
      if [[ "$name" != "$stage" ]]; then kept+="$name $old"$'\n'; fi
    done < "$STAGES_FILE"
  fi
  printf '%s%s %s\n' "$kept" "$stage" "$value" > "$STAGES_FILE"
}

record_skips() {  # the run's --skip-* flags, so --finish keeps them without being told
  stage_set regen "$( (( SKIP_R_REGEN )) && echo skip || echo pending )"
  stage_set sourcetree "$( (( SKIP_SOURCE_TREE )) && echo skip || echo pending )"
  stage_set check "$( (( SKIP_CHECK )) && echo skip || echo pending )"
  stage_set vignettes "$( (( SKIP_VIGNETTES )) && echo skip || echo pending )"
}

register_targets() {  # the union file and every register file the worktree has
  local rf
  RESTORE_TARGETS=()
  if [[ -n "$UNION_FILE" && -f "$UNION_FILE" ]]; then RESTORE_TARGETS+=("$UNION_FILE"); fi
  for rf in "${REGISTER_FILES[@]:-}"; do
    if [[ -n "$rf" && -f "$rf" ]]; then RESTORE_TARGETS+=("$rf"); fi
  done
}

record_verifier_losses() {  # <register> <verifier output>: into the hand-union report
  local file=$1 out=$2
  {
    echo "# Contributions missing from $file"
    echo
    echo "The contribution verifier reports each model, header or source alias below,"
    echo "which a merged branch added, missing from $file; no repair put it back."
    echo "Reconcile each by hand and commit; --accept-verifier-losses accepts any you"
    echo "leave."
    echo
    echo '````'
    cat "$out"
    echo '````'
    echo
  } >> "$HAND_UNION_REPORT"
}

verify_contributions() {  # <run|finish>: the contribution verifier on every register
  local mode=$1 vf verify_rc out
  out="$(git rev-parse --path-format=absolute --git-path verifier-output.txt)"
  VERIFY_LOSS_FILES=()
  if (( YAML_REGISTERS && ! ${#RESTORE_TARGETS[@]} )); then return 0; fi
  echo
  echo "==> Verifying no per-branch model contributions are missing"
  for vf in "${RESTORE_TARGETS[@]:-$UNION_FILE}"; do
    verify_rc=0
    "$SCRIPT_DIR/verify_branch_contributions.sh" --repo "$REPO" --branch "$BRANCH_NAME" \
      --base "$BASE" --pattern "$PATTERN" --file "$vf" "${EXTRA_REF_ARGS[@]}" \
      ${RECORD_ARGS[@]+"${RECORD_ARGS[@]}"} | tee "$out" || verify_rc=$?
    if (( verify_rc == 1 && ACCEPT_VERIFIER_LOSSES )); then
      echo "WARNING: verifier reported missing contributions in $vf."
      echo "         --accept-verifier-losses: the run goes on. Reconcile them by hand"
      echo "         before opening the PR (see the placement report): no repair"
      echo "         relocates a brand-new section header, or unions two branches'"
      echo "         entries for one canonical filed under different ## sections."
    elif (( verify_rc == 1 )); then
      VERIFY_LOSS_FILES+=("$vf")
      if [[ "$mode" == run ]]; then
        record_verifier_losses "$vf" "$out"
        echo "    (verifier) the contributions missing from $vf are in the hand-union report; the run stops before the push."
      fi
    elif (( verify_rc != 0 )); then
      die 5 "verify_branch_contributions.sh could not run on $vf (exit $verify_rc)."
    fi
  done
}

record_line_losses() {  # <line check output>: into the hand-union report
  {
    echo "# Lines missing from the merge result"
    echo
    echo "The line check reports each line below, which a merged branch added, missing"
    echo "from the merge result: a later merge's -X theirs hunk overwrote it, or a repair"
    echo "reworded it. Put each back, or union it into the line that replaced it, and"
    echo "commit; --accept-line-losses accepts any you leave."
    echo
    echo '````'
    cat "$1"
    echo '````'
    echo
  } >> "$HAND_UNION_REPORT"
}

record_reverts() {  # <revert check output>: into the hand-union report
  {
    echo "# Base register content the merge result lacks"
    echo
    echo "The revert check reports each block below as holding content the base has"
    echo "that the merge result does not. --accept-reverts was given, so the run went"
    echo "on. Confirm each is a deliberate rewording -- compare the base's wording with"
    echo "the result's, word by word -- and restore anything that was lost by accident."
    echo
    echo '````'
    cat "$1"
    echo '````'
    echo
  } >> "$HAND_UNION_REPORT"
}

verify_lines() {  # <run|finish>: every line a merged branch added to a register or NEWS.md is in the result
  local mode=$1 rc=0 out path files=()
  out="$(git rev-parse --path-format=absolute --git-path line-check-output.txt)"
  LINE_LOSSES=0
  for path in "${RESTORE_TARGETS[@]:-}" NEWS.md; do
    if [[ -n "$path" && -f "$path" ]]; then files+=(--file "$path"); fi
  done
  (( ${#files[@]} )) || return 0
  # Wording a repair already set aside in the report is the hand union's to
  # settle (--hand-union-done), not a second loss to accept.
  if [[ -s "$REPAIRS_REPORT" ]]; then files+=(--set-aside "$REPAIRS_REPORT"); fi
  echo
  echo "==> Checking that every line a merged branch added is in the result"
  "$PYTHON3" "$SCRIPT_DIR/verify_added_lines.py" --repo "$REPO" --branch "$BRANCH_NAME" \
    --base "$BASE" --pattern "$PATTERN" "${EXTRA_REF_ARGS[@]}" \
    ${RECORD_ARGS[@]+"${RECORD_ARGS[@]}"} "${files[@]}" | tee "$out" || rc=$?
  if (( rc == 1 && ACCEPT_LINE_LOSSES )); then
    echo "WARNING: the line check reported lines a merged branch added missing from the result."
    echo "         --accept-line-losses: the run goes on. Union them by hand before opening"
    echo "         the PR, or leave them out on purpose."
  elif (( rc == 1 )); then
    LINE_LOSSES=1
    if [[ "$mode" == run ]]; then
      record_line_losses "$out"
      echo "    (lines) the lines missing are in the hand-union report; the run stops before the push."
    fi
  elif (( rc != 0 )); then
    die 5 "verify_added_lines.py could not run (exit $rc)."
  fi
}

revert_check() {  # gate: register content the base has that the merge, or a hand edit, lost
  local rf targets=() revert_rc=0 out
  for rf in "$UNION_FILE" "${REGISTER_FILES[@]:-}"; do
    [[ -n "$rf" ]] || continue
    [[ " ${targets[*]:-} " == *" $rf "* ]] && continue
    if [[ -f "$rf" ]] || git cat-file -e "${BASE}:${rf}" 2>/dev/null; then
      targets+=(--file "$rf")
    fi
  done
  if (( ! ${#targets[@]} )); then
    stage_set reverts "$(git rev-parse HEAD)"
    return 0
  fi
  echo
  echo "==> Checking the registers for base content the merge reverted"
  out="$(git rev-parse --path-format=absolute --git-path revert-check-output.txt)"
  "$PYTHON3" "$SCRIPT_DIR/verify_no_base_reverts.py" \
    --repo "$REPO" --branch "$BRANCH_NAME" --base "$BASE" --pattern "$PATTERN" \
    "${EXTRA_REF_ARGS[@]}" ${RECORD_ARGS[@]+"${RECORD_ARGS[@]}"} "${targets[@]}" \
    | tee "$out" || revert_rc=$?
  if (( revert_rc == 1 && ACCEPT_REVERTS )); then
    record_reverts "$out"
    echo "WARNING: the revert check reported base register content missing from the result."
    echo "         --accept-reverts: the run goes on, and the content is in the hand-union"
    echo "         report. Confirm each is a deliberate rewording before opening the PR."
  elif (( revert_rc == 1 )); then
    {
      echo "ERROR: the merge reverted register content $BASE has (listed above). Nothing"
      echo "  was repaired: restore it by hand in $WT_ABS and commit, then run"
      echo "     $(finish_command)"
    } >&2
    exit 5
  elif (( revert_rc != 0 )); then
    die 5 "verify_no_base_reverts.py could not run (exit $revert_rc)."
  fi
  # A fold-in builds on the registers as they stand only once this has passed
  # on them (require_reverts_passed).
  stage_set reverts "$(git rev-parse HEAD)"
}

require_reverts_passed() {  # --fold-in: the round before passed its revert check on its registers as they stand
  local at changed path files=() registers=()
  at="$(stage_get reverts)"
  if [[ "$at" == pending ]]; then
    die 3 "--fold-in: the round before has not passed its revert check (it stopped at it, or before it). Restore what it reports and run --finish, which checks again, then run --fold-in."
  fi
  for path in "$UNION_FILE" "${REGISTER_FILES[@]:-}"; do
    if [[ -n "$path" ]]; then registers+=("$path"); fi
  done
  # No register: nothing the check guards can have changed since (and an
  # empty pathspec would compare the whole tree).
  (( ${#registers[@]} )) || return 0
  git -C "$WT_ABS" rev-parse --verify --quiet "$at^{commit}" >/dev/null \
    || die 3 "--fold-in: the commit the round before's revert check passed at, ${at:0:12}, is gone; run --finish, which checks again."
  changed="$(git -C "$WT_ABS" diff --no-renames --name-only "$at" HEAD -- "${registers[@]}")" \
    || die 3 "--fold-in: cannot tell whether a register changed since the revert check passed: git diff ${at:0:12} HEAD failed."
  if [[ -n "$changed" ]]; then
    mapfile -t files <<< "$changed"
    die 3 "--fold-in: $(join_paths "${files[@]}") changed after the round before's revert check passed at ${at:0:12}; run --finish, which checks again, then run --fold-in."
  fi
}

stop_for_hand_union() {
  if (( ${#VERIFY_LOSS_FILES[@]} || LINE_LOSSES )); then
    {
      echo
      echo "STOP: every step but the push ran, but something a merged branch added is"
      echo "  missing, and no repair put it back. Reported by"
      loss_kinds
      echo "  Each is in the hand-union report, with any wording a repair set aside:"
      echo "    $HAND_UNION_REPORT"
      echo "  (it goes with the worktree, git worktree remove, so copy it to keep it)."
      echo "  1. In the worktree $WT_ABS, reconcile each by hand, union any wording"
      echo "     set aside into the register, keeping each source's attribution, and"
      echo "     commit."
      echo "  2. Then push the branch and print the PR text. --finish runs the checks"
      echo "     again first, and stops while a loss is left unless you add"
      echo "    $(accept_flags):"
      echo "     $(finish_command) --hand-union-done"
    } >&2
    exit 9
  fi
  {
    echo
    echo "STOP: every step but the push ran, but a repair set wording aside: copies of"
    echo "  a canonical, or of a model's annotation, worded differently. The register"
    echo "  keeps one wording; each other is in"
    echo "    $HAND_UNION_REPORT"
    echo "  (it goes with the worktree, git worktree remove, so copy it to keep it)."
    echo "  1. In the worktree $WT_ABS, union that wording into the register"
    echo "     by hand, keeping each source's attribution, and commit."
    echo "  2. Then push the branch and print the PR text:"
    echo "     $(finish_command) --hand-union-done"
  } >&2
  exit 9
}

push_and_report() {  # push the branch (unless --skip-push) and print the PR text
  if (( SKIP_PUSH )); then
    echo
    echo "==> --skip-push set; skipping push."
  else
    echo
    echo "==> Pushing $BRANCH_NAME to origin"
    local pushed push_rc=0
    pushed="$(git push -u origin "$BRANCH_NAME" 2>&1)" || push_rc=$?
    printf '%s\n' "$pushed" | tail -5
    if (( push_rc )); then
      {
        # git prints these flags untranslated.
        if grep -qE '\[rejected\].*\((non-fast-forward|fetch first)\)' <<< "$pushed"; then
          echo "ERROR: origin rejected the push as not a fast-forward: origin/$BRANCH_NAME has"
          echo "  commits $BRANCH_NAME lacks, pushed since. Fetch and read them"
          echo "  (git log $BRANCH_NAME..origin/$BRANCH_NAME), merge what belongs into $BRANCH_NAME"
          echo "  in $WT_ABS, or consolidate afresh on a new --branch-name; then run"
        else
          echo "ERROR: push failed. Fix the remote or the network, then run"
        fi
        echo "     $(finish_command)$(given_flags)"
      } >&2
      exit 7
    fi
  fi

  # Print PR title + body, for the whole branch: on a fold-in round, from the
  # base the first round started from, not the round's own.
  local merged
  merged=$(git log --first-parent --format=%s "$PR_BASE..HEAD" \
    | grep -c "^Merge branch '.*' into ${BRANCH_NAME}\$" || true)
  PR_TITLE_LIMIT=70
  NEW_MODELS=$(git log --no-merges "$PR_BASE..HEAD" --format='%s' | grep -ciE "Add .* model" || true)
  ASCII_FIXES=$(git log --no-merges "$PR_BASE..HEAD" --format='%s' | grep -ciE "ASCII|em-dash|non-ASCII" || true)
  OTHER_COMMITS=$(git log --no-merges "$PR_BASE..HEAD" --format='%s' | grep -civE "Add .* model|ASCII|em-dash|non-ASCII" || true)

  # Compose a short title.
  SUFFIX_BITS=()
  [[ "$NEW_MODELS" -gt 0 ]] && SUFFIX_BITS+=("$NEW_MODELS new models")
  [[ "$ASCII_FIXES" -gt 0 ]] && SUFFIX_BITS+=("$ASCII_FIXES ASCII fixes")
  PR_TITLE="Merge $merged claude/* branches"
  if [[ ${#SUFFIX_BITS[@]} -gt 0 ]]; then
    PR_TITLE="$PR_TITLE ($(IFS=, ; echo "${SUFFIX_BITS[*]}"))"
  fi

  # Trim title to limit.
  if (( ${#PR_TITLE} > PR_TITLE_LIMIT )); then
    PR_TITLE="${PR_TITLE:0:$((PR_TITLE_LIMIT-1))}…"
  fi

  echo
  echo "================================================================"
  echo "Suggested PR title (≤${PR_TITLE_LIMIT} chars):"
  echo
  echo "$PR_TITLE"
  echo
  echo "Suggested PR body:"
  echo
  local regen_text check_line vignette_line source_tree_line="" not_included="" wip
  local check_cmd='`devtools::check(error_on = "error", args = "--no-build-vignettes")`'
  if stage_ran regen; then
    regen_text="After the merges, the registry regeneration ran:"
  else
    regen_text="The registry regeneration was $(stage_skip_note regen); run it before merging:"
  fi
  if stage_ran check; then
    check_line="- [x] $check_cmd passed before the push"
  else
    check_line="- [ ] $check_cmd ($(stage_skip_note check); run it before merging)"
  fi
  if [[ -f "$SOURCE_TREE_SCRIPT" ]]; then
    if stage_ran sourcetree; then
      source_tree_line="- [x] The source-tree tests (\`$SOURCE_TREE_SCRIPT\`) passed before the push"$'\n'
    else
      source_tree_line="- [ ] The source-tree tests (\`$SOURCE_TREE_SCRIPT\`) pass ($(stage_skip_note sourcetree); run them before merging)"$'\n'
    fi
  fi
  if stage_ran vignettes; then
    vignette_line="- [x] Every vignette under \`vignettes/articles/\` rendered before the push"
    if [[ -n "$VIGNETTE_HOST" ]]; then
      vignette_line+=", on \`$VIGNETTE_HOST\` against the rxode2 build CI installs (\`--vignette-host\`)"
    elif [[ -n "$VIGNETTE_LIBS" ]]; then
      vignette_line+=", with \`$VIGNETTE_LIBS\` first on the library path (\`--vignette-libs\`)"
    fi
  else
    local gate_cmd="verify_vignettes_parallel.R${VIGNETTE_LIBS:+ --libs $VIGNETTE_LIBS}"
    if [[ -n "$VIGNETTE_HOST" ]]; then gate_cmd="remote_vignette_gate.sh --host $VIGNETTE_HOST"; fi
    vignette_line="- [ ] Every vignette under \`vignettes/articles/\` renders ($(stage_skip_note vignettes); run $gate_cmd before merging)"
  fi
  if (( ${#WIP_EXCLUDED[@]} )); then
    not_included="### Not included"$'\n\n'
    not_included+="Left out because the tip commit marks the branch WIP or held"$'\n'
    not_included+="(\`--include-wip-ref <ref>\` merges one anyway):"$'\n\n'
    for wip in "${WIP_EXCLUDED[@]}"; do
      not_included+="- \`${wip#origin/}\`: ${SUBJECT[$wip]}"$'\n'
    done
    not_included+=$'\n'
  fi
  cat <<EOF
## Summary

Consolidates $merged unmerged \`claude/<task-id>\` branches from the
nlmixr2lib popPK ingestion runner queue into one review-ready
branch.

### Categorical breakdown

- $NEW_MODELS new-model addition(s)
- $ASCII_FIXES vignette ASCII-gate cleanup(s)
- $OTHER_COMMITS other (follow-up edits, model updates, etc.)

$not_included### Mechanical regeneration commit

$regen_text

\`\`\`sh
Rscript -e 'devtools::load_all("."); nlmixr2lib:::buildModelDb(); devtools::document()'
\`\`\`

to canonically rebuild \`data/modeldb.rda\`, \`inst/modeldb.qs2\`, the
\`_pkgdown.yml\` navbar, and \`man/modeldb.Rd\` from all model \`.R\`
files now on the branch.

### Procedural note for future merges

The merge strategy was \`-X theirs\` for binary registry files +
metadata. This strategy clobbers \`$UNION_FILE\` because multiple
branches independently rewrite the same \`**Example models:**\`
lines. The script's union-merger step reconstructs the file by
parsing each branch's diff and unioning per-model annotations.
**Do not skip the union-merge step on future runs.**

### Per-task tracking after this PR merges

Each source \`claude/<task-id>\` branch was folded in with a real
\`git merge\`, so its tip is a true ancestor of this branch. Once
this PR lands on main, every consolidated branch is reported as
merged by \`git branch --merged origin/main\` and GitHub marks each
as "Merged" automatically — no force-advance step required. The
source branches can then be deleted at the operator's discretion
(\`git push --delete origin claude/<task-id>\`).

## Test plan

$source_tree_line$check_line
$vignette_line
- [ ] \`nlmixr2lib::modellib()\` lists all newly-added models
- [ ] Spot-check one of the new models: \`nlmixr2lib::readModelDb(name = "<one>")\` returns a function
- [ ] Rendered pkgdown navbar shows the new vignettes under the right section

🤖 Generated with [Claude Code](https://claude.com/claude-code)
EOF
  echo
  echo "================================================================"
  echo
  echo "Open the PR via:"
  echo "  https://github.com/<org>/<repo>/pull/new/${BRANCH_NAME}"
  echo
  echo "Worktree left at: $WT_ABS"
  if (( FOLD_IN )); then
    echo
    echo "This round folded $SUCCESS branch(es) into $BRANCH_NAME; the PR text above"
    echo "covers the whole branch. A PR already open for it now has them."
  fi
  echo
  echo "Source branches were folded in with real merges, so after this PR"
  echo "lands on main they show as \"Merged\" automatically (git branch"
  echo "--merged origin/main lists them). No post-merge advance step needed."
}

run_precheck() {  # step 7, first: what buildModelDb would stop on, in minutes rather than an hour
  local models rc=0
  # The model files this round added or changed, read without rename
  # detection so a renamed model is checked under its new name.
  models="$(git rev-parse --path-format=absolute --git-path precheck-models.txt)"
  git -c core.quotePath=false diff --no-renames --name-only --diff-filter=AM "$BASE" HEAD \
    -- 'inst/modeldb/*.R' > "$models" \
    || die 5 "cannot list the models the merge changed: git diff $BASE HEAD failed."
  echo "==> Pre-checking the registers and the $(grep -c . "$models" || true) model(s) the merge added or changed"
  Rscript "$SCRIPT_DIR/precheck_regen.R" --worktree "$WT_ABS" --models "$models" 2>&1 || rc=$?
  if (( rc == 1 )); then
    {
      echo "ERROR: the pre-check found what buildModelDb would stop on (listed above): a"
      echo "  canonical registered twice, or a convention error in a model the merge added"
      echo "  or changed. Fix it in $WT_ABS and commit, then run"
      echo "     $(finish_command)"
      echo "  which runs the pre-check and the regeneration again."
    } >&2
    exit 5
  elif (( rc != 0 )); then
    {
      echo "ERROR: the pre-check could not run (exit $rc; its output is above). Fix it, or"
      echo "  the R library it loads, then run"
      echo "     $(finish_command)"
    } >&2
    exit 5
  fi
}

run_rename() {  # step 7, first: names a branch from before a library-wide rename still uses
  [[ -f "$RENAME_SCRIPT" ]] || return 0
  echo "==> Renaming what merged branches still call by a retired name ($RENAME_SCRIPT)"
  if ! Rscript "$RENAME_SCRIPT" 2>&1 | tail -20; then
    {
      echo "ERROR: $RENAME_SCRIPT failed (its last output is above)."
      echo "  When both spellings of a register entry exist, merge them into the new one."
      echo "  Undo any partial output in $WT_ABS, commit the fix, then run"
      echo "     $(finish_command)"
    } >&2
    exit 5
  fi
  if [[ -n "$(git status --porcelain)" ]]; then
    git add -A
    git commit -m "Rename covariate effects of merged branches to the current prefix

Written by $RENAME_SCRIPT: branches started before
the rename still use the retired names, which the convention checks refuse." >/dev/null
    echo "    committed the renames: $(git show --no-renames --format= --name-only HEAD | grep -c .) file(s)"
  fi
}

run_register_build() {  # step 7, before the pre-check: the package data compiled from the YAML registers
  (( YAML_REGISTERS )) && [[ -f "$BUILD_REGISTERS" ]] || return 0
  echo "==> Compiling the YAML registers ($BUILD_REGISTERS)"
  # The convention checks read the compiled registers, which -X theirs left
  # as one branch's copy.
  if ! Rscript -e '
    suppressPackageStartupMessages(library(devtools))
    load_all(".", quiet = TRUE)
    source("'"$BUILD_REGISTERS"'")
    buildAllRegisters()
  ' 2>&1 | tail -20; then
    {
      echo "ERROR: the YAML registers do not compile (its last output is above). Fix the"
      echo "  entry it names in $WT_ABS and commit, then run"
      echo "     $(finish_command)"
    } >&2
    exit 5
  fi
  if [[ -n "$(git status --porcelain)" ]]; then
    git add -A
    git commit -m "Regenerate the compiled registers from the merged YAML" >/dev/null
  fi
}

run_regen() {  # step 7: regenerate the registry artifacts and commit them
  local dirty
  echo
  # Every earlier step commits its own work and --finish starts from a clean
  # tree, so anything here now is no step's output, and the regeneration's
  # commit would take it along.
  dirty="$(git status --porcelain)"
  if [[ -n "$dirty" ]]; then
    {
      echo "ERROR: the worktree is not clean before the regeneration, whose commit would"
      echo "  take these along:"
      printf '%s\n' "$dirty" | sed 's/^/    /'
      echo "  Commit what belongs on the branch and discard the rest in $WT_ABS, then run"
      echo "     $(finish_command)"
    } >&2
    exit 5
  fi
  run_rename
  run_register_build
  run_precheck
  echo
  echo "==> Regenerating registry artifacts (Rscript)"
  # nlmixr2lib shares one buildModelDb cache between worktrees, and a cached
  # model keeps the convention verdict it was checked against: an extraction
  # re-checks only the models it changed, so a register edit elsewhere leaves
  # the rest unchecked. This is the run that closes that gap, as it is already
  # the run that re-renders every vignette.
  export NLMIXR2LIB_MODELDB_RECHECK_ALL=1
  if ! Rscript -e '
    suppressPackageStartupMessages(library(devtools))
    cat("--- load_all ---\n")
    load_all(".", quiet = TRUE)
    if (exists("buildModelDb", where = asNamespace("nlmixr2lib"), inherits = FALSE)) {
      cat("--- buildModelDb ---\n")
      nlmixr2lib:::buildModelDb()
    } else {
      cat("--- skipping buildModelDb (function not found in nlmixr2lib namespace) ---\n")
    }
    cat("--- document ---\n")
    document()
    cat("--- done ---\n")
  ' 2>&1 | tail -10; then
    {
      echo "ERROR: the registry regeneration failed (its last output is above)."
      echo "  Fix it in $WT_ABS and commit, then run"
      echo "     $(finish_command)"
      echo "  which runs it again, and every later stage still pending, before the push."
    } >&2
    exit 5
  fi

  # The tree was clean, so whatever is there now is what the regeneration
  # wrote: stage all of it, not a fixed artifact list, since the package
  # renames its derived artifacts (inst/modeldb.qs2 became inst/modeldb.rds).
  # status, not diff: a regeneration that only creates files changes no
  # tracked one.
  if [[ -n "$(git status --porcelain)" ]]; then
    git add -A
  fi
  if ! git diff --staged --quiet; then
    git commit -m "Regenerate modeldb + man docs + pkgdown navbar after merging $SUCCESS branches" >/dev/null
    echo "    committed regen artifacts: $(git show --no-renames --format= --name-only HEAD | tr '\n' ' ')"
  fi
  stage_set regen "$(git rev-parse HEAD)"
}

# Step 8a, the source-tree tests. They read _pkgdown.yml, the articles, the
# registers and R/ from the checkout, so R CMD check, which tests the
# installed package, skips them; nlmixr2lib's CI runs them from the checkout
# with this script, which fails on any failure, error or skip. The log goes to
# the worktree's git directory, like the vignette gate's, so it never dirties
# the tree --finish and the regeneration require clean.
run_source_tree() {  # step 8a: the tests R CMD check skips, run from the worktree
  local log rc=0 shown
  echo
  if [[ ! -f "$SOURCE_TREE_SCRIPT" ]]; then
    echo "==> Source-tree tests: $SOURCE_TREE_SCRIPT is not in this repository; skipping."
    stage_set sourcetree "$(git rev-parse HEAD)"
    return 0
  fi
  log="$(git rev-parse --path-format=absolute --git-path source-tree-tests.log)"
  echo "==> Running the source-tree tests ($SOURCE_TREE_SCRIPT)"
  NOT_CRAN=true NLMIXR2LIB_REQUIRE_SOURCE_TREE=true \
    Rscript "$SOURCE_TREE_SCRIPT" > "$log" 2>&1 || rc=$?
  # testthat's progress spinner rewrites its line with carriage returns; of
  # its running "[ FAIL n | ... ]" counts only the last is the result. The
  # headers are testthat's for a failure, an error or a skip, in the 3.3
  # ("FAILURE: 'file:line'") and earlier ("── Failure (file:line): name")
  # layouts, and the last line is the script's own count.
  shown="$(tr '\r' '\n' < "$log" | awk '
    /^\[ FAIL [0-9]+ \|/ { last = $0; next }
    /^(── )?(Failure|Error|Skip|FAILURE|ERROR|SKIP)( \(|: '\'')/ { print; next }
    /^[0-9]+ tests in [0-9]+ of [0-9]+ files: / || /^Files that reported no tests:/ { tally = tally $0 "\n" }
    END { if (last != "") print last; printf "%s", tally }
  ')"
  if [[ -n "$shown" ]]; then printf '%s\n' "$shown" | sed 's/^/    /'; fi
  if (( rc == 0 )); then
    echo "    source-tree tests passed"
    stage_set sourcetree "$(git rev-parse HEAD)"
    return 0
  fi
  {
    if [[ -z "$shown" ]]; then
      echo "ERROR: the source-tree tests exited $rc without a test result. The log's last lines:"
      tr '\r' '\n' < "$log" | tail -n 5 | sed 's/^/    /'
    else
      echo "ERROR: the source-tree tests failed (exit $rc; the failures are listed above)."
    fi
    echo "  Full log: $log"
    echo "  Fix them in $WT_ABS and commit, then run"
    echo "     $(finish_command)"
    echo "  which runs them again, and every later stage still pending, before the push."
  } >&2
  exit 10
}

run_check() {  # step 8: the devtools::check gate
  echo
  echo "==> Running devtools::check (this can take ~5-15 min)"
  if Rscript -e 'devtools::check(error_on = "error", args = "--no-build-vignettes")' 2>&1 | tail -20; then
    echo "    check passed"
    stage_set check "$(git rev-parse HEAD)"
  else
    {
      echo "ERROR: devtools::check failed. Fix the failures in $WT_ABS and commit, then run"
      echo "     $(finish_command)"
      echo "  which runs check again, and the vignettes if still pending, before the push."
    } >&2
    exit 6
  fi
}

# Step 9, the parallel vignette validation pre-push gate.
#
# Why this exists: devtools::check runs with --no-build-vignettes (the
# CarlssonPetri segfault is the on-disk reason), so vignette
# evaluation is NOT covered by step 8. pkgdown's CI runs vignettes
# sequentially and ABORTS on the first failure, so after a large
# merge it surfaces broken vignettes one at a time across many cycles
# — a 14-failure consolidation can take 14 CI iterations to drain.
# A local parallel pass (callr-isolated, continues-on-failure) finds
# them all in one shot. This is a HARD GATE: a failed vignette
# blocks push. The console also gets the validator's rxode2 lines: the
# build the workers load, the one CI installs, and a WARNING when they
# differ, since a pass on another build may not hold in CI.
#
# The gate is the validator's own exit status (0 only when every vignette
# rendered, or there were none) plus the per-file results: an Rscript that is
# missing or dies before writing a line -- a failed install, a missing package
# -- leaves no "ok":false to find, so the results alone cannot pass it.
run_vignettes() {  # step 9: every vignette renders
  echo
  echo "==> Parallel vignette validation (every Rmd under vignettes/articles/)"
  if [[ -n "$VIGNETTE_HOST" ]]; then
    echo "    host=$VIGNETTE_HOST  timeout=${VIGNETTE_TIMEOUT}s/vignette"
  else
    echo "    jobs=$VIGNETTE_JOBS  timeout=${VIGNETTE_TIMEOUT}s/vignette${VIGNETTE_LIBS:+  libs=$VIGNETTE_LIBS}"
  fi
  # In the worktree's git directory, so they never dirty the tree a later
  # regeneration commits.
  VIGNETTE_RESULTS="$(git rev-parse --path-format=absolute --git-path vignette-results.jsonl)"
  VIGNETTE_LOG="$(git rev-parse --path-format=absolute --git-path vignette-build.log)"
  rm -f "$VIGNETTE_RESULTS"  # never judge this run by an earlier run's results
  local vignette_rc=0 libs=() jobs=()
  if [[ -n "$VIGNETTE_HOST" ]]; then
    # The remote gate writes the log and the results where a local run does, and prints the
    # same summary lines; it picks the host's job count unless one was given.
    if (( VIGNETTE_JOBS_GIVEN )); then jobs=(--jobs "$VIGNETTE_JOBS"); fi
    bash "$SCRIPT_DIR/remote_vignette_gate.sh" \
         --worktree "$WT_ABS" \
         --host "$VIGNETTE_HOST" \
         --timeout "$VIGNETTE_TIMEOUT" \
         --results "$VIGNETTE_RESULTS" \
         --log "$VIGNETTE_LOG" ${jobs[@]+"${jobs[@]}"} || vignette_rc=$?
  else
    if [[ -n "$VIGNETTE_LIBS" ]]; then libs=(--libs "$VIGNETTE_LIBS"); fi
    Rscript "$SCRIPT_DIR/verify_vignettes_parallel.R" \
         --worktree "$WT_ABS" \
         --jobs "$VIGNETTE_JOBS" \
         --timeout "$VIGNETTE_TIMEOUT" \
         --results "$VIGNETTE_RESULTS" ${libs[@]+"${libs[@]}"} 2>&1 | tee "$VIGNETTE_LOG" \
         | { grep -E '^\[FAIL|^SUMMARY|^FAILURES|^--- rxode2|^WARNING: rxode2' || true; } || vignette_rc=$?
  fi
  if (( vignette_rc != 0 )) || grep -q '"ok":false' "$VIGNETTE_RESULTS" 2>/dev/null; then
    echo
    if [[ -s "$VIGNETTE_RESULTS" ]]; then
      echo "ERROR: at least one vignette failed to render (validator exit $vignette_rc). Worktree at" >&2
    else
      echo "ERROR: the vignette validator exited $vignette_rc without recording a result. Its last lines:" >&2
      if [[ -f "$VIGNETTE_LOG" ]]; then tail -n 5 "$VIGNETTE_LOG" | sed 's/^/    /' >&2; fi
      echo "Worktree at" >&2
    fi
    echo "  $WT_ABS" >&2
    echo "Full log:    $VIGNETTE_LOG" >&2
    echo "Per-file JSONL: $VIGNETTE_RESULTS" >&2
    echo >&2
    echo "Fix the failing vignettes (or the underlying model .R files, or the" >&2
    echo "validator's setup) and commit, then run" >&2
    echo "     $(finish_command)" >&2
    echo "which runs the validation again before the push." >&2
    exit 8
  fi
  echo "    all vignettes rendered cleanly"
  stage_set vignettes "$(git rev-parse HEAD)"
}

stage_ran() {  # <stage>: whether it completed and still holds at HEAD
  local state
  state="$(stage_get "$1")"
  [[ "$state" != skip && "$state" != pending ]] && ! stage_stale "$1" "$state"
}

stage_skip_note() {  # <stage>: how a stage that does not hold at HEAD was skipped
  local state
  state="$(stage_get "$1")"
  if [[ "$state" == skip ]]; then
    echo "skipped with $(stage_flag "$1") on the run"
  elif [[ "$state" == pending ]]; then
    echo "skipped with $(stage_flag "$1") on --finish"
  else
    echo "skipped with $(stage_flag "$1") on --finish; the last run, at ${state:0:12}, is out of date"
  fi
}

stage_flag() {  # <stage>: the flag that skips it
  case "$1" in
    regen) echo --skip-r-regen ;;
    sourcetree) echo --skip-source-tree ;;
    check) echo --skip-check ;;
    vignettes) echo --skip-vignettes ;;
  esac
}

stage_stale() {  # <stage> <commit it completed at>: whether the branch has moved under it since
  local stage=$1 done_at=$2 path register
  if [[ "$done_at" == "$(git rev-parse HEAD)" ]]; then return 1; fi
  if [[ "$stage" != vignettes ]]; then return 0; fi
  # The regeneration and check read the registers; the vignettes read the
  # models and the artifacts, so commits that changed only the run's
  # registers leave them standing.
  git rev-parse --verify --quiet "$done_at^{commit}" >/dev/null || return 0
  # To a file, not a process substitution, so a diff that fails stops the run
  # rather than reading as "nothing changed"; --no-renames, so a vignette
  # renamed onto a register path counts as the vignette it was.
  local changed
  changed="$(git rev-parse --path-format=absolute --git-path vignette-diff)"
  git diff -z --no-renames --name-only "$done_at" HEAD > "$changed" \
    || die 5 "cannot tell whether the vignettes are out of date: git diff $done_at HEAD failed."
  while IFS= read -r -d '' path; do
    if is_yaml_entry "$path"; then continue; fi
    for register in "$UNION_FILE" "${REGISTER_FILES[@]:-}"; do
      if [[ -n "$register" && "$path" == "$register" ]]; then continue 2; fi
    done
    return 0
  done < "$changed"
  return 1
}

stage_status() {  # <stage>: due, done, run-skip or finish-skip, for --finish now
  local stage=$1 state skipped
  state="$(stage_get "$stage")"
  case "$stage" in
    regen) skipped=$SKIP_R_REGEN ;;
    sourcetree) skipped=$SKIP_SOURCE_TREE ;;
    check) skipped=$SKIP_CHECK ;;
    vignettes) skipped=$SKIP_VIGNETTES ;;
  esac
  if [[ "$state" == skip ]]; then
    echo run-skip
  elif [[ "$state" != pending ]] && ! stage_stale "$stage" "$state"; then
    echo done
  elif (( skipped )); then
    echo finish-skip
  else
    echo due
  fi
}

finish_r_stages() {  # --finish: every R stage the run did not complete, or that is out of date
  local stage state status flags="" due=()
  for stage in "${R_STAGES[@]}"; do
    status="$(stage_status "$stage")" || exit $?
    # Without its script the source-tree stage completes without R.
    if [[ "$status" == due && ( "$stage" != sourcetree || -f "$SOURCE_TREE_SCRIPT" ) ]]; then
      due+=("$stage")
      flags+=" $(stage_flag "$stage")"
    fi
  done
  if (( ${#due[@]} )) && ! command -v Rscript >/dev/null 2>&1; then
    die 3 "Rscript is not on PATH, and these stages are still pending on $BRANCH_NAME: $(join_paths "${due[@]}"). Install R and run --finish again, or add$flags to push without them."
  fi
  # Each stage is judged at its turn: a regeneration that commits makes the
  # stages after it out of date.
  for stage in "${R_STAGES[@]}"; do
    state="$(stage_get "$stage")"
    status="$(stage_status "$stage")" || exit $?
    case "$status" in
      run-skip | finish-skip) echo "    ($stage: $(stage_skip_note "$stage"))" ;;
      done) echo "    ($stage: completed at ${state:0:12})" ;;
      due)
        case "$stage" in
          regen) run_regen ;;
          sourcetree) run_source_tree ;;
          check) run_check ;;
          vignettes) run_vignettes ;;
        esac ;;
    esac
  done
}


while [[ $# -gt 0 ]]; do
  case "$1" in
    --repo) need_value "$@"; REPO="$2"; shift 2 ;;
    --base) need_value "$@"; BASE="$2"; BASE_GIVEN=1; shift 2 ;;
    --pattern) need_value "$@"; PATTERN="$2"; PATTERN_GIVEN=1; shift 2 ;;
    --extra-ref) need_value "$@"; EXTRA_REFS+=("$2"); shift 2 ;;
    --exclude-ref) need_value "$@"; EXCLUDE_REFS+=("$2"); shift 2 ;;
    --include-wip-ref) need_value "$@"; INCLUDE_WIP_REFS+=("$2"); shift 2 ;;
    --branch-name) need_value "$@"; BRANCH_NAME="$2"; shift 2 ;;
    --union-file) need_value "$@"; UNION_FILE="$2"; UNION_FILE_GIVEN=1; shift 2 ;;
    --register-file) need_value "$@"; REGISTER_FILES+=("$2"); REGISTERS_GIVEN=1; shift 2 ;;
    --no-register-files) REGISTER_FILES=(); REGISTERS_GIVEN=1; shift ;;
    --accept-verifier-losses) ACCEPT_VERIFIER_LOSSES=1; shift ;;
    --accept-line-losses) ACCEPT_LINE_LOSSES=1; shift ;;
    --accept-reverts) ACCEPT_REVERTS=1; shift ;;
    --forbid-path)
      need_value "$@"
      if [[ -z "$2" ]]; then FORBID_PATHS=(); else
        if [[ "${FORBID_PATHS[*]}" == "inst/modeldb.qs2" ]]; then FORBID_PATHS=(); fi
        FORBID_PATHS+=("$2")
      fi; shift 2 ;;
    --skip-r-regen) SKIP_R_REGEN=1; shift ;;
    --skip-source-tree) SKIP_SOURCE_TREE=1; shift ;;
    --skip-check) SKIP_CHECK=1; shift ;;
    --skip-vignettes) SKIP_VIGNETTES=1; shift ;;
    --vignette-jobs) need_value "$@"; VIGNETTE_JOBS="$2"; VIGNETTE_JOBS_GIVEN=1; shift 2 ;;
    --vignette-timeout) need_value "$@"; VIGNETTE_TIMEOUT="$2"; shift 2 ;;
    --vignette-libs) need_value "$@"; VIGNETTE_LIBS="$2"; VIGNETTE_LIBS_GIVEN=1; shift 2 ;;
    --vignette-host) need_value "$@"; VIGNETTE_HOST="$2"; VIGNETTE_HOST_GIVEN=1; shift 2 ;;
    --skip-push) SKIP_PUSH=1; shift ;;
    --finish) FINISH=1; shift ;;
    --fold-in) FOLD_IN=1; shift ;;
    --hand-union-done) HAND_UNION_DONE=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    --yes) ASSUME_YES=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown arg: $1" >&2; usage; exit 2 ;;
  esac
done

# Default vignette parallelism: ncpus - 2 (with a floor of 1).
if [[ -z "$VIGNETTE_JOBS" ]]; then
  if command -v nproc >/dev/null 2>&1; then
    VIGNETTE_JOBS=$(( $(nproc) - 2 ))
  else
    VIGNETTE_JOBS=4
  fi
  [[ "$VIGNETTE_JOBS" -lt 1 ]] && VIGNETTE_JOBS=1
fi
[[ "$VIGNETTE_JOBS" =~ ^[1-9][0-9]*$ ]] || die 2 "--vignette-jobs must be a positive integer, not '$VIGNETTE_JOBS'"
[[ "$VIGNETTE_TIMEOUT" =~ ^[1-9][0-9]*$ ]] || die 2 "--vignette-timeout must be a positive integer, not '$VIGNETTE_TIMEOUT'"

if (( FINISH && FOLD_IN )); then
  die 2 "--finish completes a round and --fold-in starts one; give one of them"
fi
if (( HAND_UNION_DONE && ! FINISH && ! FOLD_IN )); then
  die 2 "--hand-union-done goes with --finish or --fold-in"
fi
# A library path here means nothing on another host, whose gate pins its own build.
if (( VIGNETTE_LIBS_GIVEN && VIGNETTE_HOST_GIVEN )); then
  die 2 "--vignette-libs names a library here and --vignette-host renders elsewhere; give one of them"
fi
[[ ! "$VIGNETTE_HOST" =~ ^- ]] || die 2 "--vignette-host needs a host name, not '$VIGNETTE_HOST'"

# Each input is one line of the recorded inputs (record_inputs), fields split
# by tabs, so a tab or a newline in one would cut it short there.
for item in "--base=$BASE" "--pattern=$PATTERN" "--union-file=$UNION_FILE" \
  "--vignette-libs=$VIGNETTE_LIBS" "--vignette-host=$VIGNETTE_HOST" \
  "${REGISTER_FILES[@]/#/--register-file=}" "${EXTRA_REFS[@]/#/--extra-ref=}"; do
  if [[ "$item" == *$'\t'* || "$item" == *$'\n'* ]]; then
    die 2 "${item%%=*} $(printf '%q' "${item#*=}") holds a tab or a newline"
  fi
done

# --vignette-libs as absolute paths, read from the directory the script was
# started in: --finish and --fold-in compare it with the recorded value, and
# the validator runs from the worktree.
if (( VIGNETTE_LIBS_GIVEN )); then
  libs_given=$VIGNETTE_LIBS
  VIGNETTE_LIBS=""
  IFS=: read -r -a lib_dirs <<< "$libs_given"
  for lib in "${lib_dirs[@]:-}"; do
    [[ -n "$lib" ]] || continue
    [[ -d "$lib" ]] || die 2 "--vignette-libs names $lib, which is not a directory"
    VIGNETTE_LIBS+="${VIGNETTE_LIBS:+:}$(cd "$lib" && pwd)"
  done
  [[ -n "$VIGNETTE_LIBS" ]] || die 2 "--vignette-libs '$libs_given' names no library"
fi

# The same hand-picked refs for every repair and verify step: a step that
# skips them repairs nothing those branches lost.
EXTRA_REF_ARGS=()
for er in "${EXTRA_REFS[@]:-}"; do
  if [[ -n "$er" ]]; then EXTRA_REF_ARGS+=(--extra-ref "$er"); fi
done

if [[ -z "$BRANCH_NAME" ]]; then
  BRANCH_NAME="merge-all-claude-branches-$(date -u +%F)"
fi

cd "$REPO" 2>/dev/null || die 3 "--repo $REPO is not a directory"
# Absolute from here on: the helpers get --repo "$REPO" after the script has
# moved into the worktree, where a relative path would point somewhere else.
REPO="$(pwd)"

# Repo sanity.
git rev-parse --is-inside-work-tree >/dev/null 2>&1 || die 3 "$REPO is not a git working tree."

if (( FINISH )); then
  [[ -n "$PYTHON3" ]] || die 3 "python3 is not on PATH; the duplicate check needs it."
  normalise_registers
  WT_ABS="$REPO/.worktrees/${BRANCH_NAME}"
  [[ -d "$WT_ABS" ]] || die 3 "--finish: no worktree at $WT_ABS; run without --finish first."
  cd "$WT_ABS"
  [[ "$(git rev-parse --abbrev-ref HEAD)" == "$BRANCH_NAME" ]] \
    || die 3 "--finish: $WT_ABS is not on branch $BRANCH_NAME."
  FOLD_MARKER="$(git rev-parse --path-format=absolute --git-path "$FOLD_MARKER_NAME")"
  if [[ -f "$FOLD_MARKER" ]]; then
    die 3 "--finish: the fold-in round from $(cut -c1-12 "$FOLD_MARKER") was killed while it merged, before its repairs, which --finish does not redo. Run --fold-in again: it puts $BRANCH_NAME back at that tip, with the round before's records, and folds in again."
  fi
  DIRTY="$(git status --porcelain)"
  if [[ -n "$DIRTY" ]]; then
    {
      echo "ERROR: --finish: $WT_ABS has uncommitted changes:"
      printf '%s\n' "$DIRTY" | sed 's/^/    /'
      echo "  Commit what belongs on the branch and discard the rest (a step that failed"
      echo "  or was interrupted can leave partial output), then run --finish again."
    } >&2
    exit 3
  fi
  HAND_UNION_REPORT="$(git rev-parse --path-format=absolute --git-path hand-union-report.md)"
  REPAIRS_REPORT="$(git rev-parse --path-format=absolute --git-path hand-union-report.repairs.md)"
  STAGES_FILE="$(git rev-parse --path-format=absolute --git-path merge-stages)"
  INPUTS_FILE="$(git rev-parse --path-format=absolute --git-path merge-inputs)"
  read_inputs --finish
  if [[ "$(stage_get repairs)" == pending ]]; then
    if [[ "$(stage_get fold-in-from)" != pending ]]; then
      die 3 "--finish: the fold-in round from $(stage_get fold-in-from | cut -c1-12) stopped before its repairs completed, which --finish does not redo. Run --fold-in again: it puts $BRANCH_NAME back at that tip, with the round before's records, and folds in again."
    fi
    die 3 "--finish: the run that made $WT_ABS stopped before its repairs completed, which --finish does not redo; re-run on a fresh --branch-name."
  fi
  git rev-parse --verify --quiet "$BASE^{commit}" >/dev/null || die 3 "--base '$BASE' does not resolve to a commit"
  echo "==> Finishing $BRANCH_NAME in $WT_ABS"
  if [[ -s "$HAND_UNION_REPORT" ]] && (( ! HAND_UNION_DONE )); then
    {
      cat "$HAND_UNION_REPORT"
      echo
      echo "STOP: the hand-union report above is not empty:"
      echo "    $HAND_UNION_REPORT"
      echo "  Union its wording into the register in $WT_ABS, reconcile any contribution"
      echo "  it lists as missing, and commit, then run"
      echo "     $(finish_command) --hand-union-done"
    } >&2
    exit 9
  fi
  if [[ -s "$HAND_UNION_REPORT" ]]; then
    echo "    hand union confirmed (--hand-union-done); the report stays at $HAND_UNION_REPORT"
    # So a later --fold-in knows this report was worked through.
    stage_set hand-union done
  fi
  # The run's gates again, on the branch as the hand edits left it.
  use_yaml_registers
  check_no_duplicates
  register_targets
  revert_check
  verify_contributions finish
  check_yaml_registers finish
  verify_lines finish
  if (( ${#VERIFY_LOSS_FILES[@]} || LINE_LOSSES )); then
    {
      echo
      echo "STOP: something a merged branch added is still missing (listed above)."
      echo "  Reported by"
      loss_kinds
      echo "  Reconcile each by hand in $WT_ABS and commit, then run --finish again; to"
      echo "  push with what is left, accept it:"
      echo "     $(finish_command)$(given_flags)$(accept_flags)"
    } >&2
    exit 9
  fi
  SUCCESS=$(git log --first-parent --format=%s "$BASE..HEAD" \
    | grep -c "^Merge branch '.*' into ${BRANCH_NAME}\$" || true)
  finish_r_stages
  push_and_report
  exit 0
fi

# A fold-in round's base is the consolidation's tip; the PR text still counts
# the whole branch, from the base its first round started from.
if (( FOLD_IN )); then
  prepare_fold_in
  BASE_LABEL="$BRANCH_NAME (fold-in)"
else
  PR_BASE=$BASE
  BASE_LABEL=$BASE
fi

# Fetch so origin refs are current.
echo "==> Fetching $BASE_LABEL / source refs (--prune)"
git fetch origin --prune 2>&1 | tail -5 || die 3 "git fetch origin --prune failed"

# A --base that does not resolve would make every branch "0 ahead" and end the
# run with "nothing to do".
git rev-parse --verify --quiet "$BASE^{commit}" >/dev/null || die 3 "--base '$BASE' does not resolve to a commit"
git rev-parse --verify --quiet "$PR_BASE^{commit}" >/dev/null \
  || die 3 "the base the PR text counts from, '$PR_BASE', does not resolve to a commit"

use_yaml_registers

# Survey.
echo
echo "==> Surveying $PATTERN branches with unmerged commits vs $BASE_LABEL"
echo "    base = $(git rev-parse --short "$BASE")"

# Expand pattern to a concrete list of branches under refs/remotes/,
# then append any --extra-ref entries.
matches=$(git for-each-ref --format='%(refname:short)' "refs/remotes/$PATTERN") \
  || die 3 "git for-each-ref failed for --pattern '$PATTERN'"
ALL_MATCHES=()
while IFS= read -r m; do
  if [[ -n "$m" ]]; then ALL_MATCHES+=("$m"); fi
done < <(printf '%s\n' "$matches" | sort -u)
# Drop any --exclude-ref entries (a WIP task branch, a branch with its own PR).
# Each exclusion is printed so the survey shows what was left out on purpose;
# an exclusion that matched nothing is a warning, not an error, because the
# branch may simply have been merged and pruned since the command was written.
for ex in "${EXCLUDE_REFS[@]:-}"; do
  [[ -z "$ex" ]] && continue
  kept=(); dropped=0
  for m in "${ALL_MATCHES[@]:-}"; do
    [[ -z "$m" ]] && continue
    if [[ "$m" == "$ex" ]]; then dropped=1; else kept+=("$m"); fi
  done
  if (( dropped )); then
    echo "    excluding $ex (--exclude-ref)"
    # Not ("${kept[@]:-}"): with everything excluded that leaves one empty
    # entry, which the survey would count as the branch "".
    ALL_MATCHES=()
    if (( ${#kept[@]} )); then ALL_MATCHES=("${kept[@]}"); fi
  else
    echo "WARNING: --exclude-ref '$ex' matched no candidate branch" >&2
  fi
done
if [[ ${#ALL_MATCHES[@]} -eq 0 && ${#EXTRA_REFS[@]} -eq 0 ]]; then
  # A fold-in's pattern is the recorded one, so a round it leaves nothing to
  # has nothing new to fold in; on a first round it is a wrong pattern.
  if (( FOLD_IN )); then
    echo "==> No branch matches $PATTERN after any --exclude-ref; nothing new to fold in."
    exit 0
  fi
  die 3 "no branches matched refspec '$PATTERN' under refs/remotes/ (after any --exclude-ref) and no --extra-ref supplied"
fi
for er in "${EXTRA_REFS[@]:-}"; do
  [[ -z "$er" ]] && continue
  git rev-parse --verify --quiet "$er^{commit}" >/dev/null || die 3 "--extra-ref '$er' does not exist"
  # Avoid duplicates if it's already in the pattern matches.
  in_pattern=0
  for m in "${ALL_MATCHES[@]:-}"; do
    if [[ "$m" == "$er" ]]; then in_pattern=1; break; fi
  done
  if (( ! in_pattern )); then
    ALL_MATCHES+=("$er")
  fi
done

UNMERGED=()
for br in "${ALL_MATCHES[@]}"; do
  ahead=$(git rev-list --count "$BASE..$br") || die 3 "cannot count the commits $br has beyond $BASE"
  if [[ "$ahead" != "0" ]]; then
    UNMERGED+=("$br")
  fi
done

if [[ ${#UNMERGED[@]} -eq 0 ]]; then
  echo "==> No unmerged branches found. Nothing to do."
  exit 0
fi

# Leave out a branch whose tip is WIP or held. Parked work is committed with a
# "WIP:" subject (the /agent-stop-and-ask hold path), and its task can be
# completed while the branch waits, so neither the pattern nor the queue tells
# it apart from finished work. The tip here is the branch's newest commit of its
# own: a merge on top of a WIP commit (main merged into a parked branch, say)
# finishes nothing, while a later ordinary commit does. --include-wip-ref merges a named one anyway.
KEPT=()
for br in "${UNMERGED[@]}"; do
  # --first-parent: a commit that came in with a merge is not the branch's own.
  subj=$(git log -1 --format=%s --first-parent --no-merges "$BASE..$br")
  if [[ -z "$subj" ]]; then subj=$(git log -1 --format=%s "$br"); fi
  SUBJECT["$br"]=$subj
  if ! [[ "$subj" =~ $WIP_RE ]]; then
    KEPT+=("$br")
  elif [[ " ${INCLUDE_WIP_REFS[*]:-} " == *" $br "* ]]; then
    echo "    including $br, whose tip is WIP or held (--include-wip-ref): $subj"
    KEPT+=("$br")
  else
    echo "    excluding $br, whose tip is WIP or held: $subj"
    WIP_EXCLUDED+=("$br")
  fi
done
for inc in "${INCLUDE_WIP_REFS[@]:-}"; do
  [[ -n "$inc" ]] || continue
  if [[ -z "${SUBJECT[$inc]+set}" ]] || ! [[ "${SUBJECT[$inc]}" =~ $WIP_RE ]]; then
    echo "WARNING: --include-wip-ref '$inc' matched no unmerged branch whose tip is WIP or held" >&2
  fi
done
if (( ! ${#KEPT[@]} )); then
  # A branch a fold-in left out stays unmerged against every later round's
  # base, so a round that finds only parked branches has nothing new.
  if (( FOLD_IN )); then
    echo "==> Every unmerged branch is WIP or held (listed above); nothing new to fold in."
    exit 0
  fi
  die 3 "the tip of every unmerged branch is WIP or held (listed above); --include-wip-ref <ref> merges one anyway"
fi
UNMERGED=("${KEPT[@]}")

# What a branch changed since it forked from the base (three dots), not the
# difference between the two tips: a branch cut from an older main would
# otherwise count main's later changes as its own files. Without rename
# detection, so a file a branch renames onto a path counts as adding that path
# (and deleting the old one), and the collision check below sees it.
# Called as $(branch_diff ...) || exit $?, so die's exit code survives the
# subshell instead of tripping the ERR trap.
branch_diff() {  # <branch> <diff filter, or ""> [path ...]
  local br=$1 filter=$2
  shift 2
  git diff --no-renames --name-only ${filter:+"--diff-filter=$filter"} "$BASE...$br" -- "$@" \
    || die 3 "cannot diff $br against its merge base with $BASE (no merge base, or a shallow clone?)"
}

echo "    found ${#UNMERGED[@]} unmerged branch(es):"
for br in "${UNMERGED[@]}"; do
  ahead=$(git rev-list --count "$BASE..$br")
  changed=$(branch_diff "$br" "") || exit $?
  files=$(printf '%s\n' "$changed" | grep -c . || true)
  subj=${SUBJECT[$br]}
  printf "      %-65s  ahead=%s  files=%s  %s\n" "${br#origin/}" "$ahead" "$files" "${subj:0:60}"
done

# Same-path collision check. Two branches that each ADD a file at the same
# path with different content cannot both survive `-X theirs`: the later merge
# silently replaces the earlier one and a whole model disappears (2026-09-24:
# Wang_2019_tacrolimus.R was added for two different papers). Abort so the
# operator can reletter one branch's files (<Author>_<Year>a_ / <Year>b_, the
# Hansson 2013a/b precedent) or pass --exclude-ref for one of them. A path a
# branch adds that the base has with other content collides the same way, with
# the base's copy. Runs before the dry-run exit so a dry run reports collisions
# too.
declare -A ADDED_BY
for br in "${UNMERGED[@]}"; do
  # A diff that fails must stop the survey: skipping the branch would let its
  # collision through unchecked.
  added=$(branch_diff "$br" A inst/modeldb vignettes/articles) || exit $?
  while IFS= read -r p; do
    [[ -z "$p" ]] && continue
    ADDED_BY["$p"]+="$br "
  done <<< "$added"
done
collisions=0
same_path=0
for p in "${!ADDED_BY[@]}"; do
  read -r -a brs <<< "${ADDED_BY[$p]}"
  # The base may have gained the path since the branch forked: main from a
  # PR merged meanwhile, or, on a fold-in, the consolidation from an earlier
  # round's branch. -X theirs would replace that copy as silently.
  if git cat-file -e "$BASE:$p" 2>/dev/null; then
    have=$(git rev-parse "$BASE:$p")
    for b in "${brs[@]}"; do
      if [[ "$(git rev-parse "$b:$p")" != "$have" ]]; then
        if (( FOLD_IN )); then holder=$BRANCH_NAME; else holder=$BASE; fi
        echo "ERROR: $b adds $p, which $holder already has with other content." >&2
        collisions=$((collisions + 1))
      fi
    done
  fi
  (( ${#brs[@]} < 2 )) && continue
  nblobs=$(for b in "${brs[@]}"; do git rev-parse "$b:$p"; done | sort -u | wc -l)
  if (( nblobs > 1 )); then
    (( same_path++ == 0 )) && echo "ERROR: the same new path is added with different content by more than one branch:" >&2
    echo "    $p  <-  ${brs[*]}" >&2
    collisions=$((collisions + 1))
  fi
done
if (( collisions > 0 )); then
  echo "    -X theirs would keep only the last one merged. Reletter one branch's files or --exclude-ref one of them, then re-run." >&2
  exit 4
fi

# With YAML registers the markdown ones are frozen: an entry a branch wrote
# there is in no register the package reads, and no repair would carry it over.
if (( YAML_REGISTERS )); then
  unconverted=0
  for br in "${UNMERGED[@]}"; do
    frozen=$(branch_diff "$br" "" "$DEFAULT_UNION_FILE" "${DEFAULT_REGISTER_FILES[@]}") || exit $?
    [[ -n "$frozen" ]] || continue
    echo "ERROR: $br edits a markdown register that $BASE_LABEL keeps as YAML: $(printf '%s' "$frozen" | tr '\n' ' ')" >&2
    unconverted=$((unconverted + 1))
  done
  if (( unconverted > 0 )); then
    echo "    Make each branch's edits in the entries of $YAML_ROOT instead and restore the" >&2
    echo "    markdown, or --exclude-ref it, then re-run." >&2
    exit 4
  fi
fi

if (( DRY_RUN )); then
  echo
  echo "==> Dry-run; stopping before worktree creation."
  exit 0
fi

# The repair steps are all python3 scripts, and the R steps need Rscript.
# Checked before anything is created, rather than after the merges.
[[ -n "$PYTHON3" ]] || die 3 "python3 is not on PATH; the union-merge, dedup, restore and verify steps need it."
normalise_registers
# The flags that skip each R step still enabled; the source-tree tests need R
# only in a repository that has their script.
NEED_R=()
(( SKIP_R_REGEN )) || NEED_R+=(--skip-r-regen)
if (( ! SKIP_SOURCE_TREE )) && git cat-file -e "$BASE:$SOURCE_TREE_SCRIPT" 2>/dev/null; then
  NEED_R+=(--skip-source-tree)
fi
(( SKIP_CHECK )) || NEED_R+=(--skip-check)
(( SKIP_VIGNETTES )) || NEED_R+=(--skip-vignettes)
if (( ${#NEED_R[@]} )) && ! command -v Rscript >/dev/null 2>&1; then
  die 3 "Rscript is not on PATH. Install R, or pass $(join_and "${NEED_R[@]}") and run those steps elsewhere."
fi

# Confirm.
if (( ! ASSUME_YES )); then
  # Without a terminal, read gets EOF: the run used to end right here with
  # exit 1 and no message, since bash prints no prompt when stdin is not a tty.
  [[ -t 0 ]] || die 3 "stdin is not a terminal, so nobody can confirm merging ${#UNMERGED[@]} branches. Re-run with --yes to proceed without the prompt."
  echo
  read -r -p "Proceed creating worktree and merging ${#UNMERGED[@]} branches? [y/N] " ans || ans=""
  case "$ans" in
    y|Y|yes|YES) ;;
    *) echo "Aborted by operator."; exit 0 ;;
  esac
fi

# Create worktree; a fold-in round works in the one its first round made.
WT_REL=".worktrees/${BRANCH_NAME}"
WT_ABS="$REPO/$WT_REL"
if (( FOLD_IN )); then
  echo
  echo "==> Folding into $BRANCH_NAME in $WT_ABS, from its tip ${FOLD_BASE:0:12}"
elif [[ -d "$WT_ABS" ]]; then
  echo "ERROR: worktree already exists at $WT_ABS" >&2
  pending="$(git -C "$WT_ABS" rev-parse --path-format=absolute --git-path hand-union-report.md 2>/dev/null || true)"
  if [[ -n "$pending" && -s "$pending" ]]; then
    echo "  It holds a hand-union report, which removing it deletes; finish that run" >&2
    echo "  with --finish, or copy the report first:" >&2
    echo "    $pending" >&2
  fi
  echo "  Remove via:" >&2
  echo "    git -C $REPO worktree remove --force $WT_REL" >&2
  echo "    git -C $REPO branch -D $BRANCH_NAME" >&2
  exit 3
else
  mkdir -p .worktrees
  echo
  echo "==> Creating worktree $WT_REL on new branch $BRANCH_NAME off $BASE"
  git worktree add -b "$BRANCH_NAME" "$WT_REL" "$BASE"
fi

# Sequential merge.
#
# We use a real `git merge --no-ff -X theirs` (one merge commit per
# source branch) rather than cherry-pick. The decisive advantage: a
# real merge makes each source branch's tip a true ANCESTOR of the
# consolidation branch. Once the consolidation PR lands on main, every
# folded branch is therefore reported as merged by
# `git branch --merged origin/main` and shown as "Merged" on GitHub —
# with NO SHA rewrite, NO post-merge force-advance dance, and NO
# content-equivalence guesswork to decide whether a branch is already
# in. "Is this branch merged?" becomes a trivial ancestor query.
#
# The historical objection to merge — that merging a branch based on
# an OUTDATED main "rolls back" main-side updates — only ever bites the
# shared bookkeeping files, and every one of those is rebuilt or
# repaired downstream:
#   * binary registry blobs (data/modeldb.rda, inst/modeldb.qs2),
#     man/*.Rd, and the _pkgdown.yml navbar  -> regenerated in step 7;
#   * covariate-columns.md structured lines                -> union-merged in step 5.
# New model .R / vignette .Rmd files live at unique paths, so a 3-way
# merge keeps every prior branch's additions untouched. `-X theirs`
# only changes how CONFLICTING hunks resolve (incoming side wins),
# which is incidental for the regenerated/union-merged files above.
#
# A branch fails here only on a true conflict -X theirs cannot resolve
# (modify/delete, rename/rename); those are aborted and logged, and
# the remaining branches continue.
cd "$WT_ABS"
# Kept in the worktree's own git directory, so no step can commit it.
HAND_UNION_REPORT="$(git rev-parse --path-format=absolute --git-path hand-union-report.md)"
REPAIRS_REPORT="$(git rev-parse --path-format=absolute --git-path hand-union-report.repairs.md)"
STAGES_FILE="$(git rev-parse --path-format=absolute --git-path merge-stages)"
INPUTS_FILE="$(git rev-parse --path-format=absolute --git-path merge-inputs)"
if (( FOLD_IN )); then
  # The round before's records stay as they are until a merge lands: a round
  # that merges nothing, or is interrupted while merging (the EXIT trap puts
  # the branch back at its tip), leaves that round as it was. A kill skips
  # the EXIT trap; the marker leaves the undo to the next --fold-in.
  FOLD_MARKER="$(git rev-parse --path-format=absolute --git-path "$FOLD_MARKER_NAME")"
  echo "$FOLD_BASE" > "$FOLD_MARKER"
  FOLD_MERGING=1
else
  rm -f "$HAND_UNION_REPORT" "$REPAIRS_REPORT" "$STAGES_FILE" "$INPUTS_FILE"
  record_skips
fi
echo
echo "==> Sequential merge --no-ff -X theirs (one merge commit per branch;"
echo "    binaries regenerated and covariate-columns.md union-merged after)"
SUCCESS=0
FAIL=0
FAILED_LIST=()
MERGED_LIST=()
for br in "${UNMERGED[@]}"; do
  short=${br#origin/}
  ahead=$(git rev-list --count "$BASE..$br")
  echo "    --- $short ($ahead commit(s) ahead) ---"
  # .gitattributes may give a frozen file merge=ours, whose driver no clone has by default.
  if GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=merge.ours.driver GIT_CONFIG_VALUE_0=true \
        git merge --no-ff --no-edit -X theirs \
        -m "Merge branch '$short' into $BRANCH_NAME" \
        "$br" >/dev/null 2>&1; then
    SUCCESS=$((SUCCESS+1))
    MERGED_LIST+=("$short")
    MERGED_REFS+=("$br")
  else
    # modify/delete on a base-deleted path is EXPECTED, not a real conflict:
    # the base dropped the file on purpose and this branch predates that, so it
    # still regenerates it (e.g. every model branch rewrites inst/modeldb.qs2
    # via buildModelDb). git cannot resolve modify/delete with -X theirs, so
    # without this the merge aborts and a perfectly good branch is skipped.
    # Resolve it the only correct way -- keep the deletion -- and finish the
    # merge. Anything else still aborts and is logged.
    mapfile -t UNRES < <(git diff --name-only --diff-filter=U)
    autoresolve=0
    if (( ${#FORBID_PATHS[@]} > 0 || YAML_REGISTERS )) && (( ${#UNRES[@]} > 0 )); then
      autoresolve=1
      for u in "${UNRES[@]}"; do
        # Whatever is left of a register entry here, the union rebuilds it.
        if is_yaml_entry "$u"; then continue; fi
        hit=0
        for fp in "${FORBID_PATHS[@]:-}"; do [[ "$u" == "$fp" ]] && { hit=1; break; }; done
        (( hit )) || { autoresolve=0; break; }
        # only auto-resolve if the BASE really deleted it
        if git cat-file -e "${BASE}:${u}" 2>/dev/null; then autoresolve=0; break; fi
      done
    fi
    if (( autoresolve )); then
      for u in "${UNRES[@]}"; do
        git rm -q -f --ignore-unmatch "$u" >/dev/null 2>&1 || rm -f "$u"
      done
      if git commit -q --no-edit >/dev/null 2>&1; then
        SUCCESS=$((SUCCESS+1))
        MERGED_LIST+=("$short")
        MERGED_REFS+=("$br")
        echo "      modify/delete on base-deleted path(s) or register entries -> resolved: ${UNRES[*]}"
        continue
      fi
    fi
    FAIL=$((FAIL+1))
    FAILED_LIST+=("$short")
    echo "      FAIL — conflicted files -X theirs could not resolve:"
    git diff --name-only --diff-filter=U | sed 's/^/        /'
    echo "      ABORTING this branch; continuing with the rest."
    git merge --abort 2>/dev/null || true
  fi
done

echo
echo "==> Merge summary"
echo "    succeeded: $SUCCESS"
echo "    failed:    $FAIL"
if (( FAIL > 0 )); then
  printf '    failed branches:\n'
  for f in "${FAILED_LIST[@]}"; do echo "      - $f"; done
fi

if (( SUCCESS == 0 )); then
  echo "ERROR: no merges succeeded; nothing to push." >&2
  exit 4
fi
if (( FOLD_IN )); then
  # The round before's records stay beside the new round's, named after the
  # tip this round started from; the new round's start empty. A stop before
  # the marker goes puts them back with the branch (undo_fold_in_merges, or
  # the next --fold-in after a kill); one after it, before the repairs
  # complete, is undone by the next --fold-in (prepare_fold_in), which puts
  # them back too.
  for kept in "$HAND_UNION_REPORT" "$REPAIRS_REPORT" "$INPUTS_FILE" "$STAGES_FILE"; do
    if [[ -e "$kept" ]]; then mv "$kept" "$(before_round "$kept")"; fi
  done
  if [[ -s "$(before_round "$HAND_UNION_REPORT")" ]]; then
    echo "    the round before's hand-union report is now $(before_round "$HAND_UNION_REPORT")"
  fi
  record_skips
  stage_set fold-in-from "$FOLD_BASE"
  rm -f "$FOLD_MARKER"
  FOLD_MERGING=0
  # Confirmed for the report just set aside, not for the round's own.
  HAND_UNION_DONE=0
fi
record_inputs

# ---------------------------------------------------------------------------
# Resurrected-path guard.
#
# `-X theirs` happily restores a file the BASE deliberately deleted, if any
# stale source branch still carries it. The branch predates the deletion, so
# there is no conflict for git to report -- the file simply reappears, and the
# consolidation silently undoes a structural change.
#
# The case this was written for: nlmixr2lib dropped `inst/modeldb.qs2` and now
# ships `inst/modeldb.rds`, so readModelDb() no longer needs `qs2` (which was
# only in Suggests yet used unconditionally). Every claude/* branch cut before
# that lands still contains modeldb.qs2, so the next consolidation would
# resurrect it and quietly reintroduce the bug.
#
# The check is conditional on the BASE, so it is correct both before and after
# such a removal lands: if the base still HAS the path, nothing is forbidden
# yet and this is a no-op.
# ---------------------------------------------------------------------------
if (( ${#FORBID_PATHS[@]} > 0 )); then
  echo
  echo "==> Checking for paths resurrected by the merge"
  resurrected=()
  for p in "${FORBID_PATHS[@]}"; do
    if git cat-file -e "${BASE}:${p}" 2>/dev/null; then
      echo "    '$p' still exists on ${BASE} -- not forbidden yet, skipping."
      continue
    fi
    if [[ -e "$p" ]] || git ls-files --error-unmatch "$p" >/dev/null 2>&1; then
      echo "    RESURRECTED: '$p' is absent on ${BASE} but present after merging."
      git rm -q -f --ignore-unmatch "$p" 2>/dev/null || rm -f "$p"
      resurrected+=("$p")
    else
      echo "    ok: '$p' stayed deleted."
    fi
  done
  if (( ${#resurrected[@]} > 0 )); then
    git commit -q -m "Re-remove path(s) resurrected by the merge

-X theirs restored the following from source branches that predate the
deletion on ${BASE}: ${resurrected[*]}

The base deleted these deliberately; a stale branch still carrying the old
file must not undo that. Removed again."
    echo "    committed re-removal of ${#resurrected[@]} path(s)"
  fi
fi

union_yaml_registers

# NOTE ON ORDER (changed 2026-08-20): the register repairs run BEFORE the R
# regeneration, not after. buildModelDb() calls checkModelConventions(), which
# treats a duplicate register entry as an ERROR -- and duplicate entries are
# exactly what `-X theirs` produces when two branches each add the same new
# canonical. Running the regen first therefore aborted the whole pipeline on
# damage that the very next step exists to repair (observed 2026-08-20:
# DIS_PH1, ORGVOL_KIDNEY, FORM_ODT, T_FIRSTDOSE). Repair, then regenerate.
# Union-merge the Example-models fields of covariate-columns.md (the
# union-file) and of every register file: each register lists models under its
# canonicals the same way, and -X theirs drops the entries of every branch but
# the last that edited a field. The union buckets entries by (## section, ###
# heading), so a token two sections of compartment-names.md both register keeps
# its entries apart.
UNIONED=()
for uf in "$UNION_FILE" "${REGISTER_FILES[@]:-}"; do
  [[ -n "$uf" ]] || continue
  [[ " ${UNIONED[*]:-} " == *" $uf "* ]] && continue
  UNIONED+=("$uf")
  echo
  echo "==> Union-merging $uf"
  if [[ ! -f "$uf" ]]; then
    echo "    not present on this branch; skipping."
  else
    union_args=(
      --repo "$REPO"
      --branch "$BRANCH_NAME"
      --base "$BASE"
      --pattern "$PATTERN"
      --file "$uf"
    )
    union_args+=("${EXTRA_REF_ARGS[@]}")
    "$PYTHON3" "$SCRIPT_DIR/union_merge_lines.py" "${union_args[@]}" --report "$HAND_UNION_REPORT" \
      || die 5 "union_merge_lines.py failed on $uf"
    if git diff --quiet -- "$uf"; then
      echo "    no diff after union-merge (nothing was lost from -X theirs)."
    else
      git add "$uf"
      git commit -m "Reconstruct $uf: union of all branches' contributions

The -X theirs strategy used for the bulk merge clobbers structured-
markdown lines that multiple branches independently rewrote. This
commit reconstructs the file by parsing each branch's diff,
unioning per-key annotations, and emitting deduplicated lists.

See union_merge_lines.py in the runner-merge-claude-branches skill for the
union-merger script and the procedural rationale." >/dev/null
      echo "    committed union-merge reconstruction"
    fi
  fi
done

# Collapse duplicate ### canonical headers the union-merger cannot fix.
# When two branches each ADD the same brand-new ### CANONICAL block
# (both branched from an older main), -X theirs leaves the canonical
# registered twice. union_merge_lines.py folds Example-model lines but
# does not collapse whole duplicate blocks, and verify_section_headers.py
# checks headers survived, not that they are unique. This step collapses
# them (whole-file uniqueness for the covariate register) and then gates:
# a duplicate that somehow survives aborts the run rather than shipping.
if [[ -n "$UNION_FILE" && -f "$UNION_FILE" ]]; then
  echo
  echo "==> Deduping duplicate canonical headers in $UNION_FILE"
  run_dedup "$UNION_FILE" --global
  if ! git diff --quiet -- "$UNION_FILE"; then
    git add "$UNION_FILE"
    git commit -m "Dedup duplicate canonical headers in $UNION_FILE

Two branches that each added the same brand-new ### CANONICAL block
leave exact-duplicate H3 headings after the -X theirs bulk merge.
Collapse each to a single entry, carrying the dropped copies' example
models and source aliases. Wording only a dropped copy had is in the
hand-union report, for a hand union before the push." >/dev/null
    echo "    committed canonical-header dedup"
  else
    echo "    no duplicate canonical headers."
  fi
  check_dedup "$UNION_FILE" --global
fi

# Dedup the OTHER register files too. The step above only sweeps $UNION_FILE,
# so duplicates -X theirs creates in compartment-names.md / parameter-names.md
# survive -- and buildModelDb() calls checkModelConventions(), which treats a
# duplicate register entry as an ERROR, so they abort the R regen further down.
# Observed 2026-08-22: ndmima and mprotein in compartment-names.md killed the
# round-2 regen after the union-file had already been swept clean.
#
# PER-SECTION scope here, deliberately NOT --global: in compartment-names.md
# the same token is legitimately both a compartment and a metabolite suffix
# (8 such pairs on main), so whole-file uniqueness would delete real entries.
for reg in "${REGISTER_FILES[@]:-}"; do
  [[ -n "$reg" && -f "$reg" ]] || continue
  [[ "$reg" == "$UNION_FILE" ]] && continue
  echo
  echo "==> Deduping duplicate canonical headers in $reg (per-section)"
  run_dedup "$reg"
  if ! git diff --quiet -- "$reg"; then
    git add "$reg"
    git commit -m "Dedup duplicate canonical headers in $reg" >/dev/null
    echo "    committed dedup of $reg"
  fi
  check_dedup "$reg"
done

# Restore whole `### CANONICAL` blocks that -X theirs dropped. The union-merger
# folds Example-model LINES inside buckets that already exist; it cannot bring
# back a canonical whose entire block is gone, which is what happens when a
# branch adds a brand-new canonical and a later branch (based on an older main,
# so lacking it) touches the same region. verify_branch_contributions.sh below
# REPORTS that loss but does not repair it, so this was a manual step on every
# large merge -- 21 blocks on 2026-08-20 alone.
register_targets
if (( ${#RESTORE_TARGETS[@]} )); then
  echo
  echo "==> Restoring canonical blocks dropped by the merge"
  for rf in "${RESTORE_TARGETS[@]}"; do
    restore_args=(
      --repo "$REPO"
      --branch "$BRANCH_NAME"
      --base "$BASE"
      --pattern "$PATTERN"
      --file "$rf"
      "${EXTRA_REF_ARGS[@]}"
    )
    echo "    -- $rf"
    "$PYTHON3" "$SCRIPT_DIR/restore_dropped_sections.py" "${restore_args[@]}" \
      --report "$HAND_UNION_REPORT" \
      || die 5 "restore_dropped_sections.py failed on $rf"
    if ! git diff --quiet -- "$rf"; then
      git add "$rf"
      git commit -m "Restore canonical blocks dropped by -X theirs in $rf" >/dev/null
      echo "       committed restored blocks"
    fi
  done
  # The extra registers are per-##-section scoped for dedup (the same token can
  # legitimately be both a compartment and a suffix), unlike the covariate
  # register which is globally unique and deduped with --global above.
  for rf in "${REGISTER_FILES[@]:-}"; do
    [[ -n "$rf" && -f "$rf" ]] || continue
    run_dedup "$rf" >/dev/null
    if ! git diff --quiet -- "$rf"; then
      git add "$rf"
      git commit -m "Dedup duplicate canonical headers in $rf" >/dev/null
      echo "    deduped headers in $rf"
    fi
    check_dedup "$rf"
  done
fi

# Verify no per-branch contributions were lost. A loss the verifier reports
# (exit 1) is one no repair could put back -- a canonical two branches filed
# under different ## sections, a brand-new section header the union-merger does
# not relocate (SAPS_II in the 2026-05-20 consolidation) -- and settling it
# needs judgement. Its report goes into the hand-union report, the later steps
# run, and the run stops before the push, where --finish pushes only with
# --accept-verifier-losses; given on the run itself, that flag turns each
# verdict into a WARNING instead. Any other non-zero exit means the verifier
# could not run at all, and carrying on would ship an unverified merge.
# The report as the repairs left it, before the verifier adds to it.
if [[ -s "$HAND_UNION_REPORT" ]]; then cp "$HAND_UNION_REPORT" "$REPAIRS_REPORT"; fi
verify_contributions run
check_yaml_registers run

# Union-merge NEWS.md. It has ONE append point ("# development version"), so
# every branch edits the same lines and -X theirs takes the last branch's whole
# copy -- which, being cut from an older main, is missing what main accumulated
# since. The loss is doubly silent: entries already on main are DELETED and
# every other branch's bullet is dropped. On 2026-08-20 NEWS.md came out of the
# merge 85 lines SHORT with not one of the 169 merged models represented; an
# earlier round lost 60. Rebuild from base + every branch's bullets, gated on
# the model actually being shipped by this merge.
if [[ -f NEWS.md ]]; then
  echo
  echo "==> Union-merging NEWS.md"
  "$PYTHON3" "$SCRIPT_DIR/union_merge_news.py" \
    --repo "$REPO" --branch "$BRANCH_NAME" --base "$BASE" --pattern "$PATTERN" \
    "${EXTRA_REF_ARGS[@]}" || die 5 "union_merge_news.py failed on NEWS.md"
  if ! git diff --quiet -- NEWS.md; then
    git add NEWS.md
    git commit -m "Union-merge NEWS.md across all folded branches" >/dev/null
    echo "    committed NEWS.md union"
  fi
fi

# The line check, after every repair: each line a merged branch added to a
# register or NEWS.md that the result lacks. A later merge's -X theirs hunk
# overwrites what an earlier branch added at the same place, a sentence added
# to a Notes line or a canonical two branches added in different words, and
# neither the verifier nor the revert check reads those lines. Like the
# verifier's losses, the lines go to the hand-union report and the run stops
# before the push, unless --accept-line-losses.
register_targets
verify_lines run

# Every repair has run: --finish can complete the run from here, since it
# runs the gates and the R steps again but none of the repairs.
stage_set repairs "$(git rev-parse HEAD)"

# Revert check. -X theirs resolves a conflicting hunk with the incoming side,
# so a branch cut from an older main can put back its older copy of a whole
# register block: main's newer lines vanish although the branch never touched
# them. None of the repairs above can see that -- they restore what BRANCHES
# added -- and the R regeneration can still pass. On 2026-09-29 a stale copy
# of the fm_<pathway> block dropped nine names from its heading in
# parameter-names.md (16 models then failed the convention tests), and a new
# CONMED_RTV_CC block cut CONMED_RTV_AUC_12H's notes in half. Report every line
# the base has that the merge lost and no merged branch's own diff removed, and
# stop: which copy of a block is right needs judgement, so nothing is repaired.
revert_check

# Steps 7, 8a, 8 and 9, each unless skipped; each records the commit it
# completed at, so --finish runs whichever the run did not complete.
if (( ! SKIP_R_REGEN )); then run_regen; fi
if (( ! SKIP_SOURCE_TREE )); then run_source_tree; fi
if (( ! SKIP_CHECK )); then run_check; fi
if (( ! SKIP_VIGNETTES )); then run_vignettes; fi

# Push, and print the PR text; stops first when a hand union is pending, which
# includes a loss the verifier reported.
if [[ -s "$HAND_UNION_REPORT" ]]; then
  stop_for_hand_union
fi
push_and_report
