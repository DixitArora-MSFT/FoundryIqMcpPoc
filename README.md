# Foundry IQ + native A2A multi-agent POC

A Parent agent dynamically delegates to a Researcher and a Summarizer. **Foundry executes the child calls**, not a local Python orchestrator. The Researcher retrieves grounded information through a Foundry IQ knowledge base backed by Azure AI Search.

```text
User / Foundry Playground / Python client
                  |
             Parent agent
                  |
       Foundry-hosted native A2A
          /                 \
   Researcher            Summarizer
       |                 Supplied material only
   Foundry IQ
       |
   Azure AI Search knowledge base
       |
   +--------------------+
   |                    |
AWS Knowledge MCP   DeepWiki MCP
```

The Parent requires at least one native A2A tool call (`tool_choice="required"`) and selects the child from the task. Greetings go to Summarizer for a short reply without research. Supplied material needing condensation also goes to Summarizer. External research goes to Researcher; complex findings then go to Summarizer. The Parent explicitly passes the actual research findings and source references because the child conversations are isolated.

## Authentication and hosting

- Foundry hosts the child A2A endpoints and agent cards. No separate A2A web server is required.
- The Parent uses its Entra agent identity and child-scoped **Foundry Agent Consumer** role assignments.
- A2A tools explicitly send credentials when fetching child agent cards. This deployment's card endpoints require authentication; an anonymous card request returns 401 even when the tool is attached to the Parent.
- The Researcher connects to the knowledge base using the project managed identity.
- Azure resource local authentication is disabled by the deployment. The two public MCP sources require no credentials.
- Deployment scripts run locally to configure persistent Azure resources. They do not have to remain running for Playground delegation to work.

## Current scope

This is a POC using public network endpoints. It does **not** deploy VNet/private endpoints, Copilot harness, entity graphs, or topic graphs. MCP sources are queried live; the POC does not ingest them into a document/vector index. Graph features in the customer presentation are an educational comparison, not deployed features.

## Prerequisites

- Windows PowerShell, Python 3.11, and Azure CLI.
- An Azure subscription with permission to create the resources and assign the required roles. Creating a resource group requires subscription-level permission; role assignments require suitable role-assignment permission at the relevant scopes.
- Supported Foundry and Search regions, model availability/quota, and access to the preview APIs used by this sample.

The example preserves the versions used by the working POC. Confirm the configured model version, regional availability, and API support before deploying into another subscription. The scripts create billable Azure resources and model invocations consume tokens.

## Deploy

Clone the public source and enter the repository:

```powershell
git clone https://github.com/DixitArora-MSFT/FoundryIqMcpPoc.git
Set-Location .\FoundryIqMcpPoc
```

From a local clone, create your private settings file:

```powershell
Copy-Item .\config.example.json .\config.json
notepad .\config.json
```

Replace the subscription and tenant placeholders. Choose the resource group, regions, model/version, and capacity for your environment. Keep the two MCP tools aligned with the actual tools published by their servers.

```powershell
$Config = Get-Content .\config.json -Raw | ConvertFrom-Json
az login --tenant $Config.tenant_id
.\Deploy.ps1
```

`Deploy.ps1` creates the virtual environment, installs the pinned dependencies, provisions Foundry and Azure AI Search, configures the knowledge base, and creates the agents, A2A connections, agent cards, and role assignments. Generated resource names and endpoints are saved in ignored `deployment.json`.

Keep `config.json` and `deployment.json` locally. Other scripts use them; neither is included in this repository. A full deployment creates resources and new agent versions, so do not rerun it just to start a chat.

## Run the demo

```powershell
.\Run-Demo.ps1
```

Or send one question:

```powershell
.\Run-Demo.ps1 -Question 'How should we monitor errors and performance in Python functions on AWS Lambda, and what does aws-powertools/powertools-lambda-python add?'
```

The Python client sends a request to the Parent. Foundry executes its selected A2A tools. You can also use the Parent directly in Foundry Playground without running this client.

The console prints the Parent name/version immediately and an elapsed-time waiting message every 10 seconds. These are local waiting indicators, not simulated child-agent execution events. Actual child calls are printed only from the completed service response. Progress is written to standard error so `python demo.py --json "Your question"` still produces clean JSON on standard output.

