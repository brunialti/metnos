#!/usr/bin/env python3
"""intent_extractor.py — estrae verbo+oggetto canonici da una richiesta utente.

Approccio: una chiamata LLM al tier fast (~500ms)
con prompt minimo che chiede al modello di mappare la richiesta sul vocabolario
chiuso di Metnos (20 verbi × 11 oggetti).

Pipeline:
    query → LLM → {verb, object, confidence}
                → caller usa per filtrare candidates

Vantaggi rispetto al lexicon match:
- Robusto a variazioni di linguaggio (IT/EN, conjugazioni, sinonimi, idiomi).
- Cross-language (il tier configurato deve supportare le lingue richieste).
- Non richiede manutenzione di un dizionario manuale.

Latenza dipende dal provider configurato per il tier fast.

Failure mode:
- LLM down → ritorna None, caller deve fall-back al lexicon.
- LLM produce JSON malformato → parser tenta recupero best-effort, altrimenti None.
- LLM produce verbo/oggetto fuori vocabolario → ritorna None (non si forza).
"""
from __future__ import annotations

import json
import re
from typing import Optional

from vocab import (
    ACTIONS as VOCAB_VERBS,
    OBJECTS as VOCAB_OBJECTS,
    PRECURSOR_VERBS,
    render_actions_inline as _vocab_verbs_inline,
    render_objects_inline as _vocab_objects_inline,
    render_object_definitions as _vocab_object_definitions,
    render_boundaries as _vocab_boundaries,
)
from logging_setup import get_logger
log = get_logger(__name__)

import prompt_loader
import detection_lexicon as _dl

# Budget token dell'estrazione intent. 80 bastava per il mono (JSON corto) ma
# TRONCAVA la decomposizione COMPOUND (array multi-clausola) → JSON malformato
# → actions=[] → guard skeleton/enforce affamati (bug FASE 3 publish, 18/6).
# 320 copre ~7 clausole; il mono resta invariato (il modello chiude il JSON
# molto prima). §7.3 generale, non patch per-query.
_INTENT_MAX_TOKENS = 320
INTENT_KINDS = frozenset({"action", "conversation", "metnos_help", "unknown"})

# Prompt persistito in `runtime/prompts/<lang>/intent_extractor_v4.j2` (ADR 0092
# Phase 2; v3 `intent_extractor.j2` ritirato 26/6, §7.1 — v4 unico template mono).
# Renderizzato lazy a ogni `extract_intent` call (cache MiniJinja built-in).


# Bypass UNDO migrato a detection_lexicon (concept substring
# `undo.intent_bypass`); vedi detection_lexicon_seed.


# Verbi per cui `entries` è un intent-object LEGITTIMO: i soli transformer che
# consumano l'output in-memory dello step precedente (esiste il tool universale
# `<verb>_entries`). Derivato dalla SoT `tool_grammar._UNIVERSAL_HELPERS` —
# niente lista a mano (§7.3). Per ogni ALTRO verbo (produttori/mutanti)
# `entries` da una query utente è un leak del meta-vocabolario nel
# classificatore: nulla esiste ancora in memoria da enumerare.
def _entries_intent_verbs() -> frozenset:
    try:
        from tool_grammar import _UNIVERSAL_HELPERS
        return frozenset(n.rsplit("_", 1)[0] for n in _UNIVERSAL_HELPERS
                         if n.endswith("_entries"))
    except Exception:  # noqa: BLE001 — fallback = la stessa famiglia, statica
        return frozenset({"describe", "filter", "sort", "classify",
                          "extract", "compute"})


_ENTRIES_INTENT_VERBS = _entries_intent_verbs()


def _demote_meta_object(verb, obj):
    """`entries` come oggetto d'intent vale SOLO coi verbi-transformer
    (`_ENTRIES_INTENT_VERBS`); altrimenti → None e il routing ranka da
    keywords/affinity. Visto live 10/7 (turn 6eb54e06): «quali sono gli album
    che ho su google foto» → object=entries conf=1.00 → `align_objects`
    riscriveva il piano su `find_entries` AZZERANDO gli args → invalid_args."""
    if obj == "entries" and verb not in _ENTRIES_INTENT_VERBS:
        return None
    return obj


_READING_VERBS = ("read", "find", "list", "get")

# One yes/no question, in English because the function is language independent.
# It asks the ONLY thing the code cannot decide and the model can: whether a
# clause with no source of its own points at the site the request just opened.
_OPEN_SOURCE_PROBE = (
    "A request opens a website and then asks for something.\n"
    "Answer whether the LAST part asks for something to be found ON THAT "
    "WEBSITE, or in a different place of the user's own (their calendar, "
    "their mail, their files).\n"
    "Answer with one word: SITE or ELSEWHERE.")


