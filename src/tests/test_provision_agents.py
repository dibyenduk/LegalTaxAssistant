import copy
from contextlib import redirect_stdout
import io
import sys
import unittest
from unittest.mock import Mock, patch

from azure.core.exceptions import HttpResponseError, ResourceNotFoundError
from agents import provision_agents as agents


class PromptProvisionTests(unittest.TestCase):
    def setUp(self):
        self.definition = {
            "name": "TestAgent", "model": "chat", "instructions": "Help.",
            "tools": [{"type": "mcp", "server_label": "legal-tax-mcp",
                       "allowed_tools": ["get_user_role"], "require_approval": "never"}],
        }
        self.url = "https://example.test/sse"
        self.client = Mock()
        desired = agents.build_agent_definition(self.definition, self.url).as_dict()
        self.existing = Mock()
        self.existing.as_dict.return_value = {"versions": {"latest": {"definition": desired}}}
        self.client.agents.get.return_value = self.existing

    def test_unchanged_definition_does_not_create_version(self):
        result = agents.provision_agent(self.client, self.definition, self.url)
        self.assertIs(result, self.existing)
        self.client.agents.create_version.assert_not_called()
        agents.verify_agent(self.client, self.definition, self.url)

    def test_missing_agent_is_created(self):
        self.client.agents.get.side_effect = ResourceNotFoundError("missing")
        agents.provision_agent(self.client, self.definition, self.url)
        self.client.agents.create_version.assert_called_once()

    def test_access_error_is_not_treated_as_missing(self):
        self.client.agents.get.side_effect = HttpResponseError("forbidden")
        with self.assertRaises(HttpResponseError):
            agents.provision_agent(self.client, self.definition, self.url)
        self.client.agents.create_version.assert_not_called()

    def test_each_config_change_creates_version_and_fails_verify(self):
        for field in ("model", "instructions", "temperature", "top_p", "tools"):
            with self.subTest(field=field):
                client = Mock()
                old = copy.deepcopy(self.existing.as_dict.return_value)
                old["versions"]["latest"]["definition"][field] = "different"
                client.agents.get.return_value.as_dict.return_value = old
                agents.provision_agent(client, self.definition, self.url)
                client.agents.create_version.assert_called_once()
                with self.assertRaises(ValueError):
                    agents.verify_agent(client, self.definition, self.url)

    def test_ignores_response_metadata_not_extra_tools(self):
        actual = self.existing.as_dict.return_value["versions"]["latest"]["definition"]
        actual["service_metadata"] = "ignored"
        agents.verify_agent(self.client, self.definition, self.url)
        actual["tools"].append({"type": "web_search"})
        with self.assertRaises(ValueError):
            agents.verify_agent(self.client, self.definition, self.url)

    def test_unknown_tool_fails(self):
        self.definition["tools"][0]["type"] = "invalid"
        with self.assertRaises(ValueError):
            agents.build_agent_definition(self.definition, self.url)

    def test_health_timeout_stops_provisioning(self):
        with patch("time.time", side_effect=[0, 121]):
            with self.assertRaises(TimeoutError):
                agents.wait_for_mcp_server(self.url)

    def test_all_four_definitions_build(self):
        definitions = sorted(agents.DEFINITIONS_DIR.glob("*.yaml"))
        self.assertEqual(len(definitions), 4)
        for path in definitions:
            data = agents.load_agent_definition(str(path), "client-model")
            built = agents.build_agent_definition(data, self.url).as_dict()
            self.assertEqual(built["model"], "client-model")
            self.assertEqual(built["tools"][0]["server_url"], self.url)
            self.assertEqual(built["tools"][0]["allowed_tools"],
                             {"tool_names": data["tools"][0]["allowed_tools"]})

    def test_gpt51_omits_sampling_for_all_agents_with_custom_deployment_name(self):
        for path in sorted(agents.DEFINITIONS_DIR.glob("*.yaml")):
            with self.subTest(agent=path.name):
                data = agents.load_agent_definition(
                    str(path), "customer-chat", model_name="gpt-5.1"
                )
                built = agents.build_agent_definition(data, self.url).as_dict()
                self.assertEqual(built["model"], "customer-chat")
                self.assertEqual(built["reasoning"], {"effort": "none"})
                self.assertNotIn("temperature", built)
                self.assertNotIn("top_p", built)
                self.assertEqual(built["tools"][0]["server_url"], self.url)

    def test_gpt51_deployment_name_without_model_name_uses_compatible_options(self):
        path = agents.DEFINITIONS_DIR / "classifier_agent.yaml"
        data = agents.load_agent_definition(str(path), "gpt-5.1")
        built = agents.build_agent_definition(data, self.url).as_dict()
        self.assertEqual(built["reasoning"], {"effort": "none"})
        self.assertNotIn("temperature", built)
        self.assertNotIn("top_p", built)

    def test_other_models_preserve_configured_sampling(self):
        for path in sorted(agents.DEFINITIONS_DIR.glob("*.yaml")):
            with self.subTest(agent=path.name):
                original = agents.load_agent_definition(str(path), "customer-chat")
                data = agents.load_agent_definition(
                    str(path), "gpt-5.1", model_name="gpt-4o"
                )
                built = agents.build_agent_definition(data, self.url).as_dict()
                self.assertEqual(built["temperature"], original["temperature"])
                self.assertEqual(built["top_p"], original["top_p"])
                self.assertNotIn("reasoning", built)

    def test_reasoning_changes_are_provisioned_and_verified(self):
        self.definition["reasoning"] = {"effort": "none"}
        agents.provision_agent(self.client, self.definition, self.url)
        self.client.agents.create_version.assert_called_once()
        with self.assertRaises(ValueError):
            agents.verify_agent(self.client, self.definition, self.url)

    def test_cli_passes_underlying_model_for_custom_deployment_name(self):
        arguments = [
            "provision_agents.py", "--project-endpoint", "https://example.test",
            "--model", "customer-chat", "--model-name", "gpt-5.1",
            "--mcp-server-url", self.url, "--skip-health-check",
        ]
        with patch.object(sys, "argv", arguments), patch.object(
            agents, "DefaultAzureCredential"
        ), patch.object(agents, "AIProjectClient"), patch.object(
            agents, "provision_agent"
        ) as provision, patch.object(agents, "verify_agent"), redirect_stdout(io.StringIO()):
            agents.main()
        self.assertEqual(provision.call_count, 4)
        for call in provision.call_args_list:
            built = agents.build_agent_definition(call.args[1], self.url).as_dict()
            self.assertEqual(built["model"], "customer-chat")
            self.assertEqual(built["reasoning"], {"effort": "none"})
            self.assertNotIn("temperature", built)
            self.assertNotIn("top_p", built)


if __name__ == "__main__":
    unittest.main()
