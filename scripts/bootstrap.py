"""Deployment lifecycle hooks and read-only infrastructure validation."""

from __future__ import annotations

import argparse
import base64
import hashlib
from ipaddress import IPv4Network
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
ARM = "https://management.azure.com"
AI_API = "2025-06-01"
CONNECTION_API = "2025-04-01-preview"
APP_API = "2024-03-01"
NETWORK_API = "2024-05-01"
DNS_API = "2024-06-01"
FOUNDRY_USER_ROLE = "53ca6127-db72-4b80-b1b0-d745d6d5456d"
ACR_PULL_ROLE = "7f951dda-4ed3-4680-a7ca-43fe172d538d"
WORKIQ_AUDIENCE = "ea9ffc3e-8a23-4a7d-836d-234d7c7565c1"
WORKIQ = (
    ("WorkIQUser", "mcp_MeServer", "microsoft-365-user-profile-mcp-frontier"),
    ("WorkIQMail", "mcp_MailTools", "microsoft-outlook-mail-mcp-frontier"),
    ("WorkIQOneDrive", "mcp_OneDriveRemoteServer", "microsoft-onedrive-mcp-frontier"),
    ("WorkIQCopilot", "mcp_M365Copilot", "microsoft-copilot-chat-frontier"),
)


def cli(*args: str, as_json: bool = True, stream_output: bool = False) -> Any:
    if stream_output and as_json:
        raise ValueError("Streaming command output requires as_json=False.")
    command = list(args)
    if os.name == "nt" and command[0] == "az":
        command[0] = "az.cmd"
    result = subprocess.run(command, cwd=ROOT, capture_output=not stream_output, text=True, check=False)
    if result.returncode:
        detail = result.stderr.strip() if result.stderr else "See command output above."
        raise RuntimeError(f"{args[0]} {args[1]} failed (exit code {result.returncode}): {detail}")
    if stream_output:
        return ""
    return json.loads(result.stdout) if as_json and result.stdout.strip() else result.stdout.strip()


def env_values() -> dict[str, str]:
    return cli("azd", "env", "get-values", "--output", "json")


def require(env: dict[str, str], key: str) -> str:
    value = env.get(key, "").strip()
    if not value:
        raise ValueError(f"{key} is missing. Run azd up (or provision) for this environment first.")
    return value


def set_values(values: dict[str, Any]) -> None:
    for key, value in values.items():
        cli("azd", "env", "set", key, str(value), as_json=False)


def config() -> dict[str, Any]:
    path = ROOT / "config" / "deployment.json"
    if not path.is_file():
        raise ValueError("Copy config/deployment.example.json to config/deployment.json and review it.")
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    example = json.loads((path.parent / "deployment.example.json").read_text(encoding="utf-8"))
    if not isinstance(data, dict) or set(data) - set(example) or set(example) - set(data) - {"foundryAccountName"}:
        raise ValueError("deployment.json must have the fields in deployment.example.json "
                         "(foundryAccountName is optional).")
    data.setdefault("foundryAccountName", "")
    for key, default in example.items():
        if type(data[key]) is not type(default):
            raise ValueError(f"Invalid type for deployment setting {key}.")
        if isinstance(default, str) and key not in ("infrastructureFile", "foundryAccountName") and not data[key].strip():
            raise ValueError(f"Deployment setting {key} cannot be empty.")
    if data["modelCapacity"] < 1:
        raise ValueError("modelCapacity must be positive.")
    validate_mode(data)
    for key in ("modelDeploymentName",):
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{1,63}", data[key]):
            raise ValueError(f"Invalid resource name in {key}.")
    if data["foundryAccountName"] and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}[a-z0-9]", data["foundryAccountName"]):
        raise ValueError("foundryAccountName must be empty or 2-64 lowercase letters, numbers or hyphens, "
                         "starting and ending with a letter or number.")
    return data


def request_json(
    url: str, method: str = "GET", body: dict[str, Any] | None = None,
    *, optional: bool = False,
) -> Any:
    parsed = urlparse(url)
    if parsed.scheme != "https" or not (
        parsed.netloc == "management.azure.com" or
        parsed.netloc.endswith(".services.ai.azure.com")
    ):
        raise ValueError("Only public-cloud ARM and Foundry service endpoints are supported.")
    resource = ARM + "/" if parsed.netloc == "management.azure.com" else "https://ai.azure.com"
    token = cli("az", "account", "get-access-token", "--resource", resource,
                "--query", "accessToken", "--output", "tsv", as_json=False)
    payload = json.dumps(body).encode("utf-8") if body is not None else None
    request = Request(url, data=payload, method=method, headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json",
    })
    try:
        with urlopen(request, timeout=90) as response:
            raw = response.read()
            return json.loads(raw) if raw else {}
    except HTTPError as error:
        if optional and error.code == 404:
            return None
        # Do not echo request bodies: the job configuration contains a user-data secret.
        raise RuntimeError(f"{method} {parsed.path} failed: HTTP {error.code}. "
                           "Check Azure permissions, policy, quota and service availability.") from error


def arm(resource_id: str, api: str = AI_API, **kwargs: Any) -> Any:
    return request_json(f"{ARM}{resource_id}?api-version={api}", **kwargs)


