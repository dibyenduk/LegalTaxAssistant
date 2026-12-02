# Legal & Tax Assistant

Foundry-hosted agents help Requestors submit questions and Legal/Tax Experts
answer them. This repository deploys the backend and agents, not a Teams bot,
Teams application package or automatic Teams publication.

## What the project does

- **Requestors** submit legal/tax questions and track their requests.
- **Legal and Tax Experts** view assigned questions and submit confirmed answers.
- **The assistant** can search the signed-in user's Microsoft 365 emails and
  documents to help draft answers. Requests, questions, answers and user roles
  are stored in Cosmos DB.

## Simple architecture

```text
User in Foundry playground / authenticated Responses client
  -> Orchestrator: identifies the user and routes their request
     -> WorkIQ: profile, email, OneDrive and Copilot using delegated user access
     -> Classifier: looks up the user's configured role
     -> Requestor / Legal / Tax agents: handle the relevant workflow
        -> Business MCP service on Azure Container Apps
           -> Cosmos DB: stores application data
```

The current WorkIQ integration uses four separate connector connections in one
Foundry toolbox, not the newer unified Work IQ MCP endpoint. Microsoft 365 access
uses the signed-in user's context; it does not give the assistant access to
everyone's mail or files. See the security limitation below for the separate
application MCP service.

## Deployment modes

- **Standard (default):** creates a shared foundation in `rg-<environment>-shared`
  containing a VNet, app/endpoint subnets, Container Apps environment, logging,
  and Cosmos private DNS zone/link. The application goes into `rg-<environment>`
  and connects to Cosmos through its own private endpoint. Cosmos public access
  and key authentication are disabled.
- **Demo (explicit opt-in):** creates no customer VNet, subnets, private endpoints
  or private DNS. Container Apps uses Azure-managed networking. Cosmos accepts
  connections from **all public networks**, with Entra/RBAC authentication still
  required and key authentication disabled. Use non-sensitive test data only.
  Demo cannot deploy where policy requires private Cosmos networking.

Both modes create a dedicated Foundry account/project/model, ACR, Cosmos database
and five containers, MCP app, manual user-seed job, four prompt agents, hosted
orchestrator and one `DkWorkIQMail` toolbox containing `WorkIQUser`, `WorkIQMail`,
`WorkIQOneDrive` and `WorkIQCopilot`, each using its own delegated-auth connection.
Missing deterministic resources
are created; existing matching ones are reused. The app does not use Blob Storage.
Foundry creation is ordered account -> project -> model to avoid concurrent
updates to the same account.

**Security limitation:** both modes expose public Foundry/ACR/MCP endpoints.
The MCP endpoint currently lacks caller authentication and backend per-user
authorization. Seeded roles and prompt instructions do not enforce security.
**Do not use sensitive client data until this is addressed.** Standard means
private Cosmos connectivity, not a fully private or production-ready application.

**Verification:** local tests cover both modes. A complete deployment into a
clean client subscription, remote image builds and real-user WorkIQ acceptance
remain unverified.

## Prerequisites

- An Azure public-cloud subscription and interactive deployment user with
  **Owner**, or **Contributor plus appropriately scoped RBAC Administrator**,
  covering subscription deployments, new resources and any supplied shared
  foundation. Service-principal-only deployment is unsupported.
- Approved costs/policy, supported regions, available model/version and sufficient
  Foundry hosted-agent, model and Container Apps quota.
- **PowerShell 7+**, **Python 3.11+** with `venv`/`pip`, current **Azure CLI**
  and **azd 1.36+**, all on PATH.
- Existing work accounts with the required Microsoft 365 permissions, WorkIQ/
  Agent 365 availability, licenses and tenant approvals, including Copilot access.
  E3/E5 alone must not be assumed sufficient.
- Internet access to Azure, Microsoft 365, Python package feeds and image sources.

Install the CLI components once after installing the tools:

```powershell
az bicep install
az extension add --name containerapp --upgrade
azd extension install azure.ai.agents
azd extension install azure.ai.toolboxes
```

For already-installed azd extensions, use `azd extension list` and
`azd extension update <extension-id>` when needed. Hosted agents/toolboxes use
preview services; CLI compatibility and tenant availability matter.

No existing Azure resources, Docker Desktop, manually created Python virtual
environment or VPN are needed for the normal journey. The deployment creates its
own local bootstrap virtual environment. See [PREREQUISITES.md](PREREQUISITES.md)
for the standalone checklist.

