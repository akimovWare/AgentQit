"""Build non-executable guide and invocation metadata for the CLI."""

from __future__ import annotations

from typing import Any

from qa_cli.selection import InvocationScope
from qa_cli.settings import DEFAULT_PROFILE, Settings
from qa_runtime import plugins
from qa_runtime.errors import RuntimeFailure
from qa_runtime.models import OperationDefinition, ParameterDefinition, Profile
from qa_runtime.security import SecretRedactor


def _parameter_placeholder(parameter: ParameterDefinition) -> str | dict[str, Any]:
    if parameter.decimal:
        return "<fixed-point decimal string>"
    if parameter.location == "credential-body":
        return "<credential-reference>"
    if parameter.enum:
        return f"<one of: {', '.join(parameter.enum)}>"
    if parameter.format == "uuid":
        return "<uuid>"
    if parameter.format == "date":
        return "<ISO-8601 date>"
    if parameter.format == "date-time":
        return "<ISO-8601 date-time with UTC offset>"
    if parameter.value_type == "object":
        if parameter.properties:
            return {
                name: _parameter_placeholder(definition) for name, definition in sorted(parameter.properties.items())
            }
        return {"<field>": "<value>"}
    if parameter.value_type == "array" and parameter.items is not None:
        return [_parameter_placeholder(parameter.items)]
    return f"<{parameter.value_type or 'value'}>"


def invocation_hint(
    operation: OperationDefinition,
    profile: Profile | None = None,
    profile_name: str = DEFAULT_PROFILE,
    *,
    scope: InvocationScope | None = None,
) -> dict[str, Any]:
    required_input = {
        name: _parameter_placeholder(parameter)
        for name, parameter in sorted(operation.parameters.items())
        if parameter.required
        and (profile is None or (profile.defaults.get(name) is None and parameter.default is None))
    }
    invocation = {
        "argvTemplate": [
            "qa",
            "invoke",
            operation.id,
            *(scope.argv() if scope is not None else ["--profile", profile_name]),
            "--input-json",
            "<JSON_OBJECT>" if required_input else "{}",
            "--output",
            "json",
        ],
        "inputTemplate": required_input,
        "safety": {
            "admission": operation.admission,
            "mutating": operation.mutating,
            "explicitAuthorizationRequired": operation.mutating,
            "requiredFlag": "--allow-mutation" if operation.mutating else None,
            "requiredEnvironment": "qa" if operation.mutating else None,
        },
    }
    if profile is not None:
        redactor = SecretRedactor()
        profile_defaults = redactor.redact(
            {
                name: profile.defaults[name]
                for name in sorted(operation.parameters)
                if profile.defaults.get(name) is not None
            }
        )
        operation_defaults = redactor.redact(
            {
                name: parameter.default
                for name, parameter in sorted(operation.parameters.items())
                if profile.defaults.get(name) is None and parameter.default is not None
            }
        )
        invocation["effectiveInput"] = {
            "callerRequired": sorted(required_input),
            "profileDefaults": profile_defaults,
            "operationDefaults": operation_defaults,
        }
    return invocation


def task_workflow() -> list[dict[str, str]]:
    return [
        {
            "step": "requirements",
            "instruction": "Read the task requirements and expected behavior.",
        },
        {
            "step": "changes",
            "instruction": "Read the changes and affected service relationships. Implementation explains the change; "
            "it does not establish expected behavior.",
        },
        {
            "step": "context",
            "instruction": "Find guides through registry describe. Verify sources, revisions, and applicability. "
            "Record an unknown deployed version as a limitation.",
        },
        {
            "step": "select-observations",
            "instruction": "Choose main, boundary, and side-effect observations. Record expectations and their sources "
            "before acting. A guide is descriptive context.",
        },
        {
            "step": "investigate",
            "instruction": "Invoke individual operations within the authorized task. Capture baseline and responses; "
            "choose the next action from evidence. Report unavailable observations.",
        },
        {
            "step": "conclude",
            "instruction": "Compare facts with requirements and cite evidence. Distinguish defects, stale guides, "
            "and incomplete data; do not adjust expectations to match implementation.",
        },
    ]


