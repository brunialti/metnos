# SPDX-License-Identifier: MIT
"""Metnos installer — orchestrator.

Invoked by ``install/bootstrap.sh`` after the venv is ready, OR directly
as ``python -m install`` from a clone when the venv is already populated.

The supported flow has six resumable phases::

  1 bootstrap   pre-flight + python deps + runtime dirs
  2 infra       BGE-M3 model + optional services (llama.cpp, VLM, photon, …)
  3 code        source verification + initial stores + executor signing
  4 secrets     admin key and optional accounts
  5 systemd     signed services + reachability tests
  6 firstboot   first access link and skills

Each phase runs at most once unless its sentinel is missing or
``--force-phase N`` is passed.
"""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass

from . import disclaimer, i18n, services, state, ui

# Phase registry: (number, module-name, human-name)
_PHASES = [
    (1, "phase1_bootstrap", "Bootstrap"),
    (2, "phase2_infra",     "Infrastructure"),
    (3, "phase3_code",      "Metnos code"),
    (4, "phase4_secrets",   "Sensitive data"),
    (5, "phase5_systemd",   "Systemd services"),
    (6, "phase6_firstboot", "First boot"),
]


@dataclass
class Args:
    check: bool
    resume: bool
    force: bool
    force_phase: int | None
    only_phase: int | None
    yes: bool
    skip: list[str]


def _parse() -> Args:
    p = argparse.ArgumentParser(
        prog="metnos-installer",
        description="Install Metnos on this machine. Idempotent — safe to re-run.",
    )
    p.add_argument("--check", action="store_true",
                   help="Check requirements and configured services without running install phases.")
    p.add_argument("--resume", action="store_true",
                   help="Skip phases whose sentinel exists (default behaviour).")
    p.add_argument("--force", action="store_true",
                   help="Continue despite some phase 1 failures. Does not bypass platform or release checks.")
    p.add_argument("--force-phase", type=int, choices=range(0, 7), metavar="N",
                   help="Re-run phase N (0 = disclaimer) by clearing its sentinel first.")
    p.add_argument("--only-phase", type=int, choices=range(1, 7), metavar="N",
                   help="Run only phase N and stop. Other phases unchanged.")
    p.add_argument("--yes", "-y", action="store_true",
                   help="Use defaults after prior consent. Skip optional accounts. Explicit paid settings in the profile still apply. sudo may still prompt.")
    p.add_argument("--skip", action="append", default=[], metavar="COMPONENT",
                   help="Unsupported for signed installations; use services.toml for existing services.")
    ns = p.parse_args()
    return Args(
        check=ns.check,
        resume=ns.resume,
        force=ns.force,
        force_phase=ns.force_phase,
        only_phase=ns.only_phase,
        yes=ns.yes,
        skip=list(ns.skip),
    )


def _welcome(args: Args, profile: dict) -> None:
    paid = bool(profile.get("llm", {}).get("frontier"))
    ui.plan(
        i18n.t("profile_existing", names=", ".join(sorted(profile))) if profile else i18n.t("profile_local"),
        i18n.t("p4_frontier" if paid else "profile_tip"), warning=paid, only=args.only_phase,
    )


def _gate_language_and_disclaimer(args: Args) -> str:
    """Ask language, show the POC disclaimer, demand explicit acceptance.

    Runs once per fresh install (sentinel under $METNOS_STATE). On
    re-run, skips to the next phase. Aborts the install if the user
    does not type the expected acceptance token.

    Returns the chosen locale ('en' or 'it').
    """
    existing = disclaimer.read_language_selection()
    if existing and disclaimer.already_accepted():
        disclaimer.persist_localization_request(existing)
        ui.info(i18n.t(
            "main_disclaimer_already", existing=existing.instance_lang,
        ))
        return existing.instance_lang

    if args.yes:
        ui.fail(i18n.t("main_disclaimer_needs_interactive"))

    selection = disclaimer.ask_language()
    if not disclaimer.show_and_confirm(selection):
        ui.fail(i18n.t("main_disclaimer_not_accepted"), exit_code=3)
    disclaimer.persist_localization_request(selection)
    ui.ok(i18n.t(
        "main_disclaimer_accepted", lang=selection.instance_lang,
    ))
    return selection.instance_lang


