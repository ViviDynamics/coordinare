"""nare's Anthropic transport, with the answer encoded as a tool call when a schema cannot be structured output.

nare's Anthropic rail constrains an answer turn with Anthropic structured output (output_config.format), and only that.
Structured output closes every object, so a map (an object with schema-valued additionalProperties) would decode with
no entries, and nare refuses such a schema before the run. The probe, manifest, shard check and manifest delta answers
all hold one (criterion_checks, the probe questions), so a native run on this rail could not reach its executable
phases with json_schema answers.

tool_call carries the answer the way nare's OpenAI rail does: the schema is the input schema of one answer tool, the
other tools are withheld, and the call's arguments come back as the reply's answer text. nare then validates that text
against the caller's full schema, exactly as it validates a json_object or tool_call answer on the OpenAI rail, so no
check is skipped. The answer tool is offered with tool_choice auto: current Claude models answer a forced tool choice
with a 400, and an answer given as text instead is still validated as the answer.

Everything else (json_schema answers, tool turns, usage, stop reasons, retries) is nare's AnthropicTransport unchanged.
It stays an AnthropicTransport, so the request stages that check for one (required reads) still apply their rules.
"""
from __future__ import annotations

import json
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from nare.transport.anthropic import AnthropicTransport

if TYPE_CHECKING:
    from nare import Reply
    from nare.session import Message

# The name nare's OpenAI rail gives its answer function, so transcripts read the same on both rails.
ANSWER_TOOL = 'nare_final_answer'
ANSWER_DESCRIPTION = ('Return the final structured answer. Call this exactly once, with the complete answer as its '
                      'arguments, when you are ready to answer.')
NOT_ONE_ANSWER = f'Expected exactly one {ANSWER_TOOL} tool call.'


def answer_reply(reply: Reply) -> Reply:
    """The reply to an answer-tool turn, as the answer turn nare expects: the answer as text and no tool call.

    One call to the answer tool becomes its arguments as text. A refused call (nare found a repeated key in its
    arguments) becomes the refusal, which fails validation as the bad answer it was. A reply with no call is left as it
    is: text is validated as the answer, and a reply of reasoning alone ends the way nare ends one. Any other call, or
    more than one, is not an answer and is never run. The reasoning is dropped with the call it led to, since Claude
    reads a signed thinking block only beside the turn it was made for.
    """
    calls = reply.tool_calls
    if not calls:
        return reply
    if len(calls) == 1 and calls[0].name == ANSWER_TOOL:
        call = calls[0]
        text = call.error if call.error is not None else json.dumps(call.args, ensure_ascii=False)
    else:
        text = NOT_ONE_ANSWER
    stop = 'end_turn' if reply.stop_reason == 'tool_use' else reply.stop_reason
    return replace(reply, content=[{'type': 'text', 'text': text}], tool_calls=[], stop_reason=stop)


class AnthropicAnswerTransport(AnthropicTransport):
    structured_output_modes = ('json_schema', 'tool_call')

    async def turn(self, messages: list[Message], tools: list[dict[str, Any]], *,
                   response_schema: dict[str, Any] | None = None, tool_choice: str | None = None,
                   response_mode: str = 'json_schema') -> Reply:
        if response_schema is None or response_mode == 'json_schema':
            return await super().turn(messages, tools, response_schema=response_schema, tool_choice=tool_choice)
        if response_mode != 'tool_call':
            message = f'Unsupported answer encoding on the Anthropic transport: {response_mode}'
            raise ValueError(message)
        answer = {'name': ANSWER_TOOL, 'description': ANSWER_DESCRIPTION, 'input_schema': response_schema}
        return answer_reply(await super().turn(messages, [answer]))
