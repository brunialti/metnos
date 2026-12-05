"""The inert context material: described, never applied by this increment.

The framing is the one the runtime already owns, so the normative vector of
section 9.5 is pinned here.  What the provisioner adds is the closed catalogue
and the honest ``enforcement_state`` of every component.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

import executor_birth_context_v1 as catalog
from install import birth_authority_provisioner as provisioning
from install.birth_authority_provisioner import BirthProvisioningError

from . import support

pytestmark = pytest.mark.skipif(
    os.name == "nt", reason="the Windows profile is certified by its own job"
)

GOLDEN_COMPONENT_DIGESTS = {
    "standard": "sha256:3848d69a2e2d89bc24d1e87304c16ad27fb158862fd7b79565dc849d6f36a952",
    "linter": "sha256:f58f0037431e9965eaf697617687ca66443fd59829575b22cd821575d47151e8",
    "vocabulary": "sha256:6aa47c6c49534271cb419cda28cb0ec06eb9aee2b8a99afbfdaba1fe35a1b980",
    "authority_registry": "sha256:87886c06ed696b9d52f4c327b9bf06177df1050a08e2c95ff50c5dd0ee2e0e3e",
    "sandbox_registry": "sha256:55ed0376bddf12d793c9262c902d8cf324fbcc978de62b1d692ea25e53b40f7c",
    "property_catalog": "sha256:417a5714e9c61749baf3e7527b3fe26404b7ae57ca8d57ea26165018738f06b3",
    "runner": "sha256:d68adf14a533e57809f0759effb7f9ac4f23747b80e070c48afb91d9a3ea48ad",
    "review_policy": "sha256:eee40cfa270d09e3ff0eee90ddd02783a6972a7cb820af90d5f322fd9abe5ca2",
    "template_allowlist": "sha256:7fccbc7ae834cdb499b2457314bc96ded3e21535fedbd07273fe1d2de4a57e87",
    "primitive_allowlist": "sha256:b2db20dfbdf40669c399f093974f6ad729bc2070683134eb8de187e73e57b324",
    "dependency_allowlist": "sha256:0cf3749d74b739baa81bac198b9917cea915e4ad47e6c016df64a9527df7444a",
}
GOLDEN_CONTEXT_ID = (
    "sha256:4bf49733b5fe2295b90df04cc906bc7ffece72a79cd956f5a3dd3aa0f5c04710"
)
GOLDEN_CONTEXT_EPOCH = (
    "sha256:9eac9b907a5d5a1f799c6eb09751eadcd5bc6a5de0959013001d56f4dc29d86c"
)

REGISTRY = {"author": {"key_ids": ["one"]}}


def test_published_v1_membership_remains_readable_by_the_successor(tmp_path, monkeypatch):
    # Published membership, not implementation bytes: those must still evolve.
    # Changing these tuples breaks predecessor reconstruction. A new catalogue
    # requires version-aware historical selection before it can be published.
    published = {
        ("standard", "1"): (
            "executor_standard.py", "presentation_contract.py",
            "code_file_paths.py", "naming_grammar.py",
        ),
        ("linter", "1"): ("manifest_lint.py", "manifest_rules.py"),
        ("vocabulary", "1"): ("policy.py", "capabilities.py", "vocab.py"),
        ("authority_registry", "1"): (),
        ("sandbox_registry", "1"): ("executor_birth_sandbox_registry_v1.py",),
        ("property_catalog", "1"): (
            "executor_birth_properties.py", "executor_birth_property_runner.py",
        ),
        ("runner", "1"): (
            "executor_birth_runner.py", "executor_birth_runner_windows_v1.py",
            "bounded_subprocess.py",
        ),
        ("review_policy", "1"): (
            "executor_birth_semantic_review.py",
            "executor_birth_semantic_authority.py", "llm_workloads.py",
        ),
        ("template_allowlist", "1"): ("executor_birth_template_table_v1.py",),
        ("primitive_allowlist", "1"): (
            "executor_birth_properties.py", "executor_birth_primitive_table_v1.py",
        ),
        ("dependency_allowlist", "1"): ("code_file_paths.py",),
    }
    previous_catalog = tuple(
        (name, version, files, "productive")
        for (name, version), files in published.items()
    )
    stage = support.stage_runtime_sources(tmp_path, monkeypatch)
    # A signed distribution carries its own declaration. Reading it must not
    # import the old module, whose executable body is deliberately unusable.
    (stage / "executor_birth_context_v1.py").write_text(
        f"CONTEXT_CATALOG_V1: tuple = {previous_catalog!r}\n"
        "raise RuntimeError('historical code must not run')\n"
    )
    (stage / "executor_birth_context_v1.py").chmod(0o644)
    # Version 1 predates the support-binding check of the current factory:
    # its material came from the common framing alone.
    sources = provisioning._resolve_context_sources_v1()
    try:
        published_material = catalog._prepare_context_material_v1(
            sources, REGISTRY, previous_catalog,
        )
    finally:
        sources.close()
    current = provisioning._prepare_installed_admission_context_v1(REGISTRY)
    assert current.prepared_admission_context_id != published_material.prepared_admission_context_id
    sources = provisioning._resolve_context_sources_v1()
    try:
        rebuilt = catalog.rebuild_previous_context_material_v1(sources, REGISTRY)
    finally:
        sources.close()
    assert rebuilt == published_material


@pytest.mark.parametrize("mutation", (
    "missing", "duplicate", "assignment", "expression", "order", "path",
    "duplicate_file", "authority_file", "version", "state", "source_refusal",
))
def test_previous_catalogue_refuses_invalid_or_unauthenticated_declaration(mutation):
    from executor_birth_secure_fs import BirthSecureFSError

    declaration = catalog.CONTEXT_CATALOG_V1
    if mutation == "order":
        declaration = tuple(reversed(declaration))
    elif mutation in {"path", "duplicate_file", "authority_file", "version", "state"}:
        items = list(declaration)
        index = 3 if mutation == "authority_file" else 0
        name, version, files, state = items[index]
        if mutation == "path":
            files = ("../outside.py",)
        elif mutation == "duplicate_file":
            files = (files[0], files[0])
        elif mutation == "authority_file":
            files = ("keys.py",)
        elif mutation == "version":
            version = ""
        else:
            state = "unknown"
        items[index] = (name, version, files, state)
        declaration = tuple(items)
    text = f"CONTEXT_CATALOG_V1: tuple = {declaration!r}\n"
    if mutation == "missing":
        text = "pass\n"
    elif mutation == "duplicate":
        text += "CONTEXT_CATALOG_V1 = ()\n"
    elif mutation == "assignment":
        text = text.replace(": tuple", "")
    elif mutation == "expression":
        text = "CONTEXT_CATALOG_V1: tuple = tuple()\n"

    class Sources:
        def read_file(self, parts, **_kwargs):
            assert parts == ("executor_birth_context_v1.py",)
            if mutation == "source_refusal":
                raise BirthSecureFSError("birth_distribution_source_changed")
            return text.encode()

    expected = ("birth_distribution_source_changed" if mutation == "source_refusal"
                else "birth_context_catalog_invalid")
    with pytest.raises(catalog.ContextMaterialError, match=expected):
        catalog.rebuild_previous_context_material_v1(Sources(), REGISTRY)


def _prepare(tmp_path: Path, monkeypatch, registry=None):
    support.stage_runtime_sources(tmp_path, monkeypatch)
    return provisioning._prepare_installed_admission_context_v1(
        REGISTRY if registry is None else registry
    )


def test_the_normative_vector_of_the_framing_still_holds():
    """Section 9.5: the framing is the runtime's own and must not drift."""
    import executor_birth_context as context

    material = context.AdmissionContextMaterial(**{
        name: context.ComponentMaterial(
            version="1", files=(),
            configuration={"enforcement_state": "prepared_only", "fixture": "v1"},
        )
        for name in context._COMPONENT_NAMES
    })
    built = context.build_admission_context(material)
    assert {
        name: getattr(built.context, name).digest
        for name in context._COMPONENT_NAMES
    } == GOLDEN_COMPONENT_DIGESTS
    assert built.pin.admission_context_id == GOLDEN_CONTEXT_ID
    assert built.pin.context_epoch == GOLDEN_CONTEXT_EPOCH