def _confirm_proceed(args: Args) -> bool:
    if args.yes:
        return True
    return ui.confirm(i18n.t("main_confirm_proceed"), default=True)


def _phase_module(mod_name: str):
    if mod_name == "phase1_bootstrap":
        from .phases import phase1_bootstrap
        return phase1_bootstrap
    if mod_name == "phase2_infra":
        from .phases import phase2_infra
        return phase2_infra
    if mod_name == "phase3_code":
        from .phases import phase3_code
        return phase3_code
    if mod_name == "phase4_secrets":
        from .phases import phase4_secrets
        return phase4_secrets
    if mod_name == "phase5_systemd":
        from .phases import phase5_systemd
        return phase5_systemd
    if mod_name == "phase6_firstboot":
        from .phases import phase6_firstboot
        return phase6_firstboot
    raise ImportError(f"unsupported install phase: {mod_name}")


def _run_phase(num: int, mod_name: str, human_name: str, args: Args) -> bool:
    title = i18n.t(f"phase_{num}")
    if state.is_done(num) and args.force_phase != num:
        if num in {2, 5}:
            profile = services.load()
            record = state.load(num)
            recorded = record.notes.get("services_profile") if record else None
            if (profile or recorded) and recorded != services.fingerprint(profile):
                ui.fail(i18n.t("services_changed"))
        ui.info(i18n.t("main_phase_already_done", num=num, human_name=title))
        return True
    if args.force_phase == num:
        state.clear(num)
        ui.info(i18n.t("main_phase_force", num=num))

    rec = state.start(num, human_name)
    try:
        mod = _phase_module(mod_name)
    except ImportError as e:
        ui.warn(i18n.t("main_phase_not_implemented", num=num, mod_name=mod_name, err=e))
        return False  # Not fatal — we may be on an early dev cut

    try:
        notes = mod.run(args) or {}
    except (KeyboardInterrupt, EOFError):
        ui.warn(i18n.t("main_phase_interrupted", num=num))
        return False
    except Exception as e:
        ui.fail(i18n.t("main_phase_failed", num=num, etype=type(e).__name__, err=e))
        return False

    state.commit(rec, notes)
    ui.summary_panel(state.summary())
    return True


def main() -> int:
    try:
        return _install(_parse())
    except (KeyboardInterrupt, EOFError):
        ui.warn(i18n.t("stopped"))
        return 2


def _install(args: Args) -> int:
    try:
        profile = services.load()
        services.validate_choices(profile, args)
        if args.skip:
            ui.fail(i18n.t("managed_skip"))
    except ValueError as exc:
        ui.fail(str(exc))

    # --check: pre-flight only. Runs the resource checks and exits WITHOUT
    # writing anything (no disclaimer sentinel, no state dirs, no models) — runs
    # before _welcome()/the disclaimer gate exactly so it stays read-only.
    if args.check:
        from . import preflight
        ui.banner(i18n.t("check_title"), i18n.t("check_intro"))
        ok = preflight.run_all(min_disk_gb=8, profile=profile)
        try:
            if profile:
                ui.step(i18n.t("profile_check", names=", ".join(sorted(profile))))
            services.probe(profile)
        except ValueError as exc:
            ui.warn(str(exc))
            ok = False
        if ok:
            ui.ok(i18n.t("check_passed"))
        else:
            ui.warn(i18n.t("check_failed"))
        return 0 if ok else 1

    # Disclaimer + language must be accepted before anything else.
    # On re-run, skipped via the disclaimer sentinel.
    if args.force_phase == 0:
        # Clear sentinel to force re-show
        from pathlib import Path
        Path(os.environ.get("METNOS_USER_STATE", str(Path.home() / ".local" / "state" / "metnos"))
             ).joinpath("install", "disclaimer.accepted").unlink(missing_ok=True)
    _gate_language_and_disclaimer(args)
    _welcome(args, profile)

    if not _confirm_proceed(args):
        ui.info(i18n.t("main_aborted"))
        return 0

    from . import managed_install
    try:
        result = managed_install.launch(args, profile)
    except OSError as exc:
        ui.fail(i18n.t("managed_failed", reason=str(exc)))
    if result:
        ui.warn(i18n.t("resume_hint"))
    return result


if __name__ == "__main__":
    sys.exit(main())
