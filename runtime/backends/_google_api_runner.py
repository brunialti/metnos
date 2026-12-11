"""runtime/backends/_google_api_runner.py — runner condiviso per i
backend Google Workspace (ADR 0130 effetto collaterale).

Wrappa `skill_wrapper._run_api` + classifier + retry deterministico §7.9
su error_class transienti (network/server_error/rate_limited) e su
errori TLS/SSL (SSL ASN1 lib, TLSV handshake) tipici di httplib2 sotto
carico.

Scope: usato SOLO dai 3 backend handwritten in
`runtime/backends/{events,files,messages}/google_workspace.py` (e da
`messages/gmail_google_workspace.py`). NON viene chiamato da executor
synth-generated.

Pattern callsite:
    from backends._google_api_runner import run_with_retry, SKILL_NAME

    def read(args):
        argv = ["calendar", "list", "--calendar", "primary", ...]
        data, err = run_with_retry(
            argv, executor="read_events", args_base=dict(args),
            auth_handler=_auth_needs_inputs, result_kind="entries",
        )
        if err is not None:
            ...
"""
from __future__ import annotations

import json
import sys
import time
from functools import partial
from pathlib import Path
from typing import Callable

_RUNTIME = Path(__file__).resolve().parent.parent
if str(_RUNTIME) not in sys.path:
    sys.path.insert(0, str(_RUNTIME))

from skill_wrapper import _classify_error, _run_api  # noqa: E402
from messages import get as _msg  # noqa: E402

SKILL_NAME = "google-workspace"

# C.7 wiring 19/5/2026: mapping error_class deterministico → chiave i18n
# ERR_* per error_code user-facing. Pattern §7.9 (ADR 0101 effetto collaterale).
# Caller riceve sia `error` (template i18n in lingua corrente) sia
# `error_class` (machine-readable per logic deterministico) sia `detail`
# (stderr raw per debug). Lo skill_wrapper esterno emette stderr cruda,
# qui lo traduciamo a vocabolario chiave-stabile.
_ERROR_CLASS_TO_I18N_KEY = {
    "auth_required":       "ERR_PERMISSION_DENIED",
    "not_found":           "ERR_PATH_NOT_FOUND",
    "server_error":        "ERR_EXT_SVC_UNAVAILABLE",
    "rate_limited":        "ERR_EXT_SVC_LIMIT",
    "network":             "ERR_TIMEOUT",
    "missing_dependency":  "ERR_NOT_IMPLEMENTED",
    "invalid_args":        "ERR_INVALID_ARGS",
    "unknown":             "ERR_OP_FAILED",
}


def _i18n_error_for_class(error_class: str, stderr: str, rc: int) -> tuple[str, str]:
    """Ritorna `(error_code, error_text)` per la classe data.
    error_code: chiave i18n stabile (ERR_*).
    error_text: messaggio user-facing localizzato (DEFAULT_LANG).
    """
    code = _ERROR_CLASS_TO_I18N_KEY.get(error_class, "ERR_OP_FAILED")
    # Le ERR_* hanno template parametrizzati o auto-contenuti: ERR_OP_FAILED ha
    # {reason}, ERR_PATH_NOT_FOUND ha {path}, ERR_INVALID_ARGS ha {detail}
    # (mancava → placeholder CRUDO all'utente, §7.13; visto live 10/7 sul 400
    # Photos). Per template senza params i kwargs extra sono ignorati.
    detail = (stderr or "").strip() or f"rc={rc}"
    try:
        text = _msg(code, reason=detail, path=detail, arg=detail, detail=detail)
    except Exception:
        text = _msg(code)
    return code, text

# Error_class che giustificano retry: condizioni temporanee, non
# permanenti (auth_required e invalid_args NON sono qui — fail-fast).
_TRANSIENT_ERROR_CLASSES = ("network", "server_error", "rate_limited")

# SSL handshake error pattern: httplib2 sotto carico, certificato
# riproposto. Non classificati come network/server_error dalla tabella
# `skill_wrapper.ERROR_CLASS_TABLE` — detect via substring nel stderr.
_SSL_PATTERNS = ("SSL", "ASN1", "TLSV", "ssl.SSLError")

# Tentativi totali = 1 (initial) + N (retry). 3 = 1+2 e' il default
# bilanciato fra latenza e copertura transient (oltre raddoppia attese).
DEFAULT_MAX_RETRIES = 2
DEFAULT_TIMEOUT_S = 60
DEFAULT_BACKOFF_BASE_S = 0.5


def _program_refused(rc: int, stderr: str) -> bool:
    """The integration's own program refused the command line this backend
    built (its parser exits 2 after a usage line). The two are parts of the
    same installation: a mismatch is a defect of Metnos, and nothing the
    person can mend by adding details to the request."""
    return rc == 2 and (stderr or "").lstrip().startswith("usage:")


