#!/usr/bin/env python3
"""detection_lexicon_seed — fonte canonica IT+EN dei lessici di detection.

Unico punto in cui i lessici NL vivono nel codice (come il seed delle chiavi
i18n). Ogni `register(...)` e' idempotente: scrive solo le righe (concept,
lang) mancanti, quindi e' sicuro richiamarlo ad ogni boot.

REGOLA DI MIGRAZIONE (a regressione zero): per ogni concept, l'unione delle
forme it+en deve essere ESATTAMENTE l'insieme del costrutto hardcoded che
sostituisce. Il matcher unisce sempre {lingua_corrente} ∪ {it,en}, quindi su
istanze it/en il comportamento e' identico. Le righe per lingue nuove le
popola il daemon di traduzione (`jobs/detection_translate_pending.py`).

Per i regex morfologici "intrecciati" (unita' temporali it+en nello stesso
pattern) il pattern hand-tuned e' archiviato verbatim sotto it ED en (il
merge deduplica → compilato una volta) cosi' la copertura it/en e' corretta;
la sintesi per lingue nuove la fa il daemon dal word-list tradotto.
"""
from __future__ import annotations

import detection_lexicon as _dl
from vocab import (  # identita' canoniche = vocabolario (SoT unica)
    ACTION_SURFACES_CONCEPT,
    PROVIDER_SUFFIXES,
)


# Linguistic markers for the remaining legacy suffix families, not for all
# provider identities. Keys derive from vocab.PROVIDER_SUFFIXES; argument-based
# backends use the central provider resolver. The locale registry translates
# these seed values and invalidates stale translations when the seed changes.
_PROVIDER_MARKERS_EN = {
    "google_workspace": ["google", "drive", "gmail", "gdrive", "workspace",
                         "calendar google", "g suite"],
    # SOLO brand: MAI "photos"/"foto" nudo — parola comune che dirotterebbe le
    # query foto LOCALI (§7.3). Ogni marker contiene "google" o "gphotos".
    "google_photos": ["google photos", "google foto", "google photo",
                      "foto google", "gphotos"],
}


def _invert_surface_mapping(source: dict[str, str]) -> dict[str, list[str]]:
    """Convert the historical surface->canonical table to registry shape."""
    out: dict[str, list[str]] = {}
    for surface, canonical in source.items():
        out.setdefault(canonical, []).append(surface)
    return out


