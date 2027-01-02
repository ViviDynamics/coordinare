"""Account for physical requests before inference and never replay token charges."""
from __future__ import annotations

import ast
import asyncio
import inspect
import json
import re
import time
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Protocol, cast

from nare import Reply
from nare.transport import Transient, transient

from coordinare.services.agent_runtime.errors import refuse_agent
from coordinare.services.agent_runtime.request_stage import RequestSelection, RequestStage
from coordinare.services.conductor_calls import NULL_CALL_LOG, ModelReply, ModelRequest, ToolCall
from coordinare.services.environment_attempt import DiscoveryChatReply, EnvironmentDiscoveryError

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Iterator

    from nare import Transport
    from nare.session import Message
    from nare.transport import Delta

    from coordinare.services.agent_runtime.configuration import AgentModelConfig
    from coordinare.services.conductor_calls import CallRecord, ConductorCallLog
    from coordinare.services.environment_attempt import AttemptBudget


def usage_of(reply: Reply) -> dict[str, int]:
    return {'input_tokens': reply.usage.input, 'output_tokens': reply.usage.output,
            'cache_read': reply.usage.cache_read, 'cache_write': reply.usage.cache_write}


# Seconds waited before asking for a model's context window again; a miss after the last one holds the phase.
CONTEXT_WINDOW_PAUSES = (2.0, 5.0)

# The stop reasons nare reports as an unfinished turn (its loop's _UNFINISHED) rather than as a missing answer.
UNFINISHED_STOP_REASONS = frozenset({'max_tokens', 'repetition', 'refusal'})


def silent_end(reply: Reply) -> bool:
    """A turn holding reasoning and nothing else: no tool call and no answer text.

    nare ends such a session (stop reason no_answer), since a proxy may have dropped the answer. Claude models on an
    OpenAI-compatible gateway produce it themselves: in Dettmore sonnet-002 a scope reviewer's last turn was a 100-token
    progress note ("I'll ... accept it on that basis") with no call and no answer, and the phase held as
    agent_incomplete. This is nare's own check, so the two never disagree about which reply this is: nare reads the
    stop reason only to set aside a cut-off or refused turn, and joins text blocks with a newline.

    The stop reason is not required to be end_turn. On that gateway both saved replies of this shape (Dettmore
    sonnet-002 and sonnet-003) arrived with finish_reason tool_calls and no tool call, so nare saw tool_use; a check
    that required end_turn never fired on a real run.
    """
    return (reply.stop_reason not in UNFINISHED_STOP_REASONS and not reply.tool_calls
            and any(block.get('type') == 'thinking' for block in reply.content)
            and not '\n'.join(str(block.get('text', '')) for block in reply.content if block.get('type') == 'text'))


def _silent_end_decision(reply: Reply) -> str:
    return (f'reasoning without a call or an answer (stop reason {reply.stop_reason}); the answer is requested as a '
            'constrained turn')


def _domain_finish_reason(reply: Reply) -> str:
    """Translate native reasons for existing domain diagnostics, leaving the reply intact."""
    return {'end_turn': 'stop', 'stop_sequence': 'stop', 'tool_use': 'tool_calls',
            'max_tokens': 'length', 'refusal': 'content_filter'}.get(reply.stop_reason, reply.stop_reason)


