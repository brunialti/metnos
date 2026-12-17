#!/usr/bin/env python3
"""
llm_provider.py — astrazione dei provider LLM di Metnos.

Decisione M1+D1: ogni call site dell'LLM passa per un'istanza di LLMProvider.
Provider disponibili:
    LlamaCppProvider   mode="local"   OpenAI-compat su llama-server (es. :8080)
    AnthropicProvider  mode="online"  Anthropic Messages API
    OpenAIProvider     mode="online"  OpenAI API
    StubProvider       mode="local"   per testing senza LLM

API:
    chat(system, user, *, max_tokens, temperature, think) -> ChatResult
        chat plain, niente tools (per usi semplici tipo chat_summary).
    chat_with_tools(system, user, tools, history, *, ...) -> ToolUseResult
        chat con tool-call nativo.

Decisioni post-probe (26/4/2026 ciclo finale POC):
    - tool-use nativo come default (vedi memoria metnos_poc_native_tool_use_finding)
    - think parametrizzato per modelli che lo supportano (Qwen 3, Llama 3.1)
    - LlamaCppProvider striiba i marker <|channel>thought ... <channel|> del modello locale
"""
import copy
import json
import math
import os
import re
import time
import urllib.error
import urllib.request
from contextvars import ContextVar
from dataclasses import dataclass, field

import llm_telemetry as _telemetry  # universal pass-through observability hook
import llm_invocation as _monitor
from llm_content import provider_content
from llm_invocation import ProviderError


REASONING_EFFORTS = {
    "openai": ("minimal", "low", "medium", "high", "xhigh", "max"),
    "anthropic": ("low", "medium", "high", "xhigh", "max"),
}


class _NoAPIRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # API credentials belong to the configured destination only.
        return None


def _api_urlopen(request, *, timeout):
    return urllib.request.build_opener(_NoAPIRedirect()).open(request, timeout=timeout)

# Attiva il metering costi LLM (audit uso frontier → decisione Headroom, 15/6).
# Guardato + best-effort §2.8: se il file manca (snapshot pubblico) o l'install
# fallisce, no-op silenzioso — non rompe mai l'import del provider.
try:
    import llm_cost_sink as _cost_sink
    _cost_sink.install()
except Exception:  # noqa: BLE001
    pass


def _encode_payload(payload) -> bytes:
    """Serializza il payload a UTF-8 sanificando i surrogati (ADR 0121).
    safe_json_dumps quando disponibile, json.dumps come fallback. Helper unico:
    prima il blocco try/except era duplicato in tutti e 4 i provider (§7.2)."""
    try:
        from utf8_safe import safe_json_dumps as _safe_dumps  # type: ignore
        return _safe_dumps(payload).encode("utf-8")
    except Exception:
        return json.dumps(payload).encode("utf-8")


@dataclass
class ChatResult:
    text: str
    in_tokens: int
    out_tokens: int
    model: str
    provider: str
    latency_ms: int
    thinking: str = ""


@dataclass
class SchemaChatResult(ChatResult):
    value: object = field(kw_only=True)


@dataclass
class ToolCall:
    name: str
    arguments: dict
    call_id: str = ""
    canonical_query: str = ""  # ADR 0149: by-product planner normalization


@dataclass
class ToolUseResult:
    text: str  # finalText o "" se ha chiamato tool
    tool_calls: list = field(default_factory=list)  # list[ToolCall]
    in_tokens: int = 0
    out_tokens: int = 0
    model: str = ""
    provider: str = ""
    latency_ms: int = 0
    thinking: str = ""
    # Native assistant blocks preserve signed thinking across tool results.
    # Internal transport state only: never copy them into the user response.
    content_blocks: list = field(default_factory=list, repr=False)


def metnos_llamacpp_slot_id(value=None) -> int:
    """Risolvi lo slot llama.cpp riservato a Metnos.

    Un solo punto di configurazione evita che alcuni consumer tornino al
    selettore automatico del server e contaminino la cache di un altro consumer.
    """
    raw = os.environ.get("METNOS_LLM_SLOT_ID", "1") if value is None else value
    try:
        slot = int(raw)
    except (TypeError, ValueError) as exc:
        from messages import get as _msg
        raise ValueError(_msg(
            "ERR_ARG_NOT_NONNEGATIVE_INT", arg="METNOS_LLM_SLOT_ID")) from exc
    if slot < 0:
        from messages import get as _msg
        raise ValueError(_msg(
            "ERR_ARG_NOT_NONNEGATIVE_INT", arg="METNOS_LLM_SLOT_ID"))
    return slot


def _request_timeout(value, default: float) -> float:
    """Normalize an optional caller budget without changing legacy defaults."""

    if value is None:
        return float(default)
    try:
        timeout = float(value)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ProviderError("request timeout budget exhausted")
    return timeout


# --- LlamaCppProvider (llama-server OpenAI-compatible) -------------------

# il modello locale emette pensiero in markers che il template di llama-server non
# parsa: vanno strippati dal content lato client.
_LOCAL_THOUGHT_RE = re.compile(r'<\|channel>.*?<channel\|>', flags=re.DOTALL)


_LOCAL_TC_RE = re.compile(
    r"<\|tool_call>call:([a-zA-Z_][a-zA-Z0-9_]*)\((.*?)\)<tool_call\|>",
    re.DOTALL,
)


