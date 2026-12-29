# Parallel vignette validator for the runner-merge-claude-branches skill.
#
# Renders every vignette under vignettes/articles/ in a callr subprocess
# so a single failure does not poison the others. Continues on failure
# and writes a JSON-lines report so the orchestrator can summarise.
#
# Why this lives in the merge skill:
# pkgdown's CI vignette build runs sequentially and ABORTS on the FIRST
# failure. After a 130-branch merge that can leave 14+ latent failures
# undiscovered — each surfaced one at a time across many CI cycles.
# Catching them in one local parallel pass cuts the loop from days to
# minutes and keeps the PR review process short.
#
# Invocation (from the consolidation worktree):
#
#   Rscript .../verify_vignettes_parallel.R \
#     --worktree <abs-worktree-path>        # default: $PWD
#     --jobs <int>                          # default: max(1, parallel::detectCores() - 2)
#     --timeout <secs>                      # per-vignette ceiling; default: 900
#     --rx-threads <int>                    # rxode2 and data.table threads in each worker;
#                                           # default 2, what both give on a 4-vCPU CI
#                                           # runner; 0 leaves each package's own default
#     --results <path>                      # JSONL output, one record per vignette; default:
#                                           # vignette_results-<pid>.jsonl in $TMPDIR (or /tmp).
#                                           # Made absolute before the gate changes directory,
#                                           # and emptied when rendering starts, so no earlier
#                                           # run's records count; a run that renders nothing
#                                           # leaves no file.
#     --full-lib                            # opt OUT of the DESCRIPTION-only library path
#                                           # (see build_description_libpath below); the gate
#                                           # then sees every package installed on the machine,
#                                           # which can hide a missing CI dependency.
#     --only a,b,c                          # restrict to these vignettes (see the note at the
#                                           # call site); unknown names exit 2
#     --skip-install                        # do not install the worktree's package; the
#                                           # workers load whatever copy the library has
#     --libs <path>                         # a library to put first on the path, before the
#                                           # user's (several: separate them with ':'), e.g.
#                                           # one holding the rxode2 build CI renders with
#     --offline                             # do not ask r-universe which rxode2 CI installs
#     --rxode2-api <url|file>               # where to read that build from; default
#                                           # https://nlmixr2.r-universe.dev/api/packages/rxode2
#     --expect-sha <pkg=sha,...>            # the commits the gate must render with, e.g.
#                                           # rxode2=66fa3d07,rxode2lincmt=e2db156d: before
#                                           # anything is installed or rendered, each package
#                                           # the library path resolves must record a RemoteSha
#                                           # starting with that SHA, or the gate exits 2
#
# Each worker renders an article as a render shard of nlmixr2lib's CI does
# (.github/scripts/pkgdown-parallel-build.R, which calls pkgdown::build_article()):
# it installs the package's solve-failure gate when the package has one, and
# fails the article when the gate fired, even if the article caught the error;
# and, as pkgdown does, it sets the seed to 1014 immediately before the render
# (and htmlwidgets' widget-id seed, when htmlwidgets is installed), sets
# options(knitr.graphics.rel_path = FALSE), and evaluates the article in the
# global environment. It renders with rmarkdown's html_document, not pkgdown's
# format and template, and leaves IN_PKGDOWN unset and options(width) as R
# has it. Before
# rendering, the gate prints the rxode2 build the workers load and the one CI
# installs from r-universe, with a WARNING when they differ: rxode2 changes
# which subjects solve and the random-number stream between builds, so a pass
# here on another build may not hold in CI.
#
# The package is installed from the worktree into a private library inside the
# gate's own temporary directory, never into the user's library: an install
# there would swap the package under every other R session on the host, and
# the copy there may be one remotes cannot reinstall over (RemoteType git).
# The workers find it first through their library path and R_LIBS, which a
# process a vignette starts inherits. Each worker renders with its own
# temporary directory as rmarkdown's intermediates directory, so the gate
# writes nothing into the worktree: a concurrent R CMD build of the same
# worktree reads a tree the gate leaves as it found it.
#
# Exit codes:
#   0  all vignettes rendered successfully
#   1  at least one vignette failed, or left no record (its worker died): details on stdout
#      and in --results
#   2  bad args (an unknown flag, a missing, repeated or malformed value) / setup failure
#      (a results file that cannot be written, the install, an unknown --only name, a
#      package that is not the build --expect-sha names)
suppressPackageStartupMessages({
  library(parallel)
  library(callr)
})

