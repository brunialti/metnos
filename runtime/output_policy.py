# SPDX-License-Identifier: MIT
"""output_policy.py — modalità di presentazione DETERMINISTICA.

La modalità di output NON è scelta dall'LLM-proposer: è una funzione pura di
  (intent_class, data_kind)
dove:
  - intent_class deriva da intent.verb + marker COUNT/VISUALIZE sulla query;
  - data_kind deriva dal NOME del producer terminale (segmento oggetto, vocab).

Sorgente di verità: internal/reports/output_presentation_matrix_2026-05-31.md
(decisioni Roberto 31/5/2026). §7.3 generale, §7.9 deterministico (zero LLM).

Modi:
  S scalar · G gallery · T text_summary · TG text+gallery · L list/table ·
  W web_results · M geo · R action_receipt · F file_delivery · D dialog
"""
from __future__ import annotations

import re

import detection_lexicon as _dl  # lessici NL traducibili (gemello i18n input)

# ── Modi canonici ───────────────────────────────────────────────────────────
S, G, T, TG, L, W, M, R, F, D = (
    "scalar", "gallery", "text_summary", "text_gallery", "list",
    "web_results", "geo", "action_receipt", "file_delivery", "dialog",
)

# ── Classi di intent (output-rilevanti) ──────────────────────────────────────
COUNT, VISUALIZE, READ, ENUMERATE, TRANSFORM, MUTATE, PACKAGE = (
    "count", "visualize", "read", "enumerate", "transform", "mutate", "package",
)

# Marker COUNT/VISUALIZE migrati a detection_lexicon (concept regex
# `output.count_request` / `output.visualize_request`); vedi seed.
_READ_VERBS = frozenset({"read", "describe"})
_ENUM_VERBS = frozenset({"find", "list", "get"})
_TRANSFORM_VERBS = frozenset({"filter", "sort", "group", "merge", "classify", "compare"})
_MUTATE_VERBS = frozenset({"move", "delete", "send", "write", "create",
                            "set", "share", "change", "order", "organize"})
_PACKAGE_VERBS = frozenset({"compress", "extract"})


def append_result_status(text: str, results) -> str:
    """Render the optional observed page-discard count, independently of tools."""
    from messages import get as msg

    notices = []
    for result in results:
        count = result.get("discarded_count") if isinstance(result, dict) else None
        if isinstance(count, int) and not isinstance(count, bool) and count > 0:
            notices.append(msg("MSG_WEB_PAGES_DISCARDED", count=count))
    return "\n\n".join([*notices, text]) if notices else text


def intent_class(intent_verb: str, query: str = "") -> str:
    """Classe di intent deterministica. COUNT/VISUALIZE marker > verbo."""
    q = query or ""
    v = (intent_verb or "").lower().strip()
    if _dl.match("output.count_request", q) or v == "compute":
        return COUNT
    if _dl.match("output.visualize_request", q) or v == "render":
        return VISUALIZE
    if v in _READ_VERBS:
        return READ
    if v in _ENUM_VERBS:
        return ENUMERATE
    if v in _TRANSFORM_VERBS:
        return TRANSFORM
    if v in _MUTATE_VERBS:
        return MUTATE
    if v in _PACKAGE_VERBS:
        return PACKAGE
    return ENUMERATE  # default produttore


# ── data_kind dal nome del producer ──────────────────────────────────────────
# Oggetto canonico = segmento del nome presente in vocab.OBJECTS.
def data_kind_of(executor_name: str) -> str:
    """Estrae il data_kind (oggetto canonico) dal nome `verbo_oggetto[_qual]`.

    Es: find_images_indices→images, read_messages→messages, find_urls→urls,
    get_processes→processes, find_files→files, find_places→places.
    Fallback builtin noti (get_location→places, get_now→time).
    """
    name = (executor_name or "").lower()
    try:
        from vocab import OBJECTS as _OBJ
    except Exception:
        _OBJ = frozenset({
            "files", "dirs", "packages", "messages", "events", "contacts",
            "places", "processes", "urls", "numbers", "images", "signatures",
            "texts", "proposals", "persons", "tasks", "inputs", "credentials",
            "entries",
        })
    for seg in name.split("_"):
        if seg in _OBJ:
            return seg
    # builtin senza oggetto canonico nel nome
    if "location" in name:
        return "places"
    if name in ("get_now",):
        return "time"
    return "entries"


