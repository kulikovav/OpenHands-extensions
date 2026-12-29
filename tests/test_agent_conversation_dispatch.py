import json
from unittest.mock import MagicMock
from urllib.error import HTTPError, URLError
from uuid import NAMESPACE_URL, UUID, uuid5

import agent_conversation
import github_client
import pytest
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.secret import LookupSecret


def _dispatcher(monkeypatch):
    monkeypatch.setenv("AGENT_SERVER_URL", "http://agent")
    monkeypatch.setenv("SESSION_API_KEY", "session")
    monkeypatch.setenv(
        "AUTOMATION_AGENT_PROFILE_ID", "11111111-1111-4111-8111-111111111111"
    )
    monkeypatch.setenv(
        "AUTOMATION_EVENT_PAYLOAD", json.dumps({"automation_id": "automation-1"})
    )
    return agent_conversation.AgentConversationDispatcher()


def _state_key(subject):
    conversation_id = uuid5(NAMESPACE_URL, f"automation-1:{subject}")
    return f"agent-conversation-{conversation_id}"


def _fake_kv(monkeypatch, state):
    def request(key, method, value=None):
        if method == "GET":
            return state.get(key)
        state[key] = value
        return {"key": key, "value": value}

    monkeypatch.setattr(agent_conversation, "_kv_request", request)


def test_github_secret_falls_back_to_agent_server(monkeypatch):
    monkeypatch.delenv("REVIEW_TOKEN", raising=False)
    monkeypatch.setenv("AGENT_SERVER_URL", "http://agent")
    monkeypatch.setenv("SESSION_API_KEY", "session")
    secret = MagicMock()
    secret.get_value.return_value = "saved-token"
    workspace = MagicMock()
    workspace.get_secrets.return_value = {"REVIEW_TOKEN": secret}
    monkeypatch.setattr(
        "openhands.sdk.workspace.RemoteWorkspace", lambda **kwargs: workspace
    )

    assert github_client._load_secret("REVIEW_TOKEN") == "saved-token"
    workspace.get_secrets.assert_called_once_with(["REVIEW_TOKEN"])
    workspace.reset_client.assert_called_once_with()


def test_new_subject_uses_selected_profile_and_persists_mapping(monkeypatch, tmp_path):
    state = {}
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    scoped_secrets = {
        "GITHUB_TOKEN": LookupSecret(url="/api/settings/secrets/GITHUB_TOKEN")
    }
    workspace.get_secrets.return_value = scoped_secrets
    remote_workspace = MagicMock(return_value=workspace)
    monkeypatch.setattr(agent_conversation, "RemoteWorkspace", remote_workspace)
    missing = agent_conversation.httpx.HTTPStatusError(
        "missing",
        request=MagicMock(),
        response=MagicMock(status_code=404),
    )
    monkeypatch.setattr(
        agent_conversation.RemoteConversation, "attach", MagicMock(side_effect=missing)
    )
    conversation = MagicMock()
    create = MagicMock(return_value=conversation)
    monkeypatch.setattr(agent_conversation.RemoteConversation, "create", create)

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:issue:7", "revision-1", "work")

    request = create.call_args.args[1]
    remote_workspace.assert_called_once_with(
        host="http://agent", api_key="session", working_dir=str(tmp_path)
    )
    assert request.workspace.working_dir == str(
        tmp_path / "conversations" / result["conversation_id"]
    )
    assert request.agent_profile_id == UUID("11111111-1111-4111-8111-111111111111")
    assert request.secrets == scoped_secrets
    workspace.get_secrets.assert_called_once_with(
        agent_profile_id="11111111-1111-4111-8111-111111111111"
    )
    assert request.initial_message.run is True
    assert result["disposition"] == "created"
    record = state[_state_key("repo:issue:7")]
    assert record == {
        "subject": "repo:issue:7",
        "conversation_id": result["conversation_id"],
        "delivery": "revision-1",
        # A caller with no revision identity records an empty head, which keeps
        # the dedupe keyed on `delivery` alone.
        "head": "",
    }


@pytest.mark.parametrize(
    "write_error",
    [
        TimeoutError("timed out"),
        URLError(TimeoutError("timed out")),
        ConnectionResetError("connection reset"),
    ],
)
def test_delivery_record_write_error_after_commit_keeps_the_delivery(
    monkeypatch, write_error
):
    """A write error that committed must not fail the delivery.

    The conversation is already running, so a late delivery-record response is
    bookkeeping. The record is read back and the delivery continues.
    """
    state = {}

    def request(key, method, value=None):
        if method == "GET":
            return state.get(key)
        state[key] = value
        raise write_error

    monkeypatch.setattr(agent_conversation, "_kv_request", request)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = "/runs/run-1"
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace
    )
    missing = agent_conversation.httpx.HTTPStatusError(
        "missing",
        request=MagicMock(),
        response=MagicMock(status_code=404),
    )
    monkeypatch.setattr(
        agent_conversation.RemoteConversation, "attach", MagicMock(side_effect=missing)
    )
    conversation = MagicMock()
    monkeypatch.setattr(
        agent_conversation.RemoteConversation,
        "create",
        MagicMock(return_value=conversation),
    )

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:pr:7", "revision-1", "work")

    assert result["disposition"] == "created"
    assert state[_state_key("repo:pr:7")] == {
        "subject": "repo:pr:7",
        "conversation_id": result["conversation_id"],
        "delivery": "revision-1",
        "head": "",
    }


