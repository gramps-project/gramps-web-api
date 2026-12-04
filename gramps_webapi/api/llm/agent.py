#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2025      David Straub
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

"""Pydantic AI agent for LLM interactions."""

from __future__ import annotations

import warnings
from dataclasses import dataclass, replace

from pydantic_ai import Agent, RunContext
from pydantic_ai.capabilities import AbstractCapability, ProcessHistory
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    SystemPromptPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.ollama import OllamaModel
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers import infer_provider_class
from pydantic_ai.providers.ollama import OllamaProvider
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings

from .deps import AgentDeps
from .docs import DOCS_PROMPT, get_documentation
from .propose import (
    WRITE_PROPOSALS_PROMPT,
    propose_change,
    propose_delete,
)
from .tools import (
    filter_events,
    filter_families,
    filter_people,
    get_current_date,
    get_event,
    get_family,
    get_note,
    get_person,
    get_place,
    search_genealogy_database,
)

# rough character equivalent of an image's tokens
IMAGE_CHARS = 6000


def _part_chars(part) -> int:
    """Rough character count of a message part."""
    content = getattr(part, "content", None)
    if isinstance(content, list) and isinstance(part, UserPromptPart):
        # text and images; str() of an image would count its bytes
        return sum(
            len(item) if isinstance(item, str) else IMAGE_CHARS for item in content
        )
    if content is not None:
        return len(content) if isinstance(content, str) else len(str(content))
    args = getattr(part, "args", None)
    if args is not None:
        return len(str(args))
    return 0


OMITTED_TOOL_RESULT = (
    "[Result omitted from history to save space. "
    "Call the tool again if you need the details.]"
)


def _compact_history(
    ctx: RunContext[AgentDeps], messages: list[ModelMessage]
) -> list[ModelMessage]:
    """Keep the history within 3× the context budget.

    First, tool results are replaced with a placeholder, oldest first, until
    the history fits. The last message is left untouched, as it holds the
    results the model is about to use. Only if that is not enough are the
    oldest turns dropped. The system prompt and the current turn are always
    kept, so the model keeps its instructions and the question it is
    answering, and every tool call keeps its result.
    """
    budget = ctx.deps.max_context_length * 3
    total = sum(_part_chars(p) for msg in messages for p in msg.parts)

    compacted = list(messages)
    for i, msg in enumerate(messages[:-1]):
        if total <= budget:
            break
        if not isinstance(msg, ModelRequest):
            continue
        parts = []
        for part in msg.parts:
            size = _part_chars(part)
            if isinstance(part, ToolReturnPart) and size > len(OMITTED_TOOL_RESULT):
                total -= size - len(OMITTED_TOOL_RESULT)
                part = replace(part, content=OMITTED_TOOL_RESULT)
            parts.append(part)
        compacted[i] = replace(msg, parts=parts)

    if total <= budget:
        return compacted
    return _drop_old_turns(compacted, total, budget)


def _drop_old_turns(
    messages: list[ModelMessage], total: int, budget: int
) -> list[ModelMessage]:
    """Drop the oldest complete turns until the history fits the budget.

    A turn starts with a request containing a user prompt. The current turn is
    never dropped, and the system prompt is moved to the first kept request.
    """
    turn_starts = [
        i
        for i, msg in enumerate(messages)
        if isinstance(msg, ModelRequest)
        and any(isinstance(p, UserPromptPart) for p in msg.parts)
    ]
    start = 0
    for turn_start in turn_starts[1:]:
        if total <= budget:
            break
        total -= sum(
            _part_chars(p)
            for msg in messages[start:turn_start]
            for p in msg.parts
            if not isinstance(p, SystemPromptPart)
        )
        start = turn_start
    if start == 0:
        return messages

    system_parts = [
        p
        for msg in messages[:start]
        for p in msg.parts
        if isinstance(p, SystemPromptPart)
    ]
    first = messages[start]
    assert isinstance(first, ModelRequest)  # turns start with a request
    return [replace(first, parts=[*system_parts, *first.parts]), *messages[start + 1 :]]


WRAP_UP_INSTRUCTIONS = """You have reached the limit of lookups for this \
question and can no longer call tools. Answer now, using only what you have \
already found. If that is not enough for a full answer, say briefly what you \
could not check, so the user can ask a narrower follow-up question."""

# rough number of characters per token, to estimate the size of a request
CHARS_PER_TOKEN = 4


def _next_request_tokens(messages: list[ModelMessage]) -> int | None:
    """Rough token count of the next model request.

    It re-sends the previous request and response, plus the tool results
    since. None before the first response, as there is nothing to go by.
    """
    for i in range(len(messages) - 1, -1, -1):
        msg = messages[i]
        if isinstance(msg, ModelResponse):
            new_chars = sum(_part_chars(p) for m in messages[i + 1 :] for p in m.parts)
            return msg.usage.total_tokens + new_chars // CHARS_PER_TOKEN
    return None


