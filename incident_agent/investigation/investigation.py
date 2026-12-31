"""Lead investigation loop, bounded subagents, and verifier.

Live runs, offline runs, and FreezeReplay replay follow the same path. The usual evidence is
collected before the first model call. Findings are stored in hypothesis order, so handles
never depend on timing.
"""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Mapping, Optional

from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.trace import SpanKind

from incident_agent.investigation.answers import Answers, active_session
from incident_agent.investigation.budget import BudgetExceeded, BudgetTracker
from incident_agent.investigation.diagnosis import (
    FINDING_TOOL,
    answered_handles,
    cited_handles,
    claims_no_fault,
    confidence_from,
    diagnosis_text,
    names_no_fault,
    parse_diagnosis,
    unread_checks,
    usable_text,
)
from incident_agent.investigation.environment import UNTRUSTED_RULE, VERIFIER_TOOLS, Environment, environment_of
from incident_agent.investigation.llm import MissingCredentials, ModelDeadline, ProviderFailed
from incident_agent.investigation.spans import model_name, model_provider, record_refusal, record_reply, record_result, start_chat, tool_span
from incident_agent.investigation.verifier import verify_diagnosis
from incident_agent.shared.config import compaction_chars, compute_cost
from incident_agent.shared.system import SETTING, ConfigurationError, KnownAlert, System, load_object, load_system
from incident_agent.shared.tracing import attached_context, current_trace_context
from incident_agent.storage.store import MemoryStore, Store
from incident_agent.tools.base import MutationRejected, ToolError
from incident_agent.tools.evidence import page, summarize
from incident_agent.tools.registry import RunTools

SERVICE_NAME = "incident-investigation-agent"
ROLES = ("assess", "subagent", "lead", "verifier")
LEAD_RECHECK_TURNS = 2
# Calls kept back from evidence collection: two for the diagnosis and four for the verifier.
CONCLUSION_CALLS = 6

ASSESS_SYSTEM = (
    "You write the initial assessment of an alert. Read the evidence, "
    "then state in two or three complete sentences what is abnormal." + UNTRUSTED_RULE
)
SUBAGENT_SYSTEM = (
    "You test one competing hypothesis against the evidence you are given. You have no tools. "
    "Report in one to three complete sentences whether the evidence supports it, and name any "
    "evidence that is missing. Cite evidence handles, such as ev-1." + UNTRUSTED_RULE
)
RECHECK_PROMPT = "The verifier found that the evidence contradicts this diagnosis. Check the evidence again."

FOLLOW_UP_PROMPT = (
    "New evidence follows about the object you named and what it depends on. Check your diagnosis against it. Is the "
    "failure still happening, or is it an old error, such as one from startup? Does it start at this object, or at "
    "something this object depends on? If this object works, or only suffers, look further and name the object where the "
    "failure starts."
)
# Diagnoses that are checked against new lookups before the verifier sees one.
MAX_FOLLOW_UPS = 2

NO_FAULT_PROMPT = (
    "The task states that there is a fault, so this is not an answer. Healthy objects do not rule out a fault in what "
    "connects, configures, or limits them. Read what you have not read yet, then name the object at fault."
)

# Offered only after the alert cleared, so an alert that still fires never gets the easy answer.
NO_FAULT_OFFER = (
    " The alert has cleared since it fired. If the evidence shows that nothing is wrong and nothing explains the alert, "
    'set "service" to "none", use the category unknown if there is one, and cite the metrics, logs, and recent changes '
    "that show it. Do not choose this because evidence is missing or unclear."
)
MISSING_DIAGNOSIS_REASON = "diagnosis missing"
NO_CITATION_REASON = "the diagnosis cites no stored evidence"
FAILED_LOOKUPS_REASON = "the diagnosis cites only lookups that failed"
STILL_FIRING_REASON = "nothing was found at fault, but the alert still fires"