## Deploy in a new client environment

Run these steps in **PowerShell 7** using the complete repository.

### 1. Set client values once

```powershell
# Client directory ID: Azure portal -> Microsoft Entra ID -> Overview.
# Example (fictional): 11111111-1111-4111-8111-111111111111
$TenantId = '11111111-1111-4111-8111-111111111111'

# Subscription that hosts and bills the app: Azure portal -> Subscriptions.
# Example (fictional): 22222222-2222-4222-8222-222222222222
$SubscriptionId = '22222222-2222-4222-8222-222222222222'

# Unique name using letters, numbers and hyphens; reuse it for updates.
# Example: legal-tax-client-dev creates rg-legal-tax-client-dev.
$EnvironmentName = 'legal-tax-client-dev'

# Container Apps/Cosmos/network region; confirm availability and quota.
# Foundry's region is configured separately in deployment.json.
$Location = 'northcentralus'

# Full path to the downloaded project folder containing azure.yaml.
# Example: C:\Projects\LegalTaxAssistant
$RepoPath = 'C:\Projects\LegalTaxAssistant'

Set-Location $RepoPath
```

### 2. Configure the application and users

```powershell
# First deployment only: do not overwrite existing customer files.
Copy-Item .\config\deployment.example.json .\config\deployment.json
Copy-Item .\config\users.example.json .\config\users.json
```

Edit both copied files:

- In [deployment.example.json](config/deployment.example.json), the default
  `mode` is `Standard` and `infrastructureFile` is empty: no network decisions
  or existing resource IDs are required. Keep these defaults for the normal
  journey. Adjust `foundryLocation` and model settings for client availability/
  quota. Keep the exact example fields; unknown/missing fields fail validation.