args <- commandArgs(trailingOnly = TRUE)
# <gate-args
bad_usage <- function(...) {
  cat(sprintf(...), "\n", sep = "")
  quit(status = 2L, save = "no")
}
VALUE_FLAGS <- c("--worktree", "--jobs", "--timeout", "--rx-threads", "--results", "--only",
                 "--libs", "--rxode2-api", "--expect-sha")
SWITCH_FLAGS <- c("--full-lib", "--skip-install", "--offline")
# Every argument is a flag of the gate; a value flag takes exactly one value, once. A misspelt
# flag or a missing value is a usage error (exit 2), not something R's own error exit (1)
# would report as a vignette that failed.
parse_args <- function(args) {
  values <- list()
  switches <- character()
  i <- 1L
  while (i <= length(args)) {
    flag <- args[[i]]
    if (flag %in% SWITCH_FLAGS) {
      if (flag %in% switches) bad_usage("%s is given more than once", flag)
      switches <- c(switches, flag)
      i <- i + 1L
    } else if (flag %in% VALUE_FLAGS) {
      if (!is.null(values[[flag]])) bad_usage("%s is given more than once", flag)
      if (i == length(args) || args[[i + 1L]] %in% c(VALUE_FLAGS, SWITCH_FLAGS)) {
        bad_usage("missing value for %s", flag)
      }
      values[[flag]] <- args[[i + 1L]]
      i <- i + 2L
    } else {
      bad_usage("unknown argument %s", flag)
    }
  }
  list(values = values, switches = switches)
}
# gate-args>
parsed <- parse_args(args)
get_arg <- function(name, default = NULL) {
  value <- parsed$values[[name]]
  if (is.null(value)) default else value
}
has_flag <- function(name) name %in% parsed$switches
int_arg <- function(name, default, least) {
  raw <- as.character(get_arg(name, default))
  if (!grepl("^[0-9]+$", raw) || as.numeric(raw) < least || as.numeric(raw) > .Machine$integer.max) {
    bad_usage("%s needs a whole number of at least %d, not '%s'", name, least, raw)
  }
  as.integer(raw)
}

WORKTREE <- normalizePath(get_arg("--worktree", getwd()), mustWork = FALSE)
if (!dir.exists(WORKTREE)) bad_usage("--worktree %s is not a directory", WORKTREE)
JOBS     <- int_arg("--jobs", max(1L, parallel::detectCores() - 2L), 1L)
# rxode2 solver threads and data.table threads INSIDE each worker (not the
# number of workers). Both packages default to half the machine's cores, which
# is 2 on the 4-vCPU ubuntu-latest runners CI renders on, and 16 here on 32
# cores: the default of 2 renders as CI does, and keeps --jobs workers at 2
# threads each instead of 16. See the long note in the worker. Pass
# --rx-threads 0 to leave both at their own defaults.
RXTHREADS <- int_arg("--rx-threads", "2", 0L)
if (RXTHREADS < 1L) RXTHREADS <- NULL
TIMEOUT  <- int_arg("--timeout", 900L, 1L)
# One file per run: a fixed path in /tmp would be another user's, or an earlier run's. Absolute
# now, since the setwd() below would make a relative path mean the worktree; made now and
# removed again, so a file that cannot be written stops the gate before anything is rendered
# and a run that renders nothing leaves no file.
RESULTS  <- get_arg("--results", file.path(Sys.getenv("TMPDIR", "/tmp"),
                                           sprintf("vignette_results-%d.jsonl", Sys.getpid())))
