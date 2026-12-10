#!/usr/bin/env python3
"""Generate the bilingual introduction to the Metnos web interface.

The page is a MAP, not an inventory.  Field lists, controls, procedures, and
stop conditions of each administration page live once in the surfaces registry
(`runtime/ui_surfaces.py`) and reach the reader through the Tutor, which serves
them with registry authority.  Republishing them here would duplicate the same
evidence at a lower authority and make both copies compete for the same
retrieval slot, so this document carries only what the registry cannot state:
the orientation prose, the organizing rule, and the page names it derives so
the map cannot go stale.
"""

from __future__ import annotations

import argparse
import html
import sqlite3
import sys
from contextlib import closing
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime"
SEED = ROOT / "install/data/i18n_seed.sqlite"
OUTPUTS = {
    "it": ROOT / "docs" / "it" / "interface.html",
    "en": ROOT / "docs" / "en" / "interface.html",
}

if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

from ui_surfaces import TextLookup, catalog, settings_navigation  # noqa: E402


TEXT = {
    "it": {
        "title": "L'interfaccia di Metnos",
        "description": (
            "Struttura dell'interfaccia di Metnos: i due canali di "
            "conversazione e le pagine amministrative raccolte in Settings."),
        "nav_home": "Metnos",
        "nav_start": "Aprire e usare Metnos",
        "nav_manual": "Guida all'architettura",
        "nav_domains": "Guida alle funzioni",
        "nav_tutor": "Come funziona il Tutor",
        "eyebrow": "Guida introduttiva · chat e impostazioni",
        "lead": "Due canali per parlare con Metnos, un'area per amministrarlo",
        "intro": (
            "Il modo principale di usare Metnos è la conversazione. "
            "L'interfaccia rende visibile ciò che il dialogo non rappresenta "
            "altrettanto bene: lo stato del sistema e i controlli con cui "
            "governarlo. Questa pagina ne descrive la struttura e indica dove "
            "trovare ciascuna funzione amministrativa."),
        "count_pages": "pagine di amministrazione",
        "count_sections": "sezioni di Settings",
        "contract": (
            "Questa mappa viene generata dall'elenco di pagine definito nel "
            "codice di Metnos. Nomi, percorsi e indirizzi seguono quindi "
            "l'interfaccia. Per conoscere i campi, i comandi e i passi da "
            "seguire in una pagina, chiedi al Tutor: usa le informazioni "
            "dell'installazione in uso."),
        "jump_channels": "Due canali, una stessa identità",
        "jump_settings": "Struttura di Settings",
        "jump_access": "Accesso e visibilità",
        "jump_ask": "Chiedere al Tutor",
        "channels_title": "Due canali, una stessa identità",
        "channels_body": (
            "Metnos è accessibile dalla chat web dell'istanza e da Telegram. "
            "Entrambi i canali riconoscono la stessa identità e le stesse "
            "autorizzazioni, ma conservano conversazioni e cronologie separate. "
            "Le pagine di amministrazione appartengono esclusivamente "
            "all'interfaccia web: un percorso di Settings indicato su Telegram "
            "deve quindi essere aperto nel browser. Se la chat web viene aperta "
            "su un secondo dispositivo mentre una sessione è già attiva, "
            "Metnos propone tre alternative. «Annulla» conserva la sessione "
            "esistente e lascia il nuovo browser in sola lettura; «Rendi attiva "
            "questa sessione» attiva la conversazione già presente nel nuovo "
            "browser; «Continua la sessione precedente» trasferisce sul nuovo "
            "dispositivo la conversazione del primo. Le cronologie non vengono "
            "unite e il browser a cui è revocata la sessione attiva passa in "
            "sola lettura. Sessioni e cronologie sono separate per utente: un "
            "conflitto che riguarda il proprietario non coinvolge un ospite, e "
            "viceversa."),
        "settings_title": "Struttura di Settings",
        "settings_body": (
            "Settings è l'area amministrativa dell'interfaccia web. La pagina "
            "iniziale presenta una panoramica dello stato del sistema. Le "
            "sezioni elencate qui sotto raccolgono le pagine per argomento. "
            "Ogni pagina è raggiungibile seguendo il percorso "
            "«Settings &gt; Sezione &gt; Pagina» e ha un indirizzo che comincia "
            "con <code>/admin</code>. Le etichette sono disponibili in italiano "
            "e in inglese; se la lingua scelta non è ancora tradotta, "
            "l'interfaccia usa la versione inglese. Il Tutor riporta il percorso "
            "con le stesse etichette mostrate nell'interfaccia."),
        "root_label": "Panoramica",
        "map_title": "Mappa dell'interfaccia di Metnos",
        "map_desc": (
            "La mappa collega i due canali di conversazione a Settings e alle "
            "sezioni amministrative, indicando l'indirizzo di ciascuna "
            "pagina."),
        "map_conversation": "stessa identità · cronologie separate",
        "map_chip_web": "chat web",
        "map_chip_telegram": "Telegram",
        "map_only_web": "Settings si apre solo qui",
        "map_root_note": "panoramica dello stato",
        "map_caption": (
            "Percorsi e indirizzi seguono le pagine definite nel codice. Il "
            "Tutor descrive i contenuti e i controlli di ciascuna pagina in base "
            "all'installazione effettivamente in uso."),
        "access_title": "Accesso e visibilità",
        "access_body": (
            "Le pagine sotto <code>/admin</code> richiedono il ruolo di "
            "amministratore dell'istanza e non sono accessibili agli ospiti. Il "
            "Tutor può spiegare una pagina a chi è autorizzato a conoscerla. "
            "Ricevere una spiegazione non concede però il permesso di aprire "
            "quella pagina o di modificarne i dati."),
        "ask_title": "Chiedere al Tutor",
        "ask_body": (
            "Non è necessario memorizzare la mappa. Puoi chiedere, per esempio: "
            "«Mostrami quale embedder è configurato in Settings &gt; Sistema "
            "&gt; Modelli e indicami come raggiungere la pagina dalla chat web». "
            "Il Tutor risponde sia dalla chat web sia da Telegram, ma i percorsi "
            "amministrativi si aprono sempre nel browser. Quando chiedi dove si "
            "trovi una funzione o che cosa contenga una pagina, la risposta usa "
            "il percorso, l'indirizzo e i contenuti verificati nell'istanza in "
            "uso, non una descrizione generica. Se la pagina non è disponibile "
            "nell'installazione, il Tutor lo dichiara senza suggerire un percorso "
            "inesistente."),
        "footer": (
            "Pagina generata da <code>scripts/generate_ui_reference.py</code> "
            "a partire dall'elenco delle pagine definito nel codice. Per conoscere "
            "i dati e i controlli effettivamente disponibili in una specifica "
            "installazione, consulta il Tutor."),
    },
    "en": {
        "title": "The Metnos interface",
        "description": (
            "Structure of the Metnos interface: its two conversation "
            "channels and the administration pages collected in Settings."),
        "nav_home": "Metnos",
        "nav_start": "Opening and using Metnos",
        "nav_manual": "Architecture guide",
        "nav_domains": "Capability guide",
        "nav_tutor": "How the Tutor works",
        "eyebrow": "Getting started · chat and settings",
        "lead": "Two ways to talk to Metnos, one place to manage it",
        "intro": (
            "Conversation is the primary way to use Metnos. The interface "
            "makes visible what dialogue represents less effectively: system "
            "state and the controls used to govern it. This page describes its "
            "structure and shows where to find each administrative function."),
        "count_pages": "administration pages",
        "count_sections": "Settings sections",
        "contract": (
            "This map is generated from the list of pages defined in the "
            "Metnos code. Names, paths, and addresses therefore follow the "
            "interface. Ask the Tutor about a page's fields, controls, or "
            "instructions: it uses information from your installation."),
        "jump_channels": "Two channels, one identity",
        "jump_settings": "Settings structure",
        "jump_access": "Access and visibility",
        "jump_ask": "Ask the Tutor",
        "channels_title": "Two channels, one identity",
        "channels_body": (
            "Metnos is available through the instance's web chat and through "
            "Telegram. Both channels recognise the same identity and authority, "
            "but keep separate conversations and histories. Administration "
            "pages belong exclusively to the web interface: a Settings path "
            "mentioned on Telegram must therefore be opened in a browser. If "
            "the web chat is opened on a second device while another session "
            "is active, Metnos offers three choices. Cancel preserves the "
            "existing session and leaves the new browser read-only; Make this "
            "session active activates the conversation already present in the "
            "new browser; Continue the previous session transfers the first "
            "device's conversation to the new one. Histories are not merged, "
            "and the browser whose active session is revoked becomes read-only. "
            "Sessions and histories remain separate for each user: an owner "
            "session conflict does not involve a guest, and vice versa."),
        "settings_title": "Settings structure",
        "settings_body": (
            "Settings is the administration area of the web interface. Its "
            "first page provides an overview of system state. The sections "
            "listed below group pages by subject. Each page is reached through "
            "“Settings &gt; Section &gt; "
            "Page” and has an address beginning with <code>/admin</code>. Labels "
            "are available in Italian and English; if the selected language is "
            "not translated yet, the interface uses English. The Tutor reports "
            "paths using the same labels shown by the interface."),
        "root_label": "Overview",
        "map_title": "Map of the Metnos interface",
        "map_desc": (
            "The map connects the two conversation channels to Settings and "
            "its administration sections, showing each page's address."),
        "map_conversation": "same identity · separate histories",
        "map_chip_web": "web chat",
        "map_chip_telegram": "Telegram",
        "map_only_web": "Settings opens here only",
        "map_root_note": "status overview",
        "map_caption": (
            "Paths and addresses follow the pages defined in the code. The Tutor "
            "describes each page's content and controls according to the "
            "installation currently in use."),
        "access_title": "Access and visibility",
        "access_body": (
            "Pages under <code>/admin</code> require the instance administrator "
            "role and are not available to guests. The Tutor can explain a "
            "page to someone allowed to know about it. An explanation does "
            "not grant permission to open the page or change its data."),
        "ask_title": "Ask the Tutor",
        "ask_body": (
            "You do not need to memorise the map. For example, ask: “Show me "
            "which embedder is configured under Settings &gt; System &gt; Models "
            "and tell me how to reach the page from the web chat.” The Tutor "
            "answers in both the web chat and Telegram, but administration "
            "paths always open in a browser. When you ask where a function is "
            "or what a page contains, the answer uses the path, address, and "
            "contents verified in the current installation, not a generic "
            "description. If the page is unavailable, the Tutor says so rather "
            "than suggesting a path that does not exist."),
        "footer": (
            "Page generated by <code>scripts/generate_ui_reference.py</code> "
            "from the list of pages defined in the code. Ask the Tutor which data and "
            "controls are actually available on a specific installation."),
    },
}

