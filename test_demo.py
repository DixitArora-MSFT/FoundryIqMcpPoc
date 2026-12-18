import json
import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests
from openai import APIStatusError, RateLimitError

from demo import ParentClient, cli, native_result, run_with_progress
from deploy import configure_agents, configure_native_delegation, connect_knowledge_resource
from verify import validate_case


class NativeDelegationTests(unittest.TestCase):
    def test_native_tools_use_agent_identity_and_preserve_endpoint_protocols(self):
        from azure.ai.projects.models import AgentEndpointConfig, ProtocolConfiguration, ResponsesProtocolConfiguration
        azure, project = Mock(), Mock()
        state = {"agents": {r: "poc-" + r for r in ("parent", "researcher", "summarizer")},
                 "agent_versions": {"researcher": "3", "summarizer": "2"},
                 "project_id": "/projects/poc", "project_endpoint": "https://poc/api/projects/poc"}
        parent = SimpleNamespace(instance_identity=SimpleNamespace(principal_id="parent-id"))
        child = SimpleNamespace(agent_endpoint=AgentEndpointConfig(
            protocol_configuration=ProtocolConfiguration(responses=ResponsesProtocolConfiguration())))
        project.agents.get.side_effect = [parent, child, child]
        project.connections.get.side_effect = [SimpleNamespace(id="research-connection"), SimpleNamespace(id="summary-connection")]
        card = {"supportedInterfaces": [{"protocolVersion": "1.0", "protocolBinding": "JSONRPC"}]}
        azure.request.side_effect = [card, {}, card, {}]
        tools = configure_native_delegation(azure, state, project)
        self.assertEqual([t.as_dict()["type"] for t in tools], ["a2a", "a2a"])
        self.assertEqual([t.project_connection_id for t in tools], ["research-connection", "summary-connection"])
        self.assertTrue(all(t.as_dict().get("send_credentials_for_agent_card") is True for t in tools))
        for request in azure.request.call_args_list:
            if request.args[0] == "PUT":
                self.assertEqual(request.args[2]["properties"]["authType"], "AgenticIdentityToken")
                self.assertEqual(request.args[2]["properties"]["audience"], "https://ai.azure.com")
        self.assertEqual(azure.role.call_count, 2)
        self.assertEqual(azure.role.call_args_list[0].args[0], "/projects/poc/agents/poc-researcher")
        self.assertEqual(azure.role.call_args_list[0].args[1], "parent-id")
        endpoint = project.agents.update_details.call_args_list[0].kwargs["agent_endpoint"]
        self.assertIsNotNone(endpoint.protocol_configuration.responses)
        self.assertIsNotNone(endpoint.protocol_configuration.a2a)

    def test_parent_without_identity_fails_before_enabling_children(self):
        azure, project = Mock(), Mock()
        project.agents.get.return_value = SimpleNamespace(instance_identity=None)
        with self.assertRaisesRegex(RuntimeError, "no identity"):
            configure_native_delegation(azure, {"agents": {"parent": "poc-parent"}}, project)
        project.agents.update_details.assert_not_called()

    def test_parent_deployment_requires_tools_and_keeps_child_versions(self):
        from azure.ai.projects.models import A2ATool
        azure, project = Mock(), Mock()
        state = {"model": "test-model", "project_endpoint": "https://example.test",
                 "knowledge_mcp_url": "https://example.test/mcp", "connection_name": "poc-foundry-iq",
                 "native_delegation": {"protocol": "a2a"},
                 "agents": {r: "poc-" + r for r in ("parent", "researcher", "summarizer")},
                 "agent_versions": {"parent": "7", "researcher": "3", "summarizer": "2"}}
        tools = [A2ATool(project_connection_id="research-connection"),
                 A2ATool(project_connection_id="summary-connection")]
        project.agents.create_version.return_value = SimpleNamespace(version="8")
        with patch("deploy.AIProjectClient", return_value=project), \
                patch("deploy.configure_native_delegation", return_value=tools), patch("deploy.ROOT"):
            configure_agents(azure, state, selected_role="parent")
        project.agents.create_version.assert_called_once()
        created = project.agents.create_version.call_args.kwargs
        self.assertEqual(created["agent_name"], "poc-parent")
        self.assertEqual(created["definition"].as_dict()["tool_choice"], "required")
        self.assertEqual(created["definition"].tools, tools)
        self.assertEqual(state["agent_versions"], {"parent": "8", "researcher": "3", "summarizer": "2"})
        endpoints = {c.kwargs["agent_name"]: c.kwargs["agent_endpoint"]
                     for c in project.agents.update_details.call_args_list}
        self.assertEqual(endpoints["poc-parent"].version_selector.version_selection_rules[0].agent_version, "8")


