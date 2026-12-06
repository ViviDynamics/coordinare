"""One immutable request-stage decision shared by accounting and dispatch."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol
from uuid import uuid4

from nare import Reply, ToolCall, Usage

from coordinare.services.agent_runtime.errors import refuse_agent

# Prefix of the tool-call identity on a call the runtime made itself, so a transcript or replay can tell it from a
# model's. It stays within the 40 characters and [A-Za-z0-9_] that provider tool-call identities accept.
RUNTIME_CALL_ID_PREFIX = 'runtime_call_'


@dataclass(frozen=True)
class RequestSelection:
    tools: list[dict[str, Any]]
    response_schema: dict[str, Any] | None = None
    response_mode: str | None = None
    tool_choice: str | None = None
    allowed_calls: frozenset[str] | None = None
    # A zero-argument tool the runtime calls itself on this turn. No request is sent and no model call is reserved:
    # the turn's reply is runtime_reply(), so nare runs the tool and the conversation holds the same tool_use and
    # tool_result a model forced to make this call would have produced.
    runtime_call: str | None = None
    # Every tool the session has, whatever this stage offers: a reply naming one outside allowed_calls would make nare
    # run it, so it is refused. A name the session does not have runs nothing; nare answers it as an unknown tool.
    session_tools: frozenset[str] = frozenset()

    def metadata(self) -> dict[str, Any]:
        return {'tools': self.tools, 'response_schema': self.response_schema,
                'response_mode': self.response_mode, 'tool_choice': self.tool_choice}

    def runtime_reply(self) -> Reply:
        if self.runtime_call is None:
            refuse_agent('This request stage needs a model request.', code='agent_request_stage_violation')
        call = ToolCall(RUNTIME_CALL_ID_PREFIX + uuid4().hex[:24], self.runtime_call, {})
        return Reply([{'type': 'tool_use', 'id': call.id, 'name': call.name, 'input': {}}], [call], Usage(),
                     'tool_use')

    def validate_reply(self, reply: Reply) -> None:
        """Refuse a call to a session tool this stage does not allow. A tool name the session does not have is left to
        nare, which returns an unknown-tool error the model can correct: dettmore-sonnet-001's reviewer invented a
        tool to hand in its assessment, and the refusal ended the phase on a call that could not have run anything."""
        if self.allowed_calls is None:
            return
        if any(call.name not in self.allowed_calls and (not self.session_tools or call.name in self.session_tools)
               for call in reply.tool_calls):
            refuse_agent('Provider requested a tool outside the active request stage.',
                         code='agent_request_stage_violation')


class RequestStage(Protocol):
    def select(self, tools: list[dict[str, Any]], schema: dict[str, Any] | None,
               mode: str | None, choice: str | None) -> RequestSelection: ...
