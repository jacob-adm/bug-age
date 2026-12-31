# SPDX-License-Identifier: MIT OR Apache-2.0
"""Method B: behavioural sweep.

This is the only place bug-age runs tests to date a bug. It does not find bugs: it takes a
regression test written for one already-fixed bug and asks where in history that test starts
failing.

A regression test (overlay) must FAIL on the fix's first parent and PASS on the fix. The
first-parent range [start, fix^] is then bisected for the PASS->FAIL boundary, skipping
UNTESTABLE/FLAKY commits the way `git bisect skip` does, and a bounded sweep around the boundary
checks monotonicity. Nothing is smoothed over: a PASS after a FAIL is reported as non-monotonic,
and a range that fails from its first commit is left-censored.
"""
import hashlib
import os
import sys
from pathlib import Path

from . import __version__
from ._compat import dumps, lines, trim
from .git import GitError, git, revision
from .runner import DEBUG, FAIL, FLAKY, PASS, TIMED_OUT, UNTESTABLE, Docker, Local, PythonDocker, RunnerError, Spec

SKIP_RADIUS = 2      # how far either side of a midpoint to look for a testable commit
SEARCH_REPEATS = 1   # test runs per commit while searching; decisive commits get --repeats


OVERLAY_FAILED = "test build failed (overlay does not compile here)"
BUILD_FAILED = "test build failed (not in the overlay test; see build.log)"


def _build_error(log):
    """The first line of a build log's output that reports an error, else its last line."""
    try:
        output = [line.strip() for line in lines(log.read_text(encoding="utf-8", errors="replace"))[1:] if line.strip()]
    except OSError:
        return "no build log"
    return next((line for line in output if "error" in line.lower()), output[-1] if output else "no output")


class HostError(RuntimeError):
    """The build environment cannot run the sweep: reported as an error, never as a verdict."""


def evaluate(runner, spec, sha, repeats):
    """Stage `sha`, build the overlay test, run it `repeats` times: PASS, FAIL, FLAKY or UNTESTABLE."""
    if repeats < 1:
        raise ValueError("repeats must be at least 1: with none, the test would never run")
    logs = spec.logs / sha[:12]
    steps = []

    def result(outcome, reason, toolchain):
        return {"sha": sha, "outcome": outcome, "reason": reason, "toolchain": toolchain, "steps": steps}
    try:
        toolchain = runner.stage(spec, sha)
    except (RunnerError, GitError, OSError) as e:
        return result(UNTESTABLE, f"stage: {e}", "")

    def step(name, cmd, network):
        try:
            code, seconds = runner.exec(spec, cmd, network, logs / f"{name}.log")
        except (RunnerError, OSError):
            code, seconds = -1, 0.0
        steps.append({"name": name, "cmd": cmd, "exit": code, "seconds": seconds, "network": network})
        return code

    # The profile's dependency fetch, with network; build and test then run offline.
    if runner.fetch_cmd is not None and step("fetch", runner.fetch_cmd, True) != 0:
        return result(UNTESTABLE, "dependency fetch failed", toolchain)
    build = step("build", spec.build, False)
    if build == TIMED_OUT:
        return result(UNTESTABLE, f"test build stopped at the {spec.step_timeout} s step limit", toolchain)
    if build != 0:
        try:
            log = (logs / "build.log").read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            log = ""
        # Line 1 is the logged command, which names the overlay file itself: only the output counts.
        output = lines(log)[1:]
        if build in (126, 127):  # the shell could not find or execute the command: the host, not the commit
            last = next((line for line in reversed(output) if line.strip()), "")
            raise HostError(f"{sha[:10]}: the build command could not run (exit {build}): {last.strip()} "
                            f"(see {logs / 'build.log'})")
        overlay_error = (any(runner.overlay_marker in line for line in output)
                         and not any(m in line for m in runner.env_markers for line in output))
        retried = False
        if not overlay_error:
            # A bucketed toolchain may be too new for this commit: retry once with the exact one.
            fallback = runner.fallback_toolchain(spec, logs / "toolchain-fallback.log")
            if fallback is not None:
                toolchain = fallback
                fetched = runner.fetch_cmd is None or step("fetch_exact", runner.fetch_cmd, True) == 0
                retried = fetched and step("build_exact", spec.build, False) == 0
        if not retried:
            return result(UNTESTABLE, OVERLAY_FAILED if overlay_error else BUILD_FAILED, toolchain)
    exits = [step(f"test_{i}", spec.test, False) for i in range(1, repeats + 1)]
    passed, failed = sum(1 for e in exits if e == 0), sum(1 for e in exits if e != 0)
    # A test stopped at the step limit counts as failing, and the reason says so.
    late = sum(1 for e in exits if e == TIMED_OUT)
    note = f" ({late} stopped at the {spec.step_timeout} s step limit)" if late else ""
    if failed == 0:
        return result(PASS, f"passed {passed}x", toolchain)
    if passed == 0:
        return result(FAIL, f"failed {failed}x{note}", toolchain)
    return result(FLAKY, f"{passed} pass / {failed} fail{note}", toolchain)