def test_the_catalogue_covers_the_eleven_closed_names():
    import executor_birth_context as context

    names = tuple(item[0] for item in catalog.CONTEXT_CATALOG_V1)
    assert names == context._COMPONENT_NAMES
    assert len(set(names)) == len(names)
    states = {item[3] for item in catalog.CONTEXT_CATALOG_V1}
    assert states <= {"productive", "prepared_only"}
    # Group 3 made the last seven policies real, so today every component is
    # productive.  A `prepared_only` reappearing here is a statement that some
    # policy stopped being applied, and it must be argued, not slipped in.
    assert states == {"productive"}


def test_every_catalogued_file_exists_in_the_distribution():
    import importlib

    runtime_config = importlib.import_module("config")
    for _, _, files, _ in catalog.CONTEXT_CATALOG_V1:
        for name in files:
            root = Path(runtime_config.PATH_RUNTIME)
            if name == "install/data/i18n_seed.sqlite":
                root = root.parent
            assert (root / name).is_file(), name


def test_the_material_document_has_the_closed_schema(tmp_path: Path, monkeypatch):
    prepared = _prepare(tmp_path, monkeypatch)
    document = json.loads(prepared.document)
    assert set(document) == {
        "schema_version", "state", "components",
        "prepared_admission_context_id", "prepared_context_epoch",
    }
    assert document["schema_version"] == 1
    assert document["state"] == "prepared_not_active"
    assert set(document["components"]) == set(GOLDEN_COMPONENT_DIGESTS)
    for name, component in document["components"].items():
        assert set(component) == {
            "version", "files", "configuration", "component_digest",
        }
        assert component["component_digest"].startswith("sha256:")
        assert component["configuration"]["enforcement_state"] in {
            "productive", "prepared_only",
        }
        for record in component["files"]:
            assert set(record) == {"label", "size", "sha256"}
            assert not Path(record["label"]).is_absolute() and record["size"] > 0
    assert document["prepared_admission_context_id"] == (
        prepared.prepared_admission_context_id
    )
    assert document["prepared_context_epoch"] == prepared.prepared_context_epoch
    assert prepared.document == support.canonical_json(document)


