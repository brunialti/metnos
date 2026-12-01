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
import itertools
import re
from dataclasses import dataclass
from pathlib import Path

import config as _C


_SECTIONS = {
    "activity": ("Attività", "Activity"),
    "monitor": ("Monitor", "Monitor"),
    "lifecycle": ("Ciclo di vita", "Lifecycle"),
    "memory": ("Memoria", "Memory"),
    "system": ("Sistema", "System"),
}


def _surface_i18n_key(surface_key: str, field: str, index: int | None = None) -> str:
    key = f"UI_SURFACE_{surface_key.replace('-', '_').upper()}_{field.upper()}"
    return f"{key}_{index}" if index is not None else key


def _section_i18n_key(section: str) -> str:
    return f"UI_SECTION_{section.upper()}_LABEL"


def _localized(key: str, lang: str, it: str, en: str) -> str:
    import i18n
    return i18n.editorial_text(key, lang, {"it": it, "en": en})


@dataclass(frozen=True, slots=True)
class UiSurfaceSpec:
    key: str
    section: str
    route: str
    label_it: str
    label_en: str
    summary_it: str
    summary_en: str
    visible_it: tuple[str, ...] = ()
    visible_en: tuple[str, ...] = ()
    controls_it: tuple[str, ...] = ()
    controls_en: tuple[str, ...] = ()
    procedure_it: tuple[str, ...] = ()
    procedure_en: tuple[str, ...] = ()
    stop_it: tuple[str, ...] = ()
    stop_en: tuple[str, ...] = ()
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

    def label(self, lang: str) -> str:
        return _localized(
            _surface_i18n_key(self.key, "label"), lang,
            self.label_it, self.label_en,
        )

    def summary(self, lang: str) -> str:
        return _localized(
            _surface_i18n_key(self.key, "summary"), lang,
            self.summary_it, self.summary_en,
        )

    def _sequence(
        self, field: str, lang: str, values_it: tuple[str, ...],
        values_en: tuple[str, ...],
    ) -> tuple[str, ...]:
        return tuple(
            _localized(
                _surface_i18n_key(self.key, field, index), lang,
                value_it, value_en,
            )
            for index, (value_it, value_en) in enumerate(
                itertools.zip_longest(values_it, values_en, fillvalue="")
            )
            if value_it or value_en
        )

    def visible(self, lang: str) -> tuple[str, ...]:
        return self._sequence(
            "visible", lang, self.visible_it, self.visible_en,
        )

    def controls(self, lang: str) -> tuple[str, ...]:
        return self._sequence(
            "controls", lang, self.controls_it, self.controls_en,
        )

    def procedure(self, lang: str) -> tuple[str, ...]:
        return self._sequence(
            "procedure", lang, self.procedure_it, self.procedure_en,
        )

    def stop_conditions(self, lang: str) -> tuple[str, ...]:
        return self._sequence(
            "stop", lang, self.stop_it, self.stop_en,
        )

    def breadcrumb(self, lang: str) -> str:
        # Navigation paths are UI literals in the language of the current
        # user.  The Settings shell and this registry consume the same locale,
        # so Tutor and public navigation docs quote what the person sees.
        parts = ["Settings"]
        if self.section:
            labels = _SECTIONS[self.section]
            parts.append(_localized(
                _section_i18n_key(self.section), lang, labels[0], labels[1],
            ))
        if self.route != "/admin":
            parts.append(self.label(lang))
        return " > ".join(parts)


