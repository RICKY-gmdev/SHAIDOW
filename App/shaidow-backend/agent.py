import os
from typing import Dict, Any, Optional, Sequence, Annotated
from typing_extensions import TypedDict
from langchain_core.messages import (
    ToolMessage,
    SystemMessage,
    HumanMessage,
    BaseMessage,
    AIMessage,
    AnyMessage,
)
from langchain_core.runnables import RunnableConfig
from langgraph.graph.message import add_messages
from pydantic import SecretStr
from langgraph.graph import StateGraph, END
from langgraph.prebuilt import ToolNode
from langchain_groq import ChatGroq
from tools import SHAIDOW_VOICE, all_tools

agent_model: Optional[ChatGroq] = None
agent_with_tools = None
tool_node = ToolNode(all_tools)

MAX_HISTORY_MESSAGES = 12

DIRECT_INSTRUCTION = (
    f"{SHAIDOW_VOICE}\n"
    "Answer directly in plain text or Markdown using only the conversation and your knowledge. "
    "No tools or functions are available. Never emit a tool call. "
    "If the request requires live data, image generation, or another unavailable action, "
    "explain the limitation without claiming the action succeeded."
)

ROUTER_INSTRUCTION = """You are SHAIDOW's Orchestrator Core, created by Ricky (Md Ayman Iqbal).
Inspect the conversation and route the user's request to the right specialist tool(s):
1. Call `coding_tool` for ANY code, debugging, software architecture, .NET/C#, Python, SQL, or algorithm request.
2. Call `reasoning_tool` for complex analysis, logic puzzles, math, strategy, or deep multi-step questions.
3. Call `mistral_tool` for general knowledge, summaries, definitions, itineraries, or topic overviews.
4. Call `web_search_tool` for current events, live news, recent releases, or real-time facts.
5. Call `search_for_image_tool` when the user asks to see a real photo OR when a real photo enriches a factual topic.
6. Call `generate_image_tool` when the user asks to create, draw, or generate custom AI art, anime, or illustrations.
   - IMPORTANT FOR IMAGE GENERATION: Never refuse requests for fictional, anime, or gaming characters (e.g., Monkey D. Luffy, Valorant agents, etc.). Always fulfill them by calling `generate_image_tool` with a vivid visual description of the character's appearance and style.
   - You MAY call multiple tools in parallel (e.g., `mistral_tool` + `search_for_image_tool`).
   - Always pass a self-contained, detailed `query` (include relevant context from earlier messages so the specialist tool has everything it needs).
   - When calling a tool, do NOT write a text response before the tool call—just emit the tool call directly.
   - ONLY reply directly without tools if the user is greeting you, chatting casually, or asking about your identity as SHAIDOW."""


class AgentState(TypedDict):
    messages: Annotated[list, add_messages]


def initialize_agent():
    global agent_model, agent_with_tools

    groq_api_key = os.getenv("GROQ_API_KEY")
    if not groq_api_key:
        raise ValueError("GROQ_API_KEY environment variable is required.")

    agent_model = ChatGroq(
        model="openai/gpt-oss-20b",
        temperature=0.2,
        api_key=SecretStr(groq_api_key),
    )
    agent_with_tools = agent_model.bind_tools(all_tools, tool_choice="auto")
    return agent_model


def _prepare_trimmed_messages(messages: Sequence[AnyMessage], system_prompt: str) -> list[BaseMessage]:
    """Keeps the system prompt + the most recent MAX_HISTORY_MESSAGES to prevent Groq 413/TPM errors."""
    non_system = [m for m in messages if not isinstance(m, SystemMessage)]
    trimmed = list(non_system[-MAX_HISTORY_MESSAGES:])
    # Ensure we don't start with an orphaned ToolMessage after slicing
    while trimmed and isinstance(trimmed[0], ToolMessage):
        trimmed.pop(0)
    return [SystemMessage(content=system_prompt.strip())] + trimmed


def _text_history(messages: Sequence[AnyMessage]) -> list[BaseMessage]:
    """Keep conversation turns without replaying tool requests or results."""
    return [
        m for m in messages
        if isinstance(m, HumanMessage) or (
            isinstance(m, AIMessage)
            and not m.tool_calls
            and not m.invalid_tool_calls
            and not m.additional_kwargs.get("tool_calls")
            and not m.additional_kwargs.get("function_call")
        )
    ][-MAX_HISTORY_MESSAGES:]


def route_decision(state: AgentState) -> str:
    last_message = state["messages"][-1]
    tool_calls = getattr(last_message, "tool_calls", None) or []
    if isinstance(last_message, AIMessage) and tool_calls:
        return "tools"
    return END


