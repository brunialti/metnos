"""Check the same manifest standard that executor admission enforces."""
from pathlib import Path
import tomllib

from executor_standard import validate_for_lifecycle
from i18n_materializer import LanguageStateError, decode_language_state
from manifest_code_digest import prepare_manifest_digest_v1


ROOT = Path(__file__).resolve().parents[2]


def test_all_executor_manifests_pass_admission_standard():
    manifests = sorted((ROOT / "executors").glob("*/manifest.toml"))
    assert manifests, "No executor manifests found"
    findings = []
    for path in manifests:
        source = path.read_bytes()
        declared = tomllib.loads(source.decode("utf-8"))
        payloads = {
            name: (path.parent / name).read_bytes()
            for name in declared["code"]["files"]
        }
        # Birth derives this field from the owned code before checking the standard.
        prepared = prepare_manifest_digest_v1(source, payloads)
        manifest = tomllib.loads(prepared.decode("utf-8"))
        findings.extend(
            f"{path.relative_to(ROOT)}: {finding.code}: {finding.message}"
            for finding in validate_for_lifecycle(manifest, require_declaration=True)
        )
        try:
            decode_language_state(
                (path.parent / "manifest.lang_state.json").read_bytes(),
                manifest=manifest,
            )
        except LanguageStateError as error:
            findings.append(f"{path.relative_to(ROOT)}: {error}")
    assert not findings, "\n".join(findings)