def _partition_surface_mapping(
    source: dict[str, str],
    english: frozenset[str],
    shared: frozenset[str] = frozenset(),
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Split a mixed compatibility table without changing its union/order."""
    italian_source = {
        surface: canonical for surface, canonical in source.items()
        if surface not in english or surface in shared
    }
    english_source = {
        surface: canonical for surface, canonical in source.items()
        if surface in english
    }
    return (
        _invert_surface_mapping(italian_source),
        _invert_surface_mapping(english_source),
    )


def _partition_canonical_mapping(
    source: dict[str, list[str]],
    english: frozenset[str],
    shared: frozenset[str] = frozenset(),
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Split canonical->forms while preserving duplicates and key order."""
    return (
        {
            canonical: [
                form for form in forms
                if form not in english or form in shared
            ]
            for canonical, forms in source.items()
        },
        {
            canonical: [form for form in forms if form in english]
            for canonical, forms in source.items()
        },
    )


# The prefilter compatibility corpus was deliberately bilingual: both Italian
# and English instances recognized the complete union.  The full historical
# order is retained in the Italian baseline while the English baseline is a
# clean translation source; the registry union preserves the runtime contract.
_PREFILTER_VERB_COMPAT = {
    "sposta": "move", "sposto": "move", "spostare": "move", "sposti": "move",
    "muovi": "move", "muovo": "move", "muovere": "move", "muove": "move",
    "trasferisci": "move", "trasferisco": "move", "trasferire": "move",
    "rinomina": "move", "rinomino": "move", "rinominare": "move",
    "move": "move", "moves": "move", "rename": "move", "rn": "move",
    "mv": "move", "transfer": "move",
    "cancella": "delete", "cancello": "delete", "cancellare": "delete",
    "elimina": "delete", "elimino": "delete", "eliminare": "delete",
    "rimuovi": "delete", "rimuovo": "delete", "rimuovere": "delete",
    "delete": "delete", "remove": "delete", "rm": "delete", "drop": "delete",
    "leggi": "read", "leggo": "read", "leggere": "read", "letto": "read",
    "mostra": "read", "mostro": "read", "mostrami": "read",
    "mostrare": "read", "controlla": "read", "controllo": "read",
    "controllare": "read", "apri": "read", "apro": "read",
    "aprire": "read", "read": "read", "open": "read", "show": "read",
    "view": "read", "cat": "read", "check": "read",
    "scrivi": "write", "scrivo": "write", "scrivere": "write",
    "salva": "write", "salvo": "write", "salvare": "write",
    "metti": "write", "metto": "write", "mettere": "write",
    "put": "write", "place": "write", "write": "write", "save": "write",
    "trova": "find", "trovo": "find", "trovare": "find",
    "cerca": "find", "cerco": "find", "cercare": "find",
    "find": "find", "search": "find", "locate": "find", "where": "find",
    "elenca": "list", "elenco": "list", "elencare": "list",
    "lista": "list", "list": "list", "ls": "list",
    "crea": "create", "creo": "create", "creare": "create",
    "create": "create", "mkdir": "create", "make": "create", "new": "create",
    "invia": "send", "invio": "send", "inviare": "send",
    "inviami": "send", "inviagli": "send", "manda": "send",
    "mando": "send", "mandare": "send", "mandami": "send",
    "mandagli": "send", "spedisci": "send", "spedisco": "send",
    "spedire": "send", "spediscimi": "send", "scrivimi": "send",
    "scrivigli": "send", "notifica": "send", "notificami": "send",
    "notificagli": "send", "avvisa": "send", "avvisami": "send",
    "avvisagli": "send", "send": "send", "notify": "send",
    "rispondi": "send", "rispondere": "send", "reply": "send",
    "alert": "send", "ping": "send",
    "fissa": "create", "fisso": "create", "fissare": "create",
    "prenota": "create", "prenoto": "create", "prenotare": "create",
    "book": "create", "schedule": "create", "schedules": "create",
    "scarica": "get", "scarico": "get", "scaricare": "get",
    "fetch": "get", "download": "get", "wget": "get", "curl": "get",
    "comprimi": "compress", "comprimo": "compress",
    "comprimere": "compress", "zippa": "compress",
    "compress": "compress", "zip": "compress", "tar": "compress",
    "estrai": "extract", "estraggo": "extract", "estrarre": "extract",
    "extract": "extract", "unzip": "extract", "untar": "extract",
    "cambia": "change", "cambio": "change", "cambiare": "change",
    "modifica": "change", "modifico": "change", "modificare": "change",
    "trasforma": "change", "trasformo": "change", "trasformare": "change",
    "converti": "change", "converto": "change", "convertire": "change",
    "ridimensiona": "change", "ridimensiono": "change",
    "ridimensionare": "change", "ruota": "change", "ruoto": "change",
    "ruotare": "change", "ritaglia": "change", "ritaglio": "change",
    "ritagliare": "change", "normalizza": "change",
    "normalizzo": "change", "normalizzare": "change",
    "ricodifica": "change", "ricodifico": "change",
    "ricodificare": "change", "change": "change", "modify": "change",
    "transform": "change", "convert": "change", "resize": "change",
    "rotate": "change", "crop": "change", "normalize": "change",
    "reformat": "change", "transcode": "change", "encode": "change",
    "filtra": "filter", "filtro": "filter", "filtrare": "filter",
    "filter": "filter", "descrivi": "describe", "descrivo": "describe",
    "descrivere": "describe", "riassumi": "describe",
    "riassumo": "describe", "riassumere": "describe",
    "describe": "describe", "summarize": "describe", "summary": "describe",
    "proponi": "describe", "propongo": "describe", "proporre": "describe",
    "proponimi": "describe", "proponici": "describe",
    "suggerisci": "describe", "suggerisco": "describe",
    "suggerire": "describe", "suggeriscimi": "describe",
    "suggeriscici": "describe", "raccomanda": "describe",
    "raccomando": "describe", "raccomandare": "describe",
    "raccomandami": "describe", "raccomandaci": "describe",
    "propose": "describe", "proposes": "describe", "proposing": "describe",
    "suggest": "describe", "suggests": "describe", "suggesting": "describe",
    "recommend": "describe", "recommends": "describe",
    "recommending": "describe", "arricchisci": "get",
    "arricchisco": "get", "arricchire": "get", "ottieni": "get",
    "ottengo": "get", "ottenere": "get", "get": "get", "give": "get",
    "tell": "get", "dimmi": "get", "dammi": "get",
    "calcola": "compute", "calcolo": "compute", "calcolare": "compute",
    "compute": "compute", "calculate": "compute", "hash": "compute",
    "visualizza": "read", "discard": "delete", "classifica": "sort",
    "etichetta": "classify", "label": "classify",
    "indicizza": "create", "index": "create", "order": "sort",
}

_PREFILTER_VERB_EN = frozenset({
    "move", "moves", "rename", "rn", "mv", "transfer",
    "delete", "remove", "rm", "drop",
    "read", "open", "show", "view", "cat", "check",
    "put", "place", "write", "save",
    "find", "search", "locate", "where", "list", "ls",
    "create", "mkdir", "make", "new", "book", "schedule", "schedules",
    "send", "notify", "reply", "alert", "ping",
    "fetch", "download", "wget", "curl", "compress", "zip", "tar",
    "extract", "unzip", "untar", "change", "modify", "transform",
    "convert", "resize", "rotate", "crop", "normalize", "reformat",
    "transcode", "encode", "filter", "describe", "summarize", "summary",
    "propose", "proposes", "proposing", "suggest", "suggests", "suggesting",
    "recommend", "recommends", "recommending", "get", "give", "tell",
    "compute", "calculate", "hash", "discard", "label", "index", "order",
})

_PREFILTER_OBJECT_HINTS = {
    "messages": ["mail", "email", "posta", "messaggio", "messaggi", "imap",
                 "inbox", "indesiderata", "junk", "spam", "trash", "cestino",
                 "archivio", "archive", "mittente", "oggetto",
                 "destinatario", "subject", "from"],
    "files": ["file", "files", "pdf", "csv", "xlsx", "txt",
              "documento", "documenti"],
    "images": ["foto", "photo", "photos", "image", "images", "immagine",
               "immagini", "picture", "pictures", "jpg", "jpeg", "png",
               "heic", "webp"],
    "dirs": ["directory", "directories", "cartella", "cartelle", "folder",
             "folders", "dir", "subdir", "subfolder"],
    "location": ["location", "posizione", "dove", "luogo", "geolocation",
                 "coordinate", "lat", "lon", "longitudine", "latitudine"],
    "places": ["place", "luogo", "luoghi", "geo", "city", "country",
               "citta", "comune", "indirizzo"],
    "now": ["adesso", "now", "ora", "orario", "tempo"],
    "urls": ["url", "urls", "uri", "link", "https", "http"],
    "numbers": ["numero", "numeri", "number", "numbers", "media", "stddev",
                "minimo", "massimo", "statistica"],
    "texts": ["testo", "testi", "text", "texts", "riga", "righe",
              "line", "lines", "log"],
    "packages": ["package", "pacchetto", "pip", "apt"],
    "events": ["evento", "eventi", "event", "calendar", "calendario",
               "appuntamento", "appuntamenti", "appointment", "appointments",
               "riunione", "riunioni", "meeting", "meetings", "agenda",
               "incontro", "incontri", "scadenza", "scadenze", "deadline",
               "fissa", "prenota", "book", "schedule", "orari", "orario",
               "fascia", "fasce", "slot", "slots", "mattina", "pomeriggio",
               "morning", "afternoon"],
    "calendars": ["calendario", "calendari", "calendar", "calendars"],
    "contacts": ["contatto", "contatti", "contact", "rubrica"],
    "processes": ["processo", "processi", "process", "processes", "ps",
                  "task", "pid", "cpu", "ram", "memoria", "memory",
                  "istanza", "istanze", "instance", "instances", "running",
                  "esecuzione", "daemon", "demone", "kill", "uccidi",
                  "termina", "stop"],
    "signatures": ["signature", "signatures", "policy", "policies",
                   "blacklist", "whitelist", "graylist", "forbidden", "safety"],
    "proposals": ["proposta", "proposte", "proposal", "proposals",
                  "introvertiva", "introvertive", "introvertivo", "review",
                  "candidato", "candidati", "candidate", "candidates",
                  "dedupe", "generalize", "specialize", "pending"],
    "issues": ["issue", "issues", "ticket", "segnalazione", "segnalazioni"],
    "pulls": ["pull", "pulls", "pull request", "pr", "merge request"],
    "comments": ["commento", "commenti", "comment", "comments"],
    "workflows": ["workflow", "workflows", "pipeline"],
}

# Explicit weights for editorial forms in the prefilter score.
PREFILTER_OBJECT_WEIGHTS = {"packages": {"package": 2}}


def _reencode_object_hints(payload):
    if not isinstance(payload, dict):
        return payload
    for canonical, weights in PREFILTER_OBJECT_WEIGHTS.items():
        forms = payload.get(canonical)
        if isinstance(forms, list):
            seen = set()
            unique = []
            for form in forms:
                if isinstance(form, str) and form in weights:
                    if form in seen:
                        continue
                    seen.add(form)
                unique.append(form)
            payload[canonical] = unique
    return payload


_PREFILTER_OBJECT_EN = frozenset({
    "issue", "issues", "ticket", "pull", "pulls", "pull request", "pr",
    "merge request", "comment", "comments", "workflow", "workflows", "pipeline",
    "mail", "email", "imap", "inbox", "junk", "spam", "trash", "archive",
    "subject", "from", "file", "files", "pdf", "csv", "xlsx", "txt",
    "photo", "photos", "image", "images", "picture", "pictures", "jpg",
    "jpeg", "png", "heic", "webp", "directory", "directories", "folder",
    "folders", "dir", "subdir", "subfolder", "location", "geolocation",
    "coordinate", "lat", "lon", "place", "geo", "city", "country", "now",
    "url", "urls", "uri", "link", "https", "http", "number", "numbers",
    "media", "stddev", "text", "texts", "line", "lines", "log", "package",
    "pip", "apt", "event", "calendar", "appointment", "appointments",
    "meeting", "meetings", "agenda", "deadline", "book", "schedule", "slot",
    "slots", "morning", "afternoon", "calendars", "contact", "process",
    "processes", "ps", "task", "pid", "cpu", "ram", "memory", "instance",
    "instances", "running", "daemon", "kill", "stop", "signature",
    "signatures", "policy", "policies", "blacklist", "whitelist", "graylist",
    "forbidden", "safety", "proposal", "proposals", "introvertive", "review",
    "candidate", "candidates", "dedupe", "generalize", "specialize", "pending",
})

def register_all() -> None:
    R = _dl.register

    # ── VOCABOLARIO AZIONI (RM-0005 F2/F3/F6) ────────────────────────
    # ACTIONS e le chiavi del mapping restano canoniche/non traducibili; solo
    # le superfici naturali sono risorse linguistiche.  Questo seed distribuisce
    # la baseline editoriale IT+EN. Qualunque altra lingua viene accodata e
    # materializzata dal medesimo daemon degli altri mapping di detection.
    R(
        ACTION_SURFACES_CONCEPT,
        "mapping",
        match_mode="word",
        it={
            "read": [
                "leggi", "apri", "visualizza", "mostra-il-contenuto", "conta-occorrenze-in",
                "scarica-contenuto", "richiedi-da-url",
            ],
            "write": [
                "scrivi", "salva", "sostituisci-il-contenuto", "sovrascrivi", "carica",
                "caricare",
            ],
            "move": ["sposta", "rinomina", "muovi", "cambia-estensione", "sposta-in"],
            "delete": ["cancella", "elimina", "rimuovi", "butta-via", "chiudi"],
            "create": [
                "crea-cartella", "crea-dir", "nuova-directory", "mkdir", "costruisci-indice",
                "crea-indice", "indicizza", "reindicizza", "rebuilda-indice",
                "ricostruisci-indice", "prepara-ricerca", "aggiorna-indice",
            ],
            "find": [
                "trova", "cerca", "cerca-per-nome", "cerca-pattern", "localizza",
                "cerca-i-file-che", "cerca-un-pacchetto", "cerca-un-luogo",
                "cerca-foto-simili", "cerca-volti", "ricerca-semantica",
            ],
            "list": ["elenca", "lista", "mostra-il-contenuto-di", "dammi-l'elenco-di"],
            "filter": [
                "filtra", "tieni", "scarta", "escludi", "seleziona", "subset", "estrai-righe",
                "estrai-da-testo",
            ],
            "sort": ["ordina", "classifica", "top", "primi", "ultimi"],
            "group": ["raggruppa", "aggrega-per", "partiziona-per"],
            "classify": ["classifica", "categorizza", "etichetta", "assegna-categoria"],
            "get": [
                "ottieni", "dimmi", "dammi", "che-ora-e", "dove-sono", "metadati-di",
                "leggi-stato", "elenca-processi", "snapshot",
            ],
            "set": [
                "imposta", "configura", "set", "modifica-il-valore", "chiudi", "riapri",
                "assegna", "etichetta", "cambia-stato",
            ],
            "send": [
                "invia", "manda", "mandami", "spedisci", "inoltra", "publica", "notifica",
                "notificami", "avvisami", "scrivimi",
            ],
            "describe": ["riassumi", "sintetizza", "descrivi", "punti-importanti", "panoramica"],
            "render": ["mostra", "fammi-vedere", "visualizza", "format-come"],
            "extract": [
                "scompatta", "decomprimi", "estrai-da-archivio", "unzip", "untar",
                "estrai-record", "estrai-strutturati", "ricava-dati", "parsa",
            ],
            "compress": ["comprimi", "archivia", "zippa", "gzippa", "crea-archivio"],
            "compute": [
                "calcola", "valuta", "risolvi", "fai-il-conto", "somma", "calcola-l'hash",
                "conta", "conteggia",
            ],
            "compare": ["confronta", "fai-diff", "differenza", "uguale?", "matcha?"],
            "change": [
                "cambia", "modifica", "ridimensiona", "ridimensionare", "trasforma",
                "converti", "ruota", "ritaglia", "normalizza", "rinomina-formato",
            ],
            "order": ["materializza-ordinamento"],
            "share": [
                "condividi", "concedi-accesso", "invita", "dai-permesso", "rendi-pubblico",
                "rendi-accessibile",
            ],
            "open": ["apri-il-sito", "apri-la-sessione", "vai-sul-sito", "apri-il-portale"],
            "login": ["accedi", "fai-il-login", "autenticati", "entra-nel-sito", "logga"],
            "act": ["compi-azione", "agisci-sul-sito", "clicca", "compila-e-invia"],
            "install": [
                "installa", "installare", "metti-su", "aggiungi-il-programma",
                "scarica-e-installa", "disinstalla", "rimuovi-il-programma",
            ],
            "run": ["avvia", "avviare", "lancia-programma", "esegui-programma", "fai-partire"],
            "organize": [
                "organizza", "organizzare", "riorganizza", "riorganizzare", "sistema-i-file",
            ],
            "merge": ["unisci", "combina", "concatena"],
        },
        en={
            "read": [
                "read", "open", "view", "show-contents", "count-occurrences-in",
                "download-content", "fetch-from-url",
            ],
            "write": ["write", "save", "replace-contents", "overwrite", "persist", "upload"],
            "move": ["move", "rename", "relocate", "change-extension"],
            "delete": ["delete", "remove", "erase", "drop", "discard", "close"],
            "create": [
                "create-folder", "create-directory", "mkdir", "make-dir", "build-index",
                "create-index", "index", "reindex", "rebuild-index", "prepare-search",
                "refresh-index", "update-index",
            ],
            "find": [
                "find", "locate", "search", "search-by-name", "search-pattern", "glob",
                "lookup-by-pattern", "semantic-search", "find-similar-photos", "search-faces",
            ],
            "list": ["list", "enumerate", "show-contents-of", "ls"],
            "filter": [
                "filter", "keep", "discard", "exclude", "select", "subset", "extract-lines",
                "extract-from-text",
            ],
            "sort": ["sort", "rank", "order", "top", "first", "last"],
            "group": ["group", "aggregate-by", "partition-by"],
            "classify": ["classify", "categorize", "label", "assign-category"],
            "get": [
                "get", "obtain", "tell-me", "give-me", "what-time", "where-am-i",
                "metadata-of", "read-state", "list-processes", "snapshot",
            ],
            "set": [
                "set", "configure", "update-value", "close", "reopen", "assign", "label",
                "change-state",
            ],
            "send": [
                "send", "deliver", "forward", "publish", "email", "notify", "message", "post",
                "tell",
            ],
            "describe": ["describe", "summarize", "synthesize", "highlights", "overview"],
            "render": ["render", "show", "display", "format-as"],
            "extract": [
                "extract", "unpack", "decompress", "unzip", "untar", "extract-records",
                "structured-extract", "parse-out",
            ],
            "compress": ["compress", "archive", "zip", "gzip", "pack", "bundle"],
            "compute": [
                "compute", "evaluate", "calculate", "eval-expression", "hash", "checksum",
                "count", "tally",
            ],
            "compare": ["compare", "diff", "difference", "equals", "match", "identical"],
            "change": [
                "change", "modify", "resize", "transform", "convert", "rotate", "crop",
                "normalize", "reformat",
            ],
            "order": ["order", "materialize-order"],
            "share": [
                "share", "grant-access", "give-permission", "invite-to", "make-public",
                "make-accessible",
            ],
            "open": ["open-site", "open-session", "go-to-site", "open-portal"],
            "login": ["login", "log-in", "sign-in", "authenticate"],
            "act": ["act", "do-action", "click", "fill-and-submit"],
            "install": ["install", "set-up", "add-the-program", "uninstall", "remove-the-program"],
            "run": ["run", "start", "launch", "run-program", "start-program", "launch-program"],
            "organize": ["organize", "organise", "reorganize", "reorganise", "arrange-files"],
            "merge": ["merge", "combine", "concatenate"],
        },
    )

    # ── PREFILTER: residuo lessicale RM-0005 F6 ───────────────────────
    # I nomi canonici (azioni, oggetti e coppie consumer/provider) restano
    # protocollo tecnico. Soltanto le superfici riconosciute sono traducibili.
    # Le due vecchie tabelle miste erano, per contratto, riconosciute sia in IT
    # sia in EN. La baseline completa conserva ordine e compatibilità; la slice
    # EN pulita alimenta il daemon senza presentargli forme italiane come inglesi.
    verb_forms_en = _partition_surface_mapping(
        _PREFILTER_VERB_COMPAT, _PREFILTER_VERB_EN,
    )[1]
    R("prefilter.verb_canonical", "mapping", match_mode="word",
      it=_invert_surface_mapping(_PREFILTER_VERB_COMPAT), en=verb_forms_en)
    object_hints_en = _partition_canonical_mapping(
        _PREFILTER_OBJECT_HINTS,
        _PREFILTER_OBJECT_EN,
    )[1]
    R("prefilter.object_hint", "mapping", match_mode="word",
      it=_PREFILTER_OBJECT_HINTS, en=object_hints_en,
      reencode=_reencode_object_hints)
    R("prefilter.stopword", "phrases", match_mode="word",
      it=[
          "il", "lo", "la", "i", "gli", "le", "un", "uno", "una",
          "di", "a", "da", "in", "con", "su", "per", "tra", "fra",
          "e", "o", "ma", "se", "che", "non", "ne", "ci", "si", "mi",
          "ti", "vi", "del", "della", "dei", "delle", "dello", "degli",
          "al", "alla", "ai", "alle", "dal", "dalla", "dai", "dalle",
          "nel", "nella", "nei", "nelle", "sul", "sulla", "sui", "sulle",
          "sono", "è", "ho", "ha", "hanno", "essere", "avere", "questo",
          "quella", "questi", "quelle", "quello", "miei", "tuoi", "suoi",
          "mia", "tua", "sua", "oggi", "ieri", "domani", "anche", "poi",
          "cosi", "cosi'", "molto", "piu", "piu'", "pero", "pero'",
      ],
      en=[
          "the", "a", "an", "of", "in", "on", "at", "to", "for", "with",
          "by", "from", "and", "or", "but", "if", "not", "is", "are",
          "was", "were", "be", "been", "this", "that", "these", "those",
          "my", "your", "their", "our", "today", "yesterday", "tomorrow",
      ])
    R("prefilter.italian_clitic_suffix", "phrases", match_mode="substring",
      it=[
          "celo", "cela", "celi", "cele", "cene", "cisi",
          "melo", "mela", "meli", "mele", "mene",
          "telo", "tela", "teli", "tele", "tene",
          "selo", "sela", "seli", "sele", "sene",
          "gli", "mi", "ti", "si", "ci", "vi", "ne",
          "lo", "la", "li", "le",
      ], en=[])
    R("prefilter.location_relative", "phrases", match_mode="substring",
      it=[
          "vicino a me", "vicino", "vicina", "vicini", "vicine",
          "piu vicino", "piu vicina", "piu vicini", "piu vicine",
          "piu' vicino", "piu' vicina", "qui", "qua", "intorno",
          "intorno a me", "intorno a noi", "nelle vicinanze", "nei dintorni",
          "in zona", "in giro", "vicinissimo", "vicinissima",
      ],
      en=[
          "near me", "around me", "around here", "around us", "nearby",
          "nearest", "closest", "close by", "close-by", "in the area",
          "in proximity",
      ])
    R("prefilter.exif_marker", "phrases", match_mode="substring",
      it=[
          "exif", "scattat", "metadati foto", "metadati della foto", "geotag",
          "luogo di scatto", "dove e' stata fatta", "dove è stata fatta",
          "dove e' stata scattata", "dove è stata scattata",
          "quando e' stata scattata", "quando è stata scattata",
          "con che camera", "con quale camera", "con che fotocamera",
          "che fotocamera", "modello di fotocamera", "coordinate gps",
      ],
      en=[
          "with what camera", "which camera", "where was it taken",
          "when was it taken", "where was this photo", "when was this photo",
          "capture date", "gps coordinates",
      ])
    R("prefilter.time_intent", "phrases", match_mode="word",
      it=[
          "che ora", "che ore", "ora corrente", "data corrente", "che giorno",
          "che data", "adesso", "in questo momento",
      ],
      en=[
          "what time", "what date", "current time", "current date", "what day",
          "today is", "what's the time", "right now",
      ])
    R("prefilter.generic_affinity_verb", "phrases", match_mode="word",
      it=[
          "cerca", "ricerca", "trova", "cercare", "ottieni", "ottenere",
          "leggi", "leggere", "elenca", "lista", "cancella", "rimuovi",
          "elimina", "sposta", "scrivi", "salva", "crea", "imposta",
          "invia", "filtra", "ordina", "raggruppa", "calcola", "manda",
          "mandare", "spedisci", "spedire",
      ],
      en=[
          "find", "search", "get", "read", "list", "delete", "move",
          "write", "create", "set", "send", "filter", "sort", "group",
          "compute",
      ])

    # ── SINTASSI: polarità e cambio di clausola ───────────────────────
    # Dati linguistici generali, consumabili da ogni riconoscitore che debba
    # distinguere «usa X» da «non usare X». L'algoritmo resta unico in
    # detection_lexicon.asserted_at; i domini non mantengono liste proprie.
    R("syntax.negation", "phrases", match_mode="word",
      it=["non", "mai", "senza", "nessun", "nessuna", "nessuno"],
      en=[
          "not", "never", "without", "no", "cannot", "neither", "nor",
          "don't", "don’t", "doesn't", "doesn’t", "didn't", "didn’t",
          "can't", "can’t", "couldn't", "couldn’t",
          "won't", "won’t", "wouldn't", "wouldn’t",
          "shouldn't", "shouldn’t", "mustn't", "mustn’t",
          "haven't", "haven’t", "hasn't", "hasn’t",
          "hadn't", "hadn’t", "needn't", "needn’t",
          "mightn't", "mightn’t", "mayn't", "mayn’t",
          "shan't", "shan’t", "oughtn't", "oughtn’t",
          "daren't", "daren’t", "ain't", "ain’t",
          "isn't", "isn’t", "aren't", "aren’t",
          "wasn't", "wasn’t", "weren't", "weren’t",
      ], review_policy="manual")
    R("syntax.command_invocation", "phrases", match_mode="word",
      it=["esegui", "eseguire", "eseguite", "eseguirlo", "eseguirla",
          "eseguirli", "eseguirle", "fai", "fammi", "lancia",
          "lanciare", "avvia", "avviare"],
      en=["execute", "run", "launch"], review_policy="manual")
    R("syntax.executor_reference", "phrases", match_mode="word",
      it=["la funzione esistente", "la funzione", "funzione", "l'executor", "executor"],
      en=["the existing function", "the function", "function", "the executor", "executor"],
      review_policy="manual")
    R("syntax.direct_actor", "phrases", match_mode="word",
      it=["tu", "da solo", "da sola"], en=["yourself", "on your own"],
      review_policy="manual")
    R("syntax.negative_coordination", "phrases", match_mode="word",
      it=["e", "o", "né"], en=["and", "or", "nor"],
      review_policy="manual")
    R("syntax.sequence", "phrases", match_mode="word",
      it=["poi", "e poi", "e"], en=["then", "and then", "and"],
      review_policy="manual")
    R("syntax.inhibition", "phrases", match_mode="word",
      it=["evita", "evita di", "evitare", "evitare di", "invece di"],
      en=["avoid", "instead of", "rather than", "refrain from"],
      review_policy="manual")
    R("syntax.contrast", "phrases", match_mode="word",
      it=["ma", "bensì", "invece"],
      en=["but", "instead", "rather"], review_policy="manual")

    # ── AMMINISTRAZIONE: indizi shell (RM-0005 F6) ───────────────────
    # Migrazione completa della vecchia ``_SHELL_INTENT_HINTS`` del
    # prefilter. I nomi di programmi/protocolli restano superfici tecniche;
    # le espressioni naturali sono localizzate dal normale daemon. Il consumer
    # espone soltanto l'executor admin: whitelist e consenso restano autorità
    # separate e non vengono mai concessi da queste forme.
    R("admin.shell_intent", "phrases", match_mode="word",
      it=[
          "monta", "monto", "montare", "smonta", "smontare",
          "uccidi", "termina", "killa", "ammazza", "servizio",
          "riavvia", "riavviare", "avvia", "avviare", "ferma",
          "fermare", "fermo", "permessi", "rete", "pacchetto",
          "installa", "installare", "log di sistema", "comando shell",
          "esegui", "porta", "porte", "ascolta", "ascoltante",
          "modulo kernel", "moduli kernel", "scheda video",
      ],
      en=[
          "mount", "umount", "share", "nas", "cifs", "smb", "nfs",
          "kill", "systemctl", "service", "restart", "start", "stop",
          "chmod", "chown", "permission", "ifconfig", "ip route",
          "iptables", "network", "apt", "apt-get", "package",
          "journalctl", "syslog", "shell command", "port", "ports",
          "socket", "sockets", "listening", "tcp", "udp",
          "kernel module", "video card", "gpu", "lsof", "lsblk",
          "lsmod", "lspci", "lsusb", "dmesg", "sensors", "sensor",
      ])

    # ── FILESYSTEM: classi semantiche dei file ─────────────────────────
    # Le chiavi canoniche sono tecniche e risolte da file_kinds; qui vivono
    # soltanto le forme naturali traducibili. Il classifier degli argomenti
    # ignora una forma usata come nome di cartella (es. «cartella Immagini»),
    # quindi il nome del contenitore non diventa da solo un filtro sui file.
    R("files.kind", "mapping", match_mode="word",
      it={
          "image": ["immagine", "immagini", "foto", "fotografia",
                    "fotografie", "fotografico", "fotografici"],
          "video": ["video", "filmato", "filmati"],
          "audio": ["audio", "musica", "brano", "brani", "registrazione",
                    "registrazioni"],
          "document": ["documento", "documenti", "testo", "testi"],
          "archive": ["archivio", "archivi", "compresso", "compressi"],
      },
      en={
          "image": ["image", "images", "picture", "pictures", "photo",
                    "photos", "photograph", "photographs"],
          "video": ["video", "videos", "movie", "movies", "clip", "clips"],
          "audio": ["audio", "music", "song", "songs", "recording",
                    "recordings"],
          "document": ["document", "documents", "text", "texts"],
          "archive": ["archive", "archives", "compressed"],
      })
    R("files.container_marker", "phrases", match_mode="word",
      it=["cartella", "directory"],
      en=["folder", "directory"])

    # ── UNDO ───────────────────────────────────────────────────────────
    # tool_grammar._UNDO_MARKERS (word-boundary, query_has_undo_marker)
    R("undo.grammar_marker", "phrases", match_mode="word",
      it=["annulla", "annullare", "annullo", "annullala", "ripristina",
          "ripristino", "ripristinare", "torna indietro", "torna su",
          "disfa", "disfare", "annulla l'ultimo"],
      en=["undo", "rollback"])
    # intent_extractor._UNDO_PATTERNS (substring, bypass deterministico)
    R("undo.intent_bypass", "phrases", match_mode="substring",
      it=["annulla", "annullare", "annullo", "ripristina", "torna indietro",
          "indietreggia", "anull"],
      en=["undo", "revert", "rollback"])

    # ── MAIL: posta indesiderata ───────────────────────────────────────
    # junk_mail_resolver: «sposta/cancella/filtra le email di spam / la posta
    # indesiderata» → filtro su category_hints (bulk/newsletter), NON
    # classify(junk) (= spam evidente, ~0; controprova 23/6, opzione b Roberto).
    R("mail.junk_terms", "phrases", match_mode="substring",
      it=["spam", "posta indesiderata", "indesiderata", "spazzatura",
          "posta spazzatura"],
      en=["spam", "junk", "junk mail"])

    # ── TASKS / SCHEDULING ─────────────────────────────────────────────
    # tool_grammar._TASKS_MARKERS (word-boundary)
    R("tasks.marker", "phrases", match_mode="word",
      it=["schedula", "schedulare", "ricorrente", "ricorrenti", "promemoria",
          "ricordami", "ricordati", "ricorda", "storico", "esecuzione",
          "esecuzioni", "cancella task", "elenca task", "lista task"],
      en=["task", "tasks", "schedule", "scheduled", "reminder", "remind",
          "timer", "daily", "weekly", "hourly", "history"])
    # tool_grammar._RECURRENCE_WORDS (word-boundary)
    R("tasks.recurrence_word", "phrases", match_mode="word",
      it=[], en=["daily", "weekly", "hourly"])
    # tool_grammar._RE_SCHEDULE_PHRASE (regex intrecciato → verbatim it+en)
    _SCHEDULE = (
        r"\b(?:ogni|every)\s+(?:\d+\s*)?"
        r"(?:second|minut|min\b|or[ae]\b|giorn|d[ìi]\b|settiman|mes[ei]\b|ann|"
        r"day|hour|week|month|year)"
        r"|\b(?:fra|tra)\s+(?:\d+|un[ao']?|mezz)"
    )
    R("tasks.schedule_phrase", "regex", it=[_SCHEDULE], en=[_SCHEDULE])
    # tool_grammar._RE_RECURRENCE_PHRASE (sottoinsieme stretto)
    _RECUR = (
        r"\b(?:ogni|every)\s+(?:\d+\s*)?"
        r"(?:second|minut|min\b|or[ae]\b|giorn|d[ìi]\b|settiman|mes[ei]\b|ann|"
        r"day|hour|week|month|year)"
    )
    R("tasks.recurrence_phrase", "regex", it=[_RECUR], en=[_RECUR])

    # ── SKILLS ─────────────────────────────────────────────────────────
    # tool_grammar._SKILLS_MARKERS (word-boundary)
    R("skills.marker", "phrases", match_mode="word",
      it=["capacità", "capacita", "modulo", "moduli"],
      en=["skill", "skills", "capability", "capabilities", "module",
          "modules"])

    # ── NOTIFY ─────────────────────────────────────────────────────────
    # orchestration._NOTIFY_HINTS (substring)
    R("notify.request", "phrases", match_mode="substring",
      it=["mandami", "manda", "inviami", "invia", "notificami", "scrivimi",
          "avvisami", "informami", "rispondimi"],
      en=["send me", "email me", "notify me", "let me know"])
    # orchestration._CHANNEL_HINTS (mapping canale -> forme)
    R("notify.channel", "mapping",
      it={"email": ["posta"],
          "telegram": ["telegrami", "messaggio telegram"]},
      en={"email": ["email", "e-mail", "mail"],
          "telegram": ["telegram", "chat"]})
    R("record.date_role", "mapping",
      it={"created": ["data di creazione", "data di scatto", "data dello scatto"],
          "modified": ["data di modifica", "data di ultima modifica", "ultima modifica"]},
      en={"created": ["creation date", "date of creation", "date created", "date taken", "capture date"],
          "modified": ["modification date", "date modified", "last modified", "last modification"]})
    # photo_fields_resolver: sinonimi NL -> valore-enum canonico di get_files.
    # Le CHIAVI sono i valori enum TECNICI (identici fra le lingue, non
    # tradotti); le FORME sono le superfici NL che il planner puo' emettere,
    # per lingua. La chiave speciale "all" espande a tutti i campi. Ogni
    # canonico include se stesso fra le forme (self-map: se il planner emette
    # gia' il valore corretto, resta invariato).
    R("photo.metadata_fields", "mapping",
      it={"dates.semantic": ["dates.semantic", "data", "date", "quando", "datazione"],
          "dates.created": ["dates.created", "creazione", "creato", "data di creazione", "scatto"],
          "dates.modified": ["dates.modified", "modifica", "modificato", "data di modifica"],
          "gps": ["gps", "coordinate", "coordinata", "geolocalizzazione", "posizione gps"],
          "place": ["place", "luogo", "localita", "posizione", "dove"],
          "device": ["device", "dispositivo", "fotocamera", "macchina fotografica", "modello", "marca"],
          "image_dimensions": ["image_dimensions", "dimensioni", "risoluzione", "larghezza", "altezza"],
          "size": ["size", "dimensione", "peso", "grandezza", "byte"],
          "all": ["all", "tutto", "tutti", "metadata", "metadati", "exif", "tutti i metadati"]},
      en={"dates.semantic": ["dates.semantic", "date", "dates", "when", "datetime"],
          "dates.created": ["dates.created", "created", "creation", "taken", "capture date"],
          "dates.modified": ["dates.modified", "modified", "modification"],
          "gps": ["gps", "coordinates", "geo", "geolocation", "latitude", "longitude"],
          "place": ["place", "location", "where", "city"],
          "device": ["device", "camera", "make", "model"],
          "image_dimensions": ["image_dimensions", "dimensions", "resolution", "width", "height"],
          "size": ["size", "filesize", "bytes", "weight"],
          "all": ["all", "everything", "metadata", "exif"]})

    # ── OUTPUT INTENT ──────────────────────────────────────────────────
    # output_policy._COUNT_MARKERS (regex, split pulito it/en)
    R("output.count_request", "regex",
      it=[r"\b(quant[io]|quante|numero di|conta)\b"],
      en=[r"\b(count|how many|how much)\b"])
    # output_policy._VISUALIZE_MARKERS (regex, split pulito it/en)
    R("output.visualize_request", "regex",
      it=[r"\b(mostra|mostrami|fammi vedere|vedi|visualizz\w*|guarda)\b"],
      en=[r"\b(show|show me|display|view|let me see)\b"])
    R("output.table_request", "regex",
      it=[r"\b(?:in|come|sotto forma di)\s+(?:una\s+)?tabella\b",
          r"\bformato\s+tabellare\b"],
      en=[r"\b(?:as|in)\s+(?:a\s+)?table\b",
          r"\btabular\s+(?:format|form)\b"])

    # Richiesta ESPLICITA di unicita' delle righe tabellari. Non include
    # "file duplicati" / "duplicate files": quello descrive il dominio dei
    # dati, non la cardinalita' dell'output. Il resolver che usa il concept
    # verifica inoltre che lo schema del consumer esponga `unique_rows`.
    R("tabular.unique_rows_request", "phrases", match_mode="substring",
      it=["una sola riga per", "una riga per ogni", "una riga per coppia",
          "righe uniche", "riga unica", "senza righe duplicate",
          "rimuovi le righe duplicate", "elimina le righe duplicate",
          "deduplica le righe", "ogni coppia una sola volta"],
      en=["one row per", "a single row per", "unique rows", "unique row",
          "without duplicate rows", "remove duplicate rows",
          "deduplicate rows", "each pair once"])

    # ── DIREZIONE DI UN'OPERAZIONE SUI PACCHETTI (ADR 0209, 17/8/2026) ──
    # `install_packages` porta la direzione in un argomento booleano, e il
    # modello la sbagliava in modo costante e riproducibile: «installa X»
    # produceva `uninstall=true` su 12 prove su 12, con tre riscritture
    # diverse della descrizione. La direzione e' ricavabile dalla richiesta
    # in modo deterministico, quindi non e' il modello a doverla decidere
    # (§7.9). Le forme vivono qui perche' sono traducibili: una lista
    # cablata nel codice funzionerebbe solo in italiano e inglese.
    R("packages.uninstall_request", "phrases", match_mode="substring",
      it=["disinstalla", "disinstallare", "disinstallazione",
          "rimuovi il programma", "rimuovere il programma",
          "togli il programma", "elimina il programma",
          "cancella il programma", "rimuovi l'applicazione",
          "togli l'applicazione", "elimina l'applicazione"],
      en=["uninstall", "remove the program", "remove the app",
          "delete the program", "delete the app", "get rid of the program"])

    # ── SYSTEM STATUS (intent_extractor bypass → get_processes+health) ──
    # «stato del server / come sta il server / server status» = l'INSIEME dei
    # dati di stato del sistema (Roberto 9/7) = get_processes(include_health).
    # Query ellittiche al confine semantico: l'LLM fast in prod (call
    # concorrenti) estraeva object instabile (approval/numbers, turn live 9/7)
    # → bypass DETERMINISTICO (§7.9, come undo.intent_bypass). Phrases → il
    # daemon i18n_translator le traduce per-lingua.
    R("system.status_query", "phrases", match_mode="substring",
      it=["stato del server", "stato server", "come sta il server",
          "come va il server", "salute del server", "salute del sistema",
          "stato del sistema", "stato della macchina", "come sta la macchina",
          "descrivi metnos server", "descrivi il server"],
      en=["server status", "system status", "server health", "system health",
          "how is the server", "how's the server", "describe the server",
          "machine status"])

    # ── MACHINE REFERENCE (intent bypass hardware, con health.section_focus) ──
    # «…del server / della macchina / questo pc»: la domanda riguarda LA
    # macchina (server o device) → col focus-hardware instrada a get_processes.
    R("machine.reference", "phrases", match_mode="substring",
      it=["server", ".33", "questo pc", "mio pc", "macchina", "computer",
          "sistema", "dispositivo"],
      en=["server", "this pc", "my pc", "machine", "computer", "system",
          "device"])

    # ── HEALTH SECTION FOCUS (agent_runtime._prepend_health_block_if_any) ──
    # Domanda SPECIFICA su una sezione health («qual è l'ip», «che gpu ha») →
    # il blocco-status mostra SOLO quella sezione, dettagliata. Chiavi = nomi
    # tecnici delle sezioni health (stabili cross-lingua); forme NL per lingua.
    R("health.section_focus", "mapping",
      it={"network": ["ip", "indirizzo ip", "indirizzi ip", "mac",
                      "indirizzo mac", "interfacce", "interfaccia di rete"],
          "gpu": ["gpu", "scheda video", "scheda grafica", "vram"],
          "cpu": ["cpu", "processore", "core", "frequenza"],
          "system": ["sistema operativo", "hostname", "kernel", "distro",
                     "che os", "quale os", "architettura", "come si chiama",
                     "nome del dispositivo", "nome del computer", "nome del pc",
                     "nome del mio pc", "nome del mio computer",
                     "nome della macchina"],
          "memory": ["ram", "memoria"],
          "disk": ["disco", "dischi", "spazio su disco", "spazio libero", "filesystem"],
          "thermal": ["temperatura", "temperature", "gradi"],
          "power": ["consumo", "watt", "energia", "potenza"],
          "peripherals": ["usb", "periferiche", "periferica", "nvme", "ssd"],
          "services": ["servizi", "servizio", "systemd", "demoni"],
          "load": ["carico", "load", "uptime"]},
      en={"network": ["ip", "ip address", "ip addresses", "mac",
                      "mac address", "interfaces", "network interface"],
          "gpu": ["gpu", "video card", "graphics card", "vram"],
          "cpu": ["cpu", "processor", "cores", "frequency"],
          "system": ["operating system", "hostname", "kernel", "distro",
                     "which os", "architecture", "what is the name of",
                     "device name", "computer name", "pc name", "machine name"],
          "memory": ["ram", "memory"],
          "disk": ["disk", "disks", "disk space", "free space", "filesystem"],
          "thermal": ["temperature", "temperatures", "degrees"],
          "power": ["power draw", "watts", "power consumption"],
          "peripherals": ["usb", "peripherals", "peripheral", "nvme", "ssd"],
          "services": ["services", "service", "systemd", "daemons"],
          "load": ["load", "uptime"]})

    # ── FILESYSTEM SIZE QUERY (dispatch._route_folder_size) ────────────
    # «quanto è grande la cartella X / how big is folder X» = intento
    # DIMENSIONE-cartella. Guarda: il peso di una cartella = somma dei file
    # RICORSIVI (find_files+compute), NON il conteggio delle sottodir (find_dirs).
    # Il guard combina QUESTO match con un produttore-contenitore nel piano →
    # falsi positivi bassi (una query-foto «dimensione» produce get_files, non
    # find_dirs). Regex morfologica, split pulito it/en.
    R("fs.size_query", "phrases", match_mode="substring",
      it=["quanto è grande", "quanto e grande", "quanto occupa", "quanto pesa",
          "quanto spazio", "dimensione della", "dimensione di", "dimensione del",
          "dimensione totale", "dimensione complessiva", "dimensione in",
          "quanti byte", "grandezza della", "grandezza di", "peso della",
          "peso di", "peso dei", "peso totale", "spazio occupato",
          "spazio su disco"],
      en=["how big", "how large", "how much space", "how much room",
          "folder size", "directory size", "disk usage", "size of the folder",
          "size of folder", "size of the directory", "space used"])

    # ── GEO: proximity referred to THE ASKER (dispatch guard
    # `ensure_proximity_center`) ───────────────────────────────────────
    # "the pharmacy nearest to where I am" states two things: what to look
    # for, and that the centre of the search is whoever is asking.  Without
    # the second one the provider ranks by prominence and returns namesakes
    # scattered across the country ("Farmacia" in Correzzola, Villasimius,
    # Forte dei Marmi for someone in Rome).
    #
    # `phrases`, not `regex`: the translation daemon localizes phrase lists
    # for any new language and deliberately refuses to synthesize regexes, so
    # a regex here would be a permanently two-locale rule.  The inflections
    # are therefore data, like every other phrase lexicon.
    #
    # The guard reads this concept ONLY on a step that declares a `near`
    # argument and has none, so a form such as "where I am" cannot be
    # mistaken for a filesystem question.  "in Padova" carries no proximity
    # form, keeps its named centre and is left alone.
    R("geo.self_proximity", "phrases", match_mode="substring",
      it=["vicino a me", "vicina a me", "vicini a me", "vicine a me",
          "qui vicino", "qua vicino", "qui intorno", "qua intorno",
          "intorno a me", "attorno a me", "nelle vicinanze", "nei paraggi",
          "nei dintorni", "in zona", "in questa zona", "qui in zona",
          "da queste parti", "dove sono", "dove mi trovo", "dove siamo",
          "dove ci troviamo", "piu vicino", "più vicino", "piu vicina",
          "più vicina", "piu vicini", "più vicini", "piu vicine",
          "più vicine"],
      en=["near me", "near us", "near here", "close to me", "close to us",
          "close by", "nearby", "around me", "around us", "around here",
          "where i am", "where we are", "in the area", "in my area",
          "nearest", "closest"])

    # ── MOVE «i file DA/IN una cartella» (dispatch._enrich_move_source_dir) ──
    # «sposta i file da X a Y»: X è un CONTENITORE, i file vanno enumerati
    # (find_files→move), non passati come singola dir-entry (che il safety-net
    # rifiuta). Il segnale è «i file + da/in/della cartella»; «sposta la cartella
    # X» (senza «file») NON matcha → si sposta X stessa. Regex, split it/en.
    R("fs.files_in_folder", "phrases", match_mode="substring",
      it=["i file da", "i file in", "i file nella", "i file della",
          "i file dalla", "i file dentro", "i file presenti in",
          "i file contenuti in", "tutti i file da", "tutti i file in",
          "gli allegati da", "i documenti da", "i documenti in"],
      en=["the files in", "the files from", "the files inside", "files in the",
          "files from the", "all files in", "all the files in"])

    # ── WEB SCRAPING ───────────────────────────────────────────────────
    # output_format._COOKIE_BANNER_MARKERS (substring)
    R("web.cookie_banner", "phrases", match_mode="substring",
      it=["questo sito utilizza cookie", "uso dei cookie", "accetta i cookie",
          "cookie tecnici", "proseguendo nella navigazione",
          "informativa sulla privacy"],
      en=["this site uses cookies", "we use cookies", "accept cookies",
          "cookie policy", "by continuing to browse", "privacy policy"])

    # ── DIALOG CONFIRMATIONS ───────────────────────────────────────────
    # Consumed by `channels/daemon._classify_yes_no` (free reply in chat,
    # whole-word match) and by `channels/daemon.parse_step_value` (answer to a
    # `yes_no` step, exact equality). SINGLE authority: neither of them keeps
    # a list of its own.
    #
    # BOUNDARY, and it is worth more than the list: only the affirmation and
    # only the negation belong here. Until 2026-08-16 `confirm.yes` also held
    # «alza | aumenta | rilancia | piu'», left over from the result-widening
    # dialog — made non-blocking on 3/6 and never opened since
    # (`_orchestrate_cap_expand_dialog` has no caller in production). They
    # stayed alive on the approval cards, though: answering «aumenta» to «do I
    # approve this privileged command?» counted as YES. Removed.
    # Do NOT bring them back: if a «more» is ever needed it is another
    # concept, with another name, and whoever translates it will know what
    # they are translating.
    #
    # `word`: «sinistra» does not contain a yes, «yesterday» does not contain
    # a yes. Accented and unaccented variants are BOTH listed, because people
    # write «piu» and «si» as much as «piu'» and «si'».
    R("confirm.yes", "phrases", match_mode="word", review_policy="manual",
      it=["si", "sì"],
      en=["yes", "y", "ok", "okay"])
    R("confirm.no", "phrases", match_mode="word", review_policy="manual",
      it=["no", "annulla", "lascia", "niente"],
      en=["n", "stop"])

    # ── OBJECT CLASSIFICATION (store sink) ─────────────────────────────
    # dispatch._normalize_store_clauses (D2-c, 18/6): riferimento a uno
    # STORE/ARCHIVIO/RACCOLTA interno (object=entries). Forme con
    # preposizione: lo store-sink, non il sostantivo nudo (evita "vai allo
    # store"). Sicuro a falsi-positivi: il flip a entries scatta SOLO su una
    # clausola NON-routabile (tool-existence guard), mai su tool reali.
    R("object.store_sink", "phrases", match_mode="substring",
      it=["nello store", "nel store", "dallo store", "dal store", "allo store",
          "nell'archivio", "nell archivio", "dall'archivio", "nella raccolta",
          "dalla raccolta", "store interno", "archivio interno",
          "raccolta dati", "database interno", "datastore"],
      en=["in the store", "to the store", "into the store", "from the store",
          "internal store", "data store", "datastore", "internal archive",
          "internal collection", "data collection"])

    # ── CONNETTORI MULTI-STEP ──────────────────────────────────────────
    # compound_decomposer._CONNECTOR_PATTERN: solo le PAROLE (i simboli ,;&&
    # sono lingua-invarianti, restano nel builder del pattern di split).
    R("compound.connector_word", "phrases", match_mode="word",
      it=["e", "poi", "infine"], en=["and", "then", "after", "finally"])

    # ── CREDENTIALS: etichette dei campi nella chat ───────────────────
    # I valori vengono estratti PRIMA del planner; solo queste forme
    # traducibili identificano i due campi, senza imporre un comando CLI.
    R("credentials.field_label", "mapping", match_mode="word",
      it={"username": ["utente", "nome utente", "user", "username", "usr",
                       "email", "e-mail", "login"],
          "password": ["password", "passwd", "passphrase", "pwd", "psw",
                       "pass"]},
      en={"username": ["user", "username", "user id", "userid", "usr",
                       "email", "e-mail", "login"],
          "password": ["password", "passwd", "passphrase", "pwd", "pass"]},
      review_policy="manual")
    R("credentials.pair_connector", "phrases", match_mode="word",
      it=["e", "con"], en=["and", "with"], review_policy="manual")
    # Superficie canonica usata da TUTTI i boundary prima di Tutor/planner e
    # dallo scrub dei log. E' separata dal riconoscimento delle coppie perché
    # deve coprire anche un singolo OTP/token/secret. Una nuova lingua viene
    # popolata dallo stesso daemon degli altri lessici di input.
    R("credentials.redaction_label", "phrases", match_mode="word",
      it=["password", "passwd", "passphrase", "pwd", "psw", "pass",
          "username", "user", "utente", "nome utente", "usr", "uname",
          "otp", "2fa", "codice otp", "codice 2fa", "codice di verifica",
          "secret", "segreto", "token", "api key", "api-key", "chiave api"],
      en=["password", "passwd", "passphrase", "pwd", "pass",
          "username", "user", "user id", "userid", "usr", "uname",
          "otp", "2fa", "one-time code", "verification code",
          "secret", "token", "api key", "api-key"],
      review_policy="manual")
    # Prefisso chiuso per una coppia senza ':'/'='. Deve coincidere con
    # l'intero testo prima della coppia: parole generiche come
    # "autenticazione" in una domanda non attestano mai un segreto.
    # Equality is enforced by credential_intake._has_intake_prefix after the
    # localized forms are loaded; the lexicon supports only substring/word.
    R("credentials.intake_prefix", "phrases", match_mode="substring",
      it=["credenziali", "dati di accesso"],
      en=["credentials", "access credentials"], review_policy="manual")

    # ── SITES: azioni browser in linguaggio naturale ──────────────────
    # Chiavi tecniche chiuse; le superfici sono traducibili e non vivono nel
    # broker. "apri/open" e' click senza URL, navigazione con URL esplicito.
    R("sites.action_verb", "mapping", match_mode="word",
      it={"goto": ["vai", "naviga", "visita", "raggiungi"],
          "click": ["clicca", "premi", "seleziona", "scegli", "tocca", "apri"],
          "fill": ["compila", "scrivi", "inserisci", "digita"],
          "submit": ["invia", "conferma", "salva", "pubblica"],
          "wait": ["attendi", "aspetta", "pausa"]},
      en={"goto": ["go", "navigate", "visit", "reach"],
          "click": ["click", "press", "select", "choose", "tap", "open"],
          "fill": ["fill", "write", "enter", "type"],
          "submit": ["submit", "confirm", "save", "publish"],
          "wait": ["wait", "pause"]},
      review_policy="manual")
    # Both baselines provide the same instructions for the canonical parser.
    builtin_login_actions = {"login": ["click login"], "continue": ["click login continue"]}
    R("sites.login_builtin_action", "mapping", match_mode="word",
      it=builtin_login_actions, en=builtin_login_actions, review_policy="manual")
    # Target che porta dalla landing page al form di autenticazione. Serve al
    # guard sites per distinguere un click PRE-login dalle azioni richieste
    # dopo l'accesso, senza imporre una sintassi alla frase dell'utente.
    R("sites.login_entry_target", "phrases", match_mode="word",
      it=["accedi", "accesso", "entra", "login", "log in", "sign in",
          "area riservata", "area clienti", "area personale", "account"],
      en=["sign in", "log in", "login", "access", "enter", "account",
          "customer area", "member area", "personal area"])
    # Sottoinsieme che identifica un controllo di autenticazione DIRETTO. I
    # reveal generici (account/area personale) restano nel concetto precedente
    # come fallback, ma non devono vincere su un vero link di accesso.
    R("sites.login_direct_target", "phrases", match_mode="word",
      it=["accedi", "accesso", "entra", "login", "log in", "sign in"],
      en=["sign in", "log in", "log on", "login", "access", "enter"])
    # Indizi di un'area per gli utenti, non prove di un modulo di accesso.
    # L'esplorazione li usa solo se il link porta a una pagina diversa; un
    # ingresso esplicito resta sempre prioritario.
    R("sites.login_area_hint", "phrases", match_mode="word",
      it=["privati", "area privata", "clienti", "utenti registrati"],
      en=["private", "private customers", "members", "registered users",
          "customer area"])
    # Intento forte di autenticazione espresso sull'intero comando. E' distinto
    # dal nome di un controllo: impedisce che un semplice testo "Accedi" nella
    # pagina recluti login_sites, ma copre le formulazioni naturali con cui
    # l'utente chiede di autenticarsi senza dover nominare l'executor.
    R("sites.login_intent", "phrases", match_mode="word",
      it=["accedi al sito", "accedi sul sito", "accedi a", "fai login",
          "effettua il login", "effettua login", "effettua l'accesso",
          "effettua accesso", "autenticati", "entra nel portale",
          "entra nell'area riservata", "login sul sito"],
      en=["sign in to", "log in to", "login to", "authenticate to",
          "authenticate on", "enter the customer area",
          "enter the member area"])
    # Forma naturale di ingresso al sito usata come mandato di sessione. E' un
    # concetto distinto perche' il seed preserva i payload gia' tradotti delle
    # chiavi esistenti: una nuova chiave si propaga senza sovrascriverli.
    R("sites.session_entry_intent", "phrases", match_mode="word",
      it=["entra nel sito"], en=["enter the site"])
    R("sites.no_credentials", "phrases", match_mode="word",
      it=["senza credenziali", "senza usare le credenziali",
          "non usare le credenziali", "senza login", "non fare login",
          "non accedere", "solo pagina pubblica"],
      en=["without credentials", "do not use credentials",
          "don't use credentials", "without login", "do not log in",
          "do not sign in", "public page only"])
    # Procedure interne traducibili. Le chiavi canoniche restano nel codice;
    # tutte le forme linguistiche con cui utente e pagina le esprimono vivono
    # qui, cosi' l'interazione non diventa un mini-linguaggio della CLI.
    R("sites.search_action_verb", "phrases", match_mode="word",
      it=["cerca", "trova", "ricerca"],
      en=["search", "find", "look for"])
    # Richiesta di un insieme di record dalla pagina, distinta da una lettura
    # scalare o da una semplice navigazione. Il guard sites usa solo questo
    # concetto semantico; le forme linguistiche restano qui, traducibili.
    R("sites.structured_record_request", "phrases", match_mode="word",
      it=["dimmi quali", "quali sono", "dimmi i", "dimmi gli", "dimmi le",
          "elenca", "fammi l'elenco", "dammi l'elenco", "dammi la lista",
          "mostrami i", "mostrami gli", "mostrami le", "estrai i",
          "estrai gli", "estrai le"],
      en=["tell me which", "which are", "what are", "list", "give me a list",
          "show me all", "extract the"])
    # Ricerca espressa con articolo plurale: e' una collezione anche senza un
    # quantificatore esplicito ("trova le mie ..."). Regex linguistiche nel DB,
    # non nel router; il contesto sites resta una precondizione in dispatch.
    R("sites.collection_search_request", "regex",
      it=[r"\b(?:cerca|trova|ricerca)\s+(?:(?:tutt[ei]|tutti)\s+)?(?:i|gli|le)\b"],
      en=[r"\b(?:find|search(?:\s+for)?|list)\s+(?:all\s+)?(?:my\s+|the\s+)?(?:[\w'-]+\s+){0,3}[\w'-]+s\b"])
    R("sites.search_entry_target", "phrases", match_mode="word",
      it=["cerca", "ricerca", "apri ricerca", "mostra ricerca"],
      en=["search", "find", "open search", "show search"])
    R("sites.personal_goal_marker", "phrases", match_mode="word",
      it=["mio", "mia", "miei", "mie", "personale"],
      en=["my", "mine", "personal"])
    R("sites.account_reveal_control", "phrases", match_mode="word",
      it=["account", "menu account", "profilo", "menu profilo"],
      en=["account", "account menu", "profile", "profile menu"])
    # Verbi con cui si CHIEDE qualcosa. A RADICE, come i gate del Tutor: una
    # radice copre ogni flessione — imperativo, gerundio, riflessivo, pronome
    # attaccato — senza enumerare le forme, e una lingua nuova porta le sue.
    # Dicono COME si chiede, non CHE COSA si cerca.
    R("text.request_verb", "regex",
      it=[r"\b(?:mostr|elenc|dimm|damm|dic|d[ai]mmi|trov|cerc|legg|guard|"
          r"visualizz|riassum|descriv|fatemi|famm|vogl|vorre|voglio|ved)\w*"],
      en=[r"\b(?:show|list|tell|give|find|search|read|look|display|summar|"
          r"describ|see|want|would like)\w*"])
    # Verbs that carry no content of their own: to be and to have, plus the
    # forms that build a compound tense around another verb. They are the
    # grammar of a request ("which mails HAVE I received", "which accounts DO
    # you HAVE"), never the thing being looked for, and no page attests them.
    # Irregular by nature, so these are forms and not roots: a root exists only
    # where inflection preserves it, and here it does not.
    # A form that is also a common noun stays OUT of the family: "stato" is the
    # state of the server far more often than a participle of "essere", and
    # "done" is the label of a tab before it is an auxiliary. A family member
    # that erases a noun costs more than the noise it removes.
    R("text.auxiliary_verb", "regex",
      it=[r"\b(?:sono|sei|siamo|siete|e'|era|erano|eri|eravamo|eravate|"
          r"essere|ho|hai|ha|abbiamo|avete|hanno|avevo|avevi|"
          r"aveva|avevamo|avevate|avevano|avere|avut[oi])\b"],
      en=[r"\b(?:is|are|am|was|were|be|been|have|has|had|having|"
          r"do|does|did)\b"])
    R("sites.goal_term_alias", "mapping", match_mode="word",
      it={"booking": ["prenotazione", "prenotazioni", "viaggio", "viaggi",
                       "booking", "bookings", "trip", "trips"]},
      en={"booking": ["booking", "bookings", "trip", "trips",
                       "prenotazione", "prenotazioni", "viaggio", "viaggi"]})
    # Stati/facet trasversali alle UI. Il canonicale inglese rende confrontabili
    # query e controlli anche quando genere, numero o lingua differiscono
    # (es. «prenotazioni passate» -> tab «Passati»). Concetto nuovo per
    # propagarsi anche nei DB persistenti senza sovrascrivere goal_term_alias.
    R("sites.goal_state_alias", "mapping", match_mode="word",
      it={
          "past": ["passato", "passata", "passati", "passate",
                   "precedente", "precedenti"],
          "future": ["futuro", "futura", "futuri", "future",
                     "prossimo", "prossima", "prossimi", "prossime",
                     "in programma"],
          "cancelled": ["cancellato", "cancellata", "cancellati",
                        "cancellate", "annullato", "annullata", "annullati",
                        "annullate"],
          "archived": ["archiviato", "archiviata", "archiviati",
                       "archiviate"],
      },
      en={
          "past": ["past", "previous", "prior"],
          "future": ["future", "upcoming", "scheduled"],
          "cancelled": ["cancelled", "canceled"],
          "archived": ["archived"],
      })
    # Typed invoice dates and exact-year intent for conservative stream cutoff.
    R('sites.invoice_date_field', "regex",
      it=['^(data (?:della )?fattura|invoice date)$'],
      en=['^(data (?:della )?fattura|invoice date)$'])
    R('sites.invoice_year_range', "regex",
      it=['\\b(?:prima|dopo|fino|entro|sino|oltre|tra|fra|dal|dall|precedenti|antecedenti|tranne|eccetto|esclus\\w*|non|before|after|until|through|between|since|except|excluding|not|older|newer|prior|earlier|later)(?=\\b|20\\d{2})', '\\b(?:up\\s+to|at\\s+most|no\\s+later\\s+than)(?=\\b|20\\d{2})'],
      en=['\\b(?:prima|dopo|fino|entro|sino|oltre|tra|fra|dal|dall|precedenti|antecedenti|tranne|eccetto|esclus\\w*|non|before|after|until|through|between|since|except|excluding|not|older|newer|prior|earlier|later)(?=\\b|20\\d{2})', '\\b(?:up\\s+to|at\\s+most|no\\s+later\\s+than)(?=\\b|20\\d{2})'])
    R('sites.invoice_object', "regex",
      it=['\\b(?:fattur\\w*|bollett\\w*|invoices?|bills?)\\b'],
      en=['\\b(?:fattur\\w*|bollett\\w*|invoices?|bills?)\\b'])
    R("sites.continuation_target", "phrases", match_mode="word",
      it=["mostra altro", "mostra altri", "mostra altre", "carica altro",
          "carica altri", "carica altre", "vedi altro", "vedi altri",
          "vedi altre", "altri risultati", "altre fatture",
          "pagina successiva", "prossima pagina", "successivo", "avanti"],
      en=["show more", "load more", "view more", "more results",
          "more invoices", "next page", "next", "continue"])
    # Stato transitorio della superficie, usato soltanto insieme a segnali DOM
    # di caricamento o come testo breve visibile. Non prova mai da solo che il
    # goal sia stato raggiunto e non contiene label specifiche di un sito.
    R("sites.loading_marker", "phrases", match_mode="substring",
      it=["caricamento", "sto caricando", "attendi"],
      en=["loading", "please wait", "fetching"])
    R("sites.goal_noise", "phrases", match_mode="word",
      it=["a", "al", "alla", "alle", "con", "da", "dal", "dalla", "de",
          "dei", "del", "della", "di", "e", "gli", "i", "il", "in",
          "la", "le", "lo", "mio", "mia", "miei", "mie", "nel", "nella",
          "per", "su", "un", "una"],
      en=["a", "an", "and", "at", "for", "from", "in", "of", "on",
          "the", "to", "with", "my"])
    # Concetto additivo per installazioni che hanno gia' il payload immutabile
    # di goal_noise. Completa le preposizioni articolate italiane: sono
    # grammatica della richiesta, mai termini di contenuto da cercare nel DOM.
    R("sites.goal_noise_articulated_preposition", "phrases", match_mode="word",
      it=["al", "allo", "alla", "ai", "agli", "alle",
          "dal", "dallo", "dalla", "dai", "dagli", "dalle",
          "del", "dello", "della", "dei", "degli", "delle",
          "nel", "nello", "nella", "nei", "negli", "nelle",
          "sul", "sullo", "sulla", "sui", "sugli", "sulle"],
      en=[])
    # Only an explicit navigation prefix can wrap an object in this container;
    # it is never global goal noise or a word to drop inside a record's name.
    R("sites.goal_navigation_container", "phrases", match_mode="word",
      it=["sezione"], en=["section"])
    # A tabular destination is distinct from a source ("from/da a sheet").
    # Used only next to a registered tabular noun at a phrase margin.
    R("sites.goal_tabular_destination_preposition", "phrases", match_mode="word",
      it=["in", "nel", "nella", "nello", "nei", "negli", "nelle", "su",
          "sul", "sulla", "sullo", "sui", "sugli", "sulle"],
      en=["in", "into", "to"])
    # Connettivi che introducono l'oggetto di una relazione: descrivono il
    # legame grammaticale, non un termine che debba comparire nella pagina.
    # Tenerli separati dalle preposizioni rende l'estensione i18n additiva.
    R("text.relation_connector", "phrases", match_mode="word",
      it=["riguardo", "riguarda", "riguardano", "riguardante",
          "riguardanti", "relativo", "relativa", "relativi", "relative",
          "concernente", "concernenti", "inerente", "inerenti"],
      en=["regarding", "concerning", "related", "about"])
    # The words with which a question is BUILT: they say that something is
    # being asked, never what is being asked for, and no page control is named
    # after them. Additive like the articulated prepositions above, and general
    # like the request verbs: a question has the same shape in every domain.
    R("text.interrogative", "phrases", match_mode="word",
      it=["che", "chi", "cosa", "quale", "quali", "quanto", "quanta",
          "quanti", "quante", "come", "dove", "quando", "perche"],
      en=["what", "which", "who", "whom", "whose", "how", "where", "when",
          "why"])
    # The determiner that says MANY, in the shape a request has: a verb, then
    # what is asked for. It is what separates "the invoice" from "the
    # invoices", and it is general like the interrogatives above - no domain
    # names it. Italian marks the plural on the determiner itself; English
    # marks it on the noun, so there the determiner is read together with the
    # word that follows it.
    R("text.plural_determiner", "regex",
      it=[r"\b(?:i|gli|le|dei|degli|delle|miei|mie|tuoi|tue|nostri|nostre"
          r"|questi|queste|quali)\b"],
      en=[r"\b(?:my|our|your|these|those|the|all)\s+"
          r"(?:[\w'-]+\s+){0,2}[\w'-]+s\b"])
    R("sites.goal_scope_quantifier", "phrases", match_mode="word",
      it=["tutto", "tutta", "tutti", "tutte", "ogni", "intero", "intera",
          "interi", "intere", "elenco completo", "lista completa"],
      en=["all", "every", "entire", "complete list"])
    # "online" can qualify a document; a search verb makes it a scope.
    R("sites.external_search_scope", "phrases", match_mode="word",
      it=["sul web", "su internet", "nel web", "in internet",
          "cerca online", "cercare online", "ricerca online",
          "cerca anche online"],
      en=["on the web", "on internet", "web search", "internet search",
          "search the web", "search the internet", "search online",
          "look online", "look up online", "find online"])
    # Modalita' dell'executor immagini web. Il router combina questi segnali
    # linguistici con object=images: il lessico non decide mai da solo il tool.
    R("images.web_search_scope", "phrases", match_mode="word",
      it=["sul web", "su internet", "nel web", "in internet", "online"],
      en=["on the web", "on internet", "web search", "internet search",
          "online"])
    R("images.reverse_search_intent", "phrases", match_mode="word",
      it=["ricerca inversa", "immagini simili", "immagine simile",
          "foto simili", "foto simile", "origine dell'immagine",
          "origine della foto", "da dove viene questa immagine",
          "da dove viene questa foto", "questa immagine", "questa foto",
          "immagine allegata", "foto allegata"],
      en=["reverse image search", "reverse search", "similar images",
          "similar image", "similar photos", "similar photo",
          "image origin", "photo origin", "where this image comes from",
          "where this photo comes from", "this image", "this photo",
          "attached image", "attached photo"])
    R("sites.privacy_reject_target", "phrases", match_mode="word",
      it=["rifiuta", "rifiuta tutti", "rifiuta tutto", "solo necessari",
          "continua senza accettare"],
      en=["reject", "reject all", "decline", "decline all",
          "necessary only", "only necessary", "continue without accepting"],
      translations={
          "zh": ["拒绝", "拒绝全部", "仅限必要"],
          "ar": ["رفض", "رفض الكل", "الضرورية فقط"],
      })
    # Concetto additivo: `register` non sovrascrive payload seed gia' installati.
    # La forma nominale e' comune nelle UI italiane e resta consumata soltanto
    # dal locator privacy strutturale, mai come click testuale libero.
    R("sites.privacy_reject_noun_target", "phrases", match_mode="word",
      it=["rifiuto"], en=[])
    # Stessa ragione: frasi di chiusura che tengono solo i cookie necessari
    # (Fineco, 1/11/2026). Valgono solo come inizio dell'etichetta del controllo.
    R("sites.privacy_reject_phrase_target", "phrases", match_mode="word",
      it=["chiudi e prosegui solo con i cookies tecnici",
          "chiudi e prosegui solo con i cookie tecnici",
          "prosegui solo con i cookie tecnici", "prosegui solo con i cookies tecnici",
          "continua solo con i cookie necessari", "continua solo con i cookies necessari"],
      en=["continue with necessary cookies only", "continue with essential cookies only",
          "continue with only necessary cookies"])
    # Marker del CONTENITORE, distinti dalle azioni. Il broker li combina con
    # struttura modale/fixed e un target di rifiuto esatto: una parola isolata
    # nel corpo pagina non e' mai sufficiente per produrre un click.
    R("sites.privacy_overlay_marker", "phrases", match_mode="substring",
      it=["cookie", "scelte pubblicitarie", "consenso", "privacy"],
      en=["cookie", "advertising choices", "consent", "privacy"])
    R("sites.login_continue_target", "phrases", match_mode="word",
      it=["continua", "avanti", "prosegui", "successivo"],
      en=["continue", "next", "proceed"])
    R("sites.overlay_dismiss_target", "phrases", match_mode="word",
      it=["chiudi", "chiudi dialogo", "chiudi finestra", "chiudi modale",
          "chiudi pannello", "ignora",
          "non ora", "non adesso", "forse dopo", "piu tardi", "ho capito",
          "capito", "va bene", "annulla"],
      en=["close", "close dialog", "close modal", "close window",
          "close panel", "dismiss",
          "dismiss dialog", "not now", "maybe later", "later", "got it",
          "understood", "okay", "cancel"])
    # `OK` e' un riconoscimento internazionale, non un'etichetta di sito. Un
    # concept nuovo propaga anche sui DB persistenti dove il seed precedente e'
    # intenzionalmente immutabile.
    R("sites.overlay_acknowledge_target", "phrases", match_mode="word",
      it=["ok"], en=["ok"])
    R("sites.two_factor_push_marker", "phrases", match_mode="substring",
      it=["approva la richiesta", "conferma sul dispositivo",
          "notifica sul telefono", "controlla il telefono"],
      en=["approve the request", "confirm on your device",
          "notification on your phone", "check your phone"])
    # Richieste complete del modulo: il non/not interno riguarda il robot,
    # non nega la verifica. Il consumer richiede un messaggio proprio visibile.
    R("sites.human_verification_marker", "phrases", match_mode="word",
      it=["verifica che non sei un robot", "verifica di essere umano"],
      en=["verify that you are not a robot", "verify you are human"])
    # Parole funzionali e nomi del tipo di controllo non fanno parte del nome
    # accessibile cercato. Esempio naturale: "clicca sul pulsante Accedi" ->
    # target "accedi". Lessico traducibile, non sintassi obbligatoria.
    R("sites.action_target_noise", "phrases", match_mode="word",
      it=["il", "lo", "la", "i", "gli", "le", "un", "uno", "una",
          "sul", "sullo", "sulla", "sui", "sugli", "sulle",
          "pulsante", "bottone", "link", "collegamento", "voce"],
      en=["the", "a", "an", "on", "button", "link", "item", "control"])
    # Accessible-name di controlli che espandono la navigazione. Si usa solo
    # quando il target e' gia' presente nel testo pagina ma non interagibile;
    # il broker richiede unicita' + gate e poi risolve di nuovo il target.
    R("sites.reveal_control", "phrases", match_mode="word",
      it=["apri menu", "apri il menu", "mostra menu", "menu di navigazione"],
      en=["open menu", "show menu", "open navigation menu",
          "show navigation menu"])
    # agent_runtime._MULTISTEP_CONJUNCTIONS_RE (regex)
    R("query.multistep", "regex",
      it=[r"\b(e\s+poi|e\s+dopo|e\s+inoltre|e\s+anche|inoltre|poi|"
          r"dopodiche'|dopodiche)\b"],
      en=[r"\b(and\s+then|and\s+also|and\s+after|moreover|then|afterwards|"
          r"additionally)\b"])

    # ── PROVIDER (provider.markers → tool_grammar.provider_gate_names) ──
    # Brand/nomi propri en-canonici; le altre lingue aggiungono nomi comuni
    # localizzati via daemon. mapping suffix -> markers (match word).
    # CHIAVI derivate da vocab.PROVIDER_SUFFIXES (SoT unica dell'identità
    # provider, zero duplicazione); VALORI = i marker NL i18n qui sopra.
    R("provider.markers", "mapping", match_mode="word",
      it={},
      en={f"_{p}": _PROVIDER_MARKERS_EN[p] for p in PROVIDER_SUFFIXES})

    # ── PLANNER MARKERS (agent_runtime) ────────────────────────────────
    # _LLM_REFUSAL_MARKERS (substring) — testo di rifiuto LLM in un arg
    R("llm.refusal_marker", "phrases", match_mode="substring",
      it=["come modello linguistico", "come un modello linguistico",
          "in qualità di assistente", "in qualita di assistente",
          "in qualità di modello", "in qualita di modello",
          "non ho accesso diretto", "non ho accesso ai tuoi",
          "non posso eseguire questa", "non posso completare questa",
          "non sono in grado di", "mi dispiace, non posso",
          "mi dispiace ma non posso", "non posso fornire",
          "non posso accedere"],
      en=["as a language model", "as an ai", "as an a.i",
          "as an artificial intelligence", "i do not have access",
          "i don't have access", "i'm unable to", "i am unable to",
          "i cannot fulfill", "i cannot assist", "i can't assist",
          "i'm sorry, i can"])
    # _HEALTH_IMPERATIVE_KEYWORDS (substring; "stop " con spazio finale)
    R("health.imperative", "phrases", match_mode="substring",
      it=["uccidi", "ferma", "termina", "spegni", "manda", "invia", "scrivi",
          "esegui", "lancia", "riavvia"],
      en=["kill", "stop ", "restart"])
    # _COUNT_QUANTIFIER_MARKERS (substring; spazi significativi preservati)
    R("count.quantifier", "phrases", match_mode="substring",
      it=["quanti ", "quante ", " conta ", "numero di "],
      en=["how many ", " count "])
    # args_extractor._extract_count (E.2, 2/7/2026): CAP/conteggio ESPLICITO.
    # Capture group = il numero. Due forme: (a) prefisso di cap + numero
    # («prime 5», «top 3», «al massimo 10»); (b) numero + sostantivo
    # CONTABILE adiacente («100 foto», «10 mail»). Il sostantivo adiacente
    # disambigua conteggio-vs-altro: «foto del 2020» (anno) e «da 50 euro»
    # (prezzo) NON matchano — mai iniettare il primo intero qualsiasi.
    R("count.cap_pattern", "regex",
      it=[r"\b(?:prim[ie]|top|al massimo|massimo|non pi[uù]' ?di|fino a)"
          r"\s+(\d{1,4})\b",
          r"\b(\d{1,4})\s+(?:foto|immagini|file|documenti|allegati|mail|"
          r"email|messaggi|conversazioni|eventi|appuntamenti|contatti|"
          r"persone|cartelle|directory|task|attivit[aà]|issue|pull|url|"
          r"link|pagine|righe|voci|elementi|risultati|video|processi|"
          r"pacchetti|luoghi|posti|calendari|firme|proposte|credenziali|"
          r"numeri|testi|canzoni|brani)\b"],
      en=[r"\b(?:first|top|at most|max|maximum|no more than|up to)"
          r"\s+(\d{1,4})\b",
          r"\b(\d{1,4})\s+(?:photos?|pictures?|images?|files?|documents?|"
          r"attachments?|mails?|emails?|messages?|conversations?|events?|"
          r"appointments?|contacts?|persons?|people|folders?|directories|"
          r"dirs?|tasks?|issues?|pulls?|urls?|links?|pages?|lines?|entries|"
          r"items?|results?|videos?|processes|packages?|places?|calendars?|"
          r"signatures?|proposals?|credentials?|numbers?|texts?|songs?|"
          r"tracks?)\b"])
    # _RESUME_AFTER_DIALOG_HINTS_IT/EN (substring; gia' separati per lingua)
    R("dialog.resume_hint", "phrases", match_mode="substring",
      it=["mandami", "manda", "inviami", "invia", "notificami", "scrivimi",
          "avvisami", "informami",
          "e poi crea", "e poi prenota", "e poi fissa", "e poi sposta",
          "e poi cancella", "e poi invia", "e poi manda",
          "e crea", "e prenota", "e fissa", "e sposta", "e cancella",
          "e invia", "e manda"],
      en=["send me", "notify me", "tell me", "email me", "let me know",
          "and create", "and book", "and schedule", "and move",
          "and delete", "and send", "and notify",
          "then create", "then book", "then schedule", "then send"])

    # ── TUTOR: gate di certificazione a radice flessiva ────────────────
    # Consumati da scripts/certify_tutor_f2.py: una voce "lex:tutor_gate.<x>"
    # nelle alternative di `must_cover` delega il gate a `match(concept,
    # text)`, che unisce le forme it∪en → un solo gate copre risposte in
    # entrambe le lingue e le flessioni (crearlo, directories, posizioni,
    # amministrative). SOLO i concetti falliti per flessione: i gate literal
    # («Fermati se»/“Stop if”) restano nel corpus di proposito, fedeli
    # all'intestazione. Le lingue future le sintetizza il daemon.
    R("tutor_gate.create", "regex",
      it=[r"\bcrea\w*|\bcreazion\w*"], en=[r"\bcreat\w*"])
    R("tutor_gate.directory", "regex",
      it=[r"\bcartell\w*|\bdirector\w*"], en=[r"\bfolder\w*|\bdirector\w*"])
    R("tutor_gate.one_off", "regex",
      it=[r"\buna sola\b|\bsingola esecuzion\w*|\buna volta\b"],
      en=[r"\bone[- ]off\b|\bsingle run\b|\bone[- ]time\b"])
    R("tutor_gate.hash", "regex",
      it=[r"\bhash\b|\bimpront\w*"], en=[r"\bhash\w*|\bfingerprint\w*"])
    R("tutor_gate.location", "regex",
      it=[r"\bposizion\w*|\bgeolocal\w*"], en=[r"\blocation\b|\bgeolocat\w*"])
    R("tutor_gate.admin_role", "regex",
      it=[r"\bamministrat\w*|\badmin\b"], en=[r"\badmin\w*"])
    R("tutor_gate.retry", "regex",
      it=[r"\briprov\w*"], en=[r"\bretry\b"])
    # «l'ultima operazione»: il letterale nel corpus di certificazione passava
    # o falliva secondo la flessione scelta dal composer (misurato instabile
    # fra due passate: «ultimo» invece di «ultima»). Il gate copre la radice.
    R("tutor_gate.last", "regex",
      it=[r"\bultim\w*|\bprecedent\w*"],
      en=[r"\blast\b|\blatest\b|\bmost recent\b|\bprevious\b"])
    # Termine tecnico invariante fra le lingue: pattern verbatim it+en, come
    # i regex intrecciati in testa al file (il merge deduplica).
    R("tutor_gate.pull_request", "regex",
      it=[r"\bpull request\w*"], en=[r"\bpull request\w*"])

    # Extensions keep large domain inventories reviewable without turning this
    # authoritative entry point into a second runtime consumer.
    from detection_lexicon_seed_args import register_all as _register_args
    from detection_lexicon_seed_codegen import register_detection as _register_codegen
    from detection_lexicon_seed_dialog import register_all as _register_dialog
    from detection_lexicon_seed_geo import register_all as _register_geo
    from detection_lexicon_seed_parsers import register_all as _register_parsers
    from detection_lexicon_seed_reconciliation import register_all as _register_reconciliation
    from detection_lexicon_seed_residual_am import register_all as _register_residual_am
    from detection_lexicon_seed_residual_nz import register_all as _register_residual_nz
    from detection_lexicon_seed_resolvers import register_detection as _register_resolvers
    from detection_lexicon_seed_routing import register_all as _register_routing
    from detection_lexicon_seed_runtime_safety import register_all as _register_runtime_safety
    from detection_lexicon_seed_security import register_all as _register_security
    _register_args()
    _register_codegen()
    _register_dialog()
    _register_geo()
    _register_parsers()
    _register_reconciliation()
    _register_residual_am()
    _register_residual_nz()
    _register_resolvers()
    _register_routing()
    _register_runtime_safety()
    _register_security()