class BudgetBridge:
    def __init__(self, budget: AttemptBudget, *, phase: str, phase_key: str | None = None,
                 phase_limit: int | None = None) -> None:
        self.budget = budget
        self.phase = phase
        self.phase_key = phase_key
        self.phase_limit = phase_limit
        self.failure_code: str | None = None
        # What the provider said when failure_code is provider_request_failed (provider_reason), for the hold's detail.
        self.failure_detail: str | None = None
        # Each reserved call's start, so its reply records the seconds it took (call_stats.seconds was always 0).
        self._started: dict[str, float] = {}

    async def persist(self) -> None:
        # Persist terminal accounting even after expiry. This performs no new
        # inference or external tool work; flush() remains the pre-effect gate.
        if self.budget.checkpoint is not None:
            try:
                await self.budget.checkpoint()
            except EnvironmentDiscoveryError as exc:
                self.failure_code = exc.code
                raise
            except Exception:
                self.failure_code = 'attempt_persistence'
                message = 'Domain accounting could not be persisted.'
                raise EnvironmentDiscoveryError(message, code='attempt_persistence') from None

    async def reserve(self) -> str:
        try:
            if (self.phase_key is not None and self.phase_limit is not None
                    and self.budget.agent_phase_calls.get(self.phase_key, 0) >= self.phase_limit):
                refuse_agent('Native phase call allowance exhausted.', code='phase_call_limit')
            self.budget.reserve_call()
            if self.phase_key is not None:
                self.budget.agent_phase_calls[self.phase_key] = self.budget.agent_phase_calls.get(self.phase_key, 0) + 1
            await self.persist()
            self.budget.check()
        except EnvironmentDiscoveryError as exc:
            self.failure_code = exc.code
            raise
        receipt = str(self.budget.calls)
        self._started[receipt] = time.monotonic()
        return receipt

    @staticmethod
    def _call(receipt: str) -> str:
        """The call number a receipt ends with: sessions prefix the one reserve returns with their id (nare-native-029
        recorded every call's seconds as 0 because the prefixed receipt never matched its start)."""
        return receipt.rpartition(':')[2]

    async def record_reply(self, receipt: str, reply: Reply) -> None:
        started = self._started.pop(self._call(receipt), None)
        if receipt in self.budget.agent_usage_receipts:
            return
        self.budget.agent_usage_receipts.add(receipt)
        if reply.usage.total_tokens == 0:
            self.budget.agent_usage_unknown += 1
        self.budget.record_reply(DiscoveryChatReply(text='', usage=usage_of(reply) if reply.usage.total_tokens else None,
            finish_reason=_domain_finish_reason(reply)), phase=self.phase,
            seconds=None if started is None else max(0.0, time.monotonic() - started))
        await self.persist()

    async def record_unknown(self, receipt: str) -> None:
        self._started.pop(self._call(receipt), None)
        if receipt not in self.budget.agent_usage_receipts:
            self.budget.agent_usage_receipts.add(receipt)
            self.budget.agent_usage_unknown += 1
            await self.persist()

    async def correction(self) -> None:
        try:
            self.budget.reserve_repair('schema', session=self.phase_key or self.phase)
            await self.persist()
            self.budget.check()
        except EnvironmentDiscoveryError as exc:
            self.failure_code = exc.code
            raise

    def runtime_call(self) -> None:
        """A turn the runtime answered itself: counted apart from model calls, never against their allowances."""
        try:
            self.budget.check()
        except EnvironmentDiscoveryError as exc:
            self.failure_code = exc.code
            raise
        self.budget.agent_runtime_reads += 1


class ExtendedTransport(Protocol):
    async def turn(self, messages: list[Message], tools: list[dict[str, Any]], **kwargs: Any) -> Reply: ...
    def stream_turn(self, messages: list[Message], tools: list[dict[str, Any]], **kwargs: Any) -> AsyncGenerator[Delta | Reply, None]: ...


@dataclass(frozen=True)
class TransportContext:
    session_id: str
    before_send: Callable[[], Awaitable[None]]
    calls: ConductorCallLog | None = None
    config: AgentModelConfig | None = None
    instructions: str = ''
    max_output_bytes: int | None = None
    max_context_bytes: int | None = None
    answer_schema: dict[str, Any] | None = None
    request_stage: RequestStage | None = None
    # The constrained answer encoding nare's run uses (its structured_output), or None when answers are free text.
    structured_output: str | None = None


