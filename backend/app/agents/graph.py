"""The agent graph.

START -> agent --(tool calls)--> dispatch --(none awaiting)--> agent
           |                        |
           +--(no tool calls)-> END +--(awaiting approval)--> approval_gate
                                                                 |  ^
                                         (more awaiting) --------+--+
                                         (none left) -----------> agent
"""

from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from app.agents.nodes import AgentDeps, AgentNodes, AgentState


def build_agent_graph(
    deps: AgentDeps, checkpointer: BaseCheckpointSaver[Any]
) -> CompiledStateGraph[Any, Any, Any, Any]:
    nodes = AgentNodes(deps)

    def after_agent(state: AgentState) -> str:
        last = state["messages"][-1]
        return "dispatch" if getattr(last, "tool_calls", None) else END

    def after_tools(state: AgentState) -> str:
        return "approval_gate" if state.get("awaiting") else "agent"

    graph = StateGraph(AgentState)
    graph.add_node("agent", nodes.agent)
    graph.add_node("dispatch", nodes.dispatch)
    graph.add_node("approval_gate", nodes.approval_gate)
    graph.add_edge(START, "agent")
    graph.add_conditional_edges("agent", after_agent, ["dispatch", END])
    graph.add_conditional_edges("dispatch", after_tools, ["approval_gate", "agent"])
    graph.add_conditional_edges("approval_gate", after_tools, ["approval_gate", "agent"])
    return graph.compile(checkpointer=checkpointer)