if (!suppressWarnings(file.create(RESULTS))) bad_usage("--results %s cannot be written", RESULTS)
RESULTS  <- normalizePath(RESULTS, mustWork = TRUE)  # only an existing file is made absolute
unlink(RESULTS)
SKIP_INSTALL <- has_flag("--skip-install")
# DESCRIPTION-only library path: ON by default. --full-lib opts out.
DESC_LIB <- !has_flag("--full-lib")
OFFLINE <- has_flag("--offline")
RXODE2_API <- get_arg("--rxode2-api", "https://nlmixr2.r-universe.dev/api/packages/rxode2")
LIBS <- get_arg("--libs", "")
EXTRA_LIBS <- strsplit(LIBS, .Platform$path.sep, fixed = TRUE)[[1]]
EXTRA_LIBS <- EXTRA_LIBS[nzchar(EXTRA_LIBS)]
if (nzchar(LIBS) && !length(EXTRA_LIBS)) {
  cat("--libs names no library\n")
  quit(status = 2L, save = "no")
}
not_dirs <- EXTRA_LIBS[!dir.exists(EXTRA_LIBS)]
if (length(not_dirs)) {
  cat(sprintf("--libs names %s, which is not a directory\n", paste(not_dirs, collapse = ", ")))
  quit(status = 2L, save = "no")
}
# Absolute while a relative path still means what the caller meant: the
# setwd() below would make it relative to the worktree.
EXTRA_LIBS <- normalizePath(EXTRA_LIBS, mustWork = TRUE)
# The package under test, whose solve-failure gate the workers install.
PKG <- NA_character_
if (file.exists(file.path(WORKTREE, "DESCRIPTION"))) {
  PKG <- read.dcf(file.path(WORKTREE, "DESCRIPTION"), fields = "Package")[1L, 1L]
}

setwd(WORKTREE)

# --libs goes first, so the install below builds against it, the
# DESCRIPTION-only library links its packages, and the workers load them.
# R CMD INSTALL, a child process, finds packages through R_LIBS.
if (length(EXTRA_LIBS)) {
  .libPaths(c(EXTRA_LIBS, .libPaths()))
  r_libs <- Sys.getenv("R_LIBS")
  Sys.setenv(R_LIBS = paste(c(EXTRA_LIBS, r_libs[nzchar(r_libs)]), collapse = .Platform$path.sep))
  cat(sprintf("--- --libs: %s first on the library path ---\n",
              paste(EXTRA_LIBS, collapse = .Platform$path.sep)))
}

# --expect-sha pins the build: a library that has drifted from the commits the caller asked for
# (an image rebuilt with another rxode2, a --libs that is not the one meant) stops the gate here,
# before a render can report failures that are not real or passes that are not.
parse_expect_sha <- function(spec) {
  if (!nzchar(spec)) return(character())
  pairs <- trimws(strsplit(spec, ",", fixed = TRUE)[[1]])
  ok <- grepl("^[A-Za-z][A-Za-z0-9.]*=[0-9a-fA-F]{7,40}$", pairs)
  if (!length(pairs) || !all(ok)) {
    bad_usage("--expect-sha needs <package>=<sha of 7 to 40 hex digits>[,...], not '%s'", spec)
  }
  stats::setNames(tolower(sub("^[^=]*=", "", pairs)), sub("=.*$", "", pairs))
}
check_expected_builds <- function(expect, libpath) {
  for (pkg in names(expect)) {
    here <- find.package(pkg, lib.loc = libpath, quiet = TRUE)
    if (!length(here)) {
      cat(sprintf("--expect-sha: %s is not on the library path, so it is not build %s\n",
                  pkg, expect[[pkg]]))
      quit(status = 2L, save = "no")
    }
    sha <- read.dcf(file.path(here[[1L]], "DESCRIPTION"), fields = "RemoteSha")[1L, 1L]
    if (is.na(sha) || !startsWith(tolower(sha), expect[[pkg]])) {
      cat(sprintf("--expect-sha: %s at %s is RemoteSha %s, not %s; the library is not the build this gate was asked to render with\n",
                  pkg, normalizePath(here[[1L]]), if (is.na(sha)) "none" else sha, expect[[pkg]]))
      quit(status = 2L, save = "no")
    }
    cat(sprintf("--- --expect-sha: %s is RemoteSha %s, as asked ---\n", pkg, sha))
  }
}
check_expected_builds(parse_expect_sha(get_arg("--expect-sha", "")), .libPaths())