# Dettmore resume-012l: three HTTP 500s from the OpenAI-compatible gateway, each five to seven minutes into a request,
# were each terminal for their phase, because nare's shared rule resends 429, 502, 503, 504 and 529 only. One of the
# three requests, resent unchanged when the harness resumed the phase, then succeeded. A gateway 500 is resent this many
# times in a row for one request, within nare's own retry policy (its count and wait bound); after that, or for any
# other status, the failure stands. A deterministic 500 therefore costs at most this many extra requests.
SERVER_ERROR_RESENDS = 2
SERVER_ERROR_STATUS = 500
# Dettmore resume-056b: one of four concurrent reviewer requests was answered 403 once; the other three, and the same
# request sent again by the resumed attempt, were served. The refusal was the route's for that moment, not the key's or
# the request's, and ending the phase on it cost the attempt its authored repair. A 403 is resent once; a refusal that
# stands costs that one extra request.
REFUSAL_RESENDS = 1
REFUSAL_STATUS = 403
GATEWAY_RESENDS = {SERVER_ERROR_STATUS: SERVER_ERROR_RESENDS, REFUSAL_STATUS: REFUSAL_RESENDS}
# Dettmore resume-056i: two minutes into a streamed author reply the gateway lost its connection to the model server
# and ended the stream with an error frame. Unstreamed, the same loss is an HTTP 500, which is resent; streamed, it
# reaches the seam as a plain error with no status, so nothing resent it and it ended an attempt whose provider
# resumes were already spent. A stream the gateway ends this way is resent as a 500 is, unless the frame itself
# carries a client-error code, which a resend would only draw again.
STREAM_ERROR_PREFIX = 'stream provider error:'
STREAM_ERROR_KEY = 'stream_error'
_FRAME_CODE = re.compile(r"""['"]code['"]\s*:\s*['"]?(\d{3})\b""")
_URL = re.compile(r'https?://\S+')
_INNER_MESSAGE = re.compile(r'"message"\s*:\s*"((?:[^"\\]|\\.)*)"')
# Statuses whose body may quote the request (a refused input), so a hold's detail never carries their text.
_QUOTING_STATUSES = frozenset({400, 413, 422})
PROVIDER_REASON_CHARS = 320
# A stream's error frame with one of these statuses is a timeout or a rate limit, resent as a server error is.
_TRANSIENT_CLIENT_STATUSES = frozenset({408, 429})
# An error frame longer than this is never parsed for its message.
FRAME_CHARS = 16384


def _chain(exc: BaseException) -> Iterator[BaseException]:
    current: BaseException | None = exc
    while current is not None:
        yield current
        current = current.__cause__


def stream_error(exc: BaseException) -> str | None:
    """The text of the error frame that ended a streamed reply, when that is what failed (or caused) ``exc``."""
    return next((str(link) for link in _chain(exc)
                 if type(link) is RuntimeError and str(link).startswith(STREAM_ERROR_PREFIX)), None)


def _resendable_stream_error(exc: BaseException) -> bool:
    frame = stream_error(exc)
    if frame is None:
        return False
    code = _FRAME_CODE.search(frame)
    return code is None or int(code.group(1)) >= SERVER_ERROR_STATUS or int(code.group(1)) in _TRANSIENT_CLIENT_STATUSES


def _said(text: str) -> str:
    """The innermost message a provider's error body carries (gateways wrap the upstream's JSON in their own), as one
    bounded line without links."""
    for _ in range(4):
        try:
            found = _INNER_MESSAGE.search(text)
            inner = json.loads(f'"{found.group(1)}"') if found else None
        except ValueError:
            inner = None
        if not isinstance(inner, str) or not inner.strip():
            break
        text = inner
    line = ' '.join(_URL.sub('<link>', text).split())
    return line if len(line) <= PROVIDER_REASON_CHARS else line[:PROVIDER_REASON_CHARS - 3] + '...'


def _frame_message(frame: str) -> str:
    """An error frame's own message: nare words the frame as the literal of the object the gateway sent."""
    try:
        raw = ast.literal_eval(frame.strip()) if len(frame) <= FRAME_CHARS else None
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        raw = None
    message = raw.get('message') if isinstance(raw, dict) else None
    return message if isinstance(message, str) and message.strip() else frame


def provider_reason(exc: BaseException) -> str:
    """Why a model request failed, for a hold's detail: the status and what the provider said, never a body that may
    quote the request.

    Dettmore resume-056i: the reviewer route's account had spent its daily budget, every review request was answered
    403, and the run reported provider_request_failed and nothing more through two resumes and the hold. The provider's
    sentence naming the budget and its reset time was only in the gateway's own log."""
    status = _status(exc)
    if status is not None:
        body = next((str(link) for link in _chain(exc) if getattr(link, 'status_code', None) == status), '')
        said = '' if status in _QUOTING_STATUSES else _said(body.partition(': ')[2] or body)
        return f'HTTP {status}' + (f': {said}' if said else '')
    frame = stream_error(exc)
    if frame is not None:
        return 'the stream ended with a provider error: ' + _said(_frame_message(frame[len(STREAM_ERROR_PREFIX):]))
    return f'{type(exc).__name__} before a reply'