def validate_mode(settings: dict[str, Any]) -> str:
    mode = settings["mode"]
    if mode not in ("Standard", "Demo"):
        raise ValueError("mode must be Standard or Demo; public networking requires explicit Demo mode.")
    if mode == "Demo" and settings["infrastructureFile"]:
        raise ValueError("Demo mode cannot use a shared infrastructure handoff.")
    return mode


def private_ipv4_prefix(value: str, key: str) -> IPv4Network:
    private_ranges = [IPv4Network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
    try:
        prefix = IPv4Network(value)
    except ValueError as error:
        raise ValueError(f"{key} must be a valid IPv4 network CIDR with no host bits.") from error
    if not any(prefix.subnet_of(private) for private in private_ranges):
        raise ValueError(f"{key} must use an RFC1918 private IPv4 range.")
    return prefix


def validate_subnet_ranges(aca: IPv4Network, endpoint: IPv4Network) -> None:
    if aca.overlaps(endpoint):
        raise ValueError("The app and private endpoint subnets must not overlap.")
    if aca.prefixlen > 27 or endpoint.prefixlen > 29:
        raise ValueError("Container Apps requires /27 or larger; the private endpoint subnet requires /29 or larger.")
    if any(aca.overlaps(IPv4Network(cidr)) for cidr in ("172.30.0.0/16", "172.31.0.0/16")):
        raise ValueError("The Container Apps subnet overlaps a reserved Container Apps address range.")


def network_resource_id(value: str, subscription: str, resource_type: str) -> str:
    match = re.fullmatch(
        r"/subscriptions/([^/]+)/resourceGroups/([^/]+)/providers/Microsoft\.Network/"
        + resource_type + r"/([^/]+)", value, re.IGNORECASE,
    )
    if not match or match[1].lower() != subscription.lower():
        raise ValueError(f"Supply an existing {resource_type} ARM resource ID in the selected subscription.")
    return value


def subnet_vnet_id(value: str, subscription: str) -> str:
    network_resource_id(value, subscription, r"virtualNetworks/[^/]+/subnets")
    return value.rsplit("/", 2)[0]


def validate_environment(environment: dict[str, Any], location: str) -> str:
    properties = environment["properties"]
    if (environment["location"].lower().replace(" ", "") != location.lower().replace(" ", "")
            or properties.get("provisioningState") != "Succeeded"):
        raise ValueError("The supplied Container Apps environment must be ready and in AZURE_LOCATION.")
    network = properties.get("vnetConfiguration") or {}
    if (not network.get("infrastructureSubnetId") or network.get("internal")
            or properties.get("publicNetworkAccess") == "Disabled"):
        raise ValueError("The supplied Container Apps environment needs a custom VNet and public ingress for Foundry.")
    if not any(profile.get("name") == "Consumption" and profile.get("workloadProfileType") == "Consumption"
               for profile in properties.get("workloadProfiles") or []):
        raise ValueError("The supplied environment needs a Consumption workload profile named Consumption.")
    return network["infrastructureSubnetId"]


def read_infrastructure(
    path: Path, *, subscription: str | None = None, location: str | None = None,
) -> dict[str, str]:
    if not path.is_file():
        raise ValueError("Infrastructure handoff file not found. Supply a complete file or leave infrastructureFile empty.")
    return validate_infrastructure(
        json.loads(path.read_text(encoding="utf-8-sig")), subscription=subscription, location=location,
    )


def validate_infrastructure(
    infrastructure: Any, *, subscription: str | None = None, location: str | None = None,
) -> dict[str, str]:
    fields = {
        "vnetResourceId", "containerAppsSubnetResourceId", "privateEndpointSubnetResourceId",
        "containerAppsEnvironmentResourceId", "cosmosPrivateDnsZoneResourceId", "location",
    }
    if (not isinstance(infrastructure, dict) or set(infrastructure) != fields
            or any(not isinstance(value, str) or not value.strip() for value in infrastructure.values())):
        raise ValueError("Infrastructure handoff must contain exactly the five resource IDs and location; partial handoffs are unsupported.")
    if location and infrastructure["location"].lower() != location.lower():
        raise ValueError("Infrastructure handoff location differs from AZURE_LOCATION.")
    vnet_id = infrastructure["vnetResourceId"]
    vnet_match = re.fullmatch(
        r"/subscriptions/([^/]+)/resourceGroups/[^/]+/providers/Microsoft\.Network/virtualNetworks/[^/]+",
        vnet_id, re.IGNORECASE,
    )
    if not vnet_match:
        raise ValueError("Supply a complete VNet ARM resource ID.")
    subscription = subscription or vnet_match[1]
    zone_id = infrastructure["cosmosPrivateDnsZoneResourceId"]
    aca_id = infrastructure["containerAppsSubnetResourceId"]
    endpoint_id = infrastructure["privateEndpointSubnetResourceId"]
    supplied_environment_id = infrastructure["containerAppsEnvironmentResourceId"]
    match = re.fullmatch(
        r"/subscriptions/([^/]+)/resourceGroups/[^/]+/providers/Microsoft\.App/managedEnvironments/[^/]+",
        supplied_environment_id, re.IGNORECASE,
    )
    if not match or match[1].lower() != subscription.lower():
        raise ValueError("Supply an existing Container Apps environment ARM ID in the selected subscription.")
    for subnet_id in (aca_id, endpoint_id):
        if subnet_vnet_id(subnet_id, subscription).lower() != vnet_id.lower():
            raise ValueError("All handoff subnets and the environment must use the supplied VNet.")
    network_resource_id(vnet_id, subscription, "virtualNetworks")
    network_resource_id(zone_id, subscription, "privateDnsZones")
    if zone_id.rsplit("/", 1)[-1].lower() != "privatelink.documents.azure.com":
        raise ValueError("The existing Cosmos DNS zone must be named privatelink.documents.azure.com.")
    if aca_id.lower() == endpoint_id.lower():
        raise ValueError("The app and private endpoint subnets must be separate.")
    return infrastructure


def network_values(env: dict[str, str], settings: dict[str, Any]) -> dict[str, str]:
    mode = validate_mode(settings)
    modes = [env[key] for key in ("AZURE_DEPLOYMENT_MODE", "BOOTSTRAP_DEPLOYMENT_MODE") if env.get(key)]
    if any(previous != mode for previous in modes):
        raise ValueError("Changing Standard/Demo mode requires a new azd environment; automatic migration is unsupported.")
    if not modes and env.get("AZURE_COSMOS_ENDPOINT"):
        raise ValueError("This legacy environment has no mode marker. Use a new azd environment; plan any data migration separately.")
    values = {
        "BOOTSTRAP_DEPLOYMENT_MODE": mode,
        "BOOTSTRAP_EXISTING_VNET_ID": "",
        "BOOTSTRAP_EXISTING_ACA_SUBNET_ID": "",
        "BOOTSTRAP_EXISTING_PE_SUBNET_ID": "",
        "BOOTSTRAP_EXISTING_COSMOS_DNS_ZONE_ID": "",
        "BOOTSTRAP_EXISTING_ACA_ENVIRONMENT_ID": "",
    }
    if mode == "Demo":
        print("WARNING: Demo enables public Cosmos access from all networks with Entra/RBAC authentication. "
              "Use non-sensitive test data only; the public MCP endpoint lacks caller authorization.")
        return values
    subscription = require(env, "AZURE_SUBSCRIPTION_ID")
    location = require(env, "AZURE_LOCATION")
    name = require(env, "AZURE_ENV_NAME")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,62}[a-zA-Z0-9]|[a-zA-Z0-9]", name):
        raise ValueError("Use an azd environment name with 1-64 letters, numbers or hyphens.")
    locked_ids = {
        "vnetResourceId": ("AZURE_VNET_RESOURCE_ID", "BOOTSTRAP_EXISTING_VNET_ID"),
        "containerAppsSubnetResourceId": ("AZURE_CONTAINER_APPS_SUBNET_ID", "BOOTSTRAP_EXISTING_ACA_SUBNET_ID"),
        "privateEndpointSubnetResourceId": ("AZURE_PRIVATE_ENDPOINT_SUBNET_ID", "BOOTSTRAP_EXISTING_PE_SUBNET_ID"),
        "cosmosPrivateDnsZoneResourceId": ("AZURE_COSMOS_PRIVATE_DNS_ZONE_RESOURCE_ID", "BOOTSTRAP_EXISTING_COSMOS_DNS_ZONE_ID"),
        "containerAppsEnvironmentResourceId": ("AZURE_CONTAINER_APPS_ENVIRONMENT_RESOURCE_ID", "BOOTSTRAP_EXISTING_ACA_ENVIRONMENT_ID"),
    }
    saved = {field: next((env[key] for key in keys if env.get(key)), "") for field, keys in locked_ids.items()}
    if settings["infrastructureFile"]:
        infrastructure = read_infrastructure(
            (ROOT / settings["infrastructureFile"]).resolve(), subscription=subscription, location=location,
        )
    elif any(saved.values()):
        if not all(saved.values()):
            raise ValueError("Saved shared infrastructure IDs are incomplete. Restore the complete handoff before retrying.")
        infrastructure = validate_infrastructure({**saved, "location": location}, subscription=subscription, location=location)
    else:
        if not modes:
            set_values({"BOOTSTRAP_DEPLOYMENT_MODE": mode})
        token = hashlib.sha256(f"{subscription}:{name}:{location}".encode()).hexdigest()[:13]
        path = ROOT / ".azure" / name / "infrastructure.json"
        print(f"Preparing Standard shared infrastructure in rg-{name}-shared; this can take several minutes.", flush=True)
        cli("pwsh", "-NoProfile", "-File", str(ROOT / "scripts" / "setup-shared-infrastructure.ps1"),
            "-SubscriptionId", subscription, "-ResourceGroupName", f"rg-{name}-shared",
            "-Location", location, "-Name", f"lt-{token}", "-OutputPath", str(path),
            as_json=False, stream_output=True)
        infrastructure = read_infrastructure(path, subscription=subscription, location=location)
    for field, keys in locked_ids.items():
        if any(env.get(key) and env[key].lower() != infrastructure[field].lower() for key in keys):
            raise ValueError("Changing shared infrastructure requires a new azd environment; in-place migration is unsupported.")
    return {**values, **validate_network_resources(infrastructure, location)}