def response(name, output=(), text="", status="completed"):
    return SimpleNamespace(id=name, output_text=text, status=status,
                           model_dump=lambda **kwargs: {"id": name, "status": status, "output": list(output)})


def call(name, arguments, kind="a2a_preview_call"):
    return {"type": kind, "name": "poc-a2a-" + name, "arguments": json.dumps(arguments),
            "call_id": name + "-call", "status": "completed"}


class ParentClientTests(unittest.TestCase):
    def parent(self, responses):
        client = Mock()
        client.responses.create.side_effect = responses
        state = {"agents": {"parent": "poc-parent"}, "agent_versions": {"parent": "6"},
                 "native_delegation": {"protocol": "a2a", "connections": {
                     r: {"name": "poc-a2a-" + r} for r in ("researcher", "summarizer")}}}
        return ParentClient(client, state), client

    def test_greeting_does_not_invoke_children(self):
        parent, client = self.parent([response("p1", text="Hello!")])
        result = parent.run("Hello")
        self.assertEqual(result["answer"], "Hello!")
        self.assertEqual(client.responses.create.call_count, 1)
        self.assertFalse(any(e["action"] == "delegate" for e in result["trace"]))

    def test_service_delegation_never_executes_children_locally(self):
        output = []
        for role in ("researcher", "summarizer"):
            output.append(call(role, {"message": {"parts": [{"text": "Supplied findings"}]}}))
            output.append({"type": "a2a_preview_call_output", "name": "poc-a2a-" + role,
                           "call_id": role + "-call", "status": "completed", "output": "Grounded findings"})
        parent, client = self.parent([response("p1", output, text="Final summary")])
        result = parent.run("How should we monitor errors and performance in Python functions on AWS Lambda?")
        self.assertEqual([e["child"] for e in result["trace"] if e["action"] == "delegate"], ["researcher", "summarizer"])
        client.responses.create.assert_called_once()
        self.assertEqual(client.responses.create.call_args.kwargs["extra_body"]["agent_reference"]["name"], "poc-parent")
        self.assertEqual(result["trace"][1]["call_id"], "researcher-call")

    def test_client_side_function_is_rejected_without_executing_it(self):
        parent, client = self.parent([response("p1", [{"type": "function_call", "name": "researcher"}])])
        with self.assertRaisesRegex(RuntimeError, "client-side function"):
            parent.run("Something")
        self.assertEqual(client.responses.create.call_count, 1)

    def test_incomplete_response_is_not_reported_as_success(self):
        parent, _ = self.parent([response("p1", text="Partial", status="incomplete")])
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            parent.run("Hello")

    def test_failed_native_tool_is_not_reported_as_success(self):
        item = call("researcher", {})
        item["status"] = "failed"
        parent, _ = self.parent([response("p1", [item], text="Could not research")])
        with self.assertRaisesRegex(RuntimeError, "A2A call failed"):
            parent.run("Question")

    def test_missing_native_result_fails_explicitly(self):
        parent, _ = self.parent([response("p1", [call("researcher", {})], text="Answer")])
        with self.assertRaisesRegex(RuntimeError, "no result"):
            parent.run("Question")

    def test_follow_up_only_sends_parent_previous_response(self):
        parent, client = self.parent([response("p1", text="Hello"), response("p2", text="Follow-up")])
        parent.run("Hello")
        parent.run("Follow-up")
        self.assertEqual(client.responses.create.call_count, 2)
        self.assertEqual(client.responses.create.call_args.kwargs["previous_response_id"], "p1")

    def test_legacy_state_cannot_silently_run_local_orchestration(self):
        with self.assertRaisesRegex(RuntimeError, "Native A2A is not configured"):
            ParentClient(Mock(), {"agents": {"parent": "poc-parent"}})


