#!/usr/bin/env python3
"""
loader.py — scopre, verifica e carica gli executor (Metnos v1.1 POC).

Scansiona una directory di executor (default: <install_root>/executors), per ognuno:
    1. legge il manifest.toml
    2. verifica firma + digest tramite sign.verify_executor()
    3. inserisce nel catalogo (dataclass Executor)
    4. ignora con warning quelli che falliscono verifica

Espone:
    load_catalog(executors_dir) -> Catalog
    Catalog: dict {name: Executor}, con metodi find_by_capability, all_with_affinity
"""
import os
import sys
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from sign import list_trusted_publics, verify_executor
from manifest_inventory import (
    ContractId,
    ManifestLayout,
    ManifestOrigin,
    ManifestStatus,
    inventory_manifests,
    manifest_name_collisions,
    resolve_manifest_layout,
)
from executor_metadata import (
    execution_policy as _execution_policy,
    intelligence_kind as _intelligence_kind,
    membership_kind as _membership_kind,
    output_schema as _declared_output_schema,
    retained_path_field as _retained_path_field,
    source_kind as _source_kind,
    standard_state as _standard_state,
    transport_kind as _transport_kind,
)
from presentation_contract import normalize_presentation as _normalize_presentation
from executor_prerequisites import (
    ExecutorPrerequisite, normalize_lre_plan, normalize_prerequisites,
)

from logging_setup import get_logger
log = get_logger(__name__)


# ADR 0148: rename-resilient — auto-derived da config.PATH_ROOT che
# usa Path(__file__).resolve().parents[1].
import config as _C  # noqa: E402  (sys.path insert above)
DEFAULT_EXECUTORS_DIR = _C.PATH_EXECUTORS
SYNTHESIZED_EXECUTORS_DIR = _C.PATH_USER_DATA / "executors"
BUILTIN_EXECUTOR_CONTRACTS_DIR = (
    Path(__file__).resolve().parent / "builtin_executor_contracts"
)

# Valori ammessi per il manifest [platforms] (W3.2, executor remoti §16.3
# design doc). Vocabolario chiuso, come §2.2 — nessuna estensione implicita.
ALLOWED_PLATFORMS = {"linux", "windows", "macos"}


def _code_dependencies(raw: object, *, owner: str) -> tuple[str, ...]:
    """Validate signed names of executors whose code may be loaded.

    This is deliberately separate from planning companions: a routing
    relationship does not grant access to another executor's code.
    """
    if raw is None:
        return ()
    if (not isinstance(raw, list) or any(
            not isinstance(value, str) or not value or not value.isascii()
            or len(value) > 128 or not value[0].isalnum()
            or any(not (character.isalnum() or character == "_")
                   for character in value)
            for value in raw)):
        raise ValueError("code_dependencies_invalid")
    dependencies = tuple(raw)
    if len(set(dependencies)) != len(dependencies):
        raise ValueError("code_dependencies_duplicate")
    if owner in dependencies:
        raise ValueError("code_dependency_self_reference")
    return dependencies


@dataclass(frozen=True)
class ManagedDependency:
    """One signed package dependency declared by a consumer manifest.

    ``process`` dependencies use the existing user-selected lifetime flow.
    ``provider`` dependencies expose a read-only typed interface and are
    acquired lazily when both selector arguments request a bounded data slice.
    """

    key: str
    package_id: str
    mode: str = "process"
    interface: str = ""
    domains_arg: str = ""
    sensor_types_arg: str = ""
    assembly: str = ""
    entry_type: str = ""


def _managed_dependencies(raw: object) -> tuple[ManagedDependency, ...]:
    """Validate the closed manifest shape used by managed package start."""

    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("managed_dependencies_must_be_array")
    dependencies: list[ManagedDependency] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("managed_dependency_invalid_shape")
        keys = set(item)
        process_shape = {"key", "package_id"}
        provider_shape = {
            "key", "package_id", "mode", "interface", "domains_arg",
            "sensor_types_arg", "assembly", "entry_type",
        }
        if keys not in (process_shape, provider_shape):
            raise ValueError("managed_dependency_invalid_shape")
        key = item.get("key")
        package_id = item.get("package_id")
        if (not isinstance(key, str) or not key.isascii()
                or not key or len(key) > 64
                or not all(char.isalnum() or char == "_" for char in key)):
            raise ValueError("managed_dependency_invalid_key")
        if (not isinstance(package_id, str) or not package_id.isascii()
                or not package_id or len(package_id) > 128
                or not package_id[0].isalnum()
                or not all(char.isalnum() or char in "._+:@-"
                           for char in package_id)):
            raise ValueError("managed_dependency_invalid_package_id")
        if key in seen:
            raise ValueError("managed_dependency_duplicate_key")
        mode = item.get("mode", "process")
        interface = item.get("interface", "")
        domains_arg = item.get("domains_arg", "")
        sensor_types_arg = item.get("sensor_types_arg", "")
        assembly = item.get("assembly", "")
        entry_type = item.get("entry_type", "")
        if keys == provider_shape:
            if mode != "provider":
                raise ValueError("managed_dependency_invalid_mode")
            for value, code in (
                (interface, "managed_dependency_invalid_interface"),
                (domains_arg, "managed_dependency_invalid_domains_arg"),
                (sensor_types_arg,
                 "managed_dependency_invalid_sensor_types_arg"),
            ):
                if (not isinstance(value, str) or not value.isascii()
                        or not value or len(value) > 64
                        or not value[0].isalpha()
                        or not all(char.isalnum() or char == "_"
                                   for char in value)):
                    raise ValueError(code)
            if (not isinstance(assembly, str) or not assembly.isascii()
                    or not assembly.lower().endswith(".dll")
                    or len(assembly) > 128
                    or not assembly[0].isalnum()
                    or not all(char.isalnum() or char in "._-"
                               for char in assembly)):
                raise ValueError("managed_dependency_invalid_assembly")
            if (not isinstance(entry_type, str) or not entry_type.isascii()
                    or len(entry_type) > 192
                    or any(not part or not part[0].isalpha()
                           or not all(char.isalnum() or char == "_"
                                      for char in part)
                           for part in entry_type.split("."))):
                raise ValueError("managed_dependency_invalid_entry_type")
        seen.add(key)
        dependencies.append(ManagedDependency(
            key=key,
            package_id=package_id,
            mode=mode,
            interface=interface,
            domains_arg=domains_arg,
            sensor_types_arg=sensor_types_arg,
            assembly=assembly,
            entry_type=entry_type,
        ))
    return tuple(dependencies)