# Everything the gate writes: the private library, the DESCRIPTION-only
# library, the package tarball.
GATE_DIR <- tempfile("vignette-gate-")
dir.create(GATE_DIR, recursive = TRUE)
PRIVATE_LIB <- file.path(GATE_DIR, "lib")
dir.create(PRIVATE_LIB)

# Build the worktree's package into GATE_DIR, then install the tarball into
# PRIVATE_LIB. R CMD build works on a copy of the source, so the worktree is
# not written to. Returns NULL on success, else the failing step's output.
install_private <- function(worktree, gate_dir, lib) {
  r <- file.path(R.home("bin"), "R")
  built <- in_dir(gate_dir, system2(
    r, c("CMD", "build", "--no-build-vignettes", "--no-manual", shQuote(worktree)),
    stdout = TRUE, stderr = TRUE
  ))
  tarball <- list.files(gate_dir, pattern = "\\.tar\\.gz$", full.names = TRUE)
  if (!is.null(attr(built, "status")) || length(tarball) != 1L) {
    return(c("R CMD build failed:", built))
  }
  installed <- system2(
    r, c("CMD", "INSTALL", "-l", shQuote(lib), shQuote(tarball)),
    stdout = TRUE, stderr = TRUE
  )
  if (!is.null(attr(installed, "status"))) {
    return(c("R CMD INSTALL failed:", installed))
  }
  NULL
}

# Evaluate `code` with `dir` as the working directory, then return to the old one.
in_dir <- function(dir, code) {
  old <- setwd(dir)
  on.exit(setwd(old))
  code
}

# ---------------------------------------------------------------------------
# Build a library path containing ONLY what DESCRIPTION declares (plus the
# render harness and the transitive closure of both).
#
# Why: a vignette that uses a package the project does not DECLARE renders
# fine locally -- the developer happens to have it installed -- and then dies
# on the CI runner, which installs only DESCRIPTION's dependencies. That is
# not a hypothetical: pkgdown failed on `Fu_2022_atenolol_qsp` with "there is
# no package called 'units'" AFTER this gate had passed all 1215 vignettes,
# because `units` was present on the dev box and absent in CI. A gate that
# cannot go red for the thing CI goes red for is not a gate.
# ---------------------------------------------------------------------------
build_description_libpath <- function(worktree, gate_dir) {
  descfile <- file.path(worktree, "DESCRIPTION")
  if (!file.exists(descfile)) return(NULL)
  desc <- read.dcf(descfile)
  field <- function(f) {
    if (!f %in% colnames(desc)) return(character())
    v <- desc[1L, f]
    if (is.na(v)) return(character())
    v <- gsub("\\([^)]*\\)", "", v)          # drop version constraints
    v <- trimws(strsplit(v, ",")[[1]])
    setdiff(v[nzchar(v)], "R")
  }
  declared <- unique(unlist(lapply(c("Depends", "Imports", "Suggests", "LinkingTo"), field)))
  pkg      <- desc[1L, "Package"]
  # Build-time tooling: present in CI's pkgdown environment regardless of
  # DESCRIPTION, and required for a vignette to render at all.
  harness  <- c("rmarkdown", "knitr", "callr", "evaluate", "jsonlite",
                "yaml", "xfun", "digest", "htmltools", "processx", "ps")
  wanted   <- unique(c(declared, harness, pkg))

  ip      <- utils::installed.packages()
  present <- intersect(wanted, rownames(ip))
  missing <- setdiff(wanted, rownames(ip))
  deps <- tryCatch(
    unique(unlist(tools::package_dependencies(present, db = ip, recursive = TRUE))),
    error = function(e) character()
  )
  keep <- unique(c(present, deps))
  # base + recommended live in .Library and are always visible; don't relink.
  base_pkgs <- rownames(utils::installed.packages(lib.loc = .Library,
                                                  priority = c("base", "recommended")))
  keep <- setdiff(keep, base_pkgs)

  lib <- file.path(gate_dir, "desc-lib")
  dir.create(lib, recursive = TRUE, showWarnings = FALSE)
  linked <- 0L
  for (p in keep) {
    src <- suppressWarnings(find.package(p, quiet = TRUE))
    if (!length(src)) next
    dest <- file.path(lib, p)
    if (!file.exists(dest) && file.symlink(src[[1L]], dest)) linked <- linked + 1L
  }
  list(libpath = c(lib, .Library), linked = linked,
       declared = length(declared), missing = missing)
}

