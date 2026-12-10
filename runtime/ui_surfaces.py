"""Canonical registry of the Settings surfaces shown by the web chat.

The sidebar and the Tutor consume the same typed data.  Routes, breadcrumbs
and visible-purpose summaries therefore do not drift into separate prompt or
template lists.

DRIFT GUARD: the registry is the curated editorial layer over the template
structure; wording is free, silent divergence is not.  ``validate_surfaces``
recomputes each template's structural fingerprint (its literal ``<th>`` row,
including ``msg()`` i18n keys) and fails when it no longer matches the
declared ``structure_sha``.  After editing a Settings page run
``python3 runtime/ui_surfaces.py``: it prints the current fingerprints and
the extracted columns, so updating the registry is a prompted diff review,
not an act of memory.  Route parity with the admitted GET routes is enforced
by the same validator.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import config as _C


_SECTIONS = {
    "activity": "UI_SECTION_ACTIVITY_LABEL",
    "monitor": "UI_SECTION_MONITOR_LABEL",
    "lifecycle": "UI_SECTION_LIFECYCLE_LABEL",
    "memory": "UI_SECTION_MEMORY_LABEL",
    "system": "UI_SECTION_SYSTEM_LABEL",
}
_BREADCRUMB_ROOT = "UI_SETTINGS_BREADCRUMB_ROOT"

TextLookup = Callable[[str, str], str]


def _localized(key: str, lang: str, *, fallback: bool = True) -> str:
    import i18n

    language = i18n.normalize_language(lang) or i18n.current_lang()
    row = i18n.resource_for_language(
        key, language, fallback=fallback, ready_only=True,
    )
    return row["text"] if row else f"<missing:{key}>"


def _numbered_keys(
    surface: str, field: str, count: int, *shared: tuple[int, str],
) -> tuple[str, ...]:
    prefix = f"UI_SURFACE_{surface.replace('-', '_').upper()}_{field}"
    keys = [f"{prefix}_{index}" for index in range(count)]
    for index, key in shared:
        keys[index] = key
    return tuple(keys)


@dataclass(frozen=True, slots=True)
class UiSurfaceSpec:
    key: str
    section: str
    route: str
    label_key: str
    summary_key: str
    visible_keys: tuple[str, ...] = ()
    controls_keys: tuple[str, ...] = ()
    procedure_keys: tuple[str, ...] = ()
    stop_keys: tuple[str, ...] = ()
    audience: str = "instance_admin"
    # `audience` governs page ACCESS (every /admin route stays admin-only);
    # `knowledge_audience` governs who may LEARN the surface's content via the
    # Tutor, mirroring the per-card `audience_minima` contract ratified in F1.
    knowledge_audience: str = "instance_admin"
    # Template backing this surface; empty means `<key>.html` with dashes
    # mapped to underscores.  `structure_sha` is the fingerprint of the
    # template's literal header row: see DRIFT GUARD in the module docstring.
    template: str = ""
    structure_sha: str = ""
    # Signed Tutor projection: closed read-only probes admitted when this
    # surface is selected.  IDs are validated against tutor.probes at build.
    probe_refs: tuple[str, ...] = ()

    def label(self, lang: str, *, lookup: TextLookup = _localized) -> str:
        return lookup(self.label_key, lang)

    def summary(self, lang: str, *, lookup: TextLookup = _localized) -> str:
        return lookup(self.summary_key, lang)

    def visible(self, lang: str) -> tuple[str, ...]:
        return tuple(_localized(key, lang) for key in self.visible_keys)

    def controls(self, lang: str) -> tuple[str, ...]:
        return tuple(_localized(key, lang) for key in self.controls_keys)

    def procedure(self, lang: str) -> tuple[str, ...]:
        return tuple(_localized(key, lang) for key in self.procedure_keys)

    def stop_conditions(self, lang: str) -> tuple[str, ...]:
        return tuple(_localized(key, lang) for key in self.stop_keys)

    def breadcrumb(self, lang: str, *, lookup: TextLookup = _localized) -> str:
        parts = [lookup(_BREADCRUMB_ROOT, lang)]
        if self.section:
            parts.append(lookup(_SECTIONS[self.section], lang))
        if self.route != "/admin":
            parts.append(self.label(lang, lookup=lookup))
        return " > ".join(parts)

    def text_keys(self) -> tuple[str, ...]:
        return (
            self.label_key, self.summary_key, *self.visible_keys,
            *self.controls_keys, *self.procedure_keys, *self.stop_keys,
        )


SURFACES: tuple[UiSurfaceSpec, ...] = (
    UiSurfaceSpec(
        "settings", "", "/admin",
        "UI_SURFACE_SETTINGS_LABEL",
        "UI_SURFACE_SETTINGS_SUMMARY",
        visible_keys=_numbered_keys("settings", "VISIBLE", 7),
        controls_keys=_numbered_keys("settings", "CONTROLS", 1),
        template="dashboard.html",
    ),
    UiSurfaceSpec(
        "turns", "activity", "/admin/turns",
        "UI_SURFACE_TURNS_LABEL",
        "UI_SURFACE_TURNS_SUMMARY",
        visible_keys=_numbered_keys("turns", "VISIBLE", 9),
        structure_sha="2e3818eba240",
    ),
    UiSurfaceSpec(
        "runs", "activity", "/admin/runs",
        "UI_SURFACE_RUNS_LABEL",
        "UI_SURFACE_RUNS_SUMMARY",
        visible_keys=_numbered_keys("runs", "VISIBLE", 6),
        controls_keys=_numbered_keys("runs", "CONTROLS", 1),
        structure_sha="eb12f98ec666",
        probe_refs=("scheduler_health",),
    ),
    UiSurfaceSpec(
        "timers", "activity", "/admin/timers",
        "UI_SURFACE_TIMERS_LABEL",
        "UI_SURFACE_TIMERS_SUMMARY",
        visible_keys=_numbered_keys("timers", "VISIBLE", 7),
        controls_keys=_numbered_keys("timers", "CONTROLS", 3),
        probe_refs=("scheduler_health",),
    ),
    UiSurfaceSpec(
        "changes", "lifecycle", "/admin/changes",
        "UI_SURFACE_CHANGES_LABEL",
        "UI_SURFACE_CHANGES_SUMMARY",
        visible_keys=_numbered_keys("changes", "VISIBLE", 12),
        controls_keys=_numbered_keys("changes", "CONTROLS", 13),
        procedure_keys=_numbered_keys("changes", "PROCEDURE", 14),
        stop_keys=_numbered_keys("changes", "STOP", 2),
        structure_sha="9bf76e2869d2",
    ),
    UiSurfaceSpec(
        "executors", "lifecycle", "/admin/executors",
        "UI_SURFACE_EXECUTORS_LABEL",
        "UI_SURFACE_EXECUTORS_SUMMARY",
        visible_keys=_numbered_keys("executors", "VISIBLE", 11),
        controls_keys=_numbered_keys("executors", "CONTROLS", 1),
        structure_sha="2209f7e5688d",
        probe_refs=("admitted_executor_state",),
    ),
    UiSurfaceSpec(
        "monitor", "monitor", "/admin/monitor",
        "UI_MONITOR_OVERVIEW",
        "UI_MONITOR_OVERVIEW_HELP",
        visible_keys=_numbered_keys("monitor", "VISIBLE", 6),
        controls_keys=_numbered_keys("monitor", "CONTROLS", 3),
        template="monitor.html",
    ),
    UiSurfaceSpec(
        "monitor-requests", "monitor", "/admin/monitor/requests",
        "UI_MONITOR_REQUESTS",
        "UI_SURFACE_MONITOR_REQUESTS_SUMMARY",
        visible_keys=_numbered_keys(
            "monitor-requests", "VISIBLE", 7, (2, "UI_SURFACE_MONITOR_VISIBLE_1"),
        ),
        controls_keys=_numbered_keys("monitor-requests", "CONTROLS", 3),
        template="monitor.html",
    ),
    UiSurfaceSpec(
        "monitor-models", "monitor", "/admin/monitor/models",
        "UI_MONITOR_MODELS",
        "UI_SURFACE_MONITOR_MODELS_SUMMARY",
        visible_keys=_numbered_keys("monitor-models", "VISIBLE", 6),
        controls_keys=_numbered_keys(
            "monitor-models", "CONTROLS", 4, (2, "UI_SURFACE_MONITOR_CONTROLS_1"),
        ),
        template="monitor.html",
    ),
    UiSurfaceSpec(
        "executor-stats", "monitor", "/admin/executors/stats",
        "UI_SURFACE_EXECUTOR_STATS_LABEL",
        "UI_SURFACE_EXECUTOR_STATS_SUMMARY",
        visible_keys=_numbered_keys("executor-stats", "VISIBLE", 5),
        controls_keys=_numbered_keys("executor-stats", "CONTROLS", 3),
        template="executors_stats.html",
        structure_sha="2cfb66a7dc8a",
    ),
    UiSurfaceSpec(
        "praxis", "memory", "/admin/praxis",
        "UI_SURFACE_PRAXIS_LABEL",
        "UI_SURFACE_PRAXIS_SUMMARY",
        visible_keys=_numbered_keys("praxis", "VISIBLE", 5),
        controls_keys=_numbered_keys("praxis", "CONTROLS", 3),
        structure_sha="875c62bcd019",
    ),
    UiSurfaceSpec(
        "virt", "system", "/admin/virt",
        "UI_SURFACE_VIRT_LABEL",
        "UI_SURFACE_VIRT_SUMMARY",
        visible_keys=_numbered_keys("virt", "VISIBLE", 9),
        controls_keys=_numbered_keys("virt", "CONTROLS", 5),
        procedure_keys=_numbered_keys("virt", "PROCEDURE", 7),
        stop_keys=_numbered_keys("virt", "STOP", 5),
    ),
    UiSurfaceSpec(
        "services", "system", "/admin/services",
        "UI_SURFACE_SERVICES_LABEL",
        "UI_SURFACE_SERVICES_SUMMARY",
        visible_keys=_numbered_keys("services", "VISIBLE", 9),
        controls_keys=_numbered_keys("services", "CONTROLS", 4),
        probe_refs=("service_health",),
    ),
    UiSurfaceSpec(
        "lre", "system", "/admin/lre",
        "UI_SURFACE_LRE_LABEL",
        "UI_SURFACE_LRE_SUMMARY",
        visible_keys=_numbered_keys("lre", "VISIBLE", 8),
        controls_keys=_numbered_keys("lre", "CONTROLS", 8),
        procedure_keys=_numbered_keys("lre", "PROCEDURE", 6),
        stop_keys=_numbered_keys("lre", "STOP", 3),
        template="durable_workloads.html",
    ),
    UiSurfaceSpec(
        "safety", "system", "/admin/safety",
        "UI_SURFACE_SAFETY_LABEL",
        "UI_SURFACE_SAFETY_SUMMARY",
        visible_keys=_numbered_keys("safety", "VISIBLE", 7),
        controls_keys=_numbered_keys("safety", "CONTROLS", 1),
        structure_sha="26712fcedda1",
    ),
    UiSurfaceSpec(
        "users", "system", "/admin/users",
        "UI_SURFACE_USERS_LABEL",
        "UI_SURFACE_USERS_SUMMARY",
        visible_keys=_numbered_keys("users", "VISIBLE", 5),
        controls_keys=_numbered_keys("users", "CONTROLS", 5),
        procedure_keys=_numbered_keys("users", "PROCEDURE", 6),
        structure_sha="453642d23605",
    ),
    UiSurfaceSpec(
        "credentials", "system", "/admin/credentials",
        "UI_SURFACE_CREDENTIALS_LABEL",
        "UI_SURFACE_CREDENTIALS_SUMMARY",
        visible_keys=_numbered_keys("credentials", "VISIBLE", 1),
        controls_keys=_numbered_keys("credentials", "CONTROLS", 2),
        procedure_keys=_numbered_keys("credentials", "PROCEDURE", 5),
        stop_keys=_numbered_keys("credentials", "STOP", 2),
        template="credentials.html",
        structure_sha="8cc0bf5b682b",
    ),
    UiSurfaceSpec(
        "permissions", "system", "/admin/permissions",
        "UI_SURFACE_PERMISSIONS_LABEL",
        "UI_SURFACE_PERMISSIONS_SUMMARY",
        visible_keys=_numbered_keys("permissions", "VISIBLE", 5),
        controls_keys=_numbered_keys("permissions", "CONTROLS", 4),
        knowledge_audience="user",
        template="filesystem_permissions.html",
        structure_sha="1d2072bd6e9d",
    ),
    UiSurfaceSpec(
        "devices", "system", "/admin/devices",
        "UI_SURFACE_DEVICES_LABEL",
        "UI_SURFACE_DEVICES_SUMMARY",
        visible_keys=_numbered_keys("devices", "VISIBLE", 8),
        controls_keys=_numbered_keys("devices", "CONTROLS", 4),
        knowledge_audience="user",
        structure_sha="87895346b83f",
    ),
)


_TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
_TEMPLATE_TH = re.compile(r"<th[^>]*>([^<]*)</th>")


def template_structure(surface: UiSurfaceSpec) -> tuple[str, ...] | None:
    """Extract the literal header row of the surface's template.

    Returns None when the template is missing or exposes no literal table
    header (dynamic pages); the drift guard then does not apply.
    """

    name = surface.template or f"{surface.key.replace('-', '_')}.html"
    path = _TEMPLATE_DIR / name
    if not path.is_file():
        return None
    texts = tuple(
        text.strip() for text in _TEMPLATE_TH.findall(
            path.read_text(encoding="utf-8"))
        if text.strip()
    )
    return texts or None


def structure_fingerprint(surface: UiSurfaceSpec) -> str | None:
    structure = template_structure(surface)
    if structure is None:
        return None
    digest = hashlib.sha256(" | ".join(structure).encode("utf-8"))
    return digest.hexdigest()[:12]


def catalog() -> tuple[UiSurfaceSpec, ...]:
    return SURFACES


def _surface_content_keys() -> tuple[str, ...]:
    keys = [_SECTIONS[section] for section in sorted(_SECTIONS)]
    for surface in SURFACES:
        keys.extend(surface.text_keys())
    return tuple(dict.fromkeys(keys))


def localization_keys() -> tuple[str, ...]:
    """Enumerate the message keys used by the registry and its navigation."""
    return (*_surface_content_keys(), _BREADCRUMB_ROOT)


def localization_inventory(source_lang: str) -> tuple[tuple[str, str], ...]:
    """Render the surface and section texts, excluding the breadcrumb root."""
    return tuple(
        (key, _localized(key, source_lang, fallback=False))
        for key in _surface_content_keys()
    )


def by_key(key: str) -> UiSurfaceSpec:
    return next(surface for surface in SURFACES if surface.key == key)


def settings_navigation(
    lang: str = _C.BOOTSTRAP_LANGUAGE, *, lookup: TextLookup = _localized,
) -> tuple[dict, ...]:
    """Navigation view consumed directly by the Settings base template."""

    groups = [{
        "key": "root", "label": "",
        "items": tuple(surface for surface in SURFACES if not surface.section),
    }]
    for key, label_key in _SECTIONS.items():
        groups.append({
            "key": key,
            "label": lookup(label_key, lang),
            "items": tuple(surface for surface in SURFACES
                           if surface.section == key),
        })
    return tuple(groups)


def validate_surfaces() -> tuple[str, ...]:
    """Check registry uniqueness and parity with the admitted GET routes."""

    from http_routes_admin import ROUTES

    findings: list[str] = []
    keys = [surface.key for surface in SURFACES]
    routes = [surface.route for surface in SURFACES]
    if len(keys) != len(set(keys)):
        findings.append("duplicate_key")
    if len(routes) != len(set(routes)):
        findings.append("duplicate_route")
    admitted = {route for method, route, _handler in ROUTES if method == "GET"}
    try:
        from tutor.probes import registered_probe_ids
        admitted_probes = registered_probe_ids()
    except ImportError:
        admitted_probes = frozenset()
    for surface in SURFACES:
        if surface.route not in admitted:
            findings.append(f"missing_route:{surface.key}:{surface.route}")
        if surface.audience != "instance_admin":
            findings.append(f"unsafe_audience:{surface.key}")
        if surface.knowledge_audience not in ("user", "instance_admin"):
            findings.append(f"invalid_knowledge_audience:{surface.key}")
        computed = structure_fingerprint(surface)
        if computed is None:
            if surface.structure_sha:
                findings.append(f"ui_drift:{surface.key}:template_unreadable")
        elif not surface.structure_sha:
            findings.append(f"missing_structure_sha:{surface.key}")
        elif computed != surface.structure_sha:
            findings.append(f"ui_drift:{surface.key}")
        if not surface.summary_key:
            findings.append(f"missing_summary:{surface.key}")
        if not surface.visible_keys:
            findings.append(f"missing_visible_content:{surface.key}")
        for probe_id in surface.probe_refs:
            if probe_id not in admitted_probes:
                findings.append(f"unknown_probe:{surface.key}:{probe_id}")
    return tuple(findings)


if __name__ == "__main__":
    # Refresh helper for the drift guard: after editing a Settings template,
    # run this, review the printed columns, update the registry entry and its
    # `structure_sha` accordingly.
    for _surface in SURFACES:
        _fingerprint = structure_fingerprint(_surface)
        _structure = template_structure(_surface) or ()
        state = "no-literal-header" if _fingerprint is None else _fingerprint
        marker = ""
        if _fingerprint is not None and _fingerprint != _surface.structure_sha:
            marker = "  <-- AGGIORNARE structure_sha"
        print(f"{_surface.key:16s} {state:18s}{marker}")
        if _structure:
            print(f"  colonne: {', '.join(_structure)}")