The demo and live verifier disable SDK automatic request retries and use a 300-second timeout, so one submission does not silently repeat billable Parent requests. HTTP 429 reports the rate limit and any `Retry-After` header; HTTP 424 reports a downstream tool failure and the available request ID. Check the trace before retrying, particularly after a timeout because the server may still be processing. Run demo requests sequentially and inspect the deployed model's RPM/TPM limits if throttling recurs. These client settings do not change Azure capacity or prevent retries internal to a remote service.

Suggested fresh-chat prompts:

| Prompt | Intended route |
| --- | --- |
| `Hello!` | Summarizer only; no research |
| `Incident notes: checkout errors rose to 12 percent at 09:00. We rolled back at 09:20. Errors were below 1 percent by 09:25. No payments were lost. What should I tell leadership?` | Summarizer only |
| `How should we monitor errors and performance in Python functions on AWS Lambda, and what does aws-powertools/powertools-lambda-python add?` | Researcher, then Summarizer |

The child selection is model-driven, not implemented with client-side keyword rules. Mandatory tool usage prevents the Parent from choosing a tool-free answer; it does not force both children for every turn, guarantee the correct child selection, or eliminate downstream service errors. The same setting applies in Playground and the Python client unless overridden by a request. Inspect the returned native tool calls and Foundry traces to demonstrate the actual route.

## Check behavior

Offline mocked tests do not invoke models or require deployment configuration:

```powershell
.\.venv\Scripts\python.exe -m unittest -q test_demo
```

For live verification after deployment:

```powershell
.\.venv\Scripts\python.exe verify.py --case autonomous_research --resume
```

`--resume` reuses evidence only when the saved native execution and agent versions match. If matching evidence is absent, it makes a live Parent request. The command also performs read-only configuration checks. Omit `--case` to verify all three scenarios. Generated `native-verification.json` contains service responses and is ignored by Git.

## Observability

```powershell
.\Enable-Insights.ps1
```

This optional setup creates Application Insights and Log Analytics, connects them to Foundry, and records the resource references in local deployment state. Use `Trace-Query.kql` in the Application Insights query context to inspect agent/tool spans. Also inspect the Playground trace tree and retrieval outputs for source evidence. A configured source alone does not prove that a particular request used it. Workspace retention is configured for 30 days; archive reviewed evidence separately if needed for a later presentation.

If a research request shows only Parent and a model call, inspect the saved response for actual A2A call items before assuming logs are missing. Confirm both Parent A2A tools have `send_credentials_for_agent_card=True`; for this deployment, anonymous child-card discovery returns 401. After correcting that setting, deploy only the Parent with `python deploy.py --agent parent`, select the new Parent version in Playground, and start a new chat. For retrieval proof, inspect `gen_ai.tool.call.result` (the `toolResult` column in the query) for source titles such as `aws-knowledge aws___search_documentation` and `deepwiki read_wiki_contents`.

Also confirm the selected Parent version has `tool_choice="required"`. An earlier Parent version used `auto` and sometimes returned a claimed research failure without making any A2A call despite having both tools attached. The required setting changes that tool-free behavior; earlier traces and historical customer-material snapshots are not updated retroactively.

## Customer materials

- [Standalone architecture and setup guide](Foundry-A2A-Architecture-Guide.html): native A2A explanation, setup, permissions, and demonstration guidance. Its recorded resource names, versions, and response IDs are a historical implementation snapshot, not values for your deployment.
- [Editable customer slide deck](Customer-Presentation/Foundry-IQ-Knowledge-Graphs-Customer-Deck.pptx): original explanation of the Ignite knowledge graph session, with simple speaker notes.
- [Offline speaking guide](Customer-Presentation/Foundry-IQ-Simple-Speaking-Guide.html): the slides, full simple-language talk track, and references. Download locally to open it; GitHub does not render this standalone HTML as a website.

## Main files

| File | Purpose |
| --- | --- |
| `deploy.py`, `Deploy.ps1` | Resource provisioning and native agent/A2A setup |
| `demo.py`, `Run-Demo.ps1` | Parent-only client; no local child executor |
| `verify.py` | Live service-evidence checks and reusable verification output |
| `test_demo.py` | Focused offline mocked tests |
| `enable_insights.py`, `Enable-Insights.ps1` | Optional monitoring setup |
| `config.example.json` | Shareable configuration template |

Local configuration, generated deployment state, verification evidence, virtual environments, and credentials are excluded by `.gitignore`.