def _thaw_manifest(value):
    """Copy an immutable VerifiedManifest tree into loader-owned containers."""
    if isinstance(value, Mapping):
        return {str(key): _thaw_manifest(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_thaw_manifest(item) for item in value]
    return value


def _published_manifest_path(ref, generation_id: str) -> Path:
    """Return the already-verified generation manifest location."""
    from contract_store import STORE_RELATIVE, generation_directory_name

    return (
        _C.PATH_USER_STATE
        / STORE_RELATIVE
        / ref.contract_id.storage_key
        / "generations"
        / generation_directory_name(generation_id)
        / "manifest.toml"
    )


def _resolve_lang_text(value, *, where: str, current_lang: str) -> str:
    """Risolve un campo testuale multilingua del manifest (ADR 0092 Phase 4).

    Schema atteso (NUOVO): table TOML `{lang_code: "...", lang_code: "..."}`.
    Schema rifiutato (LEGACY): stringa flat `description = "..."`.

    Pattern latest-wins simmetrico (the design guide §7.3): nessuna lingua canonica.
    Selezione:
      1. Se `value` e' dict → restituisce `value[current_lang]` se presente.
      2. Ripiego §K: EN esplicito se presente; altrimenti prima lingua
         disponibile in ordine alfabetico (deterministic).
      3. Se `value` e' stringa flat → ValueError (legacy schema vietato,
         the design guide §7.1: niente backward-compat).
      4. Se `value` e' dict vuoto → stringa vuota (placeholder valido in
         caso di manifest in fase di costruzione).

    Args:
        value: il campo del manifest (gia' parsed da tomllib).
        where: contesto per il messaggio di errore (es. "find_files.description").
        current_lang: codice lingua corrente (es. "it", "en").

    Returns:
        La stringa risolta nella lingua opportuna, o stringa vuota.
    """
    if isinstance(value, dict):
        if not value:
            return ""
        if current_lang in value and isinstance(value[current_lang], str):
            return value[current_lang]
        # Ripiego nel frattempo (§K, 15/6/2026): EN esplicito prima di tutto —
        # finché la descrizione non è tradotta nella lingua target, il planner
        # legge l'INGLESE (allineato a prompt_loader._FALLBACK_LANG / i18n.
        # FALLBACK_CHAIN), non una lingua qualsiasi in ordine alfabetico.
        en = value.get("en")
        if isinstance(en, str):
            return en
        # Ultima risorsa: prima lingua disponibile in ordine alfabetico.
        for lang in sorted(value.keys()):
            v = value[lang]
            if isinstance(v, str):
                return v
        return ""
    if isinstance(value, str):
        # Schema legacy flat = errore. the design guide §7.1: niente backward-compat.
        raise ValueError(
            f"{where}: schema legacy flat (description = \"...\") rifiutato; "
            f"usa il nuovo schema [description] con sub-keys lingua "
            f"(es. it = \"...\", en = \"...\"). ADR 0092 Phase 4."
        )
    return ""


# ── Verb-unique builtin registry (ADR 0069) ──────────────────────────
#
# Privileged primitives whose verbs are OUTSIDE the closed vocabulary and
# whose execution is restricted to a whitelist of caller modules. They are
# registered explicitly by `register_verb_unique_builtin(module)` and never
# appear in the regular Catalog visible to the PLANNER.

VERB_UNIQUE_REGISTRY: dict[str, dict] = {}


def _normalize_capabilities(raw) -> list[dict]:
    """Normalizza `capabilities` da manifest TOML a list[dict].

    Forma canonica: `[[capabilities]] name="..." hint=[...]` → list[dict].
    Forma erronea ma tollerata: `[capabilities] foo={description=...}` →
    in TOML diventa dict, qui convertito a list[{name, hint}].
    """
    if raw is None:
        return []
    if isinstance(raw, dict):
        # Forma dict-malformed: chiavi = nomi capability, valori = metadata.
        out = []
        for k, v in raw.items():
            entry: dict = {"name": k}
            if isinstance(v, dict):
                if "description" in v:
                    entry["hint"] = [v["description"]]
                else:
                    entry.update(v)
            out.append(entry)
        return out
    out = []
    for c in raw:
        if isinstance(c, dict):
            out.append(c)
        elif isinstance(c, str):
            out.append({"name": c})
    return out


class BuiltinContractError(ValueError):
    """A typed refusal of one builtin, caught by the catalog's local boundary."""

    def __init__(self, code: str, name: str):
        self.code = code
        super().__init__(f"{code}: {name}")


def _load_builtin_contract(
    name: str,
    module_path: Path,
) -> tuple[dict, Path, str, str | None]:
    """Load and verify the signed contract for one in-process builtin.

    The implementation stays in its runtime module, while the planner-facing
    identity/schema/authority is admitted exactly like a subprocess manifest.
    Missing, stale, unsigned, or mismatched contracts fail closed.
    """
    directory = BUILTIN_EXECUTOR_CONTRACTS_DIR / name
    path = directory / "manifest.toml"
    if resolve_manifest_layout() is ManifestLayout.STORE_ONLY:
        try:
            contract_id = ContractId(
                ManifestOrigin.BUILTIN, f"{name}/manifest.toml",
            )
            ref = inventory_manifests().by_id()[contract_id]
            if ref.origin is not ManifestOrigin.BUILTIN:
                raise ValueError("builtin contract has a non-builtin binding")
            from contract_store import current_manifest
            snapshot = current_manifest(
                ref,
                trusted_publics=list_trusted_publics(),
            )
        except Exception as exc:
            raise ValueError(
                f"builtin contract publication invalid for {name!r}: {exc}",
            ) from exc
        manifest = _thaw_manifest(snapshot.parsed)
        signed_by = snapshot.signed_by
        generation_id = snapshot.generation_id
        path = _published_manifest_path(ref, str(generation_id))
    else:
        if not path.is_file():
            raise ValueError(f"builtin contract missing for {name!r}: {path}")
        ok, signature = verify_executor(directory)
        if not ok:
            raise ValueError(
                f"builtin contract signature invalid for {name!r}: "
                f"{signature.get('reason', 'unknown')}"
            )
        with path.open("rb") as handle:
            manifest = tomllib.load(handle)
        signed_by = str(signature.get("signed_by") or "")
        generation_id = None
    if manifest.get("name") != name:
        raise ValueError(
            f"builtin contract identity mismatch: expected {name!r}, "
            f"got {manifest.get('name')!r}"
        )
    from executor_standard import validate_for_lifecycle
    findings = validate_for_lifecycle(manifest, require_declaration=True)
    if findings:
        detail = "; ".join(f"{item.code}:{item.message}" for item in findings)
        raise ValueError(f"builtin contract nonconformant for {name!r}: {detail}")
    code_files = (manifest.get("code") or {}).get("files", [])
    if code_files != ["implementation.py.src"]:
        raise ValueError(
            f"builtin contract code envelope invalid for {name!r}"
        )
    implementation_path = directory / "implementation.py.src"
    try:
        implementation_status = implementation_path.lstat()
        module_status = module_path.lstat()
        def identity(status):
            return (
                status.st_dev, status.st_ino, status.st_mode, status.st_nlink,
                status.st_size, status.st_mtime_ns, status.st_ctime_ns,
            )
        if (
            implementation_path.is_symlink()
            or module_path.is_symlink()
            or not implementation_path.is_file()
            or not module_path.is_file()
            or implementation_status.st_nlink != 1
            or module_status.st_nlink != 1
        ):
            raise OSError("non-regular or linked implementation")
        implementation_bytes = implementation_path.read_bytes()
        module_bytes = module_path.read_bytes()
        if (
            identity(implementation_path.lstat()) != identity(implementation_status)
            or identity(module_path.lstat()) != identity(module_status)
        ):
            raise OSError("implementation changed during verification")
    except OSError as exc:
        raise ValueError(
            f"builtin contract implementation unavailable for {name!r}: {exc}"
        ) from exc
    if implementation_bytes != module_bytes:
        raise ValueError(
            f"builtin contract code mismatch for {name!r}: runtime module "
            "differs from the admitted implementation"
        )
    from manifest_code_digest import code_digest_of_payloads
    if code_digest_of_payloads(code_files, {"implementation.py.src": module_bytes}) != (
        manifest.get("code") or {}
    ).get("digest"):
        raise BuiltinContractError("builtin_contract_code_unadmitted", name)
    return manifest, path, signed_by, generation_id


def _localized_builtin_contract(name: str, module_path: Path,
                                *, current_lang: str | None = None) -> tuple:
    manifest, path, signed_by, generation_id = _load_builtin_contract(
        name, module_path,
    )
    if not current_lang:
        try:
            import i18n as _i18n
            current_lang = _i18n.current_lang()
        except Exception:
            try:
                from config import DEFAULT_LANG as current_lang
            except Exception:
                current_lang = "it"
    description = _resolve_lang_text(
        manifest.get("description", {}), where=f"{name}.description",
        current_lang=current_lang,
    )
    from from_step_projection import normalize_from_step_contract
    args_schema = normalize_from_step_contract(manifest.get("args") or {})
    localized_props = {}
    for arg_name, original in (args_schema.get("properties") or {}).items():
        spec = dict(original)
        if "description" in spec:
            spec["description"] = _resolve_lang_text(
                spec["description"],
                where=f"{name}.args.properties.{arg_name}.description",
                current_lang=current_lang,
            )
        localized_props[arg_name] = spec
    args_schema["properties"] = localized_props
    return manifest, path, signed_by, generation_id, description, args_schema


def builtin_contract_executor(name: str, module_path: Path,
                              *, current_lang: str | None = None) -> "Executor":
    """Build a catalog Executor from a verified builtin contract."""
    manifest, path, signed_by, generation_id, description, args_schema = (
        _localized_builtin_contract(name, module_path, current_lang=current_lang)
    )
    record_field_possible = None
    if ((args_schema.get("record_schema") or {}).get("added_field_arg")
            and module_path.stem in _INPROC_TOOL_MODULE_PATHS):
        module = _inproc_tool_module(module_path.stem)
        if module_path == Path(module.__file__):
            record_field_possible = next(
                (spec.get("record_field_possible")
                 for spec in getattr(module, "BUILTIN_INPROC_SPECS", ())
                 if spec.get("name") == name), None)
    return Executor(
        name=name,
        version=str(manifest.get("version") or "1.0.0"),
        description=description,
        affinity=list(manifest.get("affinity") or []),
        args_schema=args_schema,
        capabilities=_normalize_capabilities(manifest.get("capabilities")),
        tests=list(manifest.get("tests") or []),
        code_path=module_path,
        manifest_path=path,
        signed_by=signed_by,
        revertible=bool(manifest.get("revertible", False)),
        lifecycle=str(manifest.get("lifecycle") or "active"),
        superseded_by=None,
        reverse_pattern=manifest.get("reverse_pattern"),
        deprecated_at=None,
        deprecation_ttl_hours=24,
        placement=dict(manifest.get("placement") or {}),
        filesystem=dict(manifest.get("filesystem") or {}),
        filesystem_search=dict(manifest.get("filesystem_search") or {}),
        filesystem_server=dict(manifest.get("filesystem_server") or {}),
        undo=dict(manifest.get("undo") or {}),
        platforms=list(manifest.get("platforms") or ["linux"]),
        digest=str((manifest.get("code") or {}).get("digest") or ""),
        code_files=tuple((manifest.get("code") or {}).get("files") or ()),
        code_dependencies=_code_dependencies(
            (manifest.get("code") or {}).get("dependencies"), owner=name,
        ),
        generation_id=generation_id,
        authoring_manifest_path=(
            BUILTIN_EXECUTOR_CONTRACTS_DIR / name / "manifest.toml"
            if generation_id is not None else None
        ),
        executor_standard=str(manifest.get("executor_standard") or ""),
        standard_state=_standard_state(
            manifest.get("executor_standard"), manifest.get("lifecycle", "active")),
        membership="builtin",
        source="builtin",
        intelligence=_intelligence_kind(manifest),
        transport="in-process",
        output_schema=_declared_output_schema(manifest),
        retained_path_field=_retained_path_field(manifest),
        record_field_possible=record_field_possible,
        execution_policy=_execution_policy(manifest),
        execution_policy_declared=isinstance(manifest.get("execution"), dict),
        presentation=_normalize_presentation(manifest),
        prerequisites=normalize_prerequisites(manifest.get("prerequisites"), owner=name),
        lre_plan=normalize_lre_plan(manifest.get("lre_plan")),
    )


class VerbUniqueViolation(Exception):
    """Raised when a verb-unique builtin breaks one of the five ADR-0069 invariants."""


def register_verb_unique_builtin(module) -> None:
    """Register a verb-unique builtin module.

    The module MUST expose four module-level constants:

        NOT_IN_VOCAB          (must be True)
        EXPOSE_TO_PLANNER     (bool — see note below)
        AUTHORISED_CALLERS    (non-empty tuple of caller IDs)
        VERB                  (the unique verb, str, NOT in vocab.py::ACTIONS)

    Modificato 4/5/2026 (ADR 0088): l'invariante "EXPOSE_TO_PLANNER must be
    False" della ADR 0069 e' allentata. Singoli verb-unique builtin possono
    optare per la visibilita' al PLANNER esponendo `EXPOSE_TO_PLANNER=True`
    + `MANIFEST_VIRTUAL` (caso `admin`). Il vincolo `NOT_IN_VOCAB=True` resta
    invariato — il verbo deve restare fuori dal vocabolario chiuso degli
    executor handcrafted/synth.

    Sudoer continua a dichiarare `EXPOSE_TO_PLANNER=False` e resta
    invisibile (verbo invocabile solo da admin).

    Le altre quattro invarianti di ADR 0069 sono verificate qui a
    registration time; una violazione solleva VerbUniqueViolation e
    interrompe il boot.
    """
    # Lazy import to avoid circular: vocab is the source of truth.
    from vocab import ACTIONS

    name = getattr(module, "__name__", "<unknown>")
    for attr in ("NOT_IN_VOCAB", "EXPOSE_TO_PLANNER", "AUTHORISED_CALLERS", "VERB"):
        if not hasattr(module, attr):
            raise VerbUniqueViolation(
                f"verb-unique builtin {name!r} missing attribute {attr!r}"
            )

    if module.NOT_IN_VOCAB is not True:
        raise VerbUniqueViolation(
            f"verb-unique builtin {name!r} must declare NOT_IN_VOCAB=True"
        )
    # `EXPOSE_TO_PLANNER` accetta True o False (ADR 0088). Il valore va
    # tipizzato: True/False bool, non altro.
    if module.EXPOSE_TO_PLANNER not in (True, False):
        raise VerbUniqueViolation(
            f"verb-unique builtin {name!r} EXPOSE_TO_PLANNER must be bool"
        )
    # Se EXPOSE_TO_PLANNER=True, MANIFEST_VIRTUAL e' obbligatorio: il
    # loader lo userà per costruire l'`Executor` dataclass visibile al
    # PLANNER nel catalog.
    if module.EXPOSE_TO_PLANNER is True and not hasattr(module, "MANIFEST_VIRTUAL"):
        raise VerbUniqueViolation(
            f"verb-unique builtin {name!r}: EXPOSE_TO_PLANNER=True but "
            "MANIFEST_VIRTUAL is missing (needed to render tool spec)"
        )

    callers = tuple(module.AUTHORISED_CALLERS or ())
    if not callers:
        raise VerbUniqueViolation(
            f"verb-unique builtin {name!r} must declare a non-empty AUTHORISED_CALLERS"
        )

    verb = str(module.VERB or "")
    if not verb:
        raise VerbUniqueViolation(
            f"verb-unique builtin {name!r} must declare a non-empty VERB"
        )
    if verb in ACTIONS:
        raise VerbUniqueViolation(
            f"verb-unique builtin {name!r}: VERB={verb!r} is in vocab.py::ACTIONS "
            "(should be OUTSIDE the closed vocabulary)"
        )
    if verb in VERB_UNIQUE_REGISTRY and VERB_UNIQUE_REGISTRY[verb]["module"] is not module:
        raise VerbUniqueViolation(
            f"verb-unique builtin {name!r}: VERB={verb!r} already registered "
            f"by {VERB_UNIQUE_REGISTRY[verb]['module'].__name__!r}"
        )

    # Callable preference order: invoke (planner-facing entry) > decide
    # (legacy admin flow) > execute (sudoer). admin.py espone sia decide
    # che invoke; per il dispatch dal PLANNER serve invoke.
    fn = (getattr(module, "invoke", None)
          or getattr(module, "decide", None)
          or getattr(module, "execute", None))
    VERB_UNIQUE_REGISTRY[verb] = {
        "verb": verb,
        "module": module,
        "authorised_callers": callers,
        "callable": fn,
        "expose_to_planner": bool(module.EXPOSE_TO_PLANNER),
        "manifest_virtual": getattr(module, "MANIFEST_VIRTUAL", None),
        # Opt-in: the runtime hands this builtin the user's original request.
        "accepts_request_text": bool(getattr(module, "ACCEPTS_REQUEST_TEXT", False)),
    }


def invoke_verb_unique(verb: str, *, caller: str, **kwargs):
    """Invoke a verb-unique builtin. Refuses if `caller` is not in the
    builtin's `authorised_callers` whitelist (ADR 0069 invariant 3).
    """
    entry = VERB_UNIQUE_REGISTRY.get(verb)
    if entry is None:
        raise KeyError(f"verb-unique builtin not registered: {verb!r}")
    if caller not in entry["authorised_callers"]:
        raise PermissionError(
            f"caller {caller!r} not authorised to invoke verb-unique "
            f"{verb!r}; authorised: {entry['authorised_callers']}"
        )
    fn = entry["callable"]
    if fn is None:
        raise RuntimeError(
            f"verb-unique builtin {verb!r} has no callable entrypoint"
        )
    return fn(**kwargs)


def boot_register_verb_unique_builtins() -> list[str]:
    """Import and register all verb-unique builtins shipped with Metnos.

    Returns the list of registered verbs. Boot fails if any registration
    raises; this is intentional — an inconsistent privileged surface is
    not a recoverable state.

    Idempotente: se i moduli sono già registrati con lo STESSO oggetto,
    skip silenzioso. Permette doppia chiamata (es. test + load_catalog).
    """
    from system import admin as _admin_mod
    from system import sudoer as _sudoer_mod
    if VERB_UNIQUE_REGISTRY.get("admin", {}).get("module") is not _admin_mod:
        register_verb_unique_builtin(_admin_mod)
    if VERB_UNIQUE_REGISTRY.get("sudoer", {}).get("module") is not _sudoer_mod:
        register_verb_unique_builtin(_sudoer_mod)
    return sorted(VERB_UNIQUE_REGISTRY.keys())


def _build_admin_executor_from_manifest_virtual(manifest: dict,
                                                 *, manifest_path: Path,
                                                 current_lang: str | None = None) -> "Executor":
    """Costruisce un `Executor` dataclass da `MANIFEST_VIRTUAL` di un
    verb-unique builtin esposto al PLANNER (ADR 0088).

    Il `manifest_path` punta al file `.py` del modulo (non a un manifest
    TOML che NON esiste). `code_path` punta allo stesso file: il runtime
    riconosce l'executor come `is_verb_unique_builtin` e instrada via
    `invoke_verb_unique` invece di subprocess.
    """
    return builtin_contract_executor(
        manifest["name"], manifest_path, current_lang=current_lang,
    )


# --- In-process builtin tool specs registry ------------------------------
#
# Alcuni tool builtin (es. `create_tasks`, `list_tasks`, ...) vivono SOLO
# come dict "tool spec" OpenAI-style in moduli di runtime (es.
# `recurring_tasks.py`) e sono iniettati direttamente nel `tools=[]` del
# PLANNER. Mancano dal catalog `/admin/executors` → coverage check §2.2
# fallisce su OBJECTS coperti solo da builtin in-process (es. `tasks`).
#
# Pattern simmetrico a `_inject_planner_visible_verb_unique`: il modulo
# dichiara un `BUILTIN_INPROC_SPECS` list-of-dict, ogni dict contiene
# `name` + `tool_spec` (OpenAI format) + `manifest_virtual` opzionale.
# Il loader li costruisce in `Executor` dataclass e li aggiunge al
# catalog. Idempotente; collision con executor handcrafted → handcrafted
# vince per costruzione (ADR 0079).

_INPROC_TOOL_MODULE_PATHS: tuple[str, ...] = (
    "recurring_tasks",  # *_tasks builtin scheduler v2
    "skill_admin",      # list_skills / set_skills (admin skill da chat, asse 2)
    "store_entries",    # find/write/delete_entries — skill store generico (16/6)
    "compare_entries",  # compare_entries — distanza semantica universale (17/6)
    "describe_images",  # describe_images — VLM content-describe (upload, 30/6)
    "describe_entries",
    "classify_entries",
    "extract_entries",
    "user_preferences",  # get/set/delete_preferences — preferenze personali
    "lre_submission",  # start_lre — ammissione universale dei lavori LRE
)


def _inproc_tool_module(mod_name: str):
    if mod_name == "recurring_tasks":
        import recurring_tasks
        return recurring_tasks
    if mod_name == "skill_admin":
        import skill_admin
        return skill_admin
    if mod_name == "store_entries":
        import store_entries
        return store_entries
    if mod_name == "compare_entries":
        import compare_entries
        return compare_entries
    if mod_name == "describe_images":
        import describe_images
        return describe_images
    if mod_name == "describe_entries":
        import describe_entries
        return describe_entries
    if mod_name == "classify_entries":
        import classify_entries
        return classify_entries
    if mod_name == "extract_entries":
        import extract_entries
        return extract_entries
    if mod_name == "user_preferences":
        import user_preferences
        return user_preferences
    if mod_name == "lre_submission":
        import lre_submission
        return lre_submission
    raise ImportError(f"unsupported in-process tool module: {mod_name}")


def _inject_inproc_tool_specs(catalog: "Catalog", *, current_lang: str) -> None:
    """Scopre i `BUILTIN_INPROC_SPECS` dei moduli registrati e inietta i
    relativi `Executor` virtuali nel catalog.

    Ogni entry deve essere un dict con almeno:
      - `name`: nome canonico (es. "create_tasks")
      - `tool_spec`: dict tool spec OpenAI-style (con `function.name`,
        `function.description`, `function.parameters`)
      - `affinity`: lista di keyword IT+EN (opzionale, default [])

    Idempotente: se gia' presente in catalog (handcrafted o synth) → noop.
    """
    for mod_name in _INPROC_TOOL_MODULE_PATHS:
        try:
            mod = _inproc_tool_module(mod_name)
        except ImportError as e:
            log.debug("[loader] inproc-tool module %r not importable: %s",
                       mod_name, e)
            continue
        specs = getattr(mod, "BUILTIN_INPROC_SPECS", None)
        if not specs:
            continue
        mod_path = Path(getattr(mod, "__file__", ""))
        for entry in specs:
            name = entry.get("name") or ""
            if not name:
                continue
            if name in catalog.executors:
                # Handcrafted wins
                continue
            try:
                executor = builtin_contract_executor(
                    name, mod_path, current_lang=current_lang,
                )
            except ValueError as exc:
                catalog.rejected.append((str(mod_path), str(exc)))
                continue
            catalog.executors[name] = executor


def _inject_planner_visible_verb_unique(catalog: "Catalog",
                                        *, current_lang: str) -> None:
    """Inietta nel catalog i verb-unique builtin che dichiarano
    `EXPOSE_TO_PLANNER=True` (ADR 0088). Idempotente: se gia' presente,
    no-op. Collision con un executor handcrafted del medesimo nome →
    log warning + lascia vincere l'handcrafted (per costruzione, ADR 0079).
    """
    boot_register_verb_unique_builtins()
    for verb, entry in VERB_UNIQUE_REGISTRY.items():
        if not entry.get("expose_to_planner"):
            continue
        manifest = entry.get("manifest_virtual")
        if not isinstance(manifest, dict):
            continue
        name = manifest.get("name") or verb
        if name in catalog.executors:
            existing = catalog.executors[name]
            if str(existing.manifest_path).endswith(".py"):
                # già verb-unique: idempotenza
                continue
            log.warning(
                "[loader] verb-unique builtin %r collides with existing executor "
                "(handcrafted wins by construction, ADR 0079)", name,
            )
            continue
        module = entry["module"]
        manifest_path = Path(getattr(module, "__file__", ""))
        executor = _build_admin_executor_from_manifest_virtual(
            manifest, manifest_path=manifest_path, current_lang=current_lang,
        )
        catalog.executors[name] = executor


@dataclass
class Executor:
    name: str
    version: str
    description: str
    affinity: list[str]
    args_schema: dict
    capabilities: list[dict]
    tests: list[dict]
    code_path: Path | None  # None per lifecycle='proposed' (stub senza code)
    manifest_path: Path
    signed_by: str
    revertible: bool = False
    # lifecycle ∈ {'proposed','synthesized','active','deprecated','archived'}.
    # proposed: manifest senza code. synthesized: manifest + code + test verdi, firma sospesa.
    # active: firmato e in pool. deprecated: TTL transitorio prima di archived. archived: off-pool.
    lifecycle: str = "active"
    superseded_by: str | None = None       # nome dell'executor che lo rimpiazza, se deprecato
    reverse_pattern: object = None         # str | list[str] | None
    deprecated_at: float | None = None     # epoch del passaggio a deprecated (per TTL check)
    deprecation_ttl_hours: int = 24        # finestra di disponibilita' di deprecated prima di archive
    timeout_s: int = 30                    # subprocess timeout (manifest override per build lunghi)
    # Dormant: executor caricato e firmato ma SENZA credenziali necessarie
    # (es. *_google_workspace prima del completamento OAuth flow). Resta
    # nel catalogo per introspezione ma viene filtrato dal pool top-K esposto
    # al PLANNER. Ricalcolato a ogni `load_catalog` via skill_credentials.
    dormant: bool = False
    dormant_reason: str = ""
    # Sandbox profile DICHIARATIVO dal manifest `[sandbox]` (mini-version
    # 17/5/2026): network_allowed/fs_read/fs_write/exec_allowed. Oggi non
    # enforced (validato al load, warning se mancante per skill imported).
    # Enforcement bubblewrap arriva con Fase C full a soglia trigger.
    sandbox_profile: dict = field(default_factory=dict)
    # Provenance dal manifest `[provenance]` (ADR 0123): skill_id,
    # imported_from, source_version, source_sha256, imported_at.
    # Usato per audit log skill (runtime/skill_audit.py) e per
    # dormancy check (runtime/skill_credentials.py).
    provenance: dict = field(default_factory=dict)
    # Placement dal manifest `[placement]` (ADR 0034, executor remoti §11
    # design doc): {scope: server|device|any, targets: [...], class: ...}.
    # Vuoto = scope "any" (gira su .33 come oggi). Consumato da
    # placement.choose_placement nel hook di invoke_executor.
    placement: dict = field(default_factory=dict)
    # Signed closed filesystem operations, independent of executor code.
    filesystem: dict = field(default_factory=dict)
    # `[filesystem_search]`: a local search the server may serve through the
    # closed list operation (`filesystem_permissions.search_contract`).
    filesystem_search: dict = field(default_factory=dict)
    # `[filesystem_server]`: a closed operation only the server serves
    # (`filesystem_permissions.server_contract`); a device never reads it.
    filesystem_server: dict = field(default_factory=dict)
    # Sezione `[undo]` del manifest (ADR 0209 D3): che cosa rispondere a un
    # «annulla» quando l'operazione NON e' annullabile ma esiste un rimedio.
    # Un'installazione non si ripercorre all'indietro; disinstallare e'
    # un'altra operazione, che va chiesta. L'executor DICHIARA il rimedio,
    # cosi' `undo_last_turn` non deve conoscere nessun dominio per nome.
    # Vuoto = nessun rimedio: l'undo dice che non e' annullabile, e basta.
    undo: dict = field(default_factory=dict)
    # Hint storico `[planning] complexity = "low|medium|high"`, mantenuto nel
    # modello dati per compatibilita' dei manifest. Non controlla piu' think,
    # temperature o budget: i consumer selezionano un workload e la relativa
    # policy vive esclusivamente nei tier LLM (ADR 0207).
    complexity: str = ""
    # Relazioni dichiarative fra strumenti che possono comporre un piano
    # naturale (consumer, resolver o prerequisito). Il routing le rende
    # visibili senza mantenere una tabella di eccezioni nel motore.
    planning_companions: list[str] = field(default_factory=list)
    # Oggetti canonici di ingresso rappresentati dall'executor oltre
    # all'oggetto nel nome. Esempio generale: un'azione puo' produrre l'oggetto
    # nominato ma consumare l'identita' di un altro dominio. Il ranking legge
    # soltanto questa dichiarazione firmata, mai nomi o parole naturali.
    planning_object_aliases: list[str] = field(default_factory=list)
    # Piattaforme device supportate (W3.2, executor remoti §16.3 design doc):
    # {"linux","windows","macos"}. Default ["linux"] se il manifest non lo
    # dichiara (tutto il parco esistente e' nato POSIX, §16.0: default onesto,
    # non ottimistico). Consumato da placement.choose_placement per rifiutare
    # un device il cui os_family non e' in questa lista, PRIMA di spedirgli
    # un'invocazione che crasherebbe (modulo mancante, comando POSIX assente).
    platforms: list[str] = field(default_factory=lambda: ["linux"])
    # Digest firmato del codice (manifest [code].digest, ADR 0182): la FIRMA
    # del mondo per la cache-validity — un piano cachato che referenzia questo
    # executor diventa MISS se il digest cambia (re-sign post-edit §7.10).
    # Vuoto per builtin/virtual (cambiano solo col deploy+restart, che azzera
    # la cache in-process; limite onesto documentato in ADR 0182).
    digest: str = ""
    # Elenco ordinato dei file coperti da ``digest``. Arriva dallo stesso
    # manifest gia' autenticato del record, senza riaprire il TOML.
    code_files: tuple[str, ...] = ()
    # Dipendenze di codice tra executor, distinte dalle relazioni di planning.
    # Il runtime rende visibili alla sandbox soltanto questi record verificati.
    code_dependencies: tuple[str, ...] = ()
    # Identita' dell'intera generazione pubblicata. ``None`` appartiene solo
    # al layout authoring pre-cutover e ai virtuali senza contratto persistito.
    generation_id: str | None = None
    # Identita' strutturale stabile del binding. Non cambia a ogni publish.
    contract_id: str | None = None
    # Provenienza strutturale per strumenti di authoring/diagnostica. I
    # consumer vivi usano ``manifest_path``, che post-cutover punta sempre ai
    # byte della generazione verificata, e non aprono questo percorso.
    authoring_manifest_path: Path | None = None
    # Executor Standard/catalog identity. ``standard_state='declared'`` means
    # the manifest declared the supported version and passed deterministic
    # loader checks; semantic conformance still requires its review/test gates.
    executor_standard: str = ""
    standard_state: str = "legacy"
    # Appartenenza al prodotto, distinta da origine e trasporto (ADR 0195).
    membership: str = "builtin"
    source: str = "handcrafted"
    # Internal reasoning is independent from transport and scheduling.
    # Agentic is explicit; legacy llm:* capabilities retain a truthful default.
    intelligence: str = "deterministic"
    transport: str = "local-subprocess"
    output_schema: str = ""
    # Optional user-facing projection declared by the manifest. Empty means
    # historical renderer/compatibility path.
    presentation: dict = field(default_factory=dict)
    # Scheduler policy normalized by the loader.  Default serial preserves the
    # exact historical execution semantics for every existing executor.
    execution_policy: dict = field(default_factory=_execution_policy)
    execution_policy_declared: bool = False
    # Signed, consumer-owned package requirements. The runtime resolves only
    # the declared key; executors never provide a command, path, or package ID
    # in their result.
    managed_dependencies: tuple[ManagedDependency, ...] = ()
    # Signed authority for a missing derived resource. Observations supply
    # bound data only; runtime admission still controls the prerequisite.
    prerequisites: tuple[ExecutorPrerequisite, ...] = ()
    # A signed reference, never an executable plan supplied in observations.
    lre_plan: str = ""
    # Optional pure check from the registered, verified builtin implementation.
    record_field_possible: Callable[[dict, set[str], str], bool] | None = None
    retained_path_field: str = ""

    def has_capability(self, name_prefix: str) -> bool:
        return any(c.get("name", "").startswith(name_prefix) for c in self.capabilities)

    @property
    def is_imported(self) -> bool:
        """True se executor importato da skill (ha [provenance]) vs builtin."""
        return bool(self.provenance and self.provenance.get("imported_from"))


@dataclass
class Catalog:
    executors: dict[str, Executor] = field(default_factory=dict)
    rejected: list[tuple[str, str]] = field(default_factory=list)  # (path, reason)
    # The name of each executor the lifecycle owner left out, by the path in
    # `rejected`: in an installed store that path ends in a generation folder,
    # not in the name (15/11/2026: «Riattiva» posted the generation hash).
    restricted_names: dict[str, str] = field(default_factory=dict)

    def __len__(self):
        return len(self.executors)

    def __iter__(self):
        return iter(self.executors.values())

    def get(self, name: str) -> Executor | None:
        return self.executors.get(name)

    def find_by_capability(self, capability_prefix: str) -> list[Executor]:
        return [e for e in self.executors.values() if e.has_capability(capability_prefix)]

    def all_names(self) -> list[str]:
        return sorted(self.executors.keys())


# Cache di load_catalog (ADR 0099): le 55+ manifest TOML vengono lette ad
# ogni turn. Il catalog cambia raramente (synth + handcrafted edits). Cache
# con invalidazione su mtime max delle dirs sorgente. Hit O(1) vs ~200-500ms
# di cold load. Disabilitato per `verify=False` (path GC sensitive a corse)
# e quando `executors_dir` non e' il default.
_CATALOG_CACHE: dict[str, tuple] = {}  # key → (catalog, mtime_signature)
_STORE_SNAPSHOT_ATTEMPTS = 2
_STORE_SYNTHESIZED_ORIGINS = frozenset({
    ManifestOrigin.USER,
    ManifestOrigin.USER_SKILL,
    ManifestOrigin.LEGACY_IMPORT,
})


def _validate_catalog_read_options(
    layout: ManifestLayout, *, catalog_trusted_owner: object,
) -> None:
    if catalog_trusted_owner is not None and (
        layout is not ManifestLayout.STORE_ONLY
        or type(catalog_trusted_owner) is not tuple
        or len(catalog_trusted_owner) != 2
        or any(type(value) is not int or value <= 0
               for value in catalog_trusted_owner)
    ):
        raise ValueError("catalog_trusted_owner is invalid")


def _lifecycle_snapshot() -> tuple:
    """Read the exact visibility state without creating/migrating its DB.

    The owning store is `executor_lifecycle_state`'s decision, not this
    module's. The snapshot stays semantic rather than a modification time,
    because invocation accounting shares that database and its mtime changes
    on every recorded call.
    """
    from executor_lifecycle_state import restriction_snapshot

    return restriction_snapshot()


def _catalog_cache_signature(
    dirs: list, *, catalog_trusted_owner: tuple[int, int] | None = None,
    skill_state_signature: tuple[str, str, int, str] | None = None,
    lifecycle_snapshot: tuple[tuple[str, str], ...] | None = None,
) -> tuple:
    """Firma deterministica per invalidazione cache: max mtime ricorsivo
    di tutti i manifest.toml + .py + .sig nelle dirs e stato semantico
    degli override di ciclo di vita (non i conteggi delle invocazioni).

    Costo: ~10-30ms per 55 executor (vs ~200-500ms per il full load).
    """
    sig: list = []
    for d in dirs:
        if not d.exists():
            sig.append((str(d), 0.0, 0))
            continue
        max_mt = 0.0
        n_files = 0
        # Scan minimale: solo manifest.toml + .py + .sig (gli unici che
        # possono cambiare il digest del catalog). Ignora __pycache__.
        for sub in d.iterdir():
            if not sub.is_dir() or sub.name.startswith("__"):
                continue
            for fname in ("manifest.toml", "manifest.toml.sig"):
                fp = sub / fname
                try:
                    mt = fp.stat().st_mtime
                    if mt > max_mt:
                        max_mt = mt
                    n_files += 1
                except OSError:
                    pass
            # Conta i .py nel dir (tipicamente 1, ma gestisci varianti)
            for py in sub.glob("*.py"):
                try:
                    mt = py.stat().st_mtime
                    if mt > max_mt:
                        max_mt = mt
                    n_files += 1
                except OSError:
                    pass
        sig.append((str(d), max_mt, n_files))
    # Invocation accounting shares the aging database with lifecycle state.
    # Its mtime changes whenever *any* caller records an execution: using it
    # here invalidates every cache and can make both bounded authentication
    # attempts look unstable under ordinary parallel traffic. Conversely,
    # WAL commits need not change the main database's mtime at all. Read only
    # the actual visibility state; unreadable state must not authorize a
    # cached catalog or silently become an empty set of overrides.
    if lifecycle_snapshot is None:
        lifecycle_snapshot = _lifecycle_snapshot()
    sig.append(("aging_lifecycle", lifecycle_snapshot))
    # Skill state (asse 2): enable/disable di una skill (skill_enabled.json)
    # cambia la dormancy first-party → visibility del catalog diversa. Il mtime
    # nella firma fa SÌ che set_skill_enabled invalidi la cache → gating live.
    if skill_state_signature is None:
        from skill_registry import skill_state_cache_signature

        skill_state_signature = skill_state_cache_signature(
            trusted_owner=catalog_trusted_owner,
        )
    sig.append(skill_state_signature)
    return tuple(sig)


def _trusted_public_signature(trusted_publics: tuple) -> tuple:
    """Return a stable identity for the trust set used by store admission."""
    from cryptography.hazmat.primitives import serialization

    return tuple(sorted(
        (
            str(name),
            public_key.public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            ).hex(),
        )
        for name, public_key in trusted_publics
    ))


