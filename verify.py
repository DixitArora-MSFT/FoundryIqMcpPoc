import argparse
import json
import re
from datetime import datetime, timezone

from azure.ai.projects import AIProjectClient

from demo import ParentClient, ROOT
from deploy import Azure

SCENARIOS = {
    "greeting": ("Hello!", ["summarizer"]),
    "leadership_update": (
        "Incident notes: At 09:00 checkout errors rose to 12 percent. We rolled back a release at 09:20. By 09:25 errors were below 1 percent. No payments were lost. Root cause analysis is due tomorrow. What should I tell leadership?",
        ["summarizer"],
    ),
    "autonomous_research": (
        "Our Python functions on AWS Lambda are hard to troubleshoot. How should we monitor errors and performance, and what would aws-powertools/powertools-lambda-python add?",
        ["researcher", "summarizer"],
    ),
}


def validate_case(name, result):
    actual = [event["child"] for event in result["trace"] if event["action"] == "delegate"]
    expected = SCENARIOS[name][1]
    if actual != expected:
        raise AssertionError(f"{name}: expected native calls {expected}, got {actual}")
    if name == "autonomous_research":
        research = next(event["output"] for event in result["trace"]
                        if event["agent"] == "researcher" and event["action"] == "return")
        summary_call = next(event for event in result["trace"]
                            if event["action"] == "delegate" and event["child"] == "summarizer")
        summary = next(event["output"] for event in result["trace"]
                       if event["agent"] == "summarizer" and event["action"] == "return")
        arguments = json.loads(summary_call["arguments"])
        supplied = "\n".join(part.get("text", "") for part in arguments["message"]["parts"])
        urls = set(re.findall(r"https?://[^\s<>\]\)\u3010\u3011]+", research))
        if not urls or not any(url in supplied and url in summary for url in urls):
            raise AssertionError("Researcher sources were not passed to and preserved by Summarizer.")
    return actual


def main():
    parser = argparse.ArgumentParser(description="Verify server-side delegation. No child is invoked by this client.")
    parser.add_argument("--resume", action="store_true", help="Reuse passing evidence from the same agent versions.")
    parser.add_argument("--case", choices=SCENARIOS, help="Run only the selected case.")
    args = parser.parse_args()
    state = json.loads((ROOT / "deployment.json").read_text())
    azure = Azure(state)
    kb = azure.request("GET", f"{state['search_endpoint']}/knowledgebases/{state['knowledge_base']}?api-version={state['search_api_version']}", audience="https://search.azure.com")
    assert {source["name"] for source in kb["knowledgeSources"]} == {source["name"] for source in state["sources"]}
    evidence_path = ROOT / "native-verification.json"
    evidence = {"execution": "foundry_a2a", "agent_versions": state["agent_versions"], "cases": {}}
    if args.resume and evidence_path.exists():
        previous = json.loads(evidence_path.read_text())
        if previous.get("agent_versions") == state["agent_versions"] and previous.get("execution") == "foundry_a2a":
            evidence = previous
    with AIProjectClient(endpoint=state["project_endpoint"], credential=azure.credential) as project:
        for role, name in state["agents"].items():
            agent = project.agents.get(name)
            if role == "parent":
                version = project.agents.get_version(agent_name=name, agent_version=state["agent_versions"][role])
                assert [tool.type for tool in version.definition.tools] == ["a2a", "a2a"]
                assert version.definition.tool_choice == "required", "Parent must require a native child call."
                assert all(tool.as_dict().get("send_credentials_for_agent_card") is True
                           for tool in version.definition.tools), "Parent tools must authenticate child-card discovery."
            print(f"Confirmed {role}: {agent.name}", flush=True)
        with project.get_openai_client(max_retries=0, timeout=300.0) as client:
            for name, (question, _) in SCENARIOS.items():
                if args.case and args.case != name:
                    continue
                if name in evidence["cases"]:
                    validate_case(name, evidence["cases"][name])
                    print(f"Reusing passing native {name} case.", flush=True)
                    continue
                print(f"Checking native {name}: one request to Parent...", flush=True)
                result = ParentClient(client, state).run(question)
                result["question"] = question
                result["checked_at"] = datetime.now(timezone.utc).isoformat()
                evidence["cases"][name] = result
                evidence_path.write_text(json.dumps(evidence, indent=2))
                actual = validate_case(name, result)
                print(f"PASS {name}: Foundry invoked {actual}; response={result['response_id']}", flush=True)
    print("Service-generated A2A call IDs, inputs and outputs saved in native-verification.json.", flush=True)


if __name__ == "__main__":
    main()
