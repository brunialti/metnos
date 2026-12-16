# SPDX-License-Identifier: MIT
"""The guided installer always speaks English, independently of the app."""
from __future__ import annotations


_CATALOG: dict[str, str] = {
    "managed_adopt": (
        "Verifying the release and registering its initial catalog. This can take several minutes."
    ),
    "managed_activate": "Activating the verified services. This can take several minutes.",
    "managed_skip": (
        "The signed installation requires every service. Configure existing services in services.toml"
        " before installing; --skip is not supported."
    ),
    "managed_consent": "Installation consent is missing. Restart the installer interactively.",
    "managed_privilege": (
        "System installation needs administrator access. Your dialogs continue under the separate "
        "Metnos service account."
    ),
    "managed_prerequisites": (
        "Required system programs are missing: {paths}. See install/README.md. "
        "For the full local setup, list the packages with\nbash install/bootstrap.sh --packages"
    ),
    "managed_profile_changed": (
        "The service profile differs from the prepared installation. Restore its services.toml. A "
        "different profile requires a new signed release."
    ),
    "managed_previous_phases": (
        "Earlier installation phases are incomplete. Rerun without --only-phase to resume them first."
    ),
    "managed_http_binding": (
        "This signed release serves the Web UI on port 8770 on the server’s network interfaces. Use "
        "it on a trusted private network."
    ),
    "managed_health": "Verify signed services and configured external services",
    "managed_http_failed": (
        "The signed HTTP service did not become ready. Inspect the system journal, fix the reported "
        "error and rerun the installer."
    ),
    "managed_complete": "Installation complete",
    "managed_inspect": (
        "To replace the private link, run\nbash install/bootstrap.sh --force-phase 6"
    ),
    "managed_failed": "Installation stopped: {reason}. Correct the error and rerun to resume.",
    "services_invalid": (
        "Invalid {path}: use documented service sections and HTTP(S) URLs without credentials, query "
        "or fragment."
    ),
    "services_local_conflict": (
        "A service already answers at {endpoint}. Declare it in services.toml to reuse it, then rerun"
        " the installer."
    ),
    "services_skip_unknown": (
        "Unknown optional components for --skip: {names}. Choose searxng, photon, vlm or playwright."
    ),
    "services_skip_conflict": (
        "Services configured but also excluded with --skip: {names}. Remove one of the conflicting "
        "choices."
    ),
    "services_unavailable": (
        "Service {name} at {url} is unavailable or incompatible. Check its URL, protocol and model ID"
        " in services.toml; no local or cloud replacement was selected."
    ),
    "services_changed": (
        "Service configuration changed or phase 2 is incomplete. Resume with the original "
        "services.toml. Changing installed services requires a new signed release."
    ),
    "services_unit_conflict": (
        "Local unit {unit} already exists for an external service. Stop and remove that local unit "
        "explicitly before switching; the installer does not remove existing services."
    ),
    "services_local_llm_failed": (
        "The local model could not be installed and started. Fix the reported prerequisite or "
        "configure an existing server in services.toml, then rerun phase 2. No cloud fallback."
    ),
    "services_frontier_prompt": "Also allow paid Anthropic requests? You will need an API key.",
    "captcha_grid_prompt": (
        "Download the optional reCAPTCHA image-grid classifier from Hugging Face? "
        "(recaptcha-classification-57k by DannyLuna, MIT license, ~109 MB; without it, image grids "
        "are left to you)"
    ),
    "captcha_grid_failed": (
        "The reCAPTCHA image-grid classifier could not be downloaded. Installation continues; image "
        "grids are left to you."
    ),
    "services_local_install": (
        "Local installation: {name} ({size}). Existing services can be selected in services.toml "
        "before installation."
    ),
    "services_local_failed": (
        "Local component {name} could not be prepared ({status}). Fix the reported prerequisite and "
        "rerun the installer."
    ),
    "main_welcome_title": "Your installation plan",
    "main_welcome_subtitle": "Self-hosted AI agent · MIT · metnos.com",
    "main_welcome_intro": (
        "Choose no to change the plan. To resume, run\nbash install/bootstrap.sh"
    ),
    "main_disclaimer_already": (
        "Notice previously accepted. Metnos interface language · {existing}. Re-show with "
        "--force-phase 0."
    ),
    "main_disclaimer_needs_interactive": (
        "The POC disclaimer must be accepted interactively at least once. Re-run without --yes, "
        "accept, then re-add --yes for subsequent runs."
    ),
    "main_disclaimer_not_accepted": "Disclaimer not accepted — aborting installation.",
    "main_disclaimer_accepted": "Notice accepted. Metnos interface language · {lang}",
    "main_confirm_proceed": "Proceed with this plan?",
    "main_phase_already_done": "Phase {num} ({human_name}) already done — skipping",
    "main_phase_force": "--force-phase {num}: sentinel cleared, re-running",
    "main_phase_not_implemented": "Phase {num} module not implemented yet ({mod_name}): {err}",
    "main_phase_interrupted": "\nPhase {num} interrupted by user. State preserved; re-run to resume.",
    "main_phase_failed": "Phase {num} failed: {etype}: {err}",
    "main_phase_complete": "Phase {num} ({human_name}) complete",
    "main_aborted": "Aborted.",
    "main_abort_at_phase": "Aborting at this phase. Re-run installer to resume.",
    "main_done_title": "Install complete",
    "main_done_subtitle": "Verify the service with\nsystemctl --user status metnos-http",
    "p1_banner_title": "Phase 1 — Bootstrap",
    "p1_banner_subtitle": "Pre-flight checks + Python dependencies + runtime directories",
    "p1_pip_not_found": "pip not found at {pip} — was bootstrap.sh run?",
    "p1_dep_install_failed": "failed to install {dep}: {reason}",
    "p1_dep_timeout": "Timed out installing {dep}. Installation stopped; check the network and retry.",
    "p1_deps_verified": (
        "{count} release dependencies installed or already present at their required versions"
    ),
    "p1_step_preflight": "Running pre-flight checks",
    "p1_preflight_failed": (
        "Pre-flight failed. Re-run with --force to ignore (not recommended) or fix the issues above."
    ),
    "p1_step_dirs": "Creating runtime directory layout",
    "p1_dirs_ready": "{count} directories ready",
    "p1_step_deps": "Installing {count} Python dependencies (this can take a few minutes)",
    "p1_deps_done": "{installed} installed, {skipped} already present",
    "p1_step_imports": "Verifying core imports",
    "p1_imports_ok": "Core modules importable",
    "p1_import_failure": "import failure: {err}",
    "p1_progress_deps": "Installing Python dependencies",
    "p2_tuning_notice": (
        "  [bold yellow]Tuning notice[/bold yellow]\n  [yellow]The default tier configuration has been"
        " tested end-to-end.[/yellow]\n  [yellow]Alternative models work — but their effects are not "
        "predicted.[/yellow]\n  [dim]Use the defaults first. Swap one tier at a time afterwards "
        "via[/dim]\n  [dim]~/.config/metnos/llm_tiers.toml. Canonical defaults: "
        "runtime/llm_router.py::DEFAULT_TIERS.[/dim]"
    ),
    "p2_tiers_exists": "{path} already exists — leaving in place. Edit by hand to change tiers.",
    "p2_tiers_wrote": "wrote {path}",
    "p2_local_tiers_head": (
        "  [bold]Local tiers[/bold] · fast (micro / procedural / fidelity) / middle / wise / creative"
    ),
    "p2_local_tiers_desc": (
        "  [dim]One llama-server may serve every local role; each role keeps its own configured "
        "policy.[/dim]\n  [dim]Concrete bindings and policies: "
        "runtime/llm_router.py::DEFAULT_TIERS.[/dim]"
    ),
    "p2_endpoint_alive": "an LLM endpoint already answers at {endpoint} — wiring the local tiers to it",
    "p2_yes_defer_frontier": (
        "--yes and no local LLM serving: deferring local tiers to the frontier API. Provision a local"
        " model later with `python install/llm_manager.py provision --yes`."
    ),
    "p2_recommended_model": (
        "  [bold]Recommended local model[/bold]: {model} [dim](backend {backend}, memory budget "
        "~{budget} GB, wise-capable: {wise})[/dim]"
    ),
    "p2_model_none_feasible": "(none feasible)",
    "p2_no_model_fits": "No local model fits this hardware — the local tiers will use the frontier API.",
    "p2_confirm_provision": "Provision the local model now (recommended)?",
    "p2_skip_provision": (
        "Skipping local provisioning — every planner turn will hit the frontier API (higher latency "
        "and cost)."
    ),
    "p2_provision_ok": "local LLM provisioned and verified",
    "p2_provision_failed": (
        "local provisioning did not complete — falling back to frontier for now. Re-run: `python "
        "install/llm_manager.py provision --yes`."
    ),
    "p2_frontier_head": "  [bold]Frontier tier[/bold] · hard synthesis, consult_frontier",
    "p2_frontier_desc": (
        "  [dim]Cloud API (Anthropic Opus by default). The API key is collected in the next "
        "phase.[/dim]"
    ),
    "p2_frontier_confirm": "Use Anthropic for the frontier tier?",
    "p2_optional_skip_flag": "{label}: skipping (--skip {key})",
    "p2_optional_head": "\n  [bold]{label}[/bold] · {size}",
    "p2_optional_desc": "  [dim]{desc}[/dim]",
    "p2_optional_confirm": "Install {label}?",
    "p2_optional_scaffold": "{label}: scaffold only — full setup in a follow-up release.",
    "p2_banner_title": "Phase 2 — Infrastructure",
    "p2_banner_subtitle": "Embedder + LLM tier configuration + optional services",
    "p2_step_bge": "Installing BGE-M3 ONNX embedder (mandatory, ~560 MB)",
    "p2_bge_failed": (
        "Could not download {failed}. Check your network and disk space, then run\n"
        "bash install/bootstrap.sh"
    ),
    "p2_opt_vlm_label": "VLM Qwen3-VL-2B",
    "p2_opt_vlm_desc": "Image enrichment — captions for find_images_indices.",
    "p2_opt_photon_label": "Photon offline geocoder",
    "p2_opt_photon_desc": "Offline place lookup (per-country dataset).",
    "p2_opt_searxng_label": "SearXNG search aggregator",
    "p2_opt_searxng_desc": "Self-hosted web search.",
    "p3_sqlite_exists": "{name}: exists, leaving in place",
    "p3_sqlite_placeholder": "created placeholder: {path}",
    "p3_sqlite_initialised": "initialised sqlite: {path}",
    "p3_i18n_exists": "i18n.sqlite: exists, leaving in place",
    "p3_i18n_seeded": "i18n.sqlite seeded from bundled catalog ({n} keys, en+it)",
    "p3_i18n_no_seed": (
        "i18n seed catalog not bundled — created an empty i18n table. User-facing strings may show "
        "<missing:KEY> until the translator runs. Release pipeline should ship "
        "install/data/i18n_seed.sqlite."
    ),
    "p3_source_no_root": "METNOS_INSTALL_ROOT not set — did bootstrap.sh complete?",
    "p3_source_missing": "source tree missing: {missing}",
    "p3_source_complete": "source tree complete at {root}",
    "p3_sign_no_env": "METNOS_INSTALL_ROOT/METNOS_VENV are not set — contract publication cannot continue",
    "p3_sign_failed": "executor contract publication failed: {err}",
    "p3_sign_rc": "contract publication returned {rc}: {out}",
    "p3_sign_done": "executor contracts published and verified",
    "p3_banner_title": "Phase 3 — Metnos code & workspace",
    "p3_banner_subtitle": "Verify source, prepare empty databases",
    "p3_step_verify": "Verifying source tree",
    "p3_step_sqlite": "Initialising empty workspace databases",
    "p3_step_i18n": "Bootstrapping i18n message store",
    "p3_step_sign": "Publishing and verifying executor contracts",
    "p4_admin_key_exists": "admin.key exists, leaving in place: {path}",
    "p4_admin_key_generated": "admin.key generated (256-bit, {path})",
    "p4_cred_stashed": "runtime/credentials not yet available; secret stashed at {path} (mode 0600)",
    "p4_cred_stored": "credential stored: domain={domain}",
    "p4_cred_store_failed": "failed to store credential {domain}: {err}",
    "p4_ask_admin_user": "Admin username (for the web dashboard)",
    "p4_port_in_use_yes": "port {port} is already in use — set METNOS_HTTP_PORT to a free port.",
    "p4_ask_http_port": "HTTP port for the Metnos dashboard (1024-65535)",
    "p4_port_invalid": "'{raw}' is not a valid port (1024-65535) — try again.",
    "p4_port_in_use_confirm": "port {port} looks already in use — use it anyway?",
    "p4_http_host_invalid": "METNOS_HTTP_HOST={value!r} is not an IP address; using the private-LAN default.",
    "p4_http_host_not_private": (
        "METNOS_HTTP_HOST={value!r} is not a usable private IPv4 address; using the private-LAN "
        "default."
    ),
    "p4_http_host_head": "\n  [bold]Web UI reachability[/bold]",
    "p4_http_host_desc": (
        "  [dim]LAN access listens on this host's IPv4 interfaces. Use it only on a trusted private "
        "network and never forward the HTTP port from your router.[/dim]"
    ),
    "p4_http_host_confirm": "Allow devices on your private LAN to open the Web UI?",
    "p4_telegram_head": "\n  [bold]Telegram channel[/bold] (optional)",
    "p4_telegram_desc": (
        "  [dim]Lets you chat with the agent from Telegram. Create a bot at @BotFather and paste its "
        "token.[/dim]"
    ),
    "p4_telegram_confirm": "Configure Telegram now?",
    "p4_telegram_token": "Telegram BOT_TOKEN",
    "p4_telegram_empty": "empty token, skipping Telegram setup",
    "p4_telegram_cred_desc": "Telegram BotFather token",
    "p4_imap_head": "\n  [bold]IMAP mail accounts[/bold] (optional)",
    "p4_imap_confirm_add": "Add a mail account?",
    "p4_imap_label": "Account label (e.g. 'personal', 'work')",
    "p4_imap_host": "IMAP server hostname",
    "p4_imap_user": "IMAP username",
    "p4_imap_password": "IMAP password",
    "p4_imap_cred_desc": "IMAP account: {label}",
    "p4_imap_confirm_another": "Add another account?",
    "p4_apikey_head": "\n  [bold]{provider} API key[/bold] (optional)",
    "p4_apikey_desc": (
        "  [dim]Used for frontier-tier reasoning when explicitly invoked. Read from {env_hint} if not"
        " provided here.[/dim]"
    ),
    "p4_apikey_confirm": "Add a key or token for {provider}?",
    "p4_apikey_ask": "{provider} key or token (hidden)",
    "p4_apikey_cred_desc": "{provider} API key",
    "p4_workspace_head": "\n  [bold]Workspace paths[/bold] (where Metnos may read your files)",
    "p4_workspace_pics": "Pictures directory",
    "p4_workspace_docs": "Documents directory",
    "p4_locale_choice": "Default UI / report language",
    "p4_banner_title": "Phase 4 — Sensitive data",
    "p4_banner_subtitle": "Admin key + optional channel / API credentials (stored encrypted)",
    "p4_yes_skip_all": (
        "Running with --yes: every optional integration will be skipped. Use `metnos-cli credentials "
        "add` later to fill them in."
    ),
    "p4_done": "Phase 4 done — all secrets stored (encrypted where the runtime is available).",
    "p5_missing_template": "missing template: {path}",
    "p5_unit_wrote": "wrote {dest}",
    "p5_banner_title": "Phase 5 — Systemd services",
    "p5_banner_subtitle": "Install user units · enable · health-probe",
    "p5_no_systemctl": "systemctl not found — this installer requires systemd (Linux user session).",
    "p5_templates_missing": "templates dir missing: {dir}",
    "p5_step_http_unit": "Installing metnos-http.service (port {port})",
    "p5_step_telegram_unit": "Installing metnos-telegram-daemon.service",
    "p5_telegram_not_importable": (
        "runtime.channels.daemon not importable — skipping Telegram unit. Once the module ships, "
        "re-run `python -m install --force-phase 5`."
    ),
    "p5_step_daemon_reload": "Reloading systemd user unit catalog",
    "p5_daemon_reload_ok": "daemon-reload OK",
    "p5_http_not_importable": (
        "runtime.metnos_http_server not importable in the venv. Unit file is in place, but enable is "
        "skipped to avoid a failing systemd loop. Re-run phase 5 once runtime/ ships."
    ),
    "p5_required_modules_missing": (
        "Required runtime modules are not importable in the installation environment: {modules}. The "
        "integrated target will not start; repair the environment and re-run phase 5."
    ),
    "p5_lre_config_created": "created the disabled LRE switch: {path}",
    "p5_lre_config_preserved": "preserved the existing LRE configuration: {path}",
    "p5_step_lre_worker": "Starting the disabled-by-default LRE worker",
    "p5_lre_worker_running": "LRE worker available",
    "p5_lre_worker_failed": "LRE worker could not be made available: {detail}",
    "p5_step_enable_http": "Enabling and starting metnos-http.service",
    "p5_enable_failed": "systemctl enable failed: {err}",
    "p5_http_enabled": "metnos-http enabled + started",
    "p5_step_health": "Probing HTTP health endpoint (up to 20s)",
    "p5_health_ok": "http://127.0.0.1:{port}/agent/health responds 200",
    "p5_health_timeout": (
        "health endpoint did not respond within 20s. Check the service with\nsystemctl --user status metnos-http"
    ),
    "p5_step_telegram_start": "Starting metnos-telegram-daemon.service",
    "p5_telegram_start_failed": "telegram daemon failed to start: {err}",
    "p5_telegram_running": "telegram daemon running",
    "p5_linger_tip": (
        "  [bold]Tip:[/bold] to keep Metnos running across reboots even when you don't log in, run "
        "[cyan]sudo loginctl enable-linger $USER[/cyan]."
    ),
    "p5_probe_last_error": "last error: {err}",
    "p5_probe_desc": "Probing {url}",
    "p6_skill_unavailable": "skill selection unavailable ({err}); leaving defaults.",
    "p6_step_skills": "Skills (modular capabilities)",
    "p6_skills_info": "Core features stay on. Other skills wait for their prerequisites.",
    "p6_skill_confirm": "Enable '{name}' (needs {requires})",
    "p6_skill_persist_failed": "could not persist skill '{name}': {err}",
    "p6_skills_enabled": "skills enabled: {skills}",
    "p6_skills_core_only": "(core only)",
    "p6_banner_title": "Phase 6 — First boot",
    "p6_banner_subtitle": "Admin onboarding + summary + next steps",
    "p6_http_not_running": (
        "The HTTP service is not running (phase 5 could not start it). The onboarding URL below would"
        " not resolve yet."
    ),
    "p6_recover_head": "  [bold]To recover:[/bold]",
    "p6_recover_inspect": "    1. Inspect the service\n   [cyan]systemctl status metnos-http.service[/cyan]",
    "p6_recover_logs": "    2. Read the last 50 log entries\n   [cyan]sudo journalctl -u metnos-http.service -n 50[/cyan]",
    "p6_recover_rerun": (
        "    3. After resolving the issue, run\n   [cyan]bash install/bootstrap.sh --force-phase 5[/cyan]"
    ),
    "p6_http_unhealthy": (
        "metnos-http started but did not pass the health probe yet — it may still be warming up. "
        "Check the service with\nsystemctl --user status metnos-http"
    ),
    "p6_onboard_head": "  [bold green]One-shot admin onboarding URL[/bold green] (valid 15 min):",
    "p6_onboard_head_many": (
        "  [bold green]First sign-in · open one of these private links within 15 minutes[/bold green]"
    ),
    "p6_onboard_no_key": "admin.key not found — was phase 4 completed?",
    "p6_onboard_deferred": "Onboarding URL deferred until the service is up (see recovery steps above).",
    "p6_webui_head": "  [bold green]Connect to the Web UI[/bold green]:",
    "p6_webui_local_url": "    • On this server: {url}",
    "p6_webui_lan_url": "    • On the same private LAN: {url}",
    "p6_webui_lan_disabled": "    • Other devices: disabled (loopback-only installation)",
    "p6_webui_lan_missing": (
        "    • No private-LAN IPv4 address was detected; connect the interface and run `ip -brief "
        "address`."
    ),
    "p6_webui_private_warning": (
        "    [yellow]Private LAN only: plain HTTP. Do not port-forward this port or expose it "
        "directly to the Internet.[/yellow]"
    ),
    "p6_webui_keynote": (
        "  Keep the first sign-in link private. To replace it, run from the clone\n"
        "  [cyan]bash install/bootstrap.sh --force-phase 6[/cyan]"
    ),
    "p6_tg_connect_head": "  [bold green]Connect via Telegram[/bold green] (enabled):",
    "p6_tg_connect_1": "    1) On Telegram, open the bot you configured (the one BotFather gave you).",
    "p6_tg_connect_2": "    2) Send /start.",
    "p6_tg_connect_3": "    3) Paste the pairing code shown on the Web UI to link your account.",
    "p6_tg_disabled_head": "  [bold]Telegram[/bold] is not configured. To enable it later:",
    "p6_tg_disabled_1": "    1) Create a bot with @BotFather on Telegram and copy its token.",
    "p6_tg_disabled_2": "    2) Run:  python -m install --force-phase 4   (enter the token)",
    "p6_tg_disabled_3": "    3) Then /start the bot and pair as above.",
    "p6_step_summary": "Writing install summary",
    "p6_summary_at": "summary at {path}",
    "p6_final_done": "  [bold]All done.[/bold] Metnos is installed and running.",
    "p6_final_started": (
        "  [bold]Installed.[/bold] The service started but has not passed its health check yet — give"
        " it a moment, then re-check."
    ),
    "p6_final_not_running": (
        "  [bold yellow]Installed, but the service is not running yet.[/bold yellow] Follow the "
        "recovery steps above before connecting."
    ),
    "p6_final_anytime": "  [dim]Run `cat ~/.local/share/metnos/install_summary.md` anytime.[/dim]",
    "yes": "yes",
    "no": "no",
    "invalid_answer": "Type yes or no, or press Enter for the suggested answer.",
    "invalid_choice": "Choose one of {choices}.",
    "saved_phases": "phases saved",
    "phase_plan": "1 System · 2 Models · 3 Workspace · 4 Accounts · 5 Services · 6 First access",
    "phase_1": "System",
    "phase_2": "Models",
    "phase_3": "Workspace",
    "phase_4": "Accounts",
    "phase_5": "Services",
    "phase_6": "First access",
    "only_phase": "Only phase {num} selected. Required setup and service checks still run.",
    "profile_local": "Local setup. Metnos downloads models and companion services (several GB).",
    "profile_existing": (
        "Using existing services for {names}. Remaining components will be installed locally."
    ),
    "profile_tip": (
        "Already run a service? Configure it before installation using install/SERVICES.md. Paid AI "
        "is optional and off by default."
    ),
    "system_effects": (
        "sudo sets up the metnos account and system services. HTTP on port 8770 listens on all "
        "interfaces. Restrict access to a trusted network first."
    ),
    "stopped": "Installation stopped. To continue, open a terminal and run\nbash install/bootstrap.sh",
    "resume_hint": (
        "Completed phases stay saved. Fix the error above, then run\nbash install/bootstrap.sh"
    ),
    "check_title": "Metnos · System check",
    "check_intro": "No installation phases or service changes. Bootstrap may prepare .venv.",
    "check_passed": "No blockers found in these checks. Review warnings, then run\nbash install/bootstrap.sh",
    "check_failed": "Resolve the blockers above and repeat the check\nbash install/bootstrap.sh --check",
    "profile_check": "Testing configured services · {names}",
    "programs": "Required programs",
    "required": "Blocked",
    "advisory": "Advice",
    "systemd_missing": "Cannot query the system manager. Use a host or VM running systemd and retry.",
    "systemd_version": (
        "Found {detected}. This release supports {versions}. Check for a compatible Metnos release "
        "before installing."
    ),
    "managed_copy": "Preparing a temporary copy of the source.",
    "managed_deps": (
        "Preparing the service environment and verifying packages. This can take several minutes."
    ),
    "managed_prepare": "Preparing local services before activation.",
    "managed_exit": "A setup step stopped (exit code {code}). See the message above.",
    "p2_model": "Recommended here · {model} ({backend}, about {budget} GB available)",
    "p2_model_tip": "Local setup can take several minutes. Leave this terminal open.",
    "p2_prepared": "Local model prepared. The service will start later.",
    "p3_verify_catalog": "Verifying installed tools",
    "p3_step_locale": "Signing your language selection",
    "p3_step_tutor": "Building the help index. This can take a few minutes.",
    "p3_tutor_ok": "Help index verified in {elapsed:.1f} s",
    "p4_send": "Configure SMTP sending for this account?",
    "p4_smtp": "SMTP server hostname",
    "p4_imap_port": "IMAP server port",
    "p4_smtp_port": "SMTP server port",
    "p4_mail_port": "Enter a port between 1 and 65535.",
    "p4_frontier": "You selected the paid Anthropic service. It requires a key to work.",
    "p4_accounts": (
        "Set up optional accounts now (Telegram, email or API keys)? For a first run, press Enter to "
        "skip."
    ),
    "p4_later": "To add accounts later, run this from the same folder\nbash install/bootstrap.sh --force-phase 4",
    "p5_wait": "Waiting for the web interface (up to {seconds} s)",
    "p6_suggested": "Suggested skills · {names}",
    "p6_defaults": "Use these settings? Press Enter to review each skill.",
    "p6_try": "Open the web interface and ask “What can you do?”",
}


def t(key: str, /, **kw) -> str:
    s = _CATALOG.get(key, key)
    try:
        return s.format(**kw) if kw else s
    except (KeyError, IndexError):
        return s