def _store_catalog_signature(
    inventory,
    *,
    include_synth: bool,
    trusted_publics: tuple,
    revision_ids: Mapping[str, str] | None = None,
    catalog_trusted_owner: tuple[int, int] | None = None,
    skill_state_signature: tuple[str, str, int, str] | None = None,
    lifecycle_snapshot: tuple[tuple[str, str], ...] | None = None,
) -> tuple:
    """Identify one structural inventory and its live revision pointers.

    Pointer IDs, not mtimes, are the store's semantic change tokens.  The
    lightweight reader validates the binding and canonical regular ``current``
    file but deliberately leaves payload/code authentication to the cache-miss
    loader.
    """
    from contract_store import ContractStoreError, current_revision_id

    rows: list[tuple] = [
        (
            "problem",
            problem.code,
            problem.path,
            problem.detail,
            tuple(problem.contracts),
        )
        for problem in inventory.problems
    ]
    for ref in inventory.manifests:
        base = (
            "contract",
            str(ref.contract_id),
            ref.origin.value,
            ref.status.value,
        )
        if ref.status is not ManifestStatus.ADMITTED:
            rows.append((*base, None))
            continue
        key = str(ref.contract_id)
        if revision_ids is not None:
            revision_id = revision_ids[key]
        else:
            try:
                revision_id = current_revision_id(ref)
            except ContractStoreError as exc:
                # An inventoried binding without a current revision is a stable,
                # rejected contract (existing loader contract). Malformed/link
                # pointers and every other store defect remain boot-fatal.
                if exc.code != "current_missing":
                    raise
                revision_id = "<current-missing>"
        rows.append((*base, revision_id))
    # Aging and skill visibility remain mutable application state.  Their
    # semantic signatures are appended separately; mtimes are never used as
    # a substitute for a contract revision identity.
    external_state = _catalog_cache_signature(
        [], catalog_trusted_owner=catalog_trusted_owner,
        skill_state_signature=skill_state_signature,
        lifecycle_snapshot=lifecycle_snapshot,
    )
    return (
        "store-v1",
        _trusted_public_signature(trusted_publics),
        tuple(rows),
        external_state,
    )


