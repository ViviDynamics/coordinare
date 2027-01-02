"""Runtime-selected required reads, independent of repository technology."""
from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

from nare import Tool

from coordinare.services.agent_runtime.errors import refuse_agent
from coordinare.services.agent_runtime.request_stage import RequestSelection

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

NAME = 'continue_required_reads'
# v2: the runtime makes each continue_required_reads({}) call itself instead of forcing the model to. The pages, tool
# results and evidence receipts are unchanged; only the model round trip per batch is gone.
REQUIRED_READ_POLICY = 'required-reads-v2:runtime-delivered:packet,requested-sources,observations'
# Runtime-delivered reads per invocation. Each read delivers pages of a finite store, so this is a backstop against a
# read that stops making progress, not a working limit: these turns no longer reserve a model call.
MAX_RUNTIME_READS = 4096


class RequiredReads:
    def __init__(self, next_read: Callable[[], Callable[[], Awaitable[str]] | None],
                 check_budget: Callable[[], None]) -> None:
        self.next_read, self.check_budget = next_read, check_budget
        self.verified = False
        self.delivered = 0
        # nare-native-042: on a forced first turn a shard author, told about review and answer tools it did not yet
        # have, put its answer's fields into this call. The model is no longer offered this tool; the runtime calls
        # it (select), so this description only reaches a transcript reader.
        self.tool = Tool(name=NAME, description='Read the next runtime-selected required batch. Call with {} and no '
            'arguments. Until every required read finishes this is your only tool; the tools and answer your '
            'instructions describe become available afterwards, so never put their arguments or your answer here.',
            input_schema={'type': 'object', 'properties': {}, 'additionalProperties': False}, call=self.read)

    @property
    def runtime_turns(self) -> int:
        """Native turns this stage may answer itself, which the session's turn limit must leave room for."""
        return MAX_RUNTIME_READS

    def validate_transport(self, transport: object) -> None:
        # Required reads no longer send a forced tool choice: the runtime delivers them without a request. The check
        # stays for what it still guards. Anthropic extended thinking rejects a final assistant turn that starts with
        # a tool_use and no thinking block, which a runtime-delivered turn is. The streaming and unknown-transport
        # refusals are kept so that this change admits no transport it was not tested with.
        # Provider SDKs are intentionally lazy: importing them in daemon startup
        # doubles cold-start cost even when no bootstrap is running.
        anthropic = import_module('nare.transport.anthropic').AnthropicTransport
        openai = import_module('nare.transport.openai').OpenAITransport
        if isinstance(transport, anthropic):
            if transport.thinking is not None or transport.streaming:
                refuse_agent('Required reads do not support this Anthropic mode.', code='agent_required_tools_unsupported')
        elif not (isinstance(transport, openai) or getattr(transport, 'required_tool_choice', None) == 'required'):
            refuse_agent('Transport required-tool semantics are not established.', code='agent_required_tools_unsupported')
        self.verified = True

    async def read(self, arguments: dict[str, Any]) -> str:
        self.check_budget()
        if arguments:
            refuse_agent('Required-read continuation accepts only {}.', code='invalid_tool_arguments')
        read = self.next_read()
        return await read() if read is not None else '{"pages":[],"unread_count":0,"next_unread":null}'

    def select(self, tools: list[dict[str, Any]], schema: dict[str, Any] | None,
               mode: str | None, choice: str | None) -> RequestSelection:
        if not self.verified:
            refuse_agent('Required-read transport capability was not verified.', code='agent_required_tools_unsupported')
        if choice == 'none':
            return RequestSelection(tools, schema, mode, choice, frozenset())
        if self.next_read() is not None:
            # The runtime delivers the read: no request, so the model is never asked a turn it cannot decide.
            if self.delivered >= MAX_RUNTIME_READS:
                refuse_agent('Required reads stopped making progress.', code='agent_required_read_limit')
            self.delivered += 1
            return RequestSelection([], allowed_calls=frozenset({NAME}), runtime_call=NAME)
        available = [tool for tool in tools if tool['name'] != NAME]
        # Final encoded answers can use a provider's synthetic answer function;
        # nare's transport converts it into the declared answer, not an action.
        return RequestSelection(available, schema, mode, choice,
                                frozenset(tool['name'] for tool in available))
