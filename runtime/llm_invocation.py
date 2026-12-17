"""Common observation boundary for every generative model transport.

HTTP providers, vision and the deterministic subprocess enter here once per
attempt. Logical policy is resolved before entry. This module does no I/O;
Monitor's collector owns persistence and child transport owns attribution.
"""
from __future__ import annotations

import functools
import http.client
import os
import subprocess
from contextlib import contextmanager
from contextvars import ContextVar

from monitor_capture import call_scope as _monitor_scope, observe_response

_local_models_only = ContextVar("local_models_only", default=False)
_DENY_EXTERNAL_ENV = "METNOS_DENY_EXTERNAL_MODELS"


class ExternalModelDenied(RuntimeError):
    """The current run forbids external models; no fallback is implied."""


class ProviderError(Exception):
    pass


class LocalModelUnavailable(ProviderError):
    """A local invocation failed. The cause is for internal classification."""


class SchemaResponseError(ProviderError):
    def __init__(self, code: str, *, stalled: bool = False):
        super().__init__(code)
        self.code = code
        self.stalled = stalled


def external_models_denied() -> bool:
    return _local_models_only.get() or os.environ.get(_DENY_EXTERNAL_ENV) == "1"


@contextmanager
def local_models_only():
    """Restrict this context without changing other turns or the process env."""
    token = _local_models_only.set(True)
    try:
        yield
    finally:
        _local_models_only.reset(token)


def child_model_environment() -> dict[str, str]:
    """A child can inherit a restriction, never obtain permission from it."""
    return {_DENY_EXTERNAL_ENV: "1"} if external_models_denied() else {}


def require_model_mode(mode) -> None:
    if external_models_denied() and mode != "local":
        from messages import get as message
        raise ExternalModelDenied(message("ERR_READ_ONLY_EXTERNAL_MODEL"))


@contextmanager
def call_scope(*, provider, model=None, level=None, kind="chat", binding_revision=None,
               mode=None):
    from llm_telemetry import mark_call_started
    from llm_workloads import workload_for_request

    if mode is None:
        from llm_provider import provider_mode
        mode = provider_mode(provider)
    require_model_mode(mode)
    with _monitor_scope(provider=provider, model=model, level=level, kind=kind,
                        workload=workload_for_request(level),
                        binding_revision=binding_revision) as observation:
        if observation is not None:
            observation["service"] = provider
        mark_call_started()
        try:
            yield observation
        except SchemaResponseError as exc:
            if observation is not None:
                observation["error_code"] = exc.code
            raise
        except LocalModelUnavailable:
            raise
        except (ProviderError, OSError, http.client.HTTPException, subprocess.SubprocessError,
                ValueError) as exc:
            if mode != "local":
                raise
            from messages import get as message
            raise LocalModelUnavailable(message("ERR_LLM_UNAVAILABLE")) from exc


def provider_call(provider):
    def decorate(function):
        @functools.wraps(function)
        def wrapped(self, *args, **kwargs):
            from llm_telemetry import current_tier

            tools = kwargs.get("expect_tools") is True or (len(args) > 1 and args[1] is True) or (
                args and isinstance(args[0], dict) and bool(args[0].get("tools")))
            with call_scope(provider=provider, model=self.model, level=current_tier(),
                            kind="tools" if tools else "chat",
                            mode=getattr(self, "mode", None),
                            binding_revision=getattr(self, "_monitor_binding_revision", None)) as observation:
                if observation is not None:
                    observation.update(service=getattr(self, "service", provider),
                                       fallback_reason=getattr(self, "fallback_reason", None))
                return function(self, *args, **kwargs)
        return wrapped
    return decorate