# One field of a parsed r-universe record, or NA when it is not one string.
api_field <- function(record, name) {
  value <- record[[name]]
  if (is.character(value) && length(value) == 1L && nzchar(value)) value else NA_character_
}

# Print the rxode2 build the workers load and the one CI's render shards
# install from r-universe, and WARN when they differ. r-universe rebuilds
# rxode2 under a fixed version string, so builds are told apart by RemoteSha,
# the commit built; a build without one (CRAN, a local install) matches none.
# `api` is the r-universe package endpoint, or a file holding its response.
report_rxode2_build <- function(libpath, offline, api) {
  here <- find.package("rxode2", lib.loc = libpath, quiet = TRUE)
  if (!length(here)) {
    cat("--- rxode2 is not on the workers' library path; nothing to compare with CI ---\n")
    return(invisible())
  }
  desc <- read.dcf(file.path(here[[1L]], "DESCRIPTION"), fields = c("Version", "RemoteSha"))
  local_sha <- desc[1L, "RemoteSha"]
  cat(sprintf("--- rxode2 the workers load: %s, RemoteSha %s (%s) ---\n",
              desc[1L, "Version"], if (is.na(local_sha)) "none" else local_sha,
              normalizePath(here[[1L]])))
  if (offline) {
    cat("--- rxode2 CI installs: not checked (--offline) ---\n")
    return(invisible())
  }
  old <- options(timeout = 30L)
  on.exit(options(old), add = TRUE)
  ci <- tryCatch(
    jsonlite::fromJSON(paste(readLines(api, warn = FALSE), collapse = "\n")),
    error = function(e) e,
    warning = function(w) w
  )
  if (inherits(ci, "condition") || !is.list(ci)) {
    why <- if (inherits(ci, "condition")) conditionMessage(ci) else "not a JSON object"
    cat(sprintf("WARNING: rxode2: cannot read %s (%s); the build CI renders with is not compared.\n",
                api, why))
    return(invisible())
  }
  ci_sha <- api_field(ci, "RemoteSha")
  cat(sprintf("--- rxode2 CI installs (%s): %s, RemoteSha %s, built %s ---\n",
              api, api_field(ci, "Version"), if (is.na(ci_sha)) "none" else ci_sha,
              api_field(ci, "_created")))
  if (is.na(local_sha) || is.na(ci_sha) || local_sha != ci_sha) {
    cat(sprintf(paste0(
      "WARNING: rxode2 here (RemoteSha %s) is not the r-universe build CI renders with ",
      "(RemoteSha %s), so an article that renders here may still fail in CI. To render ",
      "against CI's build, install it into a library of its own and run the gate again ",
      "with --libs <that library>.\n"),
      if (is.na(local_sha)) "none" else local_sha, if (is.na(ci_sha)) "none" else ci_sha))
  }
  invisible()
}

if (!SKIP_INSTALL) {
  cat(sprintf("--- installing the worktree's package into the gate's private library %s ---\n",
              PRIVATE_LIB))
  failed <- install_private(WORKTREE, GATE_DIR, PRIVATE_LIB)
  if (!is.null(failed)) {
    cat("INSTALL FAILED:", utils::tail(failed, 20L), sep = "\n")
    quit(status = 2L, save = "no")
  }
  # First on the path, so the DESCRIPTION-only library below links this copy.
  .libPaths(c(PRIVATE_LIB, .libPaths()))
}

