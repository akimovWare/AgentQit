# Give the QA supervisor a choice

The experimental [feature driver](../src/qa_autonomous/feature/cycle.py)
accepts a text task and a decision provider on a configured project. The
host owns the approved sources, observations, input vectors, expected
values, execution and review. A provider can prioritize work, extract
criteria and risks, request table expansion or explain a stop.

## Try a single task offline

From the matching checkout, use a private state directory and the scripted
provider. This first command records decisions. The second uses the
recording against fresh observations.

```sh
uv run --frozen python -m examples.autonomous.decision_lab \
  --state .agentqit/lab.db --request-id original --case defect \
  --task "Prioritize the UI after cancellation."
uv run --frozen python -m examples.autonomous.decision_lab \
  --state .agentqit/lab.db --request-id repeat --case defect \
  --task "Prioritize the UI after cancellation." --replay original
```

Both runs should report FAIL. Inspect `result.planning.calls` for the
selected checks, justification and cited sources. Compare the first action
with a new request using `--task "Prioritize inventory after cancellation."`
The script understands only the example vocabulary. Omitting the supervisor
in Python preserves the [prepared cycle](prepared-cycle.md).

Every decision is committed before dispatch. A fresh request ID replays
an approved recording only when the prompts match, including prior
observations and the instructions. Reusing the original ID resumes the
same run. A provider, task, policy, profile or limit change requires a new
ID. A lost pending model turn stops at expiry with unknown usage. The
host never silently resends that request. A completed observation survives
process loss and a resumed design uses the recorded decision.

## Choose the decision source

A host can pass `supervisor=Supervisor(task, provider, limits)` to
`drive`. The host owns the provider and awaits `provider.aclose()` in a
`finally` block. Register sensitive values with a `SecretRedactor` and pass it
as `redactor=` before building prompts. Only use nonsecret, reviewed source
excerpts and task descriptions. The redactor cannot identify every secret
in arbitrary prose. Never use a task to select a provider, executable,
endpoint, credential, catalog or project.

- The [completion interface](../src/qa_autonomous/sdk/completion.py) carries
  a schema, instructions, filtered context, a turn number and metering.
  The same transport can support another role with a different schema.
  Python providers run with the host's permissions.
- The [QA layer](../src/qa_autonomous/feature/supervisor.py) constructs
  prompts, checks source references, verifies choices and handles timeouts.
  It uses the existing `Designer`, `Workflow.propose` and independent audit.
  The observatory's `ModelProvider.decide(Step)` still handles its existing
  single-operation protocol.
- The [Codex adapter](../src/qa_autonomous/adapters/codex.py) uses
  `codex exec --json --output-schema`
  with a pinned CLI version, model and structured output. It requires
  ChatGPT login and leaves authentication to the CLI. Only use a trusted
  installation and a dedicated account
  or home directory with no unrelated tools or credentials. The adapter
  starts in an empty directory, ignores user configuration, requests
  read-only execution and disables shell, web search, plugins and
  multi-agent features. Unexpected tool events fail the turn. These flags
  are defense in depth. Isolate the process at the OS boundary for
  sensitive data and confirm that local policy allows the destination.
- Claude Code supports `claude -p --output-format json` for
  non-interactive structured output. Its response envelope, usage and
  authentication terms described in its Legal and Compliance guide
  need a separate integration. AgentQit has no Claude adapter and does
  not collect or forward subscription credentials.

### Optional real provider

First confirm the CLI login, plan limits, selected model and approved
data. Each turn can consume account quota. The example requires an
absolute CLI path, exact version string and a model available to that
ChatGPT account. The adapter
checks `codex login status` and refuses API key sessions. It passes
host HTTP and HTTPS proxy, bypass and certificate settings to the CLI
but excludes provider API keys and endpoint overrides from the environment.
The following example sends a synthetic
task through the locally authenticated CLI when explicitly invoked.

```sh
codex login status
uv run --frozen python -m examples.autonomous.decision_lab \
  --state .agentqit/lab.db --request-id cli-trial --case pass \
  --task "Check cancellation, starting with inventory." \
  --executable "$(command -v codex)" --version "$(codex --version)" \
  --model "$APPROVED_MODEL"
```

A local login can be stale. If a turn returns `MODEL_LOGIN_REQUIRED`,
sign in again with ChatGPT using the same CLI home and start a new
request ID. The runner does not retry the failed request or switch to
another credential. Check the JSON result for the cycle status and
reason even when the command itself succeeds.

The adapter checks the executable's reported version before sending the
prompt. Use a verified binary and a compatible CLI supporting the listed
flags. The version string is not an integrity check. The default limits
are five model turns, 60 seconds per turn and 30,000 reported tokens per
run. Token counts are checked when the provider returns. One request
can exceed the remaining limit before its response is rejected. Use
provider-side controls for a hard spending ceiling. Missing metering
stops the run. No monetary price is inferred from usage. Script and
replay turns count as decisions and consume zero provider tokens.