def validate_network_resources(infrastructure: dict[str, str], location: str) -> dict[str, str]:
    vnet_id = infrastructure["vnetResourceId"]
    aca_id = infrastructure["containerAppsSubnetResourceId"]
    endpoint_id = infrastructure["privateEndpointSubnetResourceId"]
    zone_id = infrastructure["cosmosPrivateDnsZoneResourceId"]
    supplied_environment_id = infrastructure["containerAppsEnvironmentResourceId"]
    print(f"Checking Container Apps environment: {supplied_environment_id}", flush=True)
    infrastructure_id = validate_environment(arm(supplied_environment_id, api=APP_API), location)
    if aca_id.lower() != infrastructure_id.lower():
        raise ValueError("The handoff app subnet differs from the environment's infrastructure subnet.")
    print("[PASS] Environment is ready, in the selected region, VNet-integrated and supports public ingress/Consumption.", flush=True)
    print(f"Checking VNet and both subnets: {vnet_id}", flush=True)
    vnet = arm(vnet_id, api=NETWORK_API)
    if vnet["location"].lower().replace(" ", "") != location.lower().replace(" ", ""):
        raise ValueError("The existing VNet must be in AZURE_LOCATION (the Container Apps/private endpoint region).")
    properties = vnet["properties"]
    if properties.get("provisioningState") != "Succeeded":
        raise ValueError("The existing VNet must have provisioningState Succeeded.")
    address_spaces = [IPv4Network(prefix) for prefix in properties["addressSpace"]["addressPrefixes"]
                      if ":" not in prefix]
    if not address_spaces:
        raise ValueError("The existing VNet must have IPv4 address space.")
    selected = [arm(subnet_id, api=NETWORK_API) for subnet_id in (aca_id, endpoint_id)]
    aca, endpoint = selected
    aca_properties, endpoint_properties = aca["properties"], endpoint["properties"]
    actual_prefixes = []
    for subnet in selected:
        if subnet["properties"].get("provisioningState") != "Succeeded":
            raise ValueError(f"Selected subnet {subnet['id']} must have provisioningState Succeeded.")
        cidrs = subnet["properties"].get("addressPrefixes", [])
        if subnet["properties"].get("addressPrefix"):
            cidrs = [subnet["properties"]["addressPrefix"], *cidrs]
        ipv4_cidrs = [cidr for cidr in cidrs if ":" not in cidr]
        if len(ipv4_cidrs) != 1:
            raise ValueError("Each selected subnet must have exactly one IPv4 address prefix.")
        prefix = private_ipv4_prefix(ipv4_cidrs[0], "Selected subnet")
        if not any(prefix.subnet_of(space) for space in address_spaces):
            raise ValueError("Selected subnet address space is outside the existing VNet.")
        actual_prefixes.append(prefix)
    actual_aca, actual_endpoint = actual_prefixes
    validate_subnet_ranges(actual_aca, actual_endpoint)
    delegations = aca_properties.get("delegations", [])
    if not delegations or any(
        delegation["properties"]["serviceName"].lower() != "microsoft.app/environments"
        for delegation in delegations
    ):
        raise ValueError("The existing Container Apps subnet must be delegated only to Microsoft.App/environments.")
    if endpoint_properties.get("delegations"):
        raise ValueError("The existing private endpoint subnet must not be delegated.")
    if endpoint_properties.get("privateEndpointNetworkPolicies") != "Disabled":
        raise ValueError("Disable private endpoint network policies on the existing endpoint subnet before deployment.")

    environment_id = supplied_environment_id.lower()
    if aca_properties.get("privateEndpoints") or aca_properties.get("applicationGatewayIPConfigurations"):
        raise ValueError("The Container Apps subnet is occupied by another service.")
    subnet_links = {aca_id.lower(), aca_id.lower().replace("/providers/microsoft.network", "", 1)}
    for key in ("serviceAssociationLinks", "resourceNavigationLinks"):
        for link in aca_properties.get(key) or []:
            link_properties = link["properties"]
            linked_id = link_properties.get("link", "").lower()
            # Container Apps can associate back to its subnet, with the network provider segment omitted.
            subnet_association = (
                key == "serviceAssociationLinks"
                and link_properties.get("linkedResourceType", "").lower() == "microsoft.app/environments"
                and linked_id in subnet_links
                and link_properties.get("provisioningState") == "Succeeded"
            )
            if linked_id != environment_id and not subnet_association:
                raise ValueError("The Container Apps subnet is occupied by another environment/service.")

    print(f"[PASS] VNet/subnet membership, CIDRs ({actual_aca}, {actual_endpoint}), sizes, delegation, policies and service occupancy.", flush=True)
    print(f"Checking Cosmos private DNS zone and VNet link: {zone_id}", flush=True)
    arm(zone_id, api=DNS_API)
    page = arm(f"{zone_id}/virtualNetworkLinks", api=DNS_API)
    linked = False
    while page is not None:
        for link in page["value"]:
            link_properties = link["properties"]
            if (link_properties["virtualNetwork"]["id"].lower() == vnet_id.lower()
                    and link_properties.get("provisioningState") == "Succeeded"
                    and link_properties.get("virtualNetworkLinkState") == "Completed"):
                linked = True
        next_link = page.get("nextLink")
        page = request_json(next_link) if next_link else None
    if not linked:
        raise ValueError("The existing Cosmos private DNS zone needs a completed VNet link to the selected VNet.")
    print("[PASS] Cosmos private DNS zone exists and has a completed link to the selected VNet.", flush=True)
    if properties.get("dhcpOptions", {}).get("dnsServers"):
        print("WARNING: Existing VNet uses custom DNS. Ensure Cosmos private DNS forwarding is configured; "
              "private resolution is checked again by the seed job.")
    return {
        "BOOTSTRAP_EXISTING_VNET_ID": vnet_id,
        "BOOTSTRAP_EXISTING_ACA_SUBNET_ID": aca["id"],
        "BOOTSTRAP_EXISTING_PE_SUBNET_ID": endpoint["id"],
        "BOOTSTRAP_EXISTING_COSMOS_DNS_ZONE_ID": zone_id,
        "BOOTSTRAP_EXISTING_ACA_ENVIRONMENT_ID": supplied_environment_id,
    }