def _store_revision_ids(inventory, *, include_synth: bool) -> dict[str, str]:
    """Capture the exact pointer identity each candidate must authenticate."""
    from contract_store import ContractStoreError, current_revision_id

    revisions: dict[str, str] = {}
    for ref in inventory.manifests:
        if ref.status is not ManifestStatus.ADMITTED:
            continue
        try:
            revision = current_revision_id(ref)
        except ContractStoreError as exc:
            if exc.code != "current_missing":
                raise
            revision = "<current-missing>"
        revisions[str(ref.contract_id)] = revision
    return revisions


def _load_catalog_under_catalog_lock(
    executors_dir=DEFAULT_EXECUTORS_DIR,
    verify=True,
    *,
    include_synth=True,
    include_verb_unique=True,
    lang: str | None = None,
    catalog_trusted_owner: tuple[int, int] | None = None,
    audit_only: bool = False,
    trusted_publics: tuple | None = None,
) -> Catalog:
    """Scansiona executors_dir + (opzionale) SYNTHESIZED_EXECUTORS_DIR.

    `include_synth=True` (default): carica anche gli executor sintetizzati
    in `~/.local/share/metnos/executors/`. Permette ai nuovi executor di
    essere visti dopo synth-on-the-fly senza modificare il pool seed.

    Lifecycle override (3/5/2026): consulta `executor_stats` SQLite via
    `executor_aging.lifecycle_override_map()`. Se un executor risulta
    `deprecated_at` o `archived_at` non null, il suo lifecycle viene
    sovrascritto. Gli archived sono esclusi dal catalog visibile.

    GC synth in collisione (4/5/2026, ADR 0079): se `verify=True`, dopo il
    load i synth marcati `rejected` per collision con un handcrafted
    vengono spostati (non eliminati) sotto `/tmp/metnos_synth_gc_<ts>/`.
    Backup non distruttivo: la dir resta recoverable, ma esce dal pool
    cosi' che il prossimo load non la veda piu'.

    Cache (ADR 0099, 7/5/2026): nel layout legacy usa la firma mtime delle
    sorgenti. Dopo il cutover usa invece l'identita' semantica dei pointer
    (`generation_id` o `retirement_id`) ricavati dall'inventario strutturale.
    Un cache miss autentica sempre revisione e codice completi.
    """
    layout = resolve_manifest_layout()
    store_only = layout is ManifestLayout.STORE_ONLY
    # Test/dev override: env `METNOS_LOADER_VERIFY=0` disabilita la verify
    # della firma. Use case: server tmp E2E che importa skill al volo via
    # CLI con `--no-sign`. Senza questo override, gli executor importati
    # vengono silenziosamente scartati (digest mismatch) e il PLANNER non
    # li vede mai. NIENTE in produzione.
    if store_only:
        # A production binding never inherits the authoring test escape hatch.
        # ``current_manifest`` authenticates signature, generation and code
        # even when an old caller passes verify=False.
        verify = True
    elif verify and os.environ.get("METNOS_LOADER_VERIFY", "1") == "0":
        profile = os.environ.get("METNOS_RUNTIME_PROFILE", "").strip().lower()
        if profile in {"test", "dev", "development", "e2e"}:
            verify = False
            log.warning("[loader] signature verification disabled in %s profile",
                        profile)
        else:
            # In esercizio l'env isolata non basta a spegnere la catena di
            # fiducia: l'override viene ignorato e la verifica resta attiva.
            log.error("[loader] ignored METNOS_LOADER_VERIFY=0 outside dev/test")
    # Descrizioni e argomenti model-facing seguono la lingua dell'istanza.
    # ``i18n.current_lang`` propaga il valore firmato; una lingua esplicita
    # resta un'API di amministrazione/test, non un override del turno.
    if lang:
        _catalog_lang = str(lang).strip().lower()
    else:
        try:
            import i18n as _i18n
            _catalog_lang = _i18n.current_lang()
        except Exception:
            try:
                from config import DEFAULT_LANG as _catalog_lang
            except Exception:
                _catalog_lang = "it"
    _hidden_env = os.environ.get("METNOS_HIDE_EXECUTORS", "")
    cache_key = (
        f"{executors_dir}|{verify}|{include_synth}|{include_verb_unique}|"
        f"{_catalog_lang}|{_hidden_env}|owner={catalog_trusted_owner!r}"
    )
    catalog = Catalog()
    current_sig = None
    if store_only:
        store_trusted = (
            tuple(list_trusted_publics())
            if trusted_publics is None else trusted_publics
        )
        # Build one coherent store snapshot. A publisher may atomically move a
        # pointer while a cold load is authenticating several contracts; a
        # bounded retry prevents caching a mixed catalog and fails explicitly
        # if the store never settles.
        for attempt in range(_STORE_SNAPSHOT_ATTEMPTS):
            skill_enabled = None
            skill_state_signature = None
            if catalog_trusted_owner is not None:
                from skill_registry import _skill_policy_snapshot_for_owner_v1

                skill_enabled, skill_state_signature = (
                    _skill_policy_snapshot_for_owner_v1(
                        catalog_trusted_owner,
                    )
                )
            inventory = inventory_manifests(skill_enabled=skill_enabled)
            trusted = store_trusted
            expected_revisions = _store_revision_ids(
                inventory,
                include_synth=include_synth,
            )
            lifecycle_snapshot = _lifecycle_snapshot()
            before = _store_catalog_signature(
                inventory,
                include_synth=include_synth,
                trusted_publics=trusted,
                revision_ids=expected_revisions,
                catalog_trusted_owner=catalog_trusted_owner,
                skill_state_signature=skill_state_signature,
                lifecycle_snapshot=lifecycle_snapshot,
            )
            if not audit_only:
                cached = _CATALOG_CACHE.get(cache_key)
                if cached is not None and cached[1] == before:
                    return cached[0]

            candidate = Catalog()
            try:
                _load_store_into_catalog(
                    candidate,
                    include_synth=include_synth,
                    current_lang=_catalog_lang,
                    inventory=inventory,
                    trusted_publics=trusted,
                    expected_revision_ids=expected_revisions,
                    skill_enabled=skill_enabled,
                    emit_diagnostics=not audit_only,
                    evaluate_runtime_dormancy=not audit_only,
                )
            except Exception as exc:
                from manifest_inventory import ManifestBootstrapError

                if not (
                    isinstance(exc, ManifestBootstrapError)
                    and exc.code == "store_snapshot_changed"
                ):
                    raise
                if attempt + 1 == _STORE_SNAPSHOT_ATTEMPTS:
                    raise ManifestBootstrapError(
                        "store_snapshot_unstable",
                        "contract revision changed while authenticating it",
                    ) from exc
                continue
            after_skill_enabled = None
            after_skill_state_signature = None
            if catalog_trusted_owner is not None:
                after_skill_enabled, after_skill_state_signature = (
                    _skill_policy_snapshot_for_owner_v1(
                        catalog_trusted_owner,
                    )
                )
            after_inventory = inventory_manifests(
                skill_enabled=after_skill_enabled,
            )
            after_trusted = store_trusted
            after_revisions = _store_revision_ids(
                after_inventory,
                include_synth=include_synth,
            )
            after_lifecycle_snapshot = _lifecycle_snapshot()
            after = _store_catalog_signature(
                after_inventory,
                include_synth=include_synth,
                trusted_publics=after_trusted,
                revision_ids=after_revisions,
                catalog_trusted_owner=catalog_trusted_owner,
                skill_state_signature=after_skill_state_signature,
                lifecycle_snapshot=after_lifecycle_snapshot,
            )
            if before == after:
                catalog = candidate
                current_sig = after
                break
            if attempt + 1 == _STORE_SNAPSHOT_ATTEMPTS:
                from manifest_inventory import ManifestBootstrapError
                raise ManifestBootstrapError(
                    "store_snapshot_unstable",
                    "contract revision pointers changed during catalog load",
                )
    else:
        dirs_for_sig = [Path(executors_dir)]
        if include_synth and SYNTHESIZED_EXECUTORS_DIR.exists():
            dirs_for_sig.append(SYNTHESIZED_EXECUTORS_DIR)
        lifecycle_snapshot = _lifecycle_snapshot()
        current_sig = _catalog_cache_signature(
            dirs_for_sig, lifecycle_snapshot=lifecycle_snapshot,
        )
        cached = _CATALOG_CACHE.get(cache_key)
        if cached is not None and cached[1] == current_sig:
            return cached[0]

        dirs_to_scan = [Path(executors_dir)]
        if include_synth and SYNTHESIZED_EXECUTORS_DIR.exists():
            dirs_to_scan.append(SYNTHESIZED_EXECUTORS_DIR)

        for i, d in enumerate(dirs_to_scan):
            if not d.exists():
                continue
            _load_dir_into_catalog(
                d, catalog, verify, is_synthesized=(i > 0),
                current_lang=_catalog_lang,
            )

    # Hidden executors (env-driven): permette di nascondere selettivamente
    # executor dal catalog senza tocco filesystem. Use case principale: test
    # E2E che vogliono forzare il PLANNER a usare un imported skill invece
    # del builtin equivalente (ADR 0136 prefer-builtin default). Universale:
    # qualunque executor `name in METNOS_HIDE_EXECUTORS` viene escluso.
    _hidden_raw = os.environ.get("METNOS_HIDE_EXECUTORS", "")
    if _hidden_raw:
        _hidden_names = {n.strip() for n in _hidden_raw.split(",") if n.strip()}
        for _n in list(catalog.executors.keys()):
            if _n in _hidden_names:
                catalog.executors.pop(_n)

    # Affinity overlap guard (ADR 0114, 8/5/2026): synth con Jaccard >=0.5
    # verso UN handcrafted (o un altro synth piu' vecchio) viene rejected.
    # Audit log JSONL. Esecuzione DOPO load completo, PRIMA di GC.
    _check_affinity_overlap(catalog, write_audit=not audit_only)

    # GC dei synth rifiutati per collision (ADR 0079, 4/5/2026): prima del
    # ramo executor_aging cosi' i path GC-ati non concorrono piu' agli
    # override.
    if not store_only and verify and include_synth:
        _gc_collisions(catalog)

    # Inietta verb-unique builtin esposti al PLANNER (ADR 0088, 4/5/2026):
    # `admin` (sì), `sudoer` (no, EXPOSE_TO_PLANNER=False). Si esegue dopo
    # GC per evitare di iniettare e poi GC-are nello stesso load.
    # `include_verb_unique=False` (testing): salta l'iniezione per test che
    # asseriscono cardinalità sull'executors_dir custom (es. carica_*).
    if include_verb_unique and not audit_only:
        if store_only:
            # Store bindings already enumerate every persisted builtin
            # contract. Registration supplies only its in-process callable;
            # it must not reopen or synthesize a missing authoring manifest.
            try:
                boot_register_verb_unique_builtins()
            except Exception as e:
                log.warning("[loader] verb-unique registration failed: %s", e)
        else:
            try:
                _inject_planner_visible_verb_unique(
                    catalog, current_lang=_catalog_lang,
                )
            except Exception as e:
                log.warning("[loader] verb-unique injection failed: %s", e)
            try:
                _inject_inproc_tool_specs(catalog, current_lang=_catalog_lang)
            except Exception as e:
                log.warning("[loader] inproc-tool injection failed: %s", e)
        # Registra gli store di PRODUZIONE (attiva i CRUD universali *_entries
        # su di essi via il gate di dormienza). Idempotente, best-effort.
        try:
            from store_bootstrap import register_builtin_stores
            register_builtin_stores()
        except Exception as e:
            log.warning("[loader] builtin-store registration failed: %s", e)

    # Registration is accounting only, not visibility authority. It remains
    # best-effort and must never run during a side-effect-free cutover audit.
    lifted: set[str] = set()
    if not audit_only:
        try:
            from executor_lifecycle_state import register_loaded_executors
            register_loaded_executors(tuple(catalog.executors.values()), lifted=lifted)
        except Exception as exc:
            log.warning("loader: lifecycle registration failed: %s", exc)

    # Apply precisely the immutable state bound to current_sig. A fresh,
    # best-effort read here could fail open (or race an unarchive) and cache
    # active executors under a signature that says they are archived.
    from executor_lifecycle_state import (
        RESTRICTED_REJECT_PREFIX, Restriction, restrictions_from_snapshot,
    )

    restrictions = restrictions_from_snapshot(
        tuple(catalog.executors.values()), lifecycle_snapshot)
    # A new revision is not held by the restriction its predecessor earned.
    for name in lifted:
        restrictions.pop(name, None)
    for name, (restriction, reason) in restrictions.items():
        ex = catalog.executors.get(name)
        if ex is None:
            continue
        if restriction is Restriction.REMOVED:
            catalog.executors.pop(name)
            catalog.rejected.append(
                (str(ex.manifest_path), f"{RESTRICTED_REJECT_PREFIX}: {reason}"))
            catalog.restricted_names[str(ex.manifest_path)] = name
        else:
            ex.lifecycle = restriction.value

    # Ogni reject è visibile almeno nel log anche quando nessuna UI admin è
    # aperta. Il Catalog conserva la stessa lista per la superficie HTTP.
    if not audit_only:
        for rejected_path, rejected_reason in catalog.rejected:
            log.warning("[loader] rejected %s: %s", rejected_path, rejected_reason)

    # Aggiorna cache (ADR 0099): memorizza catalog + firma corrente.
    if not audit_only:
        _CATALOG_CACHE[cache_key] = (catalog, current_sig)
    return catalog