def _status(exc: BaseException) -> int | None:
    """The HTTP status a failure (or anything in its cause chain) carries, as nare's rule reads it."""
    current: BaseException | None = exc
    while current is not None:
        status = getattr(current, 'status_code', None)
        if type(status) is int:
            return status
        current = current.__cause__
    return None


class BudgetTransport:
    """Nare retries re-enter this seam, so every physical request is reserved."""

    def __init__(self, inner: Transport, bridge: BudgetBridge, context: TransportContext) -> None:
        self.inner = inner
        self.bridge = bridge
        self.session_id = context.session_id
        self.before_send = context.before_send
        self.calls = context.calls or NULL_CALL_LOG
        self.config = context.config
        self.instructions = context.instructions
        self.max_output_bytes = context.max_output_bytes
        self.max_context_bytes = context.max_context_bytes
        self.answer_schema = context.answer_schema
        self.request_stage = context.request_stage
        self.structured_output = context.structured_output
        self.streaming = bool(getattr(inner, 'streaming', False))
        self.supports_structured_output = bool(getattr(inner, 'supports_structured_output', False))
        self.structured_output_modes = getattr(inner, 'structured_output_modes',
            ('json_schema',) if self.supports_structured_output else ())
        # Consecutive gateway 500s and 403s for the request in flight (transient); a reply resets it.
        self.server_errors = 0

    def transient(self, exc: BaseException) -> Transient | None:
        """Whether nare's loop may resend a failed request: the inner transport's rule (which this wrapper used to hide,
        so the Anthropic rail lost its own 500 and overloaded_error rule), else nare's shared one, plus a gateway 500
        or 403 resent at most GATEWAY_RESENDS times in a row. Every resend is a new physical request this seam reserves."""
        hook = getattr(self.inner, 'transient', None)
        found = hook(exc) if callable(hook) else transient(exc)
        status = _status(exc)
        dropped = found is None and status is None and _resendable_stream_error(exc)
        if found is not None or (status not in GATEWAY_RESENDS and not dropped):
            return found
        if self.server_errors >= (SERVER_ERROR_RESENDS if dropped else GATEWAY_RESENDS[cast('int', status)]):
            return None
        self.server_errors += 1
        key = STREAM_ERROR_KEY if dropped else str(status)
        self.bridge.budget.agent_retry_statuses[key] = self.bridge.budget.agent_retry_statuses.get(key, 0) + 1
        return Transient('stream') if dropped else Transient('status', status=status)

    def check_response_schema(self, schema: dict[str, Any]) -> None:
        vet = getattr(self.inner, 'check_response_schema', None)
        if callable(vet):
            vet(schema)

    async def context_window(self) -> int | None:
        """The model's context window, asked again after a miss: the transport's lookup is a short metadata request that
        a busy gateway can fail to answer once (resume-056a: one reviewer of four timed out and held the attempt)."""
        for pause in (*CONTEXT_WINDOW_PAUSES, None):
            self.bridge.budget.check()
            window = await self.inner.context_window()
            if type(window) is int and window > 0:
                return window
            if pause is not None:
                await asyncio.sleep(pause)
        self.bridge.failure_code = 'agent_context_unavailable'
        return refuse_agent('Configured model context window is unavailable.', code=self.bridge.failure_code)

    def declared_concurrency(self) -> int | None:
        hook = getattr(self.inner, 'declared_concurrency', None)
        return hook() if callable(hook) else None

    @asynccontextmanager
    async def _record(self, messages: list[Message], selection: RequestSelection) -> AsyncIterator[tuple[str, CallRecord]]:
        size = len(json.dumps({'system': self.instructions, 'messages': [
            {'role': message.role, 'content': message.content} for message in messages],
            'schema': self.answer_schema, **selection.metadata()}, ensure_ascii=False, separators=(',', ':')).encode())
        if self.max_context_bytes is not None and size > self.max_context_bytes:
            self.bridge.failure_code = self.bridge.phase + '_context_limit'
            refuse_agent('Complete native context exceeds its bound.', code=self.bridge.failure_code)
        self.bridge.budget.context_bytes += size
        receipt = self.session_id + ':' + await self.bridge.reserve()
        await self.before_send()
        self.bridge.budget.check()
        async with self.calls.call('environment_' + self.bridge.phase) as record:
            record.request = ModelRequest(model=self.config.model if self.config else 'injected',
                endpoint=self.config.provider if self.config else 'injected', system=self.instructions,
                prompt=json.dumps([{'role': message.role, 'content': message.content} for message in messages]),
                parameters=({'max_tokens': self.config.max_tokens, 'temperature': self.config.temperature,
                             'effort': self.config.effort,
                             'structured_transport': self.config.structured_transport,
                             'native_request': selection.metadata()} if self.config else
                            {'native_request': selection.metadata()}))
            try:
                yield receipt, record
            except BaseException as exc:
                record.error = type(exc).__name__
                if self.bridge.failure_code is None:
                    self.bridge.failure_code = 'provider_request_failed'
                    self.bridge.failure_detail = provider_reason(exc) if isinstance(exc, Exception) else None
                await self.bridge.record_unknown(receipt)
                raise

    def _parameters(self, method: Any, response_schema: dict[str, Any] | None, tool_choice: str | None,
                    response_mode: str | None = None) -> dict[str, Any]:
        desired = {key: value for key, value in {'response_schema': response_schema, 'tool_choice': tool_choice,
                                               'response_mode': response_mode}.items()
                   if value is not None}
        if desired:
            parameters = inspect.signature(method).parameters
            if (not any(param.kind == inspect.Parameter.VAR_KEYWORD for param in parameters.values())
                    and not desired.keys() <= parameters.keys()):
                self.bridge.failure_code = 'agent_transport_unsupported'
                message = 'Native transport cannot preserve the requested response constraints.'
                raise EnvironmentDiscoveryError(message, code='agent_transport_unsupported')
        return desired

    async def _reply(self, receipt: str, record: CallRecord, reply: Reply) -> None:
        self.bridge.failure_code = self.bridge.failure_detail = None
        self.server_errors = 0
        record.reply = ModelReply(text=''.join(str(block.get('text', '')) for block in reply.content
                                               if block.get('type') == 'text'),
            usage=usage_of(reply) if reply.usage.total_tokens else None, finish_reason=_domain_finish_reason(reply),
            tool_calls=tuple(ToolCall(name=call.name, call_id=call.id, input=call.args) for call in reply.tool_calls))
        record.decide('model reply received; domain admission is separate')
        await self.bridge.record_reply(receipt, reply)
        identities = [call.id for call in reply.tool_calls]
        if (any(not isinstance(identity, str) or not identity for identity in identities)
                or len(set(identities)) != len(identities)):
            self.bridge.failure_code = 'agent_tool_identity'
            refuse_agent('Native reply has missing or duplicate tool-call identities.', code=self.bridge.failure_code)
        size = len(record.reply.text.encode()) + sum(len(json.dumps(call.args, ensure_ascii=False).encode())
                                                    for call in reply.tool_calls)
        if self.max_output_bytes is not None and size > self.max_output_bytes:
            self.bridge.failure_code = 'phase_output_limit'
            refuse_agent('Native output exceeds its bound.', code='phase_output_limit')

    async def turn(self, messages: list[Message], tools: list[dict[str, Any]], *,
                   response_schema: dict[str, Any] | None = None, tool_choice: str | None = None,
                   response_mode: str | None = None) -> Reply:
        selection = self._selection(tools, response_schema, response_mode, tool_choice)
        if selection.runtime_call is not None:
            return await self._runtime_reply(selection)
        reply = await self._request(messages, selection)
        return await self._answer_after_silent_end(messages, selection, reply)

    async def _request(self, messages: list[Message], selection: RequestSelection) -> Reply:
        kwargs = self._parameters(self.inner.turn, selection.response_schema, selection.tool_choice, selection.response_mode)
        async with self._record(messages, selection) as (receipt, record):
            reply = await cast('ExtendedTransport', self.inner).turn(messages, selection.tools, **kwargs)
            await self._reply(receipt, record, reply)
            self._validate_stage(selection, reply)
            if silent_end(reply) and self._answers_silent_end(selection):
                record.decide(_silent_end_decision(reply))
            return reply

    def _answers_silent_end(self, selection: RequestSelection) -> bool:
        return (self.structured_output is not None and self.answer_schema is not None
                and selection.response_schema is None and bool(selection.tools))

    async def _answer_after_silent_end(self, messages: list[Message], selection: RequestSelection,
                                       reply: Reply) -> Reply:
        """Ask a turn that ended in reasoning alone for its answer, as nare's own schema correction turn would.

        The model has stopped calling tools, so the answer turn is the one it is ready for: the same conversation,
        tools withheld and the answer constrained by the run's own encoding, which Claude models follow on this
        gateway. Its reply takes the silent one's place, so nare checks it as the turn's answer. Only a reply nare
        would otherwise end the session on, on an unconstrained turn offering tools: a constrained turn is never
        asked again, and a glm reply that calls a tool or carries text never reaches here. Both physical requests
        are reserved and recorded; nare's session counts the turn once, with the reply it kept.
        """
        if not silent_end(reply) or not self._answers_silent_end(selection):
            return reply
        mode = None if self.structured_output == 'json_schema' else self.structured_output
        answer = self._selection([], self.answer_schema, mode, None)
        if answer.runtime_call is not None or answer.response_schema is None:
            return reply
        return await self._request(messages, answer)

    async def stream_turn(self, messages: list[Message], tools: list[dict[str, Any]], *,
                          response_schema: dict[str, Any] | None = None,
                          tool_choice: str | None = None,
                          response_mode: str | None = None) -> AsyncIterator[Delta | Reply]:
        inner = cast('ExtendedTransport', self.inner)
        selection = self._selection(tools, response_schema, response_mode, tool_choice)
        if selection.runtime_call is not None:
            yield await self._runtime_reply(selection)
            return
        kwargs = self._parameters(inner.stream_turn, selection.response_schema, selection.tool_choice, selection.response_mode)
        reply: Reply | None = None
        async with (self._record(messages, selection) as (receipt, record),
                    aclosing(inner.stream_turn(messages, selection.tools, **kwargs)) as stream):
            async for item in stream:
                if not isinstance(item, Reply):
                    yield item
                    continue
                await self._reply(receipt, record, item)
                self._validate_stage(selection, item)
                reply = item
                if silent_end(item) and self._answers_silent_end(selection):
                    record.decide(_silent_end_decision(item))
        if reply is not None:
            yield await self._answer_after_silent_end(messages, selection, reply)

    def _selection(self, tools: list[dict[str, Any]], schema: dict[str, Any] | None,
                   mode: str | None, choice: str | None) -> RequestSelection:
        if self.request_stage is not None:
            try:
                selection = self.request_stage.select(tools, schema, mode, choice)
            except EnvironmentDiscoveryError as exc:
                # nare ends the run on a transport exception without its code; the domain hold keeps it.
                self.bridge.failure_code = self.bridge.failure_code or exc.code
                raise
            # Nare decides whether to encode the answer before the stage removes runtime-only tools.
            # Once those reads are done, a stage with no model tools is an answer turn. Use the
            # configured encoding on the first request, including when there is no correction budget.
            if (selection.runtime_call is None and not selection.tools and selection.tool_choice is None
                    and selection.response_schema is None and self.answer_schema is not None
                    and self.structured_output is not None):
                selection = replace(selection, response_schema=self.answer_schema,
                                    response_mode=None if self.structured_output == 'json_schema' else self.structured_output)
            return replace(selection, session_tools=frozenset(str(tool.get('name')) for tool in tools))
        return RequestSelection(tools, schema, mode, choice)

    async def _runtime_reply(self, selection: RequestSelection) -> Reply:
        """The stage's own call, without a request: no model-call reservation, context bytes or call-log record.

        The checkpoint still advances first, as it did before a forced request, so a resume finds the same state.
        """
        await self.before_send()
        self.bridge.runtime_call()
        return selection.runtime_reply()

    def _validate_stage(self, selection: RequestSelection, reply: Reply) -> None:
        try:
            selection.validate_reply(reply)
        except EnvironmentDiscoveryError as exc:
            self.bridge.failure_code = exc.code
            raise