def validate_customer_infrastructure(path: Path) -> None:
    print(f"Reading infrastructure handoff: {path}", flush=True)
    infrastructure = read_infrastructure(path)
    subscription = infrastructure["vnetResourceId"].split("/")[2]
    location = infrastructure["location"]
    print(f"[PASS] Complete handoff with consistent resource IDs. Subscription: {subscription}; location: {location}.", flush=True)
    print("Checking active Azure CLI subscription...", flush=True)
    account = cli("az", "account", "show", "--output", "json")
    if account["id"].lower() != subscription.lower():
        raise ValueError(
            f"Active Azure CLI subscription differs from the handoff. "
            f"Sign in to its tenant, then run az account set --subscription {subscription} and retry."
        )
    print("[PASS] Azure CLI subscription matches the handoff.", flush=True)
    validate_network_resources(infrastructure, location)
    print("Infrastructure configuration checks passed (read-only).", flush=True)
    print("Not verified: available subnet IP capacity, NSG/route/firewall egress, live DNS forwarding, "
          "deployment write/join permissions, Azure Policy, quota or end-to-end application connectivity.", flush=True)


def preprovision(env: dict[str, str], settings: dict[str, Any]) -> None:
    validate_seed(settings)
    validate_mode(settings)
    subscription = require(env, "AZURE_SUBSCRIPTION_ID")
    location = require(env, "AZURE_LOCATION")
    name = require(env, "AZURE_ENV_NAME")
    account = cli("az", "account", "show", "--output", "json")
    if account["id"].lower() != subscription.lower():
        raise ValueError("az and azd subscriptions differ. Run az account set to the azd subscription.")
    cli("azd", "auth", "login", "--check-status", as_json=False)
    cli("azd", "ai", "toolbox", "create", "--help", as_json=False)
    for provider in ("Microsoft.App", "Microsoft.CognitiveServices", "Microsoft.ContainerRegistry",
                     "Microsoft.DocumentDB", "Microsoft.Network", "Microsoft.OperationalInsights"):
        state = cli("az", "provider", "show", "--namespace", provider,
                    "--query", "registrationState", "--output", "tsv", as_json=False)
        if state != "Registered":
            raise ValueError(f"Register {provider} and wait for Registered before deployment.")
    network = network_values(env, settings)
    token = hashlib.sha256(f"{subscription}:{name}:{location}".encode()).hexdigest()[:13]
    rg = f"rg-{name}"
    foundry_rg, foundry_name, project_name = rg, settings.get("foundryAccountName") or f"aif-{token}", "legal-tax"
    account_id = (f"/subscriptions/{subscription}/resourceGroups/{foundry_rg}/providers/"
                  f"Microsoft.CognitiveServices/accounts/{foundry_name}")
    foundry_account = arm(account_id, optional=True)
    foundry_location = settings["foundryLocation"]
    subdomain = foundry_name
    if foundry_account:
        properties = foundry_account["properties"]
        if (foundry_account["kind"] != "AIServices" or
                not properties.get("allowProjectManagement")):
            raise ValueError("Reused account must be AIServices with project management enabled.")
        if properties.get("publicNetworkAccess") == "Disabled":
            raise ValueError("Private-only Foundry requires a separate private deployment runner design.")
        subdomain = properties.get("customSubDomainName")
        if not subdomain:
            raise ValueError("Reused Foundry account must have a custom service subdomain.")
        foundry_location = foundry_account["location"]
    project_id = f"{account_id}/projects/{project_name}"
    project = arm(project_id, optional=True) if foundry_account else None
    if project and not project.get("identity", {}).get("principalId"):
        raise ValueError("Reused Foundry project must have a system-assigned managed identity.")
    model_id = f"{account_id}/deployments/{settings['modelDeploymentName']}"
    model = arm(model_id, optional=True) if foundry_account else None
    if model:
        actual = model["properties"]["model"]
        if actual["name"] != settings["modelName"] or actual["version"] != settings["modelVersion"]:
            raise ValueError("Existing model deployment differs from config. It will not be overwritten.")
    registry = env.get("AZURE_CONTAINER_REGISTRY_NAME") or f"acr{token}"
    registry_id = (f"/subscriptions/{subscription}/resourceGroups/{rg}/providers/"
                   f"Microsoft.ContainerRegistry/registries/{registry}")
    existing_registry = arm(registry_id, api="2023-07-01", optional=True)
    if existing_registry:
        mode = existing_registry["properties"].get("roleAssignmentMode", "LegacyRegistryPermissions")
        if mode not in ("LegacyRegistryPermissions", None):
            raise ValueError("The registry must use classic RBAC, not ABAC repository permissions.")
    values = {
        **network,
        "AZURE_CONTAINER_REGISTRY_NAME": registry,
        "BOOTSTRAP_CREATE_REGISTRY": str(existing_registry is None).lower(),
        "BOOTSTRAP_CREATE_FOUNDRY_ACCOUNT": str(foundry_account is None).lower(),
        "BOOTSTRAP_CREATE_FOUNDRY_PROJECT": str(project is None).lower(),
        "BOOTSTRAP_CREATE_MODEL": str(model is None).lower(),
        "BOOTSTRAP_FOUNDRY_RESOURCE_GROUP": foundry_rg,
        "BOOTSTRAP_FOUNDRY_ACCOUNT_NAME": foundry_name,
        "BOOTSTRAP_FOUNDRY_PROJECT_NAME": project_name,
        "BOOTSTRAP_FOUNDRY_LOCATION": foundry_location,
        "AZURE_AI_PROJECT_ID": project_id,
        "AZURE_AI_PROJECT_ENDPOINT": f"https://{subdomain}.services.ai.azure.com/api/projects/{project_name}",
        "AZURE_AI_MODEL_DEPLOYMENT_NAME": settings["modelDeploymentName"],
        "BOOTSTRAP_MODEL_NAME": settings["modelName"],
        "BOOTSTRAP_MODEL_VERSION": settings["modelVersion"],
        "BOOTSTRAP_MODEL_SKU": settings["modelSku"],
        "BOOTSTRAP_MODEL_CAPACITY": settings["modelCapacity"],
    }
    set_values(values)
    print(f"Preflight passed. Deployment mode: {settings['mode']}. "
          "Missing Foundry resources/model and registry will be provisioned; existing ones reused.")


