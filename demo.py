import argparse
import json
import sys
from pathlib import Path
from threading import Event, Thread
from time import monotonic

from azure.ai.projects import AIProjectClient
from azure.identity import AzureCliCredential
from openai import APIConnectionError, APIStatusError, APITimeoutError

ROOT = Path(__file__).resolve().parent
A2A_CALLS = {"a2a_call", "a2a_preview_call"}
A2A_OUTPUTS = {"a2a_call_output", "a2a_preview_call_output"}


def native_result(response, state):
    if response.status != "completed":
        raise RuntimeError(f"Parent response {response.id} ended with {response.status}: "
                           f"{getattr(response, 'error', None)} {getattr(response, 'incomplete_details', None)}")
    data = response.model_dump(mode="json", warnings=False)
    trace = [{"agent": "parent", "action": "receive"}]
    names = {connection["name"]: role for role, connection
             in state["native_delegation"]["connections"].items()}
    pending = {}
    for item in data["output"]:
        kind = item["type"]
        if kind == "function_call":
            raise RuntimeError("Parent requested a client-side function. Deploy the native A2A parent; no local callbacks are supported.")
        if kind not in A2A_CALLS | A2A_OUTPUTS:
            continue
        if item.get("error") or item.get("status") != "completed":
            raise RuntimeError(f"Native A2A call failed: {item}")
        role = names.get(item.get("name"))
        if not role:
            raise RuntimeError(f"Unexpected A2A connection: {item.get('name')}")
        call_id = item["call_id"]
        if kind in A2A_CALLS:
            pending[call_id] = role
            trace.append({"agent": "parent", "action": "delegate", "child": role,
                          "call_id": call_id, "execution": "foundry_a2a",
                          "arguments": item.get("arguments")})
        else:
            if pending.pop(call_id, None) != role or not item.get("output"):
                raise RuntimeError(f"Missing or unmatched A2A result: {item}")
            trace.append({"agent": role, "action": "return", "call_id": call_id,
                          "output": item["output"], "execution": "foundry_a2a"})
    if pending:
        raise RuntimeError(f"Foundry returned no result for A2A calls: {pending}")
    if not response.output_text.strip():
        raise RuntimeError("Parent returned no answer.")
    trace.append({"agent": "parent", "action": "answer"})
    return {"answer": response.output_text, "trace": trace, "response_id": response.id,
            "execution": "foundry_a2a", "service_response": data}


class ParentClient:
    def __init__(self, client, state):
        if state.get("native_delegation", {}).get("protocol") != "a2a":
            raise RuntimeError("Native A2A is not configured. Run python deploy.py --agent parent first.")
        self.client = client
        self.state = state
        self.previous_response_id = None

    def run(self, question):
        reference = {"name": self.state["agents"]["parent"], "type": "agent_reference",
                     "version": self.state["agent_versions"]["parent"]}
        kwargs = {"input": [{"role": "user", "content": question}],
                  "extra_body": {"agent_reference": reference}, "max_output_tokens": 5000}
        if self.previous_response_id:
            kwargs["previous_response_id"] = self.previous_response_id
        response = self.client.responses.create(**kwargs)
        result = native_result(response, self.state)
        self.previous_response_id = response.id
        return result


def run_with_progress(parent, question, interval=10, output=None):
    output = sys.stderr if output is None else output
    name = parent.state["agents"]["parent"]
    version = parent.state["agent_versions"]["parent"]
    print(f"[Calling Foundry Parent {name}:{version}; Foundry executes the child calls.]",
          file=output, flush=True)
    finished = Event()
    started = monotonic()

    def report_wait():
        while not finished.wait(interval):
            elapsed = int(monotonic() - started)
            print(f"[Waiting for Foundry: {elapsed}s. No result yet; no new request submitted.]",
                  file=output, flush=True)

    reporter = Thread(target=report_wait, daemon=True)
    reporter.start()
    try:
        return parent.run(question)
    finally:
        finished.set()
        reporter.join()


def main():
    parser = argparse.ArgumentParser(description="Native Foundry A2A POC. This client only invokes Parent; Foundry invokes both children.")
    parser.add_argument("question", nargs="?")
    parser.add_argument("--json", action="store_true", help="Print the answer and service-generated delegation evidence.")
    args = parser.parse_args()
    path = ROOT / "deployment.json"
    if not path.exists():
        raise SystemExit("Run Deploy.ps1 first to create deployment.json.")
    state = json.loads(path.read_text())
    credential = AzureCliCredential(subscription=state["subscription_id"])
    with AIProjectClient(endpoint=state["project_endpoint"], credential=credential) as project:
        with project.get_openai_client(max_retries=0, timeout=300.0) as client:
            parent = ParentClient(client, state)
            if args.question:
                result = run_with_progress(parent, args.question)
                print(json.dumps(result, indent=2) if args.json else render(result))
                return
            print("Foundry IQ POC | Native Parent -> Researcher / Summarizer (A2A)")
            print("Public sources: AWS Knowledge + DeepWiki. Type exit to stop.")
            print("The client calls only Parent. Foundry selects and invokes the children.")
            while True:
                try:
                    question = input("\nYou: ").strip()
                except EOFError:
                    print("\nInput closed.")
                    return
                if question.lower() in ("exit", "quit"):
                    return
                if question:
                    print(render(run_with_progress(parent, question)))


def render(result):
    lines = [f"[Foundry Parent -> {event['child'].title()} | native A2A | {event['call_id']}]"
             for event in result["trace"] if event["action"] == "delegate"]
    lines.append(f"[Foundry response: {result['response_id']}]")
    return "\n".join(lines + ["\nParent: " + result["answer"]])


def cli():
    try:
        main()
    except APITimeoutError:
        raise SystemExit("Timed out waiting for Foundry. The server may still be processing; "
                         "check its trace before retrying. No automatic retry was made.") from None
    except APIStatusError as error:
        body = error.body if isinstance(error.body, dict) else {}
        detail = body.get("error", body)
        detail = detail if isinstance(detail, dict) else {}
        code = detail.get("code") or error.code or "unknown"
        message = detail.get("message") or str(error)
        request_id = error.request_id or body.get("request_id") or "not supplied"
        if error.status_code == 429:
            delay = error.response.headers.get("retry-after")
            guidance = (f"Retry-After: {delay}. " if delay else "Allow the rate-limit window to reset. ")
            guidance += "Avoid parallel demo requests; review model deployment limits if this recurs."
        elif error.status_code == 424:
            guidance = "A downstream tool failed. Inspect the Researcher and Foundry IQ spans in this request's trace."
        else:
            guidance = "Inspect the Foundry response and trace before retrying."
        raise SystemExit(f"Foundry request failed (HTTP {error.status_code}, {code}). "
                         f"{message}\n{guidance}\nRequest ID: {request_id}. No automatic retry was made.") from None
    except APIConnectionError as error:
        raise SystemExit(f"Could not connect to Foundry: {error}. No automatic retry was made.") from None


if __name__ == "__main__":
    cli()