class Probe:
    """Evaluates commits of the range by index, each at most once (re-run only to confirm)."""

    def __init__(self, runner, spec, commits):
        self.runner, self.spec, self.commits, self.seen = runner, spec, commits, {}

    def outcome(self, i):
        """Outcome of commit `i`, testing it once if it has not been tested."""
        if i not in self.seen:
            r = evaluate(self.runner, self.spec, self.commits[i], SEARCH_REPEATS)
            print(f"sweep: [{i}] {self.commits[i][:10]} {DEBUG[r['outcome']]} ({r['reason']})", file=sys.stderr)
            self.seen[i] = r
        return self.seen[i]["outcome"]

    def confirm(self, i):
        """Re-test a decisive commit with the full repeats; a description if its outcome changed."""
        before = self.outcome(i)
        if self.spec.repeats <= SEARCH_REPEATS or before == UNTESTABLE:
            return None
        r = evaluate(self.runner, self.spec, self.commits[i], self.spec.repeats)
        print(f"sweep: confirm [{i}] {self.commits[i][:10]} {DEBUG[r['outcome']]} ({r['reason']})", file=sys.stderr)
        self.seen[i] = r
        return None if r["outcome"] == before else f"{self.commits[i][:10]} {DEBUG[before]} -> {DEBUG[r['outcome']]}"

    def testable_near(self, mid, lo, hi):
        """The nearest testable commit to `mid` strictly between lo and hi, within SKIP_RADIUS."""
        for d in range(SKIP_RADIUS + 1):
            for i in (mid - d, mid + d):
                if lo < i < hi:
                    o = self.outcome(i)
                    if o in (PASS, FAIL):
                        return i, o
        return None


def commit_range(spec, fix, start):
    """First-parent commits from `start` (default: the root) to `fix`, oldest first."""
    every = lines(git(spec.repo, ["rev-list", "--first-parent", "--reverse", revision(fix)]))
    if start is None:
        return every
    s = trim(git(spec.repo, ["rev-parse", revision(start)]))
    if s not in every:
        raise RuntimeError(f"start {s} is not on the first-parent chain of {fix}")
    return every[every.index(s):]