class CliFeedbackTests(unittest.TestCase):
    def test_waiting_message_appears_before_the_parent_returns_without_resubmitting(self):
        waiting = Event()

        class Output(io.StringIO):
            def write(self, text):
                result = super().write(text)
                if "Waiting for Foundry" in text:
                    waiting.set()
                return result

        def finish(question):
            self.assertTrue(waiting.wait(2), "No progress was shown while the Parent was blocked.")
            return {"answer": "Done"}

        parent = SimpleNamespace(state={"agents": {"parent": "poc-parent"},
                                        "agent_versions": {"parent": "7"}},
                                 run=Mock(side_effect=finish))
        output = Output()
        result = run_with_progress(parent, "Question", interval=0.01, output=output)
        self.assertEqual(result["answer"], "Done")
        self.assertIn("poc-parent:7", output.getvalue())
        parent.run.assert_called_once_with("Question")

    def test_cli_keeps_json_clean_and_disables_sdk_retries(self):
        state = {"subscription_id": "test-sub", "project_endpoint": "https://example.test",
                 "agents": {"parent": "poc-parent"}, "agent_versions": {"parent": "7"},
                 "native_delegation": {"protocol": "a2a", "connections": {}}}
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("demo.ROOT") as root, patch("demo.AIProjectClient") as factory, \
                patch("demo.AzureCliCredential"), patch("sys.argv", ["demo.py", "Hello", "--json"]), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            root.__truediv__.return_value.exists.return_value = True
            root.__truediv__.return_value.read_text.return_value = json.dumps(state)
            project = factory.return_value.__enter__.return_value
            client = project.get_openai_client.return_value.__enter__.return_value
            client.responses.create.return_value = response("r1", text="Hello!")
            cli()
            project.get_openai_client.assert_called_once_with(max_retries=0, timeout=300.0)
            client.responses.create.assert_called_once()
        self.assertEqual(json.loads(stdout.getvalue())["answer"], "Hello!")
        self.assertIn("Calling Foundry Parent poc-parent:7", stderr.getvalue())

    def test_cli_reports_rate_limit_and_dependency_errors_without_retrying(self):
        for status, code, error_type, expected in (
            (429, "rate_limit_exceeded", RateLimitError, "Retry-After: 60"),
            (424, "tool_server_error", APIStatusError, "A downstream tool failed"),
        ):
            with self.subTest(status=status):
                http_response = requests.Response()
                http_response.status_code = status
                http_response.headers.update({"retry-after": "60", "x-request-id": "req-test"})
                http_response.request = requests.Request("POST", "https://example.test/responses").prepare()
                error = error_type("Request failed", response=http_response,
                                   body={"code": code, "message": "Request failed"})
                with patch("demo.main", side_effect=error) as main:
                    with self.assertRaises(SystemExit) as caught:
                        cli()
                message = str(caught.exception)
                self.assertIn(expected, message)
                self.assertIn("req-test", message)
                self.assertIn("No automatic retry", message)
                main.assert_called_once_with()


class NativeEvidenceTests(unittest.TestCase):
    def evidence(self, supplied):
        return {"trace": [
            {"agent": "parent", "action": "delegate", "child": "researcher"},
            {"agent": "researcher", "action": "return",
             "output": "Use structured logs. https://docs.aws.amazon.com/example\u30106:1\u2020source\u3011"},
            {"agent": "parent", "action": "delegate", "child": "summarizer",
             "arguments": json.dumps({"message": {"parts": [{"text": supplied}]}})},
            {"agent": "summarizer", "action": "return",
             "output": "Use logs: https://docs.aws.amazon.com/example"},
        ]}

    def test_source_links_with_attached_citation_markers_are_matched(self):
        result = self.evidence("Use structured logs. https://docs.aws.amazon.com/example")
        self.assertEqual(validate_case("autonomous_research", result), ["researcher", "summarizer"])

    def test_summary_call_without_research_findings_is_rejected(self):
        with self.assertRaisesRegex(AssertionError, "not passed"):
            validate_case("autonomous_research", self.evidence("Summarize these findings"))


class KnowledgeConnectionTests(unittest.TestCase):
    def setUp(self):
        self.state = {"project_id": "/projects/poc", "search_endpoint": "https://poc.search.windows.net",
                      "search_id": "/search/poc", "search_name": "poc", "location": "eastus2",
                      "search_location": "centralindia", "search_api_version": "2026-08-01-preview"}
        self.connection = {"name": "existing-search", "properties": {
            "category": "CognitiveSearch", "target": self.state["search_endpoint"]}}

    def test_creates_portal_resource_link_without_changing_agent_mcp(self):
        azure = Mock()
        azure.request.side_effect = [{"value": []}, {}, self.connection]
        connect_knowledge_resource(azure, self.state)
        created = azure.request.call_args_list[1].args[2]["properties"]
        self.assertEqual(created["category"], "CognitiveSearch")
        self.assertEqual(created["authType"], "AAD")
        self.assertEqual(created["target"], self.state["search_endpoint"])
        self.assertEqual(created["metadata"]["location"], "centralindia")
        self.assertNotIn("knowledge_mcp_url", self.state)

    def test_reuses_an_existing_search_link(self):
        azure = Mock()
        azure.request.side_effect = [{"value": [self.connection]}, self.connection]
        connect_knowledge_resource(azure, self.state)
        self.assertEqual(self.state["knowledge_resource_connection"], "existing-search")
        self.assertTrue(all(call.args[0] == "GET" for call in azure.request.call_args_list))


if __name__ == "__main__":
    unittest.main()
