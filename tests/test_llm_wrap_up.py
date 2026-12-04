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

"""Tests for answering before the usage limits abort the agent."""

import pytest
from flask import Flask
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from werkzeug.exceptions import HTTPException

from gramps_webapi.api.llm import answer_with_agent
from gramps_webapi.api.llm.agent import WRAP_UP_INSTRUCTIONS, create_agent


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
    )
    return app


def _answer(app, monkeypatch, model_function):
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
        )


def _model_that_keeps_looking(calls: list[AgentInfo], ignore_wrap_up=False):
    """A model that calls a tool whenever it is allowed to."""

    def model_function(messages, info: AgentInfo) -> ModelResponse:
        calls.append(info)
        wrap_up = (info.model_settings or {}).get("tool_choice") == "none"
        if wrap_up and not ignore_wrap_up:
            return ModelResponse(parts=[TextPart(content="Partial answer")])
        return ModelResponse(
            parts=[ToolCallPart(tool_name="get_current_date", args={})]
        )

    return model_function


def _wrapped_up(info: AgentInfo) -> bool:
    """Whether the model was asked to answer without tools."""
    return (info.model_settings or {}).get("tool_choice") == "none" and (
        WRAP_UP_INSTRUCTIONS in (info.instructions or "")
    )


def test_wrap_up_before_request_limit(app, monkeypatch):
    """The last allowed request answers instead of aborting the run."""
    app.config.update(LLM_MAX_REQUESTS=4, LLM_MAX_TOKENS=None)
    calls: list[AgentInfo] = []
    result = _answer(app, monkeypatch, _model_that_keeps_looking(calls))

    assert result.response.text == "Partial answer"
    assert len(calls) == 4
    assert [_wrapped_up(info) for info in calls] == [False, False, False, True]


def test_wrap_up_before_token_limit(app, monkeypatch):
    """The model answers while the token limit leaves room for the answer."""
    app.config.update(LLM_MAX_REQUESTS=100, LLM_MAX_TOKENS=5000)
    calls: list[AgentInfo] = []
    result = _answer(app, monkeypatch, _model_that_keeps_looking(calls))

    assert result.response.text == "Partial answer"
    assert result.usage.total_tokens <= 5000
    assert 2 < len(calls) < 100
    assert _wrapped_up(calls[-1])
    assert not any(_wrapped_up(info) for info in calls[:-1])


def test_no_wrap_up_within_limits(app, monkeypatch):
    """A model that answers on its own is not told to wrap up."""
    app.config.update(LLM_MAX_REQUESTS=4, LLM_MAX_TOKENS=None)
    calls: list[AgentInfo] = []

    def model_function(messages, info: AgentInfo) -> ModelResponse:
        calls.append(info)
        if len(calls) == 1:
            return ModelResponse(
                parts=[ToolCallPart(tool_name="get_current_date", args={})]
            )
        return ModelResponse(parts=[TextPart(content="Answer")])

    result = _answer(app, monkeypatch, model_function)

    assert result.response.text == "Answer"
    assert not any(_wrapped_up(info) for info in calls)


def test_limit_exceeded_if_wrap_up_ignored(app, monkeypatch):
    """A model that keeps calling tools still hits the hard limit."""
    app.config.update(LLM_MAX_REQUESTS=3, LLM_MAX_TOKENS=None)
    calls: list[AgentInfo] = []
    with pytest.raises(HTTPException) as excinfo:
        _answer(app, monkeypatch, _model_that_keeps_looking(calls, ignore_wrap_up=True))
    assert excinfo.value.code == 429
    assert len(calls) == 3