def test_delivery_record_timeout_without_a_commit_still_fails(monkeypatch):
    """A write that did not commit must surface its timeout to the caller."""

    def request(key, method, value=None):
        if method == "GET":
            return None
        raise TimeoutError("timed out")

    monkeypatch.setattr(agent_conversation, "_kv_request", request)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = "/runs/run-1"
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace
    )
    missing = agent_conversation.httpx.HTTPStatusError(
        "missing",
        request=MagicMock(),
        response=MagicMock(status_code=404),
    )
    monkeypatch.setattr(
        agent_conversation.RemoteConversation, "attach", MagicMock(side_effect=missing)
    )
    conversation = MagicMock()
    monkeypatch.setattr(
        agent_conversation.RemoteConversation,
        "create",
        MagicMock(return_value=conversation),
    )

    with pytest.raises(TimeoutError, match="timed out"):
        with _dispatcher(monkeypatch) as dispatcher:
            dispatcher.deliver("repo:pr:8", "revision-1", "work")


def test_delivery_record_readback_failure_reports_the_write_error(monkeypatch):
    """A failed read-back must not replace the original write error."""
    put_done = False

    def request(key, method, value=None):
        nonlocal put_done
        if method == "GET":
            if not put_done:
                return None
            raise OSError("read failed")
        put_done = True
        raise TimeoutError("write timed out")

    monkeypatch.setattr(agent_conversation, "_kv_request", request)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = "/runs/run-1"
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace
    )
    missing = agent_conversation.httpx.HTTPStatusError(
        "missing",
        request=MagicMock(),
        response=MagicMock(status_code=404),
    )
    monkeypatch.setattr(
        agent_conversation.RemoteConversation, "attach", MagicMock(side_effect=missing)
    )
    conversation = MagicMock()
    monkeypatch.setattr(
        agent_conversation.RemoteConversation,
        "create",
        MagicMock(return_value=conversation),
    )

    with pytest.raises(TimeoutError, match="write timed out"):
        with _dispatcher(monkeypatch) as dispatcher:
            dispatcher.deliver("repo:pr:9", "revision-1", "work")


def test_delivery_record_match_ignores_volatile_fields(monkeypatch):
    """The read-back compares identity fields, not a reserialized timestamp."""
    record = {
        "subject": "repo:pr:9",
        "conversation_id": "22222222-2222-4222-8222-222222222222",
        "delivery": "revision-1",
        "head": "head-1",
        "started_at": 123.456,
        "error_retries": 1,
    }
    monkeypatch.setattr(
        agent_conversation, "_kv_request", lambda *args, **kwargs: record
    )

    assert agent_conversation._record_committed(
        "key",
        {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "revision-1",
            "head": "head-1",
            "started_at": 123.457,
            "error_retries": 0,
        },
    )


def test_each_conversation_gets_its_own_working_directory(monkeypatch):
    """Two conversations must not share one Agent Server working directory.

    The Agent Server initializes each conversation's working directory as a Git
    repository the delegated agent fetches into, so a shared path would put two
    concurrent reviews of one repository into the same checkout.
    """
    state = {}
    _fake_kv(monkeypatch, state)
    monkeypatch.setenv("WORKSPACE_BASE", "/runs/run-1")
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = "/runs/run-1"
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace
    )
    missing = agent_conversation.httpx.HTTPStatusError(
        "missing",
        request=MagicMock(),
        response=MagicMock(status_code=404),
    )
    monkeypatch.setattr(
        agent_conversation.RemoteConversation, "attach", MagicMock(side_effect=missing)
    )
    create = MagicMock(return_value=MagicMock())
    monkeypatch.setattr(agent_conversation.RemoteConversation, "create", create)

    with _dispatcher(monkeypatch) as dispatcher:
        first = dispatcher.deliver("repo:pr:1", "head-1", "one")
        second = dispatcher.deliver("repo:pr:2", "head-2", "two")

    working_dirs = [call.args[1].workspace.working_dir for call in create.call_args_list]
    assert working_dirs == [
        f"/runs/run-1/conversations/{first['conversation_id']}",
        f"/runs/run-1/conversations/{second['conversation_id']}",
    ]
    assert working_dirs[0] != working_dirs[1]