# ── Tabella PRESENT[data_kind][intent_class] = modo ──────────────────────────
# Default per-data_kind nella chiave "_". Vedi matrice §3+§6.
_DEFAULT = {COUNT: S, VISUALIZE: L, READ: T, ENUMERATE: L,
            TRANSFORM: L, MUTATE: R, PACKAGE: F}

PRESENT: dict[str, dict[str, str]] = {
    "images":     {COUNT: S, VISUALIZE: G, READ: G, ENUMERATE: G, TRANSFORM: G, MUTATE: R, "_": G},
    "urls":       {COUNT: S, VISUALIZE: W, READ: T, ENUMERATE: W, TRANSFORM: W, MUTATE: R, "_": W},
    "messages":   {COUNT: S, VISUALIZE: T, READ: T, ENUMERATE: L, TRANSFORM: L, MUTATE: R, "_": L},
    "files":      {COUNT: S, VISUALIZE: L, READ: T, ENUMERATE: L, TRANSFORM: L, MUTATE: R, PACKAGE: F, "_": L},
    "dirs":       {COUNT: S, ENUMERATE: L, TRANSFORM: L, MUTATE: R, PACKAGE: F, "_": L},
    "events":     {COUNT: S, VISUALIZE: L, READ: L, ENUMERATE: L, TRANSFORM: L, MUTATE: R, "_": L},
    "persons":    {COUNT: S, VISUALIZE: G, READ: TG, ENUMERATE: L, TRANSFORM: L, MUTATE: R, "_": L},
    "contacts":   {COUNT: S, VISUALIZE: G, READ: T, ENUMERATE: L, TRANSFORM: L, MUTATE: R, "_": L},
    "places":     {COUNT: S, READ: M, ENUMERATE: M, TRANSFORM: M, MUTATE: R, "_": M},
    "processes":  {COUNT: S, READ: L, ENUMERATE: L, TRANSFORM: L, MUTATE: R, "_": L},  # L=tabella
    "texts":      {COUNT: S, READ: T, ENUMERATE: L, TRANSFORM: L, MUTATE: R, "_": T},
    "numbers":    {COUNT: S, READ: S, ENUMERATE: S, "_": S},
    "signatures": {COUNT: S, READ: T, ENUMERATE: L, MUTATE: R, "_": L},
    "packages":   {COUNT: S, READ: T, ENUMERATE: L, MUTATE: R, PACKAGE: F, "_": L},
    "proposals":  {COUNT: S, READ: T, ENUMERATE: L, MUTATE: R, "_": L},
    "tasks":      {COUNT: S, READ: T, ENUMERATE: L, MUTATE: R, "_": L},
    "credentials":{COUNT: S, READ: L, ENUMERATE: L, MUTATE: R, "_": L},
    "sites":      {COUNT: S, VISUALIZE: T, READ: T, ENUMERATE: T,
                    TRANSFORM: T, MUTATE: R, "_": T},
    "time":       {"_": S},
}


def presentation_mode(intent_cls: str, data_kind: str) -> str:
    """Modo di presentazione deterministico per (intent_class, data_kind)."""
    table = PRESENT.get(data_kind)
    if table is None:
        return _DEFAULT.get(intent_cls, L)
    if intent_cls in table:
        return table[intent_cls]
    return table.get("_", _DEFAULT.get(intent_cls, L))


