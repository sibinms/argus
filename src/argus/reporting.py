"""Optional private run records. Never serialise prompts, diffs, free-form replies or errors."""

from __future__ import annotations

from asyncio import CancelledError
import json
import logging
import os
import re
import tempfile
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from time import monotonic
from uuid import uuid4

from argus.config import BUILTIN_LENSES

log = logging.getLogger(__name__)
_lens_names: ContextVar[dict[int, str]] = ContextVar("lens_names", default={})
_run: ContextVar[dict | None] = ContextVar("report", default=None)
_step: ContextVar[dict | None] = ContextVar("step", default=None)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _label(value: object) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/+-]{0,127}", value):
        if "//" not in value and not re.search(r"(?i)(sk-|ghp_|github_pat_|bearer|token=)", value):
            return value
    return None


def _save() -> None:
    run = _run.get()
    if not run or "repo" not in run:
        return
    try:
        directory = Path(os.environ["ARGUS_REPORT_DIR"])
        with tempfile.NamedTemporaryFile(dir=directory, mode="w", delete=False) as pending:
            json.dump(run, pending)
        os.replace(pending.name, directory / (run["id"] + ".json"))
    except (OSError, ValueError, TypeError, KeyError):
        log.warning("Argus could not save run evidence")


def capture(command):
    @wraps(command)
    def wrapped(*args, **kwargs):
        if not kwargs.get("github") or not os.path.isabs(os.getenv("ARGUS_REPORT_DIR", "")):
            return command(*args, **kwargs)
        run = dict(version=1, id=uuid4().hex, started=_now(), status="running", steps=[])
        # The scheduler can assign an independent correlation key before
        # launching the command. Keep a unique file even on a retried job.
        key = os.getenv("ARGUS_ATTEMPT_KEY", "")
        if re.fullmatch(r"[0-9a-f]{32}", key):
            run["attemptKey"] = key
        token = _run.set(run)
        names_token = _lens_names.set({})
        try:
            return command(*args, **kwargs)
        except BaseException as exc:
            if _reason(exc) == "cancelled":
                run.update(reason="cancelled")
                if "review" not in run:
                    run.update(status="cancelled")
                raise
            if "review" not in run:
                run["status"] = "failed"
            reasons = {s.get("reason") for s in run["steps"] if s["kind"] == "ai"}
            if len(reasons) == 1 and None not in reasons:
                run["allFailed"] = True
                run.setdefault("reason", reasons.pop())
            run["reason"] = run.get("reason") or _reason(exc)
            raise
        finally:
            run["finished"] = _now()
            _save()
            _lens_names.reset(names_token)
            _run.reset(token)

    return wrapped


def _observation(hook):
    """An unexpected response shape must not change the result of a review."""

    @wraps(hook)
    def safely(*args, **kwargs):
        run = _run.get()
        if run is None:
            return
        try:
            hook(*args, **kwargs)
        except Exception:
            run["incomplete"] = True
            log.warning("Argus could not record part of the review")

    return safely


@_observation
def identify(repo: str, pr: int, models) -> None:
    run = _run.get()
    if run is not None and re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        run.update(repo=repo, pr=pr, model=_label(models.lens), curator=_label(models.curator))
        job = os.getenv("GITHUB_RUN_ID", "")
        attempt = os.getenv("GITHUB_RUN_ATTEMPT", "")
        if job.isdigit() and attempt.isdigit() and os.getenv("GITHUB_REPOSITORY") == repo:
            run["job"] = f"https://github.com/{repo}/actions/runs/{job}/attempts/{attempt}"
        _save()


def update(**fields) -> None:
    run = _run.get()
    if run is not None:
        run.update(fields)


def _data(item) -> dict:
    # PyGithub's raw_data can do I/O on an incomplete object. Never trigger a fetch.
    if getattr(item, "completed", True) is False:
        data = getattr(item, "_rawData", None)
    else:
        data = getattr(item, "raw_data", None)
    return data if isinstance(data, dict) else {}


