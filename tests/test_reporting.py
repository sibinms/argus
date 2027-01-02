"""Exercise the command through real gathering, checking and posting with fake services."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from argus import cli
from argus.config import Config
from argus.models import client
from argus.posting import github as posting

SHA = "a" * 40
URL = "https://github.com/example/shop/pull/12#pullrequestreview-42"


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / "reports"
    directory.mkdir()
    monkeypatch.setenv("ARGUS_REPORT_DIR", str(directory))
    monkeypatch.setenv("GITHUB_TOKEN", "PRIVATE-TOKEN")
    monkeypatch.delenv("GITHUB_APP_ID", raising=False)
    config = Config(lenses=["security", "tests"], checks=["comments"])
    config.models.lens = "openrouter/example/primary"
    config.context.project_standards_files = []
    config.context.tech_stack = False
    monkeypatch.setattr(cli, "load_config", lambda path: config)
    monkeypatch.setattr(cli, "last_reviewed_sha", lambda *args: None)
    gh = MagicMock()
    repo = gh.get_repo.return_value
    pr = repo.get_pull.return_value
    pr.body = pr.title = "PRIVATE-TITLE"
    pr.head.sha = SHA
    pr.base.sha = "b" * 40
    pr.raw_data = {"changed_files": 1}
    pr.get_files.return_value = [
        SimpleNamespace(filename="item.py", patch="@@ -1 +1 @@\n-old\n+PRIVATE-CODE")
    ]
    repo.get_contents.return_value.decoded_content = b"PRIVATE-CODE"
    pr.create_review.return_value.raw_data = {"html_url": URL, "commit_id": SHA}
    monkeypatch.setattr("github.Github", lambda *a, **k: gh)
    monkeypatch.setattr(posting, "Github", lambda *a, **k: gh)
    monkeypatch.setattr(posting, "_graphql_review_threads", lambda *a: [])
    monkeypatch.setattr(client, "_max_input_tokens", lambda *a: None)

    def answer(**kwargs):
        return SimpleNamespace(
            model="example/secondary",
            choices=[SimpleNamespace(message=SimpleNamespace(content="[]"))],
        )

    provider = MagicMock(side_effect=answer)
    monkeypatch.setattr(client, "completion", provider)

    def run(code=0):
        result = CliRunner().invoke(
            cli.main, ["review", "--github", "--repo", "example/shop", "--pr", "12"]
        )
        assert result.exit_code == code, (result.output, result.exception)
        receipts = []
        for path in directory.glob("*.json"):
            assert path.stat().st_mode & 0o077 == 0
            assert "PRIVATE" not in path.read_text()
            receipts.append(json.loads(path.read_text()))
        return receipts

    return SimpleNamespace(run=run, config=config, pr=pr, provider=provider, repo=repo)


def test_receipt_preserves_the_evidence_and_each_retry(job):
    (receipt,) = job.run()
    assert receipt["status"] == "posted" and receipt["review"]["url"] == URL
    assert receipt["revision"] == receipt["review"]["revision"] == SHA
    assert receipt["scope"]["included"] == receipt["scope"]["expected"] == 1
    assert len(receipt["expected"]) == 3
    checks = {s["name"]: s for s in receipt["steps"]}
    assert checks["comments"]["kind"] == "rule"
    for name in ("security", "tests"):
        assert checks[name]["state"] == "completed" and checks[name]["count"] == 0
        assert checks[name]["requested"] == "openrouter/example/primary"
        assert checks[name]["response"] == "example/secondary"
        assert checks[name]["ms"] >= 0
    assert job.provider.call_count == 3
    job.provider.side_effect = TimeoutError("PRIVATE-ERROR")
    runs = job.run(1)
    assert len({r["id"] for r in runs}) == 2
    failed = next(r for r in runs if r["status"] == "failed")
    assert all(
        s["reason"] == "timeout" and not s.get("response")
        for s in failed["steps"]
        if s["kind"] == "ai"
    )
    assert job.pr.create_review.call_count == 1


@pytest.mark.parametrize("answer", ["not json", "{}", "[{}]", '[{"summary": ""}]'])
def test_unusable_reply_cannot_pass_as_no_findings(job, answer):
    valid = job.provider.side_effect
    job.provider.side_effect = lambda **kw: (
        SimpleNamespace(
            model="https://PRIVATE",
            choices=[SimpleNamespace(message=SimpleNamespace(content=answer))],
        )
        if "security" in kw["messages"][0]["content"].lower()
        else valid(**kw)
    )
    (receipt,) = job.run()
    assert any(s["state"] == "invalid" for s in receipt["steps"] if s["kind"] == "ai")
    assert job.pr.create_review.call_count == 1


def test_gap_in_scope_and_no_op_delivery(job, monkeypatch):
    job.pr.get_files.return_value[0].patch = None
    monkeypatch.setattr(posting, "_last_bot_event", lambda pr: "COMMENT")
    (receipt,) = job.run()
    assert receipt["scope"]["included"] == 0
    assert receipt["status"] == "unchanged"
    job.pr.create_review.assert_not_called()


def test_rejected_delivery_and_draft(job, monkeypatch):
    job.pr.create_review.side_effect = RuntimeError("PRIVATE")
    (receipt,) = job.run(1)
    assert receipt["status"] == "failed" and receipt["reason"] == "delivery"
    job.config.skip_drafts = True
    monkeypatch.setattr(cli, "pr_is_draft", lambda *a: True)
    assert {r["status"] for r in job.run()} == {"failed", "draft"}


def test_reporting_is_optional_and_never_stops_review(job, monkeypatch, tmp_path):
    monkeypatch.delenv("ARGUS_REPORT_DIR")
    assert job.run() == []
    monkeypatch.setenv("ARGUS_REPORT_DIR", str(tmp_path / "missing"))
    assert job.run() == []
    assert job.pr.create_review.call_count == 2


def test_custom_checks_keep_separate_slots_without_their_paths(job, tmp_path, monkeypatch):
    monkeypatch.setenv("ARGUS_ATTEMPT_KEY", "a" * 32)
    job.config.lenses = []
    for index in (1, 2):
        folder = tmp_path / str(index)
        folder.mkdir()
        lens = folder / "PRIVATE.md"
        lens.write_text("Review the change")
        job.config.lenses.append({"custom": str(lens)})
    (run,) = job.run()
    assert run["attemptKey"] == "a" * 32
    assert run["expected"] == ["rule:comments", "ai:custom-1", "ai:custom-2"]
    assert sorted(s["name"] for s in run["steps"] if s["kind"] == "ai") == ["custom-1", "custom-2"]


def test_cancelled_command_never_finishes_an_interrupted_check(job):
    job.provider.side_effect = KeyboardInterrupt()
    (run,) = job.run(1)
    assert run["status"] == run["reason"] == "cancelled"
    interrupted = next(s for s in run["steps"] if s["kind"] == "stage")
    assert interrupted["state"] == "failed" and interrupted["reason"] == "cancelled"
    job.pr.create_review.assert_not_called()


def test_no_post_with_a_gap_preserves_the_computed_verdict(job, monkeypatch):
    job.pr.get_reviews.return_value = [SimpleNamespace(body="**Argus**", state="COMMENTED")]
    monkeypatch.setattr(posting, "_graphql_review_threads", MagicMock(side_effect=TimeoutError()))
    (run,) = job.run()
    assert run["status"] == "unchanged" and "review" not in run
    assert run["unpostedVerdict"] == "approve"
    discussion = next(s for s in run["steps"] if s["name"] == "discussion")
    assert discussion["state"] == "failed" and discussion["reason"] == "timeout"
    job.pr.create_review.assert_not_called()


def test_broken_observation_still_posts(job, monkeypatch):
    from argus import reporting

    monkeypatch.setattr(reporting, "_data", MagicMock(side_effect=ValueError("PRIVATE")))
    (run,) = job.run()
    assert run["incomplete"]
    job.pr.create_review.assert_called_once()


def test_incremental_review_does_not_claim_the_full_diff(job, monkeypatch):
    base = "d" * 40
    monkeypatch.setattr(cli, "last_reviewed_sha", lambda *args: base)
    job.repo.compare.return_value.files = job.pr.get_files.return_value
    (run,) = job.run()
    assert run["scope"]["mode"] == "incremental" and run["scope"]["base"] == base
    assert run["scope"]["expected"] is None


@pytest.mark.parametrize("overflow", [True, False])
def test_delivery_of_a_real_finding(job, overflow):
    from github.GithubException import GithubException
    from argus.lenses.base import Finding

    job.config.lenses = ["tests"]
    finding = Finding(
        lens="tests", file="item.py", line=1, summary="PRIVATE", detail="PRIVATE", confidence="high"
    )

    def reply(text):
        return SimpleNamespace(
            model="vertex_ai/example",
            choices=[SimpleNamespace(message=SimpleNamespace(content=text))],
        )

    job.provider.side_effect = [
        reply("plan"),
        reply(json.dumps([vars(finding)])),
        reply('[{"action":"keep"}]'),
    ]
    if overflow:
        job.config.posting.max_inline_comments = 0
        job.pr.create_issue_comment.return_value.raw_data = {
            "html_url": "https://github.com/example/shop/pull/12#issuecomment-1"
        }
    else:
        job.pr.create_review.side_effect = [
            GithubException(422, {}, None),
            job.pr.create_review.return_value,
        ]
    (run,) = job.run()
    assert run["status"] == "posted"
    assert next(s for s in run["steps"] if s["kind"] == "ai")["response"] == "vertex_ai/example"
    assert run["findings"][0]["surface"] == ("overflow" if overflow else "omitted")
    assert run["reason"] == (None if overflow else "delivery")
