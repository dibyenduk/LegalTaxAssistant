import copy
from contextlib import redirect_stderr
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

SPEC = importlib.util.spec_from_file_location("bootstrap", Path(__file__).parents[1] / "bootstrap.py")
bootstrap = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bootstrap)


class CliTests(unittest.TestCase):
    def test_default_captures_json(self):
        completed = subprocess.CompletedProcess(["azd"], 0, '{"ready":true}', "")
        with patch.object(bootstrap.subprocess, "run", return_value=completed) as run:
            self.assertEqual(bootstrap.cli("azd", "version"), {"ready": True})
        self.assertTrue(run.call_args.kwargs["capture_output"])

    def test_streaming_inherits_output_and_does_not_parse_json(self):
        completed = subprocess.CompletedProcess(["pwsh"], 0)
        with patch.object(bootstrap.subprocess, "run", return_value=completed) as run:
            self.assertEqual(bootstrap.cli("pwsh", "-File", "setup.ps1", as_json=False, stream_output=True), "")
        self.assertFalse(run.call_args.kwargs["capture_output"])

    def test_streaming_failure_preserves_exit_code(self):
        completed = subprocess.CompletedProcess(["pwsh"], 7)
        with patch.object(bootstrap.subprocess, "run", return_value=completed), self.assertRaisesRegex(
            RuntimeError, r"exit code 7.*command output",
        ):
            bootstrap.cli("pwsh", "-File", "setup.ps1", as_json=False, stream_output=True)

    def test_json_and_streaming_are_incompatible(self):
        with patch.object(bootstrap.subprocess, "run") as run, self.assertRaises(ValueError):
            bootstrap.cli("pwsh", "-File", stream_output=True)
        run.assert_not_called()


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        self.settings = json.loads((bootstrap.ROOT / "config" / "deployment.example.json").read_text())
        self.env = {
            "AZURE_ENV_NAME": "client", "AZURE_LOCATION": "westus3",
            "AZURE_SUBSCRIPTION_ID": "sub", "AZURE_RESOURCE_GROUP": "rg-client",
            "AZURE_DEPLOYMENT_MODE": "Standard",
            "AZURE_AI_PROJECT_ID": "/subscriptions/sub/resourceGroups/rg-client/providers/Microsoft.CognitiveServices/accounts/ai/projects/prj",
            "AZURE_AI_PROJECT_ENDPOINT": "https://ai.services.ai.azure.com/api/projects/prj",
            "AZURE_CONTAINER_REGISTRY_ENDPOINT": "acr.azurecr.io",
            "AZURE_SEED_JOB_NAME": "seed", "AZURE_CONTAINER_APP_NAME": "mcp",
            "AZURE_COSMOS_ENDPOINT": "https://cosmos.documents.azure.com:443/",
        }

    def mock_cli(self, *args, **kwargs):
        if args[:3] == ("az", "account", "show"):
            return {"id": "sub"}
        if args[:3] == ("az", "provider", "show"):
            return "Registered"
        return ""

    def test_create_missing_foundry_resources_and_registry(self):
        with patch.object(bootstrap, "validate_seed"), patch.object(
            bootstrap, "cli", side_effect=self.mock_cli
        ), patch.object(bootstrap, "network_values", return_value={"BOOTSTRAP_DEPLOYMENT_MODE": "Standard"}), patch.object(
            bootstrap, "arm", return_value=None
        ), patch.object(bootstrap, "set_values") as save:
            bootstrap.preprovision(self.env, self.settings)
        values = save.call_args.args[0]
        for flag in ("REGISTRY", "FOUNDRY_ACCOUNT", "FOUNDRY_PROJECT", "MODEL"):
            self.assertEqual(values[f"BOOTSTRAP_CREATE_{flag}"], "true")
        self.assertEqual(values["BOOTSTRAP_FOUNDRY_RESOURCE_GROUP"], "rg-client")
        self.assertEqual(values["BOOTSTRAP_FOUNDRY_PROJECT_NAME"], "legal-tax")
        self.assertEqual(values["BOOTSTRAP_DEPLOYMENT_MODE"], "Standard")

    def test_foundry_override_changes_only_foundry_selection(self):
        self.settings["foundryAccountName"] = "replacement-foundry"
        self.env["AZURE_CONTAINER_REGISTRY_NAME"] = "existingacr"
        network = {"BOOTSTRAP_EXISTING_VNET_ID": "/existing/vnet"}
        for exists in (False, True):
            resources = [
                {"kind": "AIServices", "location": "northcentralus", "properties": {
                    "allowProjectManagement": True, "customSubDomainName": "replacement-foundry",
                }} if exists else None,
            ]
            if exists:
                resources += [{"identity": {"principalId": "mi"}}, {
                    "properties": {"model": {
                        "name": self.settings["modelName"], "version": self.settings["modelVersion"],
                    }},
                }]
            resources += [{"properties": {}}]
            with self.subTest(exists=exists), patch.object(
                bootstrap, "validate_seed"
            ), patch.object(bootstrap, "cli", side_effect=self.mock_cli), patch.object(
                bootstrap, "network_values", return_value=network
            ) as resolve_network, patch.object(bootstrap, "arm", side_effect=resources) as arm, patch.object(
                bootstrap, "set_values"
            ) as save:
                bootstrap.preprovision(self.env, self.settings)
            values = save.call_args.args[0]
            self.assertEqual(values["BOOTSTRAP_FOUNDRY_ACCOUNT_NAME"], "replacement-foundry")
            self.assertEqual(values["BOOTSTRAP_FOUNDRY_RESOURCE_GROUP"], "rg-client")
            self.assertEqual(values["BOOTSTRAP_FOUNDRY_PROJECT_NAME"], "legal-tax")
            self.assertEqual(values["AZURE_AI_PROJECT_ENDPOINT"],
                             "https://replacement-foundry.services.ai.azure.com/api/projects/legal-tax")
            self.assertEqual(values["AZURE_AI_PROJECT_ID"], arm.call_args_list[0].args[0] + "/projects/legal-tax")
            self.assertEqual(values["AZURE_CONTAINER_REGISTRY_NAME"], "existingacr")
            self.assertEqual(values["BOOTSTRAP_CREATE_REGISTRY"], "false")
            self.assertEqual(values["BOOTSTRAP_CREATE_FOUNDRY_ACCOUNT"], str(not exists).lower())
            self.assertEqual(values["BOOTSTRAP_EXISTING_VNET_ID"], "/existing/vnet")
            self.assertTrue(arm.call_args_list[-1].args[0].endswith("/registries/existingacr"))
            resolve_network.assert_called_once_with(self.env, self.settings)

    def test_prompt_agents_use_underlying_model_with_custom_deployment_name(self):
        from agents import provision_agents as agents

        env = {
            **self.env,
            "AZURE_AI_MODEL_DEPLOYMENT_NAME": "customer-chat",
            "BOOTSTRAP_MODEL_NAME": "gpt-5.1",
            "AZURE_CONTAINER_APP_FQDN": "example.test",
        }
        for verify_only in (False, True):
            with self.subTest(verify_only=verify_only), patch(
                "azure.identity.AzureCliCredential"
            ), patch("azure.ai.projects.AIProjectClient"), patch.object(
                agents, "wait_for_mcp_server"
            ), patch.object(agents, "provision_agent") as provision, patch.object(
                agents, "verify_agent"
            ) as verify:
                bootstrap.prompt_agents(env, verify_only=verify_only)
            self.assertEqual(provision.call_count, 0 if verify_only else 4)
            self.assertEqual(verify.call_count, 4)
            for call in verify.call_args_list:
                built = agents.build_agent_definition(
                    call.args[1], "https://example.test/sse"
                ).as_dict()
                self.assertEqual(built["model"], "customer-chat")
                self.assertEqual(built["reasoning"], {"effort": "none"})
                self.assertNotIn("temperature", built)
                self.assertNotIn("top_p", built)

    def test_repeat_reuses_dedicated_foundry_project_and_model(self):
        account = {"kind": "AIServices", "location": "northcentralus",
                   "properties": {"allowProjectManagement": True, "customSubDomainName": "custom-endpoint"}}
        existing = [account, {"identity": {"principalId": "mi"}},
                    {"properties": {"model": {"name": self.settings["modelName"],
                                              "version": self.settings["modelVersion"]}}},
                    {"properties": {}}]
        with patch.object(bootstrap, "validate_seed"), patch.object(
            bootstrap, "cli", side_effect=self.mock_cli
        ), patch.object(bootstrap, "network_values", return_value={}), patch.object(
            bootstrap, "arm", side_effect=existing
        ), patch.object(bootstrap, "set_values") as save:
            bootstrap.preprovision(self.env, self.settings)
        values = save.call_args.args[0]
        self.assertIn("https://custom-endpoint.", values["AZURE_AI_PROJECT_ENDPOINT"])
        for flag in ("REGISTRY", "FOUNDRY_ACCOUNT", "FOUNDRY_PROJECT", "MODEL"):
            self.assertEqual(values[f"BOOTSTRAP_CREATE_{flag}"], "false")

    def test_existing_account_missing_project_creates_only_project_and_model(self):
        account = {"kind": "AIServices", "location": "northcentralus",
                   "properties": {"allowProjectManagement": True, "customSubDomainName": "endpoint"}}
        with patch.object(bootstrap, "validate_seed"), patch.object(
            bootstrap, "cli", side_effect=self.mock_cli
        ), patch.object(bootstrap, "network_values", return_value={}), patch.object(
            bootstrap, "arm", side_effect=[account, None, None, None]
        ), patch.object(bootstrap, "set_values") as save:
            bootstrap.preprovision(self.env, self.settings)
        values = save.call_args.args[0]
        self.assertEqual(values["BOOTSTRAP_CREATE_FOUNDRY_ACCOUNT"], "false")
        self.assertEqual(values["BOOTSTRAP_CREATE_FOUNDRY_PROJECT"], "true")

    def test_only_http_404_is_absence(self):
        for status in (400, 401, 403, 404, 429, 500):
            with self.subTest(status=status), patch.object(bootstrap, "cli", return_value="token"), patch.object(
                bootstrap, "urlopen", side_effect=HTTPError("url", status, "failure", {}, None)
            ):
                if status == 404:
                    self.assertIsNone(bootstrap.arm("/test", optional=True))
                else:
                    with self.assertRaises(RuntimeError):
                        bootstrap.arm("/test", optional=True)

    def test_request_refuses_other_hosts_before_token_acquisition(self):
        with patch.object(bootstrap, "cli") as cli, self.assertRaises(ValueError):
            bootstrap.request_json("https://example.com/")
        cli.assert_not_called()

    def test_identity_confusion_fails_before_network_discovery(self):
        with patch.object(bootstrap, "validate_seed"), patch.object(
            bootstrap, "cli", return_value={"id": "other-sub"}
        ), patch.object(bootstrap, "network_values") as network, self.assertRaises(ValueError):
            bootstrap.preprovision(self.env, self.settings)
        network.assert_not_called()

    def test_seed_validation_happens_before_azure_calls(self):
        with patch.object(bootstrap, "validate_seed", side_effect=ValueError("invalid")), patch.object(
            bootstrap, "cli"
        ) as cli, self.assertRaises(ValueError):
            bootstrap.preprovision(self.env, self.settings)
        cli.assert_not_called()

    def test_missing_provider_stops_before_shared_setup(self):
        with patch.object(bootstrap, "validate_seed"), patch.object(
            bootstrap, "cli", side_effect=[{"id": "sub"}, "", "", "NotRegistered"]
        ), patch.object(bootstrap, "network_values") as network, self.assertRaises(ValueError):
            bootstrap.preprovision(self.env, self.settings)
        network.assert_not_called()

    def test_connection_mismatch_fails_without_put(self):
        with patch.object(bootstrap, "arm", return_value={"properties": {"target": "other"}}) as arm:
            with self.assertRaises(ValueError):
                bootstrap.ensure_connection("project", "name", {"target": "desired"})
        self.assertEqual(arm.call_count, 1)

    def test_existing_role_with_any_assignment_name_is_reused(self):
        role = {"properties": {"scope": "/scope", "principalId": "mi",
                              "roleDefinitionId": "/subscriptions/sub/providers/Microsoft.Authorization/roleDefinitions/role"}}
        with patch.object(bootstrap, "request_json", return_value={"value": [role]}), patch.object(
            bootstrap, "arm"
        ) as arm:
            bootstrap.assign_role("/scope", "mi", "role", "sub", "ServicePrincipal")
        arm.assert_not_called()

    def test_role_assignment_pagination_and_new_assignment(self):
        with patch.object(bootstrap, "request_json", side_effect=[
            {"value": [], "nextLink": "https://management.azure.com/next"}, {"value": []},
        ]) as request, patch.object(bootstrap, "arm") as arm:
            bootstrap.assign_role("/scope", "mi", "role", "sub", "ServicePrincipal")
        self.assertEqual(request.call_count, 2)
        self.assertEqual(arm.call_args.kwargs["body"]["properties"]["principalId"], "mi")
        self.assertEqual(arm.call_args.kwargs["method"], "PUT")

    def test_failed_or_timed_out_execution_is_not_success(self):
        with patch.object(bootstrap, "arm", return_value={"properties": {"status": "Failed"}}):
            with self.assertRaises(RuntimeError):
                bootstrap.wait_resource("job", execution=True)
        with patch.object(bootstrap.time, "monotonic", side_effect=[0, 901]):
            with self.assertRaises(TimeoutError):
                bootstrap.wait_resource("job", execution=True)

    def test_seed_payload_propagates_mode_and_cleans_secret_on_failure(self):
        for mode in ("Standard", "Demo"):
            self.settings["mode"] = mode
            job = {"location": "westus3", "properties": {"environmentId": "selected-env"}}
            app = {"properties": {"template": {"containers": [{"image": "acr.azurecr.io/mcp:1"}]}}}
            writes = []

            def arm(resource_id, **kwargs):
                if kwargs.get("method") == "PUT":
                    writes.append(copy.deepcopy(kwargs["body"]))
                    return {}
                if resource_id.endswith("/start"):
                    return {"name": "execution"}
                return app if "/containerApps/" in resource_id else job

            with self.subTest(mode=mode), patch.object(bootstrap, "validate_seed", return_value=b'{"users":[]}'), patch.object(
                bootstrap, "arm", side_effect=arm
            ), patch.object(bootstrap, "wait_resource", side_effect=[{}, RuntimeError("job failed"), {}]):
                with self.assertRaisesRegex(RuntimeError, "job failed"):
                    bootstrap.seed_users(self.env, self.settings)
            self.assertEqual(len(writes), 2)
            first = writes[0]["properties"]
            self.assertEqual(first["environmentId"], "selected-env")
            self.assertEqual(first["configuration"]["registries"][0]["identity"], "system")
            variables = first["template"]["containers"][0]["env"]
            self.assertIn({"name": "DEPLOYMENT_MODE", "value": mode}, variables)
            self.assertEqual(variables[-1], {"name": "SEED_USERS_BASE64", "secretRef": "seed-payload"})
            self.assertEqual(writes[-1]["properties"]["configuration"]["secrets"], [])
            self.assertNotIn("SEED_USERS_BASE64", str(writes[-1]))

    def test_seed_cleanup_after_initial_configuration_error(self):
        job = {"location": "westus3", "properties": {"environmentId": "env"}}
        app = {"properties": {"template": {"containers": [{"image": "acr.azurecr.io/mcp:1"}]}}}
        with patch.object(bootstrap, "validate_seed", return_value=b'{"users":[]}'), patch.object(
            bootstrap, "arm", side_effect=[job, app, RuntimeError("configuration failed"), {}]
        ) as arm, patch.object(bootstrap, "wait_resource"), self.assertRaisesRegex(RuntimeError, "configuration failed"):
            bootstrap.seed_users(self.env, self.settings)
        self.assertEqual(arm.call_args.kwargs["body"]["properties"]["configuration"]["secrets"], [])

    def test_mcp_ready_order_and_abort(self):
        for fail in (False, True):
            order = []

            def seed(*args):
                order.append("seed")
                if fail:
                    raise RuntimeError("seed failed")

            with self.subTest(fail=fail), patch.object(sys, "argv", ["bootstrap.py", "mcp-ready"]), patch.object(
                bootstrap, "config", return_value=self.settings
            ), patch.object(bootstrap, "env_values", return_value=self.env), patch.object(
                bootstrap, "seed_users", side_effect=seed
            ), patch.object(bootstrap, "prompt_agents", side_effect=lambda *a, **k: order.append("prompts")):
                if fail:
                    with self.assertRaises(RuntimeError):
                        bootstrap.main()
                else:
                    bootstrap.main()
            self.assertEqual(order, ["seed"] if fail else ["seed", "prompts"])

    def test_all_postprovision_phases_reject_mode_changes(self):
        self.settings["mode"] = "Demo"
        for phase in ("postprovision", "mcp-ready", "orchestrator-ready", "verify"):
            with self.subTest(phase=phase), patch.object(sys, "argv", ["bootstrap.py", phase]), patch.object(
                bootstrap, "config", return_value=self.settings
            ), patch.object(bootstrap, "env_values", return_value=self.env), self.assertRaisesRegex(ValueError, "mode"):
                bootstrap.main()

    def test_validate_config_runs_without_azure(self):
        with patch.object(sys, "argv", ["bootstrap.py", "validate-config"]), patch.object(
            bootstrap, "config", return_value=self.settings
        ), patch.object(bootstrap, "validate_seed"), patch.object(bootstrap, "env_values") as env:
            bootstrap.main()
        env.assert_not_called()

    def test_infrastructure_phase_bypasses_deployment_config_and_azd(self):
        path = Path("customer infrastructure.json")
        with patch.object(sys, "argv", [
            "bootstrap.py", "validate-infrastructure", "--infrastructure-file", str(path),
        ]), patch.object(bootstrap, "config") as config, patch.object(
            bootstrap, "env_values",
        ) as env, patch.object(bootstrap, "validate_customer_infrastructure") as validate:
            bootstrap.main()
        validate.assert_called_once_with(path)
        config.assert_not_called()
        env.assert_not_called()

    def test_infrastructure_argument_is_required_and_only_valid_for_its_phase(self):
        for arguments in (["validate-infrastructure"], ["validate-config", "--infrastructure-file", "file.json"]):
            with self.subTest(arguments=arguments), patch.object(sys, "argv", [
                "bootstrap.py", *arguments,
            ]), patch.object(bootstrap, "config") as config, patch.object(
                bootstrap, "cli",
            ) as cli, redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                bootstrap.main()
            self.assertEqual(error.exception.code, 2)
            config.assert_not_called()
            cli.assert_not_called()