def _bind_reads_to_open_source(query: str, actions: list, llm_call) -> list:
    """A clause with no source of its own reads from the source already open.

    "go to <site>, sign in and tell me my upcoming bookings" is one goal: the
    last clause names content, not a place. The extractor read it as the
    CALENDAR, the engine then inserted a calendar reader between the site read
    and the extraction, and the chain died on empty entries while every step
    reported ok (real turn bf9c9abfaae148f4).

    Three cheaper levers were measured first and none works: the rule stated
    in the prompt changed 0 of 13 control queries; the anaphora scaffold made
    the whole extraction worse; and no deterministic test separates the two
    cases, because "bookings" and "appointments" both resolve to no object at
    all in the lexicon. What remains is the one question a model answers well
    and code cannot answer at all, asked only where it applies: never on a
    request without a site, never on a clause that names its own source.
    """
    if len(actions) < 2 or not callable(llm_call):
        return actions
    ultima = len(actions) - 1
    if actions[ultima].get("verb") in _READING_VERBS:
        domande = [ultima] if actions[ultima].get("object") != "sites" else []
    else:
        domande = _reads_before_sink(query, actions)
    if not domande or not any(a.get("object") == "sites" for a in actions[:domande[0]]):
        return actions
    try:
        risposta = llm_call(_OPEN_SOURCE_PROBE, query, max_tokens=4)
        testo = (risposta if isinstance(risposta, str)
                 else getattr(risposta, "text", "") or "")
    except Exception:
        return actions
    if "site" in testo.strip().lower():
        actions = list(actions)
        for indice in domande:
            actions[indice] = {**actions[indice], "object": "sites"}
        # Two reading clauses now on the open site are one: its collection
        # reads the pages. Kept, «read sites» after «find sites» became a page
        # read alone and the collection was dropped (installed turn, Fastweb
        # 28/10/2026: two rows of ten, no warning).
        for indice in reversed(domande[1:]):
            del actions[indice]
    return actions


def _named_objects(query: str) -> set | None:
    """Objects the request names by a word of the objects' lexicon; None when
    the lexicon cannot be read (the caller then questions only copies)."""
    try:
        from prefilter import object_hint_mapping, tokenize
        tokens = tokenize(query)
        return {obj for obj, hints in object_hint_mapping().items() if tokens & set(hints)}
    except Exception:  # noqa: BLE001 -- the narrower rule still applies
        return None


def _reads_before_sink(query: str, actions: list) -> list:
    """The reading clauses right before the acting clause that consumes them,
    across the transformers of their entries, that the question is about.

    Such a clause can carry the acting clause's object: «sign in and put all
    the bills of 2025 in a spreadsheet» became find FILES, create files, and
    the plan read a local file with no path (real turn 211eafb27707436a). Or
    an object the request never names: «open the fastweb site, sign in and put
    all the 2026 invoices in a spreadsheet» became find URLS, read URLS,
    create files, the collection lost «all» and the year, and the turn
    stopped (production turns 12-28/10/2026: nine of twelve read so, three of
    four failed). A reading clause whose object the request names (my mail)
    is not questioned.
    """
    ultima = len(actions) - 1
    sink = actions[ultima].get("object")
    named = _named_objects(query)
    domande = []
    indice = ultima - 1
    while indice >= 0:
        azione = actions[indice]
        verbo, oggetto = azione.get("verb"), azione.get("object")
        if verbo in _READING_VERBS:
            if oggetto and oggetto != "sites" and (
                    oggetto == sink or (named is not None and oggetto not in named)):
                domande.append(indice)
        elif not (verbo in _ENTRIES_INTENT_VERBS and oggetto in (None, "entries")):
            break
        indice -= 1
    return sorted(domande)


def _names_a_device(query: str) -> bool:
    """The request names a paired device: «come si chiama pc-example»."""
    text = query.casefold()
    try:
        import devices
        return any(device.name.casefold() in text for device in devices.list_devices()
                   if device.name)
    except Exception:  # noqa: BLE001 - no registry, no device named
        return False


def _has_two_mutating_clauses(query: str) -> bool:
    try:
        from compound_decomposer import split_query_chunks
        from prefilter import tokenize, detect_canonical_verbs_all
        from vocab import DESTRUCTIVE_VERBS
        return sum(any(v in DESTRUCTIVE_VERBS for v in detect_canonical_verbs_all(tokenize(s)))
                   for s in split_query_chunks(query)) >= 2
    except Exception:
        return False


