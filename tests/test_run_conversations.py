"""The run's conversation host is chosen from its mode, not from stray URLs.

A governed bundle runs inside a sandbox whose own agent server is on
``AGENT_SERVER_URL``. A worker that guessed the host from that URL would start
a conversation the run's exit releases. These tests hold the mode contract:
``AUTOMATION_RUN_MODE`` decides, each host gets its own calls, and only a
local conversation shares the worker's filesystem.
"""

import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import run_conversations


class Service(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, data):
        output = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(output)))
        self.end_headers()
        self.wfile.write(output)

    def do_GET(self):
        url = urlsplit(self.path)
        path = url.path
        app = self.server.app
        if path == "/api/settings":
            return self.reply(
                {"agent_settings": {"llm": {"model": "m", "api_key": "k"}}}
            )
        if path == "/api/settings/secrets/GITLAB_TOKEN":
            output = b"saved-token"
            self.send_response(200)
            self.send_header("Content-Length", str(len(output)))
            self.end_headers()
            return self.wfile.write(output)
        if path == "/api/v1/app-conversations":
            return self.reply([{"execution_status": app["status"]}])
        if path.endswith("/events/search"):
            return self.reply(
                {
                    "items": [
                        {
                            "source": "agent",
                            "kind": "ActionEvent",
                            "tool_name": "finish",
                            "action": {"message": app["response"]},
                        }
                    ]
                }
            )
        if path.startswith("/v1/conversations/"):
            parts = path.strip("/").split("/")
            if len(parts) == 3:
                return self.reply({"conversation_id": parts[2], "execution_status": app["status"]})
            return self.reply({"response": app["response"]})
        if path.endswith("/agent_final_response"):
            return self.reply({"response": app["response"]})
        if path.startswith("/api/conversations/"):
            return self.reply({"execution_status": app["status"]})
        self.send_error(404, path)

    def do_POST(self):
        url = urlsplit(self.path)
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        app = self.server.app
        app["calls"].append((url.path, body))
        if url.path == "/v1/conversations":
            return self.reply({"conversation_id": body["conversation_id"]})
        if url.path == "/api/v1/app-conversations":
            return self.reply({"conversation_id": body["conversation_id"]})
        if url.path == "/api/conversations":
            return self.reply({"id": "local-conversation"})
        self.send_error(404, url.path)


class RunConversationsTests(unittest.TestCase):
    def setUp(self):
        self.environment = os.environ.copy()
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(self.environment)))
        for name in (
            "AGENT_SERVER_URL",
            "OPENHANDS_CLOUD_API_URL",
            "AUTOMATION_API_URL",
            "AUTOMATION_KV_TOKEN",
            "AUTOMATION_RUN_MODE",
        ):
            os.environ.pop(name, None)
        self.app = {"calls": [], "status": "running", "response": "the answer"}
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Service)
        self.server.app = self.app
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def test_a_governed_run_starts_and_reads_on_the_target(self):
        # Arrange: a governed bundle's env has its sandbox server too.
        os.environ["AUTOMATION_RUN_MODE"] = "governed"
        os.environ["AGENT_SERVER_URL"] = self.url
        os.environ["AUTOMATION_API_URL"] = self.url
        os.environ["AUTOMATION_KV_TOKEN"] = "run-token"
        conversations = run_conversations.RunConversations()

        # Act
        conversation_id = conversations.start("Review MR !7", title="GitLab review")

        # Assert
        path, body = self.app["calls"][-1]
        self.assertEqual(path, "/v1/conversations")
        self.assertEqual(body["prompt"], "Review MR !7")
        self.assertEqual(body["title"], "GitLab review")
        self.assertEqual(conversation_id, body["conversation_id"])
        self.assertFalse(conversations.shared_workspace)
        self.assertEqual(conversations.result(conversation_id), ("running", ""))
        self.app["status"] = "idle"
        self.assertEqual(
            conversations.result(conversation_id), ("idle", "the answer")
        )

    def test_a_local_run_uses_its_agent_server_and_shares_its_workspace(self):
        # Arrange
        os.environ["AUTOMATION_RUN_MODE"] = "local"
        os.environ["AGENT_SERVER_URL"] = self.url
        os.environ["SESSION_API_KEY"] = "session"
        conversations = run_conversations.RunConversations()

        # Act
        conversation_id = conversations.start("Review", workspace_dir="/tmp/tree")

        # Assert
        path, body = self.app["calls"][-1]
        self.assertEqual(path, "/api/conversations")
        self.assertEqual(body["workspace"]["working_dir"], "/tmp/tree")
        self.assertEqual(conversation_id, "local-conversation")
        self.assertTrue(conversations.shared_workspace)
        self.assertEqual(conversations.secret("GITLAB_TOKEN"), "saved-token")

    def test_a_cloud_run_uses_the_openhands_api(self):
        # Arrange: no mode, which is a service from before the variable.
        os.environ["OPENHANDS_CLOUD_API_URL"] = self.url
        os.environ["OPENHANDS_API_KEY"] = "cloud-key"
        conversations = run_conversations.RunConversations()

        # Act
        conversation_id = conversations.start("Review", title="Review")

        # Assert
        path, body = self.app["calls"][-1]
        self.assertEqual(path, "/api/v1/app-conversations")
        self.assertEqual(body["conversation_id"], conversation_id)
        self.assertFalse(conversations.shared_workspace)
        self.app["status"] = "finished"
        self.assertEqual(
            conversations.result(conversation_id), ("finished", "the answer")
        )

    def test_a_governed_run_without_the_service_names_what_is_missing(self):
        os.environ["AUTOMATION_RUN_MODE"] = "governed"
        with self.assertRaisesRegex(RuntimeError, "AUTOMATION_API_URL"):
            run_conversations.RunConversations().start("Review")

    def test_a_governed_start_carries_the_reviewed_plugins_it_was_given(self):
        # Arrange
        os.environ["AUTOMATION_RUN_MODE"] = "governed"
        os.environ["AUTOMATION_API_URL"] = self.url
        os.environ["AUTOMATION_KV_TOKEN"] = "run-token"
        plugins = [
            {
                "source": "github:acme/extensions",
                "repo_path": "skills/comment-cleanup",
            }
        ]

        # Act
        run_conversations.RunConversations().start("Clean the comments", plugins=plugins)

        # Assert
        path, body = self.app["calls"][-1]
        self.assertEqual(path, "/v1/conversations")
        self.assertEqual(body["plugins"], plugins)

    def test_a_local_run_refuses_a_plugin_source(self):
        # Arrange: only a governed target resolves a plugin source.
        os.environ["AUTOMATION_RUN_MODE"] = "local"
        os.environ["AGENT_SERVER_URL"] = self.url
        os.environ["SESSION_API_KEY"] = "session"
        conversations = run_conversations.RunConversations()

        # Act / Assert
        with self.assertRaisesRegex(ValueError, "only supported by a governed run"):
            conversations.start("Clean", plugins=[{"source": "github:acme/extensions"}])


if __name__ == "__main__":
    unittest.main()