- The example model is `gpt-5.1`, version `2025-11-13`, `GlobalStandard`, capacity
  `10`, in `northcentralus`. These are examples, not availability guarantees.
  Check [availability](https://learn.microsoft.com/azure/foundry/foundry-models/concepts/models-sold-directly-by-azure)
  and [retirement](https://learn.microsoft.com/azure/foundry/openai/concepts/model-retirement-schedule).
  GPT-5.1 prompt agents use reasoning effort `none` and omit temperature/top-p.
  Other models retain the YAML sampling settings; check Responses, tools and
  parameter compatibility before changing models. Existing model deployments
  must match name/version and are not resized or upgraded automatically.
  GPT-4o version `2024-08-06` is blocked for new deployments; use the updated
  settings and rerun the deployment script to refresh saved azd model inputs.
- In [users.example.json](config/users.example.json), replace the sample work
  emails/display names. Roles are `Requestor`, `LegalExpert`, `TaxExpert`;
  expert users require `expertType` of `Legal` or `Tax`. Use the work email
  returned by WorkIQ; role, assigned-question and request-list lookups ignore
  email casing and surrounding spaces without rewriting existing records.
  `usersFile` selects this file; leave
  `allowRoleUpdates` false unless role/type/activation changes are intentional.

The local deployment/user files are gitignored and excluded from image builds.
Seeding creates application records, **not** Entra accounts, licenses or Foundry
project access. If upgrading an earlier bootstrap configuration, manually move
only supported settings into the current example; old reuse flags and partial
network settings are no longer accepted.

### 3. Deploy

```powershell
.\scripts\Deploy-LegalTaxAssistant.ps1 `
    -TenantId $TenantId -SubscriptionId $SubscriptionId `
    -EnvironmentName $EnvironmentName -Location $Location
```

Sign in when prompted. This command validates local settings/users, signs in to
Azure CLI and azd, creates/selects the azd environment, registers providers,
prepares the Standard foundation, then runs `azd up`. It remotely builds/deploys
MCP, seeds users in the selected environment, configures prompt agents/WorkIQ and
deploys the orchestrator. Each azd phase runs in a separate process so Foundry
extension hosts load correctly, including with azd 1.36 custom workflows.
Preparation saves the required registry/Foundry/model
inputs **before** azd resolves Bicep parameters, so no manual values are needed.
Use this script for the first deployment; direct `azd up` expects these inputs
to have been prepared already. Any failed phase stops the journey; fix its reported
error and rerun **the same command**. Shared setup prints timestamped phases,
selected CIDRs and the handoff-file location. Its Azure deployment can take
several minutes without per-resource console updates; monitor the named
deployment under the shared resource group's **Deployments** page in Azure portal.

Updating an earlier four-toolbox deployment creates/reuses the combined toolbox
and redeploys the orchestrator to use it. Legacy suffixed toolboxes are left intact;
remove them only after verifying delegated calls through the combined toolbox.

For **Demo**, use a **new environment name** and explicitly select the mode:

```powershell
$EnvironmentName = 'legal-tax-demo'
.\scripts\Deploy-LegalTaxAssistant.ps1 `
    -TenantId $TenantId -SubscriptionId $SubscriptionId `
    -EnvironmentName $EnvironmentName -Location $Location -Mode Demo
```

The selected mode is saved in the local deployment settings. Later invocations
without `-Mode` use that saved value. A missing settings file creates **Standard**
defaults; it never silently enables Demo. A missing supplied infrastructure file
is an error. Modes and the selected Standard foundation cannot be changed in
place: use a new environment and plan any data migration separately. Legacy
deployments without a mode marker also require a new environment.

### 4. Verify with real users

1. In Foundry, confirm `LegalTaxOrchestrator-3` is **Running**. The deployment
   hook queries hosted status but does not assert Running.
2. Grant the intended users Foundry project/invocation access.
3. Test a Requestor creating/submitting a request, and Legal/Tax Experts
   answering/finalizing the questions.
4. Verify profile, mailbox, OneDrive and Copilot tool use under **each real
   user's delegated identity**. Tool discovery does not prove entitlement or
   correct delegated-user behavior.
5. In Standard, confirm Cosmos public access is disabled, its private endpoint
   is approved and the seed job succeeded using private DNS. In Demo, public
   networking is intentional; key authentication must still be disabled.

## Existing shared infrastructure (advanced exception)

The only Standard override is **one complete infrastructure handoff file**.
There are no partial reuse flags or subnet-CIDR discovery paths. A networking
team can provide this file for its existing foundation:

```json
{
  "vnetResourceId": "/subscriptions/22222222-2222-4222-8222-222222222222/resourceGroups/rg-shared/providers/Microsoft.Network/virtualNetworks/vnet-shared",
  "containerAppsSubnetResourceId": "/subscriptions/22222222-2222-4222-8222-222222222222/resourceGroups/rg-shared/providers/Microsoft.Network/virtualNetworks/vnet-shared/subnets/container-apps",
  "privateEndpointSubnetResourceId": "/subscriptions/22222222-2222-4222-8222-222222222222/resourceGroups/rg-shared/providers/Microsoft.Network/virtualNetworks/vnet-shared/subnets/private-endpoints",
  "containerAppsEnvironmentResourceId": "/subscriptions/22222222-2222-4222-8222-222222222222/resourceGroups/rg-shared/providers/Microsoft.App/managedEnvironments/cae-shared",
  "cosmosPrivateDnsZoneResourceId": "/subscriptions/22222222-2222-4222-8222-222222222222/resourceGroups/rg-shared/providers/Microsoft.Network/privateDnsZones/privatelink.documents.azure.com",
  "location": "westus3"
}
```

Save actual IDs to `.azure\customer-infrastructure.json` and pass it directly:

```powershell
.\scripts\Deploy-LegalTaxAssistant.ps1 `
    -TenantId $TenantId -SubscriptionId $SubscriptionId `
    -EnvironmentName $EnvironmentName -Location $Location -Mode Standard `
    -InfrastructureFile '.azure\customer-infrastructure.json'
```

Paths may be absolute or relative to the repository root. The supplied path is
saved automatically; no manual deployment-settings edit is needed. If
`-InfrastructureFile` is omitted, the saved setting is retained; with no saved
file, Standard creates its default foundation. To clear a saved override before
a new deployment, pass `-InfrastructureFile ''`. Existing deployment foundations
still cannot be changed in place.

The foundation is validated and reused **without being modified**; new app
resources stay in their own group. Reuse includes the Container Apps environment,
not just its occupied subnet.

All IDs must be in the selected subscription and VNet/environment in the app
region. The app subnet must be `/27` or larger and delegated only to
`Microsoft.App/environments`; the separate endpoint subnet must be `/29` or
larger, undelegated, with private endpoint policies disabled. The environment
must be ready, support public ingress and have a `Consumption` workload profile.
The Cosmos DNS zone must already be linked to the VNet. With custom DNS, the
networking team must configure forwarding; seeding checks runtime resolution.
The deployer needs read/join/association access to these shared resources.

### Check a customer handoff before deploying

After signing in with `az login --tenant $TenantId` and selecting the handoff's
subscription with `az account set --subscription $SubscriptionId`, run:

```powershell
.\scripts\Test-CustomerInfrastructure.ps1 `
    -InfrastructureFile '.azure\customer-infrastructure.json'
```

This read-only checker uses the **same infrastructure checks as deployment**:
file schema/IDs, subscription/region, VNet/subnet relationships, CIDRs/sizes,
delegation, endpoint policies, service occupancy, Container Apps environment and
the Cosmos private DNS zone/VNet link. It prints each phase and passed checks,
and stops with a nonzero exit on failure. Paths are relative to your current
directory or absolute. It needs only Python and Azure CLI, not azd, deployment/
user settings or an existing virtual environment, and makes no resource or
configuration changes.

A pass confirms configuration compatibility, not guaranteed deployment success.
Free IP capacity, NSG/routes/firewall egress, actual DNS forwarding, deployment
write/join permissions, policy, quota and application connectivity still need
verification. Custom DNS requires forwarding even when the zone link passes.

To **create a reusable foundation with custom CIDRs** instead, an administrator
can run [setup-shared-infrastructure.ps1](scripts/setup-shared-infrastructure.ps1)
after signing in and selecting the subscription:

```powershell
.\scripts\setup-shared-infrastructure.ps1 `
    -SubscriptionId $SubscriptionId -ResourceGroupName 'rg-legal-tax-shared' `
    -Location $Location -Name 'legal-tax-shared' `
    -VnetAddressPrefix '10.97.0.0/16' `
    -ContainerAppsSubnetPrefix '10.97.0.0/23' `
    -PrivateEndpointSubnetPrefix '10.97.2.0/24' `
    -OutputPath '.azure\customer-infrastructure.json'
```

Pass the output file using `-InfrastructureFile` as above. Choose non-overlapping
RFC1918 ranges before creation;
this is not a subnet resizing/migration tool. Repeat setup skips owned resources
and supports recovery of missing components; it does not adopt arbitrary
existing resources. Shared setup compares Azure region display names and codes
equivalently, while rejecting genuinely different regions. DNS ownership stays
with the foundation. The application
owns only its Cosmos private endpoint and DNS zone group. Demo ignores none of
these inputs: it **rejects** a handoff file.

## Code layout and workflow

- [src/orchestrator/](src/orchestrator): hosted orchestrator, user identification
  and Microsoft 365 tool calls.
- [src/agents/](src/agents): specialist/classifier prompt definitions, provisioning
  and shared agent dependencies.
- [src/mcp_server/](src/mcp_server): MCP tools, request/question workflows, Cosmos
  access and non-destructive user seeding.
- [src/tests/](src/tests): application and agent regression tests.
- [infra/](infra): application Bicep and shared-foundation Bicep.
- [scripts/](scripts): single customer entry point and internal lifecycle helpers.
- [azure.yaml](azure.yaml): sequential provision -> MCP -> orchestrator workflow.
  Full provisioning resets app/job placeholder images; finish the full journey.

Requests progress `Draft -> InProgress -> Submitted`; questions progress
`Unassigned -> Assigned -> Submitted`. Seeding preserves existing identity fields,
uses conditional updates and attempts to remove its payload secret in cleanup.
It is not transactional; a failure can require a safe rerun.

## Local regression checks

Using an existing development virtual environment:

```powershell
.\src\.venv\Scripts\python.exe -m unittest discover -s scripts\tests -v
$env:PYTHONPATH = Join-Path (Get-Location) 'src'
.\src\.venv\Scripts\python.exe -m unittest discover -s src\tests -v
pwsh -NoProfile -File .\scripts\tests\Test-Deployment.ps1
pwsh -NoProfile -File .\scripts\tests\Test-SharedInfrastructure.ps1
pwsh -NoProfile -File .\scripts\tests\Test-CustomerInfrastructureCommand.ps1
pwsh -NoProfile -File .\infra\tests\Test-PrivateCosmos.ps1
```

These are local/mocked/compile checks, not a substitute for client quota/policy,
remote build, live deployment and real-user acceptance.