_STYLE = (
    ":root{--ink:#25231f;--muted:#69645b;--paper:#fcfaf6;--warm:#f3eee4;"
    "--line:#ded5c5;--navy:#173f6b;--blue:#2b6cb0;--green:#477342;"
    "--bronze:#9a512f;--white:#fff}"
    "*{box-sizing:border-box}html{scroll-behavior:smooth}"
    "body{margin:0;background:var(--paper);color:var(--ink);"
    "font:16px/1.62 Inter,'Segoe UI',system-ui,sans-serif}a{color:var(--navy)}"
    ".shell{max-width:1180px;margin:auto;padding:0 28px}"
    "nav{display:flex;gap:18px;flex-wrap:wrap;padding:20px 0;"
    "border-bottom:1px solid var(--line);font-size:.92rem}"
    "nav a{text-decoration:none;font-weight:650}"
    ".hero{padding:74px 0 42px;display:grid;"
    "grid-template-columns:minmax(0,1.5fr) minmax(260px,.7fr);gap:46px;"
    "align-items:end}"
    ".eyebrow{text-transform:uppercase;letter-spacing:.12em;"
    "color:var(--bronze);font-size:.76rem;font-weight:800}"
    "h1{font-family:Georgia,serif;color:var(--navy);"
    "font-size:clamp(2.45rem,6vw,5rem);line-height:1.02;margin:.25em 0}"
    ".lead{font:1.35rem/1.5 Georgia,serif;color:var(--navy);max-width:720px}"
    ".hero-note{background:var(--navy);color:white;padding:26px;"
    "border-radius:4px;box-shadow:12px 12px 0 var(--warm)}"
    ".hero-note strong{display:block;font:2.2rem Georgia,serif}"
    ".hero-note span{color:#dce8f6}"
    ".contract{border-left:5px solid var(--green);background:#eef5eb;"
    "padding:20px 24px;margin:0 0 34px}"
    ".jump{display:flex;flex-wrap:wrap;gap:9px;margin:0 0 62px}"
    ".jump a{border:1px solid var(--line);background:white;padding:7px 12px;"
    "border-radius:999px;text-decoration:none;font-size:.86rem}"
    "section{margin:0 0 62px;scroll-margin-top:20px}"
    ".section-title{display:flex;gap:18px;align-items:center;"
    "border-bottom:2px solid var(--navy);margin-bottom:22px;"
    "padding-bottom:12px}"
    ".section-title>span{font:2.4rem Georgia,serif;color:var(--bronze)}"
    ".section-title h2{margin:0;color:var(--navy);font:1.8rem Georgia,serif}"
    ".prose{max-width:820px}"
    ".group{margin:26px 0 0}"
    ".group h3{font:1.25rem Georgia,serif;color:var(--navy);margin:0 0 12px;"
    "padding-bottom:6px;border-bottom:1px solid var(--line)}"
    ".pages{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));"
    "gap:14px;margin:0;padding:0;list-style:none}"
    ".pages li{background:var(--white);border:1px solid var(--line);"
    "border-left:4px solid var(--navy);padding:16px 18px}"
    ".pages strong{display:block;color:var(--navy);font:1.05rem Georgia,serif}"
    ".pages .where{display:block;font-size:.78rem;color:var(--bronze);"
    "font-weight:700;margin:4px 0 8px}"
    ".pages code{font-size:.75rem;background:var(--warm);padding:3px 6px;"
    "border-radius:3px}"
    ".pages p{margin:6px 0 0;font-size:.92rem;color:var(--muted)}"
    "figure{margin:8px 0 34px}"
    ".map{display:block;width:100%;height:auto;max-width:100%}"
    ".map .shadow{fill:rgba(53,42,25,.07)}"
    ".map .band{fill:none;stroke:var(--line);stroke-dasharray:5 4}"
    ".map .band-label{fill:var(--bronze);font:800 10px Inter,'Segoe UI',"
    "sans-serif;text-anchor:middle;text-transform:uppercase;"
    "letter-spacing:.14em}"
    ".map .chip-live{fill:var(--navy)}"
    ".map .chip-alt{fill:var(--white);stroke:var(--line)}"
    ".map .chip-label{fill:var(--navy);font:600 13px Inter,'Segoe UI',"
    "sans-serif;text-anchor:middle}"
    ".map .chip-label-live{fill:#fff}"
    ".map .wire{stroke:var(--line);stroke-width:2;fill:none;"
    "stroke-linecap:round}"
    ".map .wire-strong{stroke:var(--blue)}"
    ".map .wire-note{fill:var(--blue);font:600 10.5px Inter,'Segoe UI',"
    "sans-serif}"
    ".map .joint{fill:var(--line)}"
    ".map .root{fill:var(--navy)}"
    ".map .root-label{fill:#fff;font:700 17px Georgia,serif;"
    "text-anchor:middle}"
    ".map .root-route{fill:#c9dcf1;font:10.5px ui-monospace,monospace;"
    "text-anchor:middle}"
    ".map .head{fill:var(--warm);stroke:var(--line)}"
    ".map .head-index{fill:var(--bronze);font:700 13px Georgia,serif}"
    ".map .head-label{fill:var(--navy);font:800 11px Inter,'Segoe UI',"
    "sans-serif;text-transform:uppercase;letter-spacing:.09em}"
    ".map .page{fill:var(--white);stroke:var(--line)}"
    ".map .edge{fill:var(--navy)}"
    ".map .page-label{fill:var(--navy);font:700 14px Georgia,serif}"
    ".map .page-route{fill:var(--muted);font:10.5px ui-monospace,monospace}"
    "figcaption{margin-top:12px;font-size:.85rem;color:var(--muted);"
    "max-width:820px}"
    "footer{border-top:1px solid var(--line);padding:28px 0 48px;"
    "color:var(--muted);font-size:.86rem}"
    "@media(max-width:800px){.hero{grid-template-columns:1fr;padding-top:45px}"
    ".pages{grid-template-columns:1fr}.shell{padding:0 16px}}"
)


