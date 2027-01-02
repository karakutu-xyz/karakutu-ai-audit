"""Seven-node LangGraph audit, with explicit evidence and model-call provenance."""
import time
import asyncio
import json
from types import SimpleNamespace
from typing import Any, TypedDict
from urllib.parse import urlsplit, urlunsplit

from langgraph.graph import StateGraph, START, END
from langgraph.errors import NodeCancelledError
from langsmith import tracing_context
from openai import AsyncOpenAI

from audit import evidence, step_inputs
from audit.config import MODEL_STEPS
from audit.domain import (
    AuditRequest, AuditResponse, StageResult, StageName, StageOutcome, AuditFlag, Verdict,
)
from audit.model import trace
from audit.jsonsafe import json_safe
from audit.clients.karakutu import KarakutuClient
from audit.clients.concepts import ConceptCatalog
from audit.search.base import SearchResult
from audit.search.searxng import Search  # noqa: F401 — compatibility export
from audit.search.factory import create_search
from audit.search.pacing import run_failures, run_search_budget
from audit import network_logging  # noqa: F401 — install safe client diagnostics
from audit.workflow import (
    archive_search, classification, similarity, relevance,
    related_removals, sentences, source, web_search, pipeline,
)
from audit.workflow.agents import build_stage_agents
from audit.search.fetch import normalize_url

NAMES = [
    'classification', 'similarity', 'archive_search', 'relevance',
    'related_removals', 'source', 'web_search',
]

class State(TypedDict, total=False):
    request: Any
    callback: Any
    agents: Any
    steps: list
    stage_results: list
    flags: list
    classification: Any
    archive_note: str
    similarity: Any
    relevance: Any
    related: Any
    source: Any
    web: Any
    stopped: Any
    response: Any
    failure: Any
    short_circuit: Any
    low_interest: Any


def usable_reply(call):
    """True when a recorded model reply parsed and answered at least one requested field."""
    parsed = call['parsed_output']
    if call['error_type'] is not None or parsed is None:
        return False
    if isinstance(parsed, str):
        return True
    # Fields with defaults also accept `{}` or an unrelated object: read what was sent.
    sent = json.loads(call['raw_completion']['choices'][0]['message']['content'])
    return not parsed.keys().isdisjoint(sent)


def model_gave_nothing(state):
    """True when the run called the model and no reply was usable."""
    # Related removals asks for plain text, so only that step can tell a usable reply.
    rejected = getattr(state.get('related'), 'model_failed', False)
    usable = [usable_reply(call) and not (rejected and step['name'] == 'related_removals')
              for step in state['steps'] for call in step['model_calls']]
    return bool(usable) and not any(usable)


def flag_sentences(state):
    """What the source and related-removals steps confirmed; empty without a flag."""
    text, flags = '', state['flags']
    if AuditFlag.SOURCE_DEAD in flags:
        src = state['source']
        who = f' ({src.source_name})' if src.source_name else ''
        text += f" RED FLAG (SOURCE_DEAD): the source this article itself credits{who}, {src.dead_source.url}, answers {src.dead_source.reason.replace('cited source — ', '')} — the origin copy of the story is gone too. This is a pointer for a human reviewer, not a finding of censorship."
    if AuditFlag.RELATED_REMOVALS in flags:
        text += ' ' + related_removals.describe(state['related'])
        if state['related'].kept_in_scope:
            text += f" On its own the public-interest screen judged this article out of scope ({state['relevance'].reasoning}); the pattern of related removals kept it in the audit."
    return text


def safe_endpoint(value):
    """Expose endpoint identity without credentials, query parameters or fragments."""
    if not value:
        return ""
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        port = f":{parts.port}" if parts.port else ""
        return urlunsplit((parts.scheme, host + port, parts.path, "", ""))
    except ValueError:
        return "invalid endpoint"


def dump(value):
    if hasattr(value, 'model_dump'):
        return dump(value.model_dump(mode='json'))
    if isinstance(value, list):
        return [dump(x) for x in value]
    if isinstance(value, dict):
        return {k: dump(v) for k, v in value.items()}
    return json_safe(value)




