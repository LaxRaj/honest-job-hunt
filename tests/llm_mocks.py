"""Deterministic pydantic-ai FunctionModel helpers for offline tests."""

from __future__ import annotations

from typing import Any, Callable

from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel


def last_user_prompt(messages: list[ModelMessage]) -> str:
    for m in reversed(messages):
        if isinstance(m, ModelRequest):
            for p in m.parts:
                if isinstance(p, UserPromptPart) and isinstance(p.content, str):
                    return p.content
    return ""


def has_retry(messages: list[ModelMessage]) -> bool:
    return len(messages) > 1


class Scripted:
    """FunctionModel that returns scripted structured outputs and records every prompt it saw.

    ``responder(prompt, info, call_index) -> dict`` builds the output-tool args.
    """

    def __init__(self, responder: Callable[[str, AgentInfo, int], dict[str, Any]]):
        self.responder = responder
        self.prompts: list[str] = []
        self.instructions: list[str | None] = []

    def __call__(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        prompt = last_user_prompt(messages)
        self.prompts.append(prompt)
        self.instructions.append(info.instructions)
        args = self.responder(prompt, info, len(self.prompts) - 1)
        return ModelResponse(parts=[ToolCallPart(tool_name=info.output_tools[0].name, args=args)])

    @property
    def model(self) -> FunctionModel:
        return FunctionModel(self)


def sequence(*outputs: dict[str, Any]) -> Scripted:
    outs = list(outputs)
    return Scripted(lambda _p, _i, n: outs[min(n, len(outs) - 1)])