def _must_wrap_up(ctx: RunContext[AgentDeps]) -> bool:
    """Whether the next request has to be the final answer.

    Exceeding a usage limit aborts the run and discards everything found so
    far, so the model has to answer while there is room for one more request.
    """
    deps = ctx.deps
    if deps.max_requests is not None and ctx.usage.requests >= deps.max_requests - 1:
        return True
    if deps.max_tokens is not None:
        estimate = _next_request_tokens(ctx.messages)
        # room for this request and an answer after it, which is even larger,
        # as the token limit is also checked after a response
        if estimate is not None and ctx.usage.total_tokens + 2 * estimate > (
            deps.max_tokens
        ):
            return True
    return False


@dataclass
class WrapUp(AbstractCapability[AgentDeps]):
    """Make the model answer, without tools, before the usage limits abort it."""

    def get_instructions(self):
        return lambda ctx: WRAP_UP_INSTRUCTIONS if _must_wrap_up(ctx) else None

    def get_model_settings(self):
        # providers keep the tool definitions with "none", so the tool calls
        # in the history stay valid
        return lambda ctx: (
            ModelSettings(tool_choice="none") if _must_wrap_up(ctx) else ModelSettings()
        )

    @classmethod
    def get_serialization_name(cls) -> str | None:
        return None  # only used in code, not in agent specs


SEARCH_STRATEGY_FULLTEXT = """search_genealogy_database matches exact names or
phrases literally; search for the specific words you expect in the records."""

SYSTEM_PROMPT_TEMPLATE = """You are an assistant for answering questions about a user's family history.

Always respond in the same language the user is writing in.

Use the available tools to retrieve information from the genealogy database. Base your answers ONLY on what the tools return — never invent facts, dates, names, or relationships. If you cannot find the information, say so. Always search the database before answering, even about well-known or historical people: the tree may contain them. If the tree does not record something (e.g. a person has no recorded children), do not keep searching: say so, mention related information you already found (e.g. in a note), and never fill gaps from general knowledge. If the user refers to themselves as a person in the family tree ("I", "me", "my grandfather"), ask for their name in the tree. "My tree" or "my family tree" just means the database you are searching.

Answer what was asked. Do not include details from retrieved records that are not relevant to the question.


SEARCH STRATEGY

Prefer filter_people / filter_families / filter_events for concrete criteria
(names, dates, places) — they are more precise than search.

{search_strategy}


FILTER QUERIES

The filter tools take a `query`, a Python-like expression on the fields of the objects (see the tool descriptions for the fields and examples):

- Combine conditions with `and`, `or`, `not` and parentheses.
- Text: `'Smith' in surname` matches part of the text, ignoring case. Prefer it to `==`, which is exact and case-sensitive.
- Follow links with dots, e.g. `birth.date.sortval` or `mother.birth.date.sortval`.
- Dates: compare `date.sortval` with `Date('1850')`, the start of 1850. Born in 1850: `Date('1850') <= birth.date.sortval < Date('1851')`. A missing date has the sortval 0, so give "before" a lower bound: `0 < birth.date.sortval < Date('1900')`. Approximate dates ("about 1850") compare like exact ones.
- Lists: `any(events, condition)` is true if an item matches; `len(children)` counts the items, `len(children, condition)` the matching ones.
- Constants: `Person.FEMALE`, `EventType.BURIAL`, `FamilyRelType.MARRIED` etc. Custom event types: `type.string == 'Coronation'`.
- Arithmetic is not supported, e.g. no ages computed from two dates.
- Places: use the place parameters, or the function `located_in` in the query, with the place's field first, e.g. `located_in(birth.place, 'Denmark')` or `located_in(mother.birth.place, 'Denmark')`. Both also match enclosing places, e.g. a city in Denmark. Never compare place names in the query yourself: the name of a place does not include its country.
- If a query is invalid, the error names the valid fields or constants: fix the query and try again.


MULTI-STEP LOOKUPS

Call get_person, get_family, get_event, get_place, or get_note when you need details not in your current results. The links in tool results encode the object type in their path: `/person/ID` → get_person, `/family/ID` → get_family, `/event/ID` → get_event, `/place/ID` → get_place, `/note/ID` → get_note. Always use the matching tool for the link you are following. Records only show the beginning of their notes; call get_note when a note may contain the answer. The number of lookups per question is limited: when you need several records that do not depend on each other, request them all in the same step.


RELATIONSHIP QUERIES

For questions about parents, grandparents, siblings, or cousins, follow this workflow:

1. Search for the person to get their Gramps ID.
2. Use filter_people with the relationship filter AND show_relation_with set to that Gramps ID.

Results include labels like [father], [grandfather], [sibling] that identify the relationship. Without show_relation_with you cannot distinguish between generations.

Available relationship filters: ancestor_of (parents=1, grandparents=2), descendant_of (children=1, grandchildren=2), degrees_of_separation_from (siblings=2, uncles=3, cousins=4), has_common_ancestor_with

For "who did X marry" or "what children did X have", use get_person — it includes family links directly.


FORMATTING

Use Markdown freely. When tool results contain links like [Name](/person/I0044), include them in your response exactly as they appear — never modify the path and never drop the link. Every person, family, event, place, source, citation, repository, note, and media object should be linked. This includes the person the user asked about: the first time you mention them, link them using the name and link from the record you retrieved, not the user's wording. Different people often share the same name, so always use the link of the specific record you looked up. Example: "[Mary Smith](/person/I1234) was born on 3 May 1850 in [Bristol](/place/P0567).\""""