def load_catalog(executors_dir=None, verify=True, *,
                 include_synth=True, include_verb_unique=True,
                 lang: str | None = None,
                 catalog_trusted_owner: tuple[int, int] | None = None) -> Catalog:
    """Load one catalog from a stable publication and visibility snapshot.

    The store boundary is taken as a reader.  Loading authenticates every
    revision and takes seconds when nothing is cached, and a turn that needs
    the catalog must not queue behind another process reading the very same
    thing: a periodic audit did exactly that, and turns expired waiting.  A
    publication still excludes every reader, and the snapshot is checked
    before and after the load, so a read never returns a mixed catalog.
    """
    executors_dir = DEFAULT_EXECUTORS_DIR if executors_dir is None else executors_dir
    layout = resolve_manifest_layout()
    _validate_catalog_read_options(
        layout,
        catalog_trusted_owner=catalog_trusted_owner,
    )
    if layout is ManifestLayout.STORE_ONLY:
        from contract_store import catalog_admission_lock

        with catalog_admission_lock(
            exclusive=False, trusted_owner=catalog_trusted_owner,
        ):
            return _load_catalog_under_catalog_lock(
                executors_dir,
                verify,
                include_synth=include_synth,
                include_verb_unique=include_verb_unique,
                lang=lang,
                catalog_trusted_owner=catalog_trusted_owner,
            )
    return _load_catalog_under_catalog_lock(
        executors_dir,
        verify,
        include_synth=include_synth,
        include_verb_unique=include_verb_unique,
        lang=lang,
        catalog_trusted_owner=catalog_trusted_owner,
    )