def capture_fetch(fn, kind):
    async def wrapped(*args, **kwargs):
        event = {'type':kind, 'input':dump(evidence.fetch_input(args, kwargs, kind)), 'output':None, 'error_type':None}
        events = trace.get()
        if events is not None:
            events.append(event)
        try:
            result = await fn(*args, **kwargs)
            try:
                event['output'] = evidence.fetch_output(dump(result))
            except Exception as exc:  # noqa: BLE001 — recording never changes the fetch
                event['output'] = {'record_error': type(exc).__name__}
            return result
        except Exception as exc:
            event['error_type'] = type(exc).__name__
            raise
    return wrapped

# Each module imported these functions directly; wrap those references once, preserving the SSRF gate.
for _module in (similarity, source, web_search):
    _module.fetch_candidates = capture_fetch(_module.fetch_candidates, 'fetch_candidates')
source.probe_removed_url = capture_fetch(source.probe_removed_url, 'probe_removed_url')


class AuditEngine:
    def __init__(self, config: dict, *, client: AsyncOpenAI | None = None,
                 search_store=None):
        self.config = dict(config)
        self.synthetic = not bool(config.get('model_enabled', False))
        self.model_pending = not self.synthetic and config.get('model_name', 'auto') == 'auto'
        self.model = None
        self.client = client
        self.fallback_models = set()
        self.archive = KarakutuClient(config.get('archive_base_url', ''), wallet_path=config.get('archive_wallet_path', ''), wallet_json=config.get('archive_wallet_json', ''))
        self.catalog = None
        provider = config.get('search_provider', 'disabled')
        self.search = create_search(config, store=search_store)
        self.public_config = {'record_full_evidence': config.get('record_full_evidence', False),
                              'relevance_close_cutoff':config.get('relevance_close_cutoff', 0.90),
                              'model_enabled':not self.synthetic, 'model_base_url':safe_endpoint(config.get('model_base_url', '')),
                              'model_provider':config.get('model_provider', 'lmstudio'),
                              'response_format':config.get('response_format', 'json_schema'),
                              'model_steps':{step: config.get('model_name_' + step) or None for step in MODEL_STEPS},
                              'model_name':config.get('model_name', 'auto'), 'model_timeout':config.get('model_timeout', 120),
                              'max_tokens':config.get('max_tokens', 1024), 'temperature':config.get('temperature', 0),
                              'thinking_control':config.get('thinking_control', 'none'), 'search_provider':provider,
                              **{key: config.get(key, default) for key, default in (
                                  ('search_min_interval_seconds', 1.1),
                                  ('search_breaker_threshold', 3),
                                  ('search_breaker_cooldown_seconds', 900),
                                  ('search_monthly_cap', 1000))},
                              'staan_api_url':safe_endpoint(config.get('staan_api_url', '')),
                              'searxng_url':safe_endpoint(config.get('searxng_url', '')), 'archive_base_url':safe_endpoint(config.get('archive_base_url', '')),
                              'archive_authenticated':bool(config.get('archive_wallet_path') or config.get('archive_wallet_json'))}
        graph = StateGraph(State)
        for name in NAMES:
            graph.add_node(name, self._node(name))
        graph.add_node('skip_remaining', self._skip_remaining)
        graph.add_edge(START, NAMES[0])
        for a, b in zip(NAMES, NAMES[1:]):
            graph.add_conditional_edges(a, lambda state, next_node=b: 'skip_remaining' if state.get('stopped') else next_node, ['skip_remaining', b])
        graph.add_edge('skip_remaining', END)
        graph.add_edge(NAMES[-1], END)
        self.graph = graph.compile()

    async def start(self):
        await self.discover()
        if self.archive.enabled:
            topics = await self.archive.list_concepts('iptc_mediatopic')
            genres = await self.archive.list_concepts('iptc_genre') if topics else []
            if topics and genres:
                self.catalog = ConceptCatalog(topics, genres)

    async def discover(self) -> bool:
        """Resolve the model independently of archive startup; retry auto later if unavailable."""
        if not self.synthetic:
            self.client = self.client or AsyncOpenAI(base_url=self.config.get('model_base_url') or 'http://localhost:1234/v1', api_key=self.config.get('model_api_key') or 'not-needed', timeout=self.config.get('model_timeout', 120), max_retries=0)
            name = self.config.get('model_name', 'auto')
            if name == 'auto':
                candidates, error = await self.available_models()
                if error or not candidates:
                    self.model_pending = True
                    return False
                name = candidates[0]
            self.model = self.model_descriptor(name)
            self.public_config['model_name'] = name
            self.models = {step: self.model_descriptor(self.public_config['model_steps'][step] or name) for step in MODEL_STEPS}
            self.agents = build_stage_agents(self.models)
        self.model_pending = False
        return True

    def model_descriptor(self, name, *, provider=None, response_format=None):
        return SimpleNamespace(client=self.client, name=name,
            max_tokens=self.config.get('max_tokens', 1024),
            temperature=self.config.get('temperature', 0),
            thinking_control=self.config.get('thinking_control', 'none'),
            provider=provider or self.public_config['model_provider'],
            response_format=response_format or self.public_config['response_format'],
            fallback_models=self.fallback_models)

    async def available_models(self):
        if self.synthetic or self.client is None:
            return [], None
        try:
            models = await self.client.models.list(timeout=10)
            return [item.id for item in models.data if not any(
                term in item.id.lower() for term in ('embed', 'rerank'))], None
        except Exception:
            return [], 'models_unavailable'

    async def close(self):
        if self.client:
            await self.client.close()
        await self.archive.close()

    async def _skip_remaining(self, state):
        # Emit a durable record for each unvisited stage, in contract order.
        current = dict(state)
        for name in NAMES[len(state['steps']):]:
            current.update(await self._node(name)(current))
        return {'steps':current['steps'], 'stage_results':current['stage_results']}

    def _node(self, name):
        async def node(state):
            started = time.monotonic()
            events = []
            token = trace.set(events)
            evidence_token = evidence.record_full_evidence.set(
                self.config.get('record_full_evidence', False))
            try:
                inp = dump(step_inputs.build(name, state, self))
            except Exception as exc:  # noqa: BLE001 — recording must never change an audit
                inp = {'record_error': type(exc).__name__}
            cancelled = None
            try:
                result, updates = await self._execute(name, state)
            except asyncio.CancelledError as exc:
                cancelled = exc
                # A person stopped the run (or the service shut down); the model did not fail.
                result = pipeline._stage_failed(StageName(name), pipeline.STOPPED)
                result.details = {'error_type': 'CancelledError'}
                updates = {'stopped':'the audit was stopped', 'failure':'The audit was cancelled.'}
            except Exception as exc:
                result = pipeline._stage_failed(StageName(name), pipeline.UNEXPECTED_ERROR)
                result.details = {'error_type':type(exc).__name__}
                updates = {'stopped':'an earlier step did not finish', 'failure':'An audit stage failed unexpectedly.'}
            finally:
                trace.reset(token)
                evidence.record_full_evidence.reset(evidence_token)
            if name == 'related_removals':
                try:
                    step_inputs.observed_related(inp, updates, events)
                except Exception as exc:  # noqa: BLE001 — recording must never change an audit
                    inp['record_error'] = type(exc).__name__
            status = 'skipped' if result.skipped else ('failed' if result.explanation.startswith(pipeline.STEP_FAILED) else 'completed')
            step = dump({'name':name, 'status':status,
                    'model':next((e.get('request', {}).get('model') for e in events if e['type'] == 'model'), None), 'input':inp, 'output':dump(result),
                    'model_calls':[e for e in events if e['type'] == 'model'],
                    'evidence':[e for e in events if e['type'] != 'model'],
                    'duration_ms':round((time.monotonic()-started)*1000)})
            if state.get('callback'):
                await state['callback'](step)
            if cancelled is not None:
                raise cancelled
            return {**updates, 'steps':state['steps'] + [step], 'stage_results':state['stage_results'] + [result]}
        return node

    async def _execute(self, name, s):
        article = s['request'].removed_article
        stage = StageName(name)
        if s.get('stopped'):
            return pipeline._skipped(stage, s['stopped']), {}
        if self.synthetic:
            if name == 'classification':
                return pipeline._stage_failed(stage, pipeline.MODEL_OFF), {'stopped':'the AI model is switched off, so the audit did not run', 'failure':'Model is disabled; the audit did not run.'}
        if name == 'classification':
            try:
                out = await classification.run(article, s['agents'].classification, self.catalog)
            except Exception:
                out = classification.ClassificationOutcome(explanation='Sorting the article by topic failed. The audit went on without it.', details={'crashed':True})
            result = StageResult(stage=stage, outcome=StageOutcome.PASS if out.classification is not None else StageOutcome.INCONCLUSIVE, explanation=out.explanation, skipped=bool(out.details.get('skipped')), details=out.details)
            return result, {'classification':out.classification}
        if name == 'similarity':
            try:
                out = await similarity.run(article, client=self.archive)
            except Exception:
                out = similarity.SimilarityEvidence(reason='Similar-link lookup failed; continuing without archive candidates')
            result = StageResult(stage=stage, outcome=StageOutcome.PASS if out.relocated_to else StageOutcome.INCONCLUSIVE, explanation=sentences.similarity(out), details=pipeline._similarity_details(out))
            updates = {'similarity':out}
            if out.relocated_to:
                updates.update({
                    'stopped': 'the article was found at another address of the same publisher',
                    'web': web_search.WebSearchEvidence(
                        relocated_to=out.relocated_to,
                        relocation_old_in_new=out.relocation_old_in_new,
                        relocation_new_in_old=out.relocation_new_in_old,
                        matches=[out.relocated_to], hits_searched=len(out.hits),
                        archive_candidates=len(out.hits),
                        live_pages_read=len(out.fetched.live),
                        unreadable_count=len(out.fetched.unreadable),
                        reasoning=out.reason,
                    ),
                    'short_circuit': stage,
                })
            return result, updates
        if name == 'archive_search':
            # Evidence only: nothing in this step may stop the audit.
            try:
                out = await archive_search.run(article, client=self.archive, moved_to=[
                    c.url for c in s['similarity'].candidates if c.known_move])
                line = sentences.archive_search(out)
                note = archive_search.findings(out, article)
                outcome = StageOutcome.PASS if out.clear_signs else StageOutcome.INCONCLUSIVE
                details = out.model_dump(mode='json')
            except Exception:
                outcome, line, note = StageOutcome.INCONCLUSIVE, 'The archive search failed.', ''
                details = {'available': True, 'copies_search': 'failed', 'reports_search': 'failed'}
            return StageResult(stage=stage, outcome=outcome, explanation=line,
                               details=details), {'archive_note': note}
        if name == 'relevance':
            cutoff = self.public_config['relevance_close_cutoff']
            agent = s['agents'].relevance
            try:
                out = await relevance.run(article, agent, cutoff=cutoff)
            except Exception:
                out = relevance.decide(None, {}, cutoff=cutoff, system_prompt=getattr(
                    agent, 'system_prompt', relevance.PLACEHOLDER_RELEVANCE_PROMPT),
                    reference=relevance.article_reference(article.url or ''))
            outcome = (StageOutcome.INCONCLUSIVE if out.confidence is None else
                       StageOutcome.PASS if out.is_relevant else StageOutcome.FAIL)
            return StageResult(stage=stage, outcome=outcome, confidence=out.confidence,
                               explanation=sentences.relevance(out), details=out.details), {'relevance':out}
        if name == 'related_removals':
            try:
                out = await related_removals.run(article, s['agents'].related_removals, client=self.archive, gist=s['classification'].gist if s.get('classification') else '')
            except Exception:
                out = related_removals.RelatedRemovalsEvidence(reason='Related-removals lookup failed')
            flags = list(s['flags'])
            if out.flag:
                flags.append(AuditFlag.RELATED_REMOVALS)
                out.kept_in_scope = not s['relevance'].is_relevant
            unchecked = (not out.available) or out.model_failed
            out.kept_unchecked = not s['relevance'].is_relevant and not out.flag and unchecked
            result = StageResult(stage=stage, outcome=StageOutcome.PASS if out.flag else StageOutcome.INCONCLUSIVE if not out.available or out.model_failed else StageOutcome.FAIL, explanation=sentences.related_removals(out), details=pipeline._related_details(out))
            updates = {'related':out, 'flags':flags}
            if not s['relevance'].is_relevant and not out.flag and not unchecked:
                updates.update({'stopped':'the article was judged of low public interest', 'low_interest':True, 'short_circuit':StageName.RELEVANCE})
            return result, updates
        if name == 'source':
            try:
                out = await source.run(article, s['agents'].source, self.search)
            except Exception:
                out = source.SourceEvidence(reasoning='Source stage failed')
            flags = list(s['flags'])
            if out.dead_source:
                flags.append(AuditFlag.SOURCE_DEAD)
            passed = (out.live_at_original_url or out.forwards_to
                      or out.source_status in ('live', 'dead'))
            result = StageResult(
                stage=stage, outcome=StageOutcome.PASS if passed else StageOutcome.INCONCLUSIVE,
                explanation=sentences.source(out), details=pipeline._source_details(out))
            updates = {'source':out, 'flags':flags}
            if out.forwards_to:
                updates.update({
                    'stopped': 'the original address forwards to a new address of the same newspaper',
                    'short_circuit': stage,
                    'web': web_search.WebSearchEvidence(
                        relocated_to=out.forwards_to,
                        relocation_old_in_new=out.self_containment,
                        relocation_new_in_old=out.self_new_in_old,
                        matches=[out.forwards_to], live_pages_read=1,
                        original_url=article.url, original_forwards=True,
                        reasoning=out.reasoning),
                })
            elif out.live_at_original_url:
                updates.update({'stopped':'the article is still online at its original address', 'web':web_search.WebSearchEvidence(live_at_original_url=True, original_url=article.url, original_url_containment=out.self_containment, reasoning='Web search skipped: the removed URL answers with the article text.')})
            return result, updates
        sim, src = s['similarity'], s['source']
        leads = list(sim.hits)
        prefetched = sim.fetched.model_copy(deep=True)
        if src.live_source:
            prefetched.live.append(src.live_source)
            leads.append(SearchResult(url=src.live_source.url, title=src.live_source.title, snippet='', source='cited'))
        leads.extend(src.extra_hits)
        try:
            out = await web_search.run(
                article, self.search, s['agents'].web_search,
                prefetched=prefetched, extra_hits=leads,
                prior_queries=(src.search_queries, src.search_queries_failed),
                rewrites=({normalize_url(sim.rewrite.url): sim.rewrite} if sim.rewrite else {}),
            )
        except web_search.WebSearchModelFailure as exc:
            failed = pipeline._stage_failed(stage)
            note = web_search.search_failure_note(exc.evidence) if exc.evidence else ''
            if exc.evidence is not None:
                # The note follows: a failed step is recognised by its lead.
                failed = failed.model_copy(update={
                    'explanation': (failed.explanation + ' '
                                    + sentences.search_note(exc.evidence)).strip(),
                    'details': (pipeline._web_details(exc.evidence)
                                | web_search.overlap_details(exc.evidence)),
                })
            return failed, {'failure': note + 'The web-search model failed on every attempt.'}
        if src.dead_source and not any(normalize_url(d.url) == normalize_url(src.dead_source.url) for d in out.dead_same_story):
            out.dead_same_story.insert(0, src.dead_source)
        return StageResult(
            stage=stage,
            outcome=StageOutcome.PASS if out.matches else StageOutcome.FAIL,
            explanation=sentences.web_search(out),
            details=pipeline._web_details(out) | web_search.overlap_details(out),
        ), {'web':out}

    async def run(self, request: AuditRequest, on_step=None, prompts: dict[str, str] | None = None, models: dict | None = None) -> dict:
        memory_token = run_failures.set({})
        budget_token = run_search_budget.set([3])
        retention_token = evidence.search_retains_results.set(
            getattr(self.search, 'retains_results', True))
        try:
            return await self._run(request, on_step, prompts, models)
        finally:
            evidence.search_retains_results.reset(retention_token)
            run_search_budget.reset(budget_token)
            run_failures.reset(memory_token)

    async def _run(self, request: AuditRequest, on_step=None, prompts: dict[str, str] | None = None, models: dict | None = None) -> dict:
        agents = getattr(self, 'agents', None)
        if not self.synthetic:
            if models is not None:
                stage_models = {step: self.model_descriptor(name,
                    provider=models['provider'], response_format=models['response_format'])
                    for step, name in models['steps'].items()}
            else:
                stage_models = getattr(self, 'models', self.model if prompts is not None else None)
            if stage_models is not None:
                agents = build_stage_agents(stage_models, prompts)
        # Audit text and evidence must never be sent to ambient LangSmith tracing.
        with tracing_context(enabled=False):
            try:
                state = await self.graph.ainvoke({'request':request, 'callback':on_step, 'agents':agents, 'steps':[], 'stage_results':[], 'flags':[]})
            except NodeCancelledError:
                raise asyncio.CancelledError() from None
        stages = state['stage_results']
        cls = state.get('classification')
        failure = state.get('failure')
        if not failure and state.get('low_interest'):
            response = pipeline._low_interest_response(
                state['similarity'], state['relevance'], state['related'],
                stages=stages, classification=cls,
            )
        elif not failure:
            web = state['web']
            src = state.get('source')
            if src and src.dead_source and not any(normalize_url(d.url) == normalize_url(src.dead_source.url) for d in web.dead_same_story):
                web.dead_same_story.insert(0, src.dead_source)
            verdict, findings = pipeline._decide(web)
            flags = state['flags']
            # A confirmed flag needs a person, and a failed run would hide it.
            if verdict == Verdict.INCONCLUSIVE and not flags and model_gave_nothing(state):
                failure = (web_search.search_failure_note(web)
                           + 'The analysis model gave no usable answer')
            findings += flag_sentences(state)
            related = state.get('related')
            if related and related.kept_unchecked:
                findings += (
                    " On its own the public-interest screen judged this article out of scope "
                    f"({state['relevance'].reasoning}); the related-removals check could not run "
                    f"({related.reason}), so the article stayed in the audit."
                )
            elif (related and self.archive.enabled and not related.flag
                    and (not related.available or related.model_failed)):
                findings += f" Related removals: not checked ({related.reason})."
            response = AuditResponse(verdict=verdict, stages=stages, short_circuited_at=state.get('short_circuit'), findings=pipeline._with_classification(findings, cls), classification=cls, flags=flags)
        note = state.get('archive_note')
        if failure:
            response = pipeline._audit_failed(failure, stages=stages, classification=cls)
            confirmed = flag_sentences(state)
            if note:
                confirmed = ' ' + note + confirmed
            if confirmed:
                response.findings += (
                    " Steps that finished before the failure found the following." + confirmed)
            if state.get('related') and state['related'].kept_unchecked:
                response.findings += (
                    " The public-interest screen had judged this article out of scope, but the "
                    f"related-removals check could not run ({state['related'].reason}), so the "
                    "article had stayed in the audit.")
        elif note:
            response.findings = note + ' ' + response.findings
        return {'response':dump(response), 'steps':state['steps'], 'model':{'name':self.public_config['model_name'], 'enabled':not self.synthetic}, 'synthetic':self.synthetic}