SURFACES: tuple[UiSurfaceSpec, ...] = (
    UiSurfaceSpec(
        "settings", "", "/admin", "Settings", "Settings",
        "Panoramica dello stato e accesso alle aree di amministrazione.",
        "Status overview and access to the administration areas.",
        (
            "versione e tempo di attività",
            "turni nelle ultime 24 ore, errori e latenza mediana",
            "proposte introspettive e Telos per stato",
            "catalogo attuale: executor totali, manuali, integrati, generati, importati e deprecati",
            "esecuzioni odierne, fallimenti e attività registrate dello scheduler",
            "firme Safety per classe",
            "utenti host, guest e ultimi appaiati",
        ),
        (
            "version and uptime",
            "turns in the last 24 hours, errors, and median latency",
            "introspective and Telos proposals by state",
            "current catalog: total, handcrafted, built-in, synthesized, imported, and deprecated executors",
            "today's scheduler runs, failures, and registered tasks",
            "Safety signatures by class",
            "host and guest users and the most recently paired users",
        ),
        ("collegamenti alle pagine di dettaglio di ogni riquadro",),
        ("links to each card's detail page",),
        template="dashboard.html",
    ),
    UiSurfaceSpec(
        "turns", "activity", "/admin/turns", "Turni", "Turns",
        "Richieste con canale, attore, passi ed esito.",
        "Requests with channel, actor, steps, and outcome.",
        ("identificativo turno", "inizio", "canale", "origine", "attore", "passi",
         "esito", "durata", "testo della richiesta"),
        ("turn identifier", "start time", "channel", "origin", "actor", "steps",
         "outcome", "duration", "request text"),
        structure_sha="78c1586f5944",
    ),
    UiSurfaceSpec(
        "runs", "activity", "/admin/runs", "Scheduler", "Scheduler",
        "Esecuzioni delle attività programmate, con esito e durata.",
        "Scheduled-task runs with outcome and duration.",
        ("identificativo dell'esecuzione", "attività", "inizio", "fine", "esito", "durata"),
        ("run identifier", "task", "start", "end", "outcome", "duration"),
        ("collegamento a Timer, dove si configura l'attività",),
        ("link to Timers, where tasks are configured",),
        structure_sha="eb12f98ec666",
        probe_refs=("scheduler_health",),
    ),
    UiSurfaceSpec(
        "timers", "activity", "/admin/timers", "Timer", "Timers",
        "Timer di sistema, stato e controlli disponibili.",
        "System timers, state, and available controls.",
        ("attività dell'utente e timer di sistema distinti", "nome e descrizione",
         "regola temporale", "stato", "prossima esecuzione",
         "ultima esecuzione ed esito", "conteggio delle esecuzioni e dei fallimenti"),
        ("separate user tasks and system timers", "name and description",
         "schedule", "state", "next execution", "last execution and outcome",
         "run and failure counts"),
        ("abilita", "disabilita", "esegui ora"),
        ("enable", "disable", "run now"),
        probe_refs=("scheduler_health",),
    ),
    UiSurfaceSpec(
        "changes", "lifecycle", "/admin/changes", "Modifiche", "Changes",
        "Risposte che aspettano la persona, proposte di modifica e loro ciclo.",
        "Answers waiting for the person, change proposals and their lifecycle.",
        ("risposte che aspettano te, in cima alla pagina",
         "strumento pronto: che cosa fa, permessi, annullabilità e prove",
         "preferenza sul modello esterno",
         "schede per stato del ciclo di vita", "filtri per famiglia e tipo",
         "soglia minima di punteggio e limite risultati", "punteggio", "tipo",
         "bersaglio", "origine", "riepilogo", "dettagli, effetti e metriche"),
        ("answers waiting for you, at the top of the page",
         "ready tool: what it does, permissions, whether it can be undone, cases",
         "external-model preference",
         "lifecycle-state tabs", "family and kind filters",
         "minimum score and result-limit filters", "score", "kind", "target",
         "origin", "summary", "details, effects, and metrics"),
        ("pulsante Attiva dello strumento pronto", "pulsante No dello strumento pronto",
         "usa il modello esterno", "chiudi la proposta",
         "accetta", "rifiuta", "prepara", "ripristina", "ritira", "riattiva", "riprova", "riapri", "riscrivi"),
        ("Activate button of the ready tool", "No button of the ready tool",
         "use the external model", "close the proposal",
         "accept", "reject", "stage", "roll back", "withdraw", "reactivate", "retry", "reopen", "rewrite"),
        (
            "Se in cima compare «Aspettano una tua risposta», comincia da lì: per uno strumento che Metnos si è costruito da solo è l'unica cosa che ti viene chiesta.",
            "Per uno strumento pronto leggi che cosa fa, quali permessi chiede, se quello che fa si può annullare e su quali prove è stato costruito; poi premi Attiva oppure No.",
            "Dopo Attiva la pagina mostra l'attivazione in corso e poi l'esito; se dice che manca il programma di firma, lo installa una volta l'amministratore del server.",
            "Con la preferenza sul modello esterno decidi una volta se Metnos può usarlo per finire uno strumento dopo tre tentativi: chiedimelo ogni volta, mai, sempre.",
            "Le domande arrivano anche su Telegram all'amministratore, con gli stessi pulsanti della pagina: quella sul modello esterno e quella sullo strumento pronto (Attiva oppure No). Rispondere da una parte chiude la domanda dall'altra, e la pagina aperta si aggiorna da sola. L'esito di un'attivazione, riuscita o rifiutata, viene scritto anche su Telegram.",
            "Per le altre proposte, nella riga interessata confronta bersaglio, origine, riepilogo e punteggio; il punteggio aiuta l'ordinamento ma non garantisce la sicurezza.",
            "Apri i dettagli e verifica razionale, corpo completo, ID, impronta, effetti e metriche.",
            "Premi Accetta solo se contenuto e bersaglio coincidono con ciò che intendi autorizzare: l'accettazione mette la proposta in coda e non la applica immediatamente.",
            "Usa Rifiuta per respingerla o Prepara per differirla; Ripristina e Riprova compaiono soltanto negli stati che li ammettono.",
            "Chiudi la proposta e No chiedono conferma prima di agire. Una proposta chiusa o rifiutata per errore torna fra le proposte con Riapri, nella scheda Scartate.",
            "Se uno strumento che Metnos ha costruito, e che è in uso, fa la cosa sbagliata, scrivi nella sua riga che cosa non va e premi Riscrivi: lo strumento resta in uso e, quando la versione nuova è pronta, ti viene chiesto di attivarla.",
            "Su uno strumento che Metnos ha costruito il pulsante rosso si chiama Ritira: lo strumento esce dall'uso ma non viene cancellato. Lo riprendi com'era con Riattiva, nella scheda Ritirate; per correggerlo usa invece Riscrivi.",
            "Uno strumento costruito da Metnos che nessuno usa per sessanta giorni viene messo da parte da solo e compare fra le Ritirate, con lo stesso Riattiva.",
            "Dopo l'accettazione verifica che la riga indichi Accettata e in coda per l'applicazione.",
        ),
        (
            "If “Waiting for your answer” appears at the top, start there: for a tool Metnos built by itself it is the only thing you are asked.",
            "For a ready tool read what it does, which permissions it asks for, whether what it does can be undone and which cases it was built on; then press Activate or No.",
            "After Activate the page shows the activation in progress and then the outcome; if it says the signing program is missing, the server administrator installs it once.",
            "With the external-model preference you decide once whether Metnos may use it to finish a tool after three attempts: ask me each time, never, always.",
            "The questions also reach the administrator on Telegram, with the same buttons as the page: the one about the external model and the one about the ready tool (Activate or No). Answering on one side closes the question on the other, and the open page updates by itself. The outcome of an activation, done or refused, is written on Telegram too.",
            "For the other proposals, in the relevant row compare target, origin, summary, and score; score helps ordering but is not a security guarantee.",
            "Open the details and verify rationale, full body, ID, fingerprint, effects, and metrics.",
            "Press Accept only when content and target match what you intend to authorize: acceptance queues the proposal and does not apply it immediately.",
            "Use Reject to decline it or Stage to defer it; Roll back and Retry appear only in states that allow them.",
            "Close the proposal and No ask for confirmation before acting. A proposal closed or rejected by mistake goes back among the proposals with Reopen, in the Rejected tab.",
            "If a tool Metnos built, and that is in use, does the wrong thing, write in its row what is wrong and press Rewrite: the tool stays in use and, when the new version is ready, you are asked to activate it.",
            "On a tool Metnos built the red button is called Withdraw: the tool goes out of use but is not deleted. You take it back as it was with Reactivate, in the Rolled back tab; to correct it use Rewrite instead.",
            "A tool built by Metnos that nobody uses for sixty days is set aside by itself and appears among the Rolled back ones, with the same Reactivate.",
            "After acceptance, verify that the row says Accepted and queued for application.",
        ),
        (
            "le etichette o lo stato non coincidono con la procedura",
            "bersaglio, corpo o impronta non corrispondono a ciò che intendi autorizzare",
        ),
        (
            "the labels or state do not match the procedure",
            "the target, body, or fingerprint does not match what you intend to authorize",
        ),
        structure_sha="9bf76e2869d2",
    ),
    UiSurfaceSpec(
        "executors", "lifecycle", "/admin/executors", "Executor", "Executors",
        "Executor installati, appartenenza, stato e motivi di esclusione.",
        "Installed executors, membership, state, and exclusion reasons.",
        ("nome", "versione", "ciclo di vita", "appartenenza", "origine",
         "trasporto", "conformità allo standard", "capacità", "reversibilità",
         "executor rifiutati con percorso e motivo",
         "executor ritirati di proposito, in un elenco a parte"),
        ("name", "version", "lifecycle", "membership", "origin", "transport",
         "standard compliance", "capability", "reversibility",
         "rejected executors with path and reason",
         "executors retired on purpose, in a separate list"),
        ("collegamento a statistiche e grafici",),
        ("link to statistics and charts",),
        structure_sha="2209f7e5688d",
        probe_refs=("admitted_executor_state",),
    ),
    UiSurfaceSpec(
        "monitor", "monitor", "/admin/monitor", "Panoramica", "Overview",
        "Andamento delle richieste utente complete e salute della raccolta.",
        "Complete user request trends and collection health.",
        ("richieste concluse e in corso", "token ingresso e uscita",
         "durata complessiva mediana e p95", "copertura e salute della raccolta",
         "velocità della richiesta completa", "grafici di velocità e durata"),
        ("completed and ongoing requests", "input and output tokens",
         "median and p95 total duration", "coverage and collection health",
         "complete request speed", "speed and duration charts"),
        ("periodo, canale, origine, esito, nome logico e modello fisico",
         "pausa degli aggiornamenti", "esportazione JSON"),
        ("period, channel, origin, outcome, logical name, and physical model",
         "pause updates", "JSON export"),
        template="monitor.html",
    ),
    UiSurfaceSpec(
        "monitor-requests", "monitor", "/admin/monitor/requests",
        "Richieste", "Requests",
        "Misure delle richieste complete e dei turni collegati, senza conservare il testo delle domande.",
        "Measurements for complete requests and linked turns, without retaining question text.",
        ("riferimento richiesta, canale e stato", "numero chiamate",
         "token ingresso e uscita", "tempo attivo e complessivo",
         "velocità end-to-end, prefill e generazione", "copertura",
         "dettaglio con turni e chiamate"),
        ("request reference, channel, and status", "call count",
         "input and output tokens", "active and total time",
         "end-to-end, prefill, and generation speed", "coverage",
         "detail with turns and calls"),
        ("filtri delle richieste", "pagina successiva", "esportazione"),
        ("request filters", "next page", "export"),
        template="monitor.html",
    ),
    UiSurfaceSpec(
        "monitor-models", "monitor", "/admin/monitor/models",
        "Prestazioni modelli", "Model performance",
        "Statistiche delle chiamate per nome logico, modello fisico e fornitore; separate dalla configurazione dei modelli.",
        "Call statistics by logical name, physical model, and provider; separate from model configuration.",
        ("associazione logica e fisica osservata alla chiamata",
         "identità attestata o soltanto configurata", "chiamate ed errori",
         "velocità media chiamata completa, prefill e generazione",
         "token e velocità pesate", "campioni validi ed esclusi"),
        ("logical and physical binding observed at call time",
         "attested or only configured identity", "calls and errors",
         "mean full call speed, prefill and generation",
         "tokens and weighted speeds", "valid and excluded samples"),
        ("filtri delle sole chiamate", "selezione delle serie grafiche",
         "pausa degli aggiornamenti", "esportazione"),
        ("filters for matching calls only", "chart series selection",
         "pause updates", "export"),
        template="monitor.html",
    ),
    UiSurfaceSpec(
        "executor-stats", "monitor", "/admin/executors/stats",
        "Executor", "Executors",
        "Statistiche operative degli executor.",
        "Operational executor statistics.",
        ("conteggi del catalogo attuale per origine e ciclo di vita",
         "distribuzione degli stati presenti nel catalogo",
         "scheda per strumento: chiamate, riuscite, rifiuti, guasti del suo codice, tempo tipico, ✓ e ✗, ultimo uso",
         "scheda per piano: per ogni sequenza di strumenti quante richieste ha servito, come è stata servita, il tempo tipico e quello speso fuori dagli strumenti",
         "eventi storici degli ultimi 30 giorni, con l’origine registrata all’epoca"),
        ("current catalog counts by origin and lifecycle",
         "distribution of states present in the catalog",
         "card per tool: calls, successes, refusals, faults of its own code, typical time, ✓ and ✗, last use",
         "card per plan: for each sequence of tools how many requests it served, how it was served, the typical time and the time spent outside the tools",
         "historical events over the last 30 days, with the origin recorded at the time"),
        ("periodo delle schede: ultimi 7, 30 o 90 giorni",
         "visualizzazione JSON dei dati", "ritorno al catalogo executor"),
        ("period of the cards: last 7, 30 or 90 days",
         "JSON view of the data", "return to the executor catalog"),
        template="executors_stats.html",
        structure_sha="b4e9eb227907",
    ),
    UiSurfaceSpec(
        "praxis", "memory", "/admin/praxis", "Praxis", "Praxis",
        "Stato degli strati del motore cognitivo e relativa configurazione.",
        "Cognitive-engine layer state and related configuration.",
        ("indicatori di autopath attive e retrocesse, osservazioni e anti-autopath",
         "scorciatoie L0 con origine, significato, usi e ultimo uso",
         "autopath L1 attive e retrocesse con esiti e punteggio",
         "osservazioni recenti e anti-autopath attivi",
         "distribuzione per stato e livello di recupero Pronoia"),
        ("active and demoted autopath, observation, and anti-autopath indicators",
         "L0 shortcuts with origin, meaning, uses, and last use",
         "active and demoted L1 autopaths with outcomes and score",
         "recent observations and active anti-autopaths",
         "state distribution and Pronoia recovery tier"),
        ("svuota L0, L1 o entrambe", "elimina una scorciatoia L0",
         "seleziona il livello Pronoia locale o cloud"),
        ("flush L0, L1, or both", "delete an L0 shortcut",
         "select the local or cloud Pronoia tier"),
        structure_sha="875c62bcd019",
    ),
    UiSurfaceSpec(
        "virt", "system", "/admin/virt", "Modelli", "Models",
        "Configurazione effettiva di LLM, embedding e VLM: LLM e VLM sono modificabili; l'embedding è solo consultabile. Salvataggio delle chiavi API OpenAI e Anthropic.",
        "Effective configuration for language, embedding, and vision models: LLM and VLM are editable; embedding is view-only. Storage of OpenAI and Anthropic API keys.",
        (
            "famiglie LLM, embedding e VLM",
            "fast micro procedural fidelity, middle, wise, creative e frontier e ruoli text, image e default",
            "fornitore, modello, endpoint o URL di base effettivi",
            "parametri effettivi di generazione LLM, fra cui think, temperature e reasoning_budget",
            "file di configurazione, provenienza dei valori e sostituzioni tramite variabili d'ambiente",
            "errori di lettura o validazione del TOML",
            "valori sensibili oscurati",
            "embedding consultabile ma non modificabile dalla pagina",
            "stato delle chiavi API OpenAI e Anthropic, senza mostrarne il contenuto",
        ),
        (
            "LLM, embedding, and VLM families",
            "fast micro procedural fidelity, middle, wise, creative, and frontier tiers and text, image, and default roles",
            "effective provider, model, endpoint, or base URL",
            "effective LLM generation parameters, including think, temperature, and reasoning_budget",
            "configuration file, value origin, and environment override",
            "TOML read or validation errors",
            "redacted sensitive values",
            "embedding shown for inspection but not editable from the page",
            "OpenAI and Anthropic API-key status, without revealing their contents",
        ),
        (
            "rileggi la configurazione dal file",
            "modifica una famiglia LLM o VLM e salva i valori visibili",
            "annulla le modifiche non salvate",
            "ripristina i valori iniziali di LLM o VLM della versione installata",
            "salva una nuova chiave API OpenAI o Anthropic",
        ),
        (
            "reload the configuration from its file",
            "edit one LLM or VLM family and save visible values",
            "cancel unsaved changes",
            "restore the installed version's initial LLM or VLM values",
            "save a new OpenAI or Anthropic API key",
        ),
        (
            "Nella chat web apri Settings > Sistema > Modelli.",
            "Scegli la famiglia e controlla sia il valore sia la sua provenienza: file, valore iniziale, alias o valore di riserva dopo un errore. L'embedding è soltanto consultabile.",
            "Per LLM e VLM premi Modifica, cambia soltanto i campi necessari e scegli Salva modifiche; Metnos valida l'intero file prima di sostituirlo e conserva una copia privata di recupero.",
            "I parametri mostrati sono quelli effettivi del tier. Un override richiesto da una singola operazione non modifica la policy: ogni operazione sceglie solo il proprio workload e la policy di generazione resta del tier.",
            "Le chiamate successive usano la nuova configurazione; Rileggi configurazione mostra nuovamente ciò che il runtime risolve dal file.",
            "Per LLM o VLM, per tornare alla configurazione fornita dalla versione installata scegli Ripristina e conferma: anche in questo caso la configurazione precedente viene conservata come copia di recupero.",
            "Per inserire una chiave API, nella sezione Chiavi API scegli il fornitore OpenAI o Anthropic, incolla la chiave nel campo Nuova chiave API e premi Salva chiave. Non inviarla nella chat. La chiave viene cifrata e il campo torna vuoto; i nuovi collegamenti al fornitore la useranno. Il salvataggio non verifica il collegamento al fornitore.",
        ),
        (
            "In the web chat, open Settings > System > Models.",
            "Choose the family and inspect both each value and its origin: file, default, alias, or fallback after an error. Embedding is view-only.",
            "For LLM and VLM, press Edit, change only the necessary fields, and choose Save changes; Metnos validates the complete file before replacing it and retains a private recovery copy.",
            "Shown parameters are the tier's effective values. A per-operation override does not change the policy: each operation selects only its workload, while generation policy remains owned by the tier.",
            "Subsequent calls use the new configuration; Reload configuration shows what the runtime resolves from the file again.",
            "For LLM or VLM, to return to the configuration supplied by the installed version, choose Restore defaults and confirm: the previous configuration is retained as a recovery copy in this case too.",
            "To enter an API key, choose OpenAI or Anthropic in the API keys section, paste the key into New API key, and press Save key. Do not send it in chat. The key is encrypted and the field becomes empty; new connections to the provider will use it. Saving does not check the connection to the provider.",
        ),
        (
            "i segreti salvati non vengono mostrati; solo le chiavi API OpenAI e Anthropic hanno un modulo dedicato per sostituirle",
            "se il file cambia dopo l'apertura della pagina, Metnos non sovrascrive il cambiamento: rileggi la configurazione e riprova",
            "se la validazione fallisce, nessuna modifica viene salvata",
            "il backend embedding non si cambia da questa pagina: richiede una migrazione dedicata e verificata e la ricostruzione degli indici",
            "se una chiave è imposta dalla configurazione o dall'ambiente del servizio, rimuovi prima quella impostazione per usare il modulo",
        ),
        (
            "saved secrets are never displayed; only OpenAI and Anthropic API keys have a dedicated replacement form",
            "if the file changes after the page is opened, Metnos does not overwrite that change: reload the configuration and try again",
            "if validation fails, no change is saved",
            "the embedding backend cannot be changed from this page: it requires a dedicated, verified migration and index reconstruction",
            "if a key is set in configuration or the service environment, remove that setting before using the form",
        ),
    ),
    UiSurfaceSpec(
        "services", "system", "/admin/services", "Servizi", "Services",
        "Servizi Metnos con stato, salute, installazione, PID e controlli.",
        "Metnos services with state, health, installation, PID, and controls.",
        ("servizi raggruppati per funzione", "stato systemd e sottostato",
         "salute applicativa", "installazione", "PID", "ambito",
         "server LLM locale per fast.micro, fast.procedural, fast.fidelity, middle, wise e creative",
         "traduttore i18n automatico con il ruolo wise",
         "indicatore LRE grigio quando disattivato, verde solo se abilitato e pronto, giallo in transizione o con stato incerto, rosso per errore del servizio o configurazione non valida; processo nei dettagli tecnici"),
        ("services grouped by function", "systemd state and sub-state",
         "application health", "installation", "PID", "scope",
         "local LLM server for fast.micro, fast.procedural, fast.fidelity, middle, wise, and creative",
         "automatic i18n translator with the wise role",
         "LRE indicator gray when disabled, green only when enabled and ready, amber during transition or uncertain state, red for service failure or invalid configuration; process state under technical details"),
        ("avvia", "arresta", "riavvia", "aggiornamento automatico ogni 15 secondi"),
        ("start", "stop", "restart", "automatic refresh every 15 seconds"),
        probe_refs=("service_health",),
    ),
    UiSurfaceSpec(
        "lre", "system", "/admin/lre", "LRE", "LRE",
        "Console dei lavori lunghi affidati a LRE, con avanzamento, limiti, eventi e artefatti.",
        "Console for long-running work submitted to LRE, including progress, limits, events, and artifacts.",
        visible_it=(
            "elenco dei lavori visibili al proprietario, con attività, cartella disponibile, stato e avanzamento; fase osservata nel dettaglio",
            "batch in esecuzione e limite di concorrenza del lavoro, distinti dai thread e dai processi",
            "fase x/y e tabella valore/significato: batch completati e previsti nella fase corrente, totale noto di tutte le fasi, percentuale della fase, avvio effettivo e fine stimata della fase; n.a. e motivo quando non disponibile",
            "dettaglio del lavoro e della revisione selezionata",
            "digest di piano e inventario",
            "budget ammessi per unità, tentativi, tempo, byte, token, artefatti e concorrenza",
            "fasi con executor, risorse, tempo massimo e conteggi",
            "timeline persistente, unità che richiedono attenzione e artefatti scaricabili",
        ),
        visible_en=(
            "owner-visible workload list with activity, available folder, state and progress; observed phase in detail",
            "running batches and workload concurrency limit, distinct from threads and processes",
            "phase x/y and value/meaning table: completed and total batches in the current phase, known total across phases, phase percentage, actual start and phase finish estimate; n.a. and a reason when unavailable",
            "selected workload and revision detail",
            "plan and inventory digests",
            "admitted budgets for units, attempts, time, bytes, tokens, artifacts, and concurrency",
            "stages with executor, resources, timeout, and counters",
            "persistent timeline, units requiring attention, and downloadable artifacts",
        ),
        controls_it=(
            "apri un lavoro", "carica altre righe o unità",
            "metti in pausa", "riprendi", "annulla",
            "ritenta dopo una decisione", "rimuovi dalla lista un lavoro terminato",
            "scarica un artefatto",
        ),
        controls_en=(
            "open a workload", "load more rows or units", "pause", "resume",
            "cancel", "retry after a decision", "remove a finished workload from the list",
            "download an artifact",
        ),
        procedure_it=(
            "Nella chat web apri Settings > Sistema > LRE. La console serve a osservare e governare i lavori; non abilita LRE e non crea un lavoro.",
            "Nell'elenco seleziona il lavoro tramite attività, cartella e stato.",
            "Nel dettaglio verifica fase x/y, tabella dei batch e stima della fase. Il totale noto di tutte le fasi può crescere e non misura il tempo. Senza totale definitivo percentuale e stima sono n.a. Consulta i dettagli tecnici per piano e limiti.",
            "Usa la timeline per seguire i cambiamenti. Carica unità in errore o in attesa di attenzione soltanto quando devi diagnosticare un arresto.",
            "Pausa, ripresa, annullamento e ritentativo compaiono soltanto negli stati che li ammettono. Un lavoro terminato può essere rimosso dalla lista senza cancellarne risultati e cronologia tecnica. La pagina può essere chiusa: il worker continua in modo indipendente.",
            "Quando il lavoro termina, verifica nome, dimensione, digest e stato di convalida dell'artefatto prima di scaricarlo.",
        ),
        procedure_en=(
            "In the web chat, open Settings > System > LRE. The console observes and controls workloads; it neither enables LRE nor creates a workload.",
            "Select a workload in the list by activity, folder and state.",
            "In the detail, check phase x/y, the batch table and phase estimate. The known total across phases may grow and does not measure time. Without a final total, percentage and estimate are n.a. Inspect technical details for the plan and limits.",
            "Use the timeline to follow changes. Load failed or attention-required units only when diagnosing halted progress.",
            "Pause, resume, cancel, and retry appear only in states that allow them. A finished workload can be removed from the list without deleting its results or technical history. You may close the page: the worker continues independently.",
            "When the workload finishes, verify the artifact name, size, digest, and validation state before downloading it.",
        ),
        stop_it=(
            "se l'elenco è vuoto, non esistono lavori LRE visibili a questo proprietario",
            "se la console risulta indisponibile, controlla worker e interruttore in Settings > Sistema > Servizi",
            "se compare Richiede attenzione, leggi categoria ed eventi prima di autorizzare un nuovo tentativo",
        ),
        stop_en=(
            "an empty list means that this owner has no visible LRE workloads",
            "if the console is unavailable, inspect the worker and instance switch under Settings > System > Services",
            "when Needs attention appears, read the category and events before authorising another attempt",
        ),
        template="durable_workloads.html",
    ),
    UiSurfaceSpec(
        "safety", "system", "/admin/safety", "Safety", "Safety",
        "Firme che governano autorizzazione e conferma degli executor.",
        "Signatures governing executor authorization and confirmation.",
        ("spiegazione di firma, tipo, severità e origine", "firma", "tipo",
         "severità", "origine", "usi", "data di creazione"),
        ("explanation of signature, kind, severity, and origin", "signature",
         "kind", "severity", "origin", "uses", "creation date"),
        ("filtra tutte, whitelist, graylist, blacklist o forbidden",),
        ("filter all, whitelist, graylist, blacklist, or forbidden",),
        structure_sha="26712fcedda1",
    ),
    UiSurfaceSpec(
        "users", "system", "/admin/users", "Utenti", "Users",
        "Utenti, ruoli e canali associati.",
        "Users, roles, and associated channels.",
        ("elenco con nome, nome visualizzato, email, ruolo, autonomia, canali e data",
         "dettaglio con anagrafica e note", "canali associati e stato",
         "preferenze generali e di navigazione web", "dispositivi posseduti"),
        ("list with name, display name, email, role, autonomy, channels, and date",
         "detail page with profile data and notes", "paired channels and status",
         "general and web-browsing preferences", "owned devices"),
        ("crea un guest", "modifica e salva l'utente", "emetti token o scollega un canale",
         "salva le preferenze", "elimina l'utente"),
        ("create a guest", "edit and save the user", "issue a channel token or disconnect it",
         "save preferences", "delete the user"),
        procedure_it=(
            "Nella chat web apri Settings > Sistema > Utenti.",
            "Nel riquadro in cima compila nome (solo lettere minuscole, cifre e "
            "trattino basso, obbligatorio), nome visualizzato, email, ruolo "
            "(guest per un ospite, host per un secondo proprietario) e "
            "autonomia (read_only guarda soltanto, restricted chiede conferma "
            "per le operazioni che modificano, full procede da solo).",
            "Premi crea: l'utente compare nell'elenco ma non ha ancora "
            "alcun canale collegato, quindi non puo' ancora entrare.",
            "Apri il suo nome nell'elenco ed emetti dal dettaglio un token di "
            "collegamento per il canale che usera'. Vale un'ora ed e' monouso.",
            "Per la chat web consegna all'utente l'indirizzo completo "
            "generato; per Telegram consegna il token, che l'utente invia al "
            "bot come /start seguito dal token.",
            "Trasferisci indirizzo o token solo per una via fidata: chi li ha "
            "entra con l'identita' di quell'utente. Se scadono prima dell'uso, torna sul "
            "dettaglio e generane altri.",
        ),
        procedure_en=(
            "In the web chat open Settings > System > Users.",
            "In the box at the top fill in name (lowercase letters, digits and "
            "underscore only, required), display name, email, role (guest for "
            "a guest, host for a second owner) and autonomy (read_only only "
            "looks, restricted asks for confirmation on operations that change "
            "something, full goes ahead alone).",
            "Press create: the user appears in the list but has no channel "
            "connected yet, so they cannot get in.",
            "Open their name in the list and issue, from the detail page, a "
            "connection token for the channel they will use. It is valid for "
            "one hour and single-use.",
            "For the web chat hand the user the complete address that was "
            "generated; for Telegram hand them the token, which the user "
            "sends to the bot as /start followed by the token.",
            "Pass the address or the token only through a trusted way: whoever "
            "holds them gets in with that user's identity. If they expire before use, go "
            "back to the detail page and generate new ones.",
        ),
        structure_sha="453642d23605",
    ),
    UiSurfaceSpec(
        "credentials", "system", "/admin/credentials", "Credenziali", "Credentials",
        "Credenziali salvate, senza mai mostrare password o altri segreti.",
        "Stored credentials, never showing passwords or other secrets.",
        ("elenco con nome, tipo, dati non segreti come l'utente, indirizzi di "
         "accesso, indirizzi approvati e data di aggiornamento",),
        ("list with name, kind, non-secret data such as the user, sign-in "
         "addresses, approved addresses, and update date",),
        ("togli un indirizzo approvato", "cancella una credenziale"),
        ("remove an approved address", "delete a credential"),
        procedure_it=(
            "Nella chat web apri Settings > Sistema > Credenziali.",
            "Ogni riga è una credenziale salvata: password, codici e altri "
            "valori segreti non compaiono mai, si vedono solo i dati non "
            "segreti come il nome utente.",
            "Indirizzi di accesso dice dove la credenziale può essere usata: "
            "lo stesso sito del nome, oppure gli indirizzi indicati quando è "
            "stata salvata.",
            "Indirizzi approvati elenca le pagine di accesso di un altro sito "
            "che hai approvato una volta: Metnos non chiede più il consenso "
            "per quelle. Togli un indirizzo per farti chiedere di nuovo il "
            "consenso al prossimo accesso.",
            "Cancella elimina la credenziale dopo una conferma; non si può "
            "annullare. Per aggiungerne o aggiornarne una scrivi in chat, per "
            "esempio: salva le credenziali di enel.",
        ),
        procedure_en=(
            "In the web chat open Settings > System > Credentials.",
            "Each row is a stored credential: passwords, codes and other "
            "secret values never appear, only non-secret data such as the "
            "user name.",
            "Sign-in addresses tells where the credential may be used: the "
            "same site as its name, or the addresses given when it was saved.",
            "Approved addresses lists sign-in pages of another site that you "
            "approved once: Metnos no longer asks for consent there. Remove "
            "an address to be asked for consent again at the next sign-in.",
            "Delete removes the credential after a confirmation; it cannot be "
            "undone. To add or update one, write in the chat, for example: "
            "save the credentials for enel.",
        ),
        stop_it=(
            "se l'elenco è vuoto, nessuna credenziale è salvata in questa istanza",
            "se una riga dice Non leggibile, il record non si può decifrare: "
            "cancellalo e salva di nuovo le credenziali",
        ),
        stop_en=(
            "an empty list means that no credential is stored on this instance",
            "if a row says Unreadable, the record cannot be decrypted: delete "
            "it and save the credentials again",
        ),
        template="credentials.html",
        structure_sha="8cc0bf5b682b",
    ),
    UiSurfaceSpec(
        "permissions", "system", "/admin/permissions", "Permessi del server", "Server permissions",
        "Accessi aggiuntivi ai percorsi del server, per utente e indipendenti dai dispositivi; le directory personali restano disponibili senza nuove concessioni.",
        "Additional per-user server path access, independent of devices; personal directories remain available without new grants.",
        ("utente", "percorso", "lettura e scrittura", "scadenza", "stato"),
        ("user", "path", "read and write", "expiry", "status"),
        ("concedi accesso a file o cartelle", "includi sottocartelle", "consenti sovrascrittura", "revoca"),
        ("grant access to files or folders", "include subfolders", "allow overwrite", "revoke"),
        knowledge_audience="user",
        template="filesystem_permissions.html",
        structure_sha="1d2072bd6e9d",
    ),
    UiSurfaceSpec(
        "devices", "system", "/admin/devices", "Dispositivi", "Devices",
        "Dispositivi remoti associati che eseguono executor.",
        "Paired remote devices that run executors.",
        ("nome", "identificativo", "proprietario", "sistema operativo",
         "versione client", "impronta", "ultimo heartbeat", "stato"),
        ("name", "identifier", "owner", "operating system", "client version",
         "fingerprint", "last heartbeat", "state"),
        ("installa il client su questo PC",
         "genera un link di accoppiamento monouso per un altro PC",
         "genera un token temporaneo monouso valido 10 minuti",
         "revoca un dispositivo"),
        ("install the client on this PC",
         "generate a one-time pairing link for another PC",
         "generate a temporary one-time token valid for 10 minutes",
         "revoke a device"),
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


def localization_inventory(source_lang: str) -> tuple[tuple[str, str], ...]:
    """Enumerate all Settings/Tutor prose using stable semantic keys."""

    source = _C.normalize_language_tag(source_lang)
    rows: list[tuple[str, str]] = []
    for section, (it, en) in sorted(_SECTIONS.items()):
        rows.append((
            _section_i18n_key(section),
            {"it": it, "en": en}.get(source) or en,
        ))
    for surface in SURFACES:
        for field in ("label", "summary"):
            baselines = {
                "it": getattr(surface, f"{field}_it"),
                "en": getattr(surface, f"{field}_en"),
            }
            rows.append((
                _surface_i18n_key(surface.key, field),
                baselines.get(source) or baselines[_C.BOOTSTRAP_LANGUAGE],
            ))
        for field in ("visible", "controls", "procedure", "stop"):
            values_it = getattr(surface, f"{field}_it")
            values_en = getattr(surface, f"{field}_en")
            for index, (it, en) in enumerate(
                itertools.zip_longest(values_it, values_en, fillvalue="")
            ):
                source_text = {"it": it, "en": en}.get(source) or en or it
                if not source_text:
                    continue
                rows.append((
                    _surface_i18n_key(surface.key, field, index),
                    source_text,
                ))
    return tuple(rows)


def by_key(key: str) -> UiSurfaceSpec:
    return next(surface for surface in SURFACES if surface.key == key)


def settings_navigation(lang: str = _C.BOOTSTRAP_LANGUAGE) -> tuple[dict, ...]:
    """Navigation view consumed directly by the Settings base template."""

    groups = [{
        "key": "root", "label": "",
        "items": tuple(surface for surface in SURFACES if not surface.section),
    }]
    for key, labels in _SECTIONS.items():
        groups.append({
            "key": key,
            "label": _localized(
                _section_i18n_key(key), lang, labels[0], labels[1],
            ),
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
        if not surface.summary_it or not surface.summary_en:
            findings.append(f"missing_summary:{surface.key}")
        if not surface.visible_it or not surface.visible_en:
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