def assign_role(scope: str, principal: str, role: str, subscription: str, principal_type: str) -> None:
    role_id = f"/subscriptions/{subscription}/providers/Microsoft.Authorization/roleDefinitions/{role}"
    url = (f"{ARM}{scope}/providers/Microsoft.Authorization/roleAssignments"
           "?api-version=2022-04-01&$filter=atScope()")
    while url:
        page = request_json(url)
        for assignment in page["value"]:
            properties = assignment["properties"]
            if (properties["scope"].lower() == scope.lower() and
                    properties["principalId"].lower() == principal.lower() and
                    properties["roleDefinitionId"].lower() == role_id.lower()):
                return
        url = page.get("nextLink")
    name = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{scope.lower()}:{principal}:{role}"))
    role_path = f"{scope}/providers/Microsoft.Authorization/roleAssignments/{name}"
    arm(role_path, api="2022-04-01", method="PUT", body={"properties": {
        "roleDefinitionId": role_id, "principalId": principal, "principalType": principal_type,
    }})


def ensure_connection(project_id: str, name: str, properties: dict[str, Any]) -> None:
    resource_id = f"{project_id}/connections/{name}"
    existing = arm(resource_id, api=CONNECTION_API, optional=True)
    if existing:
        current = existing["properties"]
        for key in ("category", "target", "authType", "audience"):
            if key in properties and current.get(key) != properties[key]:
                raise ValueError(f"Existing connection {name} has a different {key}; it will not be overwritten.")
        for key, value in properties.get("metadata", {}).items():
            if current.get("metadata", {}).get(key) != value:
                raise ValueError(f"Existing connection {name} has different metadata: {key}.")
    else:
        arm(resource_id, api=CONNECTION_API, method="PUT", body={"properties": properties})


