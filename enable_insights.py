import json
from datetime import datetime, timezone

from azure.ai.projects import AIProjectClient

from deploy import ARM, ROOT, Azure


def main():
    state_path = ROOT / "deployment.json"
    state = json.loads(state_path.read_text())
    azure = Azure(state)
    group_id = f"/subscriptions/{state['subscription_id']}/resourceGroups/{state['resource_group']}"
    suffix = state["account_name"].removeprefix("iqpoc-")
    workspace_name = "iqpoc-logs-" + suffix
    insights_name = "iqpoc-insights-" + suffix
    workspace_id = group_id + "/providers/Microsoft.OperationalInsights/workspaces/" + workspace_name
    insights_id = group_id + "/providers/Microsoft.Insights/components/" + insights_name
    common = {"location": state["location"], "tags": {"purpose": "foundry-iq-mcp-poc"}}

    print(f"Creating dedicated Log Analytics workspace: {workspace_name}", flush=True)
    workspace = azure.put_resource(workspace_id, "2023-09-01", {
        **common, "properties": {"sku": {"name": "PerGB2018"}, "retentionInDays": 30},
    })
    print(f"Creating Application Insights: {insights_name}", flush=True)
    insights = azure.put_resource(insights_id, "2020-02-02", {
        **common, "kind": "web", "properties": {
            "Application_Type": "web", "WorkspaceResourceId": workspace_id,
            "RetentionInDays": 30, "IngestionMode": "LogAnalytics",
            "Flow_Type": "Bluefield", "Request_Source": "rest",
        },
    })
    connection_url = f"{ARM}{state['project_id']}/connections?api-version=2025-06-01"
    existing = azure.request("GET", connection_url)
    monitoring = [item for item in existing.get("value", [])
                  if item.get("properties", {}).get("category") == "AppInsights"]
    if monitoring and monitoring[0]["properties"]["target"].lower() != insights_id.lower():
        raise RuntimeError("The project already has a different Application Insights connection; it was not changed.")
    connection_name = monitoring[0]["name"] if monitoring else "poc-app-insights"
    print(f"Connecting {insights_name} to Foundry project {state['project_name']}...", flush=True)
    azure.request("PUT", f"{ARM}{state['project_id']}/connections/{connection_name}?api-version=2025-06-01", {
        "properties": {
            "authType": "ApiKey", "category": "AppInsights", "target": insights_id,
            "credentials": {"key": insights["properties"]["ConnectionString"]},
            "isSharedToAll": False, "isDefault": True,
            "metadata": {"ResourceId": insights_id, "location": state["location"]},
        },
    })
    with AIProjectClient(endpoint=state["project_endpoint"], credential=azure.credential) as client:
        discovered = client.telemetry.get_application_insights_connection_string()
    if discovered != insights["properties"]["ConnectionString"]:
        raise RuntimeError("Foundry did not resolve the expected Application Insights connection.")
    state["observability"] = {
        "application_insights_name": insights_name,
        "application_insights_resource_id": insights_id,
        "application_insights_app_id": insights["properties"]["AppId"],
        "workspace_name": workspace_name,
        "workspace_resource_id": workspace_id,
        "workspace_customer_id": workspace["properties"]["customerId"],
        "connection_name": connection_name,
        "configured_at": datetime.now(timezone.utc).isoformat(),
        "portal_url": "https://portal.azure.com/#resource" + insights_id + "/overview",
    }
    state_path.write_text(json.dumps(state, indent=2))
    print("Application Insights is connected and discoverable from Foundry.", flush=True)
    print(state["observability"]["portal_url"], flush=True)


if __name__ == "__main__":
    main()