def _load_catalog_for_cutover_audit_v1(
    *, catalog_trusted_owner: tuple[int, int] | None,
    trusted_publics: tuple,
    _executors_dir=DEFAULT_EXECUTORS_DIR,
    _include_synth: bool = True,
    _lang: str | None = None,
) -> Catalog:
    """Cold-authenticate STORE_ONLY without process or filesystem effects."""
    layout = resolve_manifest_layout()
    _validate_catalog_read_options(
        layout, catalog_trusted_owner=catalog_trusted_owner,
    )
    if layout is not ManifestLayout.STORE_ONLY:
        raise ValueError("cutover audit requires the store-only layout")
    if type(trusted_publics) is not tuple or not trusted_publics:
        raise ValueError("cutover audit requires trusted public keys")
    from contract_store import catalog_admission_lock

    with catalog_admission_lock(
        exclusive=False, trusted_owner=catalog_trusted_owner,
    ):
        return _load_catalog_under_catalog_lock(
            _executors_dir,
            verify=True,
            include_synth=_include_synth,
            include_verb_unique=False,
            lang=_lang,
            catalog_trusted_owner=catalog_trusted_owner,
            audit_only=True,
            trusted_publics=trusted_publics,
        )


def invalidate_catalog_cache() -> None:
    """Forza re-load al prossimo `load_catalog()`. Utile dopo `sign.py sign`
    o operazioni che modificano executor manifest in-process (i test per es.).
    """
    _CATALOG_CACHE.clear()


# ── Layer 2 admission guard: affinity overlap (ADR 0114) ──────────────
#
# Famiglie handcrafted canoniche: il pool seed non deve mai essere
# shadow-ato da synth con affinity overlap >= soglia. La lista e' la
# fonte di verita' per il guard: aggiungere qui ogni nuovo handcrafted
# della famiglia "discovery" (find_*) o producer canonico equivalente
# che concettualmente "produce un dominio".
HANDCRAFTED_FAMILIES: frozenset[str] = frozenset({
    # Discovery primari (i target piu' frequenti del catch-all synth)
    "find_urls", "find_files", "find_messages",
    "find_dirs", "find_packages", "find_places",
    "find_images_indices", "find_persons_indices",
    # Lookup canonici
    "get_now", "get_location", "get_processes",
    "get_files", "get_signatures", "get_proposals",
    "get_urls", "get_persons", "get_places", "get_images_indices",
    # Read primari
    "read_files", "read_messages", "read_urls_html", "read_urls_pdf",
    "list_dirs",
    # Trasformativi non sostituibili
    "send_messages", "write_files", "move_files",
    "create_dirs", "delete_dirs",
})

# Jaccard at or above which two families collide: the one rule of
# `affinity_integrity` (RM-0010), calibrated on the live case of 8/5/2026
# (`find_texts`, 5/8 terms shared with `find_urls`).
from affinity_integrity import OVERLAP_THRESHOLD as AFFINITY_OVERLAP_THRESHOLD  # noqa: E402

_AFFINITY_AUDIT_DIR = _C.PATH_USER_DATA / "synth_audit"
# The window `affinity_integrity.vocabulary_pressure` reads (RM-0010 F3).
_AFFINITY_AUDIT_WINDOW_DAYS = 30


def _affinity_audit_path() -> Path:
    """Path del log audit per affinity rejection. Creazione lazy."""
    p = _AFFINITY_AUDIT_DIR
    p.mkdir(parents=True, exist_ok=True)
    return p / "affinity_rejected.jsonl"


def jaccard_affinity(a: set, b: set) -> float:
    """Single source of truth per Jaccard fra due affinity set.

    Deterministico §7.9. Ritorna 0.0 se uno dei due set e' vuoto.
    """
    if not a or not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return inter / union if union else 0.0


def check_affinity_pair(candidate_aff: set, existing_aff: set,
                         *, threshold: float = AFFINITY_OVERLAP_THRESHOLD
                         ) -> tuple[bool, float]:
    """Single source of truth per il check Jaccard pairwise.

    Ritorna `(overlap_detected, jaccard_value)`. `overlap_detected=True`
    se `jaccard >= threshold`. Caller decide cosa fare (reject, audit,
    log) — questa funzione e' un puro predicato deterministico.

    Admission uses `affinity_integrity.findings` (catalog load, import and
    release alike); this predicate serves comparisons outside admission.
    """
    j = jaccard_affinity(candidate_aff, existing_aff)
    return (j >= threshold, j)


def _apply_affinity_rejections(
    catalog: Catalog, rejected: list[tuple[str, dict]],
) -> None:
    for name, entry in rejected:
        executor = catalog.executors.pop(name, None)
        catalog.rejected.append((
            str(executor.manifest_path) if executor else f"<{name}>",
            f"{entry['reason']} with '{entry['overlapping_with']}' "
            f"(jaccard={entry['jaccard']}, shared={entry['shared_terms']})",
        ))


def _check_affinity_overlap(
    catalog: Catalog, *, write_audit: bool = True,
) -> list[dict]:
    """One affinity rule for every executor (RM-0010, `affinity_integrity`).

    A synthesized or imported executor that breaks it is refused here, where
    it enters the catalog; an authored one is refused by the release, so here
    it is only reported. Between two refusable executors the one that has
    been around longer stays (Roberto, 15/11/2026) and the newer yields; with
    nothing recorded about either, the larger structural identity yields,
    stable across restarts. Until then identity alone decided: a tool just
    activated could put out one in use for months. Refusals append to the
    audit.
    """
    import affinity_integrity

    affinities = {n: list(e.affinity or []) for n, e in catalog.executors.items()}
    affinity_integrity.remember_catalog(affinities)

    def _refusable(name: str) -> bool:
        # Provenance alone decides: no name is exempt from the rule.
        ex = catalog.executors.get(name)
        return (ex is not None
                and getattr(ex, "source", "") in ("synthesized", "imported"))

    def _stable_identity(name: str) -> str:
        """Tie-break with structural identity, never mutable file metadata."""
        ex = catalog.executors.get(name)
        if ex is None:
            return name
        if ex.contract_id:
            return ex.contract_id
        if ex.authoring_manifest_path is not None:
            return ex.authoring_manifest_path.as_posix()
        return ex.name

    # How long each refusable executor has been known to the lifecycle owner.
    # One it never recorded is entering now: the newest of all.
    born: dict[str, str] = {}
    try:
        from executor_aging import first_known
        born = first_known([name for name in affinities if _refusable(name)])
    except Exception as exc:  # noqa: BLE001 - the rule still holds, by identity alone
        log.warning("[loader] ages of the executors unavailable: %s", type(exc).__name__)

    def _newness(name: str) -> tuple:
        return (name not in born, born.get(name, ""), _stable_identity(name))

    def _pair(finding) -> tuple:
        return (finding.name, finding.other) if finding.kind == "overlap" else (finding.name,)

    def _yielding(finding) -> str | None:
        candidates = [n for n in _pair(finding) if _refusable(n)]
        return max(candidates, key=_newness) if candidates else None

    to_remove: dict[str, dict] = {}
    # The rule runs on every load. A breach between authored executors is
    # only reported here (the release refuses it), so a lexicon that cannot be
    # read stops the load only when a refusable executor is at stake.
    def _service(name: str) -> str | None:
        """The skill an imported executor comes from: its name ends with it."""
        ex = catalog.executors.get(name)
        if ex is None or getattr(ex, "source", "") != "imported":
            return None
        declared = str((getattr(ex, "provenance", None) or {}).get("skill_id") or "")
        binding = declared.strip().lower().replace("-", "_").replace(".", "_")
        if binding and name.endswith("_" + binding):
            return binding
        return name.rsplit("_", 1)[-1] if name.count("_") >= 2 else None

    providers = {name: service for name in affinities
                 if (service := _service(name))}
    try:
        breaches = affinity_integrity.findings(affinities, providers)
    except Exception as exc:  # noqa: BLE001 - see the comment above
        if any(_refusable(name) for name in affinities):
            raise
        log.warning("[loader] affinity rule not evaluated: %s", type(exc).__name__)
        breaches = []
    # Oldest yielding executor first: by the time a pair is judged, the fate
    # of its older member is settled, so nobody yields to an executor that is
    # itself refused (two went out where one was enough).
    breaches = sorted(
        breaches, key=lambda finding: ((loser := _yielding(finding)) is None,
                                       _newness(loser) if loser else ()))
    for finding in breaches:
        if any(name in to_remove for name in _pair(finding)):
            # That executor is already refused: without it the breach is gone.
            continue
        loser = _yielding(finding)
        subject = loser or finding.name
        other = finding.other if subject == finding.name else finding.name
        left, right = set(affinities.get(subject) or []), set(affinities.get(other) or [])
        entry = {
            "name": subject,
            "reason": "affinity_" + finding.kind,
            "overlapping_with": other,
            "jaccard": round(len(left & right) / len(left | right), 3) if left | right else 0.0,
            "shared_terms": list(finding.terms),
        }
        if loser is None:
            log.warning("[loader] authored executor breaks the affinity rule: %s",
                        entry)
            continue
        to_remove[loser] = entry

    rejected_local = list(to_remove.values())
    if to_remove:
        _apply_affinity_rejections(catalog, list(to_remove.items()))
    if to_remove and write_audit:
        import json as _json
        import time as _time
        audit_path = _affinity_audit_path()
        ts = _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime())
        # A refusal that persists is the same fact at every load: one line
        # per executor and rival within the window the changes page counts.
        since = _time.strftime(
            "%Y-%m-%dT%H:%M:%SZ",
            _time.gmtime(_time.time() - _AFFINITY_AUDIT_WINDOW_DAYS * 86400))
        recorded: set[tuple[str, str]] = set()
        try:
            for raw in audit_path.read_text(encoding="utf-8").splitlines():
                try:
                    seen = _json.loads(raw)
                except ValueError:
                    continue
                if isinstance(seen, dict) and str(seen.get("ts") or "") >= since:
                    recorded.add((str(seen.get("name")),
                                  str(seen.get("overlapping_with"))))
        except OSError:
            pass
        try:
            with audit_path.open("a", encoding="utf-8") as fh:
                for entry in rejected_local:
                    if (str(entry["name"]), str(entry["overlapping_with"])) in recorded:
                        continue
                    line = dict(entry)
                    line["ts"] = ts
                    fh.write(_json.dumps(line, ensure_ascii=False) + "\n")
        except OSError as ex:
            log.warning("[loader] affinity audit log write failed: %s", ex)
        log.info("[loader] %d executors refused by the affinity rule (RM-0010)",
                 len(to_remove))
    return rejected_local


def _gc_collisions(catalog: Catalog) -> None:
    """Sposta i synth marcati `rejected` per collision con handcrafted in
    `/tmp/metnos_synth_gc_<ts>/<name>/`. Non distruttivo: backup recoverable.

    Si limita ai rejected con motivo `name collision with handcrafted`
    (vedi `_load_dir_into_catalog`). Altri rejected (firma invalida,
    parse error, no code, ...) restano in place: la GC e' specifica per
    la collision-by-name.

    Idempotente: se la dir di destinazione esiste gia' (es. ts collision)
    aggiunge un suffisso. Tracciato in log a livello info per ogni move.
    """
    if not catalog.rejected:
        return
    import shutil as _shutil
    import time as _time
    gc_root = Path(f"/tmp/metnos_synth_gc_{int(_time.time())}")
    n_moved = 0
    for path_str, reason in catalog.rejected:
        if "name collision with handcrafted" not in reason:
            continue
        src = Path(path_str)
        if not src.exists() or not src.is_dir():
            continue
        # Solo synth (in SYNTHESIZED_EXECUTORS_DIR) — handcrafted non vanno mai mossi.
        try:
            src.relative_to(SYNTHESIZED_EXECUTORS_DIR)
        except ValueError:
            continue
        gc_root.mkdir(parents=True, exist_ok=True)
        dst = gc_root / src.name
        suffix = 1
        while dst.exists():
            dst = gc_root / f"{src.name}.{suffix}"
            suffix += 1
        try:
            _shutil.move(str(src), str(dst))
            log.info("[loader] GC synth %s → %s (collision)", src, dst)
            n_moved += 1
        except OSError as ex:
            log.warning("[loader] GC synth move failed %s: %s", src, ex)
    if n_moved:
        log.info("[loader] GC sweep terminata: %d synth in collisione spostati in %s",
                 n_moved, gc_root)


