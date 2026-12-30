# Copyright (C) 2026 Scientific Computing and Imaging Institute, University of Utah
# SPDX-License-Identifier: GPL-3.0-only
"""Change owners with Starfish jobs. Each job runs our own walk.py --batch on the agents.

Nothing here believes a job because it says "done": what counts is how many entries it did and how many it did not.
Starting a job and waiting for it are separate commands, so a lost connection never leaves a run without an answer.
"""
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .starfish import AT_ONCE, TOO_LONG, StarfishError, fits, no_folders, selection
from .walk import TOO_NEW
from .words import plural, progress

FIRST = 100          # entries in the small job that has to succeed before the rest starts
LOST = 10            # how many times in a row Starfish may fail to answer before we stop asking
EXPLAIN = {"db_entry_out_of_sync": "changed since the catalog was made", "entry_removed": "removed since the catalog "
           "was made", "no_output": "refused, see the reasons"}
NORMAL = {"db_entry_out_of_sync", "entry_removed"}     # people use their files. Try again after the next scan
CHECKED = "Starfish checked first: "     # its reasons for not giving an entry to our script at all
NO_ANSWER = "no answer for"
LOG_WAIT = 30            # seconds until the last lines of a log are there. A real one took 5
HINTS = {"can't open file": "that agent can't see --agent-dir: use a shared directory or --agent-hosts",
         "Operation not permitted": "is there root squash on that agent's mount?",
         "Permission denied": "is there root squash on that agent's mount?",
         "ctime changed": "normal for a file with several names: it is done after the first one, and then Starfish "
                          "refuses the others. Prove it with a new dry run after the next scan, or with verify paths",
         "Disk quota exceeded": "the new owner is over quota: raise it and run this again"}


def parts(pairs, ids, at_once=AT_ONCE):
    """[(filters, entries)]: first everything on an old uid, then what is only on an old gid. No entry is in two."""
    found = {k: sorted({p[k] for p in pairs} & set(ids.get(k, ()))) for k in ("uid", "gid")}
    result = []
    for kind, without in (("uid", []), ("gid", found["uid"])):
        rest = [p for p in pairs if p["uid"] not in without]
        for n in range(0, len(found[kind]), at_once):
            part = found[kind][n:n + at_once]
            entries = sum(p["entries"] for p in rest if p[kind] in part)
            if entries:
                result.append(([x for i in part for x in (f"--{kind}", str(i))]
                               + [x for i in without for x in ("--not", "--uid", str(i))], entries))
    return result