class WorkIQTests(unittest.TestCase):
    def setUp(self):
        self.endpoint = "https://ai.services.ai.azure.com/api/projects/prj"
        self.env = {
            "AZURE_AI_PROJECT_ENDPOINT": self.endpoint,
            "AZURE_AI_PROJECT_ID": "/subscriptions/sub/resourceGroups/rg/providers/"
                                   "Microsoft.CognitiveServices/accounts/ai/projects/prj",
        }
        self.tools = [
            {
                "type": "mcp", "name": name, "server_label": name,
                "server_url": f"https://agent365.svc.cloud.microsoft/agents/servers/{server}",
                "project_connection_id": name,
            }
            for name, server in (
                ("WorkIQUser", "mcp_MeServer"), ("WorkIQMail", "mcp_MailTools"),
                ("WorkIQOneDrive", "mcp_OneDriveRemoteServer"), ("WorkIQCopilot", "mcp_M365Copilot"),
            )
        ]
        self.discovery = {"result": {"tools": [
            {"name": tool["name"] + "___TestTool"} for tool in self.tools
        ]}}

    def test_creates_one_toolbox_with_four_delegated_connections(self):
        def create(*args, **kwargs):
            self.assertEqual(args[:5], ("azd", "ai", "toolbox", "create", "DkWorkIQMail"))
            payload = json.loads(Path(args[args.index("--from-file") + 1]).read_text())
            self.assertEqual(payload, {"tools": self.tools})
            self.assertEqual(args[-3:], ("--project-endpoint", self.endpoint, "--no-prompt"))

        with patch.object(bootstrap, "ensure_connection") as connection, patch.object(
            bootstrap, "toolbox_tools", side_effect=[None, self.tools],
        ) as read, patch.object(bootstrap, "cli", side_effect=create) as cli, patch.object(
            bootstrap, "request_json", return_value=self.discovery,
        ) as request:
            bootstrap.ensure_workiq(self.env)
        cli.assert_called_once()
        self.assertEqual([call.args for call in read.call_args_list], [
            (self.endpoint, "DkWorkIQMail"), (self.endpoint, "DkWorkIQMail"),
        ])
        self.assertEqual(
            [call.args[1] for call in connection.call_args_list],
            [tool["name"] for tool in self.tools],
        )
        for call, tool in zip(connection.call_args_list, self.tools):
            self.assertEqual(call.args[0], self.env["AZURE_AI_PROJECT_ID"])
            self.assertEqual(call.args[2]["authType"], "UserEntraToken")
            self.assertEqual(call.args[2]["audience"], bootstrap.WORKIQ_AUDIENCE)
            self.assertEqual(call.args[2]["target"], tool["server_url"])
        request.assert_called_once_with(
            self.endpoint + "/toolboxes/DkWorkIQMail/mcp?api-version=v1", "POST",
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )

    def test_reuses_matching_toolbox_regardless_of_tool_order(self):
        tools = [{**tool, "extra_metadata": True} for tool in reversed(self.tools)]
        with patch.object(bootstrap, "ensure_connection"), patch.object(
            bootstrap, "toolbox_tools", return_value=tools,
        ), patch.object(bootstrap, "cli") as cli, patch.object(
            bootstrap, "request_json", return_value=self.discovery,
        ):
            bootstrap.ensure_workiq(self.env)
        cli.assert_not_called()

    def test_mismatched_toolbox_fails_without_overwriting_or_discovery(self):
        for change in ("missing", "extra", "duplicate", "connection", "target"):
            tools = copy.deepcopy(self.tools)
            if change == "missing":
                tools.pop()
            elif change == "extra":
                tools.append({**tools[0], "name": "Other"})
            elif change == "duplicate":
                tools[-1] = tools[0]
            elif change == "connection":
                tools[0]["project_connection_id"] = "OtherConnection"
            else:
                tools[0]["server_url"] = "https://other.example.com"
            with self.subTest(change=change), patch.object(
                bootstrap, "ensure_connection",
            ), patch.object(bootstrap, "toolbox_tools", return_value=tools), patch.object(
                bootstrap, "cli",
            ) as cli, patch.object(bootstrap, "request_json") as request, self.assertRaisesRegex(
                ValueError, "Published toolbox DkWorkIQMail differs",
            ):
                bootstrap.ensure_workiq(self.env)
            cli.assert_not_called()
            request.assert_not_called()

    def test_discovery_must_include_every_namespace(self):
        for discovery in (
            {"result": {"tools": []}},
            {"result": {"tools": self.discovery["result"]["tools"][:-1]}},
            {"error": {"message": "Delegated context rejected"}},
        ):
            with self.subTest(discovery=discovery), patch.object(
                bootstrap, "ensure_connection",
            ), patch.object(bootstrap, "toolbox_tools", return_value=self.tools), patch.object(
                bootstrap, "request_json", return_value=discovery,
            ), self.assertRaisesRegex(ValueError, "Tool discovery failed for DkWorkIQMail"):
                bootstrap.ensure_workiq(self.env)

    def test_creation_failure_is_not_reported_as_success(self):
        with patch.object(bootstrap, "ensure_connection"), patch.object(
            bootstrap, "toolbox_tools", return_value=None,
        ), patch.object(bootstrap, "cli", side_effect=RuntimeError("create failed")), patch.object(
            bootstrap, "request_json",
        ) as request, self.assertRaisesRegex(RuntimeError, "create failed"):
            bootstrap.ensure_workiq(self.env)
        request.assert_not_called()


