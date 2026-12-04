"""The conversations a run starts, wherever that run's sandbox puts them.

A bundle's worker runs in one of three places, and a conversation it starts
must outlive the run:

``local``
    The agent server that runs the bundle also hosts conversations. The worker
    may hand a conversation a directory it already prepared.

``cloud``
    The OpenHands API starts each conversation in a sandbox of its own, with
    the user's own model, secrets, and MCP servers. The conversation cannot see
    the worker's filesystem.

``governed``
    The automation service starts the conversation on the run's target in
    a separate sandbox. The conversation outlives the bundle worker.

``AUTOMATION_RUN_MODE`` names the place. The automation service sets it for
every run; a service from before the variable keeps the signal each mode
already used, so one module replaces the per-bundle environment heuristics.
"""

import json
import os
import uuid
from urllib.error import HTTPError
from urllib.request import Request, urlopen

# A conversation in one of these states has stopped taking turns. The two
# failure states are terminal too, but they carry no answer.
TERMINAL = {"idle", "finished", "error", "stuck"}
FAILED = {"error", "stuck"}

_MODE_ENV = "AUTOMATION_RUN_MODE"
_WORKSPACE_BASE = "/workspace"


def run_mode() -> str:
    """Which service hosts this run's conversations: local, cloud, or governed."""
    mode = os.environ.get(_MODE_ENV, "").strip()
    if mode in {"local", "cloud", "governed"}:
        return mode
    # A service before AUTOMATION_RUN_MODE: a cloud sandbox has the OpenHands
    # API and never the agent-server URL; anything else is a local Agent Canvas.
    if os.environ.get("OPENHANDS_CLOUD_API_URL") and not os.environ.get(
        "AGENT_SERVER_URL"
    ):
        return "cloud"
    return "local"


def _request(url, method="GET", body=None, headers=None):
    request = Request(
        url,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json", **(headers or {})},
        method=method,
    )
    with urlopen(request, timeout=90) as response:
        raw = response.read()
        return json.loads(raw) if raw.strip() else {}


def _session_key() -> str:
    return os.environ.get("SESSION_API_KEY") or os.environ.get(
        "OH_SESSION_API_KEYS_0", ""
    )


