"""LangGraph coordinator for the OpenRabbit multi-agent review system.

The coordinator builds a :class:`langgraph.graph.StateGraph` that:

1. Accepts the initial :class:`~agents.models.ReviewState`.
2. Fans out from ``START`` to every registered review agent concurrently.
3. Synchronizes at the merge barrier and returns accumulated
   :class:`~agents.models.AgentResult` objects in registration order.

Each agent runs in its own parallel node. If an agent raises an exception its
contribution is an empty :class:`~agents.models.AgentResult` so the review
still completes.

Usage::

    from agents.coordinator import CoordinatorGraph

    graph = CoordinatorGraph(agents=[SecurityAgent(), PerformanceAgent()])
    app = graph.compile()
    result = await app.ainvoke(initial_state)
    all_results = result["agent_results"]
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from langgraph.graph import END, START, StateGraph

from agents.base import BaseReviewAgent
from agents.critic import SelfReflectionCritic, compute_confidence_assessment
from agents.models import AgentResult, ReviewState

logger = logging.getLogger(__name__)

_MERGE_NODE = "merge"
_CRITIC_NODE = "critic"


class CoordinatorGraph:
    """Builds and compiles the parallel LangGraph review graph.

    Parameters
    ----------
    agents:
        List of :class:`~agents.base.BaseReviewAgent` instances to run in
        parallel. Each agent becomes its own LangGraph branch from ``START``.
    max_concurrency:
        Optional positive cap on simultaneously active agent coroutines.
        ``None`` (default) allows all registered agents to run concurrently.
    """

    def __init__(
        self,
        agents: list[BaseReviewAgent],
        *,
        max_concurrency: int | None = None,
        critic: SelfReflectionCritic | None = None,
    ) -> None:
        if max_concurrency is not None and max_concurrency < 1:
            raise ValueError("max_concurrency must be at least 1 when provided")
        self._agents = list(agents)
        self._max_concurrency = max_concurrency
        self._critic = critic or SelfReflectionCritic()

    @property
    def agents(self) -> tuple[BaseReviewAgent, ...]:
        """Return registered review agents in deterministic registration order."""
        return tuple(self._agents)

    @property
    def max_concurrency(self) -> int | None:
        """Return optional concurrency limit for parallel agent execution."""
        return self._max_concurrency

    def compile(self) -> Any:
        """Build and return a compiled LangGraph application."""
        builder = StateGraph(ReviewState)
        semaphore = (
            asyncio.Semaphore(self._max_concurrency) if self._max_concurrency is not None else None
        )

        agent_node_names: list[str] = []
        index_width = len(str(max(len(self._agents) - 1, 0)))
        for index, agent in enumerate(self._agents):
            node_name = f"agent_{index:0{index_width}d}_{agent.name}"
            agent_node_names.append(node_name)
            builder.add_node(node_name, _make_agent_node(agent, semaphore=semaphore))

        builder.add_node(_MERGE_NODE, _merge_node)
        builder.add_node(_CRITIC_NODE, _make_critic_node(self._critic))

        if agent_node_names:
            for node_name in agent_node_names:
                builder.add_edge(START, node_name)
                builder.add_edge(node_name, _MERGE_NODE)
        else:
            builder.add_edge(START, _MERGE_NODE)

        builder.add_edge(_MERGE_NODE, _CRITIC_NODE)
        builder.add_edge(_CRITIC_NODE, END)

        return builder.compile()


# ---------------------------------------------------------------------------
# Node factories
# ---------------------------------------------------------------------------


def _make_agent_node(
    agent: BaseReviewAgent,
    *,
    semaphore: asyncio.Semaphore | None = None,
) -> Any:
    """Return a LangGraph node function for *agent*.

    Each node emits a single-element ``agent_results`` list combined by the
    reducer on :class:`~agents.models.ReviewState`.
    """

    async def node(state: ReviewState) -> dict[str, Any]:
        started = time.monotonic()
        try:
            if semaphore is None:
                result = await agent.run(state)
            else:
                async with semaphore:
                    result = await agent.run(state)
        except Exception:
            logger.exception("Agent %r raised an unexpected error", agent.name)
            result = AgentResult(
                agent=agent.name,
                findings=[],
                confidence=0.0,
                execution_time=time.monotonic() - started,
            )
        return {"agent_results": [result]}

    node.__name__ = f"agent_{agent.name}"
    return node


def _merge_node(state: ReviewState) -> dict[str, Any]:
    """Synchronization barrier after all parallel agent nodes finish."""
    del state
    return {}


def _make_critic_node(critic: SelfReflectionCritic) -> Any:
    """Return a LangGraph node running self-reflection and confidence scoring."""

    async def critic_node(state: ReviewState) -> dict[str, Any]:
        report = await critic.verify(state)
        confidence = compute_confidence_assessment(
            report.verified_findings,
            pr_payload=state.get("pr_payload"),
            quality_results=state.get("quality_results"),
        )
        return {
            "critic_report": report,
            "confidence_score": confidence,
        }

    return critic_node