class NetworkTests(unittest.TestCase):
    def setUp(self):
        self.settings = json.loads((bootstrap.ROOT / "config" / "deployment.example.json").read_text())
        self.env = {"AZURE_SUBSCRIPTION_ID": "sub", "AZURE_LOCATION": "westus3", "AZURE_ENV_NAME": "client"}
        self.vnet_id = "/subscriptions/sub/resourceGroups/shared-network/providers/Microsoft.Network/virtualNetworks/shared"
        self.zone_id = "/subscriptions/sub/resourceGroups/shared-dns/providers/Microsoft.Network/privateDnsZones/privatelink.documents.azure.com"
        self.aca_id = self.vnet_id + "/subnets/existing-app-subnet"
        self.pe_id = self.vnet_id + "/subnets/existing-endpoint-subnet"
        self.environment_id = "/subscriptions/sub/resourceGroups/shared-compute/providers/Microsoft.App/managedEnvironments/shared"
        self.handoff = {
            "vnetResourceId": self.vnet_id, "containerAppsSubnetResourceId": self.aca_id,
            "privateEndpointSubnetResourceId": self.pe_id, "containerAppsEnvironmentResourceId": self.environment_id,
            "cosmosPrivateDnsZoneResourceId": self.zone_id, "location": "westus3",
        }
        self.environment = {"location": "westus3", "properties": {
            "provisioningState": "Succeeded",
            "vnetConfiguration": {"infrastructureSubnetId": self.aca_id, "internal": False},
            "workloadProfiles": [{"name": "Consumption", "workloadProfileType": "Consumption"}],
        }}
        self.aca = {"id": self.aca_id, "properties": {
            "provisioningState": "Succeeded",
            "addressPrefix": "10.80.0.0/27",
            "delegations": [{"properties": {"serviceName": "Microsoft.App/environments"}}],
            "serviceAssociationLinks": [{"properties": {"link": self.environment_id}}],
            "ipConfigurations": [{"id": "/managed/nic"}],
        }}
        self.pe = {"id": self.pe_id, "properties": {
            "provisioningState": "Succeeded",
            "addressPrefix": "10.80.1.0/29", "privateEndpointNetworkPolicies": "Disabled",
        }}
        self.vnet = {"location": "westus3", "properties": {
            "provisioningState": "Succeeded",
            "addressSpace": {"addressPrefixes": ["10.80.0.0/16", "10.81.0.0/16"]},
        }}
        self.links = {"value": [{"properties": {
            "virtualNetwork": {"id": self.vnet_id}, "provisioningState": "Succeeded",
            "virtualNetworkLinkState": "Completed",
        }}]}
        self.resources = {
            self.vnet_id: self.vnet, self.aca_id: self.aca, self.pe_id: self.pe,
            self.zone_id: {"name": "privatelink.documents.azure.com"},
            self.zone_id + "/virtualNetworkLinks": self.links, self.environment_id: self.environment,
        }
        self.settings["infrastructureFile"] = "config/infrastructure.json"

    def get_resource(self, resource_id, **kwargs):
        self.assertNotIn("method", kwargs)
        self.assertNotIn("body", kwargs)
        return self.resources[resource_id]

    def resolve(self, *, payload=None, exists=True):
        with patch.object(Path, "is_file", return_value=exists), patch.object(
            Path, "read_text", return_value=json.dumps(self.handoff if payload is None else payload)
        ), patch.object(bootstrap, "arm", side_effect=self.get_resource):
            return bootstrap.network_values(self.env, self.settings)

    def test_standard_complete_handoff_resolves_read_only(self):
        before = copy.deepcopy(self.resources)
        result = self.resolve()
        self.assertEqual(result["BOOTSTRAP_DEPLOYMENT_MODE"], "Standard")
        self.assertEqual(result["BOOTSTRAP_EXISTING_ACA_ENVIRONMENT_ID"], self.environment_id)
        self.assertEqual(result["BOOTSTRAP_EXISTING_ACA_SUBNET_ID"], self.aca_id)
        self.assertEqual(result["BOOTSTRAP_EXISTING_PE_SUBNET_ID"], self.pe_id)
        self.assertEqual(self.resources, before)

    def test_standalone_validation_uses_same_read_only_resource_checks(self):
        before = copy.deepcopy(self.resources)
        with patch.object(Path, "is_file", return_value=True), patch.object(
            Path, "read_text", return_value=json.dumps(self.handoff),
        ), patch.object(bootstrap, "cli", return_value={"id": "sub"}) as cli, patch.object(
            bootstrap, "arm", side_effect=self.get_resource,
        ) as arm, patch.object(bootstrap, "set_values") as save, patch("builtins.print") as output:
            bootstrap.validate_customer_infrastructure(Path("customer.json"))
        cli.assert_called_once_with("az", "account", "show", "--output", "json")
        self.assertEqual(arm.call_count, 6)
        save.assert_not_called()
        self.assertEqual(self.resources, before)
        messages = "\n".join(call.args[0] for call in output.call_args_list)
        self.assertIn("Infrastructure configuration checks passed (read-only)", messages)
        for limitation in ("IP capacity", "NSG/route", "DNS forwarding", "write/join", "Policy", "quota"):
            self.assertIn(limitation, messages)

    def test_standalone_rejects_bad_file_before_azure_access(self):
        for data in ({}, {**self.handoff, "location": ""}, {**self.handoff, "vnetResourceId": "/bad-id"}):
            with self.subTest(data=data), patch.object(Path, "is_file", return_value=True), patch.object(
                Path, "read_text", return_value=json.dumps(data),
            ), patch.object(bootstrap, "cli") as cli, self.assertRaises(ValueError):
                bootstrap.validate_customer_infrastructure(Path("customer.json"))
            cli.assert_not_called()
        with patch.object(Path, "is_file", return_value=False), patch.object(
            bootstrap, "cli",
        ) as cli, self.assertRaises(ValueError):
            bootstrap.validate_customer_infrastructure(Path("missing.json"))
        cli.assert_not_called()

    def test_standalone_subscription_mismatch_does_not_change_context(self):
        with patch.object(Path, "is_file", return_value=True), patch.object(
            Path, "read_text", return_value=json.dumps(self.handoff),
        ), patch.object(bootstrap, "cli", return_value={"id": "other-sub"}) as cli, patch.object(
            bootstrap, "arm",
        ) as arm, self.assertRaisesRegex(ValueError, "az account set"):
            bootstrap.validate_customer_infrastructure(Path("customer.json"))
        cli.assert_called_once_with("az", "account", "show", "--output", "json")
        arm.assert_not_called()

    def test_standalone_api_failure_never_reports_success(self):
        with patch.object(Path, "is_file", return_value=True), patch.object(
            Path, "read_text", return_value=json.dumps(self.handoff),
        ), patch.object(bootstrap, "cli", return_value={"id": "sub"}), patch.object(
            bootstrap, "arm", side_effect=RuntimeError("HTTP 403"),
        ), patch("builtins.print") as output, self.assertRaisesRegex(RuntimeError, "403"):
            bootstrap.validate_customer_infrastructure(Path("customer.json"))
        self.assertFalse(any("checks passed" in call.args[0] for call in output.call_args_list))

    def test_standalone_configuration_failure_never_reports_success(self):
        self.links["value"] = []
        with patch.object(Path, "is_file", return_value=True), patch.object(
            Path, "read_text", return_value=json.dumps(self.handoff),
        ), patch.object(bootstrap, "cli", return_value={"id": "sub"}), patch.object(
            bootstrap, "arm", side_effect=self.get_resource,
        ), patch("builtins.print") as output, self.assertRaisesRegex(ValueError, "completed VNet link"):
            bootstrap.validate_customer_infrastructure(Path("customer.json"))
        self.assertFalse(any("checks passed" in call.args[0] for call in output.call_args_list))

    def test_standalone_accepts_resource_region_display_names(self):
        self.environment["location"] = "West US 3"
        self.vnet["location"] = "West US 3"
        with patch.object(Path, "is_file", return_value=True), patch.object(
            Path, "read_text", return_value=json.dumps(self.handoff),
        ), patch.object(bootstrap, "cli", return_value={"id": "sub"}), patch.object(
            bootstrap, "arm", side_effect=self.get_resource,
        ):
            bootstrap.validate_customer_infrastructure(Path("customer.json"))

    def test_infrastructure_cannot_move_on_repeat_deployment(self):
        for marker in ("AZURE_CONTAINER_APPS_ENVIRONMENT_RESOURCE_ID", "BOOTSTRAP_EXISTING_ACA_ENVIRONMENT_ID",
                       "AZURE_PRIVATE_ENDPOINT_SUBNET_ID", "BOOTSTRAP_EXISTING_PE_SUBNET_ID"):
            self.env[marker] = "/previous/resource"
            with self.subTest(marker=marker), self.assertRaisesRegex(ValueError, "in-place migration"):
                self.resolve()
            del self.env[marker]

    def test_handoff_validation_is_local_and_reusable(self):
        with patch.object(Path, "is_file", return_value=True), patch.object(
            Path, "read_text", return_value=json.dumps(self.handoff)
        ), patch.object(bootstrap, "arm") as arm:
            self.assertEqual(bootstrap.read_infrastructure(Path("example.json")), self.handoff)
        arm.assert_not_called()

    def test_repeat_without_file_reuses_saved_foundation_before_any_creation(self):
        self.settings["infrastructureFile"] = ""
        fields = {
            "AZURE_VNET_RESOURCE_ID": "vnetResourceId",
            "AZURE_CONTAINER_APPS_SUBNET_ID": "containerAppsSubnetResourceId",
            "AZURE_PRIVATE_ENDPOINT_SUBNET_ID": "privateEndpointSubnetResourceId",
            "AZURE_COSMOS_PRIVATE_DNS_ZONE_RESOURCE_ID": "cosmosPrivateDnsZoneResourceId",
            "AZURE_CONTAINER_APPS_ENVIRONMENT_RESOURCE_ID": "containerAppsEnvironmentResourceId",
        }
        self.env.update({key: self.handoff[field] for key, field in fields.items()})
        with patch.object(bootstrap, "cli") as cli, patch.object(Path, "read_text") as read, patch.object(
            bootstrap, "arm", side_effect=self.get_resource,
        ):
            result = bootstrap.network_values(self.env, self.settings)
        cli.assert_not_called()
        read.assert_not_called()
        self.assertEqual(result["BOOTSTRAP_EXISTING_ACA_ENVIRONMENT_ID"], self.environment_id)
        del self.env["AZURE_VNET_RESOURCE_ID"]
        with patch.object(bootstrap, "cli") as cli, self.assertRaisesRegex(ValueError, "incomplete"):
            self.resolve()
        cli.assert_not_called()

    def test_demo_clears_all_network_ids_without_azure_or_file_access(self):
        self.settings.update(mode="Demo", infrastructureFile="")
        with patch.object(bootstrap, "arm") as arm, patch.object(bootstrap, "cli") as cli, patch.object(Path, "read_text") as read:
            result = bootstrap.network_values(self.env, self.settings)
        arm.assert_not_called()
        cli.assert_not_called()
        read.assert_not_called()
        self.assertEqual(result["BOOTSTRAP_DEPLOYMENT_MODE"], "Demo")
        self.assertTrue(all(not value for key, value in result.items() if key != "BOOTSTRAP_DEPLOYMENT_MODE"))

    def test_standard_without_handoff_invokes_shared_setup_with_separate_group(self):
        self.settings["infrastructureFile"] = ""
        with patch.object(bootstrap, "cli") as cli:
            self.resolve()
        arguments = cli.call_args.args
        self.assertEqual(arguments[:3], ("pwsh", "-NoProfile", "-File"))
        self.assertEqual(arguments[arguments.index("-ResourceGroupName") + 1], "rg-client-shared")
        self.assertTrue(arguments[arguments.index("-OutputPath") + 1].endswith("infrastructure.json"))
        self.assertTrue(cli.call_args.kwargs["stream_output"])

    def test_automatic_setup_is_repeatable_and_failure_does_not_fall_back(self):
        self.settings["infrastructureFile"] = ""
        with patch.object(bootstrap, "cli", side_effect=RuntimeError("setup failed")), patch.object(
            bootstrap, "arm"
        ) as arm, self.assertRaisesRegex(RuntimeError, "setup failed"):
            self.resolve()
        arm.assert_not_called()

    def test_missing_and_partial_handoffs_fail_never_demo(self):
        with self.assertRaisesRegex(ValueError, "not found"):
            self.resolve(exists=False)
        for key in self.handoff:
            for value in ("", None):
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    self.resolve(payload={**self.handoff, key: value})
            incomplete = {name: value for name, value in self.handoff.items() if name != key}
            with self.assertRaises(ValueError):
                self.resolve(payload=incomplete)
        with self.assertRaises(ValueError):
            self.resolve(payload={**self.handoff, "unknown": "value"})

    def test_invalid_mode_demo_handoff_and_in_place_migration_fail_before_azure(self):
        cases = [
            ({**self.settings, "mode": "demo"}, self.env),
            ({**self.settings, "mode": "Demo"}, self.env),
            (self.settings, {**self.env, "AZURE_DEPLOYMENT_MODE": "Demo"}),
            (self.settings, {**self.env, "BOOTSTRAP_DEPLOYMENT_MODE": "Demo"}),
            (self.settings, {**self.env, "AZURE_COSMOS_ENDPOINT": "https://legacy.documents.azure.com"}),
        ]
        for settings, env in cases:
            with self.subTest(settings=settings, env=env), patch.object(bootstrap, "arm") as arm, patch.object(
                bootstrap, "cli"
            ) as cli, self.assertRaises(ValueError):
                bootstrap.network_values(env, settings)
            arm.assert_not_called()
            cli.assert_not_called()

    def test_handoff_ids_subscription_membership_and_region_are_validated(self):
        for key in ("vnetResourceId", "containerAppsSubnetResourceId", "privateEndpointSubnetResourceId",
                    "containerAppsEnvironmentResourceId", "cosmosPrivateDnsZoneResourceId"):
            for value in ("/bad-id", self.handoff[key].replace("/sub/", "/other/")):
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    self.resolve(payload={**self.handoff, key: value})
        with self.assertRaises(ValueError):
            self.resolve(payload={**self.handoff, "location": "eastus"})
        self.environment["properties"]["vnetConfiguration"]["infrastructureSubnetId"] = self.pe_id
        with self.assertRaisesRegex(ValueError, "differs"):
            self.resolve()

    def test_actual_subnet_ranges_and_size_are_validated(self):
        for cidr in ("10.80.0.0/28", "10.82.0.0/27", "20.0.0.0/27", "172.30.0.0/23"):
            with self.subTest(cidr=cidr), self.assertRaises(ValueError):
                self.aca["properties"]["addressPrefix"] = cidr
                self.resolve()

    def test_vnet_and_both_subnets_must_be_ready(self):
        for resource in (self.vnet, self.aca, self.pe):
            for state in ("Updating", "Failed", None):
                with self.subTest(resource=resource, state=state), self.assertRaisesRegex(
                    ValueError, "provisioningState Succeeded",
                ):
                    resource["properties"]["provisioningState"] = state
                    self.resolve()
            resource["properties"]["provisioningState"] = "Succeeded"

    def test_wrong_delegation_or_endpoint_policies_are_rejected(self):
        cases = [
            (self.aca, "delegations", []),
            (self.aca, "delegations", [{"properties": {"serviceName": "Microsoft.Web/serverFarms"}}]),
            (self.pe, "delegations", [{"properties": {"serviceName": "Microsoft.App/environments"}}]),
            (self.pe, "privateEndpointNetworkPolicies", "Enabled"),
        ]
        for subnet, key, value in cases:
            original = copy.deepcopy(subnet["properties"])
            with self.subTest(key=key), self.assertRaises(ValueError):
                subnet["properties"][key] = value
                self.resolve()
            subnet["properties"] = original

    def test_foreign_service_occupancy_is_rejected(self):
        self.aca["properties"]["serviceAssociationLinks"][0]["properties"]["link"] = "/foreign/environment"
        with self.assertRaisesRegex(ValueError, "occupied"):
            self.resolve()

    def test_container_apps_subnet_association_forms_are_accepted(self):
        for subnet_link in (self.aca_id, self.aca_id.replace("/providers/Microsoft.Network", "")):
            self.aca["properties"]["serviceAssociationLinks"] = [{"properties": {
                "link": subnet_link, "linkedResourceType": "Microsoft.App/environments",
                "provisioningState": "Succeeded",
            }}]
            self.aca["properties"]["resourceNavigationLinks"] = None
            with self.subTest(subnet_link=subnet_link):
                result = self.resolve()
                self.assertEqual(result["BOOTSTRAP_EXISTING_ACA_ENVIRONMENT_ID"], self.environment_id)

    def test_subnet_service_association_must_match_type_subnet_and_readiness(self):
        own = {
            "link": self.aca_id.replace("/providers/Microsoft.Network", ""),
            "linkedResourceType": "Microsoft.App/environments", "provisioningState": "Succeeded",
        }
        cases = [
            {**own, "link": "/other/subnet"},
            {**own, "linkedResourceType": "Microsoft.Web/serverFarms"},
            {**own, "linkedResourceType": ""},
            {**own, "provisioningState": "Updating"},
        ]
        for properties in cases:
            self.aca["properties"]["serviceAssociationLinks"] = [{"properties": properties}]
            with self.subTest(properties=properties), self.assertRaisesRegex(ValueError, "occupied"):
                self.resolve()
        self.aca["properties"]["serviceAssociationLinks"] = []
        self.aca["properties"]["resourceNavigationLinks"] = [{"properties": own}]
        with self.assertRaisesRegex(ValueError, "occupied"):
            self.resolve()

    def test_environment_must_be_ready_public_consumption_and_in_region(self):
        original = copy.deepcopy(self.environment)
        for key, value in (("provisioningState", "Updating"), ("publicNetworkAccess", "Disabled"),
                           ("workloadProfiles", []), ("workloadProfiles", None),
                           ("vnetConfiguration", {"internal": True}), ("vnetConfiguration", None)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.environment["properties"][key] = value
                self.resolve()
            self.environment.clear()
            self.environment.update(copy.deepcopy(original))
        self.environment["location"] = "eastus"
        with self.assertRaises(ValueError):
            self.resolve()

    def test_dns_link_must_exist_be_complete_and_target_vnet(self):
        original = copy.deepcopy(self.links)
        for key, value in (("virtualNetwork", {"id": "/other/vnet"}), ("provisioningState", "Updating"),
                           ("virtualNetworkLinkState", "InProgress")):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "completed VNet link"):
                self.links["value"][0]["properties"][key] = value
                self.resolve()
            self.links.clear()
            self.links.update(copy.deepcopy(original))
        self.links["value"] = []
        with self.assertRaisesRegex(ValueError, "completed VNet link"):
            self.resolve()

    def test_dns_pagination_and_custom_dns_warning(self):
        complete = copy.deepcopy(self.links)
        self.resources[self.zone_id + "/virtualNetworkLinks"] = {"value": [], "nextLink": "https://management.azure.com/next"}
        self.vnet["properties"]["dhcpOptions"] = {"dnsServers": ["10.80.4.4"]}
        with patch.object(bootstrap, "request_json", return_value=complete) as request, patch("builtins.print") as output:
            self.resolve()
        request.assert_called_once_with("https://management.azure.com/next")
        self.assertIn("custom DNS", output.call_args.args[0])

    def test_missing_or_inaccessible_existing_resources_fail_not_create(self):
        for status in (403, 404):
            with self.subTest(status=status), patch.object(
                bootstrap, "arm", side_effect=RuntimeError(f"GET failed: HTTP {status}")
            ), patch.object(Path, "is_file", return_value=True), patch.object(
                Path, "read_text", return_value=json.dumps(self.handoff)
            ), self.assertRaisesRegex(RuntimeError, str(status)):
                bootstrap.network_values(self.env, self.settings)

    def test_config_strict_schema_modes_and_legacy_settings(self):
        example = json.loads((bootstrap.ROOT / "config" / "deployment.example.json").read_text())
        cases = [
            ({**example, "mode": mode}, mode in ("Standard", "Demo"))
            for mode in ("Standard", "Demo", "demo", "", True)
        ]
        cases += [({**example, "reuseExistingNetwork": True}, False),
                  ({**example, "mode": "Demo", "infrastructureFile": "handoff.json"}, False)]
        cases += [
            ({**example, "foundryAccountName": name}, valid)
            for name, valid in (
                ("", True), ("replacement-foundry", True), ("ab", True), ("a" * 64, True),
                ("a", False), ("a" * 65, False), ("-account", False), ("account-", False),
                ("Uppercase", False), ("bad_name", False), ("bad/name", False),
                (" ", False), (None, False), (123, False),
            )
        ]
        for settings, valid in cases:
            with self.subTest(settings=settings), patch.object(Path, "is_file", return_value=True), patch.object(
                Path, "read_text", side_effect=[json.dumps(settings), json.dumps(example)]
            ):
                if valid:
                    self.assertEqual(bootstrap.config(), settings)
                else:
                    with self.assertRaises(ValueError):
                        bootstrap.config()

    def test_config_without_optional_foundry_name_keeps_deterministic_default(self):
        example = json.loads((bootstrap.ROOT / "config" / "deployment.example.json").read_text())
        legacy = {key: value for key, value in example.items() if key != "foundryAccountName"}
        with patch.object(Path, "is_file", return_value=True), patch.object(
            Path, "read_text", side_effect=[json.dumps(legacy), json.dumps(example)]
        ):
            settings = bootstrap.config()
        self.assertEqual(settings["foundryAccountName"], "")
        self.assertEqual({key: value for key, value in settings.items() if key != "foundryAccountName"}, legacy)


if __name__ == "__main__":
    unittest.main()