LIBPATH <- .libPaths()
if (DESC_LIB) {
  info <- build_description_libpath(WORKTREE, GATE_DIR)
  if (is.null(info)) {
    cat("--- no DESCRIPTION found; falling back to the full library path ---\n")
  } else {
    LIBPATH <- info$libpath
    cat(sprintf(paste0("--- DESCRIPTION-only library path: %d packages linked ",
                       "(%d declared in DESCRIPTION + harness + transitive deps) ---\n"),
                info$linked, info$declared))
    if (length(info$missing)) {
      cat(sprintf("    WARNING: declared but NOT installed here: %s\n",
                  paste(info$missing, collapse = ", ")))
    }
    cat("    Vignettes that need an undeclared package will now FAIL here,\n")
    cat("    exactly as they would on the CI runner. Pass --full-lib to opt out.\n")
  }
}

# callr sets the workers' library path but not R_LIBS, which a process a
# vignette starts (an R subprocess, R CMD SHLIB) reads to find packages; the
# user library is left off too, as the DESCRIPTION-only path leaves it off.
WORKER_ENV <- c(
  callr::rcmd_safe_env(),
  R_LIBS = paste(LIBPATH, collapse = .Platform$path.sep),
  R_LIBS_USER = LIBPATH[[1L]]
)

rmds <- sort(list.files(file.path(WORKTREE, "vignettes/articles"),
                        pattern = "\\.Rmd$", full.names = TRUE))

# --only restricts the run to named vignettes (comma-separated, with or without
# the .Rmd suffix). Use it ONLY when the change under test cannot affect the
# rest: the registers are inputs to every render, so a branch that renames or
# retires a canonical, or edits R/conventions.R, still needs the full set. An
# incremental round that merely ADDS models (no removed register lines, no
# modified shared files) is the case this is for. Unknown names are a hard
# error rather than a silent no-op -- a typo must not look like a pass.
ONLY <- get_arg("--only", "")
if (nzchar(ONLY)) {
  want <- trimws(strsplit(ONLY, ",")[[1]])
  want <- sub("\\.Rmd$", "", want[nzchar(want)])
  have <- sub("\\.Rmd$", "", basename(rmds))
  missing <- setdiff(want, have)
  if (length(missing)) {
    cat(sprintf("--only names %d vignette(s) not present under vignettes/articles: %s\n",
                length(missing), paste(missing, collapse = ", ")))
    quit(status = 2L, save = "no")
  }
  rmds <- rmds[have %in% want]
  cat(sprintf("--- --only: restricted to %d of %d vignettes ---\n", length(rmds), length(have)))
}
if (!length(rmds)) {
  cat("no vignettes found under vignettes/articles/; nothing to validate\n")
  quit(status = 0L, save = "no")
}

report_rxode2_build(LIBPATH, OFFLINE, RXODE2_API)

cat(sprintf("--- rendering %d vignettes on %d cores (timeout %ds per vignette) ---\n",
            length(rmds), JOBS, TIMEOUT))
if (!suppressWarnings(file.create(RESULTS))) bad_usage("--results %s cannot be written", RESULTS)

