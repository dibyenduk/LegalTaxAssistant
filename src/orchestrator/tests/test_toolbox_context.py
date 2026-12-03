"""Regression tests for trusted Foundry context on raw toolbox requests."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main as orchestrator


class ToolboxContextTests(unittest.TestCase):
    def setUp(self):
        self.environment = patch.dict(os.environ, {
            "FOUNDRY_PROJECT_ENDPOINT": "https://example.services.ai.azure.com/api/projects/test",
            "DKWORKIQ_TOOLBOX_NAME": "test-toolbox",
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)
        orchestrator._toolbox_tools_cache.clear()
        self.addCleanup(orchestrator._toolbox_tools_cache.clear)

    @staticmethod
    def response(data):
        response = MagicMock()
        response.json.return_value = data
        return response

    def test_platform_headers_reach_discovery_and_calls_for_all_namespaces(self):
        for namespace in ("WorkIQUser", "WorkIQMail", "WorkIQOneDrive", "WorkIQCopilot"):
            with self.subTest(namespace=namespace):
                orchestrator._toolbox_tools_cache.clear()
                tool_name = namespace + "___test"
                definition = {"name": tool_name, "inputSchema": {"type": "object"}}
                context = MagicMock()
                context.platform_headers.return_value = {"x-agent-foundry-call-id": "trusted-call"}
                with (
                    patch.object(orchestrator, "get_request_context", return_value=context),
                    patch.object(orchestrator, "_token_provider", return_value="workload-token"),
                    patch.object(orchestrator.httpx, "Client") as client_class,
                ):
                    client = client_class.return_value.__enter__.return_value
                    client.post.side_effect = [
                        self.response({"result": {"tools": [definition]}}),
                        self.response({"result": {"content": [{"type": "text", "text": "ok"}]}}),
                    ]
                    self.assertEqual(orchestrator._call_toolbox_mcp(tool_name, {}), "ok")
                    self.assertEqual(client.post.call_count, 2)
                    for request in client.post.call_args_list:
                        self.assertEqual(
                            request.args[0],
                            "https://example.services.ai.azure.com/api/projects/test"
                            "/toolboxes/test-toolbox/mcp?api-version=v1",
                        )
                        headers = request.kwargs["headers"]
                        self.assertEqual(headers["x-agent-foundry-call-id"], "trusted-call")
                        self.assertEqual(headers["Authorization"], "Bearer workload-token")
                        self.assertEqual(headers["Foundry-Features"], "Toolboxes=V1Preview")
                    context.platform_headers.assert_called_once_with()
                    self.assertEqual(
                        client.post.call_args.kwargs["json"]["params"]["_meta"]["tools"],
                        [definition],
                    )

    def test_all_namespaces_share_discovery_but_keep_their_own_tool_metadata(self):
        names = [
            namespace + "___test"
            for namespace in ("WorkIQUser", "WorkIQMail", "WorkIQOneDrive", "WorkIQCopilot")
        ]
        definitions = [{"name": name, "inputSchema": {"type": "object"}} for name in names]
        context = MagicMock()
        context.platform_headers.side_effect = [
            {"x-agent-foundry-call-id": f"call-{index}"} for index in range(4)
        ]
        with (
            patch.object(orchestrator, "get_request_context", return_value=context),
            patch.object(orchestrator, "_token_provider", return_value="workload-token"),
            patch.object(orchestrator.httpx, "Client") as client_class,
        ):
            client = client_class.return_value.__enter__.return_value
            client.post.side_effect = [
                self.response({"result": {"tools": definitions}}),
                *[
                    self.response({"result": {"content": [{"type": "text", "text": name}]}})
                    for name in names
                ],
            ]
            for name in names:
                self.assertEqual(orchestrator._call_toolbox_mcp(name, {}), name)
        requests = client.post.call_args_list
        self.assertEqual(len(requests), 5)
        self.assertEqual(
            {request.args[0] for request in requests},
            {"https://example.services.ai.azure.com/api/projects/test"
             "/toolboxes/test-toolbox/mcp?api-version=v1"},
        )
        self.assertEqual(
            [request.kwargs["headers"]["x-agent-foundry-call-id"] for request in requests],
            ["call-0", "call-0", "call-1", "call-2", "call-3"],
        )
        for request, definition in zip(requests[1:], definitions):
            params = request.kwargs["json"]["params"]
            self.assertEqual(params["name"], definition["name"])
            self.assertEqual(params["_meta"]["tools"], [definition])

    def test_default_toolbox_and_legacy_endpoint_do_not_add_suffixes(self):
        with patch.dict(os.environ, {
            "AZURE_AI_PROJECT_ENDPOINT": "https://example.services.ai.azure.com/api/projects/test/",
        }, clear=True):
            self.assertEqual(
                orchestrator._get_toolbox_url(),
                "https://example.services.ai.azure.com/api/projects/test"
                "/toolboxes/DkWorkIQMail/mcp?api-version=v1",
            )

    def test_missing_project_endpoint_is_explicit(self):
        with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(
            ValueError, "Missing project endpoint",
        ):
            orchestrator._get_toolbox_url()

    def test_cached_definitions_do_not_cache_request_context(self):
        tool_name = "WorkIQUser___GetMyDetails"
        context = MagicMock()
        context.platform_headers.side_effect = [
            {"x-agent-foundry-call-id": "first-call"},
            {"x-agent-foundry-call-id": "second-call"},
        ]
        with (
            patch.object(orchestrator, "get_request_context", return_value=context),
            patch.object(orchestrator, "_token_provider", return_value="workload-token"),
            patch.object(orchestrator.httpx, "Client") as client_class,
        ):
            client = client_class.return_value.__enter__.return_value
            client.post.side_effect = [
                self.response({"result": {"tools": [{"name": tool_name}]}}),
                self.response({"result": {"content": [{"type": "text", "text": "first"}]}}),
                self.response({"result": {"content": [{"type": "text", "text": "second"}]}}),
            ]
            self.assertEqual(orchestrator._call_toolbox_mcp(tool_name, {}), "first")
            self.assertEqual(orchestrator._call_toolbox_mcp(tool_name, {}), "second")
            self.assertEqual(client.post.call_count, 3)
            self.assertEqual(
                [call.kwargs["headers"]["x-agent-foundry-call-id"] for call in client.post.call_args_list],
                ["first-call", "first-call", "second-call"],
            )

    def test_context_failure_prevents_outbound_requests(self):
        with (
            patch.object(
                orchestrator, "get_request_context", side_effect=RuntimeError("Missing context")
            ),
            patch.object(orchestrator, "_token_provider", return_value="workload-token"),
            patch.object(orchestrator.httpx, "Client") as client_class,
        ):
            with self.assertRaisesRegex(RuntimeError, "Missing context"):
                orchestrator._call_toolbox_mcp("WorkIQUser___GetMyDetails", {})
            client_class.assert_not_called()

    def test_remote_errors_are_not_reported_as_success(self):
        with (
            patch.object(orchestrator, "get_request_context") as request_context,
            patch.object(orchestrator, "_token_provider", return_value="workload-token"),
            patch.object(orchestrator.httpx, "Client") as client_class,
        ):
            request_context.return_value.platform_headers.return_value = {}
            client = client_class.return_value.__enter__.return_value
            client.post.side_effect = [
                self.response({"result": {"tools": [{"name": "WorkIQUser___GetMyDetails"}]}}),
                self.response({"error": {"message": "Delegated context rejected"}}),
            ]
            result = orchestrator._call_toolbox_mcp("WorkIQUser___GetMyDetails", {})
            self.assertEqual(result, "Error from toolbox: Delegated context rejected")

    def test_email_fetch_sends_required_id_and_requests_full_plain_text_body(self):
        tool_name = "WorkIQMail___GetMessage"
        definition = {
            "name": tool_name,
            "inputSchema": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "preferHtml": {"type": "boolean"},
                    "bodyPreviewOnly": {"type": "boolean"},
                },
                "required": ["id"],
            },
        }
        full_body = "Full email content beyond the search preview."
        with (
            patch.object(orchestrator, "get_request_context") as request_context,
            patch.object(orchestrator, "_token_provider", return_value="workload-token"),
            patch.object(orchestrator.httpx, "Client") as client_class,
        ):
            request_context.return_value.platform_headers.return_value = {
                "x-agent-foundry-call-id": "trusted-mail-call",
            }
            client = client_class.return_value.__enter__.return_value
            client.post.side_effect = [
                self.response({"result": {"tools": [definition]}}),
                self.response({"result": {"content": [{"type": "text", "text": full_body}]}}),
            ]
            result = orchestrator.get_email_message.func(message_id="graph-message-id")
        self.assertEqual(result, full_body)
        params = client.post.call_args.kwargs["json"]["params"]
        self.assertEqual(params["name"], tool_name)
        self.assertEqual(params["arguments"], {
            "id": "graph-message-id", "bodyPreviewOnly": False, "preferHtml": False,
        })
        self.assertEqual(params["_meta"]["tools"], [definition])
        self.assertEqual(
            client.post.call_args.kwargs["headers"]["x-agent-foundry-call-id"],
            "trusted-mail-call",
        )


if __name__ == "__main__":
    unittest.main()
