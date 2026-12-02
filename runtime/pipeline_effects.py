"""pipeline_effects.py — conteggio deterministico §7.9 degli effetti REALI
di un turno, condiviso fra i due runtime (12/6/2026).

Consumatori:
  - agent_runtime (TurnLog.write): notice anti-falso-successo + soppressione
    push schedulato (recurring_tasks._scheduled_push_is_noop);
  - engine/dispatch._maybe_record_fastpath: criterio di EFFICACIA del
    fastpath L0 — un piano «ok ma a vuoto» (mutante a 0 effetto reale)
    NON viene cachato (vedi ineffective_mutations).

Shape-agnostic: accetta sia gli step del runtime ReAct (attr/chiave
`chosen_tool`, result anche JSON-string) sia gli StepRun dell'engine v2
(attr `tool`, result dict).
"""
from __future__ import annotations

import json

# Prefissi dei tool MUTANTI (side-effecting). Stessa famiglia di
# TurnLog._MUTATE_SUCCESS_KEYS / agent_runtime._detect_false_not_found.
# `compress_` aggiunto 2/7/2026 (replay job A): compress_files scrive un
# archivio = side-effect, ma era invisibile a effetti/false-success/
# committed_mutations. NB `extract_` NON si può aggiungere per prefisso:
# extract_entries è in-memory (nessun side-effect) — extract_files (zip)
# resta il limite noto del criterio a prefisso.
MUTATING_TOOL_PREFIXES = ("delete_", "move_", "change_", "send_", "create_",
                          "set_", "write_", "share_", "render_", "compress_",
                          "organize_")

# Counter di successo mutating, in ordine di specificità (il primo intero
# presente vince; fallback len(results)).
MUTATE_COUNT_KEYS = (
    "n_deleted", "n_moved", "n_sent", "n_created", "n_written",
    "n_set", "n_shared", "n_changed", "n_ordered", "n_organized", "ok_count",
)
def _materialized_counts(values: dict, keys=("entries", "results", "lines", "matches")) -> dict[str, int]:
    return {key: len(values[key]) for key in keys if isinstance(values.get(key), list)}


def summarize_rows(values: dict, keys=None) -> dict:
    """Keep row counts beside the scalar facts in a closed-turn record."""
    counts = _materialized_counts(values) if keys is None else _materialized_counts(values, keys)
    if not counts:
        return values
    return {**{key: value for key, value in values.items() if key not in counts},
            "_collection_counts": counts}


def _row_count(step, result: dict, key: str) -> int | None:
    value = result.get(key)
    if isinstance(value, list):
        return len(value)
    counts = result.get("_collection_counts") if getattr(step, "_rows_summarized", False) else None
    count = counts.get(key) if isinstance(counts, dict) else None
    return count if type(count) is int and count >= 0 else None


def _step_tool(s) -> str | None:
    """Nome tool dello step: `chosen_tool` (ReAct) o `tool` (engine StepRun)."""
    for attr in ("chosen_tool", "tool"):
        v = getattr(s, attr, None)
        if v:
            return v
        if isinstance(s, dict) and s.get(attr):
            return s[attr]
    return None


def _step_result(s) -> dict | None:
    """Result dello step come dict (decodifica JSON-string del ReAct log)."""
    res = getattr(s, "result", None)
    if res is None and isinstance(s, dict):
        res = s.get("result")
    if isinstance(res, str):
        try:
            res = json.loads(res)
        except Exception:
            return None
    return res if isinstance(res, dict) else None


def _mutation_count(res: dict) -> int | None:
    """Explicit no-effect receipt, then counters, then len(results).

    A successful desired-state check is not itself a mutation. None means
    the output cannot be counted, preserving conservative retry protection.
    """
    metadata = res.get("_undo")
    if isinstance(metadata, dict) and metadata.get("outcome") == "no_effect":
        return 0
    for k in MUTATE_COUNT_KEYS:
        if isinstance(res.get(k), int):
            return res[k]
    if isinstance(res.get("results"), list):
        return len(res["results"])
    return None


def _step_args(s) -> dict:
    """Args risolti dello step (resolved_args/args/raw_args)."""
    for attr in ("resolved_args", "args", "raw_args"):
        v = getattr(s, attr, None)
        if isinstance(v, dict):
            return v
        if isinstance(s, dict) and isinstance(s.get(attr), dict):
            return s[attr]
    return {}


def _is_mutating_step(s, tool: str | None = None) -> bool:
    """Prefer the runtime-resolved signed effect, then legacy verb fallback."""
    effect = (s.get("execution_effect") if isinstance(s, dict)
              else getattr(s, "execution_effect", None))
    if effect is not None:
        return effect not in {"read_only", "interactive"}
    tool = tool or _step_tool(s)
    return bool(tool and tool.startswith(MUTATING_TOOL_PREFIXES))


