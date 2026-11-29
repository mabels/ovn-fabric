"""The system dependency resolver: makes packages present and keeps them
current, through the host's package manager (packages.py: apt or dnf,
found when the runtime starts).

    ResolveSystemDepsReq { deps: [...], repositories?, timeout? }
      → ResolveSystemDep { dep, state }   one event per dependency, as it settles
      → ResolveSystemDepsRes { deps: [DepStatus] }

All package work goes through ONE queue drained by ONE worker, so the
package manager never runs twice at a time from here (another one on the
host — unattended-upgrades — is waited for by the manager itself). The
queue carries three kinds of jobs:

- repositories: enable the request's repositories BEFORE any of its
  packages are checked or installed — and refresh the index only when one
  of them is new or changed since the last refresh.
- install: the missing dependencies of a request. The package index is
  refreshed first when it is stale (older than UPDATE_EVERY).
- refresh: the regular maintenance, every UPDATE_EVERY — refresh the
  index, then upgrade every dependency this resolver has made ready (it
  keeps them current, as the old deployer's daily pass did). Only once
  something was requested: with no dependency there is nothing to keep
  current.

Whether a dependency is there, and its version, is the manager's `version`;
the version is reported with `ready`. Every package command is retried
with backoff (RETRIES attempts, 5s doubling up to 300s) — unless the
manager says its failure is permanent (an unknown package): that is not
retried. A manager refuses a whole install for one bad package, so a
failed batch is retried package by package: one bad package only fails
itself.

When the index was last refreshed and when each repository was written
live in one state document (STATE_FILE, PackageState), per manager:

    {"dnf": {"lastRefresh": "2026-11-29T19:11:00+00:00",
             "repos": {"centos-nfv-openvswitch":
                         {"written": "2026-11-29T19:10:58+00:00", "sha256": "…"}}}}

So the index is refreshed only (1) when a requested repository was written
after the last refresh — that includes one written while the host was
offline, whose refresh failed: the next request catches up —, (2) when a
package is missing and the last refresh is older than UPDATE_EVERY, and (3)
by the regular refresh. A host prepared once needs no package server for a
run: nothing is missing, and no repository is new.

A dependency already queued or being installed for another request is not
queued again: both requests wait for the same result. A request's
`timeout` only bounds how long it waits: what has not settled by then is
reported `timeout`, but the install is never killed (interrupting dpkg or
rpm can leave the package database broken) — it finishes in the queue,
and a later request finds the package installed.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import Any

from runtime import command
from runtime.command import Report
from runtime.message import BodySpec, ProtocolError, register_bodies
from runtime.peer import Call
from runtime.service import Service

from .. import generated as g
from .packages import MANAGERS, PackageManager

log = logging.getLogger("fabric.sysdeps")

BODIES = {
    "ResolveSystemDepsReq": BodySpec(g.ResolveSystemDepsReq, "request"),
    "ResolveSystemDep": BodySpec(g.ResolveSystemDep, "event"),
    "ResolveSystemDepsRes": BodySpec(g.ResolveSystemDepsRes, "response"),
}
register_bodies(BODIES)  # clients decode these too

# A package name (Debian's may carry :arch, rpm's capitals and `_`). Anything
# else is refused: the name ends up in the manager's argv, and must never
# look like an option.
_PACKAGE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_+.-]+(:[a-z0-9-]+)?$")

UPDATE_EVERY = 24 * 60 * 60
# After a failed refresh, try again this much later (not at once).
RETRY_REFRESH = 60 * 60
# The package state: per manager, the last index refresh and the
# repositories written (PackageState).
STATE_FILE = "/var/lib/ovn-fabric/packages.json"
# Before STATE_FILE: only the last refresh, one file per manager — read once,
# for a manager the document does not know yet.
LEGACY_STAMP = "/var/lib/ovn-fabric/last-{manager}-update"
RETRIES = 6


def _tail(output: str, lines: int = 5) -> str:
    return "\n".join(output.strip().splitlines()[-lines:])


def _iso(when: float) -> str:
    return datetime.fromtimestamp(when, UTC).isoformat()


def _epoch(text: object) -> float:
    if not isinstance(text, str):
        return 0.0
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return 0.0


def repo_sha256(repo: g.DepRepo) -> str:
    """What a repository is, as the request gives it: a change of any of it
    is a new repository for the index."""
    spec = json.dumps([repo.id, repo.baseurl, repo.gpgkey], separators=(",", ":"))
    return hashlib.sha256(spec.encode()).hexdigest()


class PackageState:
    """The state document (STATE_FILE): per package manager, when its index
    was last refreshed, and when which repository was written. Shared by the
    resolvers; every change is saved at once (written aside, then renamed)."""

    def __init__(self, path: str = STATE_FILE, legacy_stamp: str = LEGACY_STAMP) -> None:
        self._path = path
        self._legacy = legacy_stamp
        self._doc: dict[str, Any] = _read_json(path)
        self._lock = asyncio.Lock()

    def _section(self, manager: str) -> dict[str, Any]:
        section = self._doc.get(manager)
        if not isinstance(section, dict):
            section = {"repos": {}}
            legacy = _read_stamp(self._legacy.format(manager=manager))
            if legacy:
                section["lastRefresh"] = _iso(legacy)
            self._doc[manager] = section
        if not isinstance(section.get("repos"), dict):
            section["repos"] = {}
        return section

    def managers(self) -> list[str]:
        """The managers the document knows."""
        return sorted(name for name, section in self._doc.items() if isinstance(section, dict))

    def repos(self, manager: str) -> list[str]:
        return sorted(self._section(manager)["repos"])

    def last_refresh(self, manager: str) -> float:
        return _epoch(self._section(manager).get("lastRefresh"))

    def refreshed(self, manager: str, when: float) -> None:
        self._section(manager)["lastRefresh"] = _iso(when)

    def repo_written(self, manager: str, repo: str) -> float:
        entry = self._section(manager)["repos"].get(repo)
        return _epoch(entry.get("written")) if isinstance(entry, dict) else 0.0

    def note_repo(self, manager: str, repo: g.DepRepo, when: float) -> bool:
        """Record the repository; True when it is new or changed."""
        sha = repo_sha256(repo)
        repos = self._section(manager)["repos"]
        entry = repos.get(repo.id)
        if isinstance(entry, dict) and entry.get("sha256") == sha:
            return False
        repos[repo.id] = {"written": _iso(when), "sha256": sha}
        return True

    async def save(self) -> None:
        text = json.dumps(self._doc, indent=2, sort_keys=True) + "\n"
        async with self._lock:
            try:
                await asyncio.to_thread(_write_atomic, self._path, text)
            except OSError as exc:
                log.warning("cannot save the package state to %s: %s", self._path, exc)


@dataclasses.dataclass(frozen=True)
class _Repos:
    repos: list[g.DepRepo]
    call: Call
    done: asyncio.Future[tuple[bool, str]]


@dataclasses.dataclass(frozen=True)
class _Install:
    deps: list[str]


@dataclasses.dataclass(frozen=True)
class _Refresh:
    done: asyncio.Event


class SystemDeps:
    """The service: one resolver per package manager, each with its own
    queue and worker. A request goes to the one it names (the host's
    config chose it); a manager without an implementation is refused."""

    def __init__(
        self,
        managers: Sequence[PackageManager],
        *,
        state: str = STATE_FILE,
        legacy_stamp: str = LEGACY_STAMP,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        shared = PackageState(state, legacy_stamp)
        self._resolvers = {
            manager.name: _Resolver(manager, state=shared, sleep=sleep) for manager in managers
        }

    def service(self) -> Service:
        return Service(
            name="sysdeps",
            bodies=BODIES,
            handlers={"ResolveSystemDepsReq": self.resolve},
            run=self.run,
        )

    async def resolve(self, call: Call) -> object:
        req = call.body
        assert isinstance(req, g.ResolveSystemDepsReq)
        resolver = self._resolvers.get(req.packageManager.value)
        if resolver is None:
            known = ", ".join(sorted(self._resolvers))
            raise ProtocolError(
                "bad-request", f"no package manager {req.packageManager.value!r} (known: {known})"
            )
        return await resolver.resolve(call)

    async def run(self) -> None:
        async with asyncio.TaskGroup() as tg:
            for resolver in self._resolvers.values():
                tg.create_task(resolver.run())


class _Resolver:
    """Resolving through one package manager: its queue, its worker, its
    regular refresh."""

    def __init__(
        self,
        packages: PackageManager,
        *,
        state: PackageState,
        sleep: Callable[[float], Awaitable[None]],
    ) -> None:
        self._packages = packages
        self._state = state
        self._sleep = sleep
        self._queue: asyncio.Queue[_Repos | _Install | _Refresh] = asyncio.Queue()
        # Every dependency queued or being installed → its coming status.
        self._pending: dict[str, asyncio.Future[g.DepStatus]] = {}
        # Every dependency queued or being installed → the requests waiting
        # on it: they get the package manager's output of its job.
        self._watchers: dict[str, list[Call]] = {}
        # Every dependency made ready: what the regular refresh upgrades.
        self._known: set[str] = set()
        # Set once something is known: before that there is nothing to refresh.
        self._something_known = asyncio.Event()

    @property
    def _last_update(self) -> float:
        return self._state.last_refresh(self._packages.name)

    # -- the request ---------------------------------------------------------

    async def resolve(self, call: Call) -> object:
        req = call.body
        assert isinstance(req, g.ResolveSystemDepsReq)
        deps = list(dict.fromkeys(req.deps))  # deduplicated, in request order
        bad = [dep for dep in deps if not _PACKAGE.match(dep)]
        if bad:
            raise ProtocolError("bad-request", f"not a package name: {', '.join(bad)}")

        repos = list({repo.id: repo for repo in req.repositories or []}.values())
        if repos:
            await self._ensure_repos(call, repos)

        settled: dict[str, g.DepStatus] = {}
        waiting: dict[str, asyncio.Future[g.DepStatus]] = {}
        missing: list[str] = []
        for dep in deps:
            if dep not in self._pending:
                version = await self._packages.version(dep, report=call.report)
                if version is not None:
                    settled[dep] = self._ready(dep, version)
                    await self._emit(call, settled[dep])
                    continue
            future = self._pending.get(dep)  # it may have been queued meanwhile
            if future is None:
                future = self._pending[dep] = asyncio.get_running_loop().create_future()
                missing.append(dep)
            waiting[dep] = future
            self._watchers.setdefault(dep, []).append(call)
        if missing:
            await call.log("info", f"queued for install: {' '.join(missing)}")
            self._queue.put_nowait(_Install(missing))

        try:
            return await self._wait(call, req, deps, settled, waiting)
        finally:  # done (or timed out): no more package output for this request
            for dep in deps:
                watchers = self._watchers.get(dep, [])
                watchers[:] = [w for w in watchers if w is not call]
                if not watchers:
                    self._watchers.pop(dep, None)

    async def _ensure_repos(self, call: Call, repos: list[g.DepRepo]) -> None:
        """Enable them (and refresh) before any package work; the job is
        serialized with installs through the same queue."""
        done: asyncio.Future[tuple[bool, str]] = asyncio.get_running_loop().create_future()
        self._queue.put_nowait(_Repos(repos, call, done))
        ok, out = await done
        if not ok:
            raise ProtocolError("failed", f"repositories: {_tail(out)}")

    async def _wait(
        self,
        call: Call,
        req: g.ResolveSystemDepsReq,
        deps: list[str],
        settled: dict[str, g.DepStatus],
        waiting: dict[str, asyncio.Future[g.DepStatus]],
    ) -> g.ResolveSystemDepsRes:
        deadline = None if req.timeout is None else time.monotonic() + req.timeout
        while waiting:
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            done, _ = await asyncio.wait(
                set(waiting.values()), timeout=remaining, return_when=asyncio.FIRST_COMPLETED
            )
            if not done:
                break  # the timeout; the futures stay with the queue
            for dep, future in list(waiting.items()):
                if future in done:
                    settled[dep] = future.result()
                    del waiting[dep]
                    await self._emit(call, settled[dep])
        for dep in waiting:
            settled[dep] = g.DepStatus(
                dep=dep,
                state=g.SystemDepState.timeout,
                message=f"not settled within {req.timeout:g}s; the install continues",
            )
            await self._emit(call, settled[dep])
        return g.ResolveSystemDepsRes(
            kind="ResolveSystemDepsRes", deps=[settled[dep] for dep in deps]
        )

    def _ready(self, dep: str, version: str) -> g.DepStatus:
        self._known.add(dep)
        self._something_known.set()
        return g.DepStatus(dep=dep, state=g.SystemDepState.ready, message=version)

    async def _emit(self, call: Call, status: g.DepStatus) -> None:
        await call.emit(
            g.ResolveSystemDep(
                kind="ResolveSystemDep", dep=status.dep, state=status.state, message=status.message
            )
        )

    # -- the long-running part -----------------------------------------------

    async def run(self) -> None:
        async with asyncio.TaskGroup() as tg:
            tg.create_task(self._worker())
            tg.create_task(self._refresher())

    async def _refresher(self) -> None:
        """Queue the regular refresh whenever it is due — but only once a
        dependency has been made ready: with nothing requested there is
        nothing to keep current (an install refreshes stale lists itself)."""
        await self._something_known.wait()
        while True:
            due = self._last_update + UPDATE_EVERY - time.time()
            if due > 0:
                await self._sleep(due)
                continue
            job = _Refresh(asyncio.Event())
            self._queue.put_nowait(job)
            await job.done.wait()
            if self._last_update + UPDATE_EVERY <= time.time():  # it failed
                await self._sleep(RETRY_REFRESH)

    async def _worker(self) -> None:
        """The only place the package manager runs: one job at a time, in
        queue order."""
        while True:
            job = await self._queue.get()
            try:
                if isinstance(job, _Repos):
                    await self._repos(job)
                elif isinstance(job, _Install):
                    await self._install(job.deps)
                else:
                    await self._refresh()
            except asyncio.CancelledError:
                if isinstance(job, _Repos):
                    self._repos_failed(job, "the resolver stopped")
                if isinstance(job, _Install):
                    self._fail(job.deps, "the resolver stopped")
                raise
            except Exception as exc:  # noqa: BLE001 — a job never kills the worker
                log.exception("%s job failed", self._packages.name)
                if isinstance(job, _Repos):
                    self._repos_failed(job, f"{type(exc).__name__}: {exc}")
                if isinstance(job, _Install):
                    self._fail(job.deps, f"{type(exc).__name__}: {exc}")
            finally:
                if isinstance(job, _Refresh):
                    job.done.set()

    async def _repos(self, job: _Repos) -> None:
        """Enable the repositories; refresh the index only for one written
        after the last refresh (new, changed, or written while a refresh
        failed) — otherwise this needs no package server."""
        report = job.call.report
        manager = self._packages.name
        ok, out = await self._packages.ensure_repos(job.repos, report=report)
        if ok:
            now = time.time()
            if any([self._state.note_repo(manager, repo, now) for repo in job.repos]):
                await self._state.save()
            last = self._last_update
            pending = [r.id for r in job.repos if self._state.repo_written(manager, r.id) > last]
            if pending:
                report(
                    "info",
                    f"repositories new or changed since the last index refresh: "
                    f"{', '.join(pending)}: refreshing",
                )
                ok, out = await self._update(report)
            else:
                report("info", "repositories unchanged since the last index refresh")
        if not job.done.done():
            job.done.set_result((ok, out))

    @staticmethod
    def _repos_failed(job: _Repos, message: str) -> None:
        if not job.done.done():
            job.done.set_result((False, message))

    async def _install(self, deps: list[str]) -> None:
        report = self._report_to(deps)
        if time.time() - self._last_update > UPDATE_EVERY:
            await self._update(report)
        ok, out = await self._retry(
            f"{self._packages.name} install",
            lambda: self._packages.install(deps, report=report),
            report,
        )
        outputs = {dep: (ok, out) for dep in deps}
        if not ok and len(deps) > 1:
            # The manager refuses the whole transaction for one bad package: try
            # each on its own, so one only fails itself.
            log.warning("installing %s together failed; one by one", " ".join(deps))
            for dep in deps:
                outputs[dep] = await self._retry(
                    f"{self._packages.name} install {dep}",
                    lambda dep=dep: self._packages.install([dep], report=report),  # type: ignore[misc]
                    report,
                )
        # The check after the install is reported to the waiting requests
        # too; their statuses only go out after it (below).
        results: list[g.DepStatus] = []
        for dep in deps:
            version = await self._packages.version(dep, report=report)
            if version is not None:
                results.append(self._ready(dep, version))
                log.info("%s installed (%s)", dep, version)
            else:
                dep_ok, dep_out = outputs[dep]
                message = (
                    _tail(dep_out)
                    if not dep_ok
                    else f"{self._packages.name} install succeeded but it is not installed"
                )
                results.append(g.DepStatus(dep=dep, state=g.SystemDepState.failed, message=message))
                log.warning("%s not installed: %s", dep, message)
        for status in results:
            self._finish(status.dep, status)

    async def _refresh(self) -> None:
        known = sorted(self._known)
        if not known:
            return
        ok, _ = await self._update(command.nowhere)  # no one waits on it
        if not ok:
            return
        await self._retry(f"{self._packages.name} upgrade", lambda: self._packages.upgrade(known))

    def _report_to(self, deps: list[str]) -> Report:
        """A Report for a job for `deps`: each line goes, in order, to every
        request waiting on one of them — the worker runs outside any
        request, so it fans out itself."""

        def report(level: str, line: str) -> None:
            for call in {call for dep in deps for call in self._watchers.get(dep, [])}:
                call.report(level, line)

        return report

    async def _update(self, report: Report) -> tuple[bool, str]:
        ok, out = await self._retry(
            f"{self._packages.name} refresh",
            lambda: self._packages.refresh(report=report),
            report,
        )
        if ok:
            self._state.refreshed(self._packages.name, time.time())
            await self._state.save()
        return ok, out

    async def _retry(
        self,
        label: str,
        run: Callable[[], Awaitable[tuple[bool, str]]],
        report: Report = command.nowhere,
    ) -> tuple[bool, str]:
        """Run until it succeeds, with backoff. Each failure is reported with
        its output's tail (the command's own lines are debug), so a waiting
        request sees why a command runs again."""
        delay = 5.0
        for attempt in range(1, RETRIES + 1):
            ok, out = await run()
            if ok:
                return ok, out
            if self._packages.permanent(out):  # retrying cannot help
                log.warning("%s failed: %s", label, _tail(out))
                report("warn", f"{label} failed: {_tail(out)}")
                return False, out
            if attempt < RETRIES:
                log.warning(
                    "%s: attempt %d/%d failed; retrying in %gs", label, attempt, RETRIES, delay
                )
                report(
                    "warn",
                    f"{label}: attempt {attempt}/{RETRIES} failed, retrying in {delay:g}s: "
                    f"{_tail(out)}",
                )
                await self._sleep(delay)
                delay = min(delay * 2, 300.0)
        log.error("%s: gave up after %d attempts: %s", label, RETRIES, _tail(out))
        report("warn", f"{label}: gave up after {RETRIES} attempts: {_tail(out)}")
        return False, out

    def _finish(self, dep: str, status: g.DepStatus) -> None:
        future = self._pending.pop(dep, None)
        if future is not None and not future.done():
            future.set_result(status)

    def _fail(self, deps: list[str], message: str) -> None:
        for dep in deps:
            self._finish(dep, g.DepStatus(dep=dep, state=g.SystemDepState.failed, message=message))


def _read_stamp(path: str) -> float:
    try:
        with open(path, encoding="utf-8") as handle:
            return float(handle.read().strip())
    except (OSError, ValueError):
        return 0.0


def _read_json(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as handle:
            doc = json.load(handle)
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _write_atomic(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(tmp, path)


def service() -> Service:
    return SystemDeps(list(MANAGERS.values())).service()