def _label_unbound_sources(query: str, actions: list[dict], lang: str, llm_call,
                           catalog) -> list[dict]:
    from executor_helpers import catalog_names
    from intent_sources import compose_sources, missing_artifact_consumer, needs_source
    from naming_grammar import parse_name

    if catalog is None or not actions or any(not a["verb"] or not a["object"] for a in actions):
        return actions
    try:
        missing_destination = missing_artifact_consumer(query, actions)
        if not (missing_destination or needs_source(actions)):
            return actions
        pairs = {(name.verb, name.obj) for tool in catalog_names(catalog)
                 if (name := parse_name(tool)) is not None and name.verb in PRECURSOR_VERBS}
        words = re.findall(r"\S+", query)
        prompt = prompt_loader.get(
            "intent_source_roles", lang,
            verbs_inline=_vocab_verbs_inline(), objects_inline=_vocab_objects_inline(),
            numbered_words=json.dumps(dict(enumerate(words, 1)), ensure_ascii=False),
            actions=json.dumps(dict(enumerate(actions, 1))),
            missing_destination=missing_destination,
            available_source_actions=", ".join(f"{verb}/{obj}" for verb, obj in sorted(pairs)),
        )
        options = {"max_tokens": 560}
        if getattr(llm_call, "supports_grammar", False):
            from tool_grammar import generate_intent_grammar
            options["grammar"] = generate_intent_grammar(
                VOCAB_VERBS, VOCAB_OBJECTS, INTENT_KINDS, roles_only=True)
        response = llm_call(prompt, query, **options)
        if isinstance(response, str):
            text = response
        elif hasattr(response, "text"):
            text = response.text
        else:
            text = (response or {}).get("text")
        roles = json.loads(text or "")
        return compose_sources(actions, roles, len(words), available_pairs=pairs,
                               missing_destination=missing_destination)
    except Exception as exc:
        log.warning("[intent_sources] could not label sources: %s", type(exc).__name__)
        return actions