def run(runner, spec, fix, start=None, exhaustive=False):
    """Sweep one fix: validate the repro, find the PASS->FAIL boundary, confirm, and classify.

    Bisection tests a sample of commits, so it cannot rule out a failure before the boundary it
    finds: its result is a `boundary`, a lower bound on the age. With `exhaustive`, every commit
    from the frontier to the fix is tested and only then can the verdict be `located`.
    """
    commits = commit_range(spec, fix, start)
    if len(commits) < 2:
        raise RuntimeError("range must contain the fix and at least its first parent")
    f, p = len(commits) - 1, len(commits) - 2
    probe = Probe(runner, spec, commits)
    sweep = {"fix": commits[f], "start": commits[0], "runner": runner.name, "build": spec.build, "test": spec.test,
             "search": "exhaustive" if exhaustive else "bisection",
             "repeats": spec.repeats, "verdict": "", "reason": "", "last_passing": None, "first_failing": None,
             "untestable_between": 0, "non_monotonic": False, "frontier": None, "confirmation": "",
             "range_commits": len(commits), "commits_tested": 0, "results": []}
    of, op = probe.outcome(f), probe.outcome(p)
    # A build that fails at the fix or its parent for a reason other than the overlay says nothing
    # about the repro: the environment is wrong, and that is an error, not a verdict.
    for i, name in ((f, "the fix"), (p, "the fix's parent")):
        if probe.seen[i]["reason"] == BUILD_FAILED:
            log = spec.logs / commits[i][:12] / "build.log"
            raise HostError(f"test build failed at {name} ({commits[i][:10]}), not in the overlay test: "
                            f"{_build_error(log)} (see {log})")
    if of != PASS or op != FAIL:
        sweep["verdict"] = "repro-invalid"
        sweep["reason"] = f"expected FAIL on fix^ and PASS on fix, got {DEBUG[op]} / {DEBUG[of]}"
        return _finish(sweep, probe)
    if exhaustive:
        return _exhaustive(sweep, probe, spec, commits, f, p)
    # Frontier: the first commit where the test builds, assuming build-ability is monotonic.
    if probe.outcome(0) != UNTESTABLE:
        frontier = 0
    else:
        untestable, testable = 0, p
        while testable - untestable > 1:
            mid = (untestable + testable) // 2
            if probe.outcome(mid) == UNTESTABLE:
                untestable = mid
            else:
                testable = mid
        frontier = testable
    sweep["frontier"] = commits[frontier]
    lo, hi = frontier - 1, p
    if probe.outcome(frontier) == PASS:
        lo = frontier
        while hi - lo > 1:
            found = probe.testable_near((lo + hi) // 2, lo, hi)
            if found is None:
                break
            i, o = found
            if o == PASS:
                lo = i
            else:
                hi = i
    else:
        hi = frontier
    # Bounded sweep around the boundary, to see non-monotonic outcomes near it.
    for i in range(max(hi - 2, frontier), min(hi + 2, p) + 1):
        probe.outcome(i)
    decisive = [f, p, hi] + ([lo] if lo >= frontier else [])
    unstable = [c for c in (probe.confirm(i) for i in decisive) if c is not None]
    sweep["confirmation"] = (f"decisive commits confirmed x{spec.repeats}" if not unstable
                             else f"UNSTABLE on confirmation: {'; '.join(unstable)}")
    testable_lo = lo >= frontier
    sweep["first_failing"] = commits[hi]
    sweep["last_passing"] = commits[lo] if testable_lo else None
    sweep["untestable_between"] = hi - lo - 1 if testable_lo else 0
    if testable_lo and hi - lo == 1:
        sweep["verdict"] = "boundary"
        sweep["reason"] = ("adjacent last PASS and first FAIL among the commits tested; bisection does not rule out "
                           "an earlier failure, so the age is a lower bound")
    elif testable_lo:
        sweep["verdict"] = "interval"
        sweep["reason"] = (f"bug introduced within {sweep['untestable_between']} untestable commit(s) "
                           "between last PASS and first FAIL")
    elif frontier == 0:
        sweep["verdict"], sweep["reason"] = "left-censored", "test fails from the first commit of the range"
    else:
        sweep["verdict"] = "censored-by-testability"
        sweep["reason"] = (f"test already fails at {commits[frontier][:10]}, the first commit where it compiles "
                           "(build-ability assumed monotonic)")
    return _finish(sweep, probe)


def _exhaustive(sweep, probe, spec, commits, f, p):
    """Test every commit of the range and classify from what was observed before the first failure.

    Nothing is assumed about commits that were not observed: exact (`located`) only when every
    commit before the first FAIL passed, the one just before it included.
    """
    for i in range(p + 1):
        probe.outcome(i)
    seen = [probe.seen[i]["outcome"] for i in range(p + 1)]
    hi = seen.index(FAIL)                      # the fix's parent fails, so there is one
    passes = [i for i in range(hi) if seen[i] == PASS]
    lo = passes[-1] if passes else -1
    testable = [i for i in range(p + 1) if seen[i] != UNTESTABLE]
    sweep["frontier"] = commits[testable[0]]
    # Commits before the last PASS that could not be tested or were flaky could hide a failure.
    unseen_before = sum(1 for i in range(max(lo, 0)) if seen[i] != PASS)
    decisive = [f, p, hi] + ([lo] if lo >= 0 else [])
    unstable = [c for c in (probe.confirm(i) for i in decisive) if c is not None]
    sweep["confirmation"] = (f"decisive commits confirmed x{spec.repeats}" if not unstable
                             else f"UNSTABLE on confirmation: {'; '.join(unstable)}")
    sweep["first_failing"] = commits[hi]
    sweep["last_passing"] = commits[lo] if lo >= 0 else None
    sweep["untestable_between"] = hi - lo - 1 if lo >= 0 else 0
    if hi == 0:
        sweep["verdict"], sweep["reason"] = "left-censored", "test fails from the first commit of the range"
    elif lo < 0:
        sweep["verdict"] = "censored-by-testability"
        sweep["reason"] = (f"no commit before the first failure at {commits[hi][:10]} passed: every one was untestable "
                           "or flaky, so the bug may be older")
    elif unseen_before:
        sweep["verdict"] = "boundary"
        sweep["reason"] = (f"every commit tested; the last PASS is followed by the first FAIL, but {unseen_before} "
                           "earlier commit(s) could not be tested or were flaky, so an earlier failure is not ruled out "
                           "and the age is a lower bound")
    elif hi - lo == 1:
        sweep["verdict"] = "located"
        sweep["reason"] = "every commit tested; every commit before the first FAIL passed, the one just before it included"
    else:
        sweep["verdict"] = "interval"
        sweep["reason"] = (f"every commit tested; the bug was introduced within the {sweep['untestable_between']} "
                           "untestable or flaky commit(s) between the last PASS and the first FAIL; all earlier commits passed")
    return _finish(sweep, probe)


def _finish(sweep, probe):
    """Results in commit order, the number tested, and whether a PASS follows a FAIL before the fix."""
    ordered = [probe.seen[i] for i in sorted(probe.seen)]
    seq = [r["outcome"] for r in ordered if r["outcome"] in (PASS, FAIL)]
    body = seq[:-1]
    sweep["non_monotonic"] = any(a == FAIL and b == PASS for a, b in zip(body, body[1:]))
    sweep["commits_tested"] = len(probe.seen)
    sweep["results"] = ordered
    return sweep


# ---------------------------------------------------------------- commands

# Default build step per profile: compile (rust) or collect (python) the regression test only, so a
# test that cannot even load at a commit makes that commit UNTESTABLE rather than FAIL.
BUILD = {"rust": "cargo test --no-run",
         "python": "python -m pytest --collect-only -q -p no:cacheprovider tests/bugage_repro_test.py"}
OVERLAY_TEST = {"rust": "bugage_repro.rs", "python": "bugage_repro_test.py"}
# Build output that names a missing dependency rather than an error in the overlay test.
ENV_MARKERS = {"rust": (), "python": ("No module named",)}


def _spec_and_runner(f, tag):
    """The test spec and runner from the sweep/probe flags."""
    from .cli import Failure, UsageError, need
    home = os.environ.get("HOME", "")

    def number(key, default, signed=False):
        # --repeats is unsigned (u32 in 1.x), --bucket may be negative (i64).
        text = f.get(key, default)
        digits = text[1:] if text[:1] in ("+", "-" if signed else "+") else text
        if not (digits.isascii() and digits.isdigit()):
            raise UsageError(f"--{key}: invalid digit found in string")
        return int(text)
    # At least one run: with none, a commit would PASS ("passed 0x") without its test ever running.
    repeats = number("repeats", "3")
    if repeats < 1:
        raise UsageError("--repeats must be at least 1")
    step_timeout = number("step-timeout", "3600")
    if step_timeout < 1:
        raise UsageError("--step-timeout must be at least 1 second")
    profile = f.get("profile", "rust")
    if profile not in BUILD:
        raise UsageError(f"--profile must be one of {', '.join(BUILD)}")
    # Options that only one profile reads are refused for the other, so none is silently ignored.
    only = {"rust": ("image", "time-travel-script", "bucket"), "python": ("install", "test-deps")}
    for other, keys in only.items():
        given = [k for k in keys if k in f]
        if other != profile and given:
            raise UsageError(f"--{given[0]} applies to --profile {other} only")
    try:
        spec = Spec(need(f, "repo"), need(f, "path"), need(f, "overlay"), f.get("build", BUILD[profile]),
                    need(f, "test"), repeats, f.get("scratch", f"{home}/.cache/bug-age"),
                    f.get("logs", f"work/sweep-logs/{tag}"), step_timeout)
    except ValueError as exc:  # an unsafe crate path or overlay entry: refused before any work
        raise UsageError(str(exc)) from None
    kind = f.get("runner", "docker")
    if kind == "local":
        runner = Local(spec)
        for key in ("install", "test-deps"):
            if key in f:
                raise UsageError(f"--{key} needs --runner docker: the local runner uses the host's packages as they are")
        runner.overlay_marker, runner.env_markers = OVERLAY_TEST[profile], ENV_MARKERS[profile]
        return spec, runner
    if kind == "docker" and profile == "python":
        deps = [d.strip() for d in f.get("test-deps", "pytest").split(",") if d.strip()]
        return spec, PythonDocker(f"-{f['namespace']}" if "namespace" in f else "", f.get("install", "."), deps)
    if kind == "docker":
        tt = f.get("time-travel-script", str(Path(__file__).with_name("timetravel.py")))
        return spec, Docker(f.get("image", "bug-age-spike:4"), None if tt == "none" else Path(tt),
                            f"-{f['namespace']}" if "namespace" in f else "", number("bucket", "4", signed=True))
    raise Failure(f"unknown runner '{kind}'")


def _overlay_listing(d):
    """Every overlay file as `relative/path sha256:<hex>`, sorted."""
    out = []
    for dirpath, _, files in os.walk(d):
        for name in files:
            p = Path(dirpath) / name
            out.append(f"{os.path.relpath(p, d).replace(os.sep, '/')} sha256:{hashlib.sha256(p.read_bytes()).hexdigest()}")
    return sorted(out)


def cmd_sweep(f):
    """`sweep`: Method B for one fix, with a receipt recording inputs and tool versions."""
    from .cli import command_line, emit, need, sha256, tool_version, write
    fix = need(f, "fix")
    spec, runner = _spec_and_runner(f, fix[:12])
    search = f.get("search", "bisection")
    if search not in ("bisection", "exhaustive"):
        from .cli import UsageError
        raise UsageError("--search must be bisection or exhaustive")
    try:
        result = run(runner, spec, fix, f.get("start"), exhaustive=search == "exhaustive")
    finally:
        runner.close(spec)
    print(f"sweep: {result['verdict']} — {result['reason']} ({result['commits_tested']} of {result['range_commits']} "
          f"commits tested)", file=sys.stderr)
    report = dumps(result, pretty=True) + "\n"
    versions = {"bug-age": __version__, "git": tool_version("git", ["--version"])}
    if isinstance(runner, PythonDocker):
        versions["docker"] = tool_version("docker", ["version", "--format", "{{.Server.Version}} {{.Server.Arch}}"])
        versions["images"] = dict(sorted(runner.images.items()))
        versions["image_recipe"] = runner.recipe_sha
        versions["uv_exclude_newer"] = "commit time"
    elif result["runner"] == "docker":
        versions["docker"] = tool_version("docker", ["version", "--format", "{{.Server.Version}} {{.Server.Arch}}"])
        versions["image"] = tool_version("docker", ["image", "inspect", f.get("image", "bug-age-spike:4"),
                                                    "--format", "{{.Id}}"])
        # The recipe the image is built from (bug-age dockerfile), so a later run can tell whether it changed.
        versions["image_recipe"] = hashlib.sha256((Path(__file__).parent / "data" / "Dockerfile").read_bytes()).hexdigest()
    receipt = {
        "command": command_line(),
        "inputs": {"repo_head": trim(git(spec.repo, ["rev-parse", "HEAD"])), "fix": result["fix"],
                   "start": result["start"], "overlay_files": _overlay_listing(spec.overlay)},
        "versions": versions,
        "verdict": result["verdict"],
        "report_sha256": sha256(report),
    }
    out = f.get("out")
    if out is not None:
        write(out, report)
        emit(receipt, f"{out}.receipt.json")
    else:
        emit({"report": result, "receipt": receipt}, None)


def cmd_probe(f):
    """`probe`: test each listed commit with the full repeats, without searching."""
    from .cli import emit, need
    commits = [trim(c) for c in need(f, "commits").split(",")]
    spec, runner = _spec_and_runner(f, f"probe-{commits[0][:12]}")
    results = []
    try:
        for c in commits:
            sha = trim(git(spec.repo, ["rev-parse", revision(c)]))
            r = evaluate(runner, spec, sha, spec.repeats)
            print(f"probe: {sha[:10]} {DEBUG[r['outcome']]} ({r['reason']})", file=sys.stderr)
            results.append(r)
    finally:
        runner.close(spec)
    emit({"runner": runner.name, "test": spec.test, "repeats": spec.repeats, "results": results}, f.get("out"))