## Plan and choose observations

1. The first turn receives reviewed rules, change excerpts, task, objective
   names, capabilities, approved levels and remaining read and call limits.
   The prompt omits the subject, build, fixture label, oracle, raw responses,
   credentials and operation inputs. The supervisor asks for the objective
   matching the requested priority, falling back to the highest risk.
2. A direct design binds one scenario per objective. It bypasses
   `TableDesigner`. For structured factors the provider proposes boundaries
   and chooses the table tool. The host expands the approved vectors and
   independently checks coverage. Provide one pinned `Variant` expectation
   per vector. The [credits example](../examples/autonomous/decision_lab.py)
   checks 9, 10 and 11 for a minimum of 10. A proposed threshold of 10
   against an approved boundary of 5 stops with `BOUNDARY_CONFLICT`.
3. Each criterion must cite an approved source. These checks establish
   provenance. A citation alone cannot prove the model understood the rule.
   The audit uses the host's original requirement text and oracle.
4. After a read, the provider sees outstanding check IDs, approved
   mandatory flags, factor levels and prior check outcomes. A priority
   changes the order of work. The supervisor asks for remaining mandatory
   coverage even after a failure or gap. It selects a remaining check
   only when there is a choice. A repeated or unavailable target stops
   with `NO_PROGRESS`. A provider cannot add an operation, drop mandatory
   coverage, approve its own evidence or set a verdict.

## Evaluate without account access

```sh
uv run --frozen python -m examples.autonomous.decision_lab --state .agentqit/evaluation.db --seed 42
```

This runs 30 synthetic cases in random order for both the deterministic
control and scripted candidate. Five Orders tasks and five credit thresholds
each have a matching, defective and incomplete fixture. The evaluator keeps
labels outside prompts and checks the failing operation or the exact missing
observation. It counts first attempts separately, includes failures and keeps
every retry, elapsed time and reported usage. It also compares the first
attempted operation with an optional `expected_first` label, even when
the read fails. A blocked plan counts as a miss for a labeled task.
The sample labels 12 Orders trials. The three agreement checks allow
either surface to go first and the credit trials have one objective.
Compare `priority_hits` with `priority_tasks` separately from correctness.
A correct defect or gap can coexist with incomplete work. Each row reports
`unattempted` mandatory checks from the audit with no read attempt.
`partial_runs` counts first attempts with at least one such check. Before
a design exists there may be no audit targets. Inspect stop reasons too.
Use `--repeats 2` for a second attempt. A real provider on the whole suite also requires `--live-suite`.
Each case has its own budget. The suite has no global spending cap.
If the CLI version changes, login is required or the selected model is
unsupported, the suite stops. The `halted` field records `PROVIDER_CHANGED`,
`MODEL_LOGIN_REQUIRED` or `MODEL_UNSUPPORTED` respectively.
The summary only covers attempted runs. A complete suite sets `halted`
to null.

This exercise verifies the evaluation harness. The variants share scenario
families and the approved checks are supplied. Passing them cannot establish
generalization to unseen projects. For an independent evaluation, supply
held-out `Trial` instances to `evaluate`, fix versions and limits before the
run, and have a separate evaluator review plan relevance and sources. Keep
tasks and labels private and include missing evidence and failure cases.

## Read-only API pilot

The [pilot adapter](../src/qa_autonomous/adapters/pilot.py) accepts an
already entered Python client for **one approved QA workspace**, a pinned
profile, a tuple of `Read` bindings and an `enabled` callback. The host
authenticates the principal, binds the project and endpoint, selects the
approved build and has to authorize each input. Use read-only service
credentials. Supply a projection that checks the exact response identity
and build and returns one bounded signal. The host must review the
operation description hash independently before enabling a pilot.

```python
pilot = Pilot(client, profile, reads, enabled=access_is_current)
run = await drive(store, request, profile, pilot.read, review, supervisor=supervisor)
```

The reader rechecks the operation hash, pinned input, GET method, mutation
flag, QA environment and enablement before dispatch. It verifies the
session receipt and preserves source attempt and session IDs. Revoking
enablement stops subsequent dispatches. A request already sent can still
reach the service. Cancel to fence outstanding results and keep the
journal. Start a fresh request without the supervisor for deterministic
operation. An API-only pilot cannot confirm a required UI observation.

The [integration tests](../tests/lab/test_decision_adapters.py) use a real
AgentQit client and session journal with an in-memory HTTP transport.
External execution requires a named environment, authorized scope and
a separate go-ahead for data sent to a model provider.
