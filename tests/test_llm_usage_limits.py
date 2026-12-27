#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2026      David Straub
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation; either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.
#


"""Tests for answering when the agent reaches its usage limits."""

import pytest
from flask import Flask
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from werkzeug.exceptions import HTTPException

from gramps_webapi.api.llm import (
    FALLBACK_INSTRUCTIONS,
    _text_only,
    answer_with_agent,
)
from gramps_webapi.api.llm.agent import create_agent


@pytest.fixture(name="app")
def fixture_app(monkeypatch):
    """A minimal app providing the LLM config."""
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    app = Flask(__name__)
    app.config.update(
        LLM_MODEL="gpt-4o-mini",
        LLM_BASE_URL=None,
        LLM_SYSTEM_PROMPT=None,
        LLM_DOCS_URL=None,
        LLM_MAX_REQUESTS=3,
        LLM_MAX_TOKENS=None,
    )
    return app


def _answer(app, monkeypatch, model_function, history=None):
    """Answer a prompt with a model that runs `model_function`."""

    def create(**kwargs):
        agent = create_agent(**kwargs)
        agent.model = FunctionModel(model_function)
        return agent

    monkeypatch.setattr("gramps_webapi.api.llm.create_agent", create)
    with app.app_context():
        return answer_with_agent(
            prompt="Who were all my ancestors?",
            tree="tree",
            include_private=False,
            user_id="user",
            history=history,
        )


def _model(calls: list[AgentInfo]):
    """A model that looks things up as long as it has tools."""

    def model_function(messages, info: AgentInfo) -> ModelResponse:
        calls.append(info)
        if not info.function_tools:
            return ModelResponse(parts=[TextPart(content="Fallback answer")])
        return ModelResponse(
            parts=[ToolCallPart(tool_name="get_current_date", args={})]
        )

    return model_function


def test_fallback_at_request_limit(app, monkeypatch):
    """At the request limit, the model answers in a request without tools."""
    calls: list[AgentInfo] = []
    result = _answer(app, monkeypatch, _model(calls))

    assert result.output == "Fallback answer"
    assert len(calls) == 4  # one beyond the limit
    fallback = calls[-1]
    assert not fallback.function_tools
    assert FALLBACK_INSTRUCTIONS in fallback.instructions
    # the results of all three lookups are given
    assert fallback.instructions.count("get_current_date {}:") == 3
    # the history sent back has no tool calls without their results
    assert not any(
        isinstance(p, ToolCallPart) for m in result.all_messages() for p in m.parts
    )


def test_fallback_at_token_limit(app, monkeypatch):
    """The token limit leads to the same fallback."""
    # each request is about 800 tokens with the system prompt
    app.config.update(LLM_MAX_REQUESTS=100, LLM_MAX_TOKENS=2000)
    calls: list[AgentInfo] = []
    result = _answer(app, monkeypatch, _model(calls))

    assert result.output == "Fallback answer"
    assert not calls[-1].function_tools
    assert all(info.function_tools for info in calls[:-1])


def test_fallback_without_earlier_turns_results(app, monkeypatch):
    """Only the current question's results are given, earlier turns as text."""
    calls: list[AgentInfo] = []
    history = [
        {"role": "human", "message": "Who was my father?"},
        {"role": "ai", "message": "Your father was John."},
    ]
    result = _answer(app, monkeypatch, _model(calls), history=history)

    assert result.output == "Fallback answer"
    assert calls[-1].instructions.count("get_current_date {}:") == 3
    assert "Your father was John." in [
        p.content
        for m in result.all_messages()
        for p in m.parts
        if isinstance(p, TextPart)
    ]


def test_fallback_fails(app, monkeypatch):
    """If the fallback fails too, the usage limit error is returned."""

    def model_function(messages, info: AgentInfo) -> ModelResponse:
        if not info.function_tools:
            raise RuntimeError("provider error")
        return ModelResponse(
            parts=[ToolCallPart(tool_name="get_current_date", args={})]
        )

    with pytest.raises(HTTPException) as excinfo:
        _answer(app, monkeypatch, model_function)
    assert excinfo.value.code == 429


def test_no_fallback_within_limits(app, monkeypatch):
    """A model that answers within the limits needs no fallback."""
    calls: list[AgentInfo] = []

    def model_function(messages, info: AgentInfo) -> ModelResponse:
        calls.append(info)
        if len(calls) == 1:
            return ModelResponse(
                parts=[ToolCallPart(tool_name="get_current_date", args={})]
            )
        return ModelResponse(parts=[TextPart(content="Answer")])

    result = _answer(app, monkeypatch, model_function)

    assert result.output == "Answer"
    assert all(info.function_tools for info in calls)


def test_text_only():
    """Tool calls are removed from the history sent without tools."""
    messages = [
        ModelRequest(parts=[UserPromptPart(content="Question")]),
        ModelResponse(parts=[ToolCallPart(tool_name="get_person", args={})]),
        ModelRequest(parts=[ToolReturnPart(tool_name="get_person", content="x")]),
        ModelResponse(parts=[TextPart(content="Answer")]),
    ]
    assert _text_only(messages) == [messages[0], messages[3]]


def test_text_only_without_ids():
    """Text is sent without its ID, as the reasoning it belongs to is dropped."""
    messages = [
        ModelResponse(
            parts=[ThinkingPart(content="", id="rs_1"), TextPart("Answer", id="msg_1")]
        )
    ]
    assert _text_only(messages)[0].parts == [TextPart("Answer")]
