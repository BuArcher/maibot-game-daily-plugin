from __future__ import annotations

import asyncio
import logging
import tempfile
import unittest
from pathlib import Path

from maibot_sdk.components import collect_components

from maibot_game_daily_plugin.config import PushTarget
from maibot_game_daily_plugin.plugin import GameDailyPlugin


class FakePaths:
    def __init__(self, base: Path):
        self.data_dir = base / "data"
        self.runtime_dir = base / "runtime"


class FakeLogger:
    def __getattr__(self, name):
        return getattr(logging.getLogger("test.plugin"), name)


class FakeLLM:
    async def get_available_models(self):
        return ["utils", "replyer"]

    async def generate(self, **kwargs):
        return {"success": True, "response": "ok", "model": "mock", "model_name": "mock"}


class FakeSend:
    def __init__(self):
        self.texts: list[tuple[str, str]] = []
        self.images: list[tuple[str, str]] = []

    async def text(self, text, stream_id, **kwargs):
        self.texts.append((stream_id, text))
        return True

    async def image(self, image_base64, stream_id, **kwargs):
        self.images.append((stream_id, image_base64))
        return True


class FakeChat:
    async def get_stream_by_group_id(self, group_id, platform="qq"):
        return {"stream_id": f"stream-{platform}-group-{group_id}"}

    async def get_stream_by_user_id(self, user_id, platform="qq"):
        return None

    async def open_session(self, **kwargs):
        return {
            "success": True,
            "stream_id": f"stream-{kwargs['platform']}-{kwargs['chat_type']}-{kwargs.get('group_id') or kwargs.get('user_id')}",
        }


class FakeContext:
    def __init__(self, base: Path):
        self.logger = FakeLogger()
        self.paths = FakePaths(base)
        self.llm = FakeLLM()
        self.send = FakeSend()
        self.chat = FakeChat()


class PluginLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.plugin = GameDailyPlugin()
        self.ctx = FakeContext(Path(self.tmp.name))
        self.plugin._set_context(self.ctx)
        default = GameDailyPlugin.build_default_config()
        default["plugin"]["enabled"] = True
        default["push"]["push_time"] = "23:59"
        default["ai"]["ai_use_host_provider"] = True
        self.plugin.set_plugin_config(default)

    async def asyncTearDown(self):
        await self.plugin.on_unload()

    async def test_lifecycle_and_scheduler_cleanup(self):
        await self.plugin.on_load()
        self.assertTrue(self.plugin._loaded)
        self.assertIsNotNone(self.plugin._cfg)
        self.assertTrue(self.plugin._cfg.ai_host_available)
        self.assertTrue(self.plugin._scheduler.active)
        await self.plugin.on_unload()
        self.assertFalse(self.plugin._loaded)
        self.assertIsNone(self.plugin._scheduler)
        self.assertIsNone(self.plugin._storage)

    async def test_target_command_and_resolution(self):
        await self.plugin.on_load()
        ok, _, _ = await self.plugin.cmd_gamedaily_target(
            stream_id="s1",
            message={"platform": "qq", "message_info": {"group_info": {"group_id": "123"}}},
        )
        self.assertTrue(ok)
        self.assertTrue(any("s1" in text and "目标选择器" in text for _, text in self.ctx.send.texts))
        group_stream = await self.plugin._resolve_target_stream(
            PushTarget(platform="qq", type="group", id="123", name="群")
        )
        self.assertEqual(group_stream, "stream-qq-group-123")
        user_stream = await self.plugin._resolve_target_stream(
            PushTarget(platform="qq", type="user", id="456")
        )
        self.assertEqual(user_stream, "stream-qq-private-456")

    async def test_config_update_restarts_scheduler(self):
        await self.plugin.on_load()
        old_scheduler = self.plugin._scheduler
        data = self.plugin.get_plugin_config_data()
        data["push"]["push_time"] = "23:58"
        self.plugin.set_plugin_config(data)
        await self.plugin.on_config_update("self", data, "1.0.0")
        self.assertIsNot(self.plugin._scheduler, old_scheduler)
        self.assertTrue(self.plugin._scheduler.active)
        self.assertEqual(self.plugin._cfg.push_time, "23:58")

    async def test_slow_commands_run_in_background(self):
        from contextlib import asynccontextmanager

        class SlowService:
            def __init__(self):
                self.started = asyncio.Event()

            @asynccontextmanager
            async def exclusive(self, mode):
                yield

            async def generate(self, **kwargs):
                self.started.set()
                await asyncio.Event().wait()

        await self.plugin.on_load()
        slow = SlowService()
        self.plugin._service = slow  # type: ignore[assignment]
        ok, message, _ = await asyncio.wait_for(
            self.plugin.cmd_gamedaily(stream_id="s1"), timeout=0.5
        )
        self.assertTrue(ok)
        self.assertIn("已开始", message)
        await asyncio.wait_for(slow.started.wait(), timeout=0.5)
        self.assertTrue(self.plugin._background_tasks)
        await self.plugin.on_unload()
        self.assertFalse(self.plugin._background_tasks)

    def test_tool_declares_long_timeout(self):
        components = collect_components(self.plugin)
        tool = next(c for c in components if c["name"] == "get_game_daily_news")
        self.assertEqual(tool["metadata"].get("timeout_ms"), 600000)


if __name__ == "__main__":
    unittest.main()
