# Event-driven agent cascade: code, Strands Decider and Anthropic Claude

Build AI agents that react to business events without calling a large language model (LLM) for every
event. This sample sends each event to the cheapest layer that can handle it correctly, and calls Claude
only when reasoning is needed. On one week of accounts payable events it made **69% fewer Claude calls**
and used **79% fewer input tokens** than an agent that sends everything to Claude, and it passed more of the
outcome checks (16 of 16, against 15 of 16).

![Architecture: events flow from Amazon SQS to an AWS Lambda router, which calls Strands Decider on Amazon SageMaker AI or escalates to a Claude agent on Amazon Bedrock AgentCore Runtime; both act on an AP system in Amazon DynamoDB and Amazon S3](docs/architecture.png)

## The problem

Many agents are not chat assistants. They react to **events** from a business system: a new invoice, a
supplier email, a goods receipt, a manager's decision. Nobody chats with them.

The example here is **accounts payable (AP)**, the team that pays a company's suppliers. Before paying an
invoice, AP checks that the purchase order, the goods receipt and the invoice agree (the *3-way match*). When
they don't, the invoice becomes an **exception** that someone has to resolve: read the supplier's email,
check the contract, apply a credit note, ask a manager. An AI agent can take on that work.

The simplest design sends every event to an LLM. It works, but most events don't need one:

| Event | What it really needs |
|---|---|
| "Goods receipt GR-6620 recorded" | Re-run the 3-way match. That is arithmetic: **code**. |
| "We'll send a corrected invoice this week" | Understand one short email, choosing from a few fixed answers: **a small decision model**. |
| "The price was agreed by phone, pay as invoiced" | Read the contract, weigh the claim, ask the manager: **an LLM**. |

Sending all of them to an LLM costs tokens and seconds on every event, and the cost grows with volume. It
can also be less safe: an LLM that decides everything can break a business rule. In our test, the all-Claude
agent approved an invoice that the AP manager had put on hold.

## What you get from this sample

- **A pattern you can reuse for any event-driven agent** (claims, orders, tickets, alerts), not only AP:
  code for identity, a decision model for judgment, an LLM for reasoning.