render_one <- function(rmd) {
  t0 <- Sys.time()
  out <- tryCatch({
    callr::r(
      function(rmd, rxthreads, pkg, label) {
        suppressPackageStartupMessages({
          library(nlmixr2lib)
          library(rxode2)
        })
        # PIN THE THREAD COUNT. rxSetSeed() makes an rxode2 simulation
        # reproducible only for a GIVEN number of threads: the parallel RNG
        # streams are partitioned per thread, so the same seed on a different
        # thread count draws different numbers. A dev box solving on 16 threads
        # and a CI runner on 2 therefore produce different simulated cohorts
        # from identical source, and any vignette whose stopifnot() is tight
        # enough will pass here and fail there.
        #
        # That is not hypothetical: on the 2026-08-31 consolidation this gate
        # reported 1680/1682 green and CI then failed four vignettes
        # (Bardhi_2026_ampicillin_foal, Chatterjee_2016_pembrolizumab,
        # Lin_2024_adverseEvent_markov, Riccobene_2017_ceftaroline) on their own
        # assertions. All four pass at 16 threads and fail at 1, 2 and 4. A gate
        # that runs at the dev box's default thread count cannot see the class
        # of bug CI trips on, so pin low and match the runner.
        if (!is.null(rxthreads) && exists("setRxThreads", asNamespace("rxode2"))) {
          try(rxode2::setRxThreads(as.integer(rxthreads)), silent = TRUE)
        }
        # data.table, which rxode2 and the vignettes use, takes half the
        # cores too; at its default every worker would run 16 threads.
        if (!is.null(rxthreads) && requireNamespace("data.table", quietly = TRUE)) {
          data.table::setDTthreads(as.integer(rxthreads))
        }
        # FORCE error = FALSE. knitr's default renders a chunk error inline and
        # returns success, so a broken vignette silently "passes" -- the exact
        # false negative that shipped latent-broken vignettes to main before.
        knitr::opts_chunk$set(error = FALSE)
        # From here on this copies launch_one() in nlmixr2lib's
        # .github/scripts/pkgdown-parallel-build.R, CI's render shard, and
        # pkgdown:::rmarkdown_render_with_seed(), which build_article() calls:
        # the solve-failure gate, the seed, htmlwidgets' widget-id seed,
        # knitr.graphics.rel_path and the global environment. It does not copy
        # pkgdown's own HTML format and template, its IN_PKGDOWN variable or
        # its options(width) from code.width. The solve-failure gate
        # (nlmixr2lib's R/solveFailureGate.R) traces rxode2's solve and stops
        # it when a subject could not be solved, where rxode2 itself only
        # warns and returns NA rows.
        ns <- if (!is.na(pkg)) asNamespace(pkg)
        gated <- !is.null(ns) && exists(".installSolveFailureGate", envir = ns, inherits = FALSE)
        if (gated) get(".installSolveFailureGate", envir = ns)(label)
        # The render below evaluates the article in globalenv(), so every
        # function it defines at top level shadows a bare call to a function of
        # the same name from here on, and fourteen articles define their own
        # get(). The gate's reader is resolved now, while the environment is
        # still the worker's own.
        gateFired <- if (gated) get(".solveFailureGateFired", envir = ns) else NULL
        outfile <- tempfile(fileext = ".html")
        # pkgdown's seed, set immediately before the render; and its
        # environment, which in a fresh worker holds nothing yet. As in
        # pkgdown, setWidgetIdSeed() seeds the widget ids and then puts back
        # the global random-number state, so the article draws from seed 1014.
        # The worker's own temporary directory takes the knitted markdown and
        # the figures, which would otherwise land beside the Rmd.
        set.seed(1014L)
        if (requireNamespace("htmlwidgets", quietly = TRUE)) {
          htmlwidgets::setWidgetIdSeed(1014L)
        }
        options(knitr.graphics.rel_path = FALSE)
        failed <- tryCatch({
          rmarkdown::render(rmd, output_file = outfile,
                            output_format = "html_document",
                            intermediates_dir = tempdir(),
                            quiet = TRUE, envir = globalenv())
          NULL
        }, error = function(e) conditionMessage(e))
        # The article may have caught the gate's error (try(), tryCatch(), a
        # chunk with error = TRUE) and rendered on; it fails all the same,
        # and the message leads with the gate's, which names the subjects.
        # <worker-post-render: the article has run in globalenv() by now, so
        # every call here names its package; see gateFired above.
        fired <- if (base::is.null(gateFired)) base::character() else gateFired()
        if (base::length(fired)) {
          msg <- fired[[1L]]
          if (!base::is.null(failed) && !base::identical(failed, msg)) {
            msg <- base::paste0(msg, "\n", failed)
          }
          return(base::list(ok = FALSE, msg = msg, outfile = NA_character_))
        }
        if (!base::is.null(failed)) {
          return(base::list(ok = FALSE, msg = failed, outfile = NA_character_))
        }
        base::list(ok = TRUE, msg = "", outfile = outfile)
        # worker-post-render>
      },
      args = list(
        rmd = rmd,
        rxthreads = RXTHREADS,
        pkg = PKG,
        # The name pkgdown gives the article, which CI's gate message names.
        label = paste0("articles/", sub("\\.Rmd$", "", basename(rmd)))
      ),
      libpath = LIBPATH,
      env = WORKER_ENV,
      timeout = TIMEOUT,
      show = FALSE
    )
  }, error = function(e) {
    list(ok = FALSE, msg = conditionMessage(e), outfile = NA_character_)
  })
  dt <- as.numeric(difftime(Sys.time(), t0, units = "secs"))
  out$file <- basename(rmd)
  out$secs <- dt
  # ONE write() call. `cat(json, "\n", ...)` emits the JSON and the newline as
  # two separate writes, so a second forked worker can append its record between
  # them -- producing `...}{"ok":true,...` on one line, which the per-line
  # fromJSON() below then rejects with "trailing garbage", failing the gate
  # after every vignette rendered fine. Observed 2026-08-20: 1516/1516 rendered
  # OK, gate exited non-zero. Pasting the newline in first makes it a single
  # O_APPEND write, which Linux serialises between processes.
  cat(paste0(jsonlite::toJSON(out, auto_unbox = TRUE), "\n"),
      file = RESULTS, append = TRUE)
  if (out$ok) {
    cat(sprintf("[OK   %5.1fs] %s\n", dt, out$file))
  } else {
    cat(sprintf("[FAIL %5.1fs] %s  --  %s\n",
                dt, out$file, substr(out$msg, 1, 200)))
  }
  invisible(out)
}