def related_guides(product: str, operation_id: str) -> list[dict[str, Any]]:
    try:
        plugin = plugins.product_plugin_for(product)
    except RuntimeFailure as error:
        # Describing an explicit registry does not require an installed product.
        if error.code == "PRODUCT_NOT_FOUND":
            return []
        raise
    return [
        {
            "id": guide.id,
            "purpose": guide.purpose,
            "argv": ["qa", "guide", guide.id, "--product", plugin.product_id, "--output", "json"],
        }
        for guide in sorted(plugin.guides_for(operation_id), key=lambda item: item.id)
    ]


def guide_payload(product_plugin=None, settings: Settings | None = None) -> dict[str, Any]:
    selected_settings = settings or Settings()
    selected_product = (
        product_plugin.product_id if product_plugin is not None else (selected_settings.product or "<product-id>")
    )
    product_args = ["--product", selected_product]
    registry_args = (
        ["--registry", str(selected_settings.registry_path.expanduser().absolute())]
        if selected_settings.registry_path is not None
        else []
    )
    payload = {
        "productDiscovery": {
            "argv": ["qa", "product", "list", "--output", "json"],
            "selection": "Use --product or QA_CLI_PRODUCT; a single installed product is selected automatically.",
        },
        "taskWorkflow": task_workflow(),
        "workflow": [
            {
                "step": "discover",
                "argv": ["qa", "registry", "list", *product_args, *registry_args, "--output", "json"],
                "read": "result.operations: purpose, admission, mutating and parameter names",
            },
            {
                "step": "inspect",
                "argv": [
                    "qa",
                    "registry",
                    "describe",
                    "<operation-id>",
                    *product_args,
                    *registry_args,
                    "--output",
                    "json",
                ],
                "read": "result.parameters, result.invocation and result.guides",
            },
            {
                "step": "configure-selected-operations",
                "argv": [
                    "qa",
                    "config",
                    "requirements",
                    "--operation",
                    "<operation-id>",
                    *product_args,
                    *registry_args,
                    "--output",
                    "json",
                ],
                "read": "credentialRefs, prerequisites, templateFields and callerRequired; no profile is needed",
            },
            {
                "step": "invoke",
                "argvSource": "registry describe -> result.invocation.argvTemplate",
                "instruction": "Prepare the profile with config init if needed, complete its prerequisites, "
                "then run doctor and plan for the selected operation and exact input. "
                "Replace placeholders and pass one JSON object; do not invent parameters. "
                "Invoke only within an explicitly authorized QA task.",
            },
        ],
        "configuration": {
            "defaultProfile": selected_settings.profile,
            "recommendedProfile": DEFAULT_PROFILE,
            "profilePath": str(selected_settings.profiles_dir / "<name>.yaml"),
            "authLoginArgv": [
                "qa",
                "auth",
                "login",
                "--profile",
                selected_settings.profile,
                "--profiles-dir",
                str(selected_settings.profiles_dir.expanduser().absolute()),
            ],
            "credentialsNote": "Vault bindings belong to the selected profile. auth login is an explicit local "
            "OIDC browser login; CI uses authMode=token-env and a job-scoped VAULT_TOKEN. "
            "Never print credentials or transfer a personal login session to CI.",
            "initArgv": [
                "qa",
                "config",
                "init",
                "--operation",
                "<operation-id>",
                "--profile",
                selected_settings.profile,
                "--profiles-dir",
                str(selected_settings.profiles_dir.expanduser().absolute()),
                *product_args,
                *registry_args,
                "--output",
                "json",
            ],
            "requirementsArgv": [
                "qa",
                "config",
                "requirements",
                "--operation",
                "<operation-id>",
                *product_args,
                *registry_args,
                "--output",
                "json",
            ],
            "validateArgv": [
                "qa",
                "config",
                "validate",
                "--profile",
                selected_settings.profile,
                "--profiles-dir",
                str(selected_settings.profiles_dir.expanduser().absolute()),
                *product_args,
                *registry_args,
                "--output",
                "json",
            ],
            "note": "Start with requirements and init for selected operations, then doctor and plan. "
            "Full config validate is for a complete profile and is not required for the first operation. "
            "init never overwrites a profile; repeat --operation to combine dependencies in a new profile.",
        },
        "authoring": {
            "schemaArgv": ["qa", "registry", "schema", "--output", "json"],
            "initArgv": ["qa", "product", "init", "<product-id>", "--directory", "<NEW_DIRECTORY>"],
            "importArgv": [
                "qa",
                "product",
                "import-openapi",
                "--source",
                "<OPENAPI_FILE>",
                "--service",
                "<service-ref>",
                "--directory",
                "<NEW_DRAFT_DIRECTORY>",
            ],
            "instruction": "Start from canonical contracts and source revisions. Generate drafts, review effects, "
            "then validate bindings and input on fake transports. The scaffold contains rules and offline tests.",
        },
        "admission": {
            "agent-read": "read operation available to an agent",
            "agent-mutate": "requires explicit task authorization and --allow-mutation",
            "diagnostic": "read-only DB/Kafka inspection; use only when diagnostics are needed",
            "expert-only": "do not invoke automatically; requires an operation-specific instruction",
            "prototype": "not ready for working tasks",
        },
        "rules": [
            "Prefer --output json; stdout then contains exactly one result envelope.",
            "Never add --allow-mutation without explicit authorization; mutations also require environment=qa.",
            "Treat status=success and exit_code=0 as command success; this alone does not prove the business outcome.",
            "On failure inspect error.code, error.message and recovery guidance before choosing a next action.",
        ],
    }
    if product_plugin is not None:
        payload["evidenceWorkflow"] = evidence_workflow(product_plugin, selected_settings)
        payload["rules"].extend(product_plugin.guide_rules)
        payload["scenarios"] = [
            {"id": guide.id, "purpose": guide.purpose}
            for guide in sorted(product_plugin.guides, key=lambda item: item.id)
        ]
        payload["scenarioDiscovery"] = {
            "argv": ["qa", "guide", "<scenario>", *product_args, "--output", "json"],
            "instruction": "Read relevant business context before acting; choose observations "
            "for the task and affected change.",
        }
    return payload


