#!/usr/bin/env bash
# Run the parallel vignette gate (verify_vignettes_parallel.R) on another host, in a container,
# against a pinned rxode2 build.
#
# The gate is the long pole of a consolidation, and the machine the consolidation runs on is the
# one the task runner's workers keep busy. This ships the worktree to an idle host, renders there
# in the nlmixr2lib gate image, and brings the per-vignette results back, so the caller judges
# them exactly as it judges a local run.
#
#   remote_vignette_gate.sh --worktree <path> [options]
#
#   --worktree <path>       the tree to render (default: $PWD). Shipped as it is on disk, without
#                           .git, .worktrees and .claude/worktrees, so uncommitted and unpushed work renders
#                           as the local gate would render it. Nothing is cloned.
#   --host <ssh-host>       default: banksy
#   --image <image>         the gate image on that host (default: nlmixr2lib-gate:2026-12-24)
#   --remote-dir <path>     the gate's directory on the host, relative to its $HOME
#                           (default: nlmixr2lib-gate)
#   --rxode2 <sha>          the rxode2 commit to render with (7 to 40 hex digits). Default: the
#                           RemoteSha of the r-universe build, the one CI's render shards
#                           install now.
#   --rxode2lincmt <sha>    the same for rxode2lincmt, which rxode2 links to
#   --jobs <n>              parallel renders (default: the host's cores minus 2)
#   --timeout <secs>        per-vignette ceiling (default: 900)
#   --only <a,b,c>          render only these vignettes
#   --results <path>        where the JSON-lines results land here (default:
#                           <worktree git dir>/vignette-results.jsonl, as merge_branches.sh uses)
#   --log <path>            the full gate log here (default: vignette-build.log beside --results)
#   --keep                  keep the run directory on the host (the tree, the results, the log)
#   --prepare-only          build or verify the pinned rxode2 library, then stop
#
# The pin. A seed-tuned article assertion passes only on the rxode2 build whose random-number
# stream it was tuned on (rxode2 PR 1937 moved rxSolve()'s stream), so a gate on another build
# hands back failures that are not real, or passes ones that are. The image's own rxode2 is
# whatever the image was built with. So rxode2 and rxode2lincmt at the pinned commits are built
# inside the image, from GitHub's source of exactly those commits, into a library kept on the host
# under libs/, keyed by both commits and the image ID: a new commit or a rebuilt image gets a new
# library, never a stale one. The source DESCRIPTIONs gain the Remote* fields remotes would write,
# so the installed copies carry RemoteSha. The gate mounts that library read-only, puts it first
# with --libs, and is passed --expect-sha, so it stops (exit 2) before rendering anything unless
# the rxode2 and rxode2lincmt it resolves are those commits.
#
# Exit codes:
#   0  every vignette rendered
#   1  at least one vignette failed or left no record (the gate's own 1)
#   2  bad arguments, or the gate's setup failed (an install, --expect-sha, an unknown --only name)
#   3  the host, the image, the library build or the transfer failed; nothing was judged
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GATE_R="$SCRIPT_DIR/verify_vignettes_parallel.R"

LOG_STARTED=0
die() {
  local code=$1
  shift
  echo "remote_vignette_gate: $*" >&2
  # A caller shows the end of the log to say what went wrong.
  if (( LOG_STARTED )); then echo "remote_vignette_gate: $*" >> "$LOG"; fi
  exit "$code"
}

WORKTREE="$PWD"
HOST=banksy
IMAGE=nlmixr2lib-gate:2026-12-24
REMOTE_DIR=nlmixr2lib-gate
RXODE2_SHA=""
LINCMT_SHA=""
JOBS=""
TIMEOUT=900
ONLY=""
RESULTS=""
LOG=""
KEEP=0
PREPARE_ONLY=0
FETCH_WAIT=${REMOTE_GATE_FETCH_WAIT:-10}  # seconds between attempts to fetch the results
RUNIVERSE=https://nlmixr2.r-universe.dev/api/packages

need_value() { [[ $# -ge 2 && -n "$2" && "$2" != --* ]] || die 2 "missing value for $1"; }
while [[ $# -gt 0 ]]; do
  case "$1" in
    --worktree) need_value "$@"; WORKTREE=$2; shift 2 ;;
    --host) need_value "$@"; HOST=$2; shift 2 ;;
    --image) need_value "$@"; IMAGE=$2; shift 2 ;;
    --remote-dir) need_value "$@"; REMOTE_DIR=$2; shift 2 ;;
    --rxode2) need_value "$@"; RXODE2_SHA=$2; shift 2 ;;
    --rxode2lincmt) need_value "$@"; LINCMT_SHA=$2; shift 2 ;;
    --jobs) need_value "$@"; JOBS=$2; shift 2 ;;
    --timeout) need_value "$@"; TIMEOUT=$2; shift 2 ;;
    --only) need_value "$@"; ONLY=$2; shift 2 ;;
    --results) need_value "$@"; RESULTS=$2; shift 2 ;;
    --log) need_value "$@"; LOG=$2; shift 2 ;;
    --keep) KEEP=1; shift ;;
    --prepare-only) PREPARE_ONLY=1; shift ;;
    -h|--help) sed -n '2,/^set -euo/p' "$0" | sed '$d; s/^# \{0,1\}//'; exit 0 ;;
    *) die 2 "unknown argument $1" ;;
  esac
