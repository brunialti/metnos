/* TELOS approval flow: animated explainer used by the documentation.
 * No dependencies. Mounts on every <div class="tf" data-telos-flow data-lang="it|en">.
 * Attributes: data-scenario, data-rule (approval mode: informa | chiedi | dura | fai), data-telegram="1", data-autoplay="0" (wait for Play), data-foot (own footnote).
 * All built-in data is invented; a host page may add scenarios through window.TELOS_FLOW_EXTRA. */
(function () {
  "use strict";

  var L = {
    it: {
      example: "Esempio", answer: "Fai finta di rispondere", sim: "Comandi della simulazione", simHint: "servono solo a questa dimostrazione",
      ruleTitle: "Modalità di approvazione di questo radar", ruleHint: "È la stessa scelta che fai in Metnos, nella pagina «Modalità di approvazione». Qui serve a vedere come cambia il flusso.",
      kind: "Spiegazione animata · solo nella guida", kindHint: "In Metnos non c'è una schermata così: serve a capire che cosa succede dietro le quinte.",
      q1: "Quanto vuoi che ti chieda?", q2: "Dove te lo faccio sapere?", less: "Metnos fa meno da solo", more: "fa più da solo",
      tile: { informa: ["Solo informa", "Ti dico che cosa ho trovato. Non faccio nulla.", ""], chiedi: ["Chiedi ogni volta", "Preparo l'azione e aspetto il tuo «Fallo».", "di partenza"],
              dura: ["Sì che dura", "Un tuo sì vale 7 giorni: poi faccio io e ti avviso.", "deroga"], fai: ["Fai e dimmelo", "Faccio subito e ti avviso. Puoi annullare.", "deroga"] },
      chHint: { panel: "sempre: lo apri tu", chat: "ti scrivo io per primo", tg: "ti arriva sul telefono" },
      where: { panel: "nel pannello", chat: "nel pannello e in chat", tg: "nel pannello e su Telegram", all: "nel pannello, in chat e su Telegram" },
      inPratica: { informa: "<b>In pratica:</b> quando trovo qualcosa te lo faccio sapere {where}. Non faccio nessuna azione.",
                   chiedi: "<b>In pratica:</b> quando trovo qualcosa preparo l'azione, te lo faccio sapere {where} e aspetto il tuo «Fallo».",
                   dura: "<b>In pratica:</b> ti chiedo come sempre {where}; se rispondi «per 7 giorni», per una settimana faccio io e ti mando la notizia, con «Annulla».",
                   fai: "<b>In pratica:</b> quando trovo qualcosa faccio subito l'azione e ti mando la notizia {where}, con «Annulla»." },
      play: "Riproduci", pause: "Pausa", step: "Un passo", again: "Da capo", slow: "lenta", normal: "normale", fast: "veloce",
      rules: { informa: "Solo informa", chiedi: "Chiedi ogni volta", dura: "Sì che dura (deroga)", fai: "Fai e dimmelo (deroga)" },
      ch: { panel: "Pannello Fini", chat: "Chat", tg: "Telegram" }, chShort: { panel: "Pannello", chat: "Chat", tg: "Telegram" }, chSt: { pull: "ti aspetta", pushed: "spinta", news: "notizia", answered: "risposto qui", closed: "chiusa", expired: "scaduta" },
      ans: { fallo: "Fallo", dura: "Fallo, e per 7 giorni fai tu", nonora: "Non ora", no: "No", silenzio: "(non rispondo)", visto: "Visto", nonserve: "Non mi serve" },
      btn: { dura: "per 7 giorni", undo: "Annulla" },
      look: "Radar", proposes: "se trova qualcosa propone", src: "Che cosa guarda", gate: "La porta", gateSub: "passa solo chi legge soltanto",
      kinds: { sguardo: ["Radar", "richiesto da te"], proposta: ["Proposta", "iniziativa di Metnos"] }, round: ["Giro", "sola lettura"], gate2: ["Soglia", "passa solo ciò che legge"],
      parkHint: "in attesa del tuo sì", effect: "Effetto", c1p: "Nasce non attiva", c1ps: "ciò che Metnos prepara resta spento", c2p: "Sì alla proposta", c2ps: "sempre chiesto: nessuna deroga",
      ruleTitleP: "Modalità di approvazione delle proposte", onlyAsk: "Le proposte di Metnos chiedono sempre: per loro non ci sono deroghe.",
      then: "Che cosa succede poi, a ogni giro", thenHint: "Da sinistra a destra: dall'orario del giro alla tua risposta.",
      zoneA: ["Dietro le quinte · Metnos lavora da solo, tu non vedi niente"], zoneB: ["Da te · ciò che ti arriva"],
      yes: "sì", yes7: "sì · 7 giorni", replyHead: "Fatto", newsHead: "Fatto, in deroga",
      park: "azione preparata", park2: ["azione", "preparata"], card: "La proposta", act: "L'azione", noAct: "Nessuna azione.", seen: "già visto",
      will: "Se dici sì: ", undo: "Si può annullare subito dopo.",
      always: "sempre, lo apri tu", off: "spento", pushed: "spinta, coi pulsanti", pull: "ti aspetta qui", news: "notizia, con «Annulla»",
      closed: "chiusa: hai risposto altrove", answered: "risposta data qui", expired: "scaduta",
      c1: "Sì al radar", c1s: "una volta, quando lo attivi", c2: "Sì all'azione",
      c2s: { informa: "non c'è azione", chiedi: "ogni volta, sulla scheda", dura: "un tocco vale 7 giorni", fai: "dato scegliendo la deroga" },
      st: { given: "dato", wait: "in attesa", none: "non serve", denied: "non dato", off: "spenta", on: "attivata", dropped: "scartata" },
      util: "Utilità del radar", utilP: "Utilità delle proposte", thr: "soglia del fine", log: "Registro dei fini",
      foot: "Dati inventati. Con qualsiasi modalità: il giro legge soltanto; l'azione è una sola, annullabile, mai un invio o una condivisione; agisce sugli elementi mostrati; tutto resta nel registro.",
      cap: {
        intro: ["Un radar è acceso.", "È una cosa che hai chiesto tu a Metnos di tenere d'occhio. Il primo sì lo hai dato attivandolo, dopo averne visto la prova: non fa partire nessuna azione."],
        giro: ["Il giro: all'orario scelto Metnos guarda, da solo.", "Esegue il piano che hai approvato, uno strumento alla volta. Tu non vedi niente: sta solo leggendo."],
        stop: ["La soglia ferma «{tool}».", "Cambierebbe qualcosa, quindi non viene eseguito: resta da parte come azione preparata, già legata a ciò che è stato trovato."],
        prop: ["Nasce la scheda.", "{n} di nuovo per il fine «{fine}». Ciò che il radar ha già visto nei giri precedenti non torna."],
        extra: ["Nel riassunto di oggi ci sono anche altre schede.", "Ognuna viene da un radar diverso, e ha la sua modalità di approvazione."],
        pushAsk: ["La scheda arriva dove hai scelto.", "Sempre nel pannello; in più spinta su: {where}. Gli stessi pulsanti dappertutto."],
        pullAsk: ["La scheda ti aspetta nel pannello.", "Nessuna spinta: la trovi quando lo apri."],
        fallo: ["Il secondo sì: «Fallo».", "Vale per questa azione e per questi elementi, e basta. Vale la prima risposta: le altre copie si chiudono."],
        dura: ["«Fallo, e per 7 giorni fai tu».", "È una deroga: per una settimana le azioni di questo radar partono da sole, e ti arriva la notizia."],
        nonora: ["«Non ora».", "Nessuna azione. La scheda torna nel riassunto di domani, al più tre volte."],
        no: ["«No».", "Nessuna azione. Questi elementi non ti verranno più proposti."],
        silenzio: ["Nessuna risposta.", "Il silenzio non è mai un sì: la scheda scade e si chiude da sola."],
        visto: ["«Visto».", "Questo radar informa soltanto: nessuna azione. Vale come una risposta buona."],
        nonserve: ["«Non mi serve».", "Nessuna azione. Vale come un no: il radar proporrà meno."],
        auto: ["Con la deroga l'azione parte da sola.", "Il sì all'azione lo hai dato prima, scegliendo la modalità. Lo ritiri quando vuoi."],
        done: ["Metnos esegue l'azione preparata.", "Sugli elementi mostrati, senza rileggere e senza ripianificare. «Annulla», subito dopo, la disfa."],
        news: ["Ti arriva la notizia.", "Sui canali che hai scelto, con «Annulla». Due annulla di fila sospendono la deroga: Metnos torna a chiedere."],
        learn: ["Tutto resta scritto, e Metnos impara.", "L'utilità sale coi tuoi sì e scende coi no: decide quanto in alto staranno domani le schede di questa origine."],
        end: ["Fine del giro.", "Cambia modalità, canali o risposta per vedere come cambia il flusso."]
      },
      capP: { intro: ["Metnos ha una proposta per te.", "Quando propone, chiede sempre. Se ha già preparato ciò che propone, lo ha creato spento: resta così finché non decidi."],
              giro: ["Il giro: di notte Metnos guarda i propri registri, da solo.", "Cerca ciò che ripeti. Anche qui sta solo leggendo."],
              stop: ["Ciò che propone resta spento.", "«{tool}» cambierebbe qualcosa, quindi non parte: resta preparato, in attesa della tua decisione."],
              prop: ["Nasce la proposta.", "Metnos si è accorto di qualcosa che può servire al fine «{fine}». Ciò che propone è pronto, ma spento."],
              fallo: ["Il tuo sì: «Fallo».", "Per una proposta il sì è uno solo, ed è sempre chiesto: accettarla la attiva."],
              no: ["«No».", "La proposta viene scartata: ciò che Metnos aveva preparato non si attiva, e non te la ripropone."],
              done: ["Hai accettato: la proposta si attiva.", "Solo adesso ciò che Metnos aveva preparato entra in funzione. «Annulla», subito dopo, lo spegne di nuovo."] },
      lg: { on: "radar attivo, modalità «{rule}»", onP: "proposta di Metnos: chiede sempre", giro: "giro: {n} di nuovo", prep: "azione preparata, non eseguita", prop: "scheda nel pannello", propPush: "scheda nel pannello, spinta su {where}",
            fallo: "«Fallo» da {ch}: {done}", dura: "deroga per 7 giorni, data da te", nonora: "«Non ora»: torna domani", no: "«No»: elementi chiusi per sempre",
            silenzio: "nessuna risposta: scaduta", visto: "«Visto»", nonserve: "«Non mi serve»: elementi chiusi", auto: "fatta in deroga: {done}", news: "notizia su {where}", newsPanel: "notizia nel pannello" },
      one: "1 elemento", many: "{n} elementi"
    },
    en: {
      example: "Example", answer: "Pretend to answer", sim: "Simulation controls", simHint: "they only serve this demonstration",
      ruleTitle: "Approval mode of this radar", ruleHint: "It is the same choice you make in Metnos, on the “Approval mode” page. Here it shows how the flow changes.",
      kind: "Animated explanation · guide only", kindHint: "Metnos has no screen like this: it helps to understand what happens behind the scenes.",
      q1: "How much should I ask you?", q2: "Where do I let you know?", less: "Metnos does less on its own", more: "does more on its own",
      tile: { informa: ["Inform only", "I tell you what I found. I do nothing.", ""], chiedi: ["Ask every time", "I prepare the action and wait for your “Do it”.", "default"],
              dura: ["Lasting yes", "One yes lasts 7 days: then I act and tell you.", "waiver"], fai: ["Do and tell me", "I act at once and tell you. You can undo.", "waiver"] },
      chHint: { panel: "always: you open it", chat: "I write to you first", tg: "it reaches your phone" },
      where: { panel: "in the panel", chat: "in the panel and in chat", tg: "in the panel and on Telegram", all: "in the panel, in chat and on Telegram" },
      inPratica: { informa: "<b>In practice:</b> when I find something I let you know {where}. I take no action.",
                   chiedi: "<b>In practice:</b> when I find something I prepare the action, let you know {where} and wait for your “Do it”.",
                   dura: "<b>In practice:</b> I ask you as usual {where}; if you answer “for 7 days”, for a week I act myself and send you a notice, with “Undo”.",
                   fai: "<b>In practice:</b> when I find something I run the action at once and send you a notice {where}, with “Undo”." },
      play: "Play", pause: "Pause", step: "One step", again: "Restart", slow: "slow", normal: "normal", fast: "fast",
      rules: { informa: "Inform only", chiedi: "Ask every time", dura: "Lasting yes (waiver)", fai: "Do and tell me (waiver)" },
      ch: { panel: "Ends panel", chat: "Chat", tg: "Telegram" }, chShort: { panel: "Panel", chat: "Chat", tg: "Telegram" }, chSt: { pull: "waiting", pushed: "pushed", news: "notice", answered: "answered here", closed: "closed", expired: "expired" },
      ans: { fallo: "Do it", dura: "Do it, and for 7 days go ahead", nonora: "Not now", no: "No", silenzio: "(no answer)", visto: "Seen", nonserve: "Not useful" },
      btn: { dura: "for 7 days", undo: "Undo" },
      look: "Radar", proposes: "if it finds something it proposes", src: "What it looks at", gate: "The door", gateSub: "only read-only tools pass",
      kinds: { sguardo: ["Radar", "requested by you"], proposta: ["Proposal", "initiative of Metnos"] }, round: ["Sweep", "read only"], gate2: ["Threshold", "only what reads gets through"],
      parkHint: "waiting for your yes", effect: "Effect", c1p: "Born inactive", c1ps: "what Metnos prepares stays off", c2p: "Yes to the proposal", c2ps: "always asked: no waiver",
      ruleTitleP: "Approval mode of proposals", onlyAsk: "Proposals from Metnos always ask: there are no waivers for them.",
      then: "What happens next, at every sweep", thenHint: "From left to right: from the time of the sweep to your answer.",
      zoneA: ["Behind the scenes · Metnos works on its own, you see nothing"], zoneB: ["At your end · what reaches you"],
      yes: "yes", yes7: "yes · 7 days", replyHead: "Done", newsHead: "Done, under waiver",
      park: "prepared action", park2: ["prepared", "action"], card: "The proposal", act: "The action", noAct: "No action.", seen: "already seen",
      will: "If you say yes: ", undo: "It can be undone right after.",
      always: "always, you open it", off: "off", pushed: "pushed, with buttons", pull: "waiting for you here", news: "notice, with “Undo”",
      closed: "closed: you answered elsewhere", answered: "answered here", expired: "expired",
      c1: "Yes to the radar", c1s: "once, when you switch it on", c2: "Yes to the action",
      c2s: { informa: "there is no action", chiedi: "every time, on the card", dura: "one tap lasts 7 days", fai: "given by choosing the waiver" },
      st: { given: "given", wait: "waiting", none: "not needed", denied: "not given", off: "off", on: "activated", dropped: "dropped" },
      util: "Usefulness of the radar", utilP: "Usefulness of proposals", thr: "threshold of the end", log: "Ends ledger",
      foot: "Invented data. In any mode: the sweep only reads; there is one action, undoable, never a send or a share; it acts on the items shown; everything stays in the ledger.",
      cap: {
        intro: ["A radar is on.", "It is something you asked Metnos to keep an eye on. You gave the first yes by switching it on, after seeing its trial run: it starts no action."],
        giro: ["The sweep: on the schedule Metnos looks, on its own.", "It runs the plan you approved, one tool at a time. You see nothing: it is only reading."],
        stop: ["The threshold stops “{tool}”.", "It would change something, so it is not run: it is set aside as a prepared action, already bound to what was found."],
        prop: ["A card is born.", "{n} new for the end “{fine}”. What the radar has already seen in earlier sweeps does not come back."],
        extra: ["Today's summary holds other cards too.", "Each one comes from a different radar, and has its own approval mode."],
        pushAsk: ["The card arrives where you chose.", "Always in the panel; also pushed to: {where}. The same buttons everywhere."],
        pullAsk: ["The card waits for you in the panel.", "No push: you find it when you open it."],
        fallo: ["The second yes: “Do it”.", "It covers this action and these items, nothing else. The first answer counts: the other copies close."],
        dura: ["“Do it, and for 7 days go ahead”.", "This is a waiver: for a week the actions of this radar start on their own, and you get a notice."],
        nonora: ["“Not now”.", "No action. The card returns in tomorrow's summary, three times at most."],
        no: ["“No”.", "No action. These items will not be proposed again."],
        silenzio: ["No answer.", "Silence is never a yes: the card expires and closes by itself."],
        visto: ["“Seen”.", "This radar only informs: no action. It counts as a good answer."],
        nonserve: ["“Not useful”.", "No action. It counts as a no: the radar will propose less."],
        auto: ["With the waiver the action starts by itself.", "You gave the yes to the action earlier, by choosing the mode. You can withdraw it at any time."],
        done: ["Metnos runs the prepared action.", "On the items shown, without reading again and without planning again. “Undo”, right after, reverts it."],
        news: ["You get the notice.", "On the channels you chose, with “Undo”. Two undos in a row suspend the waiver: Metnos goes back to asking."],
        learn: ["Everything is written down, and Metnos learns.", "Usefulness goes up with your yeses and down with a no: it decides how high the cards from this origin will sit tomorrow."],
        end: ["End of the sweep.", "Change the mode, the channels or the answer to see how the flow changes."]
      },
      capP: { intro: ["Metnos has a proposal for you.", "When it proposes, it always asks. If it has already prepared what it proposes, it created it switched off: it stays so until you decide."],
              giro: ["The sweep: at night Metnos looks at its own logs, on its own.", "It looks for what you repeat. Here too it is only reading."],
              stop: ["What it proposes stays off.", "“{tool}” would change something, so it does not start: it stays prepared, waiting for your decision."],
              prop: ["A proposal is born.", "Metnos has noticed something that may serve the end “{fine}”. What it proposes is ready, but off."],
              fallo: ["Your yes: “Do it”.", "For a proposal there is one yes, and it is always asked: accepting it activates it."],
              no: ["“No”.", "The proposal is dropped: what Metnos had prepared is not activated, and it is not proposed again."],
              done: ["You accepted: the proposal is activated.", "Only now does what Metnos had prepared come into effect. “Undo”, right after, switches it off again."] },
      lg: { on: "radar on, mode “{rule}”", onP: "proposal from Metnos: it always asks", giro: "sweep: {n} new", prep: "action prepared, not run", prop: "card in the panel", propPush: "card in the panel, pushed to {where}",
            fallo: "“Do it” from {ch}: {done}", dura: "waiver for 7 days, given by you", nonora: "“Not now”: back tomorrow", no: "“No”: items closed for good",
            silenzio: "no answer: expired", visto: "“Seen”", nonserve: "“Not useful”: items closed", auto: "done under waiver: {done}", news: "notice on {where}", newsPanel: "notice in the panel" },
      one: "1 item", many: "{n} items"
    }
  };

  var SCEN = {
    scadenze: { chip: "", soglia: 0.25, seen: 1, time: ["18:30", "18:31", "18:41"], tools: ["read_messages", "extract_entries"], held: "create_events",
      it: { name: "Radar · Scadenze nelle mail", fine: "Puntualità", target: "Il tuo calendario", when: "ogni giorno 18:30", look: "leggi le mail arrivate oggi ed estrai le scadenze con data e titolo", act: "mettile in calendario",
            title: "Scadenze nelle mail di oggi", src: "23 mail di oggi", items: ["5 dicembre — Rinnovo polizza auto", "12 dicembre — Visita di controllo"],
            will: "le metto nel calendario.", done: "2 eventi creati nel calendario" },
      en: { name: "Radar · Deadlines in mail", fine: "Punctuality", target: "Your calendar", when: "every day 18:30", look: "read today's mail and extract the deadlines with date and title", act: "put them in the calendar",
            title: "Deadlines in today's mail", src: "23 messages from today", items: ["5 December — Car insurance renewal", "12 December — Check-up visit"],
            will: "I put them in the calendar.", done: "2 events created in the calendar" } },
    vecchi: { chip: "o", soglia: 0.40, seen: 2, time: ["18:40", "18:41", "19:02"], tools: ["find_files", "filter_entries"], held: "move_files",
      it: { name: "Radar · File vecchi", fine: "Ordine", target: "Archivio/Scaricati", when: "ogni giorno 18:40", look: "trova in Scaricati i file più vecchi di 90 giorni", act: "spostali in Archivio/Scaricati",
            title: "File vecchi in «Scaricati»", src: "412 file in Scaricati", items: ["manuale_stampante.pdf — 214 giorni", "foto_scanner_0012.tif — 180 giorni", "verbale_bozza.docx — 131 giorni"],
            will: "li sposto in «Archivio/Scaricati».", done: "3 file spostati in «Archivio/Scaricati»" },
      en: { name: "Radar · Old files", fine: "Order", target: "Archive/Downloads", when: "every day 18:40", look: "find the files older than 90 days in Downloads", act: "move them to Archive/Downloads",
            title: "Old files in Downloads", src: "412 files in Downloads", items: ["printer_manual.pdf — 214 days", "scanner_photo_0012.tif — 180 days", "minutes_draft.docx — 131 days"],
            will: "I move them to Archive/Downloads.", done: "3 files moved to Archive/Downloads" } },
    ripetuta: { chip: "t", soglia: 0.30, seen: 0, kind: "proposta", time: ["02:30", "02:31", "08:05"], tools: [], held: "create_tasks",
      it: { name: "Proposta · Richiesta che ripeti", fine: "Tempo", target: "I compiti a orario", when: "ogni notte", look: "Metnos guarda come lo usi: le richieste che ripeti", act: "te le mando io a orario",
            title: "Una richiesta che ripeti", src: "le tue richieste di 7 giorni", srcTool: "registro delle richieste",
            items: ["«quante mail ho ricevuto per account» — 4 volte in 7 giorni"], will: "te lo mando ogni mattina alle 9.", done: "1 compito creato: ogni mattina alle 9" },
      en: { name: "Proposal · A request you repeat", fine: "Time", target: "Scheduled tasks", when: "every night", look: "Metnos looks at how you use it: the requests you repeat", act: "I send them to you on a schedule",
            title: "A request you repeat", src: "your requests over 7 days", srcTool: "request log",
            items: ["“how much mail did I get per account” — 4 times in 7 days"], will: "I send it to you every morning at 9.", done: "1 task created: every morning at 9" } }
  };

  var SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">';
  var ICON = {
    informa: SVG + '<path d="M2 12s3.6-6.5 10-6.5S22 12 22 12s-3.6 6.5-10 6.5S2 12 2 12z"/><circle cx="12" cy="12" r="3"/></svg>',
    chiedi: SVG + '<path d="M4 4.5h16v12H10l-5 4v-4H4z"/><path d="M9.9 8.9a2.2 2.2 0 1 1 3.2 2c-.7.4-1.1.8-1.1 1.5"/><path d="M12 14.3v.1"/></svg>',
    dura: SVG + '<rect x="3.5" y="5" width="17" height="15" rx="2"/><path d="M3.5 9.5h17M8 3v4M16 3v4M8.5 14.6l2.4 2.4 4.6-5"/></svg>',
    fai: SVG + '<path d="M13 2.5L5 13.5h6L10 21.5l9-12h-6.5z"/></svg>'
  };

  function fill(s, o) { return String(s).replace(/\{(\w+)\}/g, function (_, k) { return o[k] == null ? "" : o[k]; }); }
  function h(tag, cls, html) { var e = document.createElement(tag); if (cls) e.className = cls; if (html != null) e.innerHTML = html; return e; }
  function esc(t) { return String(t).replace(/&/g, "&amp;").replace(/</g, "&lt;"); }

  function mount(root, opts) {
    opts = opts || {};
    var lang = (opts.lang || root.getAttribute("data-lang") || "it").slice(0, 2); if (!L[lang]) lang = "en";
    var t = L[lang], scen = {}, k;
    var extra = opts.extra || window.TELOS_FLOW_EXTRA || {};
    if (root.getAttribute("data-extra-first") === "1") for (k in extra) scen[k] = extra[k];
    for (k in SCEN) scen[k] = SCEN[k];
    for (k in extra) scen[k] = extra[k];
    var first = opts.scenario || root.getAttribute("data-scenario") || Object.keys(scen)[0];
    var S = { scen: scen[first] ? first : "scadenze", rule: opts.rule || root.getAttribute("data-rule") || "chiedi", chat: true, tg: root.getAttribute("data-telegram") === "1", answer: "fallo", speed: 1 };
    var run = 0, paused = false, stepMode = false, ended = false, anims = [], toks = [], util = 0.6, cur = 1, total = 7, hotEl = null, zoom = 1;
    var reduce = !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
    var canAnim = !!(document.body && document.body.animate);

    root.innerHTML = "";
    var card = h("div", "tf-rulecard"), then = h("div", "tf-then", "<b>" + t.then + "</b><span>" + t.thenHint + "</span>"), wrap = h("div", "tf-wrap"), sizer = h("div", "tf-sizer"), stage = h("div", "tf-stage"), cap = h("div", "tf-cap"), bar = h("div", "tf-sim"), foot = h("div", "tf-foot", esc(root.getAttribute("data-foot") || t.foot));
    cap.setAttribute("aria-live", "polite");
    root.appendChild(h("div", "tf-ribbon", '<span class="tf-kind guide">' + t.kind + "</span><span>" + t.kindHint + "</span>")); root.appendChild(card); root.appendChild(then); sizer.appendChild(stage); wrap.appendChild(sizer); root.appendChild(wrap); root.appendChild(cap); root.appendChild(bar); root.appendChild(foot);

    function sc() { var d = scen[S.scen]; return d[lang] || d.it; }
    function base() { return scen[S.scen]; }
    function answers() { return S.rule === "informa" ? ["visto", "nonserve", "silenzio"] : (S.rule === "dura" ? ["dura", "fallo", "nonora", "no", "silenzio"] : ["fallo", "nonora", "no", "silenzio"]); }
    function buttons() { return S.rule === "informa" ? ["visto", "nonserve"] : (S.rule === "dura" ? ["fallo", "dura", "no"] : ["fallo", "nonora", "no"]); }
    function auto() { return S.rule === "fai"; }
    function pushedList() { var a = []; if (S.chat) a.push(t.ch.chat); if (S.tg) a.push(t.ch.tg); return a; }
    function answeringChannel() { return S.tg ? "tg" : (S.chat ? "chat" : "panel"); }
    function count(n) { return n === 1 ? t.one : fill(t.many, { n: n }); }

    function controls() {
      var prop = base().kind === "proposta"; if (prop) S.rule = "chiedi";
      var a = answers(); if (a.indexOf(S.answer) < 0) S.answer = a[0];
      var x = "", key;
      /* 1) the approval mode: the same choices the person makes in Metnos */
      x = '<div class="tf-rulehead"><b>' + (prop ? t.ruleTitleP : t.ruleTitle) + "</b><span>" + (prop ? t.onlyAsk : t.ruleHint) + '</span></div><div class="tf-cols"><div class="tf-q"><div class="tf-qt"><i>1</i>' + t.q1 + "</div>"
        + '<div class="tf-scale"><span>' + t.less + "</span><s></s><span>" + t.more + '</span></div><div class="tf-tiles">';
      ["informa", "chiedi", "dura", "fai"].forEach(function (key) { var w = t.tile[key];
        x += '<button type="button" class="tf-tile" data-r="' + key + '" aria-pressed="' + (S.rule === key) + '"' + (prop && key !== "chiedi" ? " disabled" : "") + '><span class="tf-th">' + ICON[key] + "<b>" + w[0] + "</b></span><span>" + w[1] + "</span>"
          + (w[2] ? '<em class="' + (key === "chiedi" ? "d" : "") + '">' + w[2] + "</em>" : "") + "</button>"; });
      x += '</div></div><div class="tf-q tf-q2"><div class="tf-qt"><i>2</i>' + t.q2 + "</div>";
      ["panel", "chat", "tg"].forEach(function (key) { var on = key === "panel" || S[key];
        x += '<button type="button" class="tf-sw"' + (key === "panel" ? " disabled" : ' data-c="' + key + '"') + ' aria-pressed="' + on + '"><u></u><span><b>' + t.ch[key] + "</b>" + t.chHint[key] + "</span></button>"; });
      x += '</div></div><div class="tf-inpratica">' + fill(t.inPratica[S.rule], { where: t.where[S.chat ? (S.tg ? "all" : "chat") : (S.tg ? "tg" : "panel")] }) + "</div>";
      card.innerHTML = x;
      /* 2) the controls of the demonstration: not part of Metnos */
      x = "<strong>" + t.sim + " <small>" + t.simHint + '</small></strong><div class="tf-play"><button type="button" class="tf-main" data-p="play">' + (paused || ended ? t.play : t.pause)
        + '</button><button type="button" data-p="step">' + t.step + '</button><button type="button" data-p="again">' + t.again + "</button>"
        + '<div class="tf-seg"><button type="button" data-v="0.6" aria-pressed="' + (S.speed === 0.6) + '">' + t.slow + '</button><button type="button" data-v="1" aria-pressed="' + (S.speed === 1) + '">' + t.normal
        + '</button><button type="button" data-v="1.8" aria-pressed="' + (S.speed === 1.8) + '">' + t.fast + '</button></div></div><i class="tf-br"></i><div class="tf-grp"><span>' + t.example + '</span><div class="tf-seg">';
      for (key in scen) x += '<button type="button" data-s="' + key + '" aria-pressed="' + (S.scen === key) + '">' + esc((scen[key][lang] || scen[key].it).name) + "</button>";
      x += "</div></div>";
      if (!auto()) { x += '<div class="tf-grp"><span>' + t.answer + '</span><div class="tf-seg">';
        a.forEach(function (v) { x += '<button type="button" data-a="' + v + '" aria-pressed="' + (S.answer === v) + '">' + t.ans[v] + "</button>"; }); x += "</div></div>"; }
      bar.innerHTML = x;
    }

    var E = {}, SH = 530, TX = [134, 414, 765, 1006];
    var LI = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">';
    var GL = {
      eye: LI + '<path d="M2 12s3.6-6.5 10-6.5S22 12 22 12s-3.6 6.5-10 6.5S2 12 2 12z"/><circle cx="12" cy="12" r="3"/></svg>',
      spark: LI + '<path d="M12 3v4M12 17v4M3 12h4M17 12h4M6 6l2.6 2.6M15.4 15.4L18 18M18 6l-2.6 2.6M8.6 15.4L6 18"/></svg>',
      clock: LI + '<circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/></svg>',
      stack: LI + '<path d="M12 3l9 5-9 5-9-5z"/><path d="M3 13l9 5 9-5"/></svg>',
      lock: LI + '<rect x="5" y="11" width="14" height="9" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/></svg>',
      check: LI + '<path d="M5 12.5l4.5 4.5L19 7.5"/></svg>',
      panel: LI + '<rect x="3" y="4" width="18" height="16" rx="2.5"/><path d="M3 9h18M8 9v11"/></svg>',
      chat: LI + '<path d="M4 5h16v11H10l-5 4v-4H4z"/></svg>',
      tg: LI + '<rect x="7" y="2.5" width="10" height="19" rx="2.5"/><path d="M11 18.5h2"/></svg>',
      target: LI + '<rect x="4" y="5" width="16" height="15" rx="2.5"/><path d="M4 9.5h16M8 3v4M16 3v4"/></svg>'
    };
    function build() {
      var d = sc(), b = base(), prop = b.kind === "proposta", T = b.time || ["18:30", "18:31", "18:41"], kd = t.kinds[prop ? "proposta" : "sguardo"], o;
      stage.innerHTML = ""; toks = []; hotEl = null; stage.className = "tf-stage tfx" + (prop ? " tfx-prop" : "");
      o = '<svg class="tfx-wires" viewBox="0 0 1100 520" width="1100" height="520" aria-hidden="true"><line class="tfx-rail" x1="40" y1="36" x2="1060" y2="36"/>';
      for (var i = 0; i < 3; i++) o += '<g class="tfx-tick" data-t="' + i + '"><circle cx="' + TX[i + 1] + '" cy="36" r="4"/><text x="' + TX[i + 1] + '" y="23" text-anchor="middle">' + T[i] + "</text></g>";
      o += '<path class="tfx-wire" data-w="ab" d="M246 168 H282"/><path class="tfx-wire" data-w="bc" d="M546 168 C 588 168, 578 200, 618 200"/><path class="tfx-wire" data-w="pd" d="M706 348 C 830 366, 900 338, 934 252"/>'
        + '<line class="tfx-gateline" x1="582" y1="66" x2="582" y2="300"/></svg>';
      var holder = h("div", "tfx-layer", o); stage.appendChild(holder); E.svg = holder.firstChild;
      E.a = h("div", "tfx-node tfx-a", '<div class="tfx-k">' + (prop ? GL.spark : GL.eye) + "<b>" + kd[0] + "</b><em>" + kd[1] + '</em></div><p>«' + esc(d.look) + '»</p><span class="tfx-pill">' + GL.clock + esc(d.when || "") + "</span>"
        + (S.rule === "informa" ? "" : '<div class="tfx-then">' + t.proposes + "<b>«" + esc(d.act) + "»</b></div>"));
      E.b = h("div", "tfx-node tfx-b", '<div class="tfx-k">' + GL.lock.replace('<path d="M8 11V8a4 4 0 0 1 8 0v3"/>', '<path d="M8 11V8a4 4 0 0 1 7.6-1.7"/>') + "<b>" + t.round[0] + "</b><em>" + t.round[1] + '</em></div><div class="tfx-src">' + GL.stack + esc(d.src) + '</div><div class="tfx-tools">'
        + (b.tools.length ? b.tools : [d.srcTool || ""]).map(function (x) { return '<div class="tfx-tool"><code>' + esc(x) + "</code><i></i><u>" + GL.check + "</u></div>"; }).join("") + '</div><div class="tfx-found">'
        + d.items.map(function (x) { return '<div class="tfx-row"><s></s>' + esc(x) + "</div>"; }).join("") + new Array((b.seen || 0) + 1).join('<div class="tfx-row seen"><s></s>' + t.seen + "</div>") + "</div>");
      E.gate = h("div", "tfx-gatelab", "<b>" + t.gate2[0] + "</b> · " + t.gate2[1]);
      E.park = h("div", "tfx-park", "<b>" + t.park + "</b><em>" + t.parkHint + "</em>");
      E.chs = h("div", "tfx-chs", ["panel", "chat", "tg"].map(function (key) { var on = key === "panel" || S[key]; return '<div class="tfx-ch' + (on ? "" : " off") + '" data-d="' + key + '">' + GL[key] + "<b>" + t.chShort[key] + "</b><em></em></div>"; }).join(""));
      E.card = h("div", "tfx-card", ""); 
      E.extra = h("div", "tfx-extra", (d.extra || []).map(function (x) { return "<div>" + esc(x) + "</div>"; }).join(""));
      E.d = h("div", "tfx-node tfx-d", '<div class="tfx-k">' + GL.target + "<b>" + t.effect + '</b></div><div class="tfx-tname">' + esc(d.target || "") + '</div><div class="tfx-lines"><i></i><i></i><i></i></div><div class="tfx-res"></div><span class="tfx-undo">' + t.btn.undo + "</span>");
      E.cons = h("div", "tfx-steps", '<div data-c="1"><i>1</i><b>' + (prop ? t.c1p : t.c1) + "</b><span>" + (prop ? t.c1ps : t.c1s) + '</span><em></em></div><div data-c="2"><i>2</i><b>' + (prop ? t.c2p : t.c2) + "</b><span>" + (prop ? t.c2ps : t.c2s[S.rule]) + "</span><em></em></div>");
      E.util = h("div", "tfx-gauge", "<b>" + (prop ? t.utilP : t.util) + '</b><div class="tfx-bar"><i></i><u></u></div><span></span>');
      E.log = h("div", "tfx-ledger", "<b>" + t.log + "</b><ul></ul>");
      [E.a, E.b, E.gate, E.park, E.chs, E.card, E.extra, E.d, E.cons, E.util, E.log].forEach(function (x) { stage.appendChild(x); });
      E.dev = {}; ["panel", "chat", "tg"].forEach(function (key) { E.dev[key] = E.chs.querySelector('[data-d="' + key + '"]'); });
      E.head = h("div", "tfx-head"); stage.appendChild(E.head); at(E.head, TX[0] - 7, 29);
      if (S.rule === "informa") { E.park.classList.add("none"); E.d.classList.add("none"); }
      cardAsk(); util = 0.6; consent(1, prop ? "off" : "given"); consent(2, S.rule === "informa" ? "none" : (auto() ? "given" : "wait")); showUtil();
      cap.innerHTML = '<div class="tf-n"></div><p></p>';
    }
    function cardAsk() { var d = sc(), b = base();
      E.card.className = "tfx-card"; E.card.innerHTML = '<div class="tfx-ch1"><span class="tf-chip ' + b.chip + '">' + esc(d.fine) + "</span><b>" + esc(d.title) + "</b></div><ul>"
        + d.items.map(function (x) { return "<li>" + esc(x) + "</li>"; }).join("") + '</ul><div class="tfx-will">' + (S.rule === "informa" ? "" : t.will + esc(d.will) + " " + t.undo) + '</div><div class="tfx-btns">'
        + buttons().map(function (v, i) { return '<span data-b="' + v + '" class="' + (i === 0 ? "p" : "") + '">' + (t.btn[v] || t.ans[v]) + "</span>"; }).join("") + "</div>"; }
    function cardDone(kind) { var d = sc(), b = base();
      var el = E.card, mine = run; el.classList.add("swap"); setTimeout(function () { if (mine !== run) return; el.className = "tfx-card in tfx-answered"; el.innerHTML = '<div class="tfx-ch1"><span class="tf-chip ' + b.chip + '">' + esc(d.fine) + "</span><b>" + (kind === "news" ? t.newsHead : t.replyHead)
        + '</b></div><div class="tfx-done">' + esc(d.done) + ". " + t.undo + '</div><div class="tfx-btns"><span data-b="undo">' + t.btn.undo + "</span></div>"; }, 220); }
    function tick(i) { var g = E.svg.querySelector('[data-t="' + i + '"]'); if (g) g.classList.add("on"); return fly(E.head, TX[i + 1] - 7, 29, 900); }
    function consent(n, st) { var e = E.cons.querySelector('[data-c="' + n + '"]'); e.className = { given: "y", on: "y", denied: "n", dropped: "n", wait: "w", off: "w" }[st] || ""; e.querySelector("em").textContent = t.st[st]; }
    function showUtil() { var num = function (v) { return lang === "it" ? v.toFixed(2).replace(".", ",") : v.toFixed(2); };
      E.util.querySelector("i").style.width = Math.round(util * 100) + "%"; E.util.querySelector("u").style.left = Math.round(base().soglia * 100) + "%";
      E.util.querySelector("span").textContent = num(util) + " · " + t.thr + " " + num(base().soglia); }
    function caption(key, vars) { var c = (base().kind === "proposta" && t.capP[key]) || t.cap[key]; cap.querySelector(".tf-n").textContent = cur + "/" + total;
      cap.querySelector("p").innerHTML = esc(fill(c[0], vars || {})) + "<small>" + esc(fill(c[1], vars || {})) + "</small>"; }
    function logLine(key, vars, when) { var ul = E.log.querySelector("ul"), li = h("li", "", (when ? "<b>" + when + "</b>" : "<b></b>") + "<span>" + esc(fill(t.lg[key], vars || {})) + "</span>"); ul.appendChild(li);
      while (ul.children.length > 5) ul.removeChild(ul.firstChild); requestAnimationFrame(function () { li.className = "on"; }); }
    function hot(el) { if (hotEl) hotEl.classList.remove("tfx-hot"); hotEl = el || null; if (el) el.classList.add("tfx-hot"); }
    function spot(el) { var a = el.getBoundingClientRect(), b = stage.getBoundingClientRect(), s = b.width / 1100 || 1;
      return [(a.left - b.left + a.width / 2) / s, (a.top - b.top + a.height / 2) / s]; }
    /* The stage scales to the width; below a readable size it stops shrinking and the view follows the action instead. */
    function fit() { var w = wrap.clientWidth; if (!w) return; var s = Math.max(Math.min(1, w / 1100), 0.66); zoom = s; stage.style.transform = "scale(" + s + ")";
      sizer.style.width = Math.round(1100 * s) + "px"; sizer.style.height = Math.round(SH * s) + "px"; sizer.style.marginLeft = Math.max(0, Math.round((w - 1100 * s) / 2)) + "px"; }
    function pan(x) { if (wrap.scrollWidth <= wrap.clientWidth + 2) return; var left = Math.max(0, x * zoom - 12);
      if (wrap.scrollTo) wrap.scrollTo({ left: left, behavior: reduce ? "auto" : "smooth" }); else wrap.scrollLeft = left; }
    /* a line that draws itself, and a light that travels along it */
    function wire(name) { return E.svg.querySelector('[data-w="' + name + '"]'); }
    function draw(p, ms) { var len = p.getTotalLength(); p.style.strokeDasharray = len + " " + len; p.classList.add("on");
      if (!canAnim || reduce) { p.style.strokeDashoffset = 0; return Promise.resolve(); }
      var a = p.animate([{ strokeDashoffset: len }, { strokeDashoffset: 0 }], { duration: ms, easing: "cubic-bezier(.4,0,.2,1)", fill: "forwards" }); a.playbackRate = S.speed; anims.push(a); if (paused) a.pause();
      return a.finished.then(function () { p.style.strokeDashoffset = 0; a.cancel(); var i = anims.indexOf(a); if (i >= 0) anims.splice(i, 1); }, function () {}); }
    function along(e, p, ms, keep) { var len = p.getTotalLength(), fr = [], N = 24, hw = e.offsetWidth / 2, hh = e.offsetHeight / 2, q;
      for (var i = 0; i <= N; i++) { q = p.getPointAtLength(len * i / N); fr.push({ transform: "translate(" + (q.x - hw) + "px," + (q.y - hh) + "px)", opacity: i === 0 ? 0 : (i === N && !keep ? 0 : 1) }); }
      q = p.getPointAtLength(len);
      if (!canAnim || reduce) { at(e, q.x - hw, q.y - hh, 1, keep ? 1 : 0); return Promise.resolve(); }
      var a = e.animate(fr, { duration: ms, easing: "cubic-bezier(.45,.05,.25,1)", fill: "forwards" }); a.playbackRate = S.speed; anims.push(a); if (paused) a.pause();
      return a.finished.then(function () { at(e, q.x - hw, q.y - hh, 1, keep ? 1 : 0); a.cancel(); var i = anims.indexOf(a); if (i >= 0) anims.splice(i, 1); }, function () {}); }

    /* --- animation primitives: pausable, restartable ------------------------------------- */
    function tok(cls, html) { var e = h("div", "tf-tok " + cls, html); stage.appendChild(e); toks.push(e); return e; }
    function at(e, x, y, s, o) { e._x = x; e._y = y; e._s = s == null ? 1 : s; e._o = o == null ? 1 : o; e.style.transform = "translate(" + x + "px," + y + "px) scale(" + e._s + ")"; e.style.opacity = e._o; }
    function fly(e, x, y, ms, s, o) {
      var s2 = s == null ? e._s : s, o2 = o == null ? e._o : o;
      if (!canAnim || reduce) { at(e, x, y, s2, o2); return Promise.resolve(); }
      var a = e.animate([{ transform: "translate(" + e._x + "px," + e._y + "px) scale(" + e._s + ")", opacity: e._o }, { transform: "translate(" + x + "px," + y + "px) scale(" + s2 + ")", opacity: o2 }],
        { duration: ms, easing: "cubic-bezier(.3,.7,.3,1)", fill: "forwards" });
      a.playbackRate = S.speed; anims.push(a); if (paused) a.pause();
      return a.finished.then(function () { at(e, x, y, s2, o2); a.cancel(); var i = anims.indexOf(a); if (i >= 0) anims.splice(i, 1); }, function () {});
    }
    function wait(ms, my) { return new Promise(function (res) { var left = reduce ? 0 : ms, last = performance.now();
      (function tick(now) { if (my !== run) return res(); if (!paused) left -= (now - last) * S.speed; last = now; if (left <= 0) res(); else requestAnimationFrame(tick); })(last); }); }
    function resumed(my) { return new Promise(function (res) { (function tick() { if (my !== run || !paused) res(); else requestAnimationFrame(tick); })(); }); }
    function setPaused(v) { paused = v; anims.forEach(function (a) { try { if (v) a.pause(); else a.play(); } catch (e) {} }); controls(); }
    function stopAll() { anims.forEach(function (a) { try { a.cancel(); } catch (e) {} }); anims = []; toks.forEach(function (e) { e.remove(); }); toks = []; }

    /* --- the film --------------------------------------------------------------------------- */
    function beats() {
      var d = sc(), b = base(), n = d.items.length, where = pushedList().join(", "), B = [], chip = null, ansCh = answeringChannel(), T = b.time || ["18:30", "18:31", "18:41"];
      function live() { return ["panel"].concat(S.chat ? ["chat"] : [], S.tg ? ["tg"] : []); }
      function dot(cls) { var e = tok("tfx-dot " + (cls || "")); at(e, 0, 0, 1, 0); return e; }
      async function pulses(name, k, ms, cls, my) { var p = wire(name), jobs = []; for (var i = 0; i < k; i++) (function (i) { jobs.push((async function () { await wait(i * 150, my); await along(dot(cls), p, ms); })()); })(i); await Promise.all(jobs); }
      async function deliver(my) { var keys = live(); for (var i = 0; i < keys.length; i++) { E.dev[keys[i]].classList.add("got"); E.dev[keys[i]].querySelector("em").textContent = keys[i] === "panel" ? t.chSt.pull : t.chSt.pushed; await wait(260, my); } }
      async function runAction(my) { E.park.classList.remove("on"); chip.classList.remove("held"); chip.classList.add("go"); await draw(wire("pd"), 500); pan(520); await along(chip, wire("pd"), 1100, true);
        chip.classList.add("gone"); E.d.classList.add("done"); var ln = E.d.querySelectorAll(".tfx-lines i"); for (var i = 0; i < Math.min(n, 3); i++) { ln[i].classList.add("on"); await wait(140, my); }
        E.d.querySelector(".tfx-res").textContent = d.done; await wait(500, my); }
      async function yes(my, text, x, y) { var e = tok("tfx-yes", text); at(e, x, y, 0.7, 0); await fly(e, x, y - 26, 380, 1, 1); await wait(260, my); pan(330); var xy = spot(E.park); await fly(e, xy[0] - 16, xy[1] - 34, 820, 1, 1); await fly(e, xy[0] - 16, xy[1] - 20, 260, 0.6, 0); E.park.classList.add("ok"); }

      B.push(async function (my) { pan(0); E.a.classList.add("in"); hot(E.a); caption("intro"); logLine(b.kind === "proposta" ? "onP" : "on", { rule: t.rules[S.rule] }); await wait(2500, my); });

      B.push(async function (my) { pan(0); caption("giro"); E.a.classList.add("look"); tick(0); draw(wire("ab"), 500); await wait(350, my); E.b.classList.add("in"); hot(E.b); await wait(450, my);
        var tools = E.b.querySelectorAll(".tfx-tool"); for (var i = 0; i < tools.length; i++) { if (my !== run) return; tools[i].classList.add("in"); pulses("ab", 2, 520, "", my); await wait(260, my); tools[i].classList.add("run"); await wait(820, my); tools[i].classList.add("ok"); await wait(160, my); }
        var rows = E.b.querySelectorAll(".tfx-row"); for (var j = 0; j < rows.length; j++) { rows[j].classList.add("in"); await wait(170, my); }
        await wait(500, my); E.b.querySelectorAll(".tfx-row.seen").forEach(function (r) { r.classList.add("out"); }); logLine("giro", { n: count(n) }, T[0]); await wait(900, my); E.a.classList.remove("look"); });

      if (S.rule !== "informa") B.push(async function (my) { pan(240); hot(null); caption("stop", { tool: b.held }); E.gate.classList.add("in");
        chip = tok("tfx-chip", "<code>" + esc(b.held) + "</code>" + GL.lock); var w = chip.offsetWidth; at(chip, 440, 274, 0.9, 0); await fly(chip, 470, 274, 360, 1, 1); await fly(chip, 572 - w, 274, 620);
        E.svg.classList.add("stop"); chip.classList.add("held"); await wait(800, my); E.park.classList.add("in"); var xy = spot(E.park); await fly(chip, xy[0] - chip.offsetWidth / 2, xy[1] - 12, 720); E.park.classList.add("on"); E.svg.classList.remove("stop");
        logLine("prep", null, T[0]); await wait(1300, my); });

      B.push(async function (my) { pan(470); hot(null); caption("prop", { n: count(n), fine: d.fine }); tick(1); if (auto()) E.card.classList.add("nobtn"); draw(wire("bc"), 520); await wait(300, my); await pulses("bc", n, 620, "", my);
        E.chs.classList.add("in"); E.card.classList.add("in"); var lis = E.card.querySelectorAll("li"); for (var i = 0; i < lis.length; i++) { await wait(170, my); lis[i].className = "on"; }
        await wait(1500, my); var ex = E.extra.querySelectorAll("div"); if (ex.length) { caption("extra"); for (var j = 0; j < ex.length; j++) { ex[j].className = "on"; await wait(700, my); } await wait(1300, my); } });

      if (auto()) {
        B.push(async function (my) { pan(330); caption("auto"); await yes(my, t.yes, 566, 96); caption("done"); await runAction(my); util = Math.min(1, util + 0.05); logLine("auto", { done: d.done }, T[1]); await wait(1100, my); });
        B.push(async function (my) { pan(520); caption("news"); cardDone("news"); await wait(500, my); await deliver(my); live().forEach(function (key) { E.dev[key].querySelector("em").textContent = t.chSt.news; }); logLine(where ? "news" : "newsPanel", { where: where }, T[1]); await wait(2300, my); });
      } else {
        B.push(async function (my) { pan(520); caption(where ? "pushAsk" : "pullAsk", { where: where }); await deliver(my); logLine(where ? "propPush" : "prop", { where: where }, T[1]); await wait(1800, my); });
        B.push(async function (my) { var a = S.answer, hit = null; tick(2); caption(a);
          if (a !== "silenzio") { hit = E.card.querySelector('[data-b="' + a + '"]') || E.card.querySelector(".tfx-btns span"); var xy = spot(hit), tap = tok("tfx-tap"); at(tap, xy[0] - 16, xy[1] - 16, 0.3, 0); E.dev[ansCh].classList.add("ans"); E.dev[ansCh].querySelector("em").textContent = t.chSt.answered; await wait(500, my);
            at(tap, xy[0] - 16, xy[1] - 16, 0.3, 0); await fly(tap, xy[0] - 16, xy[1] - 16, 240, 1, 0.9); hit.classList.add("hit"); await fly(tap, xy[0] - 16, xy[1] - 16, 520, 2.1, 0);
            live().forEach(function (key) { if (key !== ansCh) { E.dev[key].classList.add("closed"); E.dev[key].querySelector("em").textContent = t.chSt.closed; } }); }
          else live().forEach(function (key) { E.dev[key].classList.add("closed"); E.dev[key].querySelector("em").textContent = t.chSt.expired; });
          if (a === "fallo" || a === "dura") { var xy2 = spot(hit); consent(2, "given"); await yes(my, a === "dura" ? t.yes7 : t.yes, xy2[0] - 16, xy2[1] - 12); caption("done"); await runAction(my); if (b.kind === "proposta") consent(1, "on"); cardDone("reply"); util = Math.min(1, util + 0.1);
            logLine("fallo", { ch: t.ch[ansCh], done: d.done }, T[2]); if (a === "dura") logLine("dura", null, T[2]); }
          else { if (chip) { chip.classList.remove("held"); chip.classList.add("dead"); E.park.classList.remove("on"); E.park.classList.add("none"); } E.card.classList.add("shut"); E.d.classList.add("none"); E.d.querySelector(".tfx-res").textContent = t.noAct;
            if (a === "no" || a === "nonserve") { consent(2, S.rule === "informa" ? "none" : "denied"); if (b.kind === "proposta") consent(1, "dropped"); util = Math.max(0.05, util - 0.2); }
            else if (a === "silenzio") util = Math.max(0.05, util - 0.1); else if (a === "visto") util = Math.min(1, util + 0.1);
            logLine(a, null, T[2]); }
          await wait(2300, my); });
      }
      B.push(async function (my) { pan(300); hot(E.util); caption("learn"); showUtil(); await wait(3000, my); hot(null); caption("end"); });
      return B;
    }
    /* a proposal always asks: the mode is settled before anything is drawn */
    function settle() { if (base().kind === "proposta") S.rule = "chiedi"; var a = answers(); if (a.indexOf(S.answer) < 0) S.answer = a[0]; }
    async function play() {
      var my = ++run; stopAll(); ended = false; settle(); build(); fit(); var B = beats(); total = B.length; cur = 1; controls();
      for (var i = 0; i < B.length; i++) { cur = i + 1; if (paused) await resumed(my); if (my !== run) return; await B[i](my); if (my !== run) return;
        if (stepMode && i < B.length - 1) { setPaused(true); await resumed(my); if (my !== run) return; } }
      ended = true; paused = false; stepMode = false; controls();
    }
    function restart() { paused = false; stepMode = reduce; return play(); }
    function idle() { settle(); build(); fit(); total = beats().length; cur = 1; ended = true; controls(); caption("intro"); hot(E.look); }

    var io = null;
    root.addEventListener("click", function (ev) {
      var b = ev.target.closest ? ev.target.closest("button") : null; if (!b || b.disabled || !root.contains(b)) return; var ds = b.dataset;
      if (io) { io.disconnect(); io = null; }
      if (ds.s) { S.scen = ds.s; restart(); }
      else if (ds.r) { S.rule = ds.r; restart(); }
      else if (ds.c) { S[ds.c] = !S[ds.c]; restart(); }
      else if (ds.a) { S.answer = ds.a; restart(); }
      else if (ds.v) { S.speed = parseFloat(ds.v); anims.forEach(function (a) { a.playbackRate = S.speed; }); controls(); }
      else if (ds.p === "again") restart();
      else if (ds.p === "play") { if (ended) restart(); else { stepMode = reduce; setPaused(!paused); } }
      else if (ds.p === "step") { if (ended) { paused = false; stepMode = true; play(); } else { stepMode = true; setPaused(false); } }
    });
    window.addEventListener("resize", fit);
    if (window.ResizeObserver) new ResizeObserver(fit).observe(wrap);

    var api = { play: restart, state: S, ended: function () { return ended; },
      set: function (o) { for (var key in o) S[key] = o[key]; if (io) { io.disconnect(); io = null; } return restart(); } };
    root._telosFlow = api;
    var mode = root.getAttribute("data-autoplay");
    if (reduce || mode === "0") idle();
    else if (window.IntersectionObserver && mode !== "now") { idle();
      io = new IntersectionObserver(function (en) { if (en[0].isIntersecting && io) { io.disconnect(); io = null; restart(); } }, { threshold: 0.35 }); io.observe(wrap); }
    else restart();
    return api;
  }

  window.TelosFlow = { mount: mount };
  function boot() { var all = document.querySelectorAll("[data-telos-flow]"); for (var i = 0; i < all.length; i++) if (!all[i]._telosFlow) mount(all[i]); }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot); else boot();
})();