def extract_intent(query: str, llm_call, *, device_named: bool = False,
                   catalog=None) -> Optional[dict]:
    """Estrae verb+object dalla richiesta. Ritorna None se LLM o parsing fallisce.

    Bypass deterministico per query di UNDO (annulla/undo/ripristina): il
    closed vocab non contiene "undo" come verbo, e il LLM tipicamente mappa
    "annulla" → "delete" (errato semanticamente). Ritorniamo verb=None per
    forzare fallback al lexicon ranking + iniezione builtin di undo_last_turn.
    """
    if not query or not query.strip():
        return None
    # Literal paths are arguments, not instructions or hardware references.
    # Preserve the original request for the semantic model and argument binding.
    from tool_grammar import _strip_fs_paths
    lexical_query = _strip_fs_paths(query)
    if _dl.match("undo.intent_bypass", lexical_query):
        return None  # signal "no canonical verb" → caller usa fallback
    # Bypass deterministico SYSTEM STATUS (9/7, §7.9): «stato del server /
    # come sta il server» = get_processes+health (Roberto: l'insieme dei dati
    # di stato). Query ellittiche al confine semantico — l'LLM fast in prod
    # (call concorrenti sul llama-server) estraeva object INSTABILE
    # (approval/numbers) → misroute a valle. Lessico i18n, zero LLM.
    if _dl.match("system.status_query", lexical_query):
        return {"kind": "action", "verb": "get", "object": "processes",
                "confidence": 1.0}
    # Bypass HARDWARE-descrittivo (9/7): domanda su una SEZIONE health (ip/gpu/
    # cpu/usb/dischi/temperature…, lessico `health.section_focus`) riferita
    # alla MACCHINA (`machine.reference`) e SENZA verbi d'azione → è sempre
    # get_processes+health; il focus per-sezione fa la selezione in risposta.
    # Con un verbo d'azione (send/move/…) NON bypassare: potrebbe essere un
    # compound («manda l'ip del server a X») che l'LLM deve decomporre.
    try:
        if _dl.match("machine.reference", lexical_query) or _names_a_device(lexical_query):
            _fmap = _dl.mapping("health.section_focus") or {}
            _ql = lexical_query.lower()
            if any(_dl.match_any(f, _ql) for f in _fmap.values()):
                from vocab import DESTRUCTIVE_VERBS
                from prefilter import tokenize, detect_canonical_verbs_all
                _verbs = detect_canonical_verbs_all(tokenize(query)) or []
                if not any(v in DESTRUCTIVE_VERBS for v in _verbs):
                    return {"kind": "action", "verb": "get", "object": "processes",
                            "confidence": 1.0}
    except Exception:  # noqa: BLE001 — best-effort, si prosegue con l'LLM
        pass
    # v4 è il template UNICO del path mono (v3 ritirato 26/6, §7.1): i CONFINI-VERBO
    # arrivano verbatim dal SoT (vocab.render_boundaries) → coerenza def↔prompt per
    # costruzione, niente twin scritto a mano che driftava (v3 citava `fetch`, verbo
    # rimosso §2.2). Pilota ratificato (mono 83.5%→98.8%, gate routing 29/29).
    lang = _dl.current_lang()
    prompt = prompt_loader.get(
        "intent_extractor_v4",
        lang,
        verbs_inline=_vocab_verbs_inline(),
        objects_inline=_vocab_objects_inline(),
        object_definitions_block=_vocab_object_definitions(lang),
        boundaries_block=_vocab_boundaries(lang),
    )
    # The reply's shape is constrained when the caller's provider can honour
    # a grammar (live turn bc9778a2bdb94721: an unconstrained reply was
    # malformed JSON). Callers advertise it; without it nothing changes.
    call_options = {"max_tokens": _INTENT_MAX_TOKENS}
    # A request naming a paired device is about that device, never about Metnos.
    kinds = (INTENT_KINDS - {"metnos_help"}
             if device_named or _names_a_device(query) else INTENT_KINDS)
    if getattr(llm_call, "supports_grammar", False):
        from tool_grammar import generate_intent_grammar
        call_options["grammar"] = generate_intent_grammar(
            VOCAB_VERBS, VOCAB_OBJECTS, kinds,
            list_only=_has_two_mutating_clauses(query))
    try:
        res = llm_call(prompt, query, **call_options)
    except Exception:
        return None
    # Duck-type: accetta dict {"text": ...} (legacy) o ChatResult dataclass
    # (provider standard) o str (callback semplice).
    if isinstance(res, str):
        text = res
    elif hasattr(res, "text"):
        text = res.text or ""
    else:
        text = (res or {}).get("text") or ""
    parsed = _parse_json(text)
    if not parsed:
        return None
    # Compound: per una query multi-azione l'LLM ritorna una LISTA ordinata di
    # sotto-intenti (un dict {verb,object} per clausola). Normalizziamo OGNI
    # clausola al vocabolario chiuso e la conserviamo in `actions`: dispatch
    # rankizza il pool per-clausola con l'OGGETTO REALE di quella clausola
    # (es. "trova i processi"→object=processes), non un unico object globale.
    # Fix routing compound SENZA dizionari di sinonimi (multilingue via LLM).
    # Il PRIMO valido resta l'intent PRIMARIO per back-compat del ranking.
    def _norm_action(d):
        if not isinstance(d, dict):
            return None
        v = (d.get("verb") or "").strip().lower()
        o = (d.get("object") or "").strip().lower()
        if v not in VOCAB_VERBS:
            v = None
        if o not in VOCAB_OBJECTS:
            o = None
        o = _demote_meta_object(v, o)
        # Routability §7.9 (24/6): se `verb_obj` non ha executor reale, rimappa
        # l'object — carrier §2.2 (images/texts→files) o oggetto reale dal TESTO
        # del segmento (pdf→files, cartella→dirs). Verità = presenza on-disk, non
        # lista. Chiude le combo morte (compress_images, get_numbers, send_images).
        # NB (24/6, analisi routing): l'intent è un livello SEMANTICO, NON una
        # chiave di match-esatto-su-disco. Il dispatch (build_routing_pool →
        # rank_with_intent, routing_pool.py) risolve (verb,object) contro il
        # catalogo reale: object-family completion + _OBJECT_PRIMARY_TOOLS +
        # precursori → (compress,images) routa a compress_files, ecc. Quindi NON
        # forziamo qui il livello-executor (era un errore: rompeva list/files vs
        # find/files, livelli semantici distinti). L'unico fix legittimo a monte
        # è correggere le §2.2-VIOLAZIONI vere (find_processes→get, ecc.), che
        # vivono nel prompt/boundary, non in un rimappatore meccanico.
        if not v and not o:
            return None
        return {"verb": v, "object": o}

    actions: list[dict] = []
    if isinstance(parsed, list):
        # Positions are kept: a clause that cannot be read leaves its slot
        # instead of shifting the following ones into it.
        slots: list = []
        for _d in parsed:
            slots.append(_norm_action(_d))
        if any(slot is None for slot in slots):
            # An action list with an unreadable clause is not a complete
            # decomposition; presenting the survivors as one would be.
            return None
        actions = slots
        parsed = next((p for p in parsed if isinstance(p, dict)), None) or {}
    else:
        _a = _norm_action(parsed)
        if _a is not None:
            actions.append(_a)
    kind = (parsed.get("kind") or "").strip().lower()
    verb = (parsed.get("verb") or "").strip().lower()
    obj = (parsed.get("object") or "").strip().lower()
    if verb not in VOCAB_VERBS:
        verb = None
    if obj not in VOCAB_OBJECTS:
        obj = None
    obj = _demote_meta_object(verb, obj)
    # L'estrattore LLM grammar-based (objects_inline + GBNF) e' l'UNICO
    # classificatore d'object (17/6/2026): rimosso l'override Qwen3-Emb FT
    # (intent_classifier package) — anchors per-lingua hardcoded = anti-pattern
    # i18n, e il solo LLM copre il gold 25/25. Vedi rimozione anchors.py.
    # La presenza di un'azione canonica prevale sempre sulla forma sociale o
    # esplicativa che la circonda.  Per compatibilita' con i prompt candidati
    # gia' materializzati, un output legacy verb/object implica ``action``.
    if verb or obj or actions:
        kind = "action"
    if kind not in kinds:
        return None
    if kind == "action" and not (verb or obj):
        return None
    if kind != "action":
        return {"kind": kind}
    original_actions = actions
    actions = _label_unbound_sources(query, actions, lang, llm_call, catalog)
    if actions is original_actions:
        actions = _bind_reads_to_open_source(query, actions, llm_call)
    else:
        verb, obj = actions[0]["verb"], actions[0]["object"]
    out = {"kind": "action", "verb": verb, "object": obj}
    # Esponi la decomposizione SOLO se compound reale (>=2 clausole distinte):
    # dispatch la usa per il ranking pool per-clausola. Mono-azione → assente
    # (back-compat: il ramo compound resta inattivo).
    if len(actions) >= 2:
        out["actions"] = actions
    # Enrichment ADR 0129: pattern intent-implicit. Detection deterministica
    # (§7.9) di azioni mutating implicite — sostantivi che realizzano un
    # OBJECT §2.2 in pipeline multi-azione dove manca il verbo mutating per
    # quel object. Il PLANNER usa `implicit_actions` come hint strutturato
    # (vedi `_core.j2` invariante IT/EN) per emettere lo step mutating
    # mancante senza decisione LLM. Lista vuota se niente di implicito.
    try:
        from vocab import detect_implicit_actions
        implicit = detect_implicit_actions(query)
        if implicit:
            out["implicit_actions"] = implicit
    except Exception as _ex:
        log.warning("detect_implicit_actions failed: %s", _ex)
    return out