def test_the_document_carries_no_path_and_no_code(tmp_path: Path, monkeypatch):
    prepared = _prepare(tmp_path, monkeypatch)
    text = prepared.document.decode("utf-8")
    assert "/tmp" not in text and str(tmp_path) not in text
    assert "import " not in text and "def " not in text


def test_the_material_is_stable_and_follows_its_sources(
    tmp_path: Path, monkeypatch,
):
    first = _prepare(tmp_path / "a", monkeypatch)
    again = _prepare(tmp_path / "b", monkeypatch)
    assert again.document == first.document
    assert again.source_inventory_sha256 == first.source_inventory_sha256

    stage = support.stage_runtime_sources(tmp_path / "c", monkeypatch)
    (stage / "vocab.py").write_bytes(
        (stage / "vocab.py").read_bytes() + b"\n# changed\n"
    )
    os.chmod(stage / "vocab.py", 0o644)
    changed = provisioning._prepare_installed_admission_context_v1(REGISTRY)
    assert changed.prepared_admission_context_id != (
        first.prepared_admission_context_id
    )
    assert changed.prepared_context_epoch != first.prepared_context_epoch
    assert changed.source_inventory_sha256 != first.source_inventory_sha256


def test_the_material_follows_the_prepared_authorities(
    tmp_path: Path, monkeypatch,
):
    first = _prepare(tmp_path / "a", monkeypatch)
    other = _prepare(
        tmp_path / "b", monkeypatch, registry={"author": {"key_ids": ["two"]}},
    )
    assert other.prepared_admission_context_id != (
        first.prepared_admission_context_id
    )
    document = json.loads(other.document)
    registry = document["components"]["authority_registry"]["configuration"]
    assert registry["registry"] == {"author": {"key_ids": ["two"]}}


