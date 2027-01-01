import unittest
from unittest.mock import AsyncMock, patch

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

import agent


class RouterTests(unittest.IsolatedAsyncioTestCase):
    async def test_direct_retry_drops_routing_prompt_and_tool_history(self):
        history = [
            HumanMessage(content="Earlier question"),
            AIMessage(content="", tool_calls=[{"name": "coding_tool", "args": {"query": "old"}, "id": "1"}]),
            ToolMessage(content="raw result", tool_call_id="1"),
            AIMessage(content="Earlier answer"),
            HumanMessage(content="Explain that code"),
        ]
        with patch.object(agent, "agent_with_tools", AsyncMock()) as router, \
             patch.object(agent, "agent_model", AsyncMock()) as direct:
            router.ainvoke.side_effect = RuntimeError("tool request failed")
            direct.ainvoke.return_value = AIMessage(content="Direct answer")
            graph = agent.create_agent_graph("Always delegate code.")
            result = await graph.ainvoke({"messages": history})

        self.assertIn("Always delegate code.", router.ainvoke.call_args.args[0][0].content)
        direct.ainvoke.assert_awaited_once()
        retry = direct.ainvoke.call_args.args[0]
        self.assertIsInstance(retry[0], SystemMessage)
        self.assertNotIn("Always delegate code.", retry[0].content)
        self.assertNotIn(agent.ROUTER_INSTRUCTION, retry[0].content)
        self.assertEqual([m.content for m in retry[1:]], ["Earlier question", "Earlier answer", "Explain that code"])
        self.assertEqual(result["messages"][-1].content, "Direct answer")

    async def test_successful_route_does_not_retry(self):
        with patch.object(agent, "agent_with_tools", AsyncMock()) as router, \
             patch.object(agent, "agent_model", AsyncMock()) as direct:
            router.ainvoke.return_value = AIMessage(content="Hello!")
            graph = agent.create_agent_graph("")
            result = await graph.ainvoke({"messages": [HumanMessage(content="Hi")]})

        direct.ainvoke.assert_not_awaited()
        self.assertEqual(result["messages"][-1].content, "Hello!")
