# Prerequisites

Complete this checklist before following the [deployment steps](README.md#deploy-in-a-new-client-environment).
Your Azure and Microsoft 365 administrators can help confirm access and licenses.

---

## 1. Azure Tenant & Users

| Requirement | Details |
|-------------|---------|
| **Microsoft Entra ID tenant** | Use work accounts in the intended customer tenant. Azure access and Microsoft 365 administrator access are separate. |
| **Azure subscription** | An active Azure public-cloud subscription with approval for running costs, supported regions and sufficient service/model quota. |
| **Deployment user permissions** | **Owner**, or **Contributor plus Role Based Access Control Administrator**, covering the subscription deployment and resources. Contributor alone is not enough. Activate eligible PIM roles if applicable. |
| **Application users** | For end-to-end testing, prepare one Requestor, one Legal Expert and one Tax Expert. Deployment does not create their work accounts. |
| **Existing shared network, if supplied** | The deployment user also needs permission to use its Container Apps environment, subnets and private DNS zone. |

**How to check:** In [Azure portal](https://portal.azure.com/), go to
**Subscriptions > your subscription > Access control (IAM) > Check access >
View my access**. Ask your Azure administrator to confirm policy, regional
availability and quota for Foundry hosted agents, the selected model, Container
Apps and Cosmos DB.

---

## 2. Microsoft 365 Licenses & Administrator Approval

Check **each application user**, not just the deployment user.

| Requirement | Required? | Purpose |
|-------------|-----------|---------|
| **Suitable Microsoft 365 base license** | Yes | Provides the Microsoft 365 services used by the assistant. E3/E5 are examples; check the actual services included in the purchased plan. |
| **Exchange Online and a working mailbox** | For email features | Search and read the signed-in user's emails. |
| **OneDrive/SharePoint service plan and working OneDrive** | For file features | Find and read accessible documents. |
| **Microsoft 365 Copilot entitlement** | For organizational Copilot features | Confirm the entitlement and any additional requirements of the selected connectors. E3/E5 alone does not establish Copilot access. |
| **WorkIQ / Agent 365 availability and approval** | Yes | The tenant administrator must allow the User, Mail, OneDrive and Copilot connectors and satisfy any applicable Frontier enrollment/terms. |
| **Delegated permissions and consent** | Yes | Allow Microsoft 365 access as the signed-in user, subject to tenant sign-in and data-protection policies. |
| **Teams license or Teams app package** | Not needed for the supplied chat interface | This repository deploys backend services and Foundry agents, not a Teams bot or Teams application package. |

**How to check:**

1. In [Microsoft 365 admin center](https://admin.microsoft.com/), open
   **Users > Active users > select a user > Licenses and apps**. Confirm licenses
   are assigned, relevant services are enabled and there are no assignment errors.
2. Have each user open Outlook, OneDrive and organizational Copilot with their
   work account to confirm access.
3. Ask the tenant administrator to check **Agents / Copilot settings** and
   **Enterprise applications > relevant application > Permissions** in
   [Microsoft Entra admin center](https://entra.microsoft.com/).

**Important:** The current application uses application-specific WorkIQ
connectors, not the newer unified Work IQ MCP endpoint. Microsoft describes these
connectors as legacy/preview interfaces; confirm availability for your evaluation.
Azure billing does not include Microsoft 365 user licenses.

References: [Copilot licensing](https://learn.microsoft.com/en-us/microsoft-365/copilot/copilot-license-options),
[Agent 365 enrollment](https://learn.microsoft.com/en-us/microsoft-agent-365/frontier),
[connector compatibility notice](https://learn.microsoft.com/en-us/microsoft-copilot-studio/mcp-mail-tools).

---

## 3. Azure Resources & Network

The normal deployment creates these resources; you do **not** need to create an
existing Foundry project, model deployment or registry manually.

| Resource | Purpose |
|----------|---------|
| **Foundry account, project and model deployment** | Run the hosted orchestrator and four classifier/specialist prompt agents. Model settings are selected in the deployment configuration. |
| **Azure Container Registry** | Store remotely built application images. |
| **Azure Container Apps and seed job** | Host the business MCP service and initialize application users. |
| **Cosmos DB database and containers** | Store requests, questions, answers and user roles. |
| **Shared network foundation (Standard mode)** | Provide the VNet, separate app/private-endpoint subnets, Container Apps environment, logging and Cosmos private DNS zone/link. An explicitly supplied compatible foundation can be reused. |
| **Cosmos private endpoint (Standard mode)** | Give the application private access to Cosmos. Public access and key authentication are disabled. |

**Standard is the default.** Ask your network administrator to approve address
ranges and connectivity. A workstation VPN is not needed for normal deployment;
direct workstation access to private Cosmos requires a private route and DNS.
Custom DNS must resolve the private endpoint correctly.

**Foundry, ACR and MCP still use public endpoints.** Demo mode also uses public
Cosmos access and does not meet private-endpoint requirements. The application
does not use Blob Storage.

**How to check:** Review the [configuration steps](README.md#deploy-in-a-new-client-environment).
If supplying an existing network, have your platform administrator review the
handoff file and, after signing in to its subscription, run:

```powershell
.\scripts\Test-CustomerInfrastructure.ps1 `
    -InfrastructureFile '.azure\customer-infrastructure.json'
```

This checks network configuration, not all permissions, firewall rules or live
connectivity.

---

## 4. Azure Resource Providers

The following providers must be registered in the deployment subscription:

| Provider | Used for |
|----------|----------|
| `Microsoft.App` | Container Apps |
| `Microsoft.CognitiveServices` | Foundry |
| `Microsoft.ContainerRegistry` | Container images |
| `Microsoft.DocumentDB` | Cosmos DB |
| `Microsoft.Network` | VNet, private endpoints and private DNS |
| `Microsoft.OperationalInsights` | Logging |

**How to check:** In Azure portal, open **Subscriptions > your subscription >
Resource providers** and confirm each provider is **Registered**. Ask your Azure
administrator to register any missing providers. Deployment checks registration
before proceeding.

---

## 5. Developer Tools

| Tool | Version | Required? |
|------|---------|-----------|
| **PowerShell** | 7+ | Yes |
| **Python**, including `pip` and `venv` | 3.11+ | Yes |
| **Azure CLI** | Current, with Bicep and the `containerapp` extension | Yes |
| **Azure Developer CLI (`azd`)** | 1.36+, with compatible `azure.ai.agents` and `azure.ai.toolboxes` extensions | Yes |
| **Git / Visual Studio Code** | Current | Optional for deployment from a downloaded repository; recommended for development |
| **Docker Desktop** | Any | Not required; deployment builds images remotely in ACR |

**How to check:** Open PowerShell 7 and run:

```powershell
$PSVersionTable.PSVersion
python --version
python -m pip --version
az version
az bicep version
az extension show --name containerapp --query version --output tsv
azd version
azd extension list
```

See the [installation commands](README.md#prerequisites) if anything is missing.
No manually created Python environment is needed. The computer and Azure build
service need access to Azure, Microsoft 365, Python feeds and container images.

---

## 6. Confirm Access After Deployment

| Check | What to do |
|-------|------------|
| **Foundry project access** | An administrator grants each test user **Foundry User** (also displayed as **Azure AI User**). Check project **Access control (IAM) > Check access**. |
| **Application roles** | Prepare the deployment/user files from the README with correct work emails and roles: `Requestor`, `LegalExpert`, `TaxExpert`. Deployment seeds records; it does not grant users Foundry access or Microsoft 365 licenses/consent. |
| **Delegated Microsoft 365 access** | Each user starts a fresh conversation, completes any sign-in/consent, and verifies their identity, email/file access and Copilot using non-sensitive test data. |
| **Complete workflow** | Test one request from creation through expert assignment and answering. Deployment success alone does not prove real-user access. |

**Security limitation:** The MCP service currently lacks caller authentication
and backend per-user authorization. Do not use sensitive customer data until this
is fixed. Private Cosmos connectivity does not make the application production-ready.

---

## Summary Checklist

- [ ] Azure tenant, deployment permissions, policy and costs approved.
- [ ] Regions, model availability, service quota and resource providers checked.
- [ ] Test users, Microsoft 365 licenses and working mailbox/OneDrive confirmed.
- [ ] WorkIQ connector availability, tenant approval and delegated consent confirmed.
- [ ] PowerShell, Python, Azure CLI and azd installed with required extensions.
- [ ] Network/configuration reviewed and deployment/user files prepared.
- [ ] After deployment, Foundry access and a complete real-user workflow verified.