class Jobs:
    """The jobs of one run."""

    def __init__(self, sf, config, run, on_job):
        self.sf, self.config, self.run, self.on_job = sf, config, run, on_job
        self.stop = threading.Event()
        self.workers = dict(w.rsplit("=", 1) for w in config.volume_workers or [])
        folder = f"{config.agent_dir.rstrip('/')}/{run}"
        self.command = f"{config.python} -I {folder}/idremap-walk.py --batch {folder}/job.json"

    def run_all(self, counted, ids, skips, ages, now):
        """`counted` is what count_all() found with the same ids, skips, ages and now. Adds jobs, done, failed and
        problems to each volume. One job at a time on a volume, volumes side by side."""
        with ThreadPoolExecutor(max(1, len(counted))) as pool:
            running = [pool.submit(self._volume, v, r, ids,
                                   [*selection(skips.get(v, []), ages, now), *no_folders(ages)])
                       for v, r in counted.items()]
            try:
                for r in running:
                    r.result()
            except KeyboardInterrupt:
                self.stop.set()
                print("interrupted: jobs that are running go on in Starfish", file=sys.stderr)
                for r in running:
                    r.result()

    def _volume(self, volume, r, ids, select):
        name = f"idremap-{self.run}-{re.sub(r'[^A-Za-z0-9_.-]', '_', volume)}"
        worked, small, r["too_new"] = False, None, 0
        try:
            todo = parts(r["pairs"], ids)
            # The last part has to name every old uid. Better to know that before the first one was changed.
            if self.sf.host and not all(fits([self.command, *filters, *select, "x" * 1000], self.config.sf_via) for filters, _ in todo):
                raise StarfishError(TOO_LONG.format(self.sf.host))
            for filters, entries in todo:
                sizes = [FIRST, None] if entries > FIRST and not worked else [None]
                for limit in sizes:
                    job = self._job(volume, name, [*filters, *select], limit, {j["id"] for j in r["jobs"]})
                    r["jobs"].append(job)
                    if limit is None and len(sizes) > 1:    # the full job tried what failed in the small one again
                        r["failed"] -= small["failed"]
                        r["too_new"] -= small.get("too_new", 0)
                    small = job
                    r["failed"] += job["failed"]
                    r["too_new"] += job.get("too_new", 0)
                    self.on_job(volume, job)
                    worked = worked or job["done"] > 0
                    if not job["ok"]:
                        r["problems"] += job["problems"]
                    elif not job["done"] and not job.get("too_new"):
                        r["problems"].append(f"job {job['id']} found nothing to work on, though the catalog had "
                                             f"{plural(entries, 'entry', 'entries')} for it")
                    if job["refused"]:
                        r["problems"].append(f"a first job with {limit} entries did not work, so the rest was not "
                                             "started" if limit else "nothing more was started on this volume")
                        return
        except StarfishError as e:
            r["problems"].append(str(e))
        finally:
            # Starfish hands a skipped directory itself to the script, which leaves it alone.
            r["done"] = max(0, sum(j["done"] for j in r["jobs"]) - r["left_alone"])
            if r["entries"] and not r["done"] and not r["too_new"] and not r["problems"]:
                r["problems"].append("the jobs found nothing to work on")
            r["complete"] = not r["problems"]

    def _job(self, volume, name, select, limit, earlier):
        if self.stop.is_set():
            raise StarfishError("interrupted before everything was started")
        workers = self.workers.get(volume) or self.config.workers_per_agent
        # One name for all jobs of a run on this volume, and "never": the first small job changed its entries, and
        # Starfish would refuse those as out of sync if the next job tried them again.
        command = ["job", "start", "--yes", "--no-prescan", "--paths-via-stdin", "--no-post-verification",
                   "--job-name", name, "--rerun-trigger", "never", "--batch-size-bytes", "500G",
                   "--batch-size-entries", str(self.config.batch_size), "--agent-fail-fast",
                   "--agent-fail-fast-threshold", "99", "--agent-fail-fast-min-batches", "10",
                   *(["--workers-per-agent", str(workers)] if workers else []),
                   *(["--limit", str(limit)] if limit else []), self.command, f"{volume}:", *select]
        refused = None
        try:
            self.sf.ask(*command)
        except StarfishError as e:
            refused = e              # it may have started all the same, if only the answer got lost
        if not refused:
            progress(f"{volume}: started {name}{f' with the first {limit}' if limit else ''}")
        return self._wait(volume, name, earlier, refused)

    def _wait(self, volume, name, earlier, refused):
        lost, seen = 0, None
        while True:
            try:
                new = [j for j in self.sf.ask_list("job", "list", "--name", name)
                       if j.get("name") == name and j.get("id") not in earlier]
                if new:
                    seen, lost = max(new, key=lambda j: j["id"]), 0
                    state, counts = seen["state"], seen["current_incarnation"]
                    if state["is_final"]:
                        return self._result(name, seen, state, counts)
                    progress(f"{volume}: {state['name']}, {counts['fs_entries_done'] or 0:,} done")
                else:
                    lost += 1
                    if refused and lost > 1:
                        raise _NotStarted(f"the job did not start: {refused}")
                    if lost > LOST:
                        raise _NotStarted(f"Starfish does not know the job {name}, look for it before trying again")
            except _NotStarted:
                raise
            except (StarfishError, KeyError, TypeError) as e:
                lost += 1
                if lost > LOST:
                    raise StarfishError(f"lost track of job {name}, which may still be running: {e}") from None
            if self.stop.wait(self.config.poll):
                raise StarfishError(f"interrupted, and job {name} may still be running")

    def _result(self, name, job, state, counts):
        done, total = counts["fs_entries_done"] or 0, counts["fs_entries_total"] or 0
        failed = counts["fs_entries_failed"] or 0
        never_tried = max(0, total - done - failed)          # a job that was stopped doesn't count them as failed
        result = {"id": job["id"], "name": name, "state": state["name"], "done": done, "failed": failed,
                  "errors": counts.get("fs_entries_error_stats") or {}, "reasons": {}, "problems": [], "too_new": 0}
        problems, unread = result["problems"], None
        if failed or never_tried or not state["is_successful"]:
            try:
                issues, all_there = self._issues(job["id"], result["errors"].get("no_output", 0))
                result["reasons"] = reasons(issues)
                self._too_new(result, issues)
                if not all_there:
                    unread = "its log may be incomplete: it doesn't explain every entry without an answer"
            except StarfishError as e:
                unread = f"can't read the reasons: {e}"
        failed = result["failed"] = result["failed"] + never_tried
        # Starfish also says "failed" when no entry got an answer, and leaving all of them was right.
        ended_well = state["is_successful"] or state["name"] == "failed" and result["too_new"] == total > 0
        if not ended_well:
            problems.append(f"job {job['id']} ended as {state['name']}")
        if failed:
            why = [EXPLAIN.get(e, e) for e in result["errors"]]
            why += [f"{plural(never_tried, 'was', 'were')} never tried"] if never_tried else []
            problems.append(f"job {job['id']}: {failed:,} failed" + (f" ({'; '.join(why)})" if why else ""))
        if problems:
            problems += [unread] if unread else []
            for why, example in list(result["reasons"].items())[:5]:
                problems.append(explain(why, example))
        result["ok"] = not problems
        # Starfish's own check is judged by its error counts, not its words. No counts at all is not normal.
        result["refused"] = bool(not ended_well or set(result["errors"]) - NORMAL
                                 or failed and not result["errors"]
                                 or any(not why.startswith(CHECKED) for why in result["reasons"]))
        return result

    def _issues(self, number, unanswered):
        """(what the log of a job says, is that enough to judge it). The lines of an agent can come some seconds after
        the job is over. Our script says how many entries it gave no answer for, so ask again until that explains all
        that Starfish counted, or until there is another reason."""
        until = time.monotonic() + LOG_WAIT
        while True:
            issues = self.sf.ask_list("job", "issues", str(number))
            if sum(_counted(issues).values()) >= unanswered or any(
                    why != TOO_NEW and not why.startswith((NO_ANSWER, CHECKED)) for why in reasons(issues)):
                return issues, True
            if time.monotonic() > until or self.stop.wait(min(5, self.config.poll)):
                return issues, False

    @staticmethod
    def _too_new(result, issues):
        """Take out the entries that our script left because of their age. Starfish only says that they have no answer,
        and our script how many it left. Starfish tries an entry twice, so both count it twice. Only if they agree, and
        our script had no other reason."""
        errors, counted = result["errors"], _counted(issues)
        left = counted.get(TOO_NEW, 0)
        if left and left == errors.get("no_output") and len(counted) == 1:
            # Rounded down: next to other errors at least one entry stays a failure.
            result["too_new"] = result["failed"] * left // sum(errors.values())
            result["failed"] -= result["too_new"]
            result["errors"] = {e: n for e, n in errors.items() if e != "no_output"}
            result["reasons"] = {why: example for why, example in result["reasons"].items()
                                 if why != TOO_NEW and not why.startswith(NO_ANSWER)}


