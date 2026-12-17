#!/usr/bin/env python3
"""Versioned natural-language resources for deterministic runtime parsers.

The consumers keep ownership of grammar, captures, bounds and canonical
identifiers.  This module owns only surface forms.  A parser family is exposed
only when every resource in that family is ready for the active language; this
prevents a partially materialized translation from assembling a hybrid grammar.

Italian and English remain additive baselines, matching the historical parser
behaviour.  A third language must first materialize the complete family.
"""
from __future__ import annotations

import detection_lexicon as _dl


ORDERING_CONCEPTS = (
    "parser.ordering.mode_verb",
    "parser.ordering.group_connector",
    "parser.ordering.group_prefix",
    "parser.ordering.count_word",
    "parser.ordering.count_connector",
    "parser.ordering.sort_connector",
    "parser.ordering.sort_prefix",
    "parser.ordering.article",
    "parser.ordering.key_stop",
    "parser.ordering.descending",
    "parser.ordering.field_alias",
)

TIME_RESOLVER_CONCEPTS = (
    "parser.time.past_determiner",
    "parser.time.unit",
    "parser.time.singular_unit",
    "parser.time.past_postfix.h",
    "parser.time.past_postfix.d",
    "parser.time.past_postfix.w",
    "parser.time.past_postfix.m",
    "parser.time.past_postfix.y",
    "parser.time.relative_day",
    "parser.time.number",
    "parser.time.weekday",
    "parser.time.direction",
    "parser.time.calendar_period",
    "parser.time.month",
    "parser.time.future_offset_prefix",
    "parser.time.future_determiner",
    "parser.time.past_offset_suffix",
    "parser.time.absolute_year_prefix",
    "parser.time.absolute_year_suffix",
)

TIME_PARSER_CONCEPTS = (
    "parser.time.normalizer_past_determiner",
    "parser.time.future_offset_prefix",
    "parser.time.future_determiner",
    "parser.time.day_word",
    "parser.time.past_offset_suffix",
    "parser.time.range_connector",
)

RECURRENCE_CONCEPTS = (
    "parser.recurrence.interrogative",
    "parser.recurrence.quantifier",
    "parser.recurrence.unit",
    "parser.recurrence.at",
    "parser.recurrence.clock_word",
    "parser.recurrence.offset_prefix",
    "parser.recurrence.daily",
    "parser.recurrence.hourly",
    "parser.recurrence.task_noun",
    "parser.recurrence.article",
    "parser.recurrence.relative",
    "parser.recurrence.edge_connector",
)

COMPOUND_CONCEPTS = (
    "parser.compound.format_hint",
    "parser.compound.field_stop",
    "parser.compound.field_cut",
    "parser.compound.schema_marker",
    "parser.compound.shared_schema",
    "parser.compound.schema_restriction",
    "parser.compound.tabular_noun",
    "parser.compound.with_connector",
    "parser.compound.list_connector",
    "parser.compound.artifact_boundary",
    "parser.compound.row_noun",
    "parser.compound.total_quantifier",
    "parser.compound.article",
    "parser.compound.recipient_preposition",
)

# Words a request uses to say which record of a group stays or goes, and to
# name a copy without asking to copy (`request_grounding`).
GROUNDING_CONCEPTS = (
    "parser.grounding.newest",
    "parser.grounding.oldest",
    "parser.grounding.newest_plain",
    "parser.grounding.oldest_plain",
    "parser.grounding.place_word",
    "parser.grounding.negation",
    "parser.grounding.restriction_link",
    "parser.grounding.record_word",
    "parser.grounding.neutral_word",
    "parser.grounding.clause_break",
    "parser.grounding.article",
    "parser.grounding.each_word",
    "parser.grounding.quantity_word",
    "parser.grounding.group_word",
    "parser.grounding.group_link",
    "parser.grounding.place_link",
    "parser.grounding.place_adverb",
    "parser.grounding.date_link",
    "parser.grounding.date_word",
    "parser.grounding.find_verb",
    "parser.grounding.request_lead",
    "parser.grounding.message_verb",
    "parser.grounding.source_link",
    "parser.grounding.reply_word",
    "parser.grounding.delegate_address",
    "parser.grounding.delegate_folder",
    "parser.grounding.delegate_sender",
    "parser.grounding.file_name_source",
    "parser.grounding.document_source",
    "parser.grounding.mail_source",
    "parser.grounding.page_source",
    "parser.grounding.recipient_link",
    "parser.grounding.copy_link",
    "parser.grounding.hidden_copy_link",
    "parser.grounding.own_recipient",
    "parser.grounding.public_share",
    "parser.grounding.file_content",
    "parser.grounding.content_link",
    "parser.grounding.original_word",
    "parser.grounding.attachment_word",
    "parser.grounding.share_document",
    "parser.grounding.object_pronoun",
    "parser.grounding.action_object",
    "parser.grounding.maintenance",
    "parser.grounding.keep_verb",
    "parser.grounding.act_verb",
    "parser.grounding.move_verb",
    "parser.grounding.copy_word",
    "parser.grounding.copy_verb",
    "parser.grounding.definite_determiner",
    "parser.grounding.disjunction",
    "parser.grounding.number_convention",
    "parser.grounding.output_word",
    "parser.grounding.output_verb",
    "parser.grounding.output_name_link",
    "parser.grounding.folder_word",
)

# A request may ask for independent comparisons inside each partition.
# Grouping output by folder alone does not declare that narrower scope.
PARTITION_SCOPE_CONCEPTS = (
    "parser.partition_scope.separate",
)

FAMILY_CONCEPTS = {
    "partition_scope": PARTITION_SCOPE_CONCEPTS,
    "empty_folder_removal": ("parser.empty_folder_removal.clause",),
    "grounding": GROUNDING_CONCEPTS,
    "ordering": ORDERING_CONCEPTS,
    "time_resolver": TIME_RESOLVER_CONCEPTS,
    "time_parser": TIME_PARSER_CONCEPTS,
    "recurrence": RECURRENCE_CONCEPTS,
    "compound": COMPOUND_CONCEPTS,
}

