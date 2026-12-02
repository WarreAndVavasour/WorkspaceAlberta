import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from mcp.types import CallToolRequestParams

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp-servers" / "canadabuys"))
os.environ.setdefault("CANADABUYS_LOAD_ENV_FILE", "0")

from mcp_tools import get_mcp_tools
from procurement_core.agent_contract import SERVER_INSTRUCTIONS
from procurement_core.auth import GateError
from procurement_core.service import TOOL_NAMES, call_tool_text
from server_http import _agent_card, handle_call_tool


class AgentContractTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        telemetry = patch("procurement_core.telemetry.capture", return_value=False)
        telemetry.start()
        self.addCleanup(telemetry.stop)

    async def test_guide_matches_discovery_and_dispatch(self):
        guide = json.loads(await call_tool_text("get_server_guide", {}))
        self.assertEqual(guide, _agent_card("https://example.test")["x-workspacealberta"])
        self.assertFalse(guide["a2a_task_execution"])
        self.assertFalse(guide["training"]["automatic_training"])
        self.assertIn("does not submit bids", SERVER_INSTRUCTIONS[:512])
        self.assertEqual({t.name for t in get_mcp_tools(include_hidden=True)}, set(TOOL_NAMES))
        self.assertIn("classify_tender", guide["authentication"]["pro_tools"])
        self.assertIn("classify_tender sends tender clause", SERVER_INSTRUCTIONS)
        self.assertIn("build the requirements board", SERVER_INSTRUCTIONS)

    async def test_listed_tools_are_focused_and_hidden_tools_still_answer(self):
        from mcp_tools import HIDDEN_TOOLS

        listed = {t.name for t in get_mcp_tools()}
        self.assertLessEqual(len(listed), 19)
        self.assertFalse(listed & set(HIDDEN_TOOLS))
        for hidden, replacement in HIDDEN_TOOLS.items():
            self.assertIn(hidden, TOOL_NAMES)
            self.assertIn(replacement, listed)
        for name in ("get_server_guide", "search_opportunities", "get_opportunity_details",
                     "list_deadlines", "daily_bid_brief", "classify_tender", "process_bid_room"):
            self.assertIn(name, listed)
        self.assertIn("days", get_mcp_tools()[[t.name for t in get_mcp_tools()].index("search_opportunities")].input_schema["properties"])
        for name in HIDDEN_TOOLS:
            self.assertNotIn(name, SERVER_INSTRUCTIONS.replace("get_server_guide", ""))
        text = await call_tool_text("check_cohere_status", {})
        self.assertFalse(text.startswith("Error: Unknown tool"))

    async def test_persistent_actions_are_distinguishable_from_search(self):
        tools = {t.name: t for t in get_mcp_tools()}
        for tool in tools.values():
            self.assertTrue(tool.title)
            self.assertEqual(tool.annotations.title, tool.title)
            self.assertTrue(
                (tool.description or "").startswith("Use this when "),
                f"{tool.name} description should start with 'Use this when ': {tool.description!r}",
            )
            self.assertIs(
                tool.input_schema.get("additionalProperties"),
                False,
                f"{tool.name} schema should set additionalProperties=False",
            )
        self.assertTrue(tools["search_opportunities"].annotations.read_only_hint)
        for name in ("set_business_profile", "watch_opportunity", "unwatch_opportunity"):
            self.assertFalse(tools[name].annotations.read_only_hint)
        self.assertTrue(tools["unwatch_opportunity"].annotations.destructive_hint)

    async def test_denied_access_is_a_tool_error_not_success(self):
        with patch("server_http.check_tool_access", side_effect=GateError(401, "Key required")):
            result = await handle_call_tool(None, CallToolRequestParams(
                name="process_bid_room", arguments={"reference": "test"}))
        self.assertTrue(result.is_error)
        self.assertIn("Key required", result.content[0].text)

    async def test_core_failure_is_a_tool_error(self):
        with patch("server_http.check_tool_access", return_value=None), patch(
            "server_http.call_tool_text_and_structured",
            new=AsyncMock(return_value=("Error: upstream unavailable", None))
        ):
            result = await handle_call_tool(None, CallToolRequestParams(
                name="search_opportunities", arguments={}))
        self.assertTrue(result.is_error)
        self.assertEqual(result.content[0].text, "Error: upstream unavailable")


if __name__ == "__main__":
    unittest.main()