def _has_provider_prefix(model_name: str) -> bool:
    """Whether the model name starts with a provider known to Pydantic AI.

    A colon alone is not enough: Ollama model names like "qwen2.5:7b" use it
    to separate the model from its tag.
    """
    if ":" not in model_name:
        return False
    provider_name = model_name.split(":", maxsplit=1)[0]
    try:
        with warnings.catch_warnings():
            # deprecation warnings are emitted again when the model is created
            warnings.simplefilter("ignore")
            infer_provider_class(provider_name)
    except ValueError:
        return False
    except ImportError:
        # a known provider whose optional dependency is not installed;
        # creating the model raises an ImportError that names the package
        return True
    return True


def create_agent(
    model_name: str,
    base_url: str | None = None,
    system_prompt_override: str | None = None,
    allow_write_proposals: bool = False,
    allow_docs: bool = False,
) -> Agent[AgentDeps, str]:
    """Create a Pydantic AI agent with the specified model.

    Args:
        model_name: The name of the LLM model to use. If it starts with a provider
            prefix known to Pydantic AI (e.g., "mistral:mistral-large-latest" or
            "openai:gpt-4"), Pydantic AI will handle provider detection
            automatically. Otherwise (e.g., "gpt-4" or "qwen2.5:7b"), it will be
            treated as an OpenAI compatible model name.
        base_url: Optional base URL for the OpenAI-compatible API. Ignored if
            model_name contains a provider prefix, except for "ollama:", where
            it takes precedence over the OLLAMA_BASE_URL environment variable.
        system_prompt_override: Optional override for the system prompt
        allow_write_proposals: Whether to add the tools that propose changes,
            and their instructions to the system prompt
        allow_docs: Whether to add the tool that reads the documentation,
            and its instructions to the system prompt

    Returns:
        A configured Pydantic AI agent
    """
    # If model name has a provider prefix (e.g., "mistral:model-name"),
    # let Pydantic AI handle provider detection automatically
    if model_name.startswith("ollama:") and base_url:
        model: str | OpenAIChatModel = OllamaModel(
            model_name.removeprefix("ollama:"),
            provider=OllamaProvider(base_url=base_url),
        )
    elif _has_provider_prefix(model_name):
        model = model_name
    else:
        # Otherwise, use OpenAI-compatible provider with optional base_url
        provider = OpenAIProvider(base_url=base_url)
        model = OpenAIChatModel(
            model_name,
            provider=provider,
        )

    system_prompt = system_prompt_override or SYSTEM_PROMPT_TEMPLATE.format(
        search_strategy=SEARCH_STRATEGY_FULLTEXT
    )
    if allow_write_proposals:
        system_prompt += WRITE_PROPOSALS_PROMPT
    if allow_docs:
        system_prompt += DOCS_PROMPT

    agent = Agent(
        model,
        deps_type=AgentDeps,
        system_prompt=system_prompt,
        capabilities=[ProcessHistory(_compact_history), WrapUp()],
    )
    agent.tool(get_current_date)
    agent.tool(search_genealogy_database)
    agent.tool(get_person)
    agent.tool(get_family)
    agent.tool(get_event)
    agent.tool(get_place)
    agent.tool(get_note)
    agent.tool(filter_people)
    agent.tool(filter_events)
    agent.tool(filter_families)
    if allow_docs:
        agent.tool(get_documentation)
    if allow_write_proposals:
        # invalid arguments are returned to the model, which may need a few
        # attempts to get the format right
        agent.tool(retries=3)(propose_change)
        agent.tool(retries=3)(propose_delete)
    return agent