# Geometria della mappa: interi fissi, nessuna misura del testo, così due
# esecuzioni producono gli stessi byte e il `--check` resta significativo.
_PAD = 18
_COL_W = 190
_COL_GAP = 18
_CHANNEL_H = 78
_CHIP_W = 152
_CHIP_H = 34
_CHIP_GAP = 16
_ROOT_W = 306
_ROOT_H = 62
_HEAD_H = 32
_ROW_H = 62
_ROW_GAP = 12


def _map_svg(lang: str, navigation: tuple[dict, ...], lookup: TextLookup) -> str:
    """Mappa a colpo d'occhio: dai due canali a Settings, sezione per sezione.

    Il segmentatore del Tutor considera solo blocchi testuali (h1-h3, p, li,
    pre, tr), quindi questa figura serve il lettore umano senza aggiungere
    evidenza al corpus.
    """

    text = TEXT[lang]
    groups = [g for g in navigation if g["items"] and g["label"]]
    root = next(s for g in navigation if not g["label"] for s in g["items"])

    columns = len(groups)
    body_w = columns * _COL_W + (columns - 1) * _COL_GAP
    width = body_w + 2 * _PAD
    rows = max(len(g["items"]) for g in groups)
    centre = _PAD + body_w // 2

    channel_w = 2 * _CHIP_W + _CHIP_GAP + 48
    channel_x = centre - channel_w // 2
    root_y = _PAD + _CHANNEL_H + 46
    bus_y = root_y + _ROOT_H + 28
    head_y = bus_y + 24
    first_row_y = head_y + _HEAD_H + 18
    height = first_row_y + rows * (_ROW_H + _ROW_GAP) - _ROW_GAP + _PAD

    def col_x(index: int) -> int:
        return _PAD + index * (_COL_W + _COL_GAP)

    out = [
        f'<svg class="map" viewBox="0 0 {width} {height}" role="img" '
        'aria-labelledby="map-title map-desc" '
        'xmlns="http://www.w3.org/2000/svg">',
        f'<title id="map-title">{html.escape(text["map_title"])}</title>',
        f'<desc id="map-desc">{html.escape(text["map_desc"])}</desc>',
    ]

    # Banda dei canali: la stessa identità, con cronologie distinte.
    chip_y = _PAD + 30
    left_x = centre - _CHIP_W - _CHIP_GAP // 2
    right_x = centre + _CHIP_GAP // 2
    out.append(
        f'<rect class="band" x="{channel_x}" y="{_PAD}" width="{channel_w}" '
        f'height="{_CHANNEL_H}" rx="6"/>'
        f'<text class="band-label" x="{centre}" y="{_PAD + 20}">'
        f'{html.escape(text["map_conversation"])}</text>'
        f'<rect class="chip chip-live" x="{left_x}" y="{chip_y}" '
        f'width="{_CHIP_W}" height="{_CHIP_H}" rx="17"/>'
        f'<text class="chip-label chip-label-live" x="{left_x + _CHIP_W // 2}" '
        f'y="{chip_y + 22}">{html.escape(text["map_chip_web"])}</text>'
        f'<rect class="chip chip-alt" x="{right_x}" y="{chip_y}" '
        f'width="{_CHIP_W}" height="{_CHIP_H}" rx="17"/>'
        f'<text class="chip-label" x="{right_x + _CHIP_W // 2}" '
        f'y="{chip_y + 22}">{html.escape(text["map_chip_telegram"])}</text>')

    # Discesa annotata: a Settings si arriva solo dalla chat web. La linea
    # scende diritta dal chip al bordo della scheda, che è più larga dei due
    # chip: nessun gomito da leggere.
    entry_x = left_x + _CHIP_W // 2
    out.append(
        f'<path class="wire wire-strong" d="M{entry_x} {chip_y + _CHIP_H}'
        f'V{root_y}"/>'
        f'<text class="wire-note" x="{entry_x + 12}" '
        f'y="{root_y - 14}">{html.escape(text["map_only_web"])}</text>')

    out.append(
        f'<rect class="shadow" x="{centre - _ROOT_W // 2 + 3}" y="{root_y + 4}" '
        f'width="{_ROOT_W}" height="{_ROOT_H}" rx="5"/>'
        f'<rect class="root" x="{centre - _ROOT_W // 2}" y="{root_y}" '
        f'width="{_ROOT_W}" height="{_ROOT_H}" rx="5"/>'
        f'<text class="root-label" x="{centre}" y="{root_y + 26}">'
        f'{html.escape(root.label(lang, lookup=lookup))}</text>'
        f'<text class="root-route" x="{centre}" y="{root_y + 46}">'
        f'{html.escape(root.route)} · {html.escape(text["map_root_note"])}'
        '</text>')

    first_mid = col_x(0) + _COL_W // 2
    last_mid = col_x(columns - 1) + _COL_W // 2
    out.append(
        f'<path class="wire" d="M{centre} {root_y + _ROOT_H}V{bus_y}"/>'
        f'<path class="wire" d="M{first_mid} {bus_y}H{last_mid}"/>')

    for index, group in enumerate(groups):
        x = col_x(index)
        mid = x + _COL_W // 2
        out.append(
            f'<path class="wire" d="M{mid} {bus_y}V{head_y}"/>'
            f'<circle class="joint" cx="{mid}" cy="{bus_y}" r="3.5"/>'
            f'<rect class="head" x="{x}" y="{head_y}" width="{_COL_W}" '
            f'height="{_HEAD_H}" rx="16"/>'
            f'<text class="head-index" x="{x + 16}" y="{head_y + 22}">'
            f'{index + 1:02d}</text>'
            f'<text class="head-label" x="{x + 40}" y="{head_y + 21}">'
            f'{html.escape(group["label"])}</text>')
        for row, surface in enumerate(group["items"]):
            y = first_row_y + row * (_ROW_H + _ROW_GAP)
            out.append(
                f'<rect class="shadow" x="{x + 2}" y="{y + 3}" '
                f'width="{_COL_W}" height="{_ROW_H}" rx="4"/>'
                f'<rect class="page" x="{x}" y="{y}" width="{_COL_W}" '
                f'height="{_ROW_H}" rx="4"/>'
                f'<rect class="edge" x="{x}" y="{y}" width="4" '
                f'height="{_ROW_H}"/>'
                f'<text class="page-label" x="{x + 16}" y="{y + 25}">'
                f'{html.escape(surface.label(lang, lookup=lookup))}</text>'
                f'<text class="page-route" x="{x + 16}" y="{y + 45}">'
                f'{html.escape(surface.route)}</text>')
    out.append("</svg>")
    return "".join(out)