invisible(mclapply(rmds, render_one, mc.cores = JOBS, mc.preschedule = FALSE))

# <gate-results
# A record is one JSON object on one line. A line that does not parse as one is split where
# two records ran together (a torn append), and a piece that still does not parse is a failed
# record, never a crash: the line is tried whole first, since "}{" can also be inside a
# message (LaTeX, a glue template).
parse_record <- function(text) {
  tryCatch(
    jsonlite::fromJSON(text),
    error = function(e) {
      list(ok = FALSE, file = NA_character_,
           msg = sprintf("unreadable record: %s", substr(text, 1, 200)))
    }
  )
}
parse_line <- function(line) {
  whole <- tryCatch(list(jsonlite::fromJSON(line)), error = function(e) NULL)
  if (!is.null(whole)) return(whole)
  parts <- strsplit(gsub("\\}\\{", "}\n{", line), "\n", fixed = TRUE)[[1]]
  lapply(parts[nzchar(parts)], parse_record)
}
read_results <- function(path) {
  lines <- readLines(path, warn = FALSE)
  lines <- lines[nzchar(trimws(lines))]
  do.call(c, c(list(list()), lapply(lines, parse_line)))
}
# The vignettes that left no record: a worker killed before it wrote one (an out-of-memory
# kill, an error outside the render's own handler) has nothing to report, and counting only
# the records there are would pass it.
unrecorded <- function(res, expected) {
  recorded <- vapply(res, function(x) {
    if (is.null(x$file) || is.na(x$file)) NA_character_ else as.character(x$file)
  }, character(1L))
  setdiff(expected, recorded)
}
# gate-results>
res <- read_results(RESULTS)
missing_records <- unrecorded(res, basename(rmds))
ok_n   <- sum(vapply(res, function(x) isTRUE(x$ok), logical(1L)))
fail_n <- length(res) - ok_n
cat(sprintf("\nSUMMARY: %d ok / %d failed / %d total\n", ok_n, fail_n, length(res)))
if (length(missing_records)) {
  cat(sprintf("%d of %d vignettes left no result\n", length(missing_records), length(rmds)))
}
if (fail_n > 0L || length(missing_records)) {
  cat("\nFAILURES:\n")
  for (r in res) if (!isTRUE(r$ok)) {
    cat(sprintf("  - %s\n      %s\n",
                r$file, substr(r$msg, 1, 400)))
  }
  for (f in missing_records) {
    cat(sprintf("  - %s\n      no result: its worker ended without writing one\n", f))
  }
  quit(status = 1L, save = "no")
}
quit(status = 0L, save = "no")