def toolbox_tools(endpoint: str, name: str) -> list[dict[str, Any]] | None:
    url = f"{endpoint}/toolboxes/{name}"
    toolbox = request_json(f"{url}?api-version=v1", optional=True)
    if toolbox is None:
        return None
    version = toolbox.get("default_version")
    if not version:
        raise ValueError(f"Toolbox {name} has no published default version.")
    detail = request_json(f"{url}/versions/{version}?api-version=v1")
    return detail["tools"]


def ensure_workiq(env: dict[str, str]) -> None:
    endpoint = require(env, "AZURE_AI_PROJECT_ENDPOINT")
    project_id = require(env, "AZURE_AI_PROJECT_ID")
    expected = []
    for connection, server, catalog in WORKIQ:
        target = f"https://agent365.svc.cloud.microsoft/agents/servers/{server}"
        ensure_connection(project_id, connection, {
            "category": "RemoteTool", "target": target, "authType": "UserEntraToken",
            "isSharedToAll": True, "audience": WORKIQ_AUDIENCE,
            "metadata": {
                "type": "catalog_MCP",
                "toolEntityId": ("azureml://location/eastus/apiCenter/registry-prod-bl/type/"
                                 f"tools/objectId/{catalog}/version/1"),
            },
        })
        expected.append({"type": "mcp", "name": connection, "server_label": connection,
                         "server_url": target, "project_connection_id": connection})
    toolbox = "DkWorkIQMail"
    current = toolbox_tools(endpoint, toolbox)
    if current is None:
        with tempfile.TemporaryDirectory(prefix="legaltax-toolbox-") as directory:
            path = Path(directory) / "toolbox.json"
            path.write_text(json.dumps({"tools": expected}), encoding="utf-8")
            cli("azd", "ai", "toolbox", "create", toolbox, "--from-file", str(path),
                "--project-endpoint", endpoint, "--no-prompt", as_json=False)
        current = toolbox_tools(endpoint, toolbox)
    current_by_name = {tool.get("name"): tool for tool in (current or [])}
    if len(current or []) != len(expected) or any(
        current_by_name.get(tool["name"], {}).get(key) != value
        for tool in expected for key, value in tool.items()
    ):
        raise ValueError(f"Published toolbox {toolbox} differs from the required configuration.")
    response = request_json(f"{endpoint}/toolboxes/{toolbox}/mcp?api-version=v1", "POST", {
        "jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {},
    })
    discovered = response.get("result", {}).get("tools", [])
    missing = [
        tool["name"] for tool in expected
        if not any(item.get("name", "").startswith(tool["name"] + "___") for item in discovered)
    ]
    if response.get("error") or missing:
        raise ValueError(f"Tool discovery failed for {toolbox}: "
                         f"{response.get('error') or 'missing namespaces: ' + ', '.join(missing)}")
    print("One WorkIQ toolbox with four delegated connections and all tool namespaces verified "
          "(not delegated user execution).")


