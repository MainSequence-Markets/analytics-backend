"""The single deployment workflow declares only the Markets Analytics API.

The file path and the resource key are the release's identity: renaming either
deletes the release on the next push and creates one with a new UID and URL, so
these tests pin both. The declaration uses workflow API 3.0.0 (`kind: fastapi`
with a `source_path`), which keeps the release that the legacy 2.1.0
`resource_release` declaration owned under the same file and key, as long as
`source_path` names the same module that release serves.

The repository owns no MetaTables migration provider. The API reads ms-markets
tables and the Valmer curve and fixing tables the pricing bindings name, whose own
deployments migrate those schemas, and reads all other Valmer data through the
Valmer data API, so the workflow has no migration Job and no execution graph. If the repository adds managed
tables, add its own provider and a migration Job to this same file, make the
API deploy wait on it, and update these tests.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIRECTORY = REPOSITORY_ROOT / ".mainsequence" / "workflows"
WORKFLOW_PATH = WORKFLOW_DIRECTORY / "markets-analytics-api.yaml"
# The module that builds the served `app`; the existing release serves this path.
API_SOURCE_PATH = "api/app/main.py"
# Exact platform repository names, case included. Each has one branch per Environment.
# Workflow API 3.0.0 names a policy; `reader` is the smallest branch policy.
DECLARED_BRANCH_ACCESS = [
    {"repository": "MetaTables", "policy": "reader"},
    {"repository": "ms-markets-backend", "policy": "reader"},
    {"repository": "valmer-connectors", "policy": "reader"},
]
# Current workflow YAML is UID-free and carries none of these legacy identity fields.
LEGACY_IDENTITY_FIELDS = (
    "release_kind",
    "resource_uid",
    "related_image_uid",
    "code_repository_branch_uid",
    "resource_release_uid",
    "uid",
)
# Providers owned by the ms-markets and Valmer deployments, including the
# ms-markets compatibility alias. Only their own migration Jobs apply them.
FOREIGN_MIGRATION_PROVIDERS = (
    "msm_migrations:migration",
    "msm.migrations:migration",
    "valmer_connectors.migrations:migration",
)
UID_PATTERN = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))


def test_the_api_workflow_is_the_repository_s_only_workflow_file() -> None:
    assert sorted(path.name for path in WORKFLOW_DIRECTORY.iterdir()) == [
        "markets-analytics-api.yaml"
    ]


def test_the_workflow_deploys_only_the_fastapi_release() -> None:
    workflow = _workflow()

    # The only workflow API version the backend accepts.
    assert workflow["api_version"] == "3.0.0"
    assert workflow["name"] == "markets-analytics-api"
    [resource] = workflow["resources"]
    assert resource["key"] == "markets-analytics-api"
    assert resource["kind"] == "fastapi"
    assert resource["spec"]["source_path"] == API_SOURCE_PATH
    assert resource["spec"]["automatic_deployment"] is True
    assert resource["spec"]["cors_allowed_origins"] == ["https://*.site-dev.main-sequence.app"]


def test_the_source_path_is_the_module_that_builds_the_served_app() -> None:
    source = (REPOSITORY_ROOT / API_SOURCE_PATH).read_text(encoding="utf-8")

    assert re.search(r"^app = create_app\(\)$", source, re.MULTILINE)


def test_the_declaration_carries_no_uid_or_legacy_identity_field() -> None:
    [resource] = _workflow()["resources"]

    assert [name for name in LEGACY_IDENTITY_FIELDS if name in resource["spec"]] == []
    assert "uid" not in resource
    assert UID_PATTERN.findall(WORKFLOW_PATH.read_text(encoding="utf-8")) == []


def test_the_api_declares_reader_on_the_branches_whose_tables_it_reads() -> None:
    [resource] = _workflow()["resources"]

    # `reader` on ms-markets-backend also lets the workload User find the Markets API, which
    # serves its Markets registries and portfolio frames (ms-markets ADR 0047). Table access
    # itself is granted in MetaTables: the routes still on the runtime need Reader on the
    # namespaces. No other access is declared.
    assert resource["access"] == {"branches": DECLARED_BRANCH_ACCESS}
    # The pinned ms-markets needs the name to look the Markets API up in that repository.
    assert resource["spec"]["env_vars"] == [
        {"name": "MARKETS_API_REPOSITORY_NAME", "value": "ms-markets-backend"}
    ]


def test_the_api_neither_acts_for_its_requester_nor_serves_mcp() -> None:
    [resource] = _workflow()["resources"]

    assert "acts_for_requester" not in resource
    assert resource["spec"].get("mcp_enabled", False) is False


def test_the_release_declares_no_public_ingress() -> None:
    # Every route requires an authenticated caller. The app's request identity declares the
    # deployment's FASTAPI_PUBLIC_INGRESS, which is empty while this declaration has none.
    [resource] = _workflow()["resources"]

    assert "public_ingress" not in resource["spec"]


def test_the_workflow_has_no_migration_job_or_execution_graph() -> None:
    workflow = _workflow()

    assert "execution" not in workflow
    assert [resource for resource in workflow["resources"] if resource["kind"] == "job"] == []


def test_the_workflow_names_no_local_endpoint() -> None:
    text = WORKFLOW_PATH.read_text(encoding="utf-8")

    assert re.findall(r"localhost|127\.0\.0\.1|\[::1\]", text) == []


def test_no_repository_code_applies_the_ms_markets_or_valmer_providers() -> None:
    sources = {
        str(path.relative_to(REPOSITORY_ROOT)): path.read_text(encoding="utf-8")
        for directory in ("agent_release", "api", "dashboards", "scripts", "src")
        for path in (REPOSITORY_ROOT / directory).rglob("*.py")
    }

    assert sources
    assert [
        name
        for name, text in sorted(sources.items())
        if any(provider in text for provider in FOREIGN_MIGRATION_PROVIDERS)
    ] == []