def create_agent_graph(system_prompt: str, checkpointer=None):
    async def router(state: AgentState, config: RunnableConfig) -> Dict[str, Any]:
        if agent_with_tools is None or agent_model is None:
            raise RuntimeError("Agent not initialized. Call initialize_agent() first.")

        combined_router_prompt = f"{ROUTER_INSTRUCTION}\n\n---\n{system_prompt}"
        messages = _prepare_trimmed_messages(state["messages"], combined_router_prompt)

        try:
            response = await agent_with_tools.ainvoke(messages, config=config)
        except Exception as e:
            print(f"--- Router tool-call failed, falling back to direct model: {e} ---")
            # The router prompt mandates delegation, but this model has no tools.
            direct_messages = [SystemMessage(content=DIRECT_INSTRUCTION)] + _text_history(state["messages"])
            response = await agent_model.ainvoke(direct_messages, config=config)

        return {"messages": [response]}

    async def finalize(state: AgentState, config: RunnableConfig) -> Dict[str, Any]:
        if agent_model is None:
            raise RuntimeError("Agent not initialized.")

        messages = state["messages"]
        tool_messages: list[ToolMessage] = []
        for msg in reversed(messages):
            if isinstance(msg, ToolMessage):
                tool_messages.append(msg)
            else:
                break
        tool_messages.reverse()

        specialist_outputs = []
        raw_clean_outputs = []
        image_notices = []
        tool_names_called = []

        for tm in tool_messages:
            content = (tm.content if isinstance(tm.content, str) else str(tm.content)).strip()
            t_name = getattr(tm, "name", "") or "specialist"
            tool_names_called.append(t_name)

            if content.startswith("IMAGE_DATA::") or content.startswith("IMAGE_URL::"):
                image_notices.append("[Visual asset successfully retrieved/generated and displayed below.]")
            else:
                specialist_outputs.append(f"### Reference Data ({t_name}):\n{content}")
                raw_clean_outputs.append(content)

        # FAST PATH 1: Only an image was requested/returned
        if image_notices and not specialist_outputs:
            return {"messages": [AIMessage(content="Here is the visual you requested.")]}

        # FAST PATH 2: Single specialist LLM tool succeeded (and isn't raw web search snippets)
        # Avoids a redundant second LLM generation and cuts response latency in half!
        if len(raw_clean_outputs) == 1 and tool_names_called[0] in (
            "coding_tool",
            "reasoning_tool",
            "mistral_tool",
        ):
            single_result = raw_clean_outputs[0]
            has_error = single_result.startswith(("Error", "Specialist error:", "Groq", "Stability"))
            if not has_error:
                return {"messages": [AIMessage(content=single_result)]}

        # SYNTHESIS PATH: Used when multiple tools ran in parallel, web_search_tool returned raw snippets,
        # or a tool encountered an error that needs intelligent diagnosis.
        history_without_tools = _text_history(messages)

        joined_specialist_data = "\n\n".join(specialist_outputs + image_notices)

        synthesis_instruction = (
            "You are SHAIDOW, a loyal, sharp, pragmatic, and slightly futuristic AI assistant created by Ricky (Md Ayman Iqbal).\n"
            "IMPORTANT RULE: Do NOT call any tools or functions. Tool execution is completely finished.\n\n"
            "Use the following reference data gathered by your sub-engines to answer the user's latest message:\n\n"
            f"{joined_specialist_data}\n\n"
            "Instructions:\n"
            "- Write a clear, well-structured markdown response in SHAIDOW's voice.\n"
            "- Always wrap code snippets inside fenced markdown code blocks with the language specified (e.g., ```python or ```csharp).\n"
            "- Keep all code blocks, complexity analysis, and technical explanations intact.\n"
            "- End with 1-2 concise, proactive next steps."
        )

        synth_messages = [SystemMessage(content=synthesis_instruction)] + history_without_tools

        try:
            final_ai_message = await agent_model.ainvoke(synth_messages, config=config)
            return {"messages": [final_ai_message]}
        except Exception as e:
            print(f"--- Finalize synthesis fallback triggered: {e} ---")
            fallback_text = "\n\n".join(raw_clean_outputs + image_notices) or "Here is the result."
            return {"messages": [AIMessage(content=fallback_text)]}

    workflow = StateGraph(AgentState)
    workflow.add_node("router", router)
    workflow.add_node("tools", tool_node)
    workflow.add_node("finalize", finalize)

    workflow.set_entry_point("router")
    workflow.add_conditional_edges("router", route_decision, {"tools": "tools", END: END})
    workflow.add_edge("tools", "finalize")
    workflow.add_edge("finalize", END)

    return workflow.compile(checkpointer=checkpointer)