def test_review_work_uses_configured_local_workspace(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path)
    workspace.get_secrets.return_value = {}
    remote_workspace = MagicMock(return_value=workspace)
    monkeypatch.setattr(agent_conversation, "RemoteWorkspace", remote_workspace)
    conversation = MagicMock()
    create = MagicMock(return_value=conversation)
    monkeypatch.setattr(agent_conversation.RemoteConversation, "create", create)

    with _dispatcher(monkeypatch) as dispatcher:
        dispatcher.start_review_work(
            "22222222-2222-4222-8222-222222222222", "repo:pr:9", "review"
        )

    request = create.call_args.args[1]
    remote_workspace.assert_called_once_with(
        host="http://agent", api_key="session", working_dir=str(tmp_path)
    )
    assert request.workspace.working_dir == str(
        tmp_path / "conversations" / "22222222-2222-4222-8222-222222222222"
    )
    conversation.close.assert_called_once_with()


def test_known_subject_resumes_once_per_delivery(monkeypatch):
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "head-1",
        }
    }
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    scoped_secrets = {
        "GITHUB_TOKEN": LookupSecret(url="/api/settings/secrets/GITHUB_TOKEN")
    }
    workspace.get_secrets.return_value = scoped_secrets
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace
    )
    conversation = MagicMock()
    conversation.state.execution_status = ConversationExecutionStatus.FINISHED
    attach = MagicMock(return_value=conversation)
    monkeypatch.setattr(agent_conversation.RemoteConversation, "attach", attach)
    with _dispatcher(monkeypatch) as dispatcher:
        duplicate = dispatcher.deliver("repo:pr:9", "head-1", "old")
        resumed = dispatcher.deliver("repo:pr:9", "head-2", "new")

    assert duplicate["disposition"] == "deduplicated"
    assert resumed["disposition"] == "resumed"
    conversation.update_secrets.assert_called_once_with(scoped_secrets)
    conversation.send_message.assert_called_once_with("new")
    conversation.run.assert_called_once_with(blocking=False)


@pytest.mark.parametrize(
    ("status", "disposition", "should_run"),
    [
        (ConversationExecutionStatus.IDLE, "resumed", True),
        (ConversationExecutionStatus.PAUSED, "resumed", True),
        (ConversationExecutionStatus.RUNNING, "in_progress", False),
    ],
)
def test_same_delivery_resumes_only_inactive_conversation(
    monkeypatch, status, disposition, should_run
):
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "head-1",
        }
    }
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace
    )
    conversation = MagicMock()
    conversation.state.execution_status = status
    monkeypatch.setattr(
        agent_conversation.RemoteConversation,
        "attach",
        MagicMock(return_value=conversation),
    )

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:pr:9", "head-1", "old")

    assert result["disposition"] == disposition
    conversation.send_message.assert_not_called()
    conversation.update_secrets.assert_called_once_with(dispatcher._secrets)
    if should_run:
        conversation.run.assert_called_once_with(blocking=False)
    else:
        conversation.run.assert_not_called()


def test_new_delivery_on_a_running_same_head_is_not_a_second_review(monkeypatch):
    """A fresh trigger for a head already under review must not start a review.

    This is the duplicate the trigger-keyed delivery alone allowed: a second
    review request (or a label re-applied after the bot's own handoff) produces a
    new delivery key, which would send a new turn and publish a second review of
    the head an in-flight conversation is already reviewing.
    """
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "42:head-2",
            "head": "head-2",
        }
    }
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace
    )
    conversation = MagicMock()
    conversation.state.execution_status = ConversationExecutionStatus.RUNNING
    monkeypatch.setattr(
        agent_conversation.RemoteConversation,
        "attach",
        MagicMock(return_value=conversation),
    )

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:pr:9", "43:head-2", "again", head="head-2")

    assert result["disposition"] == "in_progress"
    conversation.send_message.assert_not_called()
    conversation.run.assert_not_called()
    # The revision the live turn is working on is left recorded, not overwritten
    # by the trigger that arrived beside it.
    assert state[_state_key("repo:pr:9")]["delivery"] == "42:head-2"


def test_new_delivery_on_a_running_new_head_still_sends_a_turn(monkeypatch):
    """A moved head is new work, so the running conversation gets the new turn."""
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "42:head-1",
            "head": "head-1",
        }
    }
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace
    )
    conversation = MagicMock()
    conversation.state.execution_status = ConversationExecutionStatus.RUNNING
    monkeypatch.setattr(
        agent_conversation.RemoteConversation,
        "attach",
        MagicMock(return_value=conversation),
    )

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:pr:9", "43:head-2", "next", head="head-2")

    assert result["disposition"] == "resumed"
    conversation.send_message.assert_called_once_with("next")
    conversation.run.assert_called_once_with(blocking=False)
    assert state[_state_key("repo:pr:9")] == {
        "subject": "repo:pr:9",
        "conversation_id": result["conversation_id"],
        "delivery": "43:head-2",
        "head": "head-2",
    }