def _iter_executor_dirs(executors_dir: Path,
                        rejected: list[tuple[str, str]] | None = None):
    """Yield le subdir con `manifest.toml`. Visita 1 livello + caso speciale
    `skills/<skill>/<executor>/manifest.toml` (ADR 0123 + ADR 0160) e back-
    compat `_imports/<skill>/<executor>/manifest.toml` (legacy installazioni):
    gli executor importati da skill stanno 2 livelli sotto la base synth per
    separarli visivamente dai synth nativi del Synt."""
    for sub in sorted(executors_dir.iterdir()):
        if not sub.is_dir():
            continue
        if sub.name in ("skills", "_imports"):
            for skill_dir in sorted(sub.iterdir()):
                if not skill_dir.is_dir():
                    continue
                # ADR 0160: gate via skill_registry (enabled/disabled).
                try:
                    from skill_registry import is_skill_enabled as _isen
                    if not _isen(skill_dir.name):
                        continue
                except Exception as ex:
                    reason = f"skill_enable_gate_unavailable:{type(ex).__name__}:{ex}"
                    if rejected is not None:
                        rejected.append((str(skill_dir), reason))
                    log.warning("[loader] %s: %s", skill_dir, reason)
                    continue
                for ex_dir in sorted(skill_dir.iterdir()):
                    if ex_dir.is_dir() and (ex_dir / "manifest.toml").is_file():
                        yield ex_dir
            continue
        if (sub / "manifest.toml").is_file():
            yield sub


def _load_dir_into_catalog(executors_dir: Path, catalog: Catalog, verify: bool,
                           *, is_synthesized: bool = False,
                           current_lang: str = "it") -> None:
    for sub in _iter_executor_dirs(executors_dir, catalog.rejected):
        manifest_path = sub / "manifest.toml"
        if not manifest_path.exists():
            continue

        # parse manifest prima della verify per leggere il lifecycle
        try:
            manifest = tomllib.loads(manifest_path.read_text())
        except Exception as e:
            catalog.rejected.append((str(sub), f"toml parse error: {e}"))
            continue

        lifecycle = str(manifest.get("lifecycle", "active"))
        if lifecycle == "proposed":
            signed_by = "(proposed, no code yet)"
        elif verify:
            ok, info = verify_executor(sub)
            if not ok:
                catalog.rejected.append((str(sub), info.get("reason", "verify failed")))
                continue
            signed_by = info.get("signed_by", "?")
        else:
            signed_by = "(verify disabled)"
        _load_parsed_manifest_into_catalog(
            manifest,
            source_dir=sub,
            manifest_path=manifest_path,
            catalog=catalog,
            signed_by=signed_by,
            is_synthesized=is_synthesized,
            current_lang=current_lang,
        )


def _load_parsed_manifest_into_catalog(
    parsed,
    *,
    source_dir: Path,
    manifest_path: Path,
    catalog: Catalog,
    signed_by: str,
    is_synthesized: bool = False,
    current_lang: str = "it",
    in_process: bool = False,
    generation_id: str | None = None,
    contract_id: str | None = None,
    authoring_manifest_path: Path | None = None,
    reject_any_name_collision: bool = False,
    skill_enabled=None,
    emit_diagnostics: bool = True,
    evaluate_runtime_dormancy: bool = True,
) -> None:
    """Admit one already-authenticated manifest mapping into ``catalog``."""
    manifest = _thaw_manifest(parsed)
    sub = Path(source_dir)
    # The historical body uses ``continue`` for readable rejection branches.
    # A one-item loop preserves that linear flow without reopening any source.
    for _manifest_once in (None,):
        lifecycle = str(manifest.get("lifecycle", "active"))
        # Executor Standard v1: i legacy senza dichiarazione continuano a
        # caricarsi durante la migrazione. Chi dichiara conformita', invece,
        # deve provarla deterministicamente prima ancora della firma. Un draft
        # proposed usa il profilo candidate; ogni stato planner-visible usa il
        # profilo active completo.
        if manifest.get("executor_standard") is not None:
            try:
                from executor_standard import validate_for_lifecycle as _validate_standard
                _standard_findings = _validate_standard(
                    manifest,
                    require_declaration=True,
                )
            except Exception as e:
                catalog.rejected.append((str(sub), f"executor_standard_error:{e}"))
                continue
            if _standard_findings:
                _summary = "; ".join(
                    f"{finding.code}:{finding.message}"
                    for finding in _standard_findings[:5]
                )
                catalog.rejected.append((str(sub), f"executor_standard:{_summary}"))
                continue
        declared_code_files = manifest.get("code", {}).get("files", [])
        # proposed è solo metadato di triage: non può legare codice non
        # firmato. Appena compare codice, deve attraversare il normale gate.
        if lifecycle == "proposed":
            if declared_code_files:
                catalog.rejected.append((
                    str(sub), "proposed_executor_must_not_bind_code"))
                continue

        name = manifest.get("name", sub.name)
        # Collision detection: synth NON puo' shadow un handcrafted gia' caricato
        # (regressione 30/4/2026: synth list_dirs IMAP shadow handcrafted list_dirs FS).
        # Handcrafted vince per costruzione: il pool seed e' canonico, il synth
        # e' di crescita ma deve usare un nome che non collide. Stage 1 di synt
        # dovra' verificare il nome libero prima di proporlo.
        if name in catalog.executors and (
            reject_any_name_collision or is_synthesized
        ):
            if reject_any_name_collision:
                from manifest_inventory import ManifestBootstrapError

                raise ManifestBootstrapError(
                    "published_name_collision",
                    f"duplicate published executor name {name!r}",
                )
            detail = f"name collision with handcrafted '{name}' (synth ignored)"
            catalog.rejected.append((str(sub), detail))
            continue
        code_files = declared_code_files
        if not code_files and lifecycle != "proposed":
            catalog.rejected.append((str(sub), "no [code].files"))
            continue
        code_path = (sub / code_files[0]) if code_files else None
        try:
            _code_imports = _code_dependencies(
                (manifest.get("code") or {}).get("dependencies"), owner=name,
            )
        except ValueError as exc:
            catalog.rejected.append((str(sub), str(exc)))
            continue

        # Main entry check §7.3 (24/5/2026): ogni executor file deve avere
        # `if __name__ == "__main__":` per il dispatch stdin/stdout JSON
        # del subprocess `python <code_path>`. Senza, il subprocess esegue
        # il top-level import e esce con stdout vuoto → runtime emette
        # `non-JSON output: ''; stderr: ''` (bug live 25/5/2026 find_images_web).
        # Reject deterministico al boot §7.9: il catalog non espone executor
        # degeneri al PLANNER, evitando il loop di retry su error class
        # `non_json` o `unknown` non risolvibile dal dispatcher.
        if code_path is not None and lifecycle != "proposed" and not in_process:
            try:
                _code_text = code_path.read_text(encoding="utf-8")
                if '__name__ == "__main__"' not in _code_text \
                        and "__name__ == '__main__'" not in _code_text:
                    catalog.rejected.append((
                        str(sub),
                        f"missing main entry point in {code_path.name}: "
                        f"expected `if __name__ == \"__main__\":` for "
                        f"subprocess stdin/stdout JSON dispatch",
                    ))
                    continue
            except OSError as _e:
                catalog.rejected.append((
                    str(sub), f"cannot read code_path: {_e}",
                ))
                continue

        # ADR 0092 Phase 4 (5/5/2026): description multilingua come table
        # TOML. Schema atteso: `[description] it = "..." en = "..."`.
        # Schema legacy flat (`description = "..."`) → ValueError esplicito.
        # Pattern latest-wins simmetrico (the design guide §7.3): nessuna lingua
        # canonica IT-only.
        try:
            raw_desc = _resolve_lang_text(
                manifest.get("description", {}),
                where=f"{name}.description",
                current_lang=current_lang,
            )
        except ValueError as e:
            catalog.rejected.append((str(sub), str(e)))
            continue
        # affinity rimane lista flat IT+EN mista (decisione 5/5/2026, ADR 0092
        # Phase 4 §G: «Affinity tags non sono testo prompt, non vanno tradotti»).
        raw_affinity = list(manifest.get("affinity", []))

        # args.properties.<arg>.description risolto in-place per ogni arg.
        # Stesso schema (table TOML) e stesso fallback. Errore esplicito su
        # legacy flat per garantire convergenza dell'intero corpus.
        args_schema = manifest.get("args", {})
        if isinstance(args_schema, dict):
            props = args_schema.get("properties") or {}
            new_props = {}
            had_error = False
            for arg_name, arg_def in props.items():
                if not isinstance(arg_def, dict):
                    new_props[arg_name] = arg_def
                    continue
                arg_def_resolved = dict(arg_def)
                if "description" in arg_def_resolved:
                    try:
                        arg_def_resolved["description"] = _resolve_lang_text(
                            arg_def_resolved["description"],
                            where=f"{name}.args.properties.{arg_name}.description",
                            current_lang=current_lang,
                        )
                    except ValueError as e:
                        catalog.rejected.append((str(sub), str(e)))
                        had_error = True
                        break
                new_props[arg_name] = arg_def_resolved
            if had_error:
                continue
            args_schema = dict(args_schema)
            if props:
                args_schema["properties"] = new_props
            # ``from_step_alternatives`` is a signed source contract, not a
            # prompt hint.  Compile it once so planner, Validator and invoke
            # all reject an empty consumer consistently.
            from from_step_projection import normalize_from_step_contract
            args_schema = normalize_from_step_contract(args_schema)
            # §7.3 universale (25/5/2026): se requires_one_of menziona
            # `from_step` ma la property non e' in args.properties, il
            # tool_use protocol non espone from_step al LLM (anche se il
            # runtime lo accetta via resolve_from_step). Inietta property
            # virtuale cosi' il PLANNER vede l'opzione e puo' usarla.
            _rof = args_schema.get("requires_one_of") or []
            _needs_from_step = any(
                isinstance(g, list) and "from_step" in g for g in _rof
            )
            if _needs_from_step:
                _props = dict(args_schema.get("properties") or {})
                if "from_step" not in _props:
                    _props["from_step"] = {
                        "type": "integer",
                        "description": (
                            "Numero dello step precedente che ha prodotto "
                            "le entries da consumare (§4.1). Alternativo a "
                            "paths/urls quando le entries vengono da uno "
                            "step producer (find_*, list_*, get_*, read_*)."
                        ),
                        "minimum": 1,
                    }
                    args_schema["properties"] = _props

        # Dormancy check (ADR 15/5/2026): executor importato da skill
        # ma senza credenziali → dormant=True, filtrato dal pool top-K.
        _dormant, _dormant_reason = False, ""
        if evaluate_runtime_dormancy:
            try:
                from skill_credentials import compute_dormancy as _compute_dormancy
                _dormant, _dormant_reason = _compute_dormancy(
                    manifest.get("provenance") or {}
                )
            except Exception:
                _dormant, _dormant_reason = False, ""

        # Gating SKILL first-party (asse 2 rilascio pubblico): se l'executor
        # appartiene a una skill-capacità DISABILITATA dall'utente, dormant →
        # escluso dal pool del planner. Default auto_enable=True → is_skill_enabled
        # True → nessun effetto (ambiente in esercizio INVARIATO); il gating
        # nasconde solo ciò che l'utente disattiva (skill_enabled.json). §7.3.
        if not _dormant:
            try:
                from skills_catalog import skill_for_executor as _sfe
                _fp_skill = _sfe(name)
            except Exception as ex:
                _fp_skill = ""
                # Gli import third-party non diventano attivi se la loro
                # classificazione di skill è indisponibile.
                if manifest.get("provenance"):
                    _dormant = True
                    _dormant_reason = (
                        f"skill_catalog_unavailable:{type(ex).__name__}")
                if emit_diagnostics:
                    log.warning(
                        "[loader] skill catalog lookup failed for %s: %s",
                        name, ex,
                    )
            if not _dormant and _fp_skill and _fp_skill != "core":
                try:
                    enabled = skill_enabled
                    if enabled is None:
                        from skill_registry import is_skill_enabled as enabled
                    if not enabled(_fp_skill):
                        _dormant = True
                        _dormant_reason = f"skill_disabled:{_fp_skill}"
                except Exception as ex:
                    _dormant = True
                    _dormant_reason = (
                        f"skill_enable_gate_unavailable:{type(ex).__name__}")
                    if emit_diagnostics:
                        log.warning(
                            "[loader] skill enable lookup failed for %s: %s",
                            name, ex,
                        )

        # Sandbox profile dichiarativo (mini-version 17/5/2026):
        # legge [sandbox] dal manifest senza enforcement. Default vuoto
        # = comportamento attuale (sandbox bubblewrap globale).
        sandbox_profile = manifest.get("sandbox") or {}
        if not isinstance(sandbox_profile, dict):
            sandbox_profile = {}
        # Provenance: soltanto gli import third-party hanno [provenance]
        # (ADR 0123). I builtin handcrafted, incluso GitHub, lasciano il dict
        # vuoto e dichiarano separatamente ``origin = "handcrafted"``.
        provenance = manifest.get("provenance") or {}
        if not isinstance(provenance, dict):
            provenance = {}
        # Placement remoto (ADR 0034): [placement] scope/targets/class.
        _placement = manifest.get("placement") or {}
        if not isinstance(_placement, dict):
            _placement = {}

        # Planning complexity hint (19/5/2026): [planning] complexity = "low|medium|high".
        # Vuoto = fallback automatico in agent_runtime su verbo del name.
        _planning = manifest.get("planning") or {}
        if not isinstance(_planning, dict):
            catalog.rejected.append((str(sub), "invalid_planning"))
            continue
        _complexity = (_planning.get("complexity") or "").strip().lower()
        if _complexity not in ("low", "medium", "high", ""):
            _complexity = ""  # invalid → fallback automatico
        _companions_raw = _planning.get("companions") or []
        if (not isinstance(_companions_raw, list)
                or any(not isinstance(value, str) or not value.strip()
                       for value in _companions_raw)):
            catalog.rejected.append((
                str(sub), "invalid_planning_companions"))
            continue
        _companions = list(dict.fromkeys(
            value.strip() for value in _companions_raw))
        _object_aliases_raw = _planning.get("object_aliases") or []
        try:
            from vocab import OBJECTS as _CANONICAL_OBJECTS
        except Exception:
            _CANONICAL_OBJECTS = ()
        if (not isinstance(_object_aliases_raw, list)
                or any(not isinstance(value, str) or not value.strip()
                       or value.strip() not in _CANONICAL_OBJECTS
                       for value in _object_aliases_raw)):
            catalog.rejected.append((
                str(sub), "invalid_planning_object_aliases"))
            continue
        _object_aliases = list(dict.fromkeys(
            value.strip() for value in _object_aliases_raw))

        try:
            _managed = _managed_dependencies(
                manifest.get("managed_dependencies"))
            _prerequisites = normalize_prerequisites(
                manifest.get("prerequisites"), owner=name)
            _lre_plan = normalize_lre_plan(manifest.get("lre_plan"))
        except ValueError as exc:
            catalog.rejected.append((str(sub), str(exc)))
            continue

        # Piattaforme device supportate (W3.2, §16.3): assente = ["linux"]
        # default onesto (tutto il parco e' nato POSIX, §16.0 the design guide);
        # presente = lista non vuota di valori ammessi, altrimenti REJECT —
        # mai un default silenzioso su un valore malformato (§2.8).
        _platforms_raw = manifest.get("platforms")
        if _platforms_raw is None:
            _platforms = ["linux"]
        elif (isinstance(_platforms_raw, list) and _platforms_raw
              and all(isinstance(x, str) and x in ALLOWED_PLATFORMS
                      for x in _platforms_raw)):
            _platforms = list(_platforms_raw)
        else:
            catalog.rejected.append((str(sub), "invalid_platforms"))
            continue

        ex = Executor(
            name=name,
            version=manifest.get("version", "0.0.0"),
            description=raw_desc,
            affinity=raw_affinity,
            args_schema=args_schema,
            capabilities=_normalize_capabilities(manifest.get("capabilities")),
            tests=list(manifest.get("tests", [])),
            code_path=code_path,
            manifest_path=manifest_path,
            signed_by=signed_by,
            revertible=bool(manifest.get("revertible", False)),
            lifecycle=lifecycle,
            superseded_by=manifest.get("superseded_by"),
            reverse_pattern=manifest.get("reverse_pattern"),
            deprecated_at=manifest.get("deprecated_at"),
            deprecation_ttl_hours=int(manifest.get("deprecation_ttl_hours", 24)),
            timeout_s=int(manifest.get("timeout_s", 30)),
            dormant=_dormant,
            dormant_reason=_dormant_reason,
            sandbox_profile=sandbox_profile,
            provenance=provenance,
            placement=_placement,
            filesystem=dict(manifest.get("filesystem") or {}),
            filesystem_search=dict(manifest.get("filesystem_search") or {}),
            filesystem_server=dict(manifest.get("filesystem_server") or {}),
            undo=dict(manifest.get("undo") or {})
            if isinstance(manifest.get("undo"), dict) else {},
            complexity=_complexity,
            planning_companions=_companions,
            planning_object_aliases=_object_aliases,
            platforms=_platforms,
            digest=str((manifest.get("code") or {}).get("digest") or ""),
            code_files=tuple(code_files),
            code_dependencies=_code_imports,
            generation_id=generation_id,
            contract_id=contract_id,
            authoring_manifest_path=authoring_manifest_path,
            executor_standard=str(manifest.get("executor_standard") or ""),
            standard_state=_standard_state(
                manifest.get("executor_standard"), lifecycle),
            membership=_membership_kind(manifest, builtin=in_process),
            source=_source_kind(
                manifest, synthesized=is_synthesized, builtin=in_process,
            ),
            intelligence=_intelligence_kind(manifest),
            transport=_transport_kind(manifest, in_process=in_process),
            output_schema=_declared_output_schema(manifest),
            retained_path_field=_retained_path_field(manifest),
            execution_policy=_execution_policy(manifest),
            execution_policy_declared=isinstance(manifest.get("execution"), dict),
            presentation=_normalize_presentation(manifest),
            managed_dependencies=_managed,
            prerequisites=_prerequisites,
            lre_plan=_lre_plan,
        )
        catalog.executors[name] = ex


