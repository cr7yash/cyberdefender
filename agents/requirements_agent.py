# Author: Praharsha Nelaturi (94725656)
# File: agents/requirements_agent.py — MCP agent that turns a description and requirements into a Spec
"""Requirements agent (``python -m agents.requirements_agent``, stdio MCP server).

Tool ``analyze(description, requirements, use_cache)`` returns an ``AgentResult`` with a ``Spec``.

To keep every acceptance criterion word for word without hitting the token cap, the work is split:

* one **overview** call reads the description and the non-FR parts of the requirements and returns
  ``app_name``, ``summary`` and ``constraints``;
* one **feature** call per ``## FR<n>`` section returns that feature with its criteria. Each call is
  small (a few hundred output tokens), is never cut off, and is cached on its own.

If the requirements have no ``## FR<n>`` headings (free text typed in the UI), one call turns the
whole text into features. Every reply is validated with pydantic and retried once on an error.
The agent calls no tool servers (pure reasoning).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from mcp.server.mcpserver import MCPServer

from agents.llm_json import ReplyInvalid, ask_json
from common.schemas import AgentResult, Feature, Spec, Usage

AGENT = "requirements"
server = MCPServer(AGENT, instructions="Turn a software description and requirements into a JSON spec.",
                   log_level="WARNING")

_FR_HEADING = re.compile(r"^#{1,6}\s*(FR\d+)\b", re.IGNORECASE)
_ANY_HEADING = re.compile(r"^#{1,6}\s")
_AC_ID = re.compile(r"\b(FR\d+-AC\d+)\b", re.IGNORECASE)
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)

OVERVIEW_SYSTEM = (
    "You read a software description and its general requirements. Reply with JSON only: "
    '{"app_name": str, "summary": str, "constraints": [str]}. '
    "summary: 2-3 sentences on what the app does. constraints: each non-functional requirement or "
    "technical limit as one short sentence, keeping ids such as NFR2-AC1 and every number or library name."
)

FEATURE_SYSTEM = (
    "You turn one functional requirement into JSON. Reply with JSON only: "
    '{"id": str, "name": str, "description": str, "acceptance_criteria": [{"id": str, "text": str}]}. '
    "Use the requirement's own id and the given criterion ids (FR6-AC2 style). Copy each criterion's "
    "text word for word: keep every number, threshold, default, file name, exception and example. "
    "If a criterion has no id, number it FR<n>-AC1, FR<n>-AC2 in order. description: the text before "
    "the criteria, word for word (it holds design details), or one sentence if there is none."
)

SPEC_SYSTEM = (
    "You turn software requirements into a JSON spec. Reply with JSON only: "
    '{"app_name": str, "summary": str, "features": [{"id": "FR1", "name": str, "description": str, '
    '"acceptance_criteria": [{"id": "FR1-AC1", "text": str}]}], "constraints": [str]}. '
    "Give each feature an id FR1, FR2, ... and 2-3 testable acceptance criteria with ids like FR1-AC2. "
    "Keep every number, threshold and example from the requirements. constraints: non-functional limits."
)


@dataclass
class Sections:
    """A requirements document split at its ``## FR<n>`` headings.

    Attributes:
        general: text outside FR sections (intro, shared notes, non-functional requirements).
        features: FR id -> that section's text, in document order.
    """

    general: str = ""
    features: dict[str, str] = field(default_factory=dict)


def split_requirements(requirements: str) -> Sections:
    """Split requirements markdown into FR sections and everything else.

    An FR section starts at a heading beginning with an FR id (``## FR6 Password manager``) and runs
    to the next heading. HTML comments (file headers) are dropped.

    Args:
        requirements: the requirements markdown.

    Returns:
        The sections; ``features`` is empty when there are no FR headings.
    """
    text = _HTML_COMMENT.sub("", requirements)
    general: list[str] = []
    features: dict[str, list[str]] = {}
    current: list[str] = general
    for line in text.splitlines(keepends=True):
        fr = _FR_HEADING.match(line)
        if fr:
            current = features.setdefault(fr.group(1).upper(), [])
        elif _ANY_HEADING.match(line):
            current = general
        current.append(line)
    return Sections("".join(general).strip(), {k: "".join(v).strip() for k, v in features.items()})


def _shared_notes(general: str) -> str:
    """Return the intro text before the first heading after the title (notes every FR may rely on).

    Args:
        general: the non-FR text of the requirements.

    Returns:
        The intro paragraphs (e.g. the severity levels), or "" if there are none.
    """
    lines = general.splitlines()
    if lines and lines[0].startswith("#"):
        lines = lines[1:]
    intro: list[str] = []
    for line in lines:
        if _ANY_HEADING.match(line):
            break
        intro.append(line)
    return "\n".join(intro).strip()


class _Overview(Spec):
    """The overview call's reply: a Spec without features (app_name, summary, constraints)."""


def _check_feature(fr_id: str, section: str) -> Any:
    """Build a validator for one feature reply.

    Args:
        fr_id: the section's FR id, e.g. ``FR6``.
        section: the section text (to find the criterion ids it defines).

    Returns:
        A function that turns parsed JSON into a :class:`Feature` or raises ``ValueError``.
    """
    # Only this FR's own ids: a section may mention others ("raises a brute_force alert (FR2-AC1)").
    expected = {m.upper() for m in _AC_ID.findall(section) if m.upper().startswith(f"{fr_id}-AC")}

    def validate(data: Any) -> Feature:
        """Validate one feature reply against its section.

        Args:
            data: parsed JSON from the model.

        Returns:
            The Feature, with its id forced to the section's id and criterion ids upper-cased
            (``fr6-ac1`` -> ``FR6-AC1``), so test names built from them stay consistent.

        Raises:
            ReplyInvalid: if criteria are missing or repeated, or the ids do not match the section.
        """
        feature = Feature.model_validate(data)
        feature.id = fr_id
        for ac in feature.acceptance_criteria:
            ac.id = ac.id.strip().upper()
        ids = [ac.id for ac in feature.acceptance_criteria]
        got = set(ids)
        if not feature.acceptance_criteria:
            raise ReplyInvalid("acceptance_criteria is empty")
        repeated = sorted(i for i in got if ids.count(i) > 1)
        if repeated:
            raise ReplyInvalid(f"criterion ids {repeated} appear more than once")
        missing = sorted(expected - got)
        if missing:
            raise ReplyInvalid(f"missing acceptance criteria {missing}")
        wrong = sorted(i for i in got if not i.startswith(f"{fr_id}-AC"))
        if wrong:
            raise ReplyInvalid(f"criterion ids {wrong} do not start with {fr_id}-AC")
        return feature
    return validate


def _check_spec(data: Any) -> Spec:
    """Validate a whole-spec reply (used when the requirements have no FR headings).

    Args:
        data: parsed JSON from the model.

    Returns:
        The Spec.

    Raises:
        ReplyInvalid: if it has no features or a feature has no criteria.
    """
    spec = Spec.model_validate(data)
    if not spec.features:
        raise ReplyInvalid("features is empty")
    empty = [f.id for f in spec.features if not f.acceptance_criteria]
    if empty:
        raise ReplyInvalid(f"features {empty} have no acceptance_criteria")
    return spec


def build_spec(description: str, requirements: str, use_cache: bool = True) -> tuple[Spec, Usage]:
    """Turn a description and requirements into a Spec (the work behind the ``analyze`` tool).

    Args:
        description: software description text.
        requirements: requirements text (markdown with ``## FR<n>`` sections, or free text).
        use_cache: let repeated LLM requests come from the cache.

    Returns:
        (spec, usage of every LLM call made).

    Raises:
        ToolError: if a reply stays invalid after its retry, or the LLM cannot be reached.
    """
    sections = split_requirements(requirements)
    if not sections.features:
        user = f"Description:\n{description.strip()}\n\nRequirements:\n{requirements.strip()}"
        return ask_json(SPEC_SYSTEM, user, AGENT, _check_spec, use_cache)

    overview_user = f"Description:\n{_HTML_COMMENT.sub('', description).strip()}\n\nGeneral requirements:\n{sections.general}"
    overview, usage = ask_json(OVERVIEW_SYSTEM, overview_user, AGENT, _Overview.model_validate, use_cache)
    notes = _shared_notes(sections.general)
    features: list[Feature] = []
    for fr_id, section in sections.features.items():
        user = (f"Shared notes:\n{notes}\n\n" if notes else "") + f"Requirement:\n{section}"
        feature, used = ask_json(FEATURE_SYSTEM, user, AGENT, _check_feature(fr_id, section), use_cache,
                                 spent=usage)
        features.append(feature)
        usage = usage + used
    spec = Spec(app_name=overview.app_name, summary=overview.summary, features=features,
                constraints=overview.constraints)
    return spec, usage


@server.tool()
def analyze(description: str, requirements: str, use_cache: bool = True) -> AgentResult:
    """Turn a software description and its requirements into a structured spec.

    Args:
        description: software description text.
        requirements: requirements text; ``## FR<n>`` sections are analysed one call each.
        use_cache: let repeated LLM requests come from the cache (0 calls, 0 tokens).

    Returns:
        AgentResult whose ``result`` is a Spec (features with acceptance criteria, constraints) and
        whose ``usage`` covers every LLM call, retries included. No tool servers are called, so the
        trace is empty.
    """
    spec, usage = build_spec(description, requirements, use_cache)
    return AgentResult(result=spec.model_dump(), usage=usage)


if __name__ == "__main__":
    server.run()