def _errored_local_conversation(monkeypatch):
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace
    )
    conversation = MagicMock()
    conversation.state.execution_status = ConversationExecutionStatus.ERROR
    monkeypatch.setattr(
        agent_conversation.RemoteConversation,
        "attach",
        MagicMock(return_value=conversation),
    )
    return conversation


def test_errored_conversation_retries_its_delivery(monkeypatch):
    """A matched delivery whose conversation died is retried, not deduplicated.

    The delivery string never changes for a stable subject, so treating ERROR as
    "deduplicated" would strand that subject forever with its work unfinished.
    """
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "head-1",
        }
    }
    _fake_kv(monkeypatch, state)
    conversation = _errored_local_conversation(monkeypatch)

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:pr:9", "head-1", "old")

    assert result["disposition"] == "retried"
    conversation.update_secrets.assert_called_once_with(dispatcher._secrets)
    conversation.send_message.assert_called_once_with("old")
    conversation.run.assert_called_once_with(blocking=False)
    assert state[_state_key("repo:pr:9")]["error_retries"] == 1


def test_errored_conversation_stops_retrying_after_the_bound(monkeypatch):
    """A conversation that keeps failing is not re-run on every scan."""
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "head-1",
            "error_retries": agent_conversation._MAX_ERROR_RETRIES,
        }
    }
    _fake_kv(monkeypatch, state)
    conversation = _errored_local_conversation(monkeypatch)

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:pr:9", "head-1", "old")

    assert result["disposition"] == "deduplicated"
    conversation.send_message.assert_not_called()
    conversation.run.assert_not_called()


def test_new_delivery_resets_the_error_retry_count(monkeypatch):
    state = {
        _state_key("repo:pr:9"): {
            "subject": "repo:pr:9",
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "head-1",
            "error_retries": agent_conversation._MAX_ERROR_RETRIES,
        }
    }
    _fake_kv(monkeypatch, state)
    conversation = _errored_local_conversation(monkeypatch)

    with _dispatcher(monkeypatch) as dispatcher:
        result = dispatcher.deliver("repo:pr:9", "head-2", "new")

    assert result["disposition"] == "resumed"
    conversation.send_message.assert_called_once_with("new")
    assert "error_retries" not in state[_state_key("repo:pr:9")]


def test_subjects_use_independent_kv_records(monkeypatch):
    state = {}
    _fake_kv(monkeypatch, state)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace
    )
    missing = agent_conversation.httpx.HTTPStatusError(
        "missing",
        request=MagicMock(),
        response=MagicMock(status_code=404),
    )
    monkeypatch.setattr(
        agent_conversation.RemoteConversation, "attach", MagicMock(side_effect=missing)
    )
    monkeypatch.setattr(
        agent_conversation.RemoteConversation,
        "create",
        MagicMock(side_effect=[MagicMock(), MagicMock()]),
    )

    with _dispatcher(monkeypatch) as dispatcher:
        dispatcher.deliver("repo:issue:7", "revision-1", "first")
        dispatcher.deliver("repo:issue:8", "revision-1", "second")

    assert set(state) == {
        _state_key("repo:issue:7"),
        _state_key("repo:issue:8"),
    }


# --- OpenHands Cloud and Enterprise: conversations go through the OpenHands API


class _FakeCloud:
    """The OpenHands API's conversations, as the dispatcher uses them."""

    def __init__(self, conversation=None, agent_profiles=None):
        self.conversation = conversation
        self.profiles = agent_profiles
        self.started = []
        self.sent = []

    def get(self, conversation_id):
        return self.conversation

    def start(self, conversation_id, profile_id, title, prompt):
        self.started.append(
            {"id": str(conversation_id), "profile": str(profile_id), "prompt": prompt}
        )

    def agent_profiles(self):
        if self.profiles is None:
            raise HTTPError("/api/agent-profiles", 403, "forbidden", {}, None)
        return self.profiles

    def send(self, conversation, prompt):
        self.sent.append(prompt)

    def run(self, conversation):
        pass


def _cloud_dispatcher(monkeypatch, cloud):
    monkeypatch.delenv("AGENT_SERVER_URL", raising=False)
    monkeypatch.delenv("AUTOMATION_RUN_MODE", raising=False)
    monkeypatch.setenv("OPENHANDS_CLOUD_API_URL", "https://app.example")
    monkeypatch.setenv("SESSION_API_KEY", "session")
    monkeypatch.setenv(
        "AUTOMATION_AGENT_PROFILE_ID", "11111111-1111-4111-8111-111111111111"
    )
    monkeypatch.setenv(
        "AUTOMATION_EVENT_PAYLOAD", json.dumps({"automation_id": "automation-1"})
    )
    monkeypatch.setattr(agent_conversation, "CloudConversations", lambda: cloud)
    return agent_conversation.AgentConversationDispatcher()