def _declared_mode(presentation: dict | None, intent_cls: str) -> str:
    """Map a producer-declared default view to a renderer primitive.

    Counts, mutations and packaging retain their semantic presentation even
    when a producer also declares a list view.  The declaration owns ordinary
    read/enumerate/transform output; the legacy matrix is only their fallback.
    """
    if not isinstance(presentation, dict):
        return ""
    if presentation.get("default_view") != "list":
        return ""
    if intent_cls in {READ, ENUMERATE, TRANSFORM}:
        return L
    return ""


def resolve(intent_verb: str, producer_name: str, query: str = "",
            presentation: dict | None = None) -> dict:
    """Risolutore completo. Ritorna {intent_class, data_kind, mode}."""
    # Nei workflow compound il verbo primario descrive spesso la sorgente
    # (es. ``find``), mentre l'ultimo produttore e' un'operazione di packaging
    # (``compress``/``extract``). La presentazione deve allora essere una
    # ricevuta di consegna, non la tabella tecnica del payload dell'ultimo
    # executor. Il package terminale prevale per costruzione; i marker
    # COUNT/VISUALIZE della query non possono nascondere l'artefatto appena
    # creato. Gli altri producer, inclusi i fogli creati direttamente da una
    # pagina web, mantengono la matrice esistente (tabella + fonte).
    producer_verb = (producer_name or "").lower().split("_", 1)[0]
    terminal_package = producer_verb in _PACKAGE_VERBS
    effective_verb = producer_verb if terminal_package else intent_verb
    ic = intent_class(effective_verb, "" if terminal_package else query)
    dk = data_kind_of(producer_name)
    mode = _declared_mode(presentation, ic) or presentation_mode(ic, dk)
    return {"intent_class": ic, "data_kind": dk, "mode": mode,
            "manifest_declared": bool(_declared_mode(presentation, ic))}


# ── Modi a ranking (no notify-then-ask "allargo?") ───────────────────────────
# G/W sono ricerche ranked: il top-K È la risposta, il totale è solo info.
RANKED_MODES = frozenset({G, W, TG})

# Producer con presentazione DEDICATA dal runtime (non toccare il terminale):
# get_processes prepende il blocco health «📊 Stato» (agent_runtime) → @table
# sarebbe un doppione. §7.9.
_SELF_PRESENTING_PRODUCERS = frozenset({"get_processes"})


# ── normalize_terminal: il runtime sceglie il TERMINALE, non il proposer ─────
# Matrice §5.5: describe_entries/header sono dettagli implementativi del modo
# scelto deterministicamente. Gated a monte da METNOS_OUTPUT_POLICY=1
# (engine.is_output_policy_enabled, default OFF).

# Helper in-memory su `entries`: NON cambiano il data_kind del producer.
_ENTRIES_HELPERS = frozenset({
    "describe_entries", "classify_entries", "filter_entries", "sort_entries",
    "group_entries", "merge_entries", "compare_lists", "compute_entries", "compare_entries", "extract_entries",
})

# Step che SCARICANO contenuto web (body_text): se già presenti a valle del
# producer, l'inserzione read_urls_html (matrice §5.4) è ridondante.
_WEB_CONTENT_READERS = frozenset({"read_urls_html", "read_urls_pdf", "get_urls"})
_DEFAULT_WEB_PAGE_LIMIT = 5

# Riferimenti fra step: ${stepN.x} e ${steps.N.x} (entrambe le forme
# supportate da engine/executor._STEPREF_RE) + from_step:int (gestito a parte).
_REF_PATTERNS = (
    re.compile(r"(\$\{step)(\d+)(\.)"),
    re.compile(r"(\$\{steps\.)(\d+)(\.)"),
)


def _refs_in(value) -> set:
    """Posizioni di step (1-based) referenziate da un valore args/template."""
    refs: set = set()

    def walk(v):
        if isinstance(v, str):
            for pat in _REF_PATTERNS:
                for m in pat.finditer(v):
                    refs.add(int(m.group(2)))
        elif isinstance(v, list):
            for x in v:
                walk(x)
        elif isinstance(v, dict):
            fs = v.get("from_step")
            if isinstance(fs, int):
                refs.add(fs)
            for x in v.values():
                walk(x)

    walk(value)
    return refs


