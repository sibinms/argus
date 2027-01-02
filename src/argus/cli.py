from __future__ import annotations

import json
import logging
import os
import shutil
from pathlib import Path

import click
from github.GithubException import GithubException

from argus import reporting
from argus.config import DEFAULT_CONFIG_PATH, load_config
from argus.context.gather import gather_github, gather_local
from argus.github_app import get_installation_token
from argus.pipeline import run_review
from argus.posting.github import last_reviewed_sha, post_to_github, pr_is_draft
from argus.posting.shadow import write_shadow_report


def _detect_github_pr() -> tuple[str, int] | None:
    """Reads the repo + PR number out of the GitHub Actions event payload,
    so `argus review --github` needs no flags when run inside a workflow."""
    repo = os.environ.get("GITHUB_REPOSITORY")
    event_path = os.environ.get("GITHUB_EVENT_PATH")
    if not repo or not event_path or not Path(event_path).exists():
        return None

    try:
        event = json.loads(Path(event_path).read_text())
    except (OSError, json.JSONDecodeError):
        # Treat an unreadable/malformed event file the same as "couldn't
        # detect" — the caller already raises a clear ClickException asking
        # for --repo/--pr, which is friendlier than a raw stack trace here.
        return None

    pr_number = event.get("pull_request", {}).get("number") or event.get("number")
    if not pr_number:
        return None
    return repo, int(pr_number)


@click.group()
def main():
    """Argus: an AI PR reviewer built from many narrow lenses and one careful curator."""
    # Several best-effort operations (reply-awareness, thread resolution)
    # only ever log on failure rather than raising — without a handler
    # configured, those warnings go nowhere, and a silent failure becomes
    # indistinguishable from nothing having gone wrong at all.
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")


@main.command()
def init():
    """Copies the example config to .argus/config.yml in the current repo."""
    example = Path(__file__).parent.parent.parent / ".argus" / "config.yml.example"
    target = DEFAULT_CONFIG_PATH
    if target.exists():
        click.echo(f"{target} already exists, leaving it alone.")
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(example, target)
    click.echo(f"Wrote {target}. Edit it, then commit it to your repo.")


@main.command()
@click.option("--config", "config_path", type=click.Path(path_type=Path), default=None)
@click.option(
    "--github", is_flag=True, help="Fetch context from a GitHub PR instead of a local diff."
)
@click.option(
    "--repo", default=None, help="owner/repo, required with --github unless running in Actions."
)
@click.option(
    "--pr",
    "pr_number",
    type=int,
    default=None,
    help="PR number, required with --github unless running in Actions.",
)
@click.option("--base", default="origin/main", help="Base ref for a local diff.")
@click.option("--head", default="HEAD", help="Head ref for a local diff.")
@click.option("--mode", "mode_override", type=click.Choice(["shadow", "active"]), default=None)
@click.option(
    "--lens-model",
    default=None,
    help="Overrides models.lens from .argus/config.yml — any model litellm supports.",
)
@click.option(
    "--curator-model",
    default=None,
    help="Overrides models.curator from .argus/config.yml — any model litellm supports.",
)
@click.option(
    "--lens-model-fallbacks",
    default=None,
    help=(
        "Comma-separated fallback models OpenRouter tries in order if --lens-model errors "
        "(rate-limited, down, ...). OpenRouter-only; overrides models.lens_fallbacks."
    ),
)
@click.option(
    "--curator-model-fallbacks",
    default=None,
    help=(
        "Comma-separated fallback models OpenRouter tries in order if --curator-model errors "
        "(rate-limited, down, ...). OpenRouter-only; overrides models.curator_fallbacks."
    ),
)
@click.option(
    "--skip-drafts",
    is_flag=True,
    default=False,
    help="Skip draft PRs entirely (no model calls) until they're marked ready. Off by "
    "default: drafts are reviewed like any other PR. Overrides skip_drafts from "
    ".argus/config.yml.",
)
@reporting.capture
def review(
    config_path,
    github,
    repo,
    pr_number,
    base,
    head,
    mode_override,
    lens_model,
    curator_model,
    lens_model_fallbacks,
    curator_model_fallbacks,
    skip_drafts,
):
    """Runs the panel against a local diff or a GitHub PR."""
    config = load_config(config_path)
    if mode_override:
        config.mode = mode_override
    if lens_model:
        config.models.lens = lens_model
    if curator_model:
        config.models.curator = curator_model
    if lens_model_fallbacks:
        config.models.lens_fallbacks = [
            m.strip() for m in lens_model_fallbacks.split(",") if m.strip()
        ]
    if curator_model_fallbacks:
        config.models.curator_fallbacks = [
            m.strip() for m in curator_model_fallbacks.split(",") if m.strip()
        ]
    if skip_drafts:
        config.skip_drafts = True

    if github:
        if repo is None or pr_number is None:
            detected = _detect_github_pr()
            if detected is None:
                raise click.ClickException(
                    "Couldn't detect repo/PR from the environment; pass --repo and --pr."
                )
            repo, pr_number = detected

        reporting.identify(repo, pr_number, config.models)
        app_id = os.environ.get("GITHUB_APP_ID")
        app_private_key = os.environ.get("GITHUB_APP_PRIVATE_KEY")
        if app_id and app_private_key:
            try:
                token = get_installation_token(app_id, app_private_key, repo)
            except (ValueError, GithubException) as exc:
                raise click.ClickException(f"GitHub App authentication failed: {exc}") from exc
        else:
            token = os.environ.get("GITHUB_TOKEN")
            if not token:
                raise click.ClickException(
                    "Set GITHUB_TOKEN, or GITHUB_APP_ID + GITHUB_APP_PRIVATE_KEY for App auth."
                )
        if config.skip_drafts and pr_is_draft(repo, pr_number, token):
            reporting.update(status="draft")
            # Exit 0, not an error: skipping is the configured behaviour.
            click.echo(
                f"{repo}#{pr_number} is a draft and skip_drafts is on, skipping the review. "
                "It'll be reviewed on its first push after being marked ready."
            )
            return

        since_sha = last_reviewed_sha(repo, pr_number, token)
        context = gather_github(repo, pr_number, token, config.context, since_sha=since_sha)
    else:
        context = gather_local(base, head, config.context)

    findings = run_review(context, config)

    if config.is_active and github:
        reporting.update(reason="delivery")
        post_to_github(
            repo,
            pr_number,
            token,
            findings,
            config.posting,
            context,
            config.models.curator,
            config.models.curator_fallbacks,
        )
        click.echo(f"Posted review to {repo}#{pr_number}.")
    elif config.is_active and not github:
        click.echo(
            "mode: active has no effect without --github (there's no PR to post to) — writing a local report instead."
        )

    if github and not config.is_active:
        reporting.update(status="shadow")
    markdown = write_shadow_report(findings, config.posting)
    click.echo(markdown)


if __name__ == "__main__":
    main()