def _parse_tool_call_tolerant(text: str) -> dict | None:
    """Parser ADR 0133 grammar-mode: accetta JSON puro o il formato tool_call
    del modello locale (`<|tool_call>call:NAME(k=v,...)<tool_call|>`). Ritorna
    `{"name", "arguments"}` o None se nessun match.

    Sintassi args del modello locale (k=v separati da virgola, valori Python-like):
        find_events_empty(size="1hour", time_windows=["next-week"], max_results=3)
    Parsing: ast.literal_eval per ogni value (sicuro: no eval Python).
    """
    if not text:
        return None
    t = text.strip()
    # (a) JSON puro
    try:
        parsed = json.loads(t)
        if isinstance(parsed, dict) and isinstance(parsed.get("name"), str):
            args = parsed.get("arguments")
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    args = {"_raw": args}
            elif not isinstance(args, dict):
                args = {}
            # ADR 0149: canonical_query as planner by-product (optional).
            # Solo se presente nel JSON: evita di sporcare l'output con campo
            # "" che il chiamante non aspetta.
            out: dict = {"name": parsed["name"], "arguments": args}
            cq = parsed.get("canonical_query")
            if isinstance(cq, str) and cq:
                out["canonical_query"] = cq
            return out
    except json.JSONDecodeError:
        pass
    # (a.bis) JSON truncated recovery (15/5/2026): llama.cpp grammar-mode
    # talvolta termina prematuramente la generazione (EOS prima della chiusura
    # `}` o di `"arguments"`), lasciando `{"name": "TOOL_X"` o
    # `{"name": "TOOL_X", "arguments": {` non parsabile. Recupero: regex
    # tollerante estrae `name`; gli args default vuoti `{}` sono accettati
    # per i tool con `args_schema.required` vuoto. La validazione semantica
    # avviene poi in `tool_grammar.validate_tool_call` lato runtime.
    if t.startswith("{"):
        m = re.search(r'"name"\s*:\s*"([a-zA-Z_][a-zA-Z0-9_]*)"', t)
        if m:
            name = m.group(1)
            # Tenta anche di estrarre arguments parzialmente se presenti.
            args_obj: dict = {}
            args_m = re.search(r'"arguments"\s*:\s*(\{.*?\})\s*(?:\}|$)', t,
                                 flags=re.DOTALL)
            if args_m:
                try:
                    parsed_args = json.loads(args_m.group(1))
                    if isinstance(parsed_args, dict):
                        args_obj = parsed_args
                except json.JSONDecodeError:
                    pass
            return {"name": name, "arguments": args_obj}
    # (b) tool_call grammar-mode template
    m = _LOCAL_TC_RE.search(t)
    if m:
        name = m.group(1)
        args_str = m.group(2).strip()
        args: dict = {}
        if args_str:
            # Split su virgole top-level + parse `key=literal` via ast.
            import ast
            depth_p = depth_b = depth_c = 0
            in_str = False
            esc = False
            cur = []
            tokens: list[str] = []
            for ch in args_str:
                if esc:
                    cur.append(ch); esc = False; continue
                if ch == "\\":
                    cur.append(ch); esc = True; continue
                if ch == '"' and depth_p == depth_b == depth_c == 0:
                    in_str = not in_str
                    cur.append(ch); continue
                if not in_str:
                    if ch == "(": depth_p += 1
                    elif ch == ")": depth_p -= 1
                    elif ch == "[": depth_b += 1
                    elif ch == "]": depth_b -= 1
                    elif ch == "{": depth_c += 1
                    elif ch == "}": depth_c -= 1
                    elif ch == "," and depth_p == depth_b == depth_c == 0:
                        tokens.append("".join(cur).strip())
                        cur = []
                        continue
                cur.append(ch)
            if cur:
                tokens.append("".join(cur).strip())
            for tok in tokens:
                if "=" not in tok:
                    continue
                k, v = tok.split("=", 1)
                k = k.strip().strip('"').strip("'")
                v = v.strip()
                try:
                    args[k] = ast.literal_eval(v)
                except (ValueError, SyntaxError):
                    args[k] = v
        return {"name": name, "arguments": args}
    return None


def _strip_thought(s):
    if not s:
        return s
    return _LOCAL_THOUGHT_RE.sub('', s).strip()