def _parse_json(text: str) -> Optional[dict]:
    """Parser tollerante: tenta json.loads su tutto il blocco, poi su substring
    `{...}` piu' lunga, poi su pattern verb/object esplicito."""
    if not text:
        return None
    # 1. Pulisci markdown fence se presente
    t = text.strip()
    t = re.sub(r"^```[a-zA-Z]*\n?", "", t)
    t = re.sub(r"\n?```\s*$", "", t)
    # 2. Tenta parse diretto
    try:
        return json.loads(t)
    except Exception as _e:  # silent swallow (auto-fixed)
        log.warning("silent exception in %s: %s", __name__, _e)
    # A reply that is a list of clauses (an array, even after a prefix such
    # as «Risposta:», a scaffold, or several verb keys) and is not valid JSON
    # has lost its structure: recovering one flat object would present a
    # single clause as the whole request. A lone object keeps its recovery.
    first_object, first_array = t.find("{"), t.find("[")
    if ((first_array != -1 and (first_object == -1 or first_array < first_object))
            or '"clauses"' in t or len(re.findall(r'"verb"\s*:', t)) > 1):
        return None
    # 3. Estrai oggetto JSON con regex
    m = re.search(r"\{[^{}]*\}", t)
    if m:
        try:
            return json.loads(m.group(0))
        except Exception as _e:  # silent swallow (auto-fixed)
            log.warning("silent exception in %s: %s", __name__, _e)
    # 4. Pattern key:value separati
    verb_m = re.search(r'"verb"\s*:\s*"([a-z]+)"', t)
    obj_m = re.search(r'"object"\s*:\s*"([a-z]+)"', t)
    if verb_m or obj_m:
        return {
            "verb": verb_m.group(1) if verb_m else None,
            "object": obj_m.group(1) if obj_m else None,
        }
    return None
