"""Turn recorded model calls into chat-format training examples.

The trajectory plane stores what went into each model call and what came back, but
not the system prompt or tool definitions, which belong to the flow. This module puts
them back together with the same code the LLM caller uses, one example per model call,
in the conversational format Hugging Face TRL and ``datasets`` read.
"""
from __future__ import annotations

from collections.abc import Iterable
import json
import logging
from typing import Any

from ..ir import Node, Op, ThinkStep
from ..prompt import rendered_reasoner_for, rendered_user_for
from ..registry import DEFAULT_REGISTRY, Registry
from ..transcript import split_summary_reply, unwrap_reply_meta
from .llm import (
    _PROMPT_FALLBACK_PROVIDERS,
    DEFAULT_PROVIDER,
    _messages,
    _split_model,
    _template_value,
    provider_safe_tool_defs,
)

logger = logging.getLogger(__name__)

_META_KEY = "__julep_meta__"


def chat_examples(
    lines: Iterable[str],
    *,
    flow: Node,
    registry: Registry | None = None,
    default_provider: str = DEFAULT_PROVIDER,
) -> list[dict[str, Any]]:
    """Build one training example per recorded model call.

    ``lines`` is the output of ``export_trajectory_jsonl_hydrated``, so its redaction
    applies here too. Pass the ``flow`` and ``registry`` the run used: prompts are
    rebuilt from them, and a prompt edited since then gives a different example.

    Each example has ``messages`` ending with the model's reply, ``tools`` when tools
    were offered, and ``run_id``, ``step_id`` and ``reasoner`` for filtering. Calls
    that can't be rebuilt faithfully are skipped with a warning.
    """
    registry = DEFAULT_REGISTRY if registry is None else registry
    tools_by_reasoner = _tools_by_reasoner(flow)
    examples: list[dict[str, Any]] = []
    for line in lines:
        step = json.loads(line)
        if step.get("kind") != "reasoner" or step.get("status") != "did":
            continue
        try:
            examples.append(_example(step, tools_by_reasoner, registry, default_provider))
        except _Unsupported as exc:
            logger.warning("skipped step %s: %s", step.get("stepId"), exc)
    return examples


class _Unsupported(Exception):
    """The recorded step doesn't hold enough to rebuild what the model saw."""


def _tools_by_reasoner(flow: Node) -> dict[str, list[dict[str, Any]] | None]:
    """Native tool definitions offered to each reasoner; ``None`` if nodes disagree."""
    out: dict[str, list[dict[str, Any]] | None] = {}
    for node in flow.walk():
        tools: list[dict[str, Any]] = []
        if isinstance(node.step, ThinkStep):
            name = node.step.reasoner
        elif node.op is Op.APP and node.controller is not None:
            name = node.controller
            if node.native_tools:
                tools = [dict(tool) for tool in node.tool_defs or ()]
        else:
            continue
        out[name] = tools if out.get(name, tools) == tools else None
    return out


def _example(
    step: dict[str, Any],
    tools_by_reasoner: dict[str, list[dict[str, Any]] | None],
    registry: Registry,
    default_provider: str,
) -> dict[str, Any]:
    attrs = step.get("attrs") or {}
    name = attrs.get("reasoner")
    if name is None:
        raise _Unsupported("it was recorded before reasoner names were captured")
    if attrs.get("transcript"):
        raise _Unsupported("earlier turns sent with the call are not recorded")
    tools = tools_by_reasoner.get(name)
    if tools is None:
        raise _Unsupported(f"reasoner {name!r} is not in the flow, or its tools are ambiguous")
    if step.get("input") is None or step.get("output") is None:
        raise _Unsupported("its input or reply is missing")
    try:
        reasoner = registry.get_reasoner(name)
    except KeyError:
        raise _Unsupported(f"reasoner {name!r} is not registered") from None
    if reasoner.skills:
        raise _Unsupported("skills loaded during the call are not recorded")

    value, output = step["input"], step["output"]
    meta = output.get(_META_KEY) if isinstance(output, dict) else None
    _, reply = split_summary_reply(unwrap_reply_meta(output))

    template_value = _template_value(value, has_transcript=False)
    reasoner = rendered_reasoner_for(reasoner, template_value, registry=registry)
    provider, _ = _split_model(reasoner.model, default_provider)
    # The schema is part of the prompt only when the provider didn't enforce it.
    in_prompt = (
        bool(tools)
        or provider in _PROMPT_FALLBACK_PROVIDERS
        or (isinstance(meta, dict) and "llm.response_format_fallback" in meta)
    )
    messages = _messages(
        reasoner.system,
        value,
        schema_hint=reasoner.reply_schema if in_prompt else None,
        user_text=rendered_user_for(reasoner, template_value, registry=registry),
    )
    safe_tools, originals = provider_safe_tool_defs(tools)
    aliases = {original: alias for alias, original in originals.items()}
    example: dict[str, Any] = {"messages": [*messages, _reply_message(reply, tools, aliases)]}
    if safe_tools:
        example["tools"] = safe_tools
    example.update(run_id=step["runId"], step_id=step["stepId"], reasoner=name)
    return example


def _reply_message(
    reply: Any, tools: list[dict[str, Any]], aliases: dict[str, str]
) -> dict[str, Any]:
    calls = reply.get("tool_calls") if tools and isinstance(reply, dict) else None
    if not calls:
        content = reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)
        return {"role": "assistant", "content": content}
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "type": "function",
                "function": {
                    "name": aliases.get(call["tool"], call["tool"]),
                    "arguments": call["input"],
                },
            }
            for call in calls
        ],
    }


__all__ = ["chat_examples"]