@_observation
def scope(pr, since, files, paths, patches, contents, truncated) -> None:
    if _run.get() is None:
        return
    update(
        revision=pr.head.sha,
        scope=dict(
            mode="incremental" if since else "full",
            base=since or pr.base.sha,
            expected=None if since else _data(pr).get("changed_files"),
            observed=len(files),
            excluded=len(files) - len(paths),
            included=sum(bool(patch) for patch in patches),
            truncated=truncated,
            limited=len(paths) - sum(bool(f.content) and not f.truncated for f in contents),
        ),
    )


def _name(kind: str, name: str) -> str:
    return "custom" if kind == "ai" and name not in BUILTIN_LENSES else name


def manifest(lenses, checks, configured) -> None:
    if _run.get() is not None:
        expected = ["rule:" + name for name, _ in checks]
        # Two project checks can have the same file name. Label by configuration
        # order before the workers start, never by their order of completion.
        custom = 0
        names = {}
        for index, lens in enumerate(lenses):
            label = _name("ai", lens.name)
            if label == "custom" or (
                index < len(configured) and isinstance(configured[index], dict)
            ):
                custom += 1
                label = f"custom-{custom}"
            names[id(lens)] = label
            expected.append("ai:" + label)
        _lens_names.set(names)
        update(expected=expected)
        _save()


def _reason(exc: BaseException) -> str:
    if isinstance(exc, (KeyboardInterrupt, CancelledError)):
        return "cancelled"
    if isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower():
        return "timeout"
    if getattr(exc, "status_code", None) == 402:
        return "credits"
    return "error"


def annotate(**fields) -> None:
    step = _step.get()
    if step is not None:
        step.update(fields)


def mark_unused() -> None:
    step = _step.get()
    if step is not None and "requested" not in step and step["state"] == "pending":
        annotate(state="unneeded")


@_observation
def requested(model: str, routed: str, routes: list[str] | None) -> None:
    provider = {"openrouter": "OpenRouter", "straitly": "Straitly"}.get(model.split("/")[0])
    annotate(
        configured=_label(model),
        requested=_label(routed),
        provider=provider,
        routes=[label for route in routes or [] if (label := _label(route))],
    )


def answered(model: object) -> None:
    annotate(response=_label(model))


def failed(exc: Exception) -> None:
    annotate(state="failed", reason=_reason(exc))


def invalid() -> None:
    step = _step.get()
    if step is not None and step["state"] != "failed":
        annotate(state="invalid", reason="unreadable")


@contextmanager
def measure(kind: str, name: str, *, lens=None):
    run = _run.get()
    if run is None:
        yield
        return
    label = _lens_names.get().get(id(lens), _name(kind, name))
    step: dict = dict(kind=kind, name=label, state="pending")
    run["steps"].append(step)
    token = _step.set(step)
    start = monotonic()
    try:
        yield
        if step["state"] == "pending":
            step["state"] = "completed"
    except BaseException as exc:
        step.update(state="failed", reason=_reason(exc))
        raise
    finally:
        step["ms"] = round((monotonic() - start) * 1000)
        _step.reset(token)


@_observation
def posted(review, verdict: str, inline, overflow, body_only: bool) -> None:
    run = _run.get()
    if run is None:
        return
    data = _data(review)
    update(
        status="posted",
        review=dict(url=data.get("html_url"), revision=data.get("commit_id"), verdict=verdict),
        reason="delivery" if body_only or overflow else None,
    )
    # Report only the category, confidence and line. File paths, summaries and
    # quotes can contain customer data. The review link holds the full detail.
    run["findings"] = [
        dict(
            name="+".join(_name("ai", n) if n != "comments" else n for n in f.lens.split("+")),
            line=f.line if isinstance(f.line, int) and f.line > 0 else None,
            confidence=f.confidence if f.confidence in ("low", "medium", "high") else None,
            surface="omitted" if surface == "overflow" else surface,
            destination=surface,
        )
        for surface, items in (
            ("omitted" if body_only else "inline", inline),
            ("overflow", overflow),
        )
        for f in items
    ]


@_observation
def delivered(comment, body_only: bool) -> None:
    run = _run.get()
    if run is not None:
        for finding in run["findings"]:
            if finding["destination"] == "overflow":
                finding["surface"] = "overflow"
        update(overflow=_data(comment).get("html_url"), reason="delivery" if body_only else None)