class _NotStarted(StarfishError):
    pass


def explain(why, example):
    hint = next((f" ({h})" for text, h in HINTS.items() if text in why), "")
    return (why + hint + (f", for example {example}" if example else "")).replace("\n", "\\n")


def _text(issue):
    return str(issue.get("error_message") or issue.get("msg") or "").strip()


def _counted(issues):
    """{reason: how many entries our script gave no answer for because of it}"""
    found = {}
    for m in (re.fullmatch(r"idremap: (\d+) (.+)", _text(i), re.DOTALL) for i in issues):
        if m:
            found[m[2]] = found.get(m[2], 0) + int(m[1])
    return found


def reasons(issues):
    """{reason: an example}. Lines from our script look like "idremap: REASON: PATH"."""
    found = {}
    for issue in issues:
        text = _text(issue)
        m = re.fullmatch(r"idremap: (.+?): (/.*)", text, re.DOTALL)
        if m:
            found.setdefault(m[1], m[2])
            continue
        m = re.fullmatch(r'path="(.*)" pre-verification: (.+?)(?: from \S+ to \S+)?', text, re.DOTALL)
        if m:
            found.setdefault(CHECKED + m[2], m[1])
            continue
        m = re.match(r"Command did not return result for (\d+) paths?\b[^\[]*(?:\['([^']+)')?", text)
        if m:
            found.setdefault(f"{NO_ANSWER} {plural(int(m[1]), 'path')}", m[2] or "")
        elif text and not text.startswith("idremap: "):
            found.setdefault(text.splitlines()[-1][:200], issue.get("path") or "")
    return found