def _remap_value(value, mapping: dict):
    """Rinumera i riferimenti ${stepN.x}/${steps.N.x}/from_step secondo
    mapping {old_pos: new_pos}. Posizioni assenti dal mapping = invariate."""
    if isinstance(value, str):
        for pat in _REF_PATTERNS:
            value = pat.sub(
                lambda m: m.group(1)
                + str(mapping.get(int(m.group(2)), int(m.group(2))))
                + m.group(3),
                value)
        return value
    if isinstance(value, list):
        return [_remap_value(x, mapping) for x in value]
    if isinstance(value, dict):
        out = {k: _remap_value(x, mapping) for k, x in value.items()}
        fs = out.get("from_step")
        if isinstance(fs, int):
            out["from_step"] = mapping.get(fs, fs)
        return out
    return value


def _producer_pos(steps) -> int:
    """Posizione 1-based dell'ULTIMO producer (non helper, non final_answer);
    0 se assente. Matrice §6: presentazione = data_kind dell'ultimo producer."""
    pos = 0
    for i, s in enumerate(steps):
        t = getattr(s, "tool", "") or ""
        if t and t != "final_answer" and t not in _ENTRIES_HELPERS:
            pos = i + 1
    return pos


def _terminal_entries_pos(steps, producer_pos: int) -> int:
    """Ultimo trasformatore di entries a valle del producer.

    Il data-kind resta quello del producer, ma la presentazione deve usare il
    sottoinsieme/ordine finale. Prima puntava sempre al producer e poteva
    mostrare righe eliminate da filter_entries (turn live 67d22e8c).
    `describe_entries` è prosa e viene gestito/droppato separatamente.
    """
    pos = producer_pos
    for i, step in enumerate(steps[producer_pos:], start=producer_pos + 1):
        tool = getattr(step, "tool", "") or ""
        if tool in _ENTRIES_HELPERS and tool != "describe_entries":
            pos = i
    return pos