def test_a_catalogue_entry_that_moves_changes_the_identity(
    tmp_path: Path, monkeypatch,
):
    """Section 9.2: adding or removing an entry must change the digests."""
    first = _prepare(tmp_path, monkeypatch)
    original = catalog.CONTEXT_CATALOG_V1
    shortened = tuple(
        (name, version, files[:-1] if name == "standard" else files, state)
        for name, version, files, state in original
    )
    monkeypatch.setattr(catalog, "CONTEXT_CATALOG_V1", shortened)
    fewer = provisioning._prepare_installed_admission_context_v1(REGISTRY)
    assert fewer.prepared_admission_context_id != (
        first.prepared_admission_context_id
    )

    # The enforcement state is part of the identity in both directions.  Every
    # component is productive today, so the move that proves it is a demotion.
    demoted = tuple(
        (name, version, files, "prepared_only" if name == "linter" else state)
        for name, version, files, state in original
    )
    monkeypatch.setattr(catalog, "CONTEXT_CATALOG_V1", demoted)
    changed = provisioning._prepare_installed_admission_context_v1(REGISTRY)
    assert changed.prepared_admission_context_id != (
        first.prepared_admission_context_id
    )
    assert changed.prepared_context_epoch != first.prepared_context_epoch


def test_the_factory_takes_no_catalogue_from_the_caller():
    import inspect

    signature = inspect.signature(
        provisioning._prepare_installed_admission_context_v1
    )
    assert list(signature.parameters) == ["authority_registry"]


def test_an_absent_distribution_is_an_incomplete_catalogue(
    tmp_path: Path, monkeypatch,
):
    import importlib

    runtime_config = importlib.import_module("config")
    monkeypatch.setattr(runtime_config, "PATH_RUNTIME", tmp_path / "absent")
    with pytest.raises(BirthProvisioningError) as error:
        provisioning._prepare_installed_admission_context_v1(REGISTRY)
    assert error.value.code == "birth_context_catalog_incomplete"


def test_a_writable_distribution_is_refused(tmp_path: Path, monkeypatch):
    stage = support.stage_runtime_sources(tmp_path, monkeypatch)
    os.chmod(stage, 0o777)
    with pytest.raises(BirthProvisioningError) as error:
        provisioning._prepare_installed_admission_context_v1(REGISTRY)
    assert error.value.code == "birth_provisioning_acl_unsafe"


@pytest.mark.parametrize("label", ["monitor_capture.py", "executor_support.py",
                                 "record_dates.py", "field_synonyms.py",
                                 "tabular/api.py", "install/data/i18n_seed.sqlite"])
def test_property_evidence_changes_with_each_packaged_dependency(tmp_path, monkeypatch, label):
    from executor_support import FUNCTIONAL_SUPPORT_FILES
    version, files = next((item[1], item[2]) for item in catalog.CONTEXT_CATALOG_V1
                          if item[0] == "property_catalog")
    assert version == "8"
    assert set(FUNCTIONAL_SUPPORT_FILES) <= set(files)
    first = _prepare(tmp_path, monkeypatch)
    stage = support.stage_runtime_sources(tmp_path, monkeypatch)
    target = (stage.parent if label.startswith("install/") else stage) / label
    target.write_bytes(target.read_bytes() + b"\nsynthetic dependency mutation\n")
    os.chmod(target, 0o644)
    changed = provisioning._prepare_installed_admission_context_v1(REGISTRY)
    assert first.prepared_admission_context_id != changed.prepared_admission_context_id
    before = json.loads(first.document)["components"]
    after = json.loads(changed.document)["components"]
    assert before["property_catalog"] != after["property_catalog"]
    assert before["runner"] == after["runner"]


def test_an_unbound_functional_support_file_is_refused(tmp_path, monkeypatch):
    from executor_support import FUNCTIONAL_SUPPORT_FILES

    missing = FUNCTIONAL_SUPPORT_FILES[-1]
    unbound = tuple(
        (name, version,
         tuple(f for f in files if f != missing) if name == "property_catalog" else files,
         state)
        for name, version, files, state in catalog.CONTEXT_CATALOG_V1
    )
    support.stage_runtime_sources(tmp_path, monkeypatch)
    monkeypatch.setattr(catalog, "CONTEXT_CATALOG_V1", unbound)
    with pytest.raises(BirthProvisioningError) as error:
        provisioning._prepare_installed_admission_context_v1(REGISTRY)
    assert error.value.code == "birth_context_catalog_incomplete"