_KINDS = {
    "parser.partition_scope.separate": "phrases",
    "parser.empty_folder_removal.clause": "regex",
    "parser.grounding.newest": "phrases",
    "parser.grounding.oldest": "phrases",
    "parser.grounding.newest_plain": "phrases",
    "parser.grounding.oldest_plain": "phrases",
    "parser.grounding.place_word": "phrases",
    "parser.grounding.negation": "phrases",
    "parser.grounding.restriction_link": "phrases",
    "parser.grounding.record_word": "phrases",
    "parser.grounding.neutral_word": "phrases",
    "parser.grounding.clause_break": "phrases",
    "parser.grounding.article": "phrases",
    "parser.grounding.each_word": "phrases",
    "parser.grounding.quantity_word": "phrases",
    "parser.grounding.group_word": "phrases",
    "parser.grounding.group_link": "phrases",
    "parser.grounding.place_link": "phrases",
    "parser.grounding.place_adverb": "phrases",
    "parser.grounding.date_link": "phrases",
    "parser.grounding.date_word": "phrases",
    "parser.grounding.find_verb": "phrases",
    "parser.grounding.request_lead": "phrases",
    "parser.grounding.message_verb": "phrases",
    "parser.grounding.source_link": "phrases",
    "parser.grounding.reply_word": "phrases",
    "parser.grounding.delegate_address": "phrases",
    "parser.grounding.delegate_folder": "phrases",
    "parser.grounding.delegate_sender": "phrases",
    "parser.grounding.file_name_source": "phrases",
    "parser.grounding.document_source": "phrases",
    "parser.grounding.mail_source": "phrases",
    "parser.grounding.page_source": "phrases",
    "parser.grounding.recipient_link": "phrases",
    "parser.grounding.copy_link": "phrases",
    "parser.grounding.hidden_copy_link": "phrases",
    "parser.grounding.own_recipient": "phrases",
    "parser.grounding.public_share": "phrases",
    "parser.grounding.file_content": "phrases",
    "parser.grounding.content_link": "phrases",
    "parser.grounding.original_word": "phrases",
    "parser.grounding.attachment_word": "phrases",
    "parser.grounding.share_document": "phrases",
    "parser.grounding.object_pronoun": "phrases",
    "parser.grounding.action_object": "mapping",
    "parser.grounding.maintenance": "phrases",
    "parser.grounding.keep_verb": "phrases",
    "parser.grounding.act_verb": "phrases",
    "parser.grounding.move_verb": "phrases",
    "parser.grounding.copy_word": "phrases",
    "parser.grounding.copy_verb": "phrases",
    "parser.grounding.definite_determiner": "phrases",
    "parser.grounding.disjunction": "phrases",
    "parser.grounding.number_convention": "mapping",
    "parser.grounding.output_word": "phrases",
    "parser.grounding.output_verb": "phrases",
    "parser.grounding.output_name_link": "phrases",
    "parser.grounding.folder_word": "phrases",
    "parser.ordering.mode_verb": "mapping",
    "parser.ordering.group_connector": "phrases",
    "parser.ordering.group_prefix": "phrases",
    "parser.ordering.count_word": "phrases",
    "parser.ordering.count_connector": "phrases",
    "parser.ordering.sort_connector": "phrases",
    "parser.ordering.sort_prefix": "phrases",
    "parser.ordering.article": "phrases",
    "parser.ordering.key_stop": "phrases",
    "parser.ordering.descending": "phrases",
    "parser.ordering.field_alias": "mapping",
    "parser.time.past_determiner": "phrases",
    "parser.time.normalizer_past_determiner": "phrases",
    "parser.time.unit": "mapping",
    "parser.time.singular_unit": "mapping",
    "parser.time.past_postfix.h": "phrases",
    "parser.time.past_postfix.d": "phrases",
    "parser.time.past_postfix.w": "phrases",
    "parser.time.past_postfix.m": "phrases",
    "parser.time.past_postfix.y": "phrases",
    "parser.time.relative_day": "mapping",
    "parser.time.number": "mapping",
    "parser.time.weekday": "mapping",
    "parser.time.direction": "mapping",
    "parser.time.calendar_period": "mapping",
    "parser.time.month": "mapping",
    "parser.time.absolute_year_prefix": "phrases",
    "parser.time.absolute_year_suffix": "phrases",
    "parser.time.range_connector": "mapping",
    "parser.time.future_offset_prefix": "phrases",
    "parser.time.future_determiner": "phrases",
    "parser.time.day_word": "phrases",
    "parser.time.past_offset_suffix": "phrases",
    "parser.recurrence.interrogative": "phrases",
    "parser.recurrence.quantifier": "phrases",
    "parser.recurrence.unit": "mapping",
    "parser.recurrence.at": "phrases",
    "parser.recurrence.clock_word": "phrases",
    "parser.recurrence.offset_prefix": "phrases",
    "parser.recurrence.daily": "phrases",
    "parser.recurrence.hourly": "phrases",
    "parser.recurrence.task_noun": "phrases",
    "parser.recurrence.article": "phrases",
    "parser.recurrence.relative": "phrases",
    "parser.recurrence.edge_connector": "phrases",
    "parser.compound.format_hint": "mapping",
    "parser.compound.field_stop": "phrases",
    "parser.compound.field_cut": "phrases",
    "parser.compound.schema_marker": "phrases",
    "parser.compound.shared_schema": "phrases",
    "parser.compound.schema_restriction": "phrases",
    "parser.compound.tabular_noun": "phrases",
    "parser.compound.with_connector": "phrases",
    "parser.compound.list_connector": "phrases",
    "parser.compound.artifact_boundary": "phrases",
    "parser.compound.row_noun": "phrases",
    "parser.compound.total_quantifier": "phrases",
    "parser.compound.article": "phrases",
    "parser.compound.recipient_preposition": "phrases",
}

_registered_target: tuple[str, int] | None = None


def register_temporal_messages() -> None:
    """Versioned UI sources for the common temporal selection form."""
    import i18n
    i18n.register_key_if_missing("MSG_TEMPORAL_TITLE",
                                "Chiarisci data o intervallo", "Clarify date or interval")
    i18n.register_key_if_missing("MSG_TEMPORAL_CHOOSE",
                                "Quale data o intervallo intendi per {field}?",
                                "Which date or interval do you mean for {field}?")
    for kind, text_it, text_en in (
        ("DATE", "la data", "the date"),
        ("DATE_TIME", "la data e l'ora", "the date and time"),
        ("WINDOW", "il periodo", "the period"),
        ("TIMEZONE", "il fuso orario", "the timezone"),
    ):
        i18n.register_key_if_missing("MSG_TEMPORAL_FIELD_" + kind, text_it, text_en)