def evidence_workflow(plugin, settings: Settings) -> dict[str, Any]:
    scope = InvocationScope(
        plugin.product_id,
        (settings.registry_path or plugin.registry_path,),
        settings.profiles_dir,
        settings.profile,
    )
    return {
        "planArgv": ["qa", "plan", "<operation-id>", *scope.argv(), "--input-file", "<INPUT_JSON>", "--output", "json"],
        "doctorArgv": ["qa", "doctor", "<operation-id>", *scope.argv(), "--output", "json"],
        "checkpointArgv": [
            "qa",
            "checkpoint",
            "<observation-operation-id>",
            *scope.argv(),
            "--run-dir",
            "<RUN_DIR>",
            "--output",
            "json",
        ],
        "invokeAdditionalArgs": ["--run-dir", "<RUN_DIR>"],
        "observationAdditionalArgs": ["--after-cursor", "<CHECKPOINT_EVIDENCE_FILE>", "--run-dir", "<RUN_DIR>"],
        "resumeArgv": ["qa", "run", "show", "--run-dir", "<RUN_DIR>", "--output", "json"],
        "rules": [
            "Use one run directory per scenario with unchanged product/profile/registry.",
            "Save observation checkpoints and baseline state before an explicitly authorized mutation.",
            "For pending attempts or unknown mutation outcomes, read state using the saved IDs before any retry.",
            "plan and default doctor use no network; checkpoint and invoke do. doctor --network only executes reads.",
            "The agent selects observations and evaluates their results against the task requirements.",
            "Save task expectations and source references alongside the journal; run show returns command facts only.",
            "A cursor records an offset boundary, not causation; use independent correlation and isolated fixtures.",
        ],
    }
