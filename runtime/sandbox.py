"""sandbox.py — sandbox bubblewrap per gli executor (Metnos v1.1).

Sostituisce la pseudo-sandbox del POC (filtro path/host nel runtime) con un
isolamento reale tramite Bubblewrap. Se la sandbox OS e' disabilitata o non
disponibile, ogni executor ordinario fallisce chiuso; la sola eccezione e' il
broker undo vincolato a identita', metadati e digest esatti.

Filosofia (cap. 6 Architettura, strato 3):
- Niente <code>subprocess.run</code> diretto al codice dell'executor: si
  passa sempre da `wrap_command()`.
- I flag derivati dal manifest dell'executor (capabilities + hint).
- Tre profili candidati (readonly / supervised / full) corrispondenti ai
  tre livelli di autonomia del cap. 12. Per MVP, si deriva tutto dal
  manifest; i profili separati arriveranno con `policy.html` v1.1.

Limiti v1.1:
- Niente landlock (richiede kernel >= 5.13 e syscalls); rinviato.
- Niente Docker namespace (rinviato per casi che richiedono isolamento
  ancora piu' severo).
- Niente seccomp custom: si usa il default di bwrap.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import sys
import sysconfig
from contextlib import ExitStack, contextmanager
from pathlib import Path


class SandboxUnavailableError(RuntimeError):
    """Executor code cannot run without the required OS sandbox."""


class ReadMountUnavailable(OSError):
    """An authorized directory could not be pinned without following links."""


_TRUSTED_UNDO_BROKER_DIGEST_V1 = (
    "sha256:1167d580bd11de649ea56c3c84bf0b69f5e4c244112cdbcbab1610a439eca8b4"
)
_PROJECTED_TRUST_ROOT_V1 = Path("/.metnos-admission-v1")
# Appended after every filesystem operation of an executor sandbox: what no
# bind shows cannot be written (see ``wrap_command``).
SANDBOX_ROOT_READ_ONLY = ("--remount-ro", "/")
_FILESYSTEM_HOST_PRIVATE_PATHS = (
    (Path("/run/metnos-filesystem-host"), True),
    (Path("/var/lib/metnos-filesystem-host"), True),
    (Path("/etc/metnos/filesystem-host.json"), False),
    # Where the administration service brings the person's decision on a
    # generated tool (ADR 0240): never reachable by the tools themselves.
    (Path("/run/metnos-synth-decision"), True),
)


def server_reserved_read_roots() -> tuple[Path, ...]:
    return tuple(map(Path, ("/boot", "/dev", "/etc", "/proc", "/root", "/run", "/sys", "/usr"))) + (
        _PROJECTED_TRUST_ROOT_V1, *(path for path, _ in _FILESYSTEM_HOST_PRIVATE_PATHS),
    )


@contextmanager
def granted_read_mounts(roots):
    """Give Bubblewrap stable directory descriptors for whole read grants."""
    from filesystem_io import parent

    with ExitStack() as stack:
        mounts = []
        for root in roots:
            try:
                with parent(str(root), internal=True) as (parent_fd, name):
                    fd = os.open(name, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                                 dir_fd=parent_fd)
            except OSError as exc:
                raise ReadMountUnavailable(str(root)) from exc
            stack.callback(os.close, fd)
            mounts.append((fd, root))
        yield mounts


def _filesystem_host_masks(bind_args: list[str]) -> list[str]:
    """Hide administrative endpoints, including aliases exposed by any bind.

    Read-only mounts still permit connections to UNIX sockets. Apply these
    masks after every capability, skill and runtime bind, never at the caller.
    """
    # An uninstalled helper has no authority to hide. In particular, trying
    # to create its absent configuration file beneath the read-only /etc bind
    # would prevent unrelated executors from starting on fresh installations.
    private_paths = tuple((path, directory) for path, directory in
                          _FILESYSTEM_HOST_PRIVATE_PATHS if path.exists())
    masks = dict(private_paths)
    for index, option in enumerate(bind_args):
        if option not in {"--bind", "--ro-bind"}:
            continue
        source, destination = Path(bind_args[index + 1]), Path(bind_args[index + 2])
        try:
            resolved = source.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise SandboxUnavailableError("cannot resolve filesystem projection") from exc
        for protected, directory in private_paths:
            if resolved == protected:
                masks[destination] = directory
            elif directory and protected in resolved.parents:
                masks[destination] = resolved.is_dir()
            elif resolved in protected.parents:
                masks[destination / protected.relative_to(resolved)] = directory
    args = []
    # Parent masks subsume descendants, which may no longer exist afterwards.
    selected = []
    for destination, directory in sorted(masks.items(), key=lambda item: len(item[0].parts)):
        if any(parent in destination.parents for parent in selected):
            continue
        if directory:
            args += ["--tmpfs", str(destination), "--remount-ro", str(destination)]
            selected.append(destination)
        else:
            args += ["--ro-bind", "/dev/null", str(destination)]
    return args


def _private_configuration() -> tuple[Path | None, Path | None, frozenset[Path]]:
    """Configuration root, the key no executor may see, and the vault secrets.

    The vault key and the credential directory are visible only through a
    bind that names exactly that path (the credentials capability, the mail
    account selection); a grant of the whole root does not include them.
    """
    try:
        import config as _C
        import credentials as _credentials
    except ImportError:
        return None, None, frozenset()
    return (Path(_C.PATH_USER_CONFIG), Path(_credentials.ADMIN_KEY_PATH),
            frozenset({Path(_credentials.VAULT_KEY_PATH),
                       Path(_credentials.CRED_DIR)}))


def _private_state() -> Path | None:
    """The service's state root: stores, sessions and logs, never a person's
    files. Only a managed resource or a bind naming a path inside it shows a
    part of it to an executor."""
    try:
        import config as _C
    except ImportError:
        return None
    return Path(_C.PATH_USER_STATE)


def private_roots() -> tuple[Path, ...]:
    """The roots no path argument may open, resolved; missing ones left out."""
    roots = [_private_configuration()[0], _private_state()]
    return tuple(path for path in map(_resolved, (root for root in roots if root is not None))
                 if path is not None)


def inside_private_root(path, *, roots: tuple[Path, ...] | None = None) -> bool:
    """Resolve each path against the roots of the current check."""
    try:
        resolved = Path(path).resolve()
    except (OSError, RuntimeError):
        return False
    if roots is None:
        roots = private_roots()
    return any(resolved == root or root in resolved.parents for root in roots)


def _resolved(value) -> Path | None:
    try:
        return Path(value).resolve(strict=True)
    except (OSError, RuntimeError):
        return None


def _mask_private_configuration(args: list[str]) -> list[str]:
    """Keep the service's own configuration out of broad filesystem binds.

    A hint such as ``~/**`` grants the person's files, not the configuration
    root that lives beside them (admin key, credential vault, tokens). After
    every bind whose source contains that root, the root becomes an empty
    read-only tmpfs and only the binds naming a path inside it are restored.
    A grant of the root itself restores its entries except the vault secrets.
    The HTTP admin key is never bound, whatever a manifest declares (RM-0009
    FS-B): a secret is absent in the sandbox, never an empty placeholder.
    """
    root, admin_key, vault_secrets = _private_configuration()
    root = _resolved(root) if root is not None else None
    if root is not None:
        args = _mask_private_root(
            args, root, admin_key=_resolved(admin_key), read_only=True,
            secrets={path for path in map(_resolved, vault_secrets) if path is not None})
    state = _private_state()
    state = _resolved(state) if state is not None else None
    if state is not None:
        # Left writable, as for an executor without a broad grant: stores that
        # must not be invented refuse to be created in a sandbox themselves.
        args = _mask_private_root(args, state, admin_key=None, secrets=set(),
                                  read_only=False)
    return args


def _mask_private_root(args: list[str], root: Path, *, admin_key: Path | None,
                       secrets: set[Path], read_only: bool) -> list[str]:
    """Cover ``root`` after every bind that contains it; see the caller."""

    def entries(option: str, mask: Path) -> list[str]:
        """The root's own entries, without the admin key and vault secrets."""
        found: list[str] = []
        for child in sorted(root.iterdir()):
            entry = _resolved(child)
            if entry is None or entry == admin_key or entry in secrets:
                continue
            found += [option, str(child), str(mask / child.name)]
        return found

    out: list[str] = []
    hidden: list[Path] = []
    earlier: list[tuple[str, str, str, Path]] = []
    index = 0
    while index < len(args):
        if not (args[index] in {"--bind", "--ro-bind"} and index + 2 < len(args)):
            out.append(args[index])
            index += 1
            continue
        option, source, destination = args[index:index + 3]
        index += 3
        origin = _resolved(source)
        if origin is None:
            out += [option, source, destination]
            continue
        if admin_key is not None and origin == admin_key:
            continue
        covers = origin == root or origin in root.parents
        if not covers:
            out += [option, source, destination]
            earlier.append((option, source, destination, origin))
            continue
        mask = Path(destination) / root.relative_to(origin)
        if mask not in hidden:
            hidden.append(mask)
        if origin != root:
            out += [option, source, destination]
        out += ["--tmpfs", str(mask)]
        # Binds made before this one inside the root were covered by it; they
        # come back in their original order, so a later bind still prevails.
        for previous_option, previous_source, previous_destination, previous in earlier:
            inner = Path(previous_destination)
            if previous == root and inner == mask:
                out += entries(previous_option, mask)
            elif mask in inner.parents:
                out += [previous_option, previous_source, previous_destination]
        if origin == root:
            out += entries(option, mask)
        earlier.append((option, source, destination, origin))
    if read_only:
        for mask in hidden:
            out += ["--remount-ro", str(mask)]
    return out


def requires_os_sandbox(executor) -> bool:
    """Every ordinary executor subprocess has no naked fallback.

    ``wrap_command`` handles the one exact undo-broker exception before this
    predicate. Provenance is not a confinement boundary: a later Birth
    revision of a builtin must not become naked merely because its historical
    membership remains ``builtin``.
    """
    return True

# --- detection -------------------------------------------------------------

def bwrap_available() -> bool:
    """True se `bwrap` e' nel PATH e funziona. Cached al primo accesso."""
    return shutil.which("bwrap") is not None


def sandbox_disabled() -> bool:
    """True se l'utente ha disabilitato esplicitamente la sandbox via env.

    E' un interruttore diagnostico fail-closed: non abilita l'esecuzione
    diretta degli executor ordinari.
    """
    return os.environ.get("METNOS_SANDBOX", "").lower() in ("0", "off", "no", "false")


# --- helpers ---------------------------------------------------------------

def _expand_hints_to_paths(hints: list[str]) -> list[Path]:
    """Da glob-like hint (es. '~/notes/**', '/tmp/**') agli ancestor effettivi.

    Per il bind, prendiamo l'ancestor della radice del glob (es. '~/notes').
    Bwrap montera' l'intera radice, non solo i file matching.
    """
    out: list[Path] = []
    seen: set[str] = set()
    for h in hints or []:
        if not isinstance(h, str):
            continue
        # Tronca al primo segmento glob
        for sep in ("/**", "/*", "**"):
            idx = h.find(sep)
            if idx > 0:
                h = h[:idx]
                break
        h = os.path.expanduser(h)
        if not h.startswith("/"):
            continue
        if h in seen:
            continue
        seen.add(h)
        out.append(Path(h))
    return out


def _capability_kind(cap: dict | str) -> str:
    """Estrae la famiglia da entrambe le notazioni storiche ``.`` e ``:``."""
    if isinstance(cap, dict):
        name = cap.get("name", "")
    else:
        name = cap or ""
    positions = [pos for pos in (name.find(":"), name.find(".")) if pos >= 0]
    return name[:min(positions)] if positions else name


def _capability_mode(cap: dict | str) -> str:
    """Estrae la modalita' della capability: read|write|http|exec|...

    fs:read   -> read
    fs:write  -> write
    network:http -> http
    code:exec -> exec
    """
    if isinstance(cap, dict):
        name = cap.get("name", "")
    else:
        name = cap or ""
    positions = [pos for pos in (name.find(":"), name.find(".")) if pos >= 0]
    return name[min(positions) + 1:] if positions else ""


def _managed_local_resource_paths(hints: list[str], *, writable: bool) -> list[Path]:
    """Risolve hint semantici `<resource>:local` in storage canonico.

    Le capability `metnos:read/write/create` non sono path filesystem grezzi:
    dichiarano una risorsa amministrata da Metnos. Il resolver centralizza la
    traduzione, così gli executor non devono conoscere i bind bubblewrap.
    """
    try:
        import config as _C
        # Each semantic resource expands to an explicit closed set of paths.
        # The profile view intentionally groups two read-only SQLite stores;
        # it never grants the surrounding data directory or a credential vault.
        resources = {
            "spreadsheet": ((Path(_C.PATH_USER_DATA) / "spreadsheets",), True),
            "persons_registry": ((Path(_C.PATH_USER_DATA) / "persons.sqlite",), True),
            "identity_profile": ((
                Path(_C.PATH_USER_DATA) / "persons.sqlite",
                Path(_C.PATH_USER_DATA) / "users.db",
            ), False),
            "introvertiva_proposals": ((
                Path(_C.PATH_AUDIT),
                Path(_C.PATH_USER_STATE) / "proposals_state.db",
            ), False),
            # Cache tecnica: un sottoalbero dedicato, mai l'intera cache
            # dell'account di servizio. La correttezza dell'executor non deve
            # dipenderne e ogni corpus/utente resta separato nel DB applicativo.
            "file_hash_cache": ((
                Path(_C.PATH_USER_CACHE) / "file_hashes",
            ), True),
            # Rebuildable derivatives only; source photos and the persons
            # registry remain outside this grant. Honour the configured
            # actor/test index root, never a second service-home fallback.
            "image_index": ((Path(_C.PATH_INDEX_IMAGE),), True),
            # Exact provider configuration, read-only. Never expose the
            # credential vault, its master key, or the parent config tree.
            "geo_provider_config": ((
                Path(_C.PATH_USER_CONFIG) / "google_maps.env",
            ), False),
        }
        # The safety-signature store is granted as its own directory, so the
        # sidecar files of its write-ahead log are the ones the service uses.
        # Settled only when asked for: every other executor never opens it.
        if any(isinstance(hint, str) and hint == "safety_signatures:local"
               for hint in hints or []):
            from safety.storage import store_directory
            resources["safety_signatures"] = ((store_directory(),), True)
    except Exception:
        return []
    out: list[Path] = []
    for hint in hints or []:
        if not isinstance(hint, str) or not hint.endswith(":local"):
            continue
        resource = hint.split(":", 1)[0]
        spec = resources.get(resource)
        if spec is None:
            continue
        paths, allows_write = spec
        if writable and not allows_write:
            continue
        candidates: list[Path] = []
        for path in paths:
            if writable:
                try:
                    target_dir = path.parent if path.suffix else path
                    target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                except OSError:
                    continue
            candidates.append(path)
            # A read-only SQLite connection may need already-existing WAL/SHM
            # sidecars. Bind exact files, never PATH_USER_DATA itself.
            if not writable and path.suffix in {".db", ".sqlite"}:
                candidates.extend([
                    path.with_name(path.name + "-wal"),
                    path.with_name(path.name + "-shm"),
                ])
        for candidate in candidates:
            if candidate.exists() and candidate not in out:
                out.append(candidate)
    return out


def _index_resource_paths(hints: list[str]) -> list[Path]:
    """Resolve a closed semantic index hint to its canonical storage.

    An index capability is not a free-form filesystem path.  In particular,
    ``image`` exposes only the image-index subtree and honours
    ``METNOS_INDEX_ROOT`` through ``config.PATH_INDEX_IMAGE``; an unknown or
    historical path-like hint grants nothing.
    """
    try:
        import config as _C
    except Exception:
        return []
    resources = {
        "image": Path(_C.PATH_INDEX_IMAGE),
    }
    out: list[Path] = []
    for hint in hints or []:
        if not isinstance(hint, str):
            continue
        path = resources.get(hint)
        if path is not None and path.exists() and path not in out:
            out.append(path)
    return out


def relative_path_root(args=None) -> Path:
    """What a path without a root means, for every executor on this server:
    the working folder of the person the invocation was authenticated for
    (`person_files`), never the directory the service runs from nor its data
    directory. One tool resolved the same folder in the installed program and
    another in the data directory (turns ef88bd2e and d9599fbe, 11/11/2026),
    and the data directory showed the service's own files (13/11/2026). The
    child starts in this folder and the grants are computed against it.
    """
    import person_files
    return person_files.for_args(args)


def _filesystem_argument_extras(
        executor, args, *, capability_name: str) -> list[Path]:
    """Resolve exact existing paths named by signed ``arg:<name>`` hints."""
    from capabilities import effective_capabilities

    invocation = args if isinstance(args, dict) else {}
    effective = effective_capabilities(
        getattr(executor, "capabilities", None) or [],
        getattr(executor, "args_schema", None) or {},
        invocation,
    )
    selected: list[Path] = []
    seen: set[str] = set()
    roots: tuple[Path, ...] | None = None
    for capability in effective:
        if capability.get("name") != capability_name:
            continue
        for hint in capability.get("hint", []) or []:
            if not isinstance(hint, str) or not hint.startswith("arg:"):
                continue
            arg_name = hint[4:]
            if not arg_name or ":" in arg_name:
                continue
            schema = ((getattr(executor, "args_schema", None) or {})
                      .get("properties", {}).get(arg_name, {}))
            is_string = schema.get("type") == "string"
            is_string_array = (
                schema.get("type") == "array"
                and isinstance(schema.get("items"), dict)
                and schema["items"].get("type") == "string")
            if not (is_string or is_string_array):
                continue
            raw = invocation.get(arg_name)
            if ((is_string and not isinstance(raw, str))
                    or (is_string_array and (
                        not isinstance(raw, list)
                        or not all(isinstance(item, str) for item in raw)))):
                continue
            values = raw if isinstance(raw, list) else [raw]
            for value in values:
                if not isinstance(value, str) or not value.strip():
                    continue
                path = Path(os.path.expanduser(value))
                if not path.is_absolute():
                    path = relative_path_root(invocation) / path
                if capability_name == "fs:read" and not path.exists():
                    try:
                        from path_alias import resolve_path_with_alias
                        resolved, _note = resolve_path_with_alias(value)
                    except (ImportError, OSError, RuntimeError, ValueError):
                        continue
                    if not resolved.exists():
                        continue
                    path = resolved
                elif capability_name == "fs:write":
                    try:
                        current = Path(path.absolute().anchor)
                        for part in path.absolute().parts[1:]:
                            current /= part
                            if current.is_symlink():
                                raise ValueError("symlink write authority")
                        path = path.resolve(strict=True)
                    except (OSError, RuntimeError, ValueError):
                        continue
                # A path argument is the person's word, never a grant of the
                # service's own configuration or state.
                if roots is None:
                    roots = private_roots()
                if inside_private_root(path, roots=roots):
                    continue
                key = str(path)
                if key in seen:
                    continue
                seen.add(key)
                selected.append(path)
    return selected


def filesystem_extras(executor, args) -> list[Path]:
    """Resolve signed ``fs:read`` hints of the form ``arg:<name>``."""
    return _filesystem_argument_extras(
        executor, args, capability_name="fs:read")


def filesystem_write_extras(executor, args) -> list[Path]:
    """Resolve typed dynamic write roots without granting their parents."""
    return _filesystem_argument_extras(
        executor, args, capability_name="fs:write")


def resolve_filesystem_read_args(executor, args) -> dict:
    """Resolve signed local read-path arguments before sandbox execution.

    Plans deliberately retain the user's logical path (for example
    ``Immagini``), so cached plans stay independent from the machine on which
    they run.  Once placement has selected this server, however, the executor
    and its bubblewrap grant must refer to the *same* concrete path.  Resolving
    only while building the grant left the raw logical value in the child;
    this broke executors whose sandbox did not also expose the alias roots.

    The transformation is capability-driven: only arguments named by a signed
    ``fs:read`` hint of the form ``arg:<name>`` are considered.  Unknown,
    missing, globbed, or non-existing values are left unchanged so the
    executor can report its normal, precise error.  Existing logical symlinks
    are preserved so equivalent requests share the same executor cache; the
    exact logical object is also the one mounted read-only.
    """
    from capabilities import effective_capabilities

    if not isinstance(args, dict):
        return args
    out = dict(args)
    effective = effective_capabilities(
        getattr(executor, "capabilities", None) or [],
        getattr(executor, "args_schema", None) or {},
        out,
    )
    image_index_consumer = any(
        capability.get("name") == "index:read" and "image" in capability.get("hint", [])
        for capability in effective
    )
    for capability in effective:
        if capability.get("name") != "fs:read":
            continue
        for hint in capability.get("hint", []) or []:
            if not isinstance(hint, str) or not hint.startswith("arg:"):
                continue
            arg_name = hint[4:]
            if not arg_name or ":" in arg_name or arg_name not in out:
                continue
            raw = out[arg_name]
            values = raw if isinstance(raw, list) else [raw]
            resolved_values = []
            changed = False
            for value in values:
                if (not isinstance(value, str) or not value.strip()
                        or any(char in value for char in "*?[]")
                        or "${" in value or "{{" in value):
                    resolved_values.append(value)
                    continue
                try:
                    from path_alias import resolve_path_with_alias
                    # Preserve the workspace's logical spelling when it
                    # already exists (including an intentional symlink to a
                    # mounted archive). Equivalent aliases then share caches
                    # whose keys include the lexical path.
                    candidate = Path(os.path.expanduser(value))
                    if not candidate.is_absolute():
                        candidate = relative_path_root(out) / candidate
                    if candidate.exists():
                        resolved = candidate.absolute()
                    else:
                        resolved, _note = resolve_path_with_alias(value)
                    if resolved.exists():
                        if image_index_consumer:
                            # Freeze the same logical corpus key used by the
                            # index before a physical alias crosses the mount
                            # boundary. Bind that exact directory, not the
                            # workspace or its symlink metadata/configuration.
                            from index_schema import canonical_corpus_path
                            resolved = Path(canonical_corpus_path(resolved))
                        concrete = str(resolved)
                        resolved_values.append(concrete)
                        changed = changed or concrete != value
                        continue
                except (ImportError, OSError, RuntimeError, ValueError):
                    pass
                resolved_values.append(value)
            if changed:
                out[arg_name] = (resolved_values if isinstance(raw, list)
                                 else resolved_values[0])
    return out


def undo_history_extras(executor, *, turn_id=None) -> list[Path]:
    """Expose only the invocation's managed undo-blob directory as RW.

    Authority comes from signed ``metnos:history`` or the legacy backup
    reverse pattern, while ``turn_id`` narrows it to one runtime-owned directory. A
    manifest cannot request another history path and an invocation argument
    cannot widen this bind.
    """
    patterns = getattr(executor, "reverse_pattern", None)
    if isinstance(patterns, str):
        patterns = [patterns]
    history_authority = any(
        isinstance(cap, dict) and cap.get("name") == "metnos:history"
        and cap.get("hint") == ["turn"] and "when" not in cap
        for cap in (getattr(executor, "capabilities", None) or []))
    if not history_authority and (not isinstance(patterns, list)
            or "restore_blob_backup" not in patterns):
        return []

    if turn_id is None or not str(turn_id):
        return []
    key = str(turn_id)
    if (not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", key)
            or key in {".", ".."}):
        return []
    try:
        import config as _C
        history_root = Path(os.environ.get("METNOS_HISTORY_DIR") or (
            Path(_C.PATH_USER_DATA) / "_history"))
        blob_dir = history_root.expanduser() / key / "blob"
        current = Path(blob_dir.absolute().anchor)
        for part in blob_dir.absolute().parts[1:]:
            current /= part
            if current.is_symlink():
                return []
        blob_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if blob_dir.resolve() != blob_dir.absolute():
            return []
        return [blob_dir]
    except OSError:
        # The executor will report the backup failure and will not delete.
        return []


_SYSTEM_READ_HINTS = frozenset({
    "processes", "health", "network_interfaces", "service_status",
    "executables",
})


def _system_read_resources(hints: list[str]) -> tuple[bool, list[Path]]:
    """Resolve read-only system-introspection hints.

    The return value is ``(needs_host_network, read_only_paths)``. Unknown
    hints grant nothing, so extending an executor cannot widen the sandbox by
    inventing a resource name.
    """
    requested = {
        hint for hint in (hints or [])
        if isinstance(hint, str) and hint in _SYSTEM_READ_HINTS
    }
    paths: list[Path] = []
    if "service_status" in requested:
        candidates = [
            Path("/run/systemd"), Path("/run/dbus"),
            Path(f"/run/user/{os.getuid()}"),
        ]
        paths = [path for path in candidates if path.exists()]
    return "network_interfaces" in requested, paths


# A tool bound read-only is not yet a tool that can answer: several carry
# their knowledge in a state directory outside their own binary. `apt-get`
# keeps the package index under /var/lib/apt, and without it every lookup
# comes back «unable to locate package» — a WRONG answer rather than a
# missing capability, which is the harder kind to trace (found 18/8/2026:
# install_packages could not resolve a single package on Linux).
#
# Keyed by the tool the executor named in its hint, so declaring a tool is
# what grants its state, and an unknown name grants nothing.
_EXEC_TOOL_STATE = {
    "apt-get": ("/var/lib/apt",),
    "apt-cache": ("/var/lib/apt",),
    "dpkg-query": ("/var/lib/dpkg",),
    "rpm": ("/var/lib/rpm",),
    "pacman": ("/var/lib/pacman",),
}


def _exec_tool_resources(hints: list[str]) -> list[Path]:
    """Read-only state directories the named tools need in order to answer.

    Only what the tool must READ to reply. Nothing here makes an operation
    possible that was not already possible: acting still needs the privileges
    the sandbox never grants.
    """
    paths: list[Path] = []
    for hint in hints or []:
        if not isinstance(hint, str):
            continue
        for percorso in _EXEC_TOOL_STATE.get(hint, ()):
            candidato = Path(percorso)
            if candidato.exists() and candidato not in paths:
                paths.append(candidato)
    return paths


# --- core ------------------------------------------------------------------

# Path system minimi montati read-only in ogni sandbox.
# Bwrap fallisce se uno di questi manca; aggiungiamo solo quelli che esistono.
_SYSTEM_RO_PATHS = (
    "/usr", "/bin", "/sbin", "/lib", "/lib64", "/lib32",
    "/etc", "/var/lib/python3",
    # /sys READ-ONLY (9/7): info descrittive hardware (GPU /sys/class/drm,
    # USB /sys/bus/usb, block /sys/block) per get_processes health. Info-only:
    # in RO non si scrive nulla; standard nelle sandbox info-gathering.
    "/sys",
)

# A Python installation rooted directly in one of these generic directories
# is too broad to expose to an executor.  A narrow installation below one of
# them (for example GitHub's /opt/hostedtoolcache/.../x64) remains admissible.
_UNSAFE_INTERPRETER_PREFIXES = frozenset({
    Path("/"), Path("/home"), Path("/opt"), Path("/srv"), Path("/tmp"),
    Path("/var"),
})


def _is_within(path: Path, root: Path) -> bool:
    return path == root or path.is_relative_to(root)


def python_runtime_bindings(
    code_dir: Path, runtime_dir: Path,
) -> tuple[tuple[Path, Path], ...]:
    """Return exact source/destination binds for the active interpreter.

    A non-venv Python may live outside the normal system mounts (notably
    ``actions/setup-python`` below ``/opt/hostedtoolcache``).  Mounting only
    ``site-packages`` does not expose its executable, standard library or
    ``libpython``.  Conversely, mounting their common parent such as ``/opt``
    would expose unrelated executors.  The interpreter's own prefixes are the
    narrowest portable unit that contains all of those runtime files.
    """
    system_roots = tuple(
        Path(raw).resolve()
        for raw in _SYSTEM_RO_PATHS
        if Path(raw).exists()
    )
    protected = tuple({
        Path(os.path.abspath(path))
        for path in (code_dir, runtime_dir)
    } | {
        path.resolve() for path in (code_dir, runtime_dir)
    })
    bindings: list[tuple[Path, Path]] = []
    seen_destinations: set[Path] = set()
    for attribute in (
        "prefix", "exec_prefix", "base_prefix", "base_exec_prefix",
    ):
        raw = getattr(sys, attribute, None)
        candidate = Path(raw) if isinstance(raw, str) and raw else None
        if candidate is None or not candidate.is_absolute():
            raise SandboxUnavailableError(
                f"active Python {attribute} is not an absolute path",
            )
        lexical = Path(os.path.abspath(candidate))
        try:
            resolved = candidate.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise SandboxUnavailableError(
                f"active Python {attribute} cannot be resolved",
            ) from exc
        if not resolved.is_dir():
            raise SandboxUnavailableError(
                f"active Python {attribute} is not a directory",
            )
        if (
            lexical in _UNSAFE_INTERPRETER_PREFIXES
            or resolved in _UNSAFE_INTERPRETER_PREFIXES
        ):
            raise SandboxUnavailableError(
                f"active Python {attribute} is too broad to sandbox",
            )
        if any(
            _is_within(path, prefix)
            for path in protected
            for prefix in (lexical, resolved)
        ):
            raise SandboxUnavailableError(
                f"active Python {attribute} contains executor product code",
            )
        destinations = (lexical, resolved)
        for destination in destinations:
            if any(_is_within(destination, root) for root in system_roots):
                continue
            if destination not in seen_destinations:
                bindings.append((resolved, destination))
                seen_destinations.add(destination)

    visible_roots = (*system_roots, *seen_destinations)
    required: list[tuple[str, Path]] = []
    executable = Path(sys.executable)
    if not executable.is_absolute():
        raise SandboxUnavailableError(
            "active Python executable is not an absolute path",
        )
    try:
        required.extend((
            ("executable", Path(os.path.abspath(executable))),
            ("resolved executable", executable.resolve(strict=True)),
        ))
        for name in ("stdlib", "platstdlib"):
            raw = sysconfig.get_path(name)
            if not isinstance(raw, str) or not raw:
                raise SandboxUnavailableError(
                    f"active Python {name} path is unavailable",
                )
            path = Path(raw)
            if not path.is_absolute():
                raise SandboxUnavailableError(
                    f"active Python {name} path is not absolute",
                )
            required.extend((
                (name, Path(os.path.abspath(path))),
                (f"resolved {name}", path.resolve(strict=True)),
            ))
    except (OSError, RuntimeError) as exc:
        raise SandboxUnavailableError(
            "active Python runtime layout cannot be resolved",
        ) from exc
    for name, path in required:
        if not any(_is_within(path, root) for root in visible_roots):
            raise SandboxUnavailableError(
                f"active Python {name} is outside the sandbox prefixes",
            )
    return tuple(bindings)


def python_package_roots() -> tuple[Path, ...]:
    """Exact third-party package roots visible to the running interpreter.

    ``sys.path`` is the stable source after process startup; unlike
    ``site.getusersitepackages()``, it does not change when HOME is redirected.
    """
    roots: list[Path] = []
    seen: set[Path] = set()
    for raw_path in sys.path:
        if not raw_path:
            continue
        package_root = Path(raw_path)
        if package_root.name not in {"site-packages", "dist-packages"}:
            continue
        try:
            package_root = package_root.resolve()
        except (OSError, RuntimeError):
            continue
        if not package_root.exists() or package_root in seen:
            continue
        roots.append(package_root)
        seen.add(package_root)
    return tuple(roots)


def _local_model_projection_args(capabilities: list) -> list[str]:
    """Project only declared local model artifacts, with no host configuration."""
    from virt.local_models import (
        PROJECTION_ENV, PROJECTION_ROOT, RESOURCE_ROLES, model_artifacts, model_spec,
    )

    roles = {
        RESOURCE_ROLES[hint]
        for capability in capabilities or []
        if (_capability_kind(capability) == "metnos"
            and _capability_mode(capability) == "read"
            and isinstance(capability, dict))
        for hint in capability.get("hint", []) or []
        if isinstance(hint, str) and hint in RESOURCE_ROLES
    }
    args = ["--tmpfs", str(PROJECTION_ROOT)]
    projection = {}
    for role in sorted(roles):
        destination = PROJECTION_ROOT / role
        try:
            spec = model_spec(role)
            artifacts = model_artifacts(spec)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
            raise SandboxUnavailableError("local model projection is unavailable") from exc
        args += ["--dir", str(destination)]
        for source, relative in artifacts:
            args += ["--ro-bind", str(source), str(destination / relative)]
        if role != "face":
            projection[role] = {**spec, "model_dir": str(destination)}
    args += ["--remount-ro", str(PROJECTION_ROOT)]
    # Always replace inherited projections. A parent environment is not an
    # authority grant, and constructors must not follow host model overrides.
    args += ["--setenv", PROJECTION_ENV, json.dumps(projection, sort_keys=True)]
    args += ["--setenv", "METNOS_CLIP_MODEL_DIR", str(PROJECTION_ROOT / "image")]
    args += ["--setenv", "METNOS_FACE_MODEL_DIR", str(PROJECTION_ROOT / "face")]
    return args


def _build_bwrap_args(
    code_path: Path,
    capabilities: list,
    *,
    autonomy: str = "supervised",
    extra_ro: list[Path] | None = None,
    extra_rw: list[Path] | None = None,
    read_mounts=(),
    sealed_ro_files: list[Path] | None = None,
    force_net: bool = False,
) -> list[str]:
    """Costruisce gli argomenti di bwrap a partire da un manifest.

    capabilities: lista di dict con `name` (es. 'fs:read') e `hint` (paths).
    autonomy: 'readonly' | 'supervised' | 'full' (per ora informativo).
    """
    args: list[str] = []

    # Path system read-only (solo quelli esistenti)
    for p in _SYSTEM_RO_PATHS:
        if Path(p).exists():
            args += ["--ro-bind", p, p]

    # /tmp privato + /proc + /dev minimal
    args += ["--proc", "/proc"]
    args += ["--dev", "/dev"]
    args += ["--tmpfs", "/tmp"]

    # Codice dell'executor: deve essere leggibile (read-only)
    code_dir = code_path.parent
    args += ["--ro-bind", str(code_dir), str(code_dir)]

    # Gli executor importano gli helper condivisi (`messages`,
    # `executor_helpers`, client di dominio) dalla runtime canonica del daemon.
    # Montare una radice di installazione comune (per esempio ``/opt``)
    # renderebbe visibili anche executor fratelli non dichiarati come
    # dipendenze. Il bind resta quindi limitato alla runtime esatta.
    runtime_dir = Path(__file__).resolve().parent
    if runtime_dir.exists():
        args += ["--ro-bind", str(runtime_dir), str(runtime_dir)]

    # Gli executor devono vedere l'installazione esatta dell'interprete del
    # core.  Questo include Python non-venv collocati fuori da /usr, senza mai
    # allargare il bind al loro genitore generico (per esempio /opt).
    for interpreter_source, interpreter_destination in (
        python_runtime_bindings(code_dir, runtime_dir)
    ):
        args += [
            "--ro-bind", str(interpreter_source),
            str(interpreter_destination),
        ]

    if sys.prefix == sys.base_prefix:
        # Developer/system-Python runs may resolve required wheels from the
        # standard per-user site directory (for example numpy). Bind that
        # package root read-only, never the surrounding HOME tree.
        try:
            import site
            user_site = Path(site.getusersitepackages())
            if user_site.exists():
                args += ["--ro-bind", str(user_site), str(user_site)]
        except (AttributeError, OSError):
            pass

    # ``site.getusersitepackages()`` follows the current HOME.  Test sessions
    # and hardened services may deliberately replace HOME after interpreter
    # startup, while ``sys.path`` still points at the dependency roots used to
    # import the running core.  Mount those exact package roots read-only too;
    # this neither exposes the surrounding home nor broadens Python imports.
    bound_ro = {
        Path(args[index + 1]).resolve()
        for index, token in enumerate(args[:-1])
        if token == "--ro-bind"
    }
    for package_root in python_package_roots():
        try:
            already_visible = any(
                package_root == root or package_root.is_relative_to(root)
                for root in bound_ro
            )
        except (OSError, RuntimeError):
            continue
        if already_visible:
            continue
        args += ["--ro-bind", str(package_root), str(package_root)]
        bound_ro.add(package_root)

    # §7.13: i DB i18n + detection_lexicon read-only, così gli executor
    # risolvono le stringhe user-facing (messages.get / lessici) invece di
    # `<missing:KEY>` (l'executor gira SENZA questi DB nel filesystem privato
    # bwrap). DELETE-mode (no -wal/-shm) → basta il single-file; l'executor li
    # apre immutable read-only. No-op se assenti (fresh install pre-seed).
    try:
        from config import DB_I18N as _DBI, DB_DETECTION as _DBD
        for _db in (_DBI, _DBD):
            if Path(_db).exists():
                args += ["--ro-bind", str(_db), str(_db)]
    except Exception:  # noqa: BLE001 — best-effort, mai bloccare la sandbox
        pass

    # Keep independently signed, narrower mounts effective beneath a read grant.
    for fd, root in read_mounts:
        args += ["--ro-bind-fd", str(fd), str(root)]

    # Per ogni capability, deriva bind / network policy
    has_network = force_net
    capability_names = {
        (cap.get("name", "") if isinstance(cap, dict) else str(cap or ""))
        for cap in (capabilities or [])
    }
    if "metnos:credentials_metadata_only" in capability_names:
        # Semantic capability: bind the canonical vault paths from config,
        # never a manifest's home-specific hint. Writers may bootstrap the
        # empty vault directory; all consumers need the vault key read-only.
        # Never the HTTP admin key (RM-0009 FS-B).
        try:
            import credentials as _credentials
            writable = "metnos:write" in capability_names
            vault_dir = Path(_credentials.CRED_DIR)
            if writable and not vault_dir.exists():
                vault_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            # The key is settled before the vault is exposed: a vault bound
            # without its key would let the sandbox mint a throwaway key and
            # store a credential nobody can open again.
            _credentials.ensure_vault()
            vault_key = Path(_credentials.VAULT_KEY_PATH)
            if vault_key.exists():
                if vault_dir.exists():
                    args += ["--bind" if writable else "--ro-bind",
                             str(vault_dir), str(vault_dir)]
                args += ["--ro-bind", str(vault_key), str(vault_key)]
        except (ImportError, OSError) as exc:
            # Neither vault nor key is bound: the executor reports the missing
            # vault honestly downstream.
            import logging
            logging.getLogger("metnos.sandbox").warning(
                "sandbox: credential vault not exposed: %s", type(exc).__name__)
    for cap in capabilities or []:
        kind = _capability_kind(cap)
        mode = _capability_mode(cap)
        hints = cap.get("hint", []) if isinstance(cap, dict) else []
        if kind == "fs":
            paths = _expand_hints_to_paths(hints)
            for p in paths:
                if not p.exists():
                    continue
                if mode == "read":
                    args += ["--ro-bind", str(p), str(p)]
                else:  # write o altro
                    args += ["--bind", str(p), str(p)]
        elif kind == "metnos" and mode in {
                "read", "write", "create", "cache"}:
            writable = mode in {"write", "create", "cache"}
            for p in _managed_local_resource_paths(hints, writable=writable):
                args += ["--bind" if writable else "--ro-bind",
                         str(p), str(p)]
        elif kind == "index" and mode == "read":
            for p in _index_resource_paths(hints):
                args += ["--ro-bind", str(p), str(p)]
        elif kind in ("network", "net"):
            # Entrambe le grafie esistono nei manifest (`network:http`,
            # `net:read`): tolleranza al confine §2.4 — il kind `net` ignorato
            # lasciava --unshare-net a executor che dichiaravano rete.
            has_network = True
        elif kind == "systemd" and mode == "read":
            # Capability informativa: rende visibili solo socket e cataloghi
            # necessari a interrogare systemd. Il controllo lifecycle rimane
            # nel core HTTP e non viene mai delegato a un executor.
            candidates = [Path("/run/systemd"), Path("/run/dbus")]
            candidates.append(Path(f"/run/user/{os.getuid()}"))
            for path in candidates:
                if path.exists():
                    args += ["--ro-bind", str(path), str(path)]
        elif kind == "system" and mode == "read":
            needs_network, paths = _system_read_resources(hints)
            has_network = has_network or needs_network
            for path in paths:
                args += ["--ro-bind", str(path), str(path)]
        elif kind == "skill":
            # Famiglia DICHIARATIVA `skill:<binding>` (10/7): l'executor dipende
            # da una skill con credenziali → home skill RW (il refresh OAuth
            # RISCRIVE il token) + rete. Stesso effetto di `skill_extras` ma
            # dichiarato nel manifest.
            home = _skill_home_path(mode)
            if home is not None and home.exists():
                args += ["--bind", str(home), str(home)]
            program = _skill_code_path(mode)
            if program is not None:
                args += ["--ro-bind", str(program), str(program)]
            has_network = True
        elif kind == "code":
            # code:exec eredita /usr/bin per i tool consueti. In piu' i soli
            # dati che i tool nominati devono LEGGERE per rispondere: senza,
            # il binario c'e' e mente.
            for path in _exec_tool_resources(hints):
                args += ["--ro-bind", str(path), str(path)]
        # altre famiglie (mail, time, ...) non richiedono bind

    # Path extra forniti dal chiamante
    for p in extra_ro or []:
        if Path(p).exists():
            args += ["--ro-bind", str(p), str(p)]
    for p in extra_rw or []:
        if Path(p).exists():
            args += ["--bind", str(p), str(p)]

    args += _local_model_projection_args(capabilities)

    # Signer keys authenticate projected executor code.  Never reproduce their
    # configurable host path: an executor could replace one of its writable
    # ancestors and insert a sibling key.  A top-level private mount has no
    # replaceable ancestor, contains only parent-selected keys, and is sealed
    # before the child starts.
    sealed_by_name: dict[str, Path] = {}
    for value in sealed_ro_files or []:
        path = Path(value)
        parent = path.parent
        try:
            info = path.lstat()
            parent_info = parent.lstat()
        except OSError as exc:
            raise SandboxUnavailableError(
                "sealed read-only file is unavailable",
            ) from exc
        if (
            not path.is_absolute()
            or not stat.S_ISREG(info.st_mode)
            or stat.S_ISLNK(info.st_mode)
            or info.st_nlink != 1
            or info.st_size != 32
            or not stat.S_ISDIR(parent_info.st_mode)
            or stat.S_ISLNK(parent_info.st_mode)
            or not re.fullmatch(
                r"[A-Za-z0-9_.-]+(?:\.pub|_pub\.bin)", path.name,
            )
        ):
            raise SandboxUnavailableError(
                "sealed read-only file is unsafe",
            )
        existing = sealed_by_name.setdefault(path.name, path)
        if existing != path:
            raise SandboxUnavailableError(
                "sealed read-only file names collide",
            )
    root = _PROJECTED_TRUST_ROOT_V1
    args += ["--tmpfs", str(root)]
    for name, path in sorted(sealed_by_name.items()):
        args += ["--ro-bind", str(path), str(root / name)]
    args += ["--remount-ro", str(root)]

    # After every bind: the service's configuration root never rides along
    # with a broad filesystem grant, and no executor sees the admin key.
    args = _mask_private_configuration(args)
    # An executor uses the vault key it was given and never mints one.
    args += ["--setenv", "METNOS_SANDBOXED", "1"]

    # These endpoints trust the service process. Ordinary executor subprocesses
    # share its UID, so they must never inherit endpoint access from a broad or
    # aliased filesystem bind, even when that bind is read-only.
    args += _filesystem_host_masks(args)

    # Network: se nessuna capability (o extra del chiamante) lo richiede, isola
    if not has_network:
        args += ["--unshare-net"]

    # Isolamento utente/IPC/uts: sempre on
    args += ["--unshare-user"]
    # A second user+mount namespace could overmount the sealed ring, including
    # its deliberately empty form for executors without code dependencies.
    args += ["--disable-userns", "--assert-userns-disabled"]
    args += ["--unshare-ipc", "--unshare-uts"]

    # Niente nuovi privilegi
    args += ["--die-with-parent"]

    return args


def wrap_command(
    executor,
    command: list[str],
    *,
    autonomy: str = "supervised",
    extra_ro: list | None = None,
    extra_rw: list | None = None,
    read_mounts=(),
    sealed_ro_files: list | None = None,
    force_net: bool = False,
    invocation_args: dict | None = None,
    working_directory: Path | None = None,
) -> list[str]:
    """Costruisce il comando isolato o fallisce chiuso.

    ``working_directory``: where the child starts. A relative path the child
    resolves by itself then means that directory; without it the child keeps
    the caller's own directory, as before. The directory is created empty and
    read-only in the sandbox when no bind shows it, so the meaning of a
    relative path never depends on what this executor may see. (A directory
    below /tmp would land in the private, writable /tmp: the working folders
    of the persons are not there.)

    What no bind shows is read-only: the sandbox root is remounted read-only
    after every bind, so a write outside the granted places fails with the
    operating system's error instead of landing on a throwaway filesystem
    and being reported as done. ``/tmp`` stays private and writable.

    `executor` deve avere `code_path` (Path) e `capabilities` (lista
    di dict o str, formato manifest). `force_net=True` NON isola la rete
    anche senza capability network (usato con `skill_extras`).

    Ritorna la lista Bubblewrap (per esempio ``['bwrap', '--ro-bind', ...]``).
    Se Bubblewrap manca o e' disabilitato, ogni executor ordinario viene
    rifiutato; soltanto il broker undo byte-esatto conserva il comando diretto.
    """
    # ``system:undo`` e' una capability di broker, non una normale authority
    # su un path statico. L'executor firmato deve leggere il journal runtime e
    # applicare il reverse sugli stessi path/provider del turno precedente,
    # che sono noti solo just-in-time dal journal. Una sandbox costruita dal
    # solo manifest non puo' rappresentare questo insieme dinamico: finiva per
    # vedere un journal vuoto e dichiarare un falso no-op. Il Vaglio governa
    # l'ammissione della capability critica e lo standard la limita al server;
    # il subprocess resta separato, ma opera come broker con l'autorita' del
    # runtime. Non generalizzare questo bypass alle capability di dominio.
    from capabilities import effective_capabilities
    capabilities = effective_capabilities(
        getattr(executor, "capabilities", []) or [],
        getattr(executor, "args_schema", {}) or {},
        invocation_args or {},
    )
    capability_names = {
        cap.get("name") if isinstance(cap, dict) else str(cap or "")
        for cap in capabilities
    }
    trusted_undo_broker = (
        "system:undo" in capability_names
        and getattr(executor, "name", "") == "undo_last_turn"
        and getattr(executor, "source", "") == "handcrafted"
        and getattr(executor, "membership", "") == "builtin"
        and getattr(executor, "digest", "") == _TRUSTED_UNDO_BROKER_DIGEST_V1
        and tuple(getattr(executor, "code_files", ()) or ())
        == ("undo_last_turn.py",)
        and not tuple(getattr(executor, "code_dependencies", ()) or ())
    )
    if trusted_undo_broker and not read_mounts:
        return list(command)

    if sandbox_disabled() or not bwrap_available():
        if read_mounts or requires_os_sandbox(executor):
            raise SandboxUnavailableError(
                "executor OS sandbox is required but unavailable",
            )
        return list(command)

    code_path = Path(getattr(executor, "code_path", "."))
    bwrap_args = _build_bwrap_args(
        code_path, capabilities,
        autonomy=autonomy,
        extra_ro=[Path(p) for p in (extra_ro or [])],
        extra_rw=[Path(p) for p in (extra_rw or [])],
        read_mounts=read_mounts,
        sealed_ro_files=[Path(p) for p in (sealed_ro_files or [])],
        force_net=force_net,
    )
    # Only a directory that exists here: bubblewrap cannot create a missing
    # one below a read-only bind, and would refuse the whole invocation.
    if working_directory is not None and Path(working_directory).is_dir():
        bwrap_args += ["--dir", str(working_directory), "--chdir", str(working_directory)]
    # Last filesystem operation: the root bubblewrap builds is a writable
    # tmpfs, and a tool writing where no bind reaches would succeed there and
    # lose the result (a folder "created" that does not exist). Mounts made
    # above keep their own mode: RW binds and the private /tmp stay writable.
    bwrap_args += SANDBOX_ROOT_READ_ONLY
    return ["bwrap", *bwrap_args, "--", *command]


# --- skill-backed invocations (10/7/2026) -----------------------------------
# Root cause del «OAuth in loop» post-9/7 (installazione bubblewrap): gli
# executor che parlano con un provider via skill (google-workspace/github)
# giravano in bwrap SENZA la skill home (token OAuth invisibile) e i
# dispatcher `metnos:*` anche SENZA rete → ogni op chiedeva il setup da capo.
# SoT dell'identità provider→skill: `vocab.PROVIDER_SKILLS`. Qui SOLO la
# rilevazione deterministica (§7.9) e la traduzione in bind/rete.


def _skill_home_path(binding: str):
    """Home della skill via `skill_wrapper._skill_home` (SoT, rispetta
    METNOS_SKILL_HOME). Lazy + fail-soft: None se non risolvibile."""
    try:
        from skill_wrapper import _skill_home
        return _skill_home(binding)
    except Exception:  # noqa: BLE001 — mai bloccare la sandbox per un helper
        return None


def invocation_skills(executor, args) -> list[str]:
    """Skill (binding) di cui QUESTA invocazione ha bisogno. Deterministico §7.9.

    Gli executor conformi derivano l'autorita' esclusivamente dalle capability
    ``provider:access`` effettive. Solo gli executor legacy conservano i cinque
    segnali storici come ripiego compatibile:
      1. `provenance.skill_id` — tool importati da skill (ADR 0123);
      2. suffisso provider del nome (`vocab.PROVIDER_SUFFIXES`→`PROVIDER_SKILLS`,
         es. `write_images_google_photos`);
      3. `args.client` = provider non-locale (builtin client-arg, ADR 0165 —
         es. `find_files(client='google_workspace')`);
      4. `client` DICHIARATO single-provider nel manifest (dispatcher come
         `read_files_doc`: enum=['google_workspace'] anche quando l'arg non
         viaggia nel piano — il default lo applica l'executor);
      5. capability famiglia `skill:<binding>` nel manifest.
    Ritorna la lista dei binding skill (dedup, ordine stabile)."""
    from capabilities import effective_capabilities
    from vocab import PROVIDER_SKILLS, PROVIDER_SUFFIXES
    skills: dict[str, None] = {}   # dict = set ordinato

    known_bindings = set(PROVIDER_SKILLS.values())
    effective = effective_capabilities(
        getattr(executor, "capabilities", None) or [],
        getattr(executor, "args_schema", None) or {},
        args,
    )
    for capability in effective:
        if capability.get("name") != "provider:access":
            continue
        for binding in capability.get("hint", []) or []:
            if isinstance(binding, str) and binding in known_bindings:
                skills[binding] = None

    standard_state = getattr(executor, "standard_state", "legacy") or "legacy"
    if standard_state == "declared":
        return list(skills)
    if standard_state != "legacy":
        return list(skills)

    prov = getattr(executor, "provenance", None) or {}
    skill_id = prov.get("skill_id") if isinstance(prov, dict) else None
    if isinstance(skill_id, str) and skill_id.strip():
        skills[skill_id.strip()] = None

    name = getattr(executor, "name", "") or ""
    for suffix in sorted(PROVIDER_SUFFIXES):
        if name.endswith("_" + suffix) and suffix in PROVIDER_SKILLS:
            skills[PROVIDER_SKILLS[suffix]] = None

    client = (args or {}).get("client") if isinstance(args, dict) else None
    if isinstance(client, str) and client in PROVIDER_SKILLS:
        skills[PROVIDER_SKILLS[client]] = None

    schema = getattr(executor, "args_schema", None) or {}
    client_prop = ((schema.get("properties") or {}).get("client") or {}
                   if isinstance(schema, dict) else {})
    enum = client_prop.get("enum") if isinstance(client_prop, dict) else None
    if (isinstance(enum, list) and enum
            and all(isinstance(e, str) and e in PROVIDER_SKILLS for e in enum)):
        for e in enum:
            skills[PROVIDER_SKILLS[e]] = None

    for cap in effective:
        if _capability_kind(cap) == "skill":
            binding = _capability_mode(cap)
            if binding:
                skills[binding] = None

    return list(skills)


def skill_extras(skills) -> tuple[list, bool]:
    """(extra_rw, force_net) per `wrap_command` da una lista di skill binding.

    Home skill in RW (il refresh OAuth RISCRIVE il token via os.replace) e
    rete abilitata. Solo le home ESISTENTI (skill assente = niente bind: il
    needs_inputs onesto arriva a valle)."""
    paths = []
    for s in skills or []:
        home = _skill_home_path(s)
        if home is not None and Path(home).exists():
            paths.append(Path(home))
    return paths, bool(skills)


def _skill_code_path(binding: str):
    """The installed program of a bundled skill, when it is not the state
    home itself. None for an imported skill, whose code lives in its home."""
    try:
        from skill_wrapper import _skill_code_home, _skill_home
        code, home = Path(_skill_code_home(binding)), Path(_skill_home(binding))
    except Exception:  # noqa: BLE001 - never block the sandbox for a helper
        return None
    return code if code != home and code.is_dir() else None


def skill_code_extras(skills) -> list:
    """Read-only program folders of the bundled skills an invocation runs.

    `skill_extras` binds the state home (tokens). The program a first-party
    skill runs is part of the installation and must be the installed one:
    without this bind the child did not see it and silently ran the copy left
    in the person's data when the skill was imported, which no release
    updates (14/11/2026: a contact could be listed and not created).
    """
    paths = []
    for skill in skills or []:
        code = _skill_code_path(skill)
        if code is not None:
            paths.append(code)
    return paths


def _safe_mail_accounts(raw) -> tuple[list[str], bool]:
    """Return safe account names and whether ``all`` was requested.

    Account values are used only to derive canonical credential filenames.
    Reject path syntax rather than sanitising it: an invocation argument may
    narrow declared authority, never redirect a bind outside the mail stores.
    """
    if raw is None:
        values = ["metnos_system"]
    elif isinstance(raw, str):
        values = [raw]
    elif isinstance(raw, list):
        values = raw
    else:
        return [], False

    out: list[str] = []
    for value in values:
        if not isinstance(value, str):
            continue
        account = value.strip()
        if not account:
            continue
        if account.casefold() == "all":
            return [], True
        if (account.startswith(".") or ".." in account
                or any(char in account for char in ("/", "\\", "\x00"))):
            continue
        if account not in out:
            out.append(account)
    return out, False


def mail_extras(executor, args) -> tuple[list[Path], bool, dict[str, str]]:
    """Read-only credential binds and network authority for local mail.

    The grant exists only when the signed manifest declares an effective
    ``mail:read``, ``mail:write`` or ``mail:send`` capability. Arguments can then
    *narrow* it to the selected channel/backend/account; they can never create
    it. Google mail is governed by ``provider:access`` and Telegram inquiry has
    no synchronous mailbox, so neither receives the local IMAP vault surface.

    The encrypted credential directory is shared with web logins. Therefore
    this resolver binds individual ``smtp_<account>.json.age`` files, never
    the whole vault. ``account='all'`` expands only the ``smtp_*`` subset and
    configured mail env files.

    A local sender's default is read once per invocation. The returned child
    environment carries that same selection, without exporting private config
    or changing the server's environment across concurrent invocations.
    """
    from capabilities import effective_capabilities

    effective = effective_capabilities(
        getattr(executor, "capabilities", None) or [],
        getattr(executor, "args_schema", None) or {},
        args,
    )
    mail_modes = {cap.get("name") for cap in effective}
    if not mail_modes.intersection({"mail:read", "mail:write", "mail:send"}):
        return [], False, {}

    invocation = args if isinstance(args, dict) else {}
    channel = str(invocation.get("via_channel") or "email").casefold()
    client = str(invocation.get("client") or "metnos").casefold()
    sending = "mail:send" in mail_modes
    channels = {"email", "mail", "auto"} if sending else {"email", "mail"}
    if channel not in channels or client != "metnos":
        return [], False, {}

    account = invocation.get("account")
    environment: dict[str, str] = {}
    if sending and account is None:
        from runtime_settings import mail_default_account

        account = mail_default_account()
        environment["METNOS_DEFAULT_MAIL_ACCOUNT"] = account
    accounts, all_accounts = _safe_mail_accounts(account)
    if sending and not mail_modes.intersection({"mail:read", "mail:write"}):
        # SMTP sending selects one account; the reader's 'all' expansion
        # must not expose other credentials before an invalid send fails.
        if all_accounts or isinstance(account, list):
            return [], True, environment
    try:
        import config as _config
        import credentials as _credentials
    except ImportError:
        # Keep the network decision capability-derived. The executor will
        # report missing credentials honestly if canonical paths cannot resolve.
        return [], True, environment

    config_root = Path(_config.PATH_USER_CONFIG)
    vault_root = Path(_credentials.CRED_DIR)
    candidates: list[Path] = []

    if all_accounts:
        if vault_root.is_dir():
            candidates.extend(sorted(vault_root.glob("smtp_*.json.age")))
        mail_dir = config_root / "mail"
        if mail_dir.is_dir():
            candidates.extend(sorted(mail_dir.glob("*.env")))
        candidates.append(config_root / "mail.env")
        candidates.append(Path.home() / ".config" / "account_personal" / "mail.env")
    else:
        for account in accounts:
            candidates.append(vault_root / f"smtp_{account}.json.age")
            if account in {"metnos", "metnos_system", "metnos_secondary"}:
                candidates.append(config_root / "mail.env")
            elif account == "account_personal":
                candidates.append(
                    Path.home() / ".config" / "account_personal" / "mail.env"
                )
            else:
                candidates.append(config_root / "mail" / f"{account}.env")

    paths: list[Path] = []
    seen: set[str] = set()
    for path in candidates:
        try:
            key = str(path.resolve())
        except OSError:
            key = str(path)
        if key in seen or not path.is_file():
            continue
        seen.add(key)
        paths.append(path)
    # The vault key opens the selected vault files, and only when one is
    # selected; the HTTP admin key never enters (RM-0009 FS-B).
    if any(path.parent == vault_root for path in paths):
        vault_key = Path(_credentials.VAULT_KEY_PATH)
        try:
            _credentials.ensure_vault()
        except OSError as exc:
            import logging
            logging.getLogger("metnos.sandbox").warning(
                "sandbox: mail vault not exposed: %s", type(exc).__name__)
        if vault_key.is_file():
            paths.insert(0, vault_key)
        else:
            # A vault file without its key cannot be opened: do not expose it.
            paths = [path for path in paths if path.parent != vault_root]
    return paths, True, environment


def dialog_extras(executor, *, actor: str | None,
                  channel: str | None) -> list[Path]:
    """Bind RW minimo per executor con ``dialog.user_input``.

    Non montiamo l'intero archivio: ogni invocazione vede solo la directory
    del proprio sender, che puo' contenere input sensibili ancora parziali.
    """
    capabilities = getattr(executor, "capabilities", None) or []
    names = {
        (cap.get("name", "") if isinstance(cap, dict) else str(cap or ""))
        for cap in capabilities
    }
    if "dialog.user_input" not in names:
        return []
    try:
        import dialog_pending as _dp
        sender = f"{channel}:{actor}" if channel else (actor or "host")
        path = _dp.DIALOG_DIR / _dp._safe_sender(sender)
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.chmod(0o700)
        return [path]
    except (OSError, ImportError):
        return []


# --- introspection (per dashboard / debug) ---------------------------------

def status() -> dict:
    """Stato della sandbox: bwrap installato? disabilitato? versione?"""
    return {
        "bwrap_available": bwrap_available(),
        "bwrap_path": shutil.which("bwrap"),
        "disabled_via_env": sandbox_disabled(),
        "active": bwrap_available() and not sandbox_disabled(),
    }