def terminal_collection_output(steps) -> tuple[str, dict, int] | None:
    """Return the terminal collection, not the sum of intermediate work.

    Re-reading or transforming a collection does not create more distinct
    results. Scalars, failed steps and side effects are terminal boundaries,
    not permission to resurrect an earlier collection. Explicit count-only
    results remain countable even when no rows were materialized.
    """
    for step in reversed(steps or []):
        tool = _step_tool(step)
        if not tool or tool == "final_answer" or tool.startswith("@"):
            continue
        result = _step_result(step)
        if result is None or result.get("_duplicate") is True:
            continue
        if result.get("ok") is False or _is_mutating_step(step, tool):
            return None
        # Materialized rows describe the actual terminal output. Availability
        # counters may refer to a larger collection before a display cap.
        materialized = _materialized_counts(result)
        for count in materialized.values():
            if count:
                return tool, result, count
        for key in ("item_count", "available_total", "count", "ok_count"):
            value = result.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                return tool, result, value
        if materialized:
            return tool, result, 0
        return None
    return None


def closed_row_inputs(steps) -> dict[int, tuple[int, tuple[str, ...]]]:
    """Find larger row inputs superseded by the last successful selection."""
    terminal = terminal_collection_output(steps)
    if not terminal or terminal[1] is not steps[-1].result:
        return {}
    by_position = {step.step_idx: step for step in steps}
    step = steps[-1]
    keep = terminal[2]
    bindings = {}
    while step.kind == "live" and step.ok and step.execution_effect == "read_only" and step.row_input:
        source_position, keys = step.row_input
        source = by_position.get(source_position)
        if (source is None or source_position >= step.step_idx or source.kind != "live"
                or not source.ok or source.execution_effect != "read_only"):
            break
        source_output = terminal_collection_output([source])
        if source_output and source_output[2] > keep:
            bindings[step.step_idx] = (source_position, keys)
        step = source
    return bindings


def pipeline_effect_counts(steps) -> dict | None:
    """Conteggio deterministico §7.9 degli effetti REALI di un turno.

    Ritorna None se NESSUNO step espone output contabile (turno non
    giudicabile: niente entries/results/ok_count), altrimenti:
      {countable, items, mutations, mutating_attempted, failures}
    - items     = elementi prodotti dagli step producer (len(entries)).
    - mutations = elementi REALMENTE processati dagli step mutating
                  (ok_count/n_*/len(results), §2.8).
    - failures  = step con ok=False (un run con errori non e' "vuoto").
    """
    countable = items = mutations = failures = 0
    mutating_attempted = False
    for s in steps or []:
        tool = _step_tool(s)
        if not tool or tool == "final_answer" or tool.startswith("@"):
            continue
        res = _step_result(s)
        if res is None or res.get("_duplicate") is True or res.get("error_code") == "unasked_removal":
            continue
        if res.get("ok") is False:
            failures += 1
            # §2.8 esito PARZIALE (bug live 8025922, 6/7): delete di 456 con
            # 1 rifiuto → ok=False ma ok_count=455. Saltare lo step intero
            # azzerava `mutations` → il finalizer degradava a falsa-mutazione
            # («0 modifiche reali») un turno che ne aveva fatte 455.
            if _is_mutating_step(s, tool):
                mutating_attempted = True
                _n = _mutation_count(res)
                if _n:
                    countable += 1
                    mutations += max(0, _n)
            elif isinstance(res.get("entries"), list) and res["entries"]:
                # The same rule for a producer: a search that could not read
                # some items and still returns what it found did produce it
                # (find_files_hash on a folder with unreadable files,
                # 12/11/2026). Counting nothing made the turn «failed» while
                # its answer listed the results.
                countable += 1
                items += len(res["entries"])
            continue
        if _is_mutating_step(s, tool):
            mutating_attempted = True
            # §2.8: mutating su `entries` VUOTE (pipeline-dati a 0 input) =
            # artefatto/azione VUOTA, 0 effetto reale (es. spreadsheet da 0
            # fatture, send a 0 destinatari). Contabile ma NON una mutazione →
            # il guard anti-falso-successo scatta. NB: i create "standalone"
            # (crea cartella X, senza arg entries) NON entrano qui → niente
            # falso-positivo. Turn 36a40c35/3fd7add6.
            _a = _step_args(s)
            if isinstance(_a.get("entries"), list) and len(_a["entries"]) == 0:
                countable += 1
                continue
            n = _mutation_count(res)
            if n is None:
                continue
            countable += 1
            mutations += max(0, n)
        elif (rows := _row_count(s, res, "entries")) is not None:
            countable += 1
            items += rows
        elif (rows := _row_count(s, res, "results")) is not None:
            countable += 1
            items += rows
        elif isinstance(res.get("ok_count"), int):
            countable += 1
            items += max(0, res["ok_count"])
    if countable == 0 and failures == 0:
        return None
    return {"countable": countable, "items": items, "mutations": mutations,
            "mutating_attempted": mutating_attempted, "failures": failures}