def register_all() -> None:
    """Register the complete IT/EN parser corpus idempotently."""

    R = _dl.register

    R("parser.writing.question_mark", "phrases", review_policy="manual",
      it=["?"], en=["?"], translations={"el": [";"], "ar": ["؟"]})
    R("parser.writing.decimal_separator", "phrases", review_policy="manual",
      it=[",", "."], en=["."], translations={"el": [",", "."], "ar": ["٫", "."]})

    target = r'''(?:"[^"\n]+"|'[^'\n]+'|«[^»\n]+»|[^\n,;!?]+)'''
    container_it = (r"(?:(?:in|dentro)\s+(?:la\s+)?|nell[ae]\s+|all'interno\s+dell[ae]\s+)"
                    r"(?:(?:cartella|directory)\s+)?(?P<container>" + target + r")")
    container_en = (r"(?:in|inside|within|under|from)\s+(?:the\s+)?(?:folder\s+)?"
                    r"(?P<container>" + target + r")")
    explicit = r"(?P<explicit>" + target + r")"
    R("parser.empty_folder_removal.clause", "regex", it=[
        r"\b(?:cancell\w*|elimin\w*|rimuov\w*|togli\w*)\s+"
        r"(?:(?:tutte|solo|soltanto|le|delle|quelle)\s+)*(?:sottocartelle|cartelle|directory)\s+"
        r"(?:(?:che\s+)?(?:(?:sono|risultano)\s+)?rimaste\s+|che\s+sono\s+)?vuote\b"
        r"(?:\s+" + container_it + r")?",
        r"\b(?:cancell\w*|elimin\w*|rimuov\w*|togli\w*)\s+(?:(?:solo|la|una)\s+)*"
        r"(?:sottocartella|cartella|directory)\s+vuota\b(?:\s+(?:" + container_it + "|" + explicit + r"))?",
    ], en=[
        r"\b(?:delete|remove)\s+(?:(?:only|all|the)\s+)*"
        r"(?:(?:(?:remaining|still)\s+)?empty\s+(?:subfolders|folders|subdirectories|directories)|"
        r"(?:subfolders|folders|subdirectories|directories)\s+"
        r"(?:(?:that\s+)?(?:are|were)\s+)?(?:(?:left|remaining|still|now)\s+)?empty)\b"
        r"(?:\s+" + container_en + r")?",
        r"\b(?:delete|remove)\s+(?:(?:only|the|an)\s+)*empty\s+(?:subfolder|folder|subdirectory|directory)\b"
        r"(?:\s+(?:" + container_en + "|" + explicit + r"))?",
    ])

    R("parser.partition_scope.separate", "phrases", match_mode="word",
      review_policy="manual",
      it=[
          "solo dentro ciascuna cartella", "solo dentro ogni cartella",
          "solo all'interno di ciascuna cartella",
          "ogni cartella per conto suo", "ciascuna cartella per conto suo",
          "senza confrontare cartelle diverse",
      ],
      en=[
          "only within each folder", "only inside each folder",
          "each folder on its own", "each folder separately",
          "without comparing different folders",
      ])

    R("parser.ordering.mode_verb", "mapping", match_mode="word",
      it={
          "group": [
              "raggruppata", "raggruppate", "raggruppati", "raggruppato",
              "raggruppa", "raggruppare", "raggruppando", "raggruppale",
              "raggruppali", "suddivisa", "suddivise", "suddivisi",
              "suddiviso", "suddividi", "suddividile", "suddividili",
              "divise", "divisi",
          ],
          "sort": [
              "ordinata", "ordinate", "ordinati", "ordinato", "ordina",
              "ordinare", "ordinando", "ordinale", "ordinali",
              "riordinata", "riordinate", "riordinati", "riordinato",
              "riordina", "riordinare", "riordinando", "riordinale",
              "riordinali",
          ],
      },
      en={
          "group": ["group", "grouped"],
          "sort": ["sort", "sorted", "order", "ordered", "arrange",
                   "arranged"],
      })
    R("parser.ordering.group_connector", "phrases", match_mode="word",
      it=["per"], en=["by"])
    R("parser.ordering.group_prefix", "phrases", match_mode="word",
      it=["per ciascun", "per ciascuna", "per ogni"],
      en=["for each", "for every"])
    R("parser.ordering.count_word", "phrases", match_mode="word",
      it=["quante", "quanti", "conta", "contare", "conteggia", "conteggio", "numero"],
      en=["how many", "count", "number"])
    R("parser.ordering.count_connector", "phrases", match_mode="word",
      it=["per"], en=["per", "by"])
    R("parser.ordering.sort_connector", "phrases", match_mode="word",
      it=["per"], en=["by"])
    # The historical English/Italian additive grammar admitted this one
    # standalone prefix.  Duplicating it in both baseline rows preserves that
    # exact union without adding an unmeasured English paraphrase.
    R("parser.ordering.sort_prefix", "phrases", match_mode="word",
      it=["in ordine di"], en=["in ordine di"])
    R("parser.ordering.article", "phrases", match_mode="word",
      it=["il", "lo", "la", "i", "gli", "le", "l", "un", "uno",
          "una", "mio", "mia", "miei", "mie", "loro"],
      en=["the", "a", "an", "my", "their"])
    R("parser.ordering.key_stop", "phrases", match_mode="word",
      it=[
          "di", "del", "della", "dei", "delle", "da", "in", "con",
          "su", "per", "tra", "fra", "e", "ed", "o", "od", "poi",
          "che", "quindi", "favore", "cortesia", "piacere", "me",
          "esempio", "prima", "crescente", "decrescente", "ascendente",
          "discendente",
      ],
      en=["and", "or", "first", "ascending", "descending", "asc", "desc"])
    R("parser.ordering.descending", "phrases", match_mode="word",
      it=[
          "decrescente", "decrescenti", "discendente", "discendenti",
          "inversa", "inverso", "inverse", "inversi",
          "dal piu recente", "dal più recente", "dal piu grande",
          "dal più grande", "dal piu nuovo", "dal più nuovo",
          "piu recenti prima", "più recenti prima", "piu grandi prima",
          "più grandi prima", "piu nuovi prima", "più nuovi prima",
          "piu nuove prima", "più nuove prima",
      ],
      en=["descending", "desc", "newest first", "largest first",
          "biggest first", "reverse", "reversed"])
    R("parser.ordering.field_alias", "mapping", match_mode="word",
      it={
          "domain": ["dominio", "domini"],
          "account": ["casella", "caselle", "cassetta"],
          "sender": ["mittente", "mittenti", "da"],
          "recipient": ["destinatario", "destinatari"],
          "date": ["data", "giorno", "ora", "orario", "quando"],
          "size": ["dimensione", "dimensioni", "grandezza", "peso"],
          "subject": ["oggetto", "titolo"],
          "name": ["nome"],
          "type": ["tipo", "formato"],
          "extension": ["estensione"],
          "folder": ["cartella", "cartelle"],
          "status": ["stato"],
          "author": ["autore", "autori"],
          "category": ["categoria", "categorie", "classe", "etichetta",
                       "importanza"],
      },
      en={
          "domain": ["domain", "domains", "host", "hostname"],
          "account": ["mailbox", "mailboxes", "account", "accounts", "mail"],
          "sender": ["sender", "senders", "from"],
          "recipient": ["recipient", "recipients", "to"],
          "date": ["date", "day", "time", "when"],
          "size": ["size"],
          "subject": ["subject", "title"],
          "name": ["name", "filename"],
          "type": ["type", "format"],
          "extension": ["extension"],
          "folder": ["folder", "directory"],
          "status": ["state", "status"],
          "author": ["author", "authors"],
          "category": ["category", "class", "label", "importance"],
      })

    R("parser.time.past_determiner", "phrases", match_mode="word",
      it=[
          "ultima", "ultime", "ultimi", "ultimo", "scorsa", "scorse",
          "scorsi", "scorso", "passata", "passate", "passati", "passato",
      ],
      en=["last", "past"])
    R("parser.time.unit", "mapping", match_mode="word",
      it={
          "s": ["secondo", "secondi", "s"],
          "min": ["minuto", "minuti", "min"],
          "h": ["ora", "ore", "h"],
          "d": ["giorno", "giorni", "gg", "d"],
          "w": ["settimana", "settimane", "sett", "w"],
          "m": ["mese", "mesi", "m"],
          "y": ["anno", "anni", "y"],
      },
      en={
          "s": ["second", "seconds", "sec", "s"],
          "min": ["minute", "minutes", "mins", "min"],
          "h": ["hour", "hours", "hr", "hrs", "h"],
          "d": ["day", "days", "d"],
          "w": ["week", "weeks", "w"],
          "m": ["month", "months", "m"],
          "y": ["year", "years", "y"],
      })
    R("parser.time.singular_unit", "mapping", match_mode="word",
      it={"h": ["ora"], "d": ["giorno"], "m": ["mese"], "y": ["anno"]},
      en={"h": ["hour"], "d": ["day"], "m": ["month"], "y": ["year"]})
    # Separate resources let a translation legitimately reuse one postfix for
    # several units without becoming an ambiguous canonical mapping.
    for unit, forms in {
        "h": ["scorsa", "scorse", "passata", "passate"],
        "d": ["scorso", "scorsi", "passato", "passati"],
        "w": ["fa", "scorsa", "scorse", "passata", "passate"],
        "m": ["fa", "scorsi", "passati"],
        "y": ["fa", "scorsi", "passati"],
    }.items():
        R(f"parser.time.past_postfix.{unit}", "phrases", match_mode="word",
          it=forms, en=forms)
    R("parser.time.relative_day", "mapping", match_mode="word",
      it={"today": ["oggi"], "yesterday": ["ieri"],
          "tomorrow": ["domani"], "today+2d": ["dopodomani", "dopo domani"],
          "today-2d": ["avantieri", "l'altro ieri", "l’altro ieri"]},
      en={"today": ["today"], "yesterday": ["yesterday"],
          "tomorrow": ["tomorrow"], "today+2d": ["the day after tomorrow", "day after tomorrow"],
          "today-2d": ["the day before yesterday", "day before yesterday"]})
    # Cardinal surfaces are localization data, not branches in a parser.
    R("parser.time.number", "mapping", match_mode="word",
      it={"0": ["zero"], "1": ["uno", "una", "un", "un'", "un’"],
          "2": ["due"], "3": ["tre"], "4": ["quattro"], "5": ["cinque"],
          "6": ["sei"], "7": ["sette"], "8": ["otto"], "9": ["nove"],
          "10": ["dieci"], "11": ["undici"], "12": ["dodici"],
          "13": ["tredici"], "14": ["quattordici"], "15": ["quindici"],
          "16": ["sedici"], "17": ["diciassette"], "18": ["diciotto"],
          "19": ["diciannove"], "20": ["venti"]},
      en={"0": ["zero"], "1": ["one", "a", "an"], "2": ["two"],
          "3": ["three"], "4": ["four"], "5": ["five"], "6": ["six"],
          "7": ["seven"], "8": ["eight"], "9": ["nine"], "10": ["ten"],
          "11": ["eleven"], "12": ["twelve"], "13": ["thirteen"],
          "14": ["fourteen"], "15": ["fifteen"], "16": ["sixteen"],
          "17": ["seventeen"], "18": ["eighteen"], "19": ["nineteen"],
          "20": ["twenty"]})
    R("parser.time.weekday", "mapping", match_mode="word",
      it={"0": ["lunedì", "lunedi", "lunedi'"],
          "1": ["martedì", "martedi", "martedi'"],
          "2": ["mercoledì", "mercoledi", "mercoledi'"],
          "3": ["giovedì", "giovedi", "giovedi'"],
          "4": ["venerdì", "venerdi", "venerdi'"],
          "5": ["sabato"], "6": ["domenica"]},
      en={"0": ["monday"], "1": ["tuesday"], "2": ["wednesday"],
          "3": ["thursday"], "4": ["friday"], "5": ["saturday"],
          "6": ["sunday"]})
    R("parser.time.direction", "mapping", match_mode="word",
      it={"last": ["scorso", "scorsa", "passato", "passata"],
          "next": ["prossimo", "prossima"], "this": ["questo", "questa"]},
      en={"last": ["last", "previous"], "next": ["next"], "this": ["this"]})
    R("parser.time.calendar_period", "mapping", match_mode="word",
      it={"week": ["settimana"], "month": ["mese"], "year": ["anno"]},
      en={"week": ["week"], "month": ["month"], "year": ["year"]})
    R("parser.time.month", "mapping", match_mode="word",
      it={"1": ["gennaio", "gen"], "2": ["febbraio", "feb"],
          "3": ["marzo", "mar"], "4": ["aprile", "apr"],
          "5": ["maggio", "mag"], "6": ["giugno", "giu"],
          "7": ["luglio", "lug"], "8": ["agosto", "ago"],
          "9": ["settembre", "set"], "10": ["ottobre", "ott"],
          "11": ["novembre", "nov"], "12": ["dicembre", "dic"]},
      en={"1": ["january", "jan"], "2": ["february", "feb"],
          "3": ["march", "mar"], "4": ["april", "apr"],
          "5": ["may"], "6": ["june", "jun"], "7": ["july", "jul"],
          "8": ["august", "aug"], "9": ["september", "sep", "sept"],
          "10": ["october", "oct"], "11": ["november", "nov"],
          "12": ["december", "dec"]})
    R("parser.time.absolute_year_prefix", "phrases", match_mode="word",
      it=["dell'anno", "dell anno", "nell'anno", "nell anno", "anno",
          "del", "dal", "nel"],
      en=["of", "in", "from", "year"])
    R("parser.time.absolute_year_suffix", "phrases", match_mode="word",
      it=["year"], en=["year"])
    R("parser.time.range_connector", "mapping", match_mode="word",
      it={"from": ["dal"], "to": ["al"]},
      en={"from": ["from"], "to": ["to"]})
    R("parser.time.normalizer_past_determiner", "phrases", match_mode="word",
      it=["ultimi", "ultime"], en=["ultimi", "ultime"])
    R("parser.time.future_offset_prefix", "phrases", match_mode="word",
      it=["in", "fra", "tra"], en=["in"])
    R("parser.time.future_determiner", "phrases", match_mode="word",
      it=["prossimi", "prossime"], en=["next", "coming"])
    R("parser.time.day_word", "phrases", match_mode="word",
      it=["giorni"], en=["day", "days"])
    R("parser.time.past_offset_suffix", "phrases", match_mode="word",
      it=["fa"], en=["ago"])

    R("parser.recurrence.interrogative", "phrases", match_mode="word",
      it=["quanti", "quante", "quanto", "quanta", "qual", "quali", "quale", "chi",
          "che", "cosa", "come", "perche", "perché", "quando", "dove"],
      en=["how", "what", "which", "who", "why", "when", "where", "do",
          "does", "did", "is", "are", "can", "could"])
    R("parser.recurrence.quantifier", "phrases", match_mode="word",
      it=["ogni", "tutte le", "tutti i"], en=["every", "all"])
    R("parser.recurrence.unit", "mapping", match_mode="word",
      it={
          "half_hour": ["mezz'ora", "mezz ora", "mezzora"],
          "minute": ["minuto", "minuti"],
          "hour": ["ora", "ore"],
          "day": ["giorno", "giorni", "di", "dì", "mattina", "mattine", "sera", "sere"],
          "week": ["settimana", "settimane"],
      },
      en={
          "half_hour": ["half hour", "half an hour"],
          "minute": ["minute", "minutes", "min", "mins"],
          "hour": ["hour", "hours", "hr", "hrs"],
          "day": ["day", "days", "morning", "mornings", "evening", "evenings"],
          "week": ["week", "weeks"],
      })
    R("parser.recurrence.at", "phrases", match_mode="word",
      it=["all", "alle"], en=["at"])
    R("parser.recurrence.clock_word", "phrases", match_mode="word",
      it=["ore"], en=["hours"])
    R("parser.recurrence.offset_prefix", "phrases", match_mode="word",
      it=["fra", "tra", "in"], en=["in"])
    R("parser.recurrence.daily", "phrases", match_mode="word",
      it=["daily"], en=["daily"])
    R("parser.recurrence.hourly", "phrases", match_mode="word",
      it=["hourly"], en=["hourly"])
    R("parser.recurrence.task_noun", "phrases", match_mode="word",
      it=["task", "attivita", "attività", "lavoro", "promemoria", "cron",
          "routine"],
      en=["task", "job", "reminder", "cron", "routine"])
    R("parser.recurrence.article", "phrases", match_mode="word",
      it=["un", "uno", "una", "un'", "il", "lo", "la"],
      en=["a", "an", "the"])
    R("parser.recurrence.relative", "phrases", match_mode="word",
      it=["che", "per"], en=["that", "which", "to"])
    R("parser.recurrence.edge_connector", "phrases", match_mode="word",
      it=["e", "ed", "poi"], en=["and", "then"])

    R("parser.compound.format_hint", "mapping", match_mode="word",
      it={
          "files:spreadsheet": ["foglio di calcolo", "foglio elettronico",
                                "foglio", "fogli", "excel", "spreadsheet"],
          "files:xlsx": ["xlsx", "xls"],
          "files:csv": ["csv"],
          "files:pdf": ["pdf"],
          "files:doc": ["doc", "documento"],
          "files:json": ["json"],
          "files:xml": ["xml"],
          "files:html": ["html"],
          "files:md": ["markdown", "md"],
          "files:txt": ["txt", "testo"],
      },
      en={
          "files:spreadsheet": ["spreadsheet", "excel"],
          "files:xlsx": ["xlsx", "xls"],
          "files:csv": ["csv"],
          "files:pdf": ["pdf"],
          "files:doc": ["doc", "document"],
          "files:json": ["json"],
          "files:xml": ["xml"],
          "files:html": ["html"],
          "files:md": ["markdown", "md"],
          "files:txt": ["txt", "text"],
      })
    R("parser.compound.field_stop", "phrases", match_mode="word",
      it=["il", "lo", "la", "i", "gli", "le", "un", "uno", "una", "dei",
          "degli", "delle", "del", "dello", "della", "di", "da", "d", "l",
          "a", "ad", "ogni"],
      en=["the", "an", "of", "each", "every", "its", "their"])
    R("parser.compound.field_cut", "phrases", match_mode="word",
      it=["da", "dal", "dalla", "dallo", "dai", "dagli", "dalle", "nel",
          "nella", "nello", "nei", "negli", "su", "sul", "sulla", "sui",
          "sulle", "per", "con", "tra", "fra", "presso", "in"],
      en=["from", "in", "into", "about", "regarding", "for"])
    R("parser.compound.schema_marker", "phrases", match_mode="word",
      it=["colonne", "colonna", "campi", "intestazioni", "voci", "dati"],
      en=["columns", "column", "fields", "headers", "data"])
    R("parser.compound.shared_schema", "phrases", match_mode="word",
      it=["stesse colonne", "stessi campi", "stesse intestazioni"],
      en=["same columns", "same fields", "same headers"])
    R("parser.compound.schema_restriction", "phrases", match_mode="word",
      it=["solo", "soltanto", "solamente"], en=["only", "just"])
    R("parser.compound.tabular_noun", "phrases", match_mode="word",
      it=["foglio di calcolo", "foglio elettronico", "foglio", "tabella"],
      en=["spreadsheet", "sheet", "table"])
    R("parser.compound.with_connector", "phrases", match_mode="word",
      it=["con"], en=["with"])
    R("parser.compound.list_connector", "phrases", match_mode="word",
      it=["e", "ed"], en=["and"])
    R("parser.compound.artifact_boundary", "phrases", match_mode="word",
      it=["archivio", "rapporto", "cartella"],
      en=["archive", "zip", "report", "folder", "directory"])
    R("parser.compound.row_noun", "phrases", match_mode="word",
      it=["righe"], en=["rows", "records"])
    R("parser.compound.total_quantifier", "phrases", match_mode="word",
      it=["tutti i", "tutte le"], en=["all", "all the"])
    R("parser.compound.article", "phrases", match_mode="word",
      it=["il", "lo", "la", "i", "gli", "le", "un", "uno", "una"],
      en=["the", "a", "an"])
    R("parser.compound.recipient_preposition", "phrases", match_mode="word",
      it=["a", "ad"], en=["to"])

    # Which record of a group a request means by its age, and whether it is
    # the one that stays or the one acted upon (`request_grounding`).
    R("parser.grounding.newest", "phrases", match_mode="word",
      it=["piu recente", "più recente", "piu recenti", "più recenti",
          "piu nuovo", "più nuovo", "piu nuova", "più nuova",
          "piu nuovi", "più nuovi", "piu nuove", "più nuove",
          "piu giovane", "più giovane", "piu giovani", "più giovani"],
      en=["most recent", "more recent", "newest", "newer", "latest"])
    R("parser.grounding.oldest", "phrases", match_mode="word",
      it=["piu vecchio", "più vecchio", "piu vecchia", "più vecchia",
          "piu vecchi", "più vecchi", "piu vecchie", "più vecchie",
          "meno recente", "meno recenti", "piu antico", "più antico",
          "piu antica", "più antica", "piu antichi", "più antichi",
          "piu antiche", "più antiche"],
      en=["oldest", "older", "least recent", "less recent", "earliest"])
    # The same ages said without a degree («the old files», «tieni i nuovi»).
    # Left out between an article or a link and a place or a product of the
    # request («a new folder», «nel nuovo foglio»): there they describe that.
    R("parser.grounding.newest_plain", "phrases", match_mode="word",
      it=["recente", "recenti", "nuovo", "nuova", "nuovi", "nuove"],
      en=["recent", "new"])
    R("parser.grounding.oldest_plain", "phrases", match_mode="word",
      it=["vecchio", "vecchia", "vecchi", "vecchie"],
      en=["old"])
    R("parser.grounding.place_word", "phrases", match_mode="word",
      it=["cartella", "cartelle", "sottocartella", "sottocartelle",
          "directory", "foglio", "fogli", "tabella", "tabelle", "elenco",
          "elenchi", "archivio", "archivi", "cestino"],
      en=["folder", "folders", "subfolder", "subfolders", "directories", "bin",
          "sheet", "sheets", "spreadsheet", "spreadsheets", "table",
          "tables", "list", "lists", "archive", "archives", "report",
          "reports"])
    # Denial is a role in the closed clause grammar: it cannot be consumed
    # as a place description or cross a coordination into an asserted age.
    # An unrelated clause with its own subject does not negate that reading.
    # Apostrophe forms reach the reader as the word before the apostrophe.
    R("parser.grounding.negation", "phrases", match_mode="word",
      it=["non", "mai", "senza", "tranne", "eccetto", "salvo", "né",
          "nessuno", "nessuna", "niente", "nulla"],
      en=["not", "no", "never", "without", "except", "unless", "neither",
          "nor", "don", "doesn", "didn", "dont", "doesnt", "won", "cannot",
          "nothing", "none"])
    # A separate restrictive adjunct can qualify an unrelated operation.
    # These remain denials too; the clause grammar checks their scope and
    # never infers independence merely from a record/place being mentioned.
    R("parser.grounding.restriction_link", "phrases", match_mode="word",
      it=["senza"], en=["without"])
    # What a request calls the records themselves: the name of the thing a
    # verb acts on («the old files», «quelli nuovi», «delete them»). «The old
    # drive» is not one, and its age is not read.
    R("parser.grounding.record_word", "phrases", match_mode="word",
      it=["file", "versione", "versioni", "doppione", "doppioni", "foto",
          "fotografia", "fotografie", "immagine", "immagini", "documento",
          "documenti", "elemento", "elementi", "quello", "quella", "quelli",
          "quelle", "questo", "questa", "questi", "queste"],
      en=["file", "files", "version", "versions", "photo", "photos",
          "picture", "pictures", "image", "images", "document", "documents",
          "item", "items", "one", "ones", "those", "these", "them"])
    # The words of the forms this reader knows entirely. An age is read only
    # where every word around it, from the start of its clause to its end,
    # plays one of these parts: the verb, the thing it acts on, the group it
    # is chosen from, the date it is chosen by, the place it goes to.
    R("parser.grounding.article", "phrases", match_mode="word",
      it=["il", "lo", "la", "i", "gli", "le", "l", "un", "uno", "una"],
      en=["the", "a", "an"])
    R("parser.grounding.each_word", "phrases", match_mode="word",
      it=["ogni", "ciascun", "ciascuno", "ciascuna"], en=["each", "every"])
    R("parser.grounding.quantity_word", "phrases", match_mode="word",
      it=["tutti", "tutte", "tutto", "solo", "soltanto", "solamente"],
      en=["all", "only", "just"])
    R("parser.grounding.group_word", "phrases", match_mode="word",
      it=["coppia", "coppie", "gruppo", "gruppi"],
      en=["pair", "pairs", "group", "groups"])
    # «di ogni coppia», «dei duplicati», «for each file»: the group.
    R("parser.grounding.group_link", "phrases", match_mode="word",
      it=["di", "del", "dello", "della", "dell", "dei", "degli", "delle",
          "per", "tra", "fra", "in", "nel", "nello", "nella", "nell", "nei",
          "negli", "nelle"],
      en=["of", "for", "per", "in", "from", "among", "within"])
    # «in /tmp/x», «nella cartella X», «to a new folder»: the place. A link
    # that takes something away from a place («from the list») is not one.
    R("parser.grounding.place_link", "phrases", match_mode="word",
      it=["in", "nel", "nello", "nella", "nell", "nei", "negli", "nelle",
          "a", "ad", "al", "allo", "alla", "all", "ai", "agli", "alle",
          "su", "sul", "sullo", "sulla", "sull", "sui", "sugli", "sulle",
          "dentro"],
      en=["in", "into", "to", "inside", "onto", "on", "at", "within"])
    R("parser.grounding.place_adverb", "phrases", match_mode="word",
      it=["lì", "là", "qui", "qua"], en=["there", "here"])
    # «il file con la data più vecchia», «the one that has the newest date».
    R("parser.grounding.date_link", "phrases", match_mode="word",
      it=["con", "che ha", "che hanno"],
      en=["with", "that has", "that have", "which has", "which have"])
    R("parser.grounding.date_word", "phrases", match_mode="word",
      it=["data", "data di modifica", "data di creazione"],
      en=["date", "modification date", "creation date", "timestamp"])
    # The verb of a search: «find the duplicates in X keeping the newest».
    R("parser.grounding.find_verb", "phrases", match_mode="word",
      it=["trova", "trovare", "trovando", "trovami", "cerca", "cercare",
          "cercando", "cercami", "individua", "individuare"],
      en=["find", "finding", "search", "searching", "locate", "locating"])
    # How a request is put before its verb, leaving what the verb says as it
    # is («puoi cancellare …», «please delete …»). A denial or a verb that
    # holds back («non puoi», «evita di») is not one of these: it is not read.
    R("parser.grounding.request_lead", "phrases", match_mode="word",
      it=["puoi", "potresti", "vorrei", "voglio", "devi", "dovresti",
          "per favore", "per piacere", "per cortesia", "ora", "adesso",
          "infine"],
      en=["please", "can you", "could you", "would you", "i want to",
          "i would like to", "you should", "you must", "now", "finally",
          "next"])
    # A verb can already name what is sent. A reply can also be the
    # explicit object of a separate sending verb.
    R("parser.grounding.message_verb", "phrases", match_mode="word",
      it=["rispondi", "rispondere"], en=["email", "message", "reply"])
    R("parser.grounding.source_link", "phrases", match_mode="word",
      it=["da", "dal", "dallo", "dalla", "dall", "dai", "dagli", "dalle"], en=["from"])
    R("parser.grounding.reply_word", "phrases", match_mode="word",
      it=["risposta", "risposte"], en=["reply", "replies"])
    R("parser.grounding.delegate_address", "phrases", match_mode="word",
      it=["indirizzo scritto nel", "indirizzo scritto nella", "indirizzo indicato nel", "indirizzo indicato nella", "indirizzo nella", "indirizzo nel", "indirizzo della"],
      en=["address in", "address given in", "address written in", "address on", "address listed in"])
    R("parser.grounding.delegate_folder", "phrases", match_mode="word",
      it=["cartella indicata nel", "cartella indicata nella", "cartella scritta nel", "cartella della"],
      en=["folder named in", "folder indicated in", "folder in", "directory specified in"])
    R("parser.grounding.delegate_sender", "phrases", match_mode="word",
      it=["al mittente", "ai mittenti", "rispondi al mittente"],
      en=["to the sender", "to the senders", "reply to sender"])
    R("parser.grounding.file_name_source", "phrases", match_mode="word",
      it=["nome del file", "nome della cartella"],
      en=["file name", "filename", "folder name"])
    R("parser.grounding.document_source", "phrases", match_mode="word",
      it=["documento", "file", "fattura", "testo"],
      en=["document", "file", "invoice", "text"])
    R("parser.grounding.mail_source", "phrases", match_mode="word",
      it=["mail", "email", "messaggio di posta"],
      en=["mail", "email", "message"])
    R("parser.grounding.page_source", "phrases", match_mode="word",
      it=["pagina", "pagina web", "sito"],
      en=["page", "web page", "website"])
    R("parser.grounding.recipient_link", "phrases", match_mode="word",
      it=["a", "ad", "al", "alla", "all", "agli", "alle", "con", "per"],
      en=["to", "with", "for"])
    R("parser.grounding.copy_link", "phrases", match_mode="word",
      it=["in copia", "cc"],
      en=["copy to", "cc"])
    R("parser.grounding.hidden_copy_link", "phrases", match_mode="word",
      it=["in copia nascosta", "ccn"],
      en=["blind copy to", "bcc"])
    R("parser.grounding.own_recipient", "phrases", match_mode="word",
      it=["mandami", "inviami", "spediscimi", "scrivimi", "a me", "al mio indirizzo"],
      en=["send me", "email me", "mail me", "to me", "to my address"])
    R("parser.grounding.public_share", "phrases", match_mode="word",
      it=["a tutti", "con tutti", "pubblico", "pubblica", "chiunque"],
      en=["to everyone", "with everyone", "public", "anyone"])
    R("parser.grounding.file_content", "phrases", match_mode="word",
      it=["riassunto", "riassunti", "sintesi", "totale", "totali", "testo", "testi",
          "contenuto", "contenuti", "risultato", "risultati", "estratto", "estratti",
          "resoconto", "resoconti"],
      en=["summary", "summaries", "total", "totals", "text", "texts", "content",
          "contents", "result", "results", "extract", "extracts", "synopsis"])
    R("parser.grounding.content_link", "phrases", match_mode="word",
      it=["di", "del", "dello", "della", "dell", "dei", "degli", "delle"], en=["of"])
    R("parser.grounding.original_word", "phrases", match_mode="word",
      it=["originale", "originali"], en=["original", "originals"])
    R("parser.grounding.attachment_word", "phrases", match_mode="word",
      it=["allegato", "allegati", "allegata", "allegate"], en=["attachment", "attachments", "attached"])
    R("parser.grounding.share_document", "phrases", match_mode="word",
      it=["preventivo", "preventivi", "fattura", "fatture"],
      en=["quote", "quotes", "quotation", "quotations", "invoice", "invoices"])
    R("parser.grounding.object_pronoun", "phrases", match_mode="word",
      it=["questo", "questa", "questi", "queste", "quello", "quella", "quelli", "quelle"],
      en=["it", "them", "this", "that", "these", "those"])
    # Objects whose meaning for a guarded effect is more precise than the
    # routing category used to choose a tool for an ordinary request.
    R("parser.grounding.action_object", "mapping", match_mode="word",
      it={"files": ["foto", "fotografia", "fotografie", "immagine", "immagini"],
          "calendars": ["calendario", "calendari"],
          "credentials": ["credenziale", "credenziali"],
          "images_indices": ["indice delle foto", "indici delle foto", "indice delle immagini"]},
      en={"files": ["photo", "photos", "photograph", "photographs", "image", "images"],
          "calendars": ["calendar", "calendars"],
          "credentials": ["credential", "credentials"],
          "images_indices": ["photo index", "photo indexes", "image index", "image indexes"]})
    R("parser.grounding.maintenance", "phrases", match_mode="word",
      it=["fai pulizia", "fare pulizia", "fai ordine", "fare ordine"],
      en=["clean up", "tidy up"])
    # Other words that say nothing of which record of a group is meant.
    R("parser.grounding.neutral_word", "phrases", match_mode="word",
      it=["da", "dal", "dallo", "dalla", "dall", "dai", "dagli", "dalle",
          "con", "o", "od"],
      en=["with", "or"])
    R("parser.grounding.clause_break", "phrases", match_mode="word",
      it=["e", "ed", "poi", "quindi"], en=["and", "then"])
    R("parser.grounding.keep_verb", "phrases", match_mode="word",
      it=["tieni", "tenere", "tenendo", "tenga", "tengo", "tienimi",
          "tienili", "tienile", "conserva", "conservare", "conservando",
          "conservi", "mantieni", "mantenere", "mantenendo", "mantenga",
          "lascia", "lasciare", "lasciando", "lasci", "resta", "resti",
          "restare", "restano", "rimane", "rimanga", "rimanere",
          "rimangono"],
      en=["keep", "keeps", "keeping", "retain", "retaining", "preserve",
          "preserving", "leave", "leaving", "stay", "stays", "remain",
          "remains"])
    R("parser.grounding.act_verb", "phrases", match_mode="word",
      it=["cancella", "cancellare", "cancellando", "cancelli", "cancellali",
          "cancellale", "cancellalo", "cancellala", "elimina", "eliminare",
          "eliminando", "elimini", "eliminali", "eliminale", "eliminalo",
          "eliminala", "rimuovi", "rimuovere", "rimuovendo", "rimuovili",
          "rimuovile", "togli", "togliere", "togliendo", "toglili",
          "toglile", "cestina", "cestinare", "butta", "buttare", "sposta",
          "spostare", "spostando", "sposti", "spostali", "spostale",
          "spostalo", "spostala", "muovi", "muovere", "trasferisci",
          "trasferire", "archivia", "archiviare"],
      en=["delete", "deletes", "deleting", "remove", "removes", "removing",
          "erase", "erasing", "trash", "discard", "move", "moves", "moving",
          "relocate", "transfer", "archive"])
    R("parser.grounding.move_verb", "phrases", match_mode="word",
      it=["sposta", "spostare", "spostando", "sposti", "spostali",
          "spostale", "spostalo", "spostala", "muovi", "muovere",
          "trasferisci", "trasferire"],
      en=["move", "moves", "moving", "relocate", "transfer"])
    # Words that are both a thing and the verb that makes it.
    R("parser.grounding.copy_word", "phrases", match_mode="word",
      it=["copia", "copie", "duplicato", "duplicati"],
      en=["copy", "copies", "duplicate", "duplicates"])
    # Forms that are only the verb: with one of these a copy is asked for.
    R("parser.grounding.copy_verb", "phrases", match_mode="word",
      it=["copiare", "copiando", "copiali", "copiale", "copialo", "copiala",
          "copiami", "copiato", "copiata", "copiati", "copiate", "ricopia",
          "ricopiare", "duplica", "duplicare",
          "duplicando", "duplicali", "duplicale", "duplicalo", "duplicala"],
      en=["copying", "copied", "duplicating", "duplicated"])
    R("parser.grounding.definite_determiner", "phrases", match_mode="word",
      it=["il", "lo", "la", "i", "gli", "le", "l", "del", "dello", "della",
          "dei", "degli", "delle", "dell", "al", "allo", "alla", "ai",
          "agli", "alle", "all", "questa", "queste", "quella", "quelle",
          "ogni", "ciascuna", "sua", "sue", "loro"],
      en=["the", "this", "that", "these", "those", "each", "every", "its",
          "their"])
    R("parser.grounding.number_convention", "mapping", match_mode="word",
      it={"it": ["formato italiano", "numeri italiani", "virgola decimale", "alla italiana", "all'italiana"],
          "en": ["formato americano", "formato inglese", "numeri americani", "punto decimale", "all'americana"]},
      en={"it": ["Italian number format", "Italian format", "decimal comma"],
          "en": ["US number format", "American number format", "English number format", "decimal point"]})
    R("parser.grounding.disjunction", "phrases", match_mode="word",
      it=["o", "oppure"], en=["or", "either"])
    R("parser.grounding.output_word", "phrases", match_mode="word",
      it=["foglio", "fogli", "spreadsheet", "tabella", "tabelle"],
      en=["sheet", "sheets", "spreadsheet", "spreadsheets", "table", "tables"])
    R("parser.grounding.output_verb", "phrases", match_mode="word",
      it=["scrivi", "salva", "metti", "crea", "esporta"],
      en=["write", "save", "put", "create", "export"])
    R("parser.grounding.output_name_link", "phrases", match_mode="word",
      it=["esistente", "chiamato", "denominato"],
      en=["existing", "called", "named"])
    R("parser.grounding.folder_word", "phrases", match_mode="word",
      it=["cartella", "cartelle", "sottocartella", "directory", "percorso"],
      en=["folder", "folders", "subfolder", "directory", "path"])