def postprovision(env: dict[str, str]) -> None:
    subscription = require(env, "AZURE_SUBSCRIPTION_ID")
    project_id = require(env, "AZURE_AI_PROJECT_ID")
    project = arm(project_id)
    principal = project["identity"]["principalId"]
    user = cli("az", "ad", "signed-in-user", "show", "--query", "id", "--output", "tsv", as_json=False)
    assign_role(project_id, user, FOUNDRY_USER_ROLE, subscription, "User")
    assign_role(project_id.rsplit("/projects/", 1)[0], principal,
                FOUNDRY_USER_ROLE, subscription, "ServicePrincipal")
    registry_id = require(env, "AZURE_CONTAINER_REGISTRY_RESOURCE_ID")
    assign_role(registry_id, principal, ACR_PULL_ROLE, subscription, "ServicePrincipal")
    host = require(env, "AZURE_CONTAINER_REGISTRY_ENDPOINT")
    ensure_connection(project_id, "legal-tax-acr", {
        "category": "ContainerRegistry", "target": f"https://{host}",
        "authType": "ProjectManagedIdentity", "audience": "https://containerregistry.azure.net/",
        "isSharedToAll": True, "metadata": {"ResourceId": registry_id},
    })
    cli("az", "containerapp", "registry", "set", "--name", require(env, "AZURE_CONTAINER_APP_NAME"),
        "--resource-group", require(env, "AZURE_RESOURCE_GROUP"), "--server", host,
        "--identity", "system", "--output", "none", as_json=False)
    # New data-plane role assignments are eventually consistent; retry only authorization failures.
    deadline = time.monotonic() + 300
    url = require(env, "AZURE_AI_PROJECT_ENDPOINT") + "/agents?api-version=v1"
    while True:
        try:
            request_json(url)
            break
        except RuntimeError as error:
            if not isinstance(error.__cause__, HTTPError) or error.__cause__.code != 403:
                raise
            if time.monotonic() >= deadline:
                raise
            print("Waiting for Foundry data-plane RBAC propagation...")
            time.sleep(15)
    ensure_workiq(env)


def validate_seed(settings: dict[str, Any]) -> bytes:
    from mcp_server.seed_users import load_payload, validate_users

    path = (ROOT / settings["usersFile"]).resolve()
    payload = load_payload(file=path)
    validate_users(payload)
    return json.dumps(payload).encode("utf-8")


def wait_resource(resource_id: str, *, execution: bool = False, timeout: int = 900) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = arm(resource_id, api=APP_API)
        state = result["properties"].get("status" if execution else "provisioningState")
        if state == "Succeeded":
            return result
        if state in ("Failed", "Canceled", "Cancelled", "Stopped", "Degraded"):
            raise RuntimeError(f"{resource_id} failed with status {state}. Inspect its Azure logs.")
        time.sleep(10)
    raise TimeoutError(f"Timed out waiting for {resource_id}; inspect Azure before retrying.")