def _is_ssl_error(stderr: str) -> bool:
    if not stderr:
        return False
    return any(p in stderr for p in _SSL_PATTERNS)


def run_with_oauth(
    argv: list[str],
    *,
    executor: str,
    args_base: dict,
    runner: Callable,
    auth_handler: Callable,
    result_kind: str | None = None,
    refresh_token: Callable[[], bool] | None = None,
) -> tuple[dict | list | None, dict | None]:
    """Keep the provider's consent shape on both the preflight and retry paths."""
    on_auth_failure = partial(auth_handler, executor=executor)
    if result_kind is not None:
        on_auth_failure = partial(on_auth_failure, result_kind=result_kind)
    if refresh_token is not None and not refresh_token():
        return None, on_auth_failure(args_base)
    return runner(argv, executor=executor, args_base=args_base,
                  auth_handler=on_auth_failure)


def run_with_retry(
    argv: list[str],
    *,
    executor: str,
    args_base: dict,
    auth_handler: Callable[[dict], dict] | None = None,
    max_retries: int = DEFAULT_MAX_RETRIES,
    timeout_s: int = DEFAULT_TIMEOUT_S,
    skill_name: str = SKILL_NAME,
    backoff_base_s: float = DEFAULT_BACKOFF_BASE_S,
) -> tuple[dict | list | None, dict | None]:
    """Esegue `python google_api.py <argv>` con retry §7.9.

    Args:
      argv: argomenti CLI google_api (es. `["calendar","create",...]`).
      executor: nome executor canonical (per OAuth needs_inputs payload).
      args_base: args originali dell'invoke (per replay post-OAuth).
      auth_handler: callback `(args_base) -> needs_inputs_dict` invocato
        quando `_classify_error == "auth_required"`. Se None, ritorna
        err_obj `{ok:False, error_class:"auth_required", ...}`.
      max_retries: tentativi addizionali oltre il primo (default 2 → 3 totali).
      timeout_s: timeout subprocess per tentativo.
      skill_name: override del default (`"google-workspace"`).

    Returns:
      (data, err): esattamente uno dei due e' None.
      - Success: (parsed_json | {}, None).
      - Auth: (None, auth_handler(args_base)) o err standardizzato.
      - Failure permanente: (None, {ok:False, error, error_class}).

    Determinismo §7.9: nessun LLM. Retry solo su transient OR SSL.
    """
    skill_root = _skill_root()
    api_script = skill_root / "scripts" / "google_api.py"
    last_err: dict | None = None

    for _attempt in range(max_retries + 1):
        rc, stdout, stderr = _run_api(api_script, argv,
                                       skill_name=skill_name,
                                       timeout_s=timeout_s)
        if rc == 0:
            if not stdout.strip():
                return {}, None
            try:
                return json.loads(stdout), None
            except json.JSONDecodeError as ex:
                last_err = {"ok": False,
                            "error": f"invalid JSON da google_api: {ex}",
                            "error_class": "server_error"}
                if _attempt < max_retries and backoff_base_s > 0:
                    time.sleep(min(4.0, backoff_base_s * (2 ** _attempt)))
                continue
        if _program_refused(rc, stderr):
            return None, {"ok": False, "error_class": "exception",
                          "error_code": "ERR_PROVIDER_PROGRAM_REFUSED",
                          "error": _msg("ERR_PROVIDER_PROGRAM_REFUSED"),
                          "detail": (stderr or "").strip()}
        ec = _classify_error(rc, stderr)
        err_code, err_text = _i18n_error_for_class(ec, stderr, rc)
        if ec == "auth_required":
            if auth_handler is not None:
                return None, auth_handler(args_base)
            return None, {"ok": False, "error_class": "auth_required",
                          "error_code": err_code, "error": err_text,
                          "detail": (stderr or "").strip() or f"rc={rc}"}
        last_err = {"ok": False, "error_class": ec,
                    "error_code": err_code, "error": err_text,
                    "detail": (stderr or "").strip() or f"rc={rc}"}
        # Retry solo su transient OR SSL handshake. Altri errori (e.g.
        # invalid_args, not_found) sono permanenti → fail-fast.
        if ec not in _TRANSIENT_ERROR_CLASSES and not _is_ssl_error(stderr):
            return None, last_err
        if _attempt < max_retries and backoff_base_s > 0:
            time.sleep(min(4.0, backoff_base_s * (2 ** _attempt)))
    return None, last_err


def _skill_root() -> Path:
    """Resolve the versioned bundle code, separately from OAuth state.

    The runner executes the first-party script shipped by the current Metnos
    checkout. ``_run_api`` still injects the user's ``METNOS_SKILL_HOME`` so
    tokens and client secrets remain private and user-scoped.
    """
    from skill_wrapper import _skill_code_home
    return _skill_code_home(SKILL_NAME)
