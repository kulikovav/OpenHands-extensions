"""Contract tests for independent developer delivery."""

import sys
from unittest.mock import Mock
from uuid import NAMESPACE_URL, uuid5

from github_automation_helpers import AUTOMATION_ID, governed_service, worker


def _developer(tmp_path, monkeypatch):
    module = worker("github-issue-to-pr", tmp_path, monkeypatch)
    run = object.__new__(module.IssueToPR)
    run.config = {
        "trigger_label": "ready-for-dev",
        "branch_prefix": "openhands/issue",
        "review_label": "openhands-review",
    }
    run.repository = "owner/repo"
    run.token_name = "FACTORY_GITHUB_DEVELOPER_TOKEN"
    run.dispatcher = Mock()
    run.dependencies_complete = lambda issue: True
    run.statuses = lambda sha: {}
    return module, run


def test_developer_fans_out_ready_issues_by_priority(tmp_path, monkeypatch):
    _module, run = _developer(tmp_path, monkeypatch)
    issues = [
        {
            "number": 2,
            "title": "Normal",
            "updated_at": "u2",
            "labels": [{"name": "ready-for-dev"}],
        },
        {
            "number": 1,
            "title": "High",
            "updated_at": "u1",
            "labels": [{"name": "ready-for-dev"}, {"name": "priority:high"}],
        },
    ]
    run.open_issues = lambda: issues
    run.gh_pages = lambda path: []
    run.gh = Mock(
        side_effect=[{"id": 55, "default_branch": "main"}, {"object": {"sha": "base"}}]
    )
    submit = Mock(
        side_effect=lambda **kwargs: {
            "disposition": "created",
            "conversation_id": kwargs["subject"],
        }
    )
    run.dispatcher.deliver = submit

    run.run()

    assert [call.kwargs["subject"] for call in submit.call_args_list] == [
        "55:issue:1",
        "55:issue:2",
    ]
    prompt = submit.call_args_list[0].kwargs["prompt"]
    assert "workspace starts empty" in prompt
    assert "FACTORY_GITHUB_DEVELOPER_TOKEN" in prompt
    assert "gh repo clone owner/repo ." in prompt


def test_developer_submits_failed_review_as_same_subject(tmp_path, monkeypatch):
    _module, run = _developer(tmp_path, monkeypatch)
    issue = {"number": 4, "title": "Feature", "updated_at": "u4", "labels": []}
    pr = {
        "number": 8,
        "head": {"ref": "openhands/issue-4", "sha": "head"},
        "base": {"ref": "main"},
        "labels": [],
    }
    run.open_issues = lambda: [issue]
    run.gh_pages = lambda path: [pr]
    run.statuses = lambda sha: {"software-factory/review": "failure"}
    run.gh = Mock(
        side_effect=[{"id": 55, "default_branch": "main"}, {"object": {"sha": "base"}}]
    )
    submit = Mock(
        return_value={"disposition": "created", "conversation_id": "conversation"}
    )
    run.dispatcher.deliver = submit

    run.run()

    assert submit.call_args.kwargs["subject"] == "55:issue:4"
    assert submit.call_args.kwargs["delivery"] == "4:head"
    prompt = submit.call_args.kwargs["prompt"]
    assert "Revise existing PR #8 at exact head `head`" in prompt
    assert "check out the existing remote branch `openhands/issue-4`" in prompt
    assert "do not open another pull request" in prompt


def test_developer_continues_after_one_submission_fails(tmp_path, monkeypatch):
    _module, run = _developer(tmp_path, monkeypatch)
    issues = [
        {
            "number": 1,
            "title": "First",
            "updated_at": "u1",
            "labels": [{"name": "ready-for-dev"}],
        },
        {
            "number": 2,
            "title": "Second",
            "updated_at": "u2",
            "labels": [{"name": "ready-for-dev"}],
        },
    ]
    run.open_issues = lambda: issues
    run.gh_pages = lambda path: []
    run.gh = Mock(
        side_effect=[{"id": 55, "default_branch": "main"}, {"object": {"sha": "base"}}]
    )
    submit = Mock(
        side_effect=[
            RuntimeError("unavailable"),
            {"disposition": "created", "conversation_id": "second"},
        ]
    )
    run.dispatcher.deliver = submit

    run.run()

    assert [call.kwargs["subject"] for call in submit.call_args_list] == [
        "55:issue:1",
        "55:issue:2",
    ]


def _governed_developer(module, dispatcher):
    """One worker instance whose GitHub reads need no network."""
    run = object.__new__(module.IssueToPR)
    run.config = {
        "trigger_label": "ready-for-dev",
        "branch_prefix": "openhands/issue",
        "review_label": "openhands-review",
    }
    run.repository = "owner/repo"
    run.token_name = "FACTORY_GITHUB_DEVELOPER_TOKEN"
    run.dispatcher = dispatcher
    run.dependencies_complete = lambda issue: True
    run.statuses = lambda sha: {}
    run.open_issues = lambda: [
        {
            "number": 7,
            "title": "Add retries",
            "updated_at": "u7",
            "labels": [{"name": "ready-for-dev"}],
        }
    ]
    run.gh_pages = lambda path: []
    run.gh = lambda method, path: (
        {"id": 55, "default_branch": "main"}
        if path == ""
        else {"object": {"sha": "base"}}
    )
    return run


def test_governed_run_starts_the_issue_conversation_on_the_target(
    tmp_path, monkeypatch
):
    """A job with no Agent Server starts through the run-scoped API."""
    module = worker("github-issue-to-pr", tmp_path, monkeypatch)
    with governed_service(monkeypatch) as service:
        conversations = sys.modules["agent_conversation"]
        monkeypatch.setattr(
            conversations,
            "RemoteWorkspace",
            Mock(side_effect=AssertionError("used the sandbox Agent Server")),
        )
        monkeypatch.setattr(
            conversations,
            "CloudConversations",
            Mock(side_effect=AssertionError("used the OpenHands API")),
        )

        first = _governed_developer(module, module.AgentConversationDispatcher())
        with first.dispatcher:
            first.run()
        # A retried job loads a fresh dispatcher; the delivery record and the
        # stable conversation id are what stop a second conversation.
        retry = _governed_developer(module, module.AgentConversationDispatcher())
        with retry.dispatcher:
            retry.run()

        assert first.dispatcher._workspace is None
        assert len(service.starts) == 1
        [start] = service.starts
        assert start["conversation_id"] == str(
            uuid5(NAMESPACE_URL, f"{AUTOMATION_ID}:55:issue:7")
        )
        assert start["title"] == "55:issue:7"
        assert "#7" in start["prompt"]
        assert "openhands/issue-7" in start["prompt"]
        assert "FACTORY_GITHUB_DEVELOPER_TOKEN" in start["prompt"]
        assert "gh repo clone owner/repo repo" in start["prompt"]
        assert all("workspace" not in body for body in service.starts)


def test_developer_skips_open_pr_awaiting_review(tmp_path, monkeypatch):
    _module, run = _developer(tmp_path, monkeypatch)
    issue = {"number": 4, "title": "Feature", "labels": [{"name": "ready-for-dev"}]}
    pr = {
        "number": 8,
        "head": {"ref": "openhands/issue-4", "sha": "head"},
        "labels": [{"name": "openhands-review"}],
    }
    run.open_issues = lambda: [issue]
    run.gh_pages = lambda path: [pr]
    run.gh = Mock(
        side_effect=[{"id": 55, "default_branch": "main"}, {"object": {"sha": "base"}}]
    )
    submit = Mock()
    run.dispatcher.deliver = submit

    run.run()

    submit.assert_not_called()