def unique_json_object(pairs):
    """Reject duplicate keys in every object, before applying a schema."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _read_schema_response(content, finish_reason, validator):
    if finish_reason == "length":
        from engine.grammar_framework import stalled_plan

        stalled = stalled_plan(content, json.JSONDecoder(object_pairs_hook=unique_json_object))
        raise _monitor.SchemaResponseError("json_truncated", stalled=stalled)

    def reject_constant(_constant):
        raise _monitor.SchemaResponseError("json_invalid")

    try:
        value = json.loads(content, parse_constant=reject_constant, object_pairs_hook=unique_json_object)
    except (TypeError, ValueError):
        raise _monitor.SchemaResponseError("json_invalid") from None
    if not validator.is_valid(value):
        raise _monitor.SchemaResponseError("json_schema_mismatch")
    return value


# The signed planning probe installs its transport observer for one run.
_llama_measure = ContextVar("llama_measure", default=None)


class LlamaCppProvider:
    """OpenAI-compatible client per llama.cpp llama-server.

    Pensato per modelli locali grandi (es. Qwen 3.6 35B-A3B), ma funziona con
    qualunque modello servito via /v1/chat/completions.
    """
    mode = "local"
    name = "llamacpp"
    service = name
    slot_observer = None
    supports_grammar = True

    def __init__(self, model="local",
                 endpoint="http://127.0.0.1:8080", id_slot: int | None = None):
        self.model = model
        self.endpoint = endpoint.rstrip("/")
        # ADR 0120: slot affinity per consumer su llama-server condiviso.
        # Metnos = id_slot=1 (batch image enrichment), giorgio/voice = 0.
        # None = comportamento default (selettore LCP-similarity di llama-server).
        self.id_slot = id_slot

    def own_slot_busy(self) -> bool:
        """True while Metnos's slot serves another request: the server queues
        a new one behind it. Unknown state reads as free."""
        if self.id_slot is None:
            return False
        try:
            slots = self._slot_rows(timeout=2)
        except (OSError, ValueError):
            return False
        return isinstance(slots, list) and any(
            isinstance(slot, dict) and slot.get("id") == self.id_slot
            and slot.get("is_processing") is True for slot in slots)

    def _slot_rows(self, *, timeout):
        with _api_urlopen(urllib.request.Request(f"{self.endpoint}/slots"),
                          timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def chat(self, system, user, *, max_tokens=512, temperature=0, think=None,
             reasoning_budget=1024, reasoning_effort=None, grammar: str | None = None,
             schema: dict | bool | None = None,
             seed: int | None = None, request_timeout_s=None):
        """think semantics (allineato a suprastructure/openai_compat):
            False  → enable_thinking=False, niente reasoning budget. Risposta
                     immediata. Ideale per stage procedurali (lookup, schema).
            True   → enable_thinking=True + reasoning_budget=<reasoning_budget>
                     (default 1024). Ragionamento prima dell'output.
            None   → default del server (per il modello locale: thinking ON con budget
                     1024). Sconsigliato: passa sempre think esplicito.

        `reasoning_budget` consente di limitare il budget di think (es. 512
        per stage procedurali con think=True). Ignorato se think != True.

        `grammar` (GBNF, opzionale): se non None, vincola l'output del
        modello alla grammatica fornita (ADR 0133). Usato dal telos engine
        Naming Authority per forzare vocab §2.2 in proposed names.

        `schema` richiede un carico registrato e restituisce il JSON verificato
        in `SchemaChatResult.value`. È alternativo a `grammar`.
        """
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        # seed fisso DI DEFAULT → determinismo del routing/synth (§7.9, decisione
        # Roberto 8/6: "privilegia SEMPRE il determinismo"). A temperature=0 il
        # server resta NON-deterministico per via di MTP/speculative decoding
        # (draft sampling) col seed random: pinnarlo rende il routing riproducibile
        # (diagnosi 8/6: read_urls_html flaky 7/8 → 8/8 con seed fisso). Override:
        # arg `seed`, o env METNOS_LLM_SEED (=-1 per random/diversità esplicita).
        _seed = seed if seed is not None else int(os.environ.get("METNOS_LLM_SEED", "42"))
        if _seed >= 0:
            payload["seed"] = _seed
        if think is False:
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        elif think is True:
            payload["chat_template_kwargs"] = {"enable_thinking": True}
            payload["reasoning_budget_tokens"] = reasoning_budget
            if reasoning_effort is not None:
                payload["reasoning_effort"] = reasoning_effort
                payload["max_tokens"] += reasoning_budget
        validator = None
        if schema is not None:
            if grammar is not None:
                raise ValueError("grammar and schema are mutually exclusive")
            from jsonschema import Draft202012Validator
            from llm_workloads import workload_for_request

            workload = workload_for_request(_telemetry.current_tier())
            if workload is None:
                raise ValueError("schema requires a registered workload")
            Draft202012Validator.check_schema(schema)
            validator = Draft202012Validator(schema)
            name = re.sub(r"[^A-Za-z0-9_-]", "_", workload)[:64]
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": name, "strict": False, "schema": schema},
            }
        elif grammar is not None:
            payload["grammar"] = grammar
        return self._call(payload, expect_tools=False,
                          grammar_mode=grammar is not None,
                          schema_validator=validator,
                          request_timeout_s=request_timeout_s)

    def chat_with_tools(self, system, user, tools, history=None, *,
                        max_tokens=2048, temperature=0, think=None,
                        reasoning_budget=512, grammar: str | None = None,
                        request_timeout_s=None):
        """Chat con tool-use. Due modalita':

        1. **Native tool_call protocol** (default, `grammar=None`):
           passa `tools` + `tool_choice="auto"`. llama-server applica
           chat_template grammar-mode per il tool_call. Soft-constrained → il
           LLM puo' generare prosa/loop (bug live, vedi ADR 0133).

        2. **Grammar-constrained** (`grammar=<GBNF>`, ADR 0133):
           bypassa `tools` (llama-server rifiuta grammar+tools insieme).
           Forza output JSON `{"name":..., "arguments":...}` tramite GBNF.
           Implica `think=False` (grammar + thinking lungo collide su
           max_tokens, observed empirically).
        """
        messages = [{"role": "system", "content": system}]
        if history:
            messages.extend(history)
        messages.append({"role": "user", "content": user})
        if grammar is not None:
            # Grammar-constrained mode: niente tools, niente thinking,
            # niente role=tool/tool_calls in history (triggerano il
            # tool_call template grammar-mode che emette `<|tool_call>...|>`).
            # Conversione history → messaggi role assistant/user testuali.
            flat_msgs = [{"role": "system", "content": system}]
            for m in (history or []):
                if not isinstance(m, dict):
                    continue
                role = m.get("role")
                if role == "tool":
                    # tool result → assistant text per il prossimo turno
                    flat_msgs.append({
                        "role": "assistant",
                        "content": (
                            f"Tool result for `{m.get('name','?')}`: "
                            f"{m.get('content','')}"
                        ),
                    })
                elif role == "assistant":
                    tcs = m.get("tool_calls") or []
                    if tcs:
                        fc = (tcs[0].get("function") or {})
                        flat_msgs.append({
                            "role": "assistant",
                            "content": (
                                f'{{"name":"{fc.get("name","")}",'
                                f'"arguments":{fc.get("arguments","{}")}}}'
                            ),
                        })
                    elif m.get("content"):
                        flat_msgs.append({"role": "assistant",
                                          "content": m["content"]})
                elif role == "user":
                    flat_msgs.append({"role": "user",
                                      "content": m.get("content", "")})
            flat_msgs.append({"role": "user", "content": user})
            payload = {
                "model": self.model,
                "messages": flat_msgs,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "chat_template_kwargs": {"enable_thinking": False},
                "reasoning_budget_tokens": 0,
                "grammar": grammar,
            }
            return self._call(payload, expect_tools=True,
                              grammar_mode=True,
                              request_timeout_s=request_timeout_s)
        enable_thinking = bool(think)
        payload = {
            "model": self.model,
            "messages": messages,
            "tools": tools,
            "tool_choice": "auto",
            "temperature": temperature,
            "max_tokens": max_tokens,
            "chat_template_kwargs": {"enable_thinking": enable_thinking},
        }
        if enable_thinking:
            payload["reasoning_budget_tokens"] = reasoning_budget
        return self._call(
            payload, expect_tools=True,
            request_timeout_s=request_timeout_s)

    def _send_chat(self, body, request_timeout_s):
        req = urllib.request.Request(
            f"{self.endpoint}/v1/chat/completions",
            data=body, headers={"Content-Type": "application/json"}, method="POST",
        )
        timeout = _request_timeout(request_timeout_s, 600)
        started = time.monotonic()
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
        if self.service != self.name:
            if time.monotonic() - started > timeout:
                raise TimeoutError
            if not raw.strip():
                raise _monitor.SchemaResponseError("empty_response")
        return json.loads(raw.decode("utf-8"))

    @_monitor.provider_call("llamacpp")
    def _call(self, payload, expect_tools, *, grammar_mode: bool = False,
              schema_validator=None, request_timeout_s=None):
        # ADR 0120: inject id_slot per slot affinity. llama-server passa
        # la richiesta direttamente allo slot N bypassando LCP-similarity.
        if self.id_slot is not None and "id_slot" not in payload:
            payload["id_slot"] = int(self.id_slot)
        # Bench 10/5/2026: cache_prompt esplicito (ridondante col flag
        # --cache-prompt server gia' attivo, ma rende intent chiaro e
        # protegge da future regressioni del default). Combinato con
        # id_slot pinning permette di riusare il prefix system+tools
        # (~24K tokens) cross-turn → 92.8 t/s warm misurati.
        payload.setdefault("cache_prompt", True)
        # ADR 0121: sanitize surrogates UTF-16 invalidi in UTF-8 (RFC 8259
        # 6.2.1). Provider rifiutano payload con code point U+D800..U+DFFF.
        measure = _llama_measure.get()
        if measure is None:
            body = _encode_payload(payload)
            t0 = time.time()
            data = self._send_chat(body, request_timeout_s)
        else:
            t0 = time.time()
            data = measure(self, payload, _encode_payload, request_timeout_s)
        _monitor.observe_response(data, endpoint=self.endpoint)
        latency = int((time.time() - t0) * 1000)

        try:
            choice = (data.get("choices") or [{}])[0]
            msg = choice.get("message") or {}
            text = msg.get("content")
            usage = data.get("usage") or {}
            in_toks, out_toks = usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)
        except (AttributeError, TypeError, KeyError) as error:
            raise ValueError("invalid_completion") from error
        if schema_validator is not None:
            if (self.service != self.name and choice.get("finish_reason") != "length"
                    and (text is None or isinstance(text, str) and not text.strip())):
                raise _monitor.SchemaResponseError("empty_response")
            try:
                value = _read_schema_response(text, choice.get("finish_reason"), schema_validator)
                # Reject leaked thought markers even inside a valid JSON field.
                if self.service != self.name and re.search(r"</?think>", json.dumps(value), re.I):
                    raise _monitor.SchemaResponseError("json_schema_mismatch")
            except _monitor.SchemaResponseError as error:
                if measure is not None:
                    from planning_measure import CURRENT
                    state = CURRENT.get()
                    if state and state.model_calls:
                        state.model_calls[-1]["error"] = error.code
                raise
            thinking = ""
        else:
            reasoning_content = msg.get("reasoning_content") or ""
            raw_content = msg.get("content") or ""
            thinking = ""
            m = _LOCAL_THOUGHT_RE.search(raw_content)
            if m:
                thinking = m.group(0)
            elif reasoning_content:
                thinking = reasoning_content
            text = _strip_thought(raw_content)
            if not text and not msg.get("tool_calls") and reasoning_content:
                text = reasoning_content

        if expect_tools:
            tcs: list[ToolCall] = []
            if grammar_mode:
                # ADR 0133: parse content tool_call (no native tool_calls
                # quando grammar e' attiva). Due formati possibili:
                #   (a) JSON puro: {"name":"<tool>","arguments":{...}}
                #   (b) tool_call grammar-mode: <|tool_call>call:<tool>(k=v,...)<tool_call|>
                # Parser tollerante: prova prima JSON, fallback regex grammar-mode.
                parsed = _parse_tool_call_tolerant(text)
                if parsed is not None:
                    tcs.append(ToolCall(
                        name=parsed["name"],
                        arguments=parsed["arguments"],
                        call_id=f"grammar_{int(time.time()*1000)}",
                        canonical_query=parsed.get("canonical_query", ""),
                    ))
            else:
                tcs_raw = msg.get("tool_calls") or []
                for tc in tcs_raw:
                    fn = tc.get("function") or {}
                    args_raw = fn.get("arguments") or "{}"
                    if isinstance(args_raw, str):
                        try:
                            args = json.loads(args_raw)
                        except json.JSONDecodeError:
                            args = {"_raw": args_raw}
                    else:
                        args = args_raw
                    tcs.append(ToolCall(
                        name=fn.get("name", ""),
                        arguments=args,
                        call_id=tc.get("id", ""),
                    ))
            res = ToolUseResult(
                text=text, tool_calls=tcs,
                in_tokens=in_toks, out_tokens=out_toks,
                model=self.model, provider="llamacpp",
                latency_ms=latency, thinking=thinking,
            )
        else:
            result = dict(
                text=text, in_tokens=in_toks, out_tokens=out_toks,
                model=self.model, provider="llamacpp",
                latency_ms=latency, thinking=thinking,
            )
            if schema_validator is None:
                res = ChatResult(**result)
            else:
                res = SchemaChatResult(**result, value=value)
        # Universal observability hook (pass-through: never mutates res).
        _msgs = payload.get("messages") or []
        _sys = next((m.get("content", "") for m in _msgs
                     if m.get("role") == "system"), "")
        _usr = next((m.get("content", "") for m in reversed(_msgs)
                     if m.get("role") == "user"), "")
        _telemetry.record(provider="llamacpp", model=self.model,
                          system=_sys, user=_usr, result=res,
                          kind="tools" if expect_tools else "chat")
        return res


# --- AnthropicProvider (Messages API) -------------------------------------

def _read_env_var_from_files(var_name, candidate_paths):
    """Cerca VAR=value in una lista di file env-style, prima riga vince."""
    from env_file import read_first
    return read_first(var_name, candidate_paths)


def _read_api_key_from_store(domain: str) -> str | None:
    """Read canonical `api_key`, or the installer's older `value` field.

    A present but invalid canonical field must not resurrect an older value
    in the same record. The caller owns precedence between credential sources.
    """
    try:
        import credentials as _cr
    except ImportError:
        return None
    payload = _cr.load(domain)
    if not isinstance(payload, dict):
        return None
    v = payload.get("api_key", payload.get("value"))
    return v if isinstance(v, str) and v.strip() else None


def _read_anthropic_key():
    """ANTHROPIC_API_KEY ricerca in 3 layer:
      1. env var (override volatile per debug).
      2. credentials store cifrato (ADR 0131, domain `anthropic_api_key`).
      3. file ~/.config/metnos/{credentials,anthropic}.env (legacy fallback).

    Le chiavi Anthropic hanno formato 'sk-ant-api...' e NON contengono whitespace;
    se ne troviamo (tipico line-wrap da copy-paste browser) lo eliminiamo tutto.
    """
    k = os.environ.get("ANTHROPIC_API_KEY")
    if not k:
        k = _read_api_key_from_store("anthropic_api_key")
    if not k:
        k = _read_env_var_from_files("ANTHROPIC_API_KEY", [
            "~/.config/metnos/credentials.env",
            "~/.config/metnos/anthropic.env",
        ])
    if not k:
        return None
    if k.startswith("sk-ant-") and any(c.isspace() for c in k):
        k = "".join(k.split())
    return k


def _read_openai_key():
    """OPENAI_API_KEY (3 layer come `_read_anthropic_key`)."""
    k = os.environ.get("OPENAI_API_KEY")
    if not k:
        k = _read_api_key_from_store("openai_api_key")
    if not k:
        k = _read_env_var_from_files("OPENAI_API_KEY", [
            "~/.config/metnos/credentials.env",
            "~/.config/metnos/openai.env",
        ])
    if not k:
        return None
    if k.startswith("sk-") and any(c.isspace() for c in k):
        k = "".join(k.split())
    return k


def _temperature_deprecated(model: str) -> bool:
    """True per i modelli Anthropic in cui il parametro `temperature` e'
    stato deprecato dall'API e causa errore 400 se inviato.

    Aggiornare quando Anthropic estende la deprecation ad altri modelli.
    """
    if not isinstance(model, str):
        return False
    # Opus 4.7 e 4.8 (e varianti es. claude-opus-4-8[1m]) rifiutano `temperature`
    # con 400 (verificato 21/6/2026). Estendere quando Anthropic amplia.
    deprecated = ("opus-4-7", "claude-opus-4-7", "opus-4-8", "claude-opus-4-8")
    return any(d in model for d in deprecated)


def _http_error_code(error) -> str:
    """The closed reason a provider writes in its error body, never its
    message: OpenAI `error.code` (else `error.type`), Anthropic `error.type`.
    One HTTP status hides different causes (429: `insufficient_quota` or
    `rate_limit_exceeded`, Sites runs 21/10/2026)."""
    try:
        payload = json.loads(error.read(4096).decode("utf-8"))
    except Exception:  # noqa: BLE001 -- an unreadable body has no reason
        return ""
    detail = payload.get("error") if isinstance(payload, dict) else None
    for key in ("code", "type"):
        value = detail.get(key) if isinstance(detail, dict) else None
        if isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", value):
            return value
    return ""


class AnthropicProvider:
    """Client per Anthropic Messages API. Tool-use nativo via schema Anthropic.

    Differenze schema rispetto a OpenAI:
      - tools: [{name, description, input_schema}]  (no "type":"function" wrapper)
      - response.content: lista di blocchi con type in {"text","tool_use"}
      - system come campo top-level, non come messaggio role=system
    """
    mode = "online"
    name = "anthropic"

    API_VERSION = "2023-06-01"
    API_URL = "https://api.anthropic.com/v1/messages"

    def __init__(self, model="claude-sonnet-4-6", api_key=None, endpoint=None):
        from virt.api_keys import api_endpoint, API_ENDPOINTS

        self.model = model
        self.API_URL = api_endpoint("anthropic", endpoint)
        self.api_key = (api_key if api_key is not None else
                        _read_anthropic_key() if self.API_URL == API_ENDPOINTS["anthropic"] else "")

    def _require_key(self):
        if not self.api_key:
            raise ProviderError(
                "ANTHROPIC_API_KEY mancante. Imposta env var o "
                "~/.config/metnos/anthropic.env (chmod 600)."
            )

    @staticmethod
    def _reasoning_params(think, reasoning_effort, reasoning_budget, max_tokens):
        from messages import get as _msg
        if think is None:
            return {}
        if type(think) is not bool:
            raise ProviderError("Anthropic think must be a boolean or None")
        if not think:
            return {"thinking": {"type": "disabled"}}
        if reasoning_budget:
            if (type(reasoning_budget) is not int
                    or not 1024 <= reasoning_budget < max_tokens):
                raise ProviderError(_msg("ERR_LLM_REASONING_BUDGET"))
            return {"thinking": {"type": "enabled", "budget_tokens": reasoning_budget}}
        effort = reasoning_effort or "medium"
        if effort not in REASONING_EFFORTS["anthropic"]:
            raise ProviderError(_msg("ERR_LLM_REASONING_LEVEL"))
        return {"thinking": {"type": "adaptive"}, "output_config": {"effort": effort}}

    def chat(self, system, user, *, max_tokens=1024, temperature=0, think=None,
             reasoning_effort=None, reasoning_budget=0, request_timeout_s=None):
        self._require_key()
        payload = {
            "model": self.model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": provider_content(user, "anthropic")}],
            **self._reasoning_params(think, reasoning_effort, reasoning_budget, max_tokens),
        }
        # Opus 4.7 ha deprecato il parametro `temperature`: passarlo causa
        # 400 "temperature is deprecated for this model". Omettiamo per i
        # modelli noti incompatibili; resta valido per i modelli precedenti.
        if think is not True and not _temperature_deprecated(self.model):
            payload["temperature"] = temperature
        data, latency = self._post(
            payload, request_timeout_s=request_timeout_s)
        text = self._extract_text(data)
        in_toks, out_toks = self._extract_usage(data)
        res = ChatResult(
            text=text, in_tokens=in_toks, out_tokens=out_toks,
            model=self.model, provider="anthropic", latency_ms=latency,
        )
        _telemetry.record(provider="anthropic", model=self.model,
                          system=system, user=user, result=res, kind="chat")
        return res

    def chat_with_tools(self, system, user, tools, history=None, *,
                        max_tokens=2048, temperature=0, think=None,
                        reasoning_effort=None, reasoning_budget=0, request_timeout_s=None):
        self._require_key()
        anthropic_tools = self._convert_tools(tools)
        messages = []
        if history:
            messages.extend(self._convert_history(history))
        messages.append({"role": "user", "content": user})
        payload = {
            "model": self.model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": messages,
            "tools": anthropic_tools,
            **self._reasoning_params(think, reasoning_effort, reasoning_budget, max_tokens),
        }
        if think is not True and not _temperature_deprecated(self.model):
            payload["temperature"] = temperature
        data, latency = self._post(
            payload, request_timeout_s=request_timeout_s)
        text = self._extract_text(data)
        tcs = self._extract_tool_calls(data)
        in_toks, out_toks = self._extract_usage(data)
        res = ToolUseResult(
            text=text, tool_calls=tcs,
            in_tokens=in_toks, out_tokens=out_toks,
            model=self.model, provider="anthropic", latency_ms=latency,
            content_blocks=copy.deepcopy(data.get("content", [])),
        )
        _telemetry.record(provider="anthropic", model=self.model,
                          system=system, user=user, result=res, kind="tools")
        return res

    @staticmethod
    def _convert_history(history):
        """OpenAI-shaped history → Anthropic-shaped messages.

        OpenAI uses role="tool" entries; Anthropic rejects those (400
        "Unexpected role"). Convert:
          assistant + tool_calls  → assistant + [text?, tool_use blocks]
          role=tool               → user + [tool_result blocks]
          plain user/assistant    → passed through
        Consecutive role=tool entries get merged into one user message,
        preserving Anthropic's strict user/assistant alternation.
        """
        out: list = []
        pending_tool_results: list = []

        def _flush_tool_results():
            if pending_tool_results:
                out.append({"role": "user", "content": list(pending_tool_results)})
                pending_tool_results.clear()

        for m in history or []:
            if not isinstance(m, dict):
                continue
            role = m.get("role")
            if role == "tool":
                content = m.get("content", "")
                if not isinstance(content, str):
                    try:
                        content = json.dumps(content, ensure_ascii=False)
                    except Exception:
                        content = str(content)
                pending_tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": m.get("tool_call_id") or m.get("id") or "",
                    "content": content,
                })
                continue
            _flush_tool_results()
            if role == "assistant":
                tcs = m.get("tool_calls") or []
                if tcs:
                    blocks = []
                    txt = m.get("content")
                    if isinstance(txt, str) and txt.strip():
                        blocks.append({"type": "text", "text": txt})
                    for tc in tcs:
                        fn = (tc.get("function") or {})
                        name = fn.get("name") or tc.get("name") or ""
                        args_raw = fn.get("arguments")
                        if isinstance(args_raw, str):
                            try:
                                args = json.loads(args_raw) if args_raw else {}
                            except Exception:
                                args = {}
                        elif isinstance(args_raw, dict):
                            args = args_raw
                        else:
                            args = {}
                        blocks.append({
                            "type": "tool_use",
                            "id": tc.get("id") or "",
                            "name": name,
                            "input": args,
                        })
                    out.append({"role": "assistant", "content": blocks})
                else:
                    out.append({"role": "assistant",
                                "content": m.get("content", "")})
            elif role in ("user", "system"):
                out.append({"role": role, "content": m.get("content", "")})
        _flush_tool_results()
        return out

    @_monitor.provider_call("anthropic")
    def _post(self, payload, *, request_timeout_s=None):
        # ADR 0121: sanitize surrogates pre-serialization. Critico per
        # AnthropicProvider perche' l'API Claude rifiuta esplicitamente
        # JSON con code point U+D800..U+DFFF (RFC 8259).
        body = _encode_payload(payload)
        req = urllib.request.Request(
            self.API_URL,
            data=body,
            headers={
                "Content-Type": "application/json",
                "x-api-key": self.api_key,
                "anthropic-version": self.API_VERSION,
            },
            method="POST",
        )
        t0 = time.time()
        try:
            with _api_urlopen(
                    req, timeout=_request_timeout(request_timeout_s, 600)) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                _monitor.observe_response(data)
        except urllib.error.HTTPError as e:
            reason = _http_error_code(e)
            raise ProviderError(f"anthropic api error {e.code}" + (f" {reason}" if reason else "")) from None
        except urllib.error.URLError:
            raise ProviderError("anthropic unreachable") from None
        return data, int((time.time() - t0) * 1000)

    @staticmethod
    def _convert_tools(tools):
        """OpenAI format -> Anthropic format."""
        out = []
        for t in tools:
            if "function" in t:
                fn = t["function"]
                out.append({
                    "name": fn.get("name", ""),
                    "description": fn.get("description", ""),
                    "input_schema": fn.get("parameters", {"type": "object"}),
                })
            else:
                # gia' in formato Anthropic
                out.append(t)
        return out

    @staticmethod
    def _extract_text(data):
        parts = []
        for block in data.get("content", []) or []:
            if block.get("type") == "text":
                parts.append(block.get("text", ""))
        return "".join(parts)

    @staticmethod
    def _extract_tool_calls(data):
        out = []
        for block in data.get("content", []) or []:
            if block.get("type") == "tool_use":
                out.append(ToolCall(
                    name=block.get("name", ""),
                    arguments=block.get("input", {}),
                    call_id=block.get("id", ""),
                ))
        return out

    @staticmethod
    def _extract_usage(data):
        u = data.get("usage") or {}
        return u.get("input_tokens", 0), u.get("output_tokens", 0)


# --- OpenAIProvider (chat/completions API, OpenAI-compatible schema) ------

class OpenAIProvider:
    """Client per OpenAI Chat Completions API.

    Schema compatibile con llama-server (OpenAI): tools come
    [{"type":"function","function":{...}}], response.choices[0].message.tool_calls.
    """
    mode = "online"
    name = "openai"

    API_URL = "https://api.openai.com/v1/chat/completions"

    def __init__(self, model="gpt-4.1", api_key=None, endpoint=None):
        from virt.api_keys import api_endpoint, API_ENDPOINTS

        self.model = model
        self.API_URL = api_endpoint("openai", endpoint)
        self.api_key = (api_key if api_key is not None else
                        _read_openai_key() if self.API_URL == API_ENDPOINTS["openai"] else "")

    def _require_key(self):
        if not self.api_key:
            raise ProviderError(
                "OPENAI_API_KEY mancante. Imposta env var o "
                "~/.config/metnos/credentials.env (chmod 600)."
            )

    def _max_tokens_param(self):
        """GPT-5/6 e modelli reasoning usano max_completion_tokens."""
        m = self.model.lower()
        if m.startswith(("gpt-5", "gpt-6", "o1", "o3", "o4")):
            return "max_completion_tokens"
        return "max_tokens"

    def _temp_supported(self):
        """Non inviare temperature ai modelli reasoning."""
        m = self.model.lower()
        return not m.startswith(("gpt-5", "gpt-6", "o1", "o3", "o4"))

    def _reasoning_params(self, think, reasoning_effort=None, *, with_tools=False):
        sol = self.model.lower() == "gpt-6-sol"
        if not sol and reasoning_effort is None:
            return {}
        if think is not None and type(think) is not bool:
            raise ProviderError("OpenAI think must be a boolean or None")
        # Sol defaults to medium. Chat Completions function calling requires
        # explicit none; do not silently disable requested/default reasoning.
        effort = "none" if think is False else (reasoning_effort or "medium")
        if effort != "none" and effort not in REASONING_EFFORTS["openai"]:
            from messages import get as _msg
            raise ProviderError(_msg("ERR_LLM_REASONING_LEVEL"))
        if sol and with_tools and effort != "none":
            raise ProviderError(
                "gpt-6-sol Chat Completions tools require think=False "
                "(reasoning_effort=none); reasoning with tools requires Responses API"
            )
        return {"reasoning_effort": effort}

    @staticmethod
    def _convert_tools(tools):
        """Accept native function tools and the Anthropic schema of frontier."""
        if not isinstance(tools, list):
            raise ProviderError("openai tools must be an array")
        out = []
        for tool in tools:
            if not isinstance(tool, dict):
                raise ProviderError("openai tool must be an object")
            if tool.get("type") == "function" and isinstance(tool.get("function"), dict):
                out.append(copy.deepcopy(tool))
                continue
            if (not isinstance(tool.get("name"), str) or not tool["name"]
                    or not isinstance(tool.get("input_schema"), dict)):
                raise ProviderError("openai tool requires name and input_schema")
            function = {"name": tool["name"], "parameters": copy.deepcopy(tool["input_schema"])}
            for key in ("description", "strict"):
                if key in tool:
                    function[key] = tool[key]
            out.append({"type": "function", "function": function})
        return out

    @staticmethod
    def _convert_history(history):
        """Convert Anthropic tool blocks without changing caller-owned history."""
        out = []
        for message in history or []:
            if not isinstance(message, dict):
                raise ProviderError("openai history message must be an object")
            message = copy.deepcopy(message)
            blocks = message.get("content")
            if not isinstance(blocks, list) or not any(
                    isinstance(block, dict) and block.get("type") in ("tool_use", "tool_result")
                    for block in blocks):
                out.append(message)
                continue
            role = message.get("role")
            text_parts, calls = [], []
            if message.get("tool_calls"):
                raise ProviderError("openai history mixes native and Anthropic tool calls")
            for block in blocks:
                kind = block.get("type") if isinstance(block, dict) else None
                if kind == "text" and isinstance(block.get("text"), str):
                    text_parts.append({"type": "text", "text": block["text"]})
                elif role == "assistant" and kind == "tool_use":
                    if (not isinstance(block.get("id"), str) or not block["id"]
                            or not isinstance(block.get("name"), str) or not block["name"]
                            or not isinstance(block.get("input"), dict)):
                        raise ProviderError("openai history tool_use requires id, name and object input")
                    try:
                        arguments = json.dumps(block["input"], ensure_ascii=False, allow_nan=False)
                    except (TypeError, ValueError) as exc:
                        raise ProviderError("openai history tool input is not valid JSON") from exc
                    calls.append({
                        "id": block["id"], "type": "function",
                        "function": {"name": block["name"], "arguments": arguments},
                    })
                elif role == "user" and kind == "tool_result":
                    if not isinstance(block.get("tool_use_id"), str) or not block["tool_use_id"]:
                        raise ProviderError("openai history tool_result requires tool_use_id")
                    content = block.get("content", "")
                    if not isinstance(content, str) and not (
                            isinstance(content, list) and all(
                                isinstance(part, dict) and part.get("type") == "text"
                                and isinstance(part.get("text"), str) for part in content)):
                        raise ProviderError("openai history tool_result requires text content")
                    if block.get("is_error") is True:
                        prefix = "Tool error:"
                        content = (prefix + "\n" + content if isinstance(content, str)
                                   else [{"type": "text", "text": prefix}] + content)
                    if text_parts:
                        out.append({"role": "user", "content": text_parts})
                        text_parts = []
                    out.append({"role": "tool", "tool_call_id": block["tool_use_id"],
                                "content": content})
                else:
                    raise ProviderError("openai history contains an unsupported tool block")
            if role == "assistant":
                message["content"] = "".join(part["text"] for part in text_parts) or None
                message["tool_calls"] = calls
                out.append(message)
            elif text_parts:
                out.append({"role": "user", "content": text_parts})
        return out

    def chat(self, system, user, *, max_tokens=1024, temperature=0, think=None,
             reasoning_effort=None, request_timeout_s=None):
        self._require_key()
        reasoning = self._reasoning_params(think, reasoning_effort)
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": provider_content(user, "openai")},
            ],
            self._max_tokens_param(): max_tokens,
            "store": False,
            **reasoning,
        }
        if self._temp_supported() and reasoning.get("reasoning_effort", "none") == "none":
            payload["temperature"] = temperature
        res = self._call(
            payload, expect_tools=False,
            request_timeout_s=request_timeout_s)
        _telemetry.record(provider="openai", model=self.model,
                          system=system, user=user, result=res, kind="chat")
        return res

    def chat_with_tools(self, system, user, tools, history=None, *,
                        max_tokens=2048, temperature=0, think=None,
                        reasoning_effort=None, request_timeout_s=None):
        self._require_key()
        reasoning = self._reasoning_params(think, reasoning_effort, with_tools=True)
        messages = [{"role": "system", "content": system}]
        messages.extend(self._convert_history(history))
        messages.append({"role": "user", "content": user})
        payload = {
            "model": self.model,
            "messages": messages,
            "tools": self._convert_tools(tools),
            "tool_choice": "auto",
            self._max_tokens_param(): max_tokens,
            "store": False,
            **reasoning,
        }
        if self._temp_supported() and reasoning.get("reasoning_effort", "none") == "none":
            payload["temperature"] = temperature
        return self._call(
            payload, expect_tools=True,
            request_timeout_s=request_timeout_s)

    @_monitor.provider_call("openai")
    def _call(self, payload, expect_tools, *, request_timeout_s=None):
        if self.API_URL != type(self).API_URL:
            # `store` is an OpenAI retention option, not required by the
            # compatible Chat Completions protocol.
            payload = {key: value for key, value in payload.items() if key != "store"}
        # ADR 0121: sanitize surrogates pre-serialization (OpenAIProvider).
        body = _encode_payload(payload)
        req = urllib.request.Request(
            self.API_URL,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        t0 = time.time()
        try:
            with _api_urlopen(
                    req, timeout=_request_timeout(request_timeout_s, 600)) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                _monitor.observe_response(data)
        except urllib.error.HTTPError as e:
            reason = _http_error_code(e)
            raise ProviderError(f"openai api error {e.code}" + (f" {reason}" if reason else "")) from None
        except urllib.error.URLError:
            raise ProviderError("openai unreachable") from None
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise ProviderError("openai response is not valid JSON") from e
        latency = int((time.time() - t0) * 1000)

        if self.model.lower() == "gpt-6-sol" and (
                not isinstance(data, dict) or not isinstance(data.get("choices"), list)
                or not data["choices"] or not isinstance(data["choices"][0], dict)
                or not isinstance(data["choices"][0].get("message"), dict)):
            raise ProviderError("openai response is missing a completion message")
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        text = msg.get("content") or ""
        usage = data.get("usage") or {}
        in_toks = usage.get("prompt_tokens", 0)
        out_toks = usage.get("completion_tokens", 0)

        if expect_tools:
            strict_calls = self.model.lower() == "gpt-6-sol"
            tcs_raw = msg.get("tool_calls")
            if tcs_raw is None or (not strict_calls and not tcs_raw):
                tcs_raw = []
            if strict_calls and not isinstance(tcs_raw, list):
                raise ProviderError("openai response tool_calls must be an array")
            tcs = []
            call_ids = set()
            for tc in tcs_raw:
                if strict_calls and (not isinstance(tc, dict)
                        or tc.get("type") != "function"
                        or not isinstance(tc.get("id"), str) or not tc["id"]
                        or not isinstance(tc.get("function"), dict)):
                    raise ProviderError("openai response contains an invalid function call")
                if strict_calls:
                    if tc["id"] in call_ids:
                        raise ProviderError("openai response contains duplicate tool call ids")
                    call_ids.add(tc["id"])
                fn = tc.get("function") or {}
                if strict_calls and (not isinstance(fn.get("name"), str) or not fn["name"]
                        or not isinstance(fn.get("arguments"), str)):
                    raise ProviderError("openai function call requires name and JSON arguments")
                args_raw = fn["arguments"] if strict_calls else (fn.get("arguments") or "{}")
                if isinstance(args_raw, str):
                    try:
                        args = json.loads(args_raw)
                        if strict_calls:
                            json.dumps(args, allow_nan=False)
                    except ValueError as exc:
                        if strict_calls:
                            raise ProviderError("openai function arguments are not valid JSON") from exc
                        args = {"_raw": args_raw}
                else:
                    args = args_raw
                if strict_calls and not isinstance(args, dict):
                    raise ProviderError("openai function arguments must be an object")
                tcs.append(ToolCall(
                    name=fn.get("name", ""),
                    arguments=args,
                    call_id=tc.get("id", ""),
                ))
            return ToolUseResult(
                text=text, tool_calls=tcs,
                in_tokens=in_toks, out_tokens=out_toks,
                model=self.model, provider="openai",
                latency_ms=latency,
            )
        return ChatResult(
            text=text, in_tokens=in_toks, out_tokens=out_toks,
            model=self.model, provider="openai", latency_ms=latency,
        )


class StubProvider:
    """Provider sintetico per test deterministici. Supporta:
        scripted_response       testo ritornato da chat()
        scripted_tool_call      dict {name, arguments} ritornato come tool_call
        scripted_tool_calls     list di dict per scripting multi-call (nei test)
    """
    mode = "local"
    name = "stub"

    def __init__(self, scripted_response="OK", scripted_tool_call=None,
                 scripted_tool_calls=None, model="stub"):
        self.scripted_response = scripted_response
        self.model = model
        if scripted_tool_calls is not None:
            self._calls_iter = iter(scripted_tool_calls)
        elif scripted_tool_call is not None:
            self._calls_iter = iter([scripted_tool_call])
        else:
            self._calls_iter = None

    def chat(self, system, user, *, schema=None, **kwargs):
        if schema is not None:
            raise TypeError("StubProvider does not support schema")
        return ChatResult(
            text=self.scripted_response, in_tokens=10, out_tokens=2,
            model="stub", provider="stub", latency_ms=1,
        )

    def chat_with_tools(self, system, user, tools, history=None, **kwargs):
        tcs = []
        if self._calls_iter is not None:
            try:
                spec = next(self._calls_iter)
                tcs = [ToolCall(
                    name=spec.get("name", ""),
                    arguments=spec.get("arguments", {}),
                    call_id=spec.get("id", "stub_call_1"),
                )]
            except StopIteration:
                pass
        return ToolUseResult(
            text="" if tcs else ("(stub) " + self.scripted_response),
            tool_calls=tcs,
            in_tokens=10, out_tokens=2, model="stub", provider="stub", latency_ms=1,
        )


def provider_mode(name):
    """The provider adapter's declared mode, also for transports without a client."""
    adapter = {"llamacpp": LlamaCppProvider, "anthropic": AnthropicProvider,
               "openai": OpenAIProvider, "stub": StubProvider}.get(name)
    return getattr(adapter, "mode", None)