class InvestigationRuntime:
    def __init__(
        self,
        task: dict[str, Any],
        llm: Optional[Any] = None,
        tool_runner: Optional[Callable[[dict[str, Any]], Any]] = None,
        store: Optional[Store] = None,
        investigation_id: Optional[str] = None,
        fail_sources: Optional[set[str]] = None,
        replay: Optional[bool] = None,
        offline: bool = False,
        environment: Optional[Environment] = None,
        connections: Optional[Mapping[str, Any]] = None,
        still_owned: Optional[Callable[[], None]] = None,
        system: Optional[System] = None,
    ) -> None:
        self.system = system or load_system()
        # Raises when another worker owns this investigation. Runs before each model and tool call.
        self.still_owned = still_owned or (lambda: None)
        self.environment = environment or environment_of(self.system)
        self.task = task
        self.service = str(task.get("service") or "unknown")
        # While FreezeReplay replays, its session answers every model and tool call. `replay=False` ignores it.
        self.session = None if replay is False else active_session()
        self.replay = self.session is not None if replay is None else replay
        self.offline = offline or llm is None
        self.models = llm if llm is not None else offline_models(task, self.system)
        self.tool_runner = tool_runner
        self.store = store or MemoryStore(system=self.system)
        self.investigation_id = investigation_id or f"local-{task.get('id')}"
        row = self.store.get_investigation(self.investigation_id) or self.store.ensure_investigation(
            self.investigation_id, self.service
        )
        self.tools = RunTools(
            self.environment.loaded,
            store=self.store,
            investigation_id=self.investigation_id,
            system=self.system,
            known_services=self.environment.services,
            offline=self.offline,
            fail_sources=fail_sources or (),
            connections=self.system.connections if connections is None else connections,
        )
        self.budget = BudgetTracker(self.store, row, self.replay)
        self.answers = Answers(self.session, self.replay, self.budget, self._before_request)
        self.last_progress = self.budget.started
        self.degraded: list[str] = []
        self.failure: Optional[Exception] = None
        # The lead's latest diagnosis. It stays readable when a budget ends the verifier.
        self.proposed: Optional[dict[str, Any]] = None
        # Object at fault -> the handles that were read about it after it was named.
        self.followed: dict[str, list[str]] = {}
        self.objection = ""
        self._last_span_start = 0
        self._tracer = trace.get_tracer("incident.investigation.agent")

    @property
    def tokens(self) -> int:
        return self.budget.tokens

    @property
    def cost(self) -> float:
        return self.budget.cost

    @property
    def calls(self) -> int:
        return self.budget.calls

    # Run and outcome -----------------------------------------------------------

    def run(self) -> str:
        self._tracer = trace.get_tracer("incident.investigation.agent")
        prior = None
        if not self.replay:
            prior = (self.store.get_investigation(self.investigation_id) or {}).get("trace_context")
        with attached_context(prior if isinstance(prior, dict) else None):
            return self._run_with_span(bool(prior))

    def _run_with_span(self, continued: bool) -> str:
        with self._tracer.start_as_current_span(
            "invoke_agent incident-investigation", kind=SpanKind.INTERNAL
        ) as span:
            span.set_attribute("gen_ai.operation.name", "invoke_agent")
            span.set_attribute("gen_ai.agent.name", "incident-investigation")
            span.set_attribute("gen_ai.provider.name", model_provider(self._model("lead")))
            span.set_attribute("freezereplay.task.id", str(self.task.get("id")))
            span.set_attribute("freezereplay.task.prompt", self.task.get("prompt") or "")
            if not self.replay:
                span.set_attribute("freezereplay.investigation.id", self.investigation_id)
                if not continued:
                    stored = current_trace_context()
                    if stored:
                        self.store.update_investigation(self.investigation_id, trace_context=stored)
            try:
                self._ensure_credentials()
                answer = self._investigate()
            except (MissingCredentials, ProviderFailed) as exc:
                self.failure = exc
                answer = self._stop("provider_failed", str(exc), provider_error=str(exc))
            except BudgetExceeded as exc:
                answer = self._stop("budget_stopped", str(exc), outcome_reason=str(exc))
            span.set_attribute("freezereplay.final_answer", answer)
            return answer

    def _stop(self, status: str, reason: str, **fields: Any) -> str:
        self.store.update_investigation(self.investigation_id, status=status, **fields)
        self._notify("diagnosis", {"status": status, "reason": reason})
        return f"{status}: {reason}"

    def _ensure_credentials(self) -> None:
        if self.replay:
            return
        for role in ROLES:
            ensure = getattr(self._model(role), "ensure_credentials", None)
            if callable(ensure):
                ensure()

    def _announce_live_start(self) -> None:
        if self.environment.on_live_start and not self.replay and not self.offline:
            self.environment.on_live_start(self._tracer, self.service)

    def _model(self, role: str) -> Any:
        for_role = getattr(self.models, "for_role", None)
        return for_role(role) if callable(for_role) else self.models

    def _notify(self, kind: str, body: dict[str, Any]) -> None:
        self.store.enqueue_notification(
            self.investigation_id,
            kind,
            {"investigation_id": self.investigation_id, "service": self.service, **body},
        )

    # Phases --------------------------------------------------------------------

    def _investigate(self) -> str:
        prompt = self.task.get("prompt") or f"Investigate the alert on {self.service}."
        self.store.update_investigation(self.investigation_id, status="assessing")
        self._announce_live_start()
        with self._phase("evidence"):
            evidence = self._collect_evidence()
        with self._phase("assess"):
            assessment = self._assess(prompt, evidence)
        self.store.update_investigation(self.investigation_id, status="investigating")
        with self._phase("subagent"):
            findings = self._run_subagents(evidence)
        # Compaction restarts from the short opening, which holds no full results.
        opening = self._lead_opening(prompt, assessment, findings)
        first = self._lead_opening(prompt, assessment, findings, ask_lookups=bool(evidence))
        messages = [
            {"role": "system", "content": self.environment.lead_system},
            _evidence_message(evidence),
            {"role": "user", "content": first},
        ]
        with self._phase("lead"):
            detail = self._lead(messages, opening, self.environment.lead_turns)
        self._progress(force=True)
        with self._phase("verifier"):
            verdict, fetched = self._verify(detail)
        affordable = self.tokens < self.budget.limits["token_cap"] and self.budget.calls_left() > CONCLUSION_CALLS
        if verdict == "contradicted" and affordable:
            objection = f" It says: {self.objection}" if self.objection else ""
            messages.append({"role": "user", "content": RECHECK_PROMPT + objection})
            with self._phase("lead"):
                detail = self._lead(messages, opening, LEAD_RECHECK_TURNS) or detail
            with self._phase("verifier"):
                verdict, fetched = self._verify(detail)
        return self._record(detail, verdict, fetched)

    def _collect_evidence(self) -> str:
        """Run the lookups that every investigation needs, so no model call has to ask for them."""
        return self._look(lambda look: self.environment.first_lookups(look, self.task, self.service), "evidence")[0]

    def _look(self, lookups: Callable[[Any], None], prefix: str) -> tuple[str, list[str]]:
        """Run lookups that no model asked for. Returns them as text, and their handles."""
        rows: list[dict[str, Any]] = []

        def look(name: str, /, **arguments: Any) -> dict[str, Any]:
            self._check_budget()
            call = {"id": f"{prefix}_{len(rows) + 1}", "name": name, "arguments": arguments}
            result = self._call_tool(name, call, None)
            handle = self._store_evidence(name, arguments, result)
            rows.append({"handle": handle, "tool": name, "arguments": arguments, **page(result)})
            return result

        lookups(look)
        text = "\n".join(json.dumps(row, sort_keys=True, default=str) for row in rows)
        return text, [row["handle"] for row in rows]

    def _assess(self, prompt: str, evidence: str) -> str:
        deadline = self.budget.assess_deadline()
        messages = [
            {"role": "system", "content": ASSESS_SYSTEM},
            _evidence_message(evidence),
            {"role": "user", "content": prompt},
        ]
        try:
            text = usable_text(self._chat(messages, "assess", use_tools=False, deadline=deadline))
        except ModelDeadline as exc:
            raise BudgetExceeded(self.budget.assess_cap_reason()) from exc
        body: dict[str, Any] = {"status": "assessing", "text": text or "No usable assessment was returned."}
        if deadline is not None and time.monotonic() > deadline:
            body["late"] = True
        self._notify("initial_assessment", body)
        return text

    def _run_subagents(self, evidence: str) -> list[str]:
        """Test each hypothesis with one model call. An unusable reply is not asked for again."""
        cap = max(1, int(self.budget.limits["subagent_cap"]))
        statements = self.environment.hypotheses(self.service)[:cap]
        stored = [row["id"] for row in self.store.list_evidence(self.investigation_id)]
        conversations = [
            [
                {"role": "system", "content": SUBAGENT_SYSTEM},
                _evidence_message(evidence),
                {"role": "user", "content": statement},
            ]
            for statement in statements
        ]
        findings = [usable_text(reply) for reply in self._subagent_replies(conversations)]
        for statement, finding in zip(statements, findings, strict=True):
            self.store.add_hypothesis(
                self.investigation_id, statement, "tested" if finding else "no finding", stored
            )
            if finding:
                self._store_evidence(FINDING_TOOL, {"hypothesis": statement}, {"finding": finding})
        return [finding for finding in findings if finding]

    def _lead(self, messages: list[dict[str, Any]], opening: str, max_turns: int) -> Optional[dict[str, Any]]:
        """Collect evidence, then read the diagnosis only from a no-tools turn."""
        self._collect(messages, opening, max_turns)
        detail = self._ask_diagnosis(messages, opening)
        if detail and self.environment.fault_is_given and names_no_fault(detail):
            detail = None
            if self.budget.calls_left() > CONCLUSION_CALLS:
                messages.append({"role": "user", "content": NO_FAULT_PROMPT})
                self._collect(messages, opening, LEAD_RECHECK_TURNS)
                detail = self._ask_diagnosis(messages, opening)
                if detail and names_no_fault(detail):
                    detail = None
        if detail:
            self.proposed = detail
            detail = self.proposed = self._follow_up(messages, opening, detail)
        return detail

    def _follow_up(self, messages: list[dict[str, Any]], opening: str, detail: dict[str, Any]) -> dict[str, Any]:
        """Read what the diagnosis names and let the lead correct itself. The code decides what is read."""
        if self.environment.follow_up is None:
            return detail
        for _ in range(MAX_FOLLOW_UPS):
            if names_no_fault(detail) or _object(detail) in self.followed:
                return detail
            text = self._read_about(detail)
            if self.budget.calls_left() <= CONCLUSION_CALLS:
                return detail
            messages.append({"role": "user", "content": f"{FOLLOW_UP_PROMPT}\n\nEvidence:\n{text}"})
            self._collect(messages, opening, LEAD_RECHECK_TURNS)
            corrected = self._ask_diagnosis(messages, opening)
            if corrected and self.environment.fault_is_given and names_no_fault(corrected) and self.budget.calls_left() > CONCLUSION_CALLS:
                messages.append({"role": "user", "content": NO_FAULT_PROMPT})
                corrected = self._ask_diagnosis(messages, opening)
            if corrected is None or (self.environment.fault_is_given and names_no_fault(corrected)):
                # Doubt about the named object is no reason to name nothing.
                return detail
            detail = self.proposed = corrected
        if not names_no_fault(detail) and _object(detail) not in self.followed:
            self._read_about(detail)
        return detail

    def _read_about(self, detail: dict[str, Any]) -> str:
        follow_up = self.environment.follow_up
        assert follow_up is not None
        evidence = self.store.list_evidence(self.investigation_id)
        text, handles = self._look(lambda look: follow_up(look, self.task, detail, evidence), f"follow_{len(self.followed) + 1}")
        self.followed[_object(detail)] = handles
        return text

    def _collect(self, messages: list[dict[str, Any]], opening: str, max_turns: int) -> None:
        for _ in range(max_turns):
            if self.budget.calls_left() <= CONCLUSION_CALLS:
                break
            self._compact(messages, opening)
            reply = self._chat(messages, "lead")
            if not reply.get("tool_calls"):
                break
            self._run_tools(messages, reply)

    def _ask_diagnosis(self, messages: list[dict[str, Any]], opening: str) -> Optional[dict[str, Any]]:
        self._compact(messages, opening)
        offer = "" if self._no_fault_blocked() else NO_FAULT_OFFER
        for request in (self.environment.diagnosis_prompt, self.environment.diagnosis_reprompt):
            messages.append({"role": "user", "content": request + offer})
            reply = self._chat(messages, "lead", use_tools=False)
            namespaces_of = self._namespaces_of if self.environment.namespaces_read else None
            detail = parse_diagnosis(reply, self.environment.cause_categories, namespaces_of)
            if detail:
                return detail
        return None

    def _namespaces_of(self, service: str) -> set[str]:
        assert self.environment.namespaces_read is not None
        return self.environment.namespaces_read(service, self.store.list_evidence(self.investigation_id))

    def _no_fault_blocked(self) -> str:
        """Why "nothing is wrong" cannot be an answer now, or an empty string."""
        if self.environment.fault_is_given:
            return "the task states that there is a fault"
        if (self.store.get_investigation(self.investigation_id) or {}).get("alert_state") != "resolved":
            return STILL_FIRING_REASON
        if self.degraded:
            return f"nothing was found at fault, but a source did not answer: {', '.join(sorted(set(self.degraded)))}"
        return ""

    def _lead_opening(self, prompt: str, assessment: str, findings: list[str], ask_lookups: bool = False) -> str:
        parts = [f"Alert: {prompt}", f"Initial assessment: {assessment or 'none'}"]
        parts.append("Subagent findings:\n" + ("\n".join(f"- {text}" for text in findings) or "- none"))
        if ask_lookups:
            parts.append("Request every further lookup you need now, in one turn. If this is enough, say so.")
        return "\n\n".join(parts)

    def _evidence_lines(self) -> str:
        rows = self.store.list_evidence(self.investigation_id)
        return "\n".join(f"- {row['id']} {row['tool_name']}: {row['summary']}" for row in rows) or "- none"

    def _compact(self, messages: list[dict[str, Any]], opening: str) -> None:
        """Shrink a long context. The alert, assessment, findings, and every summary stay."""
        limit = compaction_chars(self.environment.compaction_chars)
        if len(json.dumps(messages, default=str)) <= limit:
            return
        latest: list[dict[str, Any]] = []
        for message in reversed(messages):
            if message.get("role") != "tool":
                break
            latest.insert(0, message["content"])
        text = opening + "\n\nEarlier turns were compacted. All stored evidence:\n" + self._evidence_lines()
        if latest:
            text += "\n\nLatest tool results:\n" + json.dumps(latest, sort_keys=True, default=str)
        messages[:] = [messages[0], {"role": "user", "content": text}]

    # Verifier --------------------------------------------------------------------

    def _verify(self, detail: Optional[dict[str, Any]]) -> tuple[str, set[str]]:
        """Return the verdict and the handles that the verifier read."""
        if detail is None:
            return "unresolved", set()
        self.store.update_investigation(self.investigation_id, status="verifying")
        verdict, fetched, self.objection = verify_diagnosis(
            detail,
            evidence=self.store.list_evidence(self.investigation_id),
            followed=self.followed.get(_object(detail), []),
            checks=self.environment.verifier_checks,
            chat=lambda messages: self._chat(messages, "verifier"),
            run_tools=lambda messages, reply, frozen: self._run_tools(messages, reply, frozen=frozen),
            calls_left=self.budget.calls_left,
        )
        return verdict, fetched

    def _record(self, detail: Optional[dict[str, Any]], verdict: str, fetched: set[str]) -> str:
        evidence = self.store.list_evidence(self.investigation_id)
        cited = cited_handles(detail, [row["id"] for row in evidence])
        reason = ""
        if detail is None:
            reason = MISSING_DIAGNOSIS_REASON
        elif not cited:
            reason = NO_CITATION_REASON
        elif not answered_handles(cited, evidence):
            reason = FAILED_LOOKUPS_REASON
        elif verdict == "unresolved" and self.budget.calls_left() < 1:
            reason = f"{self.budget.call_cap_reason()} was reached before the verifier decided"
        elif verdict != "supported":
            reason = f"the verifier returned {verdict}" + (f": {self.objection}" if self.objection else "")
        elif claims_no_fault(detail):
            reason = self._no_fault_blocked()
            unread = unread_checks(self.environment.no_fault_checks, fetched & set(cited), evidence, self.service)
            if not reason and unread:
                reason = f"nothing was found at fault, but the verifier did not confirm {', '.join(unread)}"
        if reason and verdict == "supported":
            verdict = "unresolved"
        confidence, facts = confidence_from(cited, fetched, evidence, self.degraded)
        status = "unresolved"
        if verdict == "supported":
            status = "no_fault" if detail and claims_no_fault(detail) else "diagnosed"
        text = diagnosis_text(detail, self.degraded) if detail else ""
        self.store.update_investigation(
            self.investigation_id,
            status=status,
            verdict=verdict,
            diagnosis=text,
            diagnosis_detail={**detail, "evidence": cited} if detail else None,
            confidence=confidence,
            confidence_facts=facts,
            cited_handles=cited,
            provider_error="",
            outcome_reason=reason or None,
        )
        body = {
            "status": status,
            "verdict": verdict,
            "diagnosis": text,
            "handles": cited,
            "confidence": confidence,
        }
        self._notify("diagnosis", {**body, "reason": reason} if reason else body)
        return text or f"Investigation ended with verdict {verdict}: {reason}."

    # Model turns -------------------------------------------------------------------

    def _chat(
        self,
        messages: list[dict[str, Any]],
        role: str,
        use_tools: bool = True,
        deadline: Optional[float] = None,
    ) -> dict[str, Any]:
        self._check_budget()
        return self._finish_chat(self._start_chat_span(role, messages), messages, role, use_tools, deadline)

    def _subagent_replies(self, conversations: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
        """One model turn for each hypothesis, in hypothesis order. Live calls overlap."""
        if self.replay:
            return [self._chat(messages, "subagent", use_tools=False) for messages in conversations]
        if not conversations:
            return []
        self._check_budget()
        spans: list[Any] = []
        parent = otel_context.get_current()

        def call(messages: list[dict[str, Any]], span: Any) -> dict[str, Any]:
            token = otel_context.attach(parent)
            try:
                return self._finish_chat(span, messages, "subagent", False, None)
            finally:
                otel_context.detach(token)

        try:
            for messages in conversations:
                spans.append(self._start_chat_span("subagent", messages))
            with ThreadPoolExecutor(max_workers=len(conversations)) as pool:
                futures = [pool.submit(call, messages, span) for messages, span in zip(conversations, spans, strict=True)]
        finally:
            # A finished chat ended its own span. A call that failed earlier or never ran did not.
            for span in spans:
                if span.is_recording():
                    span.end()
        return [future.result() for future in futures]

    def _start_chat_span(self, role: str, messages: list[dict[str, Any]]) -> Any:
        # Clock ticks can repeat. Distinct start times keep parallel chats in a fixed order.
        self._last_span_start = max(time.time_ns(), self._last_span_start + 1000)
        return start_chat(self._tracer, self._model(role), messages, self._last_span_start)

    def _finish_chat(
        self,
        span: Any,
        messages: list[dict[str, Any]],
        role: str,
        use_tools: bool,
        deadline: Optional[float],
    ) -> dict[str, Any]:
        model = self._model(role)
        with trace.use_span(span, end_on_exit=True):
            if not self.answers.reports_requests(model):
                self._before_request()
            response = self.answers.reply(model, messages, use_tools, deadline)
            usage = response.get("usage") or {}
            incoming = int(usage.get("input_tokens") or 0)
            outgoing = int(usage.get("output_tokens") or 0)
            cost = compute_cost(incoming, outgoing)
            self.budget.add_usage(incoming + outgoing, cost)
            reply = response["message"]
            record_reply(span, reply, incoming, outgoing)
            self.store.add_llm_turn(
                self.investigation_id,
                role,
                model_provider(model),
                model_name(model),
                incoming,
                outgoing,
                cost,
            )
        messages.append(reply)
        return reply

    def _before_request(self) -> None:
        self.still_owned()
        self.budget.take_call()

    def _check_budget(self) -> None:
        self.still_owned()
        self.budget.check()
        if not self.replay:
            self._progress()

    # Tool turns ----------------------------------------------------------------------

    def _run_tools(
        self,
        messages: list[dict[str, Any]],
        reply: dict[str, Any],
        frozen: Optional[set[str]] = None,
    ) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """Run each requested tool and append what the model may read of its result."""
        results = []
        for call in reply.get("tool_calls") or []:
            self._check_budget()
            name = str(call.get("name") or "").strip()
            result = self._call_tool(name, call, frozen)
            if name == "get_evidence" or result.get("refused"):
                # A lookup or a refused call is not new evidence.
                content = result
            else:
                handle = self._store_evidence(name, call.get("arguments") or {}, result)
                content = {"handle": handle, **page(result)}
            messages.append({"role": "tool", "tool_call_id": call.get("id"), "name": name, "content": content})
            results.append((call, result))
        return results

    def _call_tool(self, name: str, call: dict[str, Any], frozen: Optional[set[str]]) -> dict[str, Any]:
        """Every request gets its own span, including a refused one."""
        arguments = call.get("arguments") or {}
        with tool_span(self._tracer, name, call.get("id") or "", arguments) as span:
            try:
                self._require_allowed(name, arguments, frozen)
                result = self.answers.tool_result({**call, "name": name, "arguments": arguments}, self.tool_runner or self.tools.run)
            except (MutationRejected, ToolError) as exc:
                record_refusal(span, str(exc))
                allowed = self.environment.read_only_tools if frozen is None else VERIFIER_TOOLS
                result = {"refused": True, "error": str(exc), "tool": name, "allowed_tools": list(allowed)}
                self.answers.skip_recorded(name, arguments)
            if not isinstance(result, dict):
                result = {"value": result}
            self._track_source(name, result)
            record_result(span, result)
            return result

    def _require_allowed(self, name: str, arguments: Any, frozen: Optional[set[str]]) -> None:
        if name not in self.environment.read_only_tools:
            raise MutationRejected(f"investigation identity cannot run {name}")
        if frozen is None:
            return
        if name not in VERIFIER_TOOLS:
            raise MutationRejected("verifier may only call get_evidence")
        handle = arguments.get("handle") if isinstance(arguments, dict) else None
        if handle not in frozen:
            raise ToolError(f"handle {handle or '(missing)'} is not in the frozen pack")

    def _track_source(self, name: str, result: dict[str, Any]) -> None:
        source = self.environment.sources.get(name)
        if source is None or result.get("refused"):
            return
        if result.get("degraded") and source not in self.degraded:
            self.degraded.append(source)
        elif not result.get("degraded") and source in self.degraded:
            self.degraded.remove(source)

    def _store_evidence(self, name: str, arguments: Any, result: dict[str, Any]) -> str:
        row = self.store.add_evidence(self.investigation_id, name, arguments, result, summarize(result))
        return row["id"]

    # Progress and tracing --------------------------------------------------------------

    def _progress(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self.last_progress < self.budget.limits["progress_seconds"]:
            return
        self.last_progress = now
        handles = [row["id"] for row in self.store.list_evidence(self.investigation_id)]
        self._notify(
            "progress",
            {"status": "investigating", "handles": handles, "tokens": self.tokens, "cost": self.cost},
        )

    def _phase(self, phase: str) -> Any:
        return self._tracer.start_as_current_span(f"phase {phase}", kind=SpanKind.INTERNAL)


def offline_models(task: dict[str, Any], system: System) -> Any:
    """The scripted models that the system names. A live run never loads them."""
    require_scripted_model(system)
    return load_object(system.scripted_model, "scripted_model")(task)


def require_scripted_model(system: System) -> None:
    if not system.scripted_model:
        raise ConfigurationError(
            f"LIVE_INVESTIGATION is off, and {SETTING} names no scripted model for system {system.name}. "
            f"Set LIVE_INVESTIGATION=1, or a system with a scripted model."
        )


def _evidence_message(evidence: str) -> dict[str, Any]:
    """Shared survey evidence as its own user message so FreezeReplay deduplicates it."""
    return {"role": "user", "content": f"Evidence:\n{evidence}"}


def _object(detail: dict[str, Any]) -> str:
    """The object at fault, with its namespace when it has one."""
    return "/".join(part for part in (detail.get("namespace"), detail["service"]) if part)


# Tasks ------------------------------------------------------------------------------------


def alert_task(alert: KnownAlert) -> dict[str, str]:
    prompt = f"{alert.service} alert {alert.alert_name}. Metric {alert.metric} breached threshold {alert.threshold}."
    return {"id": alert.task_id, "prompt": prompt, "service": alert.service}


def local_task(task_id: str, system: Optional[System] = None) -> dict[str, str]:
    """The prepared task of a known alert."""
    for alert in (system or load_system()).known_alerts.values():
        if alert.task_id == task_id:
            return alert_task(alert)
    raise KeyError(f"unknown incident task {task_id}")