# --- Governed targets: conversations go through the automation service


class _FakeGoverned:
    """The service's run-conversation routes, as the dispatcher uses them."""

    def __init__(self, conversation=None):
        self.conversation = conversation
        self.started = []
        self.sent = []
        self.ran = []

    def get(self, conversation_id):
        return self.conversation

    def start(self, conversation_id, prompt, *, title=None):
        self.started.append(
            {"id": str(conversation_id), "prompt": prompt, "title": title}
        )
        self.conversation = {"execution_status": "running"}

    def run(self, conversation_id):
        self.ran.append(str(conversation_id))

    def send(self, conversation_id, prompt):
        self.sent.append(prompt)


def _governed_dispatcher(monkeypatch, governed):
    # A governed bundle also carries its own sandbox Agent Server URL; the mode
    # variable is what selects the run-scoped API.
    monkeypatch.setenv("AUTOMATION_RUN_MODE", "governed")
    monkeypatch.setenv("AGENT_SERVER_URL", "http://agent")
    monkeypatch.setenv("SESSION_API_KEY", "session")
    monkeypatch.setenv("AUTOMATION_API_URL", "https://g1.example/api/automation")
    monkeypatch.setenv("AUTOMATION_KV_TOKEN", "kv-token")
    monkeypatch.setenv(
        "AUTOMATION_EVENT_PAYLOAD", json.dumps({"automation_id": "automation-1"})
    )
    monkeypatch.setattr(
        agent_conversation, "GovernedConversations", lambda: governed
    )
    return agent_conversation.AgentConversationDispatcher()


def test_governed_run_starts_the_conversation_on_the_target(monkeypatch):
    # Arrange
    state = {}
    _fake_kv(monkeypatch, state)
    governed = _FakeGoverned()
    remote_workspace = MagicMock()
    monkeypatch.setattr(agent_conversation, "RemoteWorkspace", remote_workspace)

    # Act
    with _governed_dispatcher(monkeypatch, governed) as dispatcher:
        result = dispatcher.deliver("repo:pr:7", "revision-1", "review it")

    # Assert
    assert result["disposition"] == "created"
    [started] = governed.started
    assert started["id"] == result["conversation_id"]
    assert started["prompt"] == "review it"
    assert started["title"] == "repo:pr:7"
    # The run's sandbox is released with the run: no worker-side workspace,
    # profile lookup, or local conversation is used.
    remote_workspace.assert_not_called()
    assert state[_state_key("repo:pr:7")]["conversation_id"] == started["id"]


def test_governed_job_starts_and_reads_a_review_without_an_agent_server(monkeypatch):
    monkeypatch.delenv("AGENT_SERVER_URL", raising=False)
    monkeypatch.delenv("SESSION_API_KEY", raising=False)
    monkeypatch.delenv("OPENHANDS_CLOUD_API_URL", raising=False)
    monkeypatch.setenv("AUTOMATION_API_URL", "https://g1.example/api/automation")
    monkeypatch.setenv("AUTOMATION_KV_TOKEN", "kv-token")
    monkeypatch.setenv("AUTOMATION_EVENT_PAYLOAD", '{"automation_id":"automation-1"}')
    governed = _FakeGoverned({"execution_status": "finished"})
    governed.start = MagicMock()
    governed.final_response = MagicMock(return_value="Review complete")
    monkeypatch.setattr(agent_conversation, "GovernedConversations", lambda: governed)

    conversation_id = "22222222-2222-4222-8222-222222222222"
    with agent_conversation.AgentConversationDispatcher() as dispatcher:
        dispatcher.start_review_work(conversation_id, "subject", "review it")
        assert dispatcher.review_snapshot(conversation_id) == ("finished", "Review complete")
    assert str(governed.start.call_args.args[0]) == conversation_id
    assert governed.start.call_args.args[1] == "review it"
    assert governed.start.call_args.kwargs == {"title": "subject"}


def test_governed_same_delivery_resumes_an_inactive_conversation(monkeypatch):
    # Arrange
    conversation_id = "22222222-2222-4222-8222-222222222222"
    state = {
        _state_key("repo:pr:7"): {
            "conversation_id": conversation_id,
            "delivery": "revision-1",
            "head": "sha-1",
        }
    }
    _fake_kv(monkeypatch, state)
    governed = _FakeGoverned({"execution_status": "idle"})

    # Act
    with _governed_dispatcher(monkeypatch, governed) as dispatcher:
        result = dispatcher.deliver(
            "repo:pr:7", "revision-1", "review it", head="sha-1"
        )

    # Assert
    assert result["disposition"] == "resumed"
    assert governed.ran == [conversation_id]
    assert governed.sent == []