class RunConversations:
    """Start, poll, and read this run's agent conversations.

    The mode is read on every call, so a test or a caller may change the run's
    environment after importing this module.
    """

    @property
    def mode(self) -> str:
        return run_mode()

    @property
    def shared_workspace(self) -> bool:
        """Whether a conversation sees a directory the worker prepared.

        Only a local conversation runs on the worker's own filesystem. A cloud
        or governed conversation must fetch its own checkout.
        """
        return self.mode == "local"

    def start(
        self,
        prompt: str,
        *,
        title: str | None = None,
        workspace_dir=None,
        plugins=None,
    ) -> str:
        """Start one conversation with `prompt` as its first turn; return its id.

        `plugins` names reviewed plugin sources for a governed conversation.
        The automation service resolves and pins each source; a local, cloud,
        or untrusted source is refused there. The local and cloud routes take
        no plugin list.
        """
        if self.mode == "governed":
            return self._start_governed(prompt, title, plugins)
        if plugins:
            raise ValueError("plugin sources are only supported by a governed run")
        if self.mode == "cloud":
            return self._start_cloud(prompt, title)
        return self._start_local(prompt, title, workspace_dir)

    def state(self, conversation_id) -> str | None:
        """The conversation's execution status, or None when it is unknown."""
        if self.mode == "governed":
            record = self._governed(
                "GET", f"/v1/conversations/{conversation_id}"
            )
            return (record or {}).get("execution_status")
        record = self._openhands("GET", f"/api/conversations/{conversation_id}")
        return record.get("execution_status")

    def result(self, conversation_id) -> tuple[str, str]:
        """The conversation's status and, once it finished, its final answer.

        A turn that has not stopped reports `("running", "")`; a turn that
        failed keeps its failure status and reports no answer.
        """
        if self.mode == "cloud":
            return self._cloud_result(conversation_id)
        status = self.state(conversation_id) or "running"
        if status not in TERMINAL or status in FAILED:
            return status, ""
        return status, self.final_response(conversation_id)

    def final_response(self, conversation_id) -> str:
        """Read the last answer from a conversation that has stopped."""
        if self.mode == "cloud":
            return self._cloud_result(conversation_id)[1]
        if self.mode == "governed":
            record = self._governed(
                "GET", f"/v1/conversations/{conversation_id}/final_response"
            )
        else:
            record = self._openhands(
                "GET", f"/api/conversations/{conversation_id}/agent_final_response"
            )
        return (record or {}).get("response", "")

    def secret(self, name: str) -> str | None:
        """One named secret this run can reach, or None when it is not set.

        A governed bundle gets the run's profile secrets in its environment;
        the automation service resolves them from the target's profile.
        """
        value = os.environ.get(name)
        if value:
            return value
        if self.mode == "cloud":
            return self._cloud_secret(name)
        if self.mode == "governed":
            return None
        try:
            with urlopen(
                Request(
                    f"{self._local_base()}/api/settings/secrets/{name}",
                    headers={"X-Session-API-Key": _session_key()},
                ),
                timeout=90,
            ) as response:
                return response.read().decode().strip() or None
        except HTTPError as exc:
            if exc.code == 404:
                return None
            raise

    def _local_base(self) -> str:
        return os.environ["AGENT_SERVER_URL"].rstrip("/")

    def _openhands(self, method, path, body=None, extra_headers=None):
        if self.mode == "cloud":
            base = os.environ["OPENHANDS_CLOUD_API_URL"].rstrip("/")
            auth = {"Authorization": f"Bearer {os.environ.get('OPENHANDS_API_KEY', '')}"}
        else:
            base = self._local_base()
            auth = {"X-Session-API-Key": _session_key()}
        return _request(base + path, method, body, {**auth, **(extra_headers or {})})

    def _governed(self, method, path, body=None):
        base = os.environ.get("AUTOMATION_API_URL", "").rstrip("/")
        token = os.environ.get("AUTOMATION_KV_TOKEN", "")
        if not base or not token:
            raise RuntimeError(
                "A governed run needs AUTOMATION_API_URL and AUTOMATION_KV_TOKEN"
            )
        request = Request(
            base + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            method=method,
        )
        try:
            with urlopen(request, timeout=90) as response:
                raw = response.read()
        except HTTPError as exc:
            if method == "GET" and exc.code == 404:
                return None
            raise
        return json.loads(raw) if raw.strip() else {}

    def _start_governed(self, prompt, title, plugins) -> str:
        conversation_id = uuid.uuid4()
        body = {"conversation_id": str(conversation_id), "prompt": prompt}
        if title:
            body["title"] = title
        if plugins:
            body["plugins"] = plugins
        self._governed("POST", "/v1/conversations", body)
        return str(conversation_id)

    def _start_cloud(self, prompt, title) -> str:
        conversation_id = uuid.uuid4().hex
        body = {
            "conversation_id": conversation_id,
            "initial_message": {
                "role": "user",
                "content": [{"type": "text", "text": prompt}],
            },
        }
        if title:
            body["title"] = title
        if os.environ.get("AUTOMATION_AGENT_PROFILE_ID"):
            body["agent_profile_id"] = os.environ["AUTOMATION_AGENT_PROFILE_ID"]
        self._openhands("POST", "/api/v1/app-conversations", body)
        return conversation_id

    def _start_local(self, prompt, title, workspace_dir) -> str:
        settings = self._openhands(
            "GET", "/api/settings", extra_headers={"X-Expose-Secrets": "plaintext"}
        )
        body = {
            "agent": {
                "kind": "Agent",
                "llm": settings["agent_settings"]["llm"],
                "tools": [{"name": "terminal"}, {"name": "file_editor"}],
            },
            "workspace": {
                "kind": "LocalWorkspace",
                "working_dir": str(
                    workspace_dir
                    or os.environ.get("WORKSPACE_BASE", _WORKSPACE_BASE)
                ),
            },
            "initial_message": {"content": [{"text": prompt}]},
        }
        if title:
            body["title"] = title
        return self._openhands("POST", "/api/conversations", body)["id"]

    def _cloud_result(self, conversation_id) -> tuple[str, str]:
        found = self._openhands(
            "GET", f"/api/v1/app-conversations?ids={conversation_id}"
        )
        if not found:
            return "running", ""
        status = found[0].get("execution_status")
        if not status:
            updates = self._openhands(
                "GET",
                f"/api/v1/conversation/{conversation_id}/events/search"
                "?kind__eq=ConversationStateUpdateEvent"
                "&sort_order=TIMESTAMP_DESC&limit=100",
            )
            status = next(
                (
                    event.get("value")
                    for event in updates.get("items", [])
                    if event.get("key") == "execution_status"
                ),
                "running",
            )
        if status not in TERMINAL or status in FAILED:
            return status, ""
        events = self._openhands(
            "GET",
            f"/api/v1/conversation/{conversation_id}/events/search"
            "?sort_order=TIMESTAMP_DESC&limit=100",
        )
        for event in events.get("items", []):
            if event.get("source") != "agent":
                continue
            if event.get("kind") == "ActionEvent" and event.get("tool_name") == "finish":
                return status, (event.get("action") or {}).get("message", "")
            if event.get("kind") == "MessageEvent":
                parts = (event.get("llm_message") or {}).get("content") or []
                return status, "".join(part.get("text", "") for part in parts)
        return status, ""

    def _cloud_secret(self, name: str) -> str | None:
        token = _session_key()
        api = os.environ["OPENHANDS_CLOUD_API_URL"].rstrip("/")
        request = Request(
            f"{api}/api/v1/sandboxes/{os.environ['SANDBOX_ID']}"
            f"/settings/secrets/{name}",
            headers={"X-Session-API-Key": token},
        )
        try:
            with urlopen(request, timeout=90) as response:
                return response.read().decode().strip() or None
        except HTTPError as exc:
            if exc.code == 404:
                return None
            raise
