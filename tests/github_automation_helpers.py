"""Exercise the actual shipped entrypoints with mocked GitHub/SDK boundaries."""

import contextlib
import importlib.util
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]

AUTOMATION_ID = "11111111-1111-4111-8111-111111111111"


def worker(name, tmp_path, monkeypatch, modules=None):
    """Load one automation bundle's worker in a scratch directory.

    The default `modules` set is the GitHub bundle's; pass the GitLab set for a
    GitLab bundle.
    """
    manifest = json.loads(
        (ROOT / f"automations/catalog/{name}/manifest.json").read_text()
    )
    bundle = tmp_path / name
    bundle.mkdir()
    for filename, source in manifest["setup"]["bundle"]["files"].items():
        (bundle / filename).write_text((ROOT / source).read_text())
    if modules is None:
        modules = (
            "agent_conversation",
            "main",
            "github_client",
            "maintainer_handoff",
            "qa_prompt",
            "worker",
        )
    for module in modules:
        monkeypatch.delitem(sys.modules, module, raising=False)
    monkeypatch.syspath_prepend(str(bundle))
    spec = importlib.util.spec_from_file_location("worker", bundle / "worker.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _GovernedHandler(BaseHTTPRequestHandler):
    """The run-scoped KV and conversation routes, and a log of every call."""

    def log_message(self, *args):
        pass

    def _reply(self, code, body):
        payload = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length)) if length else {}

    def do_GET(self):
        path = urlsplit(self.path).path
        app = self.server.app
        app["calls"].append(("GET", path))
        if path.startswith("/v1/kv/"):
            key = path.removeprefix("/v1/kv/")
            if key not in app["kv"]:
                return self._reply(404, {"detail": "not found"})
            return self._reply(200, {"value": app["kv"][key]})
        if path.startswith("/v1/conversations/"):
            conversation_id, _, suffix = path.removeprefix(
                "/v1/conversations/"
            ).partition("/")
            record = app["conversations"].get(conversation_id)
            if record is None:
                return self._reply(404, {"detail": "not found"})
            if suffix == "final_response":
                return self._reply(200, {"response": record["response"]})
            if suffix:
                return self._reply(404, {"detail": path})
            return self._reply(
                200,
                {
                    "conversation_id": conversation_id,
                    "execution_status": record["execution_status"],
                },
            )
        return self._reply(404, {"detail": path})

    def do_PUT(self):
        path = urlsplit(self.path).path
        self.server.app["calls"].append(("PUT", path))
        if not path.startswith("/v1/kv/"):
            return self._reply(404, {"detail": path})
        self.server.app["kv"][path.removeprefix("/v1/kv/")] = self._body()
        return self._reply(200, {})

    def do_POST(self):
        path = urlsplit(self.path).path
        body = self._body()
        app = self.server.app
        app["calls"].append(("POST", path))
        if path == "/v1/conversations":
            conversation_id = body["conversation_id"]
            app["starts"].append(body)
            app["conversations"][conversation_id] = {
                "execution_status": "running",
                "response": "",
            }
            return self._reply(
                201,
                {
                    "conversation_id": conversation_id,
                    "execution_status": "running",
                },
            )
        if path.startswith("/v1/conversations/"):
            conversation_id, _, suffix = path.removeprefix(
                "/v1/conversations/"
            ).partition("/")
            record = app["conversations"].get(conversation_id)
            if record is None:
                return self._reply(404, {"detail": "not found"})
            if suffix == "send":
                app["sends"].append(
                    {"id": conversation_id, "prompt": body["prompt"]}
                )
            elif suffix == "run":
                app["runs"].append(conversation_id)
            else:
                return self._reply(404, {"detail": path})
            record["execution_status"] = "running"
            return self._reply(
                200,
                {
                    "conversation_id": conversation_id,
                    "execution_status": "running",
                },
            )
        return self._reply(404, {"detail": path})


@contextlib.contextmanager
def governed_service(monkeypatch):
    """Serve the run-scoped API a governed job reaches, with no Agent Server.

    Yields the recorded calls: ``starts`` (start bodies), ``sends``, ``runs``,
    ``kv``, ``conversations``, and ``calls`` (every route this service saw).
    """
    state = {
        "conversations": {},
        "calls": [],
        "kv": {},
        "runs": [],
        "sends": [],
        "starts": [],
    }
    server = ThreadingHTTPServer(("127.0.0.1", 0), _GovernedHandler)
    server.app = state
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        # A governed job also carries its own sandbox Agent Server URL in
        # production; the mode variable is what names the governed path. The
        # URL is absent here so a fallback read fails loudly.
        monkeypatch.delenv("AGENT_SERVER_URL", raising=False)
        monkeypatch.delenv("OPENHANDS_CLOUD_API_URL", raising=False)
        monkeypatch.delenv("AUTOMATION_RUN_MODE", raising=False)
        monkeypatch.delenv("SESSION_API_KEY", raising=False)
        monkeypatch.setenv("AUTOMATION_API_URL", base)
        monkeypatch.setenv("AUTOMATION_KV_TOKEN", "run-kv-token")
        monkeypatch.setenv(
            "AUTOMATION_EVENT_PAYLOAD",
            json.dumps({"automation_id": AUTOMATION_ID}),
        )
        yield SimpleNamespace(**state, base=base)
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
