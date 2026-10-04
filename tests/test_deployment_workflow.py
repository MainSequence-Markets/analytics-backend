"""The single deployment workflow declares only the Markets Analytics API.

The file path and the resource key are the release's identity: renaming either
deletes the release on the next push and creates a new one with a new UID and
URL, so these tests pin both.

The repository owns no MetaTables migration provider. The API reads ms-markets
and Valmer tables, whose own deployments migrate those schemas, so the workflow
has no migration Job and no execution graph. If the repository adds managed
tables, add its own provider and a migration Job to this same file, make the
API deploy wait on it, and update these tests.
"""

from __future__ import annotations

from pathlib import Path

import yaml

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIRECTORY = REPOSITORY_ROOT / ".mainsequence" / "workflows"
WORKFLOW_PATH = WORKFLOW_DIRECTORY / "markets-analytics-api.yaml"
# Providers owned by the ms-markets and Valmer deployments, including the
# ms-markets compatibility alias. Only their own migration Jobs apply them.
FOREIGN_MIGRATION_PROVIDERS = (
    "msm_migrations:migration",
    "msm.migrations:migration",
    "valmer_connectors.migrations:migration",
)


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))


def test_the_api_workflow_is_the_repository_s_only_workflow_file() -> None:
    assert sorted(path.name for path in WORKFLOW_DIRECTORY.iterdir()) == [
        "markets-analytics-api.yaml"
    ]


def test_the_workflow_deploys_only_the_fastapi_release() -> None:
    workflow = _workflow()

    assert workflow["api_version"] == "2.1.0"
    assert workflow["name"] == "markets-analytics-api"
    [resource] = workflow["resources"]
    assert resource["key"] == "markets-analytics-api"
    assert resource["kind"] == "resource_release"
    assert resource["spec"]["release_kind"] == "fastapi"
    assert resource["spec"]["automatic_deployment"] is True


def test_the_release_declares_no_public_ingress() -> None:
    # Every route requires an authenticated caller. The app's request identity declares the
    # deployment's FASTAPI_PUBLIC_INGRESS, which is empty while this declaration has none.
    [resource] = _workflow()["resources"]

    assert "public_ingress" not in resource["spec"]


def test_the_workflow_has_no_migration_job_or_execution_graph() -> None:
    workflow = _workflow()

    assert "execution" not in workflow
    assert [resource for resource in workflow["resources"] if resource["kind"] == "job"] == []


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