def seed_users(env: dict[str, str], settings: dict[str, Any]) -> None:
    seed = validate_seed(settings)
    subscription = require(env, "AZURE_SUBSCRIPTION_ID")
    rg = require(env, "AZURE_RESOURCE_GROUP")
    job_id = (f"/subscriptions/{subscription}/resourceGroups/{rg}/providers/"
              f"Microsoft.App/jobs/{require(env, 'AZURE_SEED_JOB_NAME')}")
    job = arm(job_id, api=APP_API)
    app_id = (f"/subscriptions/{subscription}/resourceGroups/{rg}/providers/"
              f"Microsoft.App/containerApps/{require(env, 'AZURE_CONTAINER_APP_NAME')}")
    app = arm(app_id, api=APP_API)
    image = app["properties"]["template"]["containers"][0]["image"]
    registry = require(env, "AZURE_CONTAINER_REGISTRY_ENDPOINT")
    if not image.startswith(registry + "/"):
        raise ValueError("MCP image has not been deployed from the expected registry.")
    command = ["python", "-m", "mcp_server.seed_users"]
    if settings["allowRoleUpdates"]:
        command.append("--allow-role-updates")
    payload = {
        "location": job["location"], "identity": {"type": "SystemAssigned"},
        "tags": job.get("tags", {}),
        "properties": {
            "environmentId": job["properties"]["environmentId"], "workloadProfileName": "Consumption",
            "configuration": {
                "triggerType": "Manual", "replicaTimeout": 600, "replicaRetryLimit": 0,
                "manualTriggerConfig": {"parallelism": 1, "replicaCompletionCount": 1},
                "registries": [{"server": registry, "identity": "system"}],
                "secrets": [{"name": "seed-payload", "value": base64.b64encode(seed).decode("ascii")}],
            },
            "template": {"containers": [{
                "name": "seed-users", "image": image, "command": command,
                "resources": {"cpu": 0.5, "memory": "1Gi"},
                "env": [
                    {"name": "DEPLOYMENT_MODE", "value": settings["mode"]},
                    {"name": "COSMOS_ENDPOINT", "value": require(env, "AZURE_COSMOS_ENDPOINT")},
                    {"name": "COSMOS_DATABASE", "value": "LegalTaxAssistantDB"},
                    {"name": "SEED_USERS_BASE64", "secretRef": "seed-payload"},
                ],
            }]},
        },
    }
    try:
        arm(job_id, api=APP_API, method="PUT", body=payload)
        wait_resource(job_id)
        execution = arm(f"{job_id}/start", api=APP_API, method="POST", body={})
        execution_id = execution.get("id") or f"{job_id}/executions/{execution['name']}"
        wait_resource(execution_id, execution=True)
        print(f"{settings['mode']} user seeding succeeded.")
    finally:
        payload["properties"]["configuration"]["secrets"] = []
        container = payload["properties"]["template"]["containers"][0]
        container["env"] = [item for item in container["env"] if item["name"] != "SEED_USERS_BASE64"]
        arm(job_id, api=APP_API, method="PUT", body=payload)
        wait_resource(job_id)


def prompt_agents(env: dict[str, str], *, verify_only: bool) -> None:
    from azure.ai.projects import AIProjectClient
    from azure.identity import AzureCliCredential
    from agents.provision_agents import (
        DEFINITIONS_DIR, load_agent_definition, provision_agent, verify_agent,
        wait_for_mcp_server,
    )

    endpoint = require(env, "AZURE_AI_PROJECT_ENDPOINT")
    mcp = f"https://{require(env, 'AZURE_CONTAINER_APP_FQDN')}/sse"
    wait_for_mcp_server(mcp)
    files = sorted(DEFINITIONS_DIR.glob("*.yaml"))
    if len(files) != 4:
        raise ValueError("Exactly four prompt agent definitions are required.")
    with AzureCliCredential() as credential, AIProjectClient(endpoint, credential=credential) as client:
        for path in files:
            definition = load_agent_definition(
                str(path), require(env, "AZURE_AI_MODEL_DEPLOYMENT_NAME"),
                model_name=require(env, "BOOTSTRAP_MODEL_NAME"),
            )
            if verify_only:
                verify_agent(client, definition, mcp)
            else:
                provision_agent(client, definition, mcp)
                verify_agent(client, definition, mcp)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=(
        "validate-infrastructure", "validate-config", "preprovision", "postprovision",
        "mcp-ready", "orchestrator-ready", "verify",
    ))
    parser.add_argument("--infrastructure-file", type=Path)
    args = parser.parse_args()
    if args.phase == "validate-infrastructure":
        if args.infrastructure_file is None:
            parser.error("validate-infrastructure requires --infrastructure-file.")
        validate_customer_infrastructure(args.infrastructure_file)
        return
    if args.infrastructure_file is not None:
        parser.error("--infrastructure-file is only supported with validate-infrastructure.")
    settings = config()
    if args.phase == "validate-config":
        validate_seed(settings)
        if settings["infrastructureFile"]:
            read_infrastructure(ROOT / settings["infrastructureFile"])
        print(f"Client configuration and users validated. Mode: {settings['mode']}.")
        return
    env = env_values()
    if args.phase != "preprovision" and require(env, "AZURE_DEPLOYMENT_MODE") != settings["mode"]:
        raise ValueError("Configured mode differs from the deployed environment. Do not change modes in place.")
    if args.phase == "preprovision":
        preprovision(env, settings)
    elif args.phase == "postprovision":
        postprovision(env)
    elif args.phase == "mcp-ready":
        seed_users(env, settings)
        prompt_agents(env, verify_only=False)
    elif args.phase == "orchestrator-ready":
        prompt_agents(env, verify_only=True)
        ensure_workiq(env)
    else:
        prompt_agents(env, verify_only=True)
        cli("azd", "ai", "agent", "show", "orchestrator", "--output", "json")
        print("Deployment resources and prompt agents verified. Test each real user's delegated WorkIQ context in Foundry.")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError, URLError, TimeoutError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        sys.exit(1)