def test_governed_new_revision_sends_a_turn(monkeypatch):
    # Arrange
    conversation_id = "22222222-2222-4222-8222-222222222222"
    state = {
        _state_key("repo:pr:7"): {
            "conversation_id": conversation_id,
            "delivery": "revision-1",
            "head": "sha-1",
        }
    }
    _fake_kv(monkeypatch, state)
    governed = _FakeGoverned({"execution_status": "idle"})

    # Act
    with _governed_dispatcher(monkeypatch, governed) as dispatcher:
        result = dispatcher.deliver(
            "repo:pr:7", "revision-2", "review again", head="sha-2"
        )

    # Assert
    assert result["disposition"] == "resumed"
    assert governed.sent == ["review again"]
    assert governed.started == []


# --- Which host a run's conversations use ------------------------------------


def test_local_run_with_the_kv_store_still_uses_the_agent_server(monkeypatch):
    """Every local run carries the KV variables; they do not mean governed."""
    monkeypatch.setenv("AUTOMATION_API_URL", "https://service.example/api/automation")
    monkeypatch.setenv("AUTOMATION_KV_TOKEN", "kv-token")
    monkeypatch.delenv("AUTOMATION_RUN_MODE", raising=False)
    monkeypatch.setattr(
        agent_conversation,
        "GovernedConversations",
        MagicMock(side_effect=AssertionError("governed API used on a local run")),
    )

    dispatcher = _dispatcher(monkeypatch)

    assert dispatcher._governed is None
    assert dispatcher._cloud is None


def test_cloud_run_with_the_kv_store_still_uses_the_openhands_api(monkeypatch):
    cloud = _FakeCloud()
    monkeypatch.setenv("AUTOMATION_API_URL", "https://service.example/api/automation")
    monkeypatch.setenv("AUTOMATION_KV_TOKEN", "kv-token")
    monkeypatch.delenv("AUTOMATION_RUN_MODE", raising=False)
    monkeypatch.setattr(agent_conversation, "CloudConversations", lambda: cloud)
    monkeypatch.setenv("OPENHANDS_CLOUD_API_URL", "https://app.example")
    monkeypatch.delenv("AGENT_SERVER_URL", raising=False)
    monkeypatch.setenv("SESSION_API_KEY", "session")
    monkeypatch.setenv(
        "AUTOMATION_EVENT_PAYLOAD", json.dumps({"automation_id": "automation-1"})
    )

    dispatcher = agent_conversation.AgentConversationDispatcher()

    assert dispatcher._cloud is cloud
    assert dispatcher._governed is None


def test_governed_run_is_selected_without_an_agent_server_or_mode(monkeypatch):
    governed = _FakeGoverned()
    monkeypatch.setenv("AUTOMATION_API_URL", "https://service.example/api/automation")
    monkeypatch.setenv("AUTOMATION_KV_TOKEN", "kv-token")
    monkeypatch.delenv("AUTOMATION_RUN_MODE", raising=False)
    monkeypatch.delenv("AGENT_SERVER_URL", raising=False)
    monkeypatch.delenv("OPENHANDS_CLOUD_API_URL", raising=False)
    monkeypatch.setenv(
        "AUTOMATION_EVENT_PAYLOAD", json.dumps({"automation_id": "automation-1"})
    )
    monkeypatch.setattr(agent_conversation, "GovernedConversations", lambda: governed)

    dispatcher = agent_conversation.AgentConversationDispatcher()

    assert dispatcher._governed is governed
    assert dispatcher._cloud is None


def test_a_governed_run_reads_a_secret_from_its_environment(monkeypatch):
    monkeypatch.setenv("AUTOMATION_RUN_MODE", "governed")
    monkeypatch.setenv("AGENT_SERVER_URL", "http://sandbox-agent")
    monkeypatch.setenv("REVIEW_TOKEN", "saved-token")
    monkeypatch.setattr(
        "openhands.sdk.workspace.RemoteWorkspace",
        MagicMock(side_effect=AssertionError("read the sandbox agent server")),
    )

    assert github_client._load_secret("REVIEW_TOKEN") == "saved-token"


def test_a_governed_run_never_reads_a_secret_from_its_agent_server(monkeypatch):
    monkeypatch.setenv("AUTOMATION_RUN_MODE", "governed")
    monkeypatch.setenv("AGENT_SERVER_URL", "http://sandbox-agent")
    monkeypatch.delenv("REVIEW_TOKEN", raising=False)
    monkeypatch.setattr(
        "openhands.sdk.workspace.RemoteWorkspace",
        MagicMock(side_effect=AssertionError("read the sandbox agent server")),
    )
    monkeypatch.setattr(
        github_client,
        "urlopen",
        MagicMock(side_effect=AssertionError("read the sandbox agent server")),
    )

    with pytest.raises(ValueError, match="REVIEW_TOKEN is unavailable"):
        github_client._load_secret("REVIEW_TOKEN")