def normalize_terminal(framework, intent, query: str = "", catalog=None):
    """Riscrive il TERMINALE di presentazione del framework secondo la matrice
    deterministica (resolve). Puro §7.9: zero LLM, zero I/O di stato; l'input
    NON è mutato. Ritorna (framework, info) — framework nuovo solo se cambia.

    - mode G (gallery) / S (scalar): droppa i describe_entries post-producer
      (gallery = attachments, count = numero; la prosa LLM è rumore) e fissa
      final_message deterministico (header con @shown / Totale con @count).
    - mode T con producer find_urls (web READ, matrice §5.4): inserisce
      read_urls_html(from_step=producer) prima della sintesi — le entries di
      find_urls sono metadata-only (url/title/snippet), describe fallirebbe
      con needs_content_fetch (round-trip recovery evitato).
    - altri modi: invariati (per ora).
    """
    info = {"mode": "", "data_kind": "", "intent_class": "", "action": "noop"}
    steps = list(getattr(framework, "steps", None) or [])
    if not steps:
        return framework, info
    from engine.types import StepSpec, Framework
    from messages import get as _msg

    # Discovery followed by content reading is one data pipeline. A literal
    # URL (or just entries.0.url) would silently discard the other results.
    # Bound the discovery output, not the text of its eventual summary.
    page_read = None
    search_pos = 0
    rebound = list(steps)
    for pos, step in enumerate(steps, start=1):
        if step.tool == "find_urls":
            search_pos = pos
        elif step.tool in _WEB_CONTENT_READERS and search_pos:
            args = dict(step.args or {})
            source = args.get("from_step", search_pos)
            if source != search_pos or args.get("method") == "HEAD":
                continue
            search = rebound[search_pos - 1]
            search_args = dict(search.args or {})
            limit = search_args.get("max_pages")
            if not isinstance(limit, int) or limit <= 0:
                limit = _DEFAULT_WEB_PAGE_LIMIT
            search_args["max_pages"] = limit
            rebound[search_pos - 1] = StepSpec(
                tool=search.tool, args=search_args,
                if_prev_entries_nonempty=search.if_prev_entries_nonempty)
            args.pop("urls", None)
            args["from_step"] = search_pos
            rebound[pos - 1] = StepSpec(
                tool=step.tool, args=args,
                if_prev_entries_nonempty=step.if_prev_entries_nonempty)
            page_read = (pos, limit)
    final = framework.final_message or ""
    page_count = ""
    if page_read:
        pos, limit = page_read
        count = f"${{step{pos}.ok_count}}"
        page_count = _msg("MSG_WEB_PAGES_READ", count=count, limit=limit) + "\n\n"
        if not final.startswith(page_count):
            # Cached plans may still carry the previous generated heading.
            previous = _msg("MSG_WEB_PAGES_READ_LEGACY", count=count, limit=limit,
                            failed=f"${{step{pos}.fail_count}}") + "\n\n"
            final = page_count + final.removeprefix(previous)
    if rebound != steps or final != framework.final_message:
        framework = Framework(
            steps=rebound, fillers=framework.fillers, final_message=final,
            runtime_step_cap=int(getattr(framework, "runtime_step_cap", 0) or 0))
        steps = rebound
    ppos = _producer_pos(steps)
    if not ppos:
        return framework, info
    producer = steps[ppos - 1].tool
    # Producer con presentazione BESPOKE: il runtime prepende già un blocco
    # dedicato (get_processes → «📊 Stato» health-block, agent_runtime
    # `_prepend_health_block_if_any`). La tabella @table di mode L sarebbe un
    # DOPPIONE grezzo sotto quella curata (bug turn 557265c5). No-op.
    if producer in _SELF_PRESENTING_PRODUCERS:
        return framework, info
    verb = getattr(intent, "verb", None)
    if verb is None:
        verb = intent if isinstance(intent, str) else ""
    # In a compound workflow the primary intent names the first operation,
    # while presentation belongs to the terminal operation.  For example,
    # find_files -> read_files must show the read content, not a metadata
    # listing merely because the first verb was ``find``.  The extractor's
    # ordered actions are authoritative; do not infer this from query text.
    actions = getattr(intent, "actions", None)
    producer_verb = (producer or "").split("_", 1)[0]
    if isinstance(actions, list) and actions:
        terminal_action = actions[-1]
        terminal_verb = (terminal_action.get("verb")
                         if isinstance(terminal_action, dict) else "")
        if terminal_verb == producer_verb:
            verb = terminal_verb
        elif terminal_verb and any(
                (step.tool or "").split("_", 1)[0] == terminal_verb
                for step in steps[ppos:]
                if step.tool in _ENTRIES_HELPERS):
            verb = terminal_verb
    declared_presentation = {}
    for executor in (catalog or []):
        if getattr(executor, "name", "") == producer:
            value = getattr(executor, "presentation", None)
            if isinstance(value, dict):
                declared_presentation = value
            break
    r = resolve(verb, producer, query, declared_presentation)
    # A web reader has already crossed the content boundary: its result is
    # the page text, not the discovery list.  A default metadata table must
    # not erase that content merely because the primary verb was ``find``.
    # Keep explicit enumeration, counts, mutations and tabular transforms
    # authoritative.  This depends on the typed plan, never topic keywords.
    web_content = (
        producer in _WEB_CONTENT_READERS
        and r["intent_class"] in {READ, ENUMERATE}
        and verb != "list"
        and _terminal_entries_pos(steps, ppos) == ppos
        and not (producer == "get_urls"
                 and (steps[ppos - 1].args or {}).get("method") == "HEAD")
    )
    if web_content:
        r.update(mode=T, manifest_declared=False)
    if producer == "read_files" and r["intent_class"] in {READ, VISUALIZE}:
        # A request to see a reader's content has the same meaning as a
        # request to read it.  File discovery still uses metadata tables;
        # explicit tables, parsed records and downstream transforms retain
        # their own terminal projection.
        tabular_read = (
            (steps[ppos - 1].args or {}).get("parse") == "json"
            or _dl.match("output.table_request", query or "")
            or _terminal_entries_pos(steps, ppos) != ppos
            or declared_presentation.get("default_view") == "list"
            or verb == "list"
        )
        r.update(mode=L if tabular_read else T)
    info.update(r)

    from engine.types import StepSpec, Framework  # lazy: evita import circolari

    mode = r["mode"]
    if mode == T and producer == "read_files":
        # Reading file contents is not an enumeration.  A metadata table (or
        # a relevance summarizer) can hide the very bytes requested by the
        # user.  Keep the reader as the authority and render its bounded text
        # payload directly, also for find -> read compound workflows.
        drop = {i + 1 for i, step in enumerate(steps)
                if i + 1 > ppos and step.tool == "describe_entries"}
        mapping: dict[int, int] = {}
        new_pos = 0
        for position in range(1, len(steps) + 1):
            if position in drop:
                continue
            new_pos += 1
            mapping[position] = new_pos
        new_steps = [
            StepSpec(
                tool=step.tool,
                args=_remap_value(dict(step.args or {}), mapping),
                if_prev_entries_nonempty=step.if_prev_entries_nonempty,
            )
            for position, step in enumerate(steps, start=1)
            if position not in drop
        ]
        k = mapping[ppos]
        info["action"] = "drop_describe+content" if drop else "content"
        return Framework(
            steps=new_steps,
            fillers=framework.fillers,
            final_message=f"${{step{k}.@content}}",
            runtime_step_cap=int(
                getattr(framework, "runtime_step_cap", 0) or 0),
        ), info
    if mode in (G, S, L):
        # Drop describe_entries A VALLE del producer terminale.
        drop = {i + 1 for i, s in enumerate(steps)
                if i + 1 > ppos and s.tool == "describe_entries"}
        # Guard §2.8: se uno step SUPERSTITE (non final_answer) referenzia uno
        # step droppato, non si droppa nulla (il rewiring sarebbe lossy).
        if drop:
            for i, s in enumerate(steps):
                if i + 1 in drop or s.tool == "final_answer":
                    continue
                if _refs_in(s.args) & drop:
                    drop = set()
                    break
        mapping, new_pos = {}, 0
        for i in range(1, len(steps) + 1):
            if i in drop:
                continue
            new_pos += 1
            mapping[i] = new_pos
        new_steps = [
            StepSpec(tool=s.tool, args=_remap_value(dict(s.args or {}), mapping),
                     if_prev_entries_nonempty=s.if_prev_entries_nonempty)
            for i, s in enumerate(steps) if i + 1 not in drop
        ]
        # final_message deterministico. Gallery (G): header 1 riga con @shown
        # (matrice §3: NIENTE descrizioni verbose) — SEMPRE riscritto. Scalar
        # (S): il valore È il conteggio (matrice S = «numero + unità», es.
        # «31445 foto»); se il messaggio base lo porta GIÀ (magic @count/@shown)
        # e non referenzia step droppati, lo si PRESERVA (es. «Hai N foto di
        # Roberto», più specifico del generico «Totale: N» — §2.8 non
        # declassare) — altrimenti si impone il conteggio deterministico.
        # i18n DB (§11 messages).
        from messages import get as _msg
        terminal_pos = _terminal_entries_pos(steps, ppos)
        k = mapping.get(terminal_pos, mapping[ppos])
        if mode == G:
            # `@gallery_fallback` = bullet dei campi salienti quando le entries
            # sono REMOTE (niente path → niente gallery, turn 4fa8d6bd);
            # `@note` = voce onesta dell'executor (perimetro/limite §2.8).
            # Entrambi vuoti quando non pertinenti: zero rumore.
            final = (_msg("MSG_GALLERY_HEADER", count=f"${{step{k}.@shown}}")
                     + f"${{step{k}.@gallery_fallback}}"
                     + f"${{step{k}.@note}}")
            info["action"] = "drop_describe+final" if drop else "final_only"
        elif mode == L:
            # A compound create-only workflow may deliberately expose a
            # receipt for two or more durable files (for example report +
            # spreadsheet).  Replacing that receipt with the technical table
            # of the last sink hides the other artifacts.  Preserve only this
            # structurally attested case; ordinary single-file/list producers
            # keep the deterministic table policy.
            durable_file_sinks = [
                i + 1 for i, step in enumerate(steps)
                if ((step.tool or "") == "write_files"
                    or (step.tool or "").startswith("create_files_"))
            ]
            base_fm = framework.final_message or ""
            multi_file_receipt = bool(
                r["data_kind"] == "files"
                and len(durable_file_sinks) >= 2
                and base_fm.strip()
                and not (_refs_in(base_fm) & drop)
            )
            if multi_file_receipt:
                final = _remap_value(base_fm, mapping)
                info["action"] = "drop_describe" if drop else "noop"
            else:
                # Lista/tabella deterministica (matrice §3): la tabella
                # dell'ultimo producer sostituisce la prosa LLM. @table =
                # tutte le righe (§2.7).
                final = f"${{step{k}.@table}}"
            # Se il terminale materializza un file da una sessione web, conserva
            # anche il link alla sorgente autenticata. Il file e il link hanno
            # funzioni diverse; lo screenshot ridondante resta disattivato.
            if r["data_kind"] == "files" and not multi_file_receipt:
                source_pos = next((i + 1 for i in range(ppos - 1, -1, -1)
                                   if steps[i].tool == "read_sites"), 0)
                if source_pos and source_pos in mapping:
                    final += f"\n\n${{step{mapping[source_pos]}.@links}}"
            if not multi_file_receipt:
                info["action"] = (
                    "drop_describe+final" if drop else "final_only")
        else:  # S (scalar/count)
            base_fm = framework.final_message or ""
            # `S` means a scalar presentation, not necessarily a collection
            # count.  `get_now` is a scalar VALUE: rewriting its natural
            # `${stepN.time}`/`${stepN.date}` terminal to `@count` rendered
            # the truthful executor result as “Totale: 0”.  Preserve a
            # producer-field terminal, otherwise use the stable time field.
            # A terminal computation answers with its result, including when
            # it consumes entries from another producer. Counting its output
            # rows would discard the computed value.
            terminal_verb = (steps[terminal_pos - 1].tool or "").split("_", 1)[0]
            scalar_pos = terminal_pos if terminal_verb == "compute" else ppos
            scalar_field = ("time" if r["data_kind"] == "time"
                            else "summary" if "compute" in
                            (producer_verb, terminal_verb) else "")
            if scalar_field:
                scalar_ref = (
                    scalar_pos in _refs_in(base_fm)
                    and "@count" not in base_fm
                    and "@shown" not in base_fm
                )
                if scalar_ref and not (_refs_in(base_fm) & drop):
                    final = _remap_value(base_fm, mapping)
                    info["action"] = "drop_describe" if drop else "noop"
                else:
                    final = f"${{step{k}.{scalar_field}}}"
                    info["action"] = (
                        "drop_describe+final" if drop else "final_only")
            elif (("@count" in base_fm or "@shown" in base_fm)
                    and not (_refs_in(base_fm) & drop)):
                # Il messaggio base è già «solo il numero» (matrice S): preserva.
                final = _remap_value(base_fm, mapping)
                info["action"] = "drop_describe" if drop else "noop"
            else:
                final = (_msg("MSG_COUNT_TOTAL", count=f"${{step{k}.@count}}")
                         + f"${{step{k}.@note}}")
                info["action"] = "drop_describe+final" if drop else "final_only"
        if info["action"] == "noop":
            # Niente da droppare e conteggio già esposto: framework invariato.
            return framework, info
        return (Framework(
            steps=new_steps,
            fillers=framework.fillers,
            final_message=final,
            runtime_step_cap=int(
                getattr(framework, "runtime_step_cap", 0) or 0),
        ), info)

    if mode == T and (producer == "read_sites" or web_content):
        describe_pos = next((i + 1 for i, step in enumerate(steps)
                             if i + 1 > ppos
                             and step.tool == "describe_entries"), 0)
        if describe_pos:
            # Reuse the existing synthesis and its bindings.  The content
            # mode owns the relevance preset; the request, not an incidental
            # planner default, determines what the summary must answer.
            describe_args = dict(steps[describe_pos - 1].args or {})
            if web_content:
                describe_args["style"] = "by_relevance"
                describe_args["context"] = query or describe_args.get("context", "")
                describe_args["data_kind"] = r["data_kind"]
            final = page_count + f"${{step{describe_pos}.summary}}"
            if (framework.final_message == final
                    and describe_args == steps[describe_pos - 1].args):
                return framework, info
            info["action"] = "final_only"
            return (Framework(steps=[
                        StepSpec(tool=step.tool,
                                 args=(describe_args if pos == describe_pos
                                       else dict(step.args or {})),
                                 if_prev_entries_nonempty=
                                 step.if_prev_entries_nonempty)
                        for pos, step in enumerate(steps, start=1)],
                    fillers=framework.fillers, final_message=final,
                    runtime_step_cap=int(
                        getattr(framework, "runtime_step_cap", 0) or 0)), info)

        mapping = {i: (i if i <= ppos else i + 1)
                   for i in range(1, len(steps) + 1)}
        new_steps = [
            StepSpec(tool=step.tool,
                     args=_remap_value(dict(step.args or {}), mapping),
                     if_prev_entries_nonempty=step.if_prev_entries_nonempty)
            for step in steps
        ]
        describe_pos = ppos + 1
        new_steps.insert(ppos, StepSpec(tool="describe_entries", args={
            "from_step": ppos, "style": "by_relevance",
            "context": query, "data_kind": r["data_kind"],
        }))
        info["action"] = "insert_describe_entries"
        return (Framework(
            steps=new_steps,
            fillers=framework.fillers,
            final_message=page_count + f"${{step{describe_pos}.summary}}",
            runtime_step_cap=int(
                getattr(framework, "runtime_step_cap", 0) or 0),
        ), info)

    if mode == T and producer == "find_urls":
        # Già presente un reader di contenuto a valle? Allora niente insert.
        if any(s.tool in _WEB_CONTENT_READERS for s in steps[ppos:]):
            return framework, info
        # Shift +1 per tutte le posizioni dopo il producer.
        mapping = {i: (i if i <= ppos else i + 1)
                   for i in range(1, len(steps) + 1)}
        read_pos = ppos + 1
        new_steps = []
        for i, s in enumerate(steps):
            args = _remap_value(dict(s.args or {}), mapping)
            # Ogni consumer di entries a valle che pescava dal producer va
            # ricablato sullo step di lettura (body_text, non snippet).
            if (i + 1 > ppos and s.tool in _ENTRIES_HELPERS
                    and args.get("from_step") == ppos):
                args["from_step"] = read_pos
            new_steps.append(StepSpec(
                tool=s.tool, args=args,
                if_prev_entries_nonempty=s.if_prev_entries_nonempty))
        new_steps.insert(ppos, StepSpec(tool="read_urls_html",
                                        args={"from_step": ppos}))
        info["action"] = "insert_read_urls_html"
        normalized, _ = normalize_terminal(Framework(
            steps=new_steps,
            fillers=framework.fillers,
            final_message=_remap_value(
                framework.final_message or "", mapping),
            runtime_step_cap=int(
                getattr(framework, "runtime_step_cap", 0) or 0),
        ), intent, query, catalog)
        return normalized, info

    return framework, info