def make_provider_from_spec(spec):
    """Costruisce un provider da una spec dict {provider, model, ...}.

    Usato dal tier resolver per istanziare un provider concreto. Esempi:
        {"provider": "llamacpp",  "model": "local", "endpoint": "http://127.0.0.1:8080"}
        {"provider": "anthropic", "model": "claude-sonnet-4-6"}
    """
    # ADR 0146: il provider locale predefinito è llama.cpp.
    p = spec.get("provider", "llamacpp")
    _monitor.require_model_mode(provider_mode(p))
    # `endpoint` and `base_url` are aliases — tiers are abstract bindings and a
    # user config may use either name for the local server URL.
    endpoint = spec.get("endpoint") or spec.get("base_url")
    if p == "llamacpp":
        # model is optional: a llama-server serves whatever GGUF it loaded, so
        # an unset/placeholder name is fine (no specific model required).
        return LlamaCppProvider(
            model=spec.get("model") or "local",
            endpoint=endpoint or "http://127.0.0.1:8080",
            id_slot=metnos_llamacpp_slot_id(spec.get("id_slot")),
        )
    elif p == "anthropic":
        from virt.api_keys import key_from_spec

        model = spec.get("model")
        if not model:
            raise ValueError(
                "anthropic provider requires an explicit model; resolve it "
                "through llm_router tier configuration")
        return AnthropicProvider(
            model=model,
            api_key=key_from_spec(spec),
            endpoint=endpoint,
        )
    elif p == "openai":
        from virt.api_keys import key_from_spec

        return OpenAIProvider(
            model=spec.get("model", "gpt-4.1"),
            api_key=key_from_spec(spec),
            endpoint=endpoint,
        )
    elif p == "stub":
        return StubProvider(scripted_response=spec.get("response", "OK"))
    raise ValueError(f"unknown provider: {p}")