def _load_store_into_catalog(
    catalog: Catalog,
    *,
    include_synth: bool,
    current_lang: str,
    inventory=None,
    trusted_publics: tuple | None = None,
    expected_revision_ids: Mapping[str, str] | None = None,
    skill_enabled=None,
    emit_diagnostics: bool = True,
    evaluate_runtime_dormancy: bool = True,
) -> None:
    """Load only bound, generation-verified contracts after cutover."""
    if inventory is None:
        inventory = inventory_manifests()
    if inventory.problems:
        from manifest_inventory import ManifestBootstrapError

        detail = "; ".join(
            f"{problem.code}:{problem.path}:{problem.detail}"
            for problem in inventory.problems[:12]
        )
        raise ManifestBootstrapError(
            "store_inventory_invalid", detail,
            inventory_diagnostics=tuple(
                (problem.code, problem.cause_code, problem.os_errno)
                for problem in inventory.problems[:12]
            ),
        )

    if trusted_publics is None:
        try:
            trusted = tuple(list_trusted_publics())
        except Exception as exc:
            catalog.rejected.append(("contract-publications", f"trusted_keys:{exc}"))
            return
    else:
        trusted = trusted_publics
    from contract_store import ACTIVE_RELATIVE, ContractStoreError, current_manifest

    marker = _C.PATH_USER_STATE / ACTIVE_RELATIVE
    if emit_diagnostics and not os.path.lexists(os.fspath(marker)):
        log.warning(
            "[loader] contract publication root is active without marker; "
            "maintenance must restore contract-publications.ACTIVE",
        )

    resolved: list[tuple[object, object]] = []
    for ref in inventory.manifests:
        if ref.status is not ManifestStatus.ADMITTED:
            continue
        try:
            snapshot = current_manifest(ref, trusted_publics=trusted)
        except ContractStoreError as exc:
            catalog.rejected.append((
                str(ref.manifest_path),
                f"{exc.code}: {exc.detail}",
            ))
            continue
        except Exception as exc:
            catalog.rejected.append((
                str(ref.manifest_path),
                f"contract_snapshot_error:{type(exc).__name__}:{exc}",
            ))
            continue
        expected_revision = (
            expected_revision_ids or {}
        ).get(str(ref.contract_id))
        if (
            expected_revision is not None
            and snapshot.generation_id != expected_revision
        ):
            from manifest_inventory import ManifestBootstrapError

            raise ManifestBootstrapError(
                "store_snapshot_changed",
                f"{ref.contract_id}: expected={expected_revision} "
                f"loaded={snapshot.generation_id}",
            )
        resolved.append((ref, snapshot))

    # Name uniqueness is a property of the complete authenticated candidate,
    # not an insertion-order preference.  Check it before admitting any row so
    # a manually corrupted policy can never yield a partial "first wins"
    # catalog.  Authenticated tombstones were rejected above and contribute no
    # live name.
    live_names = []
    for ref, snapshot in resolved:
        name = snapshot.parsed.get("name")
        if not isinstance(name, str) or not name.strip():
            from manifest_inventory import ManifestBootstrapError

            raise ManifestBootstrapError(
                "published_name_invalid", str(ref.contract_id),
            )
        live_names.append((ref.contract_id, name))
    collisions = manifest_name_collisions(live_names)
    if collisions:
        from manifest_inventory import ManifestBootstrapError

        detail = "; ".join(
            f"{name}=[{','.join(contract_ids)}]"
            for name, contract_ids in collisions[:8]
        )
        raise ManifestBootstrapError("published_name_collision", detail)

    for ref, snapshot in resolved:
        if not include_synth and ref.origin in _STORE_SYNTHESIZED_ORIGINS:
            continue
        _load_parsed_manifest_into_catalog(
            snapshot.parsed,
            source_dir=snapshot.source_manifest_dir,
            manifest_path=_published_manifest_path(
                ref, str(snapshot.generation_id),
            ),
            catalog=catalog,
            signed_by=snapshot.signed_by,
            is_synthesized=ref.origin in _STORE_SYNTHESIZED_ORIGINS,
            current_lang=current_lang,
            in_process=ref.origin is ManifestOrigin.BUILTIN,
            generation_id=snapshot.generation_id,
            contract_id=str(ref.contract_id),
            authoring_manifest_path=ref.manifest_path,
            reject_any_name_collision=True,
            skill_enabled=skill_enabled,
            emit_diagnostics=emit_diagnostics,
            evaluate_runtime_dormancy=evaluate_runtime_dormancy,
        )


# --- Visibility filter -----------------------------------------------------

VISIBILITY_COMPOSER = "composer"  # default: solo lifecycle == 'active'
VISIBILITY_SYNT     = "synt"      # active + indice compatto dei deprecated
VISIBILITY_ALL      = "all"       # tutto, anche deprecated/archived (undo, audit)


def filter_for_visibility(catalog: "Catalog", visibility: str = VISIBILITY_COMPOSER) -> "Catalog":
    """Ritorna un nuovo Catalog filtrato per visibility (5 stati lifecycle).

    composer: solo `active`. Esclusione procedurale dei non-active.
    synt:     `active` + `proposed` + `synthesized` (manifest pieni, sono
              target di lavoro per il sintetizzatore).
    all:      include tutto, anche deprecated/archived. Per undo storici e audit.
    """
    out = Catalog(rejected=list(catalog.rejected))
    for name, ex in catalog.executors.items():
        if visibility == VISIBILITY_ALL:
            out.executors[name] = ex
            continue
        if visibility == VISIBILITY_SYNT:
            if ex.lifecycle in ("active", "proposed", "synthesized"):
                out.executors[name] = ex
            continue
        # default: composer
        if ex.lifecycle == "active":
            out.executors[name] = ex
    return out


def main():
    """CLI: dump del catalogo per ispezione."""
    catalog = load_catalog()
    print(f"Caricati {len(catalog)} executor; {len(catalog.rejected)} rifiutati.\n")
    for ex in catalog:
        caps = ", ".join(c.get("name", "?") for c in ex.capabilities)
        print(f"  {ex.name:14s} v{ex.version}  caps=[{caps}]  signed_by={ex.signed_by}")
        print(f"                 affinity: {', '.join(ex.affinity[:6])}{'...' if len(ex.affinity) > 6 else ''}")
    if catalog.rejected:
        print("\nRifiutati:")
        for path, reason in catalog.rejected:
            print(f"  {path}: {reason}")


if __name__ == "__main__":
    main()