def test_governed_provenance_never_reads_the_sandbox_agent_server(monkeypatch):
    monkeypatch.setenv("AUTOMATION_RUN_MODE", "governed")
    monkeypatch.setenv("AGENT_SERVER_URL", "http://sandbox-agent")
    monkeypatch.setenv("AUTOMATION_API_URL", "https://service.example/api/automation")
    monkeypatch.setenv("AUTOMATION_KV_TOKEN", "kv-token")
    monkeypatch.setenv(
        "AUTOMATION_EVENT_PAYLOAD", json.dumps({"automation_id": "automation-1"})
    )
    dispatcher = agent_conversation.AgentConversationDispatcher()
    monkeypatch.setattr(
        dispatcher,
        "_agent_server_get",
        MagicMock(side_effect=AssertionError("read the sandbox agent server")),
    )

    assert dispatcher.llm_provenance("conversation") is None


def test_cloud_run_starts_a_new_subject_with_the_selected_profile(monkeypatch):
    # Arrange
    state = {}
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud()

    # Act
    with _cloud_dispatcher(monkeypatch, cloud) as dispatcher:
        result = dispatcher.deliver("repo:pr:7", "revision-1", "review it")

    # Assert
    assert result["disposition"] == "created"
    [started] = cloud.started
    assert started["profile"] == "11111111-1111-4111-8111-111111111111"
    assert state[_state_key("repo:pr:7")]["conversation_id"] == started["id"]


def test_cloud_run_does_not_start_a_second_conversation_while_one_is_starting(
    monkeypatch,
):
    # Arrange - the first delivery's conversation is not listed by the API yet
    state = {}
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud()
    with _cloud_dispatcher(monkeypatch, cloud) as dispatcher:
        dispatcher.deliver("repo:pr:7", "revision-1", "review it", head="sha-1")
        recorded = dict(state[_state_key("repo:pr:7")])

        # Act - a new revision arrives before it is
        result = dispatcher.deliver(
            "repo:pr:7", "revision-2", "review again", head="sha-2"
        )

    # Assert - nothing is started, and the record is left for the next trigger
    assert result["disposition"] == "in_progress"
    assert len(cloud.started) == 1
    assert state[_state_key("repo:pr:7")] == recorded


def test_cloud_run_sends_a_new_revision_to_the_subjects_conversation(monkeypatch):
    # Arrange
    state = {
        _state_key("repo:pr:7"): {
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "revision-1",
            "head": "sha-1",
        }
    }
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud({"sandbox_status": "RUNNING", "execution_status": "idle"})

    # Act
    with _cloud_dispatcher(monkeypatch, cloud) as dispatcher:
        result = dispatcher.deliver(
            "repo:pr:7", "revision-2", "review again", head="sha-2"
        )

    # Assert
    assert result["disposition"] == "resumed"
    assert cloud.sent == ["review again"]
    assert cloud.started == []


def test_cloud_run_replaces_a_conversation_whose_sandbox_is_gone(monkeypatch):
    # Arrange
    gone = "22222222-2222-4222-8222-222222222222"
    state = {
        _state_key("repo:pr:7"): {
            "conversation_id": gone,
            "delivery": "revision-1",
            "head": "sha-1",
        }
    }
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud({"sandbox_status": "MISSING", "execution_status": None})

    # Act
    with _cloud_dispatcher(monkeypatch, cloud) as dispatcher:
        result = dispatcher.deliver(
            "repo:pr:7", "revision-2", "review again", head="sha-2"
        )

    # Assert - the API does not start an id twice, so the subject gets a new one
    assert result["disposition"] == "created"
    [started] = cloud.started
    assert started["id"] != gone
    assert state[_state_key("repo:pr:7")]["conversation_id"] == started["id"]


def test_cloud_run_retries_a_delivery_whose_conversation_errored(monkeypatch):
    # Arrange
    state = {
        _state_key("repo:pr:7"): {
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "revision-1",
            "head": "sha-1",
        }
    }
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud({"sandbox_status": "RUNNING", "execution_status": "error"})

    # Act
    with _cloud_dispatcher(monkeypatch, cloud) as dispatcher:
        result = dispatcher.deliver("repo:pr:7", "revision-1", "review it", head="sha-1")

    # Assert
    assert result["disposition"] == "retried"
    assert cloud.sent == ["review it"]
    assert cloud.started == []
    assert state[_state_key("repo:pr:7")]["error_retries"] == 1