def ineffective_mutations(steps) -> list[str]:
    """Tool dei passi MUTANTI eseguiti «a vuoto» (criterio EFFICACIA L0,
    12/6/2026 — bug live 1dcc8307: delete_credentials n_deleted=0 su
    «cancella l'enrollment» cachato come fastpath → misroute auto-perpetuato).

    Confine (deterministico §7.9, per-step):
    - MUTANTE con counter contabile == 0 (n_*/ok_count/len(results)) o
      ok=False → «a vuoto»: il turno ha risposto ma NON ha prodotto
      l'effetto che il verbo d'azione richiedeva.
    - PRODUCER (find/read/list/get/filter) a 0 risultati → esito VALIDO
      (vuoto legittimo): NON riguarda questo predicato.
    - MUTANTE saltato da guard condizionale (if_prev_entries_nonempty) non
      compare fra gli step eseguiti → non giudicato.
    - MUTANTE senza output contabile o result _duplicate → non giudicabile
      → non segnalato (conservativo: mai bloccare senza evidenza).

    Ritorna la lista (eventualmente vuota) dei tool incriminati, utile per
    il log §2.8.
    """
    bad: list[str] = []
    for s in steps or []:
        tool = _step_tool(s)
        if not tool or tool == "final_answer" or tool.startswith("@"):
            continue
        if not _is_mutating_step(s, tool):
            continue
        res = _step_result(s)
        if res is None or res.get("_duplicate") is True:
            continue
        if res.get("ok") is False:
            bad.append(tool)
            continue
        # §2.8/efficacia L0: mutante che CONSUMA entries=[] = «a vuoto»
        # (artefatto vuoto su input vuoto), anche se n_created>0 → il piano
        # NON va cachato. Turn e591854e/71117eef: spreadsheet da 0 fatture
        # cachato come fastpath e ri-servito, iterando l'errore.
        _a = _step_args(s)
        if isinstance(_a.get("entries"), list) and len(_a["entries"]) == 0:
            bad.append(tool)
            continue
        n = _mutation_count(res)
        if n is not None and n <= 0:
            bad.append(tool)
    return bad


def committed_mutations(steps) -> list[str]:
    """Tool dei passi MUTANTI già COMMITTATI in questo leg (guard
    anti-doppia-esecuzione, 2/7/2026 — il fall-through self-healing L0/L1→L3
    ri-pianifica ed esegue TUTTO il framework: se il leg fallito ha già
    committato un side-effect, la ri-esecuzione lo DUPLICA §2.8/§2.9).

    Confine conservativo INVERSO a ineffective_mutations: qui il costo di un
    falso negativo è una mail/evento duplicato, quindi un mutante ok=True
    senza output contabile si ASSUME committato (mai ri-eseguire senza
    evidenza di non-effetto). Committato = ok=True, non _duplicate, non
    consumatore di entries=[] e counter assente-o->0. Solo step kind="live"
    (i seed "done" sono protetti dalla guardia dedup del proposer).
    """
    out: list[str] = []
    for s in steps or []:
        kind = getattr(s, "kind", None)
        if kind is None and isinstance(s, dict):
            kind = s.get("kind")
        if (kind or "live") != "live":
            continue
        tool = _step_tool(s)
        if not tool or tool == "final_answer" or tool.startswith("@"):
            continue
        if not _is_mutating_step(s, tool):
            continue
        res = _step_result(s)
        if res is not None and res.get("_duplicate") is True:
            continue
        # Esito PARZIALE = COMMITTATO (bug live fin-1/mat-2, 7/7): una delete
        # glob §2.4 che rimuove 3 file e rifiuta 1 system-file ha ok=False MA
        # ha mutato — considerarla «non committata» faceva ri-eseguire la
        # pipeline dal recovery (leg-1 invisibile nel turn record:
        # «cancellazioni fantasma»). Stesso criterio mutated di _undo_done.
        _partial = res is not None and (
            bool(res.get("ok_count")) or bool(res.get("results")))
        if getattr(s, "ok", None) is False and not _partial:
            continue
        if res is not None and res.get("ok") is False and not _partial:
            continue
        _a = _step_args(s)
        if isinstance(_a.get("entries"), list) and len(_a["entries"]) == 0:
            continue
        if res is None:
            out.append(tool)      # non giudicabile → assumi committato
            continue
        n = _mutation_count(res)
        if n is None or n > 0:
            out.append(tool)
    return out


def counts_indicate_noop(counts) -> bool:
    """True se i conteggi-effetti indicano una pipeline «a vuoto» (0 effetto
    REALE). Predicato condiviso (§7.9, SoT) fra:
      - recurring_tasks._scheduled_push_is_noop (push schedulato);
      - treated_issues_guard.suppress_scheduled_notify (notifica in-piano).

    Regole:
    - counts None → NON a vuoto (non giudicabile: nessuno step contabile,
      es. pure-send senza upstream → la notifica È il deliverable).
    - failures>0 → NON a vuoto (errori vanno riportati §2.8).
    - mutanti tentati → a vuoto se 0 mutazioni reali.
    - solo-lettura → a vuoto se ci sono step contabili ma 0 items prodotti.
    """
    if not isinstance(counts, dict):
        return False
    if counts.get("failures"):
        return False
    if counts.get("mutating_attempted"):
        return counts.get("mutations", 0) == 0
    return counts.get("countable", 0) > 0 and counts.get("items", 0) == 0