def _all_seed_rows_ready() -> bool:
    for concept, kind in _KINDS.items():
        for lang in ("it", "en"):
            if not _dl.native_resource_status(concept, lang)["ok"]:
                return False
            resource = _dl.resource_for_language(
                concept, lang, fallback=False, ready_only=True,
            )
            if not resource or resource.get("kind") != kind:
                return False
    return True


def _ensure_registered() -> None:
    global _registered_target
    _registered_target = _dl.ensure_seed_registered(
        _registered_target, register_all, _all_seed_rows_ready)


def catalog_revision() -> tuple | None:
    """Take the first revision after any lazy registration of the parsers."""
    _ensure_registered()
    return _dl.catalog_revision()


def surface_to_canonical(mapping: dict) -> dict[str, str]:
    return {
        str(surface).casefold(): str(canonical)
        for canonical, forms in mapping.items()
        for surface in forms
    }


def load_family(name: str) -> dict[str, object] | None:
    """Return one complete active parser family, or ``None`` fail-safe.

    Readiness is checked against the exact active language.  Once complete,
    one atomic family snapshot adds the exact reviewed baselines without ever
    reopening the fallback-aware resolver.  This preserves the historical
    IT+EN union and adds the ready target locale in the same database epoch.
    """

    concepts = FAMILY_CONCEPTS.get(name)
    if not concepts:
        raise KeyError(f"unknown parser lexicon family: {name}")
    _ensure_registered()
    snapshot = _dl.native_ready_family_resources(
        {concept: _KINDS[concept] for concept in concepts},
        include_reviewed_baselines=True,
    )
    if snapshot is None:
        return None
    result: dict[str, object] = {}
    for concept in concepts:
        resources = snapshot[concept]
        if _KINDS[concept] == "mapping":
            merged: dict[str, list[str]] = {}
            for resource in resources:
                payload = resource.get("payload")
                if not isinstance(payload, dict):
                    return None
                for canonical, forms in payload.items():
                    if not isinstance(forms, list):
                        return None
                    bucket = merged.setdefault(canonical, [])
                    bucket.extend(form for form in forms if form not in bucket)
            result[concept] = merged
            continue
        merged_forms: list[str] = []
        for resource in resources:
            payload = resource.get("payload")
            if not isinstance(payload, list):
                return None
            merged_forms.extend(form for form in payload if form not in merged_forms)
        result[concept] = merged_forms
    return result


__all__ = [
    "COMPOUND_CONCEPTS",
    "FAMILY_CONCEPTS",
    "ORDERING_CONCEPTS",
    "PARTITION_SCOPE_CONCEPTS",
    "RECURRENCE_CONCEPTS",
    "TIME_PARSER_CONCEPTS",
    "TIME_RESOLVER_CONCEPTS",
    "load_family",
    "register_all",
]