done

[[ -d "$WORKTREE" ]] || die 2 "--worktree $WORKTREE is not a directory"
WORKTREE="$(cd "$WORKTREE" && pwd)"
[[ -f "$WORKTREE/DESCRIPTION" ]] || die 2 "--worktree $WORKTREE has no DESCRIPTION"
[[ -z "$JOBS" || "$JOBS" =~ ^[1-9][0-9]*$ ]] || die 2 "--jobs needs a whole number of at least 1, not '$JOBS'"
[[ "$TIMEOUT" =~ ^[1-9][0-9]*$ ]] || die 2 "--timeout needs a whole number of at least 1, not '$TIMEOUT'"
[[ "$REMOTE_DIR" =~ ^[A-Za-z0-9._/-]+$ && "$REMOTE_DIR" != /* ]] \
  || die 2 "--remote-dir must be a plain path relative to the host's \$HOME, not '$REMOTE_DIR'"
for given in "rxode2=$RXODE2_SHA" "rxode2lincmt=$LINCMT_SHA"; do
  [[ "$given" == *= || "${given#*=}" =~ ^[0-9a-fA-F]{7,40}$ ]] \
    || die 2 "--${given%%=*} needs a commit SHA (7 to 40 hex digits), not '${given#*=}'"
done
[[ -f "$GATE_R" ]] || die 2 "$GATE_R is missing"
for tool in ssh tar zstd curl jq; do
  command -v "$tool" >/dev/null || die 2 "$tool is not on PATH"
done

if [[ -z "$RESULTS" ]]; then
  RESULTS="$(git -C "$WORKTREE" rev-parse --path-format=absolute --git-path vignette-results.jsonl 2>/dev/null)" \
    || die 2 "--worktree is not a git worktree; give --results"
fi
[[ -n "$LOG" ]] || LOG="$(dirname "$RESULTS")/vignette-build.log"
if (( ! PREPARE_ONLY )); then
  mkdir -p "$(dirname "$RESULTS")" "$(dirname "$LOG")"
  # Never judge this run by an earlier run's results, or explain it by an earlier run's log.
  rm -f "$RESULTS"
  : > "$LOG"
  LOG_STARTED=1
fi

# Resolve a commit to its full SHA: the r-universe build's RemoteSha when none is given, else the
# abbreviation GitHub expands. A commit that cannot be resolved stops the run: a guessed build is
# the thing the pin exists to prevent.
resolve_sha() {
  local pkg=$1 given=$2 sha
  if [[ -z "$given" ]]; then
    sha="$(curl -fsSL --max-time 30 "$RUNIVERSE/$pkg" | jq -r '.RemoteSha // empty')" \
      || die 3 "cannot read $RUNIVERSE/$pkg to find the $pkg build CI installs; pass --$pkg <sha>"
    [[ "$sha" =~ ^[0-9a-f]{40}$ ]] || die 3 "$RUNIVERSE/$pkg gives no RemoteSha; pass --$pkg <sha>"
  else
    sha="$(curl -fsSL --max-time 30 "https://api.github.com/repos/nlmixr2/$pkg/commits/$given" \
      | jq -r '.sha // empty')" || die 3 "GitHub does not resolve $pkg commit $given"
    [[ "$sha" =~ ^[0-9a-f]{40}$ ]] || die 3 "GitHub does not resolve $pkg commit $given"
  fi
  printf '%s\n' "$sha"
}
RXODE2_SHA="$(resolve_sha rxode2 "$RXODE2_SHA")"
LINCMT_SHA="$(resolve_sha rxode2lincmt "$LINCMT_SHA")"

# Everything below runs on the host as one bash script read from stdin; its arguments travel as
# positional parameters, each quoted for the remote shell.
remote() {
  local script=$1; shift
  local quoted="" a
  for a in "$@"; do quoted+=" $(printf '%q' "$a")"; done
  ssh -o BatchMode=yes -o ServerAliveInterval=60 "$HOST" "bash -s --$quoted" <<<"$script"
}

# On the host: check the image, then build the pinned library unless it is already there.
# Prints the library's path on its last line.
read -r -d '' PREPARE <<'EOS' || true
set -euo pipefail
image=$1 rx=$2 lc=$3 dir=$HOME/$4
image_id="$(docker image inspect --format '{{.Id}}' "$image" 2>/dev/null)" \
  || { echo "image $image is not on $(hostname)" >&2; exit 3; }
image_id=${image_id#sha256:}
lib="$dir/libs/rxode2-${rx:0:12}_lincmt-${lc:0:12}_img-${image_id:0:12}"
mkdir -p "$dir/libs"
exec 9>"$dir/libs/.build.lock"
flock 9
if [[ ! -f "$lib/BUILD-INFO" ]]; then
  echo "--- building rxode2 ${rx:0:12} and rxode2lincmt ${lc:0:12} in $image (once per pair and image) ---" >&2
  stage="$(mktemp -d "$dir/libs/.stage-XXXXXX")"
  trap 'rm -rf "$stage"' EXIT
  mkdir -p "$stage/src" "$stage/lib" "$stage/home"
  for pair in "rxode2lincmt $lc" "rxode2 $rx"; do
    set -- $pair
    mkdir "$stage/src/$1"
    curl -fsSL --max-time 300 "https://codeload.github.com/nlmixr2/$1/tar.gz/$2" \
      | tar -xz -C "$stage/src/$1" --strip-components=1
    # The fields remotes writes for a GitHub install, so the installed copy names its commit.
    sed -i '/^Remote\(Type\|Host\|Username\|Repo\|Ref\|Sha\):/d' "$stage/src/$1/DESCRIPTION"
    printf 'RemoteType: github\nRemoteHost: api.github.com\nRemoteUsername: nlmixr2\nRemoteRepo: %s\nRemoteRef: %s\nRemoteSha: %s\n' \
      "$1" "$2" "$2" >> "$stage/src/$1/DESCRIPTION"
  done
  docker run --rm --user "$(id -u):$(id -g)" -e HOME=/stage/home -e R_LIBS=/stage/lib \
    -e MAKEFLAGS="-j$(nproc)" -v "$stage:/stage" "$image" bash -c '
      set -e
      cd /stage/home
      for p in rxode2lincmt rxode2; do
        R CMD build --no-build-vignettes --no-manual /stage/src/$p
        R CMD INSTALL -l /stage/lib "${p}"_*.tar.gz
      done' > "$stage/build.log" 2>&1 \
    || { tail -n 30 "$stage/build.log" >&2; echo "the pinned rxode2 build failed in $image" >&2; exit 3; }
  for pair in "rxode2lincmt $lc" "rxode2 $rx"; do
    set -- $pair
    got="$(sed -n 's/^RemoteSha: //p' "$stage/lib/$1/DESCRIPTION")"
    [[ "$got" == "$2" ]] || { echo "built $1 records RemoteSha '$got', not $2" >&2; exit 3; }
  done
  rm -rf "$lib"
  mv "$stage/lib" "$lib"
  cp "$stage/build.log" "$lib/.build.log"
  printf 'image\t%s\nimage_id\t%s\nrxode2\t%s\nrxode2lincmt\t%s\nbuilt\t%s\n' \
    "$image" "$image_id" "$rx" "$lc" "$(date -u +%FT%TZ)" > "$lib/BUILD-INFO"
fi
echo "$lib"
EOS

echo "==> Remote vignette gate on $HOST ($IMAGE)"
echo "    rxode2 $RXODE2_SHA, rxode2lincmt $LINCMT_SHA"
LIB="$(remote "$PREPARE" "$IMAGE" "$RXODE2_SHA" "$LINCMT_SHA" "$REMOTE_DIR" | tail -n 1)" \
  || die 3 "could not prepare the pinned rxode2 library on $HOST"
[[ -n "$LIB" ]] || die 3 "could not prepare the pinned rxode2 library on $HOST"
echo "    pinned library: $HOST:$LIB"
if (( PREPARE_ONLY )); then exit 0; fi

RUN_ID="$(date -u +%Y%m%dT%H%M%SZ)-$$"
RUN_DIR="$REMOTE_DIR/runs/$RUN_ID"
CONTAINER="nlmixr2lib-gate-$RUN_ID"

cleanup() {
  # Set before anything ships: a failed transfer or an interrupted run leaves neither a run
  # directory nor a container rendering on the host.
  ssh -o BatchMode=yes "$HOST" "docker rm -f $CONTAINER >/dev/null 2>&1 || true" || true
  if (( ! KEEP )); then
    ssh -o BatchMode=yes "$HOST" "rm -rf $(printf '%q' "$RUN_DIR")" || true
  fi
}
# ssh runs in the background and the script waits for it, because bash runs a trap only once
# the foreground command returns: an INT or TERM would otherwise wait for the whole render
# (well over an hour) and only then clean up. Here it stops ssh, and cleanup stops the container.
SSH_PID=""
interrupted() {
  # The background job is a subshell running ssh: stop ssh as well as the subshell.
  if [[ -n "$SSH_PID" ]]; then
    pkill -TERM -P "$SSH_PID" 2>/dev/null || true
    kill "$SSH_PID" 2>/dev/null || true
  fi
  exit 130
}
trap cleanup EXIT
trap interrupted INT TERM HUP

# The worktree, as on disk, minus git's metadata and any nested worktrees. zstd keeps the
# transfer to a fraction of the tree's size.
t0=$SECONDS
tar -C "$WORKTREE" --exclude=./.git --exclude=./.worktrees --exclude=./.claude/worktrees -cf - . \
  | zstd -q -T0 -3 \
  | ssh -o BatchMode=yes "$HOST" "mkdir -p $(printf '%q' "$RUN_DIR")/tree $(printf '%q' "$RUN_DIR")/home \
      && zstd -q -d | tar -C $(printf '%q' "$RUN_DIR")/tree -xf -" \
  || die 3 "could not ship $WORKTREE to $HOST:$RUN_DIR"
ssh -o BatchMode=yes "$HOST" "cat > $(printf '%q' "$RUN_DIR")/verify_vignettes_parallel.R" < "$GATE_R" \
  || die 3 "could not ship the gate script to $HOST"
echo "    shipped the tree in $(( SECONDS - t0 ))s to $HOST:$RUN_DIR"

read -r -d '' RUN <<'EOS' || true
set -uo pipefail
run=$HOME/$1 lib=$2 image=$3 container=$4 rx=$5 lc=$6 jobs=$7 timeout=$8 only=$9
[[ -n "$jobs" ]] || jobs=$(( $(nproc) > 3 ? $(nproc) - 2 : 1 ))
args=(--worktree /gate/tree --libs /rxlib --expect-sha "rxode2=$rx,rxode2lincmt=$lc"
      --jobs "$jobs" --timeout "$timeout" --results /gate/results.jsonl)
[[ -z "$only" ]] || args+=(--only "$only")
echo "--- $(hostname): $(nproc) cores, $jobs jobs, $(uptime | sed 's/.*load average/load average/') ---"
docker run --rm --init --name "$container" --user "$(id -u):$(id -g)" -e HOME=/gate/home \
  -v "$run:/gate" -v "$lib:/rxlib:ro" "$image" \
  Rscript /gate/verify_vignettes_parallel.R "${args[@]}"
EOS

t0=$SECONDS
rc=0
remote "$RUN" "$RUN_DIR" "$LIB" "$IMAGE" "$CONTAINER" "$RXODE2_SHA" "$LINCMT_SHA" "$JOBS" "$TIMEOUT" "$ONLY" \
  >> "$LOG" 2>&1 < /dev/null &
SSH_PID=$!
wait "$SSH_PID" || rc=$?
SSH_PID=""
grep -E '^\[FAIL|^SUMMARY|^FAILURES|^--- rxode2|^WARNING|^--expect-sha|^--- [a-z0-9.-]+: [0-9]+ cores' "$LOG" || true
echo "    rendered in $(( SECONDS - t0 ))s on $HOST (gate exit $rc)"

# The host answers 44 when the gate recorded nothing, which a lost connection (255) cannot be
# mistaken for. The host holds the only copy, so a fetch that keeps failing leaves it there.
fetched=255
for attempt in 1 2 3; do
  (( attempt == 1 )) || sleep "$FETCH_WAIT"
  fetched=0
  ssh -o BatchMode=yes "$HOST" "f=$(printf '%q' "$RUN_DIR")/results.jsonl; [ -f \"\$f\" ] || exit 44; cat \"\$f\"" \
    > "$RESULTS.part" || fetched=$?
  if (( fetched == 0 || fetched == 44 )); then break; fi
done
case "$fetched" in
  0) mv "$RESULTS.part" "$RESULTS" ;;
  44) rm -f "$RESULTS.part" ;;
  *) rm -f "$RESULTS.part"
     KEEP=1
     die 3 "could not fetch the results (gate exit $rc); they are kept in $HOST:$RUN_DIR" ;;
esac
echo "    results: $RESULTS"
echo "    log:     $LOG"
case "$rc" in
  0|1|2) exit "$rc" ;;
  *) tail -n 5 "$LOG" | sed 's/^/    /' >&2
     die 3 "the gate on $HOST ended with exit $rc (ssh or docker failed, or the container was killed)" ;;
esac