- **Measured results**, on an evaluation you can run yourself: Claude calls, tokens, time and outcome checks
  for the cascade against an agent that sends everything to Claude ([Results](#results)).
- **Routing as data.** Which event goes to which layer, and the confidence threshold, live in one YAML file
  ([`cascade/routing_policy.yaml`](cascade/routing_policy.yaml)).
- **Design lessons from the evaluation:** keep the layers consistent, don't ask a decision model about
  identity, and enforce money rules in the system of record, not in the prompt
  ([Design points](#design-points-the-evaluation-and-review-forced-on-us)).
- **Two ways to run it:** locally in one process, or deployed with the AWS CDK on Amazon SQS, AWS Lambda,
  Amazon SageMaker AI and Amazon Bedrock AgentCore Runtime. A notebook
  ([`walkthrough.ipynb`](walkthrough.ipynb)) walks through one week of events and estimates the cost at your volume.

## The idea: a confidence-gated cascade

Each event goes through the layers in order, cheapest first:

| Layer | Handles | Example |
|---|---|---|
| **1. Code** | Identity and deterministic steps: which exception or invoice, the 3-way match, policy actions | A goods receipt arrives → re-run the match → matched → approve |
| **2. [Strands Decider](https://github.com/strands-labs/strands-decider)** | Routine judgments on short text, acted on only at confidence ≥ 0.9 | "Will issue a corrected invoice" → keep on hold; "Approve INV-4471, hold INV-4480" → act per invoice |
| **3. Anthropic Claude** on Amazon Bedrock | Reasoning, and any judgment below the threshold | "Pay as invoiced, the price was agreed by phone" → read the contract, ask the manager |

Decider acts only when it is confident; anything else goes on to Claude, so a hard case is never forced into a
cheap layer. The agent is built with [Strands Agents](https://strandsagents.com/), and all data is synthetic:
three fictional suppliers and one week of 31 events.

> **This is sample code, not production code. Don't deploy it to production as it is.** It shows a routing
> pattern on synthetic data. The AP system is a mock: it sends no emails, pays nothing, and doesn't connect to
> an ERP. The confidence threshold and Decider questions were tuned on one synthetic week. If you build on it:
> connect a real system of record and keep the money rules there (design point 3), have a person review what
> Claude does on vendor claims, tune the threshold on your own data, and add authentication for your callers,
> monitoring and alarms. Strands Decider is a Strands Labs project.

## Results

One week of AP events (`eval/events/ap_week.json`): 31 events across three vendors, checked by
code (16 checks: final invoice statuses, approval ordering, report contents). Anthropic Claude Sonnet 5.5 with
prompt caching on in every mode:

| | Claude handles every event | **Cascade, local** | **Cascade, cloud** |
|---|---|---|---|
| Checks passed | 15/16 | **16/16** | **16/16** |
| Claude model calls | 95 | 29 (−69%) | 31 (−67%) |
| Claude input tokens (cache-weighted) | 663,553 | 140,643 (−79%) | 146,203 (−78%) |
| Time for the week | 180 s | 108 s | 94 s (through the queue) |
| Events per layer | Claude 31 | code 18 · Decider 4 · Claude 9 | code 18 · Decider 4 · Claude 9 |

How to read this:

- **In this test, no automated action was wrong.** Decider acted on 4 events, all correctly. On 4 more its
  confidence was 0.79–0.90, below the 0.9 threshold, so they went to Claude: routing matched our labels on 27
  of 31 events (87%), and the 4 differences are escalations to Claude, not wrong actions. Tune the threshold on your
  own data, not on this test.
- **The check the all-Claude agent failed:** the AP manager put INV-4480 on hold "until Acme issues a credit
  note". When the credit note arrived, the all-Claude agent approved the invoice itself, before the manager
  released it ("I released it before this explicit release instruction arrived"). In the cascade, code stores
  the manager's hold and only a manager decision releases it (design point 3), so Claude asked the manager.
- **Cache-weighted** input counts cache reads at 0.1x and cache writes at 1.25x of the base input price;
  check current pricing for your model. The hosting cost of Decider is not included.
- Local runs used Decider on an Apple M4 (`--device mps`); cloud used `ml.g5.xlarge` (A10G). A Decider call
  took about 0.3 s on that endpoint.

## How it works

```
event ──► code: resolve identity from IDs; deterministic route?  ── act, done            (18 of 31)
            │   (cascade/routing_policy.yaml)
            ├─► Strands Decider: one call, several closed questions on short text
            │        confidence ≥ 0.9 and policy allows   ── code acts, done           (4 of 31)
            └─► Claude (Strands agent + AP tools, prompt caching)                        (9 of 31)
                    gets the event, the IDs code resolved, why it was routed, and a digest of
                    what code and Decider did since its last turn (from the activity log)
```

The same flow for one event, step by step. Every layer acts through the AP system, which enforces the money
rules (design point 3), so neither Decider's answer nor Claude's can approve what the rules refuse:

```mermaid
sequenceDiagram
    autonumber
    participant S as Event source
    participant R as Router (code)
    participant D as Strands Decider
    participant C as Claude agent
    participant AP as AP system
    S->>R: event with IDs only (invoice, email, credit note...)
    R->>AP: resolve identity from the IDs, run the 3-way match
    AP-->>R: records, match result, statuses
    alt deterministic route (18 of 31 events)
        R->>AP: act in code: approve if matched, apply credit, keep on hold
    else routine judgment on short text
        R->>D: short state + closed questions (one call)
        D-->>R: answer + confidence per question
        alt confidence ≥ 0.9 (4 of 31 events)
            R->>AP: act in code on the answer, as routing_policy.yaml says
        else below the threshold
            R->>C: escalate (see below)
        end
    else needs reasoning (dispute, partial credit, report)
        R->>C: event + resolved IDs + why it was routed + digest of what code and Decider did
        C->>AP: read contracts and emails with the AP tools
        C->>AP: act: hold, approve, email the vendor, ask the manager (9 of 31 events)
        AP-->>C: refused if a money rule says no
    end
    R->>AP: log the outcome (layer, actions, confidence) in the activity log
```

Routing is data, not code. [`cascade/routing_policy.yaml`](cascade/routing_policy.yaml) maps each event type and each
Decider answer to an action:

```yaml
confidence_threshold: 0.9
routes:
  vendor_email:
    question: email_intent
    when:
      will_issue_credit: {action: keep_on_hold}
      delivery_update:   {action: keep_on_hold}
      unrelated:         {action: ignore}
      pay_as_invoiced:   {action: escalate, why: "vendor disputes the exception; needs the contract"}
```

A Decider request is a short state and closed questions; a manager decision about two invoices is one call:

```json
{"state": "MANAGER MESSAGE: 'Approve INV-4471 at $27.00 as a one-off. Keep INV-4480 on hold until Acme issues a credit note.'",
 "questions": {
   "INV_4471": {"type": "choice", "instructions": "What does the manager decide for invoice INV-4471?", "criteria": {"approve": "", "hold": "", "reject": ""}},
   "INV_4480": {"type": "choice", "instructions": "What does the manager decide for invoice INV-4480?", "criteria": {"approve": "", "hold": "", "reject": ""}}}}
```

### The AP system and the events

`accounts_payable/ap_system.py` is the AP system that the router and the tools Claude uses work against, with two kinds of data:

- **Reference data, seeded once** (`accounts_payable/data/ap.json`): vendors, contracts, POs, goods receipts, invoices,
  emails and credit notes. Each record has `received_at`, and reads return only records received by the
  run's clock, so the agent cannot see Tuesday's email on Monday.
- **Run state, per `run_id`**: invoice statuses, credits, manager requests, the clock and the **activity
  log** of every action by any layer. A new test run is a new `run_id`; nothing is re-seeded.

Events carry only IDs (`{"type": "credit_note", "credit_note_id": "CN-220", "invoice_id": "INV-4480", ...}`),
like events from a real system. `InMemoryAPSystem` runs locally; `DynamoAPSystem` keeps reference data in
Amazon S3 and run state in Amazon DynamoDB. For a real deployment, implement the same class against your ERP.

### Design points the evaluation and review forced on us

1. **Keep the layers consistent.** In an early run Claude re-held an invoice that code had approved on the
   manager's decision, because it never saw that event. The fix: a business rule in the AP system (an
   approved or rejected invoice changes only through a manager decision) and an activity digest in every
   escalation.
2. **Don't ask the decision model about identity.** Telling "exception EX-01 for INV-4471" from "exception
   EX-02 for INV-4480" is exact matching for code. In [the experiment](experiments/context_offloading/README.md)
   Decider got that right 25% of the time, against 11 of 11 on short semantic judgments.
3. **Enforce money rules in the system of record, not in the prompt.** `accounts_payable/ap_system.py`
   applies them to code and Claude alike:
   - an invoice is approved only if the AP system has received it, it passes the 3-way match and it is within
     the approval limit (`auto_approve_max_total`), unless a manager decision that names that invoice is being
     applied;
   - only lines priced above the PO count as an overcharge, so a cheaper line cannot hide a dearer one;
   - a credit note applies only to its own invoice, only once, and against the total overcharge;
   - a manager's hold is stored with the manager's words, and only a manager decision releases it. When a
     held invoice later matches, code asks the manager (`ask_manager`) instead of approving it, because the
     hold's condition ("until we inspect the delivery") may be something no event reports.

## Try it locally

Prerequisites: Python 3.11+, Python 3.12 for the Decider server, [uv](https://docs.astral.sh/uv/), about 6 GB of
free memory, and AWS credentials with Amazon Bedrock access to an Anthropic Claude model (default
`us.anthropic.claude-sonnet-5-5`, us-west-2). Section 4 of the notebook lists the exact AWS Identity and Access Management (IAM) permissions.

**Credentials and Region.** The sample uses the standard
[boto3 credential chain](https://boto3.amazonaws.com/v1/documentation/api/latest/guide/credentials.html), so
anything that works for the AWS CLI works here. Set one of these in the terminal you start Jupyter from:

| You have | Set |
|---|---|
| An AWS CLI profile (`aws configure` or `aws configure sso`) | `export AWS_PROFILE=<your-profile>` (run `aws sso login` first for SSO) |
| Temporary keys (for example copied from your SSO portal) | `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN` |
| An Amazon EC2 instance role | nothing |

Every AWS client in the sample uses one Region: `AWS_REGION`, else `AWS_DEFAULT_REGION`, else us-west-2
(`cascade/aws.py`). A profile's own Region is ignored, so a profile set to us-east-1 cannot split calls
across Regions.

**Once:** get the code and install.

```bash
git clone https://github.com/aws-samples/sample-apj-sup-sa.git
cd sample-apj-sup-sa/agentic-workloads/event-driven-agent-cascade
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
uv venv -p 3.12 .venv-decider && VIRTUAL_ENV=.venv-decider uv pip install -r requirements-decider.txt
```

**Terminal 1:** start Strands Decider and leave it running (the first start downloads the model; wait for
`Uvicorn running on http://127.0.0.1:8000`).

```bash
cd sample-apj-sup-sa/agentic-workloads/event-driven-agent-cascade
.venv-decider/bin/strands-decider serve StrandsAgents/strands-decider-2B-qwen3.5-v1-2610 \
  --device mps --host 127.0.0.1 --port 8000          # --device cuda or cpu off Apple silicon
```

**Terminal 2:** set credentials and the Region, then run the tests and the notebook from the same terminal
(the notebook inherits its environment).

```bash
cd sample-apj-sup-sa/agentic-workloads/event-driven-agent-cascade
source .venv/bin/activate
export AWS_PROFILE=<your-profile>     # or the keys above
export AWS_REGION=us-west-2
aws sts get-caller-identity           # optional: confirms the credentials work

pytest                                # unit tests: no AWS, no Decider (about 1 second)
jupyter lab walkthrough.ipynb         # MODE = "local", then Run > Run All Cells (about 2 to 3 minutes)
```

[`walkthrough.ipynb`](walkthrough.ipynb) (saved with the outputs of a local run) explains the use case and
prerequisites, checks your setup, shows one Decider judgment up close, replays the week with the layer that
handled each event, compares it with an all-Claude agent, lists the escalations and why, lets you try your own
email text and threshold, and projects costs from your prices. Without the notebook,
`python eval/compare.py --runs 1` runs the same comparison from the command line.

When you are done, stop Decider with Ctrl+C in terminal 1 and shut down Jupyter.

## Deploy to AWS

```
notebook / eval ──► Amazon SQS (FIFO, one message group per run)
                        └─► AWS Lambda router: code + Strands Decider (Amazon SageMaker AI endpoint)
                                 │ escalations only
                                 └─► Amazon Bedrock AgentCore Runtime: Claude agent, one session per run and vendor
AP system: reference data in Amazon S3 (seeded by the stack), run state in Amazon DynamoDB (TTL 7 days)
```

Prerequisites: Node.js 22+, [uv](https://docs.astral.sh/uv/), git, AWS credentials allowed to deploy
AWS CloudFormation stacks with IAM roles, Amazon Bedrock access to the Claude model, and SageMaker endpoint
quota for the Decider instance. No Docker, and no local Decider server.

**Deploy** (from the sample folder; about 10 to 30 minutes the first time, mostly the Decider endpoint):

```bash
cd sample-apj-sup-sa/agentic-workloads/event-driven-agent-cascade
export AWS_PROFILE=<your-profile> AWS_REGION=us-west-2    # or keys; see "Credentials and Region" above
bash infra/deploy.sh
```

[`infra/deploy.sh`](infra/deploy.sh) does every step and skips the ones already done, so you can run it again
after a failure:

1. creates `.venv` if it is missing and installs the requirements, including those of the AWS Cloud
   Development Kit (AWS CDK) app;
2. checks your credentials and Region;
3. bootstraps the AWS CDK in the account and Region if needed;
4. deploys the Strands Decider SageMaker endpoint with the upstream
   [Strands Decider SageMaker stack](https://github.com/strands-labs/strands-decider/tree/main/deploy/sagemaker)
   (fetched into `infra/vendor/` at a pinned commit), or reuses the endpoint if it already exists;
5. builds the deployment packages (`infra/build_packages.sh`: Linux arm64 wheels, no Docker);
6. deploys the sample's stack (`infra/app.py`).

The AWS CDK asks before it creates IAM permissions; review them, then answer `y`. To run without prompts
after you have reviewed the IAM changes, set `CDK_REQUIRE_APPROVAL=never`.

**Pick the Decider instance** with `DECIDER_INSTANCE` (default `ml.m5.2xlarge`). The endpoint bills for every
hour it runs, whether or not events arrive (on-demand, us-west-2, November 2026; check
[current pricing](https://aws.amazon.com/sagemaker/pricing/)):

| Instance | Per hour | Per day idle | Decider call | Notes |
|---|---|---|---|---|
| `ml.m5.2xlarge` (CPU, default) | $0.461 | $11.06 | about 2.5 s (3 questions) | No GPU quota needed; the image is built in AWS CodeBuild during the deploy |
| `ml.g6.xlarge` (L4 GPU) | $1.1267 | $27.04 | not measured | Lower price than `ml.g5`; capacity varies by Region |
| `ml.g5.xlarge` (A10G GPU) | $1.408 | $33.79 | about 0.3 s | The instance the results above ran on |

```bash
DECIDER_INSTANCE=ml.g6.xlarge DECIDER_FALLBACKS=ml.g5.xlarge bash infra/deploy.sh   # GPU, with a fallback
```

**Recommendation:** keep the CPU default to try the sample. Events wait in the queue, so 2.5 s per Decider
call is fine for AP events; it costs 59% less than `ml.g6.xlarge` and needs no GPU quota. Choose a GPU when you
need sub-second judgments or a high event rate. The CPU figure is from the Strands Decider SageMaker README;
our runs used `ml.g5.xlarge`. To change the instance of an existing endpoint, add `DECIDER_REDEPLOY=1`.

**Run it:**

```bash
.venv/bin/python eval/compare.py --target cloud --runs 1    # about 2 minutes: checks, Claude calls, escalations
```

Or open the notebook (`jupyter lab walkthrough.ipynb`, after `pip install -r requirements-dev.txt` in `.venv`),
set `MODE = "cloud"` and run all cells. In cloud mode the notebook needs no local Decider server; the
identity running it needs the cloud-mode permissions in the notebook's section 4.

The stack creates no public endpoints: the bucket blocks public access and requires TLS, the queue and table are reachable only
with IAM credentials, and the router and the agent each have a role limited to what they call.

**Clean up** as soon as you are done; the Decider endpoint bills by the hour even when idle. The sample's own
stack (Amazon SQS, AWS Lambda, Amazon DynamoDB on demand, Amazon S3, Amazon Bedrock AgentCore Runtime) has no
hourly charge when idle; storage, logging and request charges still apply. Check current pricing.

```bash
bash infra/destroy.sh               # asks for "yes", then deletes the sample's stack and the Decider endpoint
KEEP_DECIDER=1 bash infra/destroy.sh   # or: delete only the sample's stack
```

## Code tour

Read in this order; each file starts with a docstring explaining its role.

| Step | File | What happens there |
|---|---|---|
| 1. An event arrives | `eval/events/ap_week.json` | The week's 31 events, each carrying only IDs (`{"type": "credit_note", "credit_note_id": "CN-220", "invoice_id": "INV-4480"}`) and a label of the layer it should reach |
| 2. Pick the route | `cascade/routing_policy.yaml` | Maps each event type, and each Decider answer, to an action: act in code, ask Decider, or escalate to Claude. Thresholds live here |
| 3. Route the event | `cascade/router.py` | `CascadeRouter.handle(event)`: sets the clock, calls the `_on_<event type>` handler, logs the outcome. Handlers resolve identity in code, then act, ask Decider, or escalate |
| 4. Ask Decider | `cascade/decider_questions.yaml`, `cascade/decider_questions.py`, `cascade/decider_client.py` | The closed questions (email intent, credit note coverage, manager decision per invoice) and the client that sends them to the local server or SageMaker |
| 5. Act in code | `accounts_payable/ap_system.py` | The AP system: the 3-way match, hold / approve / reject, the rule that final invoices change only by manager decision, the run clock and the activity log |
| 6. Escalate to Claude | `accounts_payable/claude_agent.py`, `accounts_payable/claude_tools.py` | The Strands agent with prompt caching, and the 15 tools it uses against the AP system |
| 7. Check the result | `eval/compare.py` | Replays the week (locally or through the deployed stack), runs the checks, and compares with an all-Claude agent |

In the cloud the same router and tools run in different places: `cloud/lambda_router.py` (AWS Lambda,
one SQS message per event) calls `cascade/router.py`, and `cloud/agentcore_claude_agent.py` (AgentCore
Runtime) runs the Claude agent. `accounts_payable/ap_system_dynamodb.py` is the same AP system backed by
DynamoDB and S3, and `infra/app.py` is the CDK stack.

## Adapting it to your domain

1. **Identity:** map an event to the records it concerns, from the IDs your events carry (`_invoices` in
   `cascade/router.py`).
2. **Deterministic steps:** the checks and actions that need no judgment (here `APSystem.match`).
3. **Judgments:** short, closed questions for Decider. Their wording and options are data, in
   `cascade/decider_questions.yaml`; `cascade/decider_questions.py` fills in the values and reads the answers. Keep the
   state short and the options explicit, give every option an action in `routing_policy.yaml` (a unit test checks
   this), and measure confidence on your own data before picking the threshold.
4. **Policy:** map events and answers to actions in `routing_policy.yaml`; anything else escalates.
5. **Invariants:** put rules that must hold whichever layer acts into the system of record, and give the LLM
   a digest of what the other layers did.

## Project layout

```
cascade/              the pattern: router.py, routing_policy.yaml, decider_questions.yaml and .py, decider_client.py
accounts_payable/     the example domain: ap_system.py (in memory), ap_system_dynamodb.py (cloud),
                      claude_agent.py, claude_tools.py, data/ (synthetic data and its generator)
cloud/                lambda_router.py (AWS Lambda), agentcore_claude_agent.py (AgentCore Runtime)
infra/                deploy.sh and destroy.sh (cloud mode in one command), build_packages.sh, the CDK app (app.py)
eval/                 events/ap_week.json, compare.py, results/
experiments/          context offloading: the approach we tried first, with its results
tests/                unit tests (no AWS needed)
docs/                 architecture.png, and its editable source in diagram/ (HTML and AWS icons)
walkthrough.ipynb     the guided notebook
```

## Limits

- Vendor emails and documents are untrusted input to Claude. The rules above cap what Claude can do with
  them, but a real deployment also needs review of every action Claude proposes on vendor claims, and
  monitoring.
- One synthetic domain and one week of events; tune thresholds and questions on your own data.
- A vendor's Claude session lives in one AgentCore runtime session; work spanning longer than a session
  would need its conversation persisted (for example with a Strands session manager).
- The accuracy of Decider was measured on short states; long or multi-topic text should go to the LLM.

## Security

See [CONTRIBUTING](../../CONTRIBUTING.md#security-issue-notifications) for more information.

## License

This library is licensed under the MIT-0 License. See the repository [LICENSE](../../LICENSE) file.
