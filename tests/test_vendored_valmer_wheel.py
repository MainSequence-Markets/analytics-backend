"""The vendored Valmer wheel, uv.lock and vendor/README.md describe the same build.

`valmer-connectors` installs from the wheel in `vendor/`. A rebuilt wheel can keep
its version number, so a stale lock hash or README entry would go unnoticed until
an isolated build fails. The wheel must also require the same mainsequence,
MetaTables and ms-markets releases as this project, so both resolve one line.
"""

from __future__ import annotations

import hashlib
import tomllib
import zipfile
from email.parser import Parser
from pathlib import Path

import pytest
from packaging.requirements import Requirement

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
SHARED_REQUIREMENTS = ("mainsequence", "mainsequence-metatable", "ms-markets")


def _pyproject() -> dict:
    return tomllib.loads((REPOSITORY_ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def _wheel_path() -> Path:
    source = _pyproject()["tool"]["uv"]["sources"]["valmer-connectors"]
    return REPOSITORY_ROOT / source["path"]


def _wheel_version_and_requirements() -> tuple[str, dict[str, Requirement]]:
    with zipfile.ZipFile(_wheel_path()) as wheel:
        [name] = [entry for entry in wheel.namelist() if entry.endswith(".dist-info/METADATA")]
        metadata = Parser().parsestr(wheel.read(name).decode("utf-8"))
    requirements = (Requirement(text) for text in metadata.get_all("Requires-Dist") or [])
    return metadata["Version"], {requirement.name: requirement for requirement in requirements}


def _project_requirements() -> dict[str, Requirement]:
    requirements = (Requirement(text) for text in _pyproject()["project"]["dependencies"])
    return {requirement.name: requirement for requirement in requirements}


def test_the_sources_entry_points_at_the_only_vendored_wheel() -> None:
    wheel = _wheel_path()

    assert wheel.is_file()
    assert sorted(path.name for path in (REPOSITORY_ROOT / "vendor").glob("*.whl")) == [wheel.name]


def test_uv_lock_and_the_vendor_readme_record_the_wheel_s_sha256() -> None:
    digest = hashlib.sha256(_wheel_path().read_bytes()).hexdigest()
    lock = tomllib.loads((REPOSITORY_ROOT / "uv.lock").read_text(encoding="utf-8"))
    [package] = [item for item in lock["package"] if item["name"] == "valmer-connectors"]

    assert package["source"] == {"path": _wheel_path().relative_to(REPOSITORY_ROOT).as_posix()}
    assert [wheel["hash"] for wheel in package["wheels"]] == [f"sha256:{digest}"]
    assert f"`{digest}`" in (REPOSITORY_ROOT / "vendor" / "README.md").read_text(encoding="utf-8")


@pytest.mark.xfail(
    strict=True,
    reason=(
        "The vendored Valmer 0.1.48 wheel requires ms-markets==2.2.10 and older mainsequence "
        "and MetaTables floors than this project's ms-markets 3.0.0 pins; vendor a Valmer "
        "build for ms-markets 3.0.0, then remove this marker."
    ),
)
def test_the_floor_follows_the_wheel_and_both_require_the_same_releases() -> None:
    version, wheel_requirements = _wheel_version_and_requirements()
    project = _project_requirements()

    assert _wheel_path().name == f"valmer_connectors-{version}-py3-none-any.whl"
    assert str(project["valmer-connectors"].specifier) == f">={version}"
    for name in SHARED_REQUIREMENTS:
        assert wheel_requirements[name].specifier == project[name].specifier, name