def _page_item(surface, lang: str, lookup: TextLookup) -> str:
    """One map entry: name, where it is, its address, one line of purpose."""

    return (
        "<li>"
        f"<strong>{html.escape(surface.label(lang, lookup=lookup))}</strong>"
        f'<span class="where">{html.escape(surface.breadcrumb(lang, lookup=lookup))}'
        f" · <code>{html.escape(surface.route)}</code></span>"
        f"<p>{html.escape(surface.summary(lang, lookup=lookup))}</p>"
        "</li>"
    )


def _groups(lang: str, navigation: tuple[dict, ...], lookup: TextLookup) -> str:
    """Render the Settings map."""

    text = TEXT[lang]
    blocks: list[str] = []
    for group in navigation:
        if not group["items"]:
            continue
        label = group["label"] or text["root_label"]
        items = "".join(_page_item(s, lang, lookup) for s in group["items"])
        blocks.append(
            f'<div class="group"><h3>{html.escape(label)}</h3>'
            f'<ul class="pages">{items}</ul></div>')
    return "".join(blocks)


def render(lang: str) -> str:
    text = TEXT[lang]
    other = "en" if lang == "it" else "it"
    # Public documentation uses the shipped edition of every page text.
    with closing(sqlite3.connect(f"{SEED.as_uri()}?mode=ro&immutable=1", uri=True)) as conn:
        texts = {
            (key, language): value
            for key, language, value in conn.execute(
                "SELECT key, lang, text FROM i18n WHERE lang=? "
                "AND needs_translation=0 AND trim(text)<>''", (lang,),
            )
        }

    def lookup(key: str, language: str) -> str:
        return texts[key, language]

    navigation = settings_navigation(lang, lookup=lookup)
    groups = _groups(lang, navigation, lookup)
    figure = (
        f'<figure>{_map_svg(lang, navigation, lookup)}'
        f'<figcaption>{html.escape(text["map_caption"])}</figcaption></figure>')
    pages = len(catalog())
    sections = sum(bool(group["items"] and group["label"]) for group in navigation)
    return f'''<!DOCTYPE html>
<!-- Generated by scripts/generate_ui_reference.py; edit the generator, not this file. -->
<html lang="{lang}"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Metnos — {html.escape(text["title"])}</title>
<meta name="description" content="{html.escape(text["description"], quote=True)}">
<meta name="robots" content="index, follow">
<link rel="canonical" href="https://metnos.com/{lang}/interface">
<link rel="alternate" hreflang="it" href="https://metnos.com/it/interface">
<link rel="alternate" hreflang="en" href="https://metnos.com/en/interface">
<link rel="alternate" hreflang="x-default" href="https://metnos.com/en/interface">
<link rel="stylesheet" href="/assets/metnos.css?v=20260822-2">
<script defer src="/assets/wiki-shell.js?v=20260822-2"></script>
<style>
{_STYLE}
</style></head><body>
<div class="shell">
<nav><a href="index.html">← {text["nav_home"]}</a><a href="webui.html">{text["nav_start"]}</a><a href="domains.html">{text["nav_domains"]}</a><a href="architecture/index.html">{text["nav_manual"]}</a><a href="architecture/tutor.html">{text["nav_tutor"]}</a><a href="/{other}/interface.html" hreflang="{other}">{other.upper()}</a></nav>
<header class="hero"><div><div class="eyebrow">{text["eyebrow"]}</div><h1>{text["lead"]}</h1><p class="lead">{text["intro"]}</p></div><div class="hero-note"><strong>{pages}</strong><span>{text["count_pages"]}</span><strong>{sections}</strong><span>{text["count_sections"]}</span></div></header>
<p class="contract">{text["contract"]}</p>
<div class="jump"><a href="#channels">{html.escape(text["jump_channels"])}</a><a href="#settings">{html.escape(text["jump_settings"])}</a><a href="#access">{html.escape(text["jump_access"])}</a><a href="#ask">{html.escape(text["jump_ask"])}</a></div>

<section id="channels">
  <div class="section-title"><span>01</span><h2>{html.escape(text["channels_title"])}</h2></div>
  <p class="prose">{text["channels_body"]}</p>
</section>

<section id="settings">
  <div class="section-title"><span>02</span><h2>{html.escape(text["settings_title"])}</h2></div>
  <p class="prose">{text["settings_body"]}</p>
  {figure}
  {groups}
</section>

<section id="access">
  <div class="section-title"><span>03</span><h2>{html.escape(text["access_title"])}</h2></div>
  <p class="prose">{text["access_body"]}</p>
</section>

<section id="ask">
  <div class="section-title"><span>04</span><h2>{html.escape(text["ask_title"])}</h2></div>
  <p class="prose">{text["ask_body"]}</p>
</section>

<footer>{text["footer"]}</footer>
</div></body></html>
'''


def write_reference(*, check: bool = False) -> bool:
    changed = False
    for lang, output in OUTPUTS.items():
        content = render(lang)
        current = output.read_text(encoding="utf-8") if output.is_file() else ""
        if content == current:
            continue
        changed = True
        if not check:
            output.write_text(content, encoding="utf-8")
    return changed


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    changed = write_reference(check=args.check)
    if args.check and changed:
        print("ui reference docs are stale", file=sys.stderr)
        return 1
    if not args.check:
        print(f"generated {len(catalog())} interface pages in 2 locales")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
