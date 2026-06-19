import asyncio
import importlib.util
import sys
import types
import unittest
from pathlib import Path

from pydantic import Field
from pydantic.dataclasses import dataclass as pydantic_dataclass


def _install_astrbot_stubs():
    astrbot = types.ModuleType("astrbot")
    aiohttp = types.ModuleType("aiohttp")
    astrbot_api = types.ModuleType("astrbot.api")
    astrbot_api_star = types.ModuleType("astrbot.api.star")
    astrbot_core = types.ModuleType("astrbot.core")
    astrbot_core_agent = types.ModuleType("astrbot.core.agent")
    astrbot_core_agent_run_context = types.ModuleType("astrbot.core.agent.run_context")
    astrbot_core_agent_tool = types.ModuleType("astrbot.core.agent.tool")
    astrbot_core_astr_agent_context = types.ModuleType(
        "astrbot.core.astr_agent_context"
    )

    class Logger:
        def __init__(self):
            self.messages = []

        def _record(self, level, message, *args, **kwargs):
            self.messages.append((level, str(message)))

        def debug(self, message, *args, **kwargs):
            self._record("debug", message, *args, **kwargs)

        def info(self, message, *args, **kwargs):
            self._record("info", message, *args, **kwargs)

        def warning(self, message, *args, **kwargs):
            self._record("warning", message, *args, **kwargs)

        def error(self, message, *args, **kwargs):
            self._record("error", message, *args, **kwargs)

    class Context:
        def __init__(self):
            self.tools = []

        def add_llm_tools(self, *tools):
            self.tools.extend(tools)

    class Star:
        def __init__(self, context):
            self.context = context

    def register(*args, **kwargs):
        def decorator(cls):
            return cls

        return decorator

    @pydantic_dataclass
    class FunctionTool:
        name: str = ""
        description: str = ""
        parameters: dict = Field(default_factory=dict)
        handler_module_path: str | None = None
        active: bool = True

        def __class_getitem__(cls, item):
            return cls

    class ContextWrapper:
        pass

    class AstrAgentContext:
        pass

    class SharedPreference:
        temporary_cache = {"_ws_favicon": {}}

    class ClientError(Exception):
        pass

    class ClientTimeout:
        def __init__(self, total=None):
            self.total = total

    aiohttp.ClientError = ClientError
    aiohttp.ClientTimeout = ClientTimeout
    aiohttp.ClientSession = object

    astrbot_api.logger = Logger()
    astrbot_api_star.Context = Context
    astrbot_api_star.Star = Star
    astrbot_api_star.register = register
    astrbot_core.sp = SharedPreference()
    astrbot_core_agent_run_context.ContextWrapper = ContextWrapper
    astrbot_core_agent_tool.FunctionTool = FunctionTool
    astrbot_core_agent_tool.ToolExecResult = str
    astrbot_core_astr_agent_context.AstrAgentContext = AstrAgentContext

    sys.modules["astrbot"] = astrbot
    sys.modules.setdefault("aiohttp", aiohttp)
    sys.modules["astrbot.api"] = astrbot_api
    sys.modules["astrbot.api.star"] = astrbot_api_star
    sys.modules["astrbot.core"] = astrbot_core
    sys.modules["astrbot.core.agent"] = astrbot_core_agent
    sys.modules["astrbot.core.agent.run_context"] = astrbot_core_agent_run_context
    sys.modules["astrbot.core.agent.tool"] = astrbot_core_agent_tool
    sys.modules["astrbot.core.astr_agent_context"] = astrbot_core_astr_agent_context


def _load_plugin_module():
    _install_astrbot_stubs()
    module_path = Path(__file__).resolve().parents[1] / "main.py"
    spec = importlib.util.spec_from_file_location("tavily_lb_main", module_path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class FakeTavilyClient:
    def __init__(self, module, config, responses):
        self.module = module
        self.config = config
        self.key_manager = module.TavilyKeyManager()
        self.responses = responses
        self.calls = []
        self.client = module.TavilyClient(config, self.key_manager)

    async def request_json(self, endpoint, key, payload, *, timeout_seconds, all_keys):
        self.calls.append(key)
        response = self.responses[key].pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    async def search(self, payload):
        self.client._request_json = self.request_json
        return await self.client.search(payload)


class TavilyLoadBalanceTests(unittest.TestCase):
    def test_plugin_registers_expected_tools(self):
        module = _load_plugin_module()
        context = sys.modules["astrbot.api.star"].Context()
        module.TavilyLoadBalancePlugin(context, {"tavily_keys": ["key-1"]})
        self.assertEqual(
            [tool.name for tool in context.tools],
            ["web_search_tavily_lb", "tavily_extract_web_page_lb"],
        )

    def test_432_fails_over_to_second_key_and_uses_quota_cooldown(self):
        module = _load_plugin_module()
        key1 = "tvly-first-1111"
        key2 = "tvly-second-2222"
        config = {
            "tavily_keys": [key1, key2],
            "cooldown_seconds": 9,
            "quota_cooldown_seconds": 99,
            "request_timeout": 1,
        }
        fake = FakeTavilyClient(
            module,
            config,
            {
                key1: [
                    module.TavilyAPIError(
                        432,
                        "quota",
                        retryable=True,
                        detail="usage limit",
                    )
                ],
                key2: [
                    {
                        "results": [
                            {
                                "title": "ok",
                                "url": "https://e.test",
                                "content": "hit",
                            }
                        ]
                    }
                ],
            },
        )

        results = asyncio.run(fake.search({"query": "x"}))

        self.assertEqual([result.title for result in results], ["ok"])
        self.assertEqual(fake.calls, [key1, key2])
        remaining = fake.key_manager.cooldown_until[key1] - module.time.monotonic()
        self.assertGreater(remaining, 90)

    def test_429_fails_over_to_second_key(self):
        module = _load_plugin_module()
        key1 = "tvly-first-1111"
        key2 = "tvly-second-2222"
        config = {
            "tavily_keys": [key1, key2],
            "cooldown_seconds": 30,
            "quota_cooldown_seconds": 99,
            "request_timeout": 1,
        }
        fake = FakeTavilyClient(
            module,
            config,
            {
                key1: [
                    module.TavilyAPIError(
                        429,
                        "rate limit",
                        retryable=True,
                        detail="rate limited",
                    )
                ],
                key2: [
                    {
                        "results": [
                            {
                                "title": "ok",
                                "url": "https://e.test",
                                "content": "hit",
                            }
                        ]
                    }
                ],
            },
        )

        results = asyncio.run(fake.search({"query": "x"}))

        self.assertEqual([result.title for result in results], ["ok"])
        self.assertEqual(fake.calls, [key1, key2])

    def test_400_does_not_fail_over(self):
        module = _load_plugin_module()
        key1 = "tvly-first-1111"
        key2 = "tvly-second-2222"
        config = {"tavily_keys": [key1, key2], "request_timeout": 1}
        fake = FakeTavilyClient(
            module,
            config,
            {
                key1: [
                    module.TavilyAPIError(
                        400,
                        "bad request",
                        retryable=False,
                        detail="bad payload",
                    )
                ],
                key2: [{"results": [{"title": "should-not-call"}]}],
            },
        )

        with self.assertRaises(module.TavilyAPIError) as cm:
            asyncio.run(fake.search({"query": "x"}))

        self.assertEqual(cm.exception.status, 400)
        self.assertEqual(fake.calls, [key1])


if __name__ == "__main__":
    unittest.main()