def test_cloud_run_stops_retrying_an_errored_delivery_after_the_bound(monkeypatch):
    # Arrange
    state = {
        _state_key("repo:pr:7"): {
            "conversation_id": "22222222-2222-4222-8222-222222222222",
            "delivery": "revision-1",
            "head": "sha-1",
            "error_retries": agent_conversation._MAX_ERROR_RETRIES,
        }
    }
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud({"sandbox_status": "RUNNING", "execution_status": "error"})

    # Act
    with _cloud_dispatcher(monkeypatch, cloud) as dispatcher:
        result = dispatcher.deliver("repo:pr:7", "revision-1", "review it", head="sha-1")

    # Assert
    assert result["disposition"] == "deduplicated"
    assert cloud.sent == []


def test_cloud_prompt_names_the_replacement_conversation(monkeypatch):
    """A prompt that names its conversation names the one actually started."""
    gone = "22222222-2222-4222-8222-222222222222"
    state = {
        _state_key("repo:pr:7"): {
            "conversation_id": gone,
            "delivery": "revision-1",
            "head": "sha-1",
        }
    }
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud({"sandbox_status": "MISSING", "execution_status": None})

    with _cloud_dispatcher(monkeypatch, cloud) as dispatcher:
        result = dispatcher.deliver(
            "repo:pr:7",
            "revision-2",
            lambda conversation_id: f"review as {conversation_id}",
            head="sha-2",
        )

    [started] = cloud.started
    assert started["prompt"] == f"review as {result['conversation_id']}"
    assert result["conversation_id"] != gone


def test_cloud_llm_provenance_reads_the_conversation_and_its_launch_profile(
    monkeypatch,
):
    launched = {
        "agent_profile_id": "11111111-1111-4111-8111-111111111111",
        "revision": 2,
    }
    profile = {
        "id": launched["agent_profile_id"],
        "name": "Code reviewer",
        "revision": 2,
        "llm_profile_ref": "review-sonnet",
    }
    conversation = {
        "llm_model": "anthropic/claude-sonnet-4-5",
        "launched_agent_profile": launched,
    }

    current = _cloud_dispatcher(monkeypatch, _FakeCloud(conversation, [profile]))
    edited = _cloud_dispatcher(
        monkeypatch, _FakeCloud(conversation, [{**profile, "revision": 3}])
    )
    unreadable = _cloud_dispatcher(monkeypatch, _FakeCloud(conversation, None))
    gone = _cloud_dispatcher(monkeypatch, _FakeCloud(None, [profile]))

    assert current.llm_provenance("conversation") == (
        "review-sonnet",
        "anthropic/claude-sonnet-4-5",
    )
    # An agent profile edited since launch, or one that cannot be read, cannot
    # name the LLM profile the conversation started with; its model is known.
    assert edited.llm_provenance("conversation") == (
        "unknown",
        "anthropic/claude-sonnet-4-5",
    )
    assert unreadable.llm_provenance("conversation") == (
        "unknown",
        "anthropic/claude-sonnet-4-5",
    )
    assert gone.llm_provenance("conversation") is None


def test_subject_conversation_is_this_automations_recorded_conversation(monkeypatch):
    state = {
        _state_key("repo:pr:7"): {
            "conversation_id": "22222222-2222-4222-8222-222222222222",
        }
    }
    _fake_kv(monkeypatch, state)
    dispatcher = _dispatcher(monkeypatch)

    assert (
        dispatcher.subject_conversation("repo:pr:7")
        == "22222222-2222-4222-8222-222222222222"
    )
    assert dispatcher.subject_conversation("repo:pr:8") is None


@pytest.mark.parametrize("status", [404, 500])
def test_local_llm_provenance_of_a_missing_conversation(monkeypatch, status):
    def urlopen(request, timeout):
        assert request.full_url.endswith("/api/conversations/conversation")
        assert request.get_header("X-session-api-key") == "session"
        raise HTTPError(request.full_url, status, "error", {}, None)

    monkeypatch.setattr(agent_conversation, "urlopen", urlopen)
    dispatcher = _dispatcher(monkeypatch)

    if status == 404:
        # A deleted conversation names no LLM, so nothing is attributed to it.
        assert dispatcher.llm_provenance("conversation") is None
    else:
        with pytest.raises(HTTPError):
            dispatcher.llm_provenance("conversation")


def test_cloud_error_retry_renders_the_prompt_for_its_conversation(monkeypatch):
    """A retried delivery still names the conversation it is sent to."""
    current = "22222222-2222-4222-8222-222222222222"
    state = {
        _state_key("repo:pr:7"): {
            "conversation_id": current,
            "delivery": "revision-1",
            "head": "sha-1",
        }
    }
    _fake_kv(monkeypatch, state)
    cloud = _FakeCloud({"sandbox_status": "RUNNING", "execution_status": "error"})

    with _cloud_dispatcher(monkeypatch, cloud) as dispatcher:
        result = dispatcher.deliver(
            "repo:pr:7",
            "revision-1",
            lambda conversation_id: f"review as {conversation_id}",
            head="sha-1",
        )

    assert result["disposition"] == "retried"
    assert cloud.sent == [f"review as {current}"]
