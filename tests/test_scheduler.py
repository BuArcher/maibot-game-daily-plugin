from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from .helpers import make_config

from maibot_game_daily_plugin.models import ReportResult, ReportStats
from maibot_game_daily_plugin.scheduler import DailyScheduler, format_next_run


def make_result(status: str = "ok") -> ReportResult:
    now = datetime.now(timezone.utc)
    return ReportResult(
        status=status,
        items=[],
        stats=ReportStats(),
        source_reports=[],
        started_at=now,
        finished_at=now,
    )


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _scheduler(self, prepare_callback=None, send_callback=None, **overrides):
        cfg = make_config(Path(self.tmp.name), **overrides)
        return DailyScheduler(
            cfg,
            prepare_callback or self._ok_callback,
            send_callback or self._ok_callback,
        )

    async def _ok_callback(self):
        return make_result("ok")

    def test_next_times_before_and_after_push_time(self):
        scheduler = self._scheduler(push_time="08:30")
        tz = ZoneInfo("Asia/Shanghai")
        prepare, send = scheduler.next_times(
            datetime(2026, 10, 18, 7, 0, tzinfo=tz)
        )
        self.assertEqual(prepare.strftime("%Y-%m-%d %H:%M"), "2026-10-18 08:00")
        self.assertEqual(send.strftime("%Y-%m-%d %H:%M"), "2026-10-18 08:30")
        prepare2, send2 = scheduler.next_times(
            datetime(2026, 10, 18, 9, 0, tzinfo=tz)
        )
        self.assertEqual(prepare2.strftime("%Y-%m-%d %H:%M"), "2026-10-19 08:00")
        self.assertEqual(send2.strftime("%Y-%m-%d %H:%M"), "2026-10-19 08:30")

    def test_loaded_inside_lead_window_prepares_immediately(self):
        scheduler = self._scheduler(push_time="08:30")
        tz = ZoneInfo("Asia/Shanghai")
        prepare, send = scheduler.next_times(
            datetime(2026, 10, 18, 8, 15, tzinfo=tz)
        )
        self.assertLessEqual(prepare, datetime(2026, 10, 18, 8, 15, tzinfo=tz))
        self.assertEqual(send.strftime("%H:%M"), "08:30")

    def test_disabled_does_not_start(self):
        scheduler = self._scheduler(enabled=False)
        asyncio.run(scheduler.start())
        self.assertFalse(scheduler.active)
        self.assertFalse(scheduler.status()["registered"])
        self.assertIsNone(scheduler.status()["next_run"])
        asyncio.run(scheduler.stop())

    def test_start_is_idempotent_and_stop_cleans_task(self):
        scheduler = self._scheduler(push_time="23:59")

        async def scenario():
            await scheduler.start()
            task = scheduler._task
            await scheduler.start()
            self.assertIs(scheduler._task, task)
            self.assertTrue(scheduler.active)
            status = scheduler.status()
            self.assertTrue(status["registered"])
            self.assertIsNotNone(status["next_run"])
            self.assertIsNotNone(status["next_prepare"])
            await scheduler.stop()
            self.assertFalse(scheduler.active)
            self.assertFalse(scheduler.status()["registered"])

        asyncio.run(scenario())

    def test_prepare_then_send_called_in_order(self):
        events: list[str] = []

        async def prepare_callback():
            events.append("prepare")
            return make_result("ok")

        async def send_callback():
            events.append("send")
            return make_result("ok")

        scheduler = self._scheduler(
            prepare_callback=prepare_callback,
            send_callback=send_callback,
            push_time="08:30",
        )
        tz = ZoneInfo("Asia/Shanghai")
        calls = 0

        def fake_next_times(now=None):
            nonlocal calls
            calls += 1
            current = now or datetime.now(tz)
            if calls == 1:
                return current - timedelta(seconds=1), current + timedelta(seconds=0.05)
            return current + timedelta(hours=1), current + timedelta(hours=2)

        async def scenario():
            await scheduler.start()
            scheduler.next_times = fake_next_times  # type: ignore[method-assign]
            await asyncio.sleep(0.2)
            await scheduler.stop()

        asyncio.run(scenario())
        self.assertEqual(events, ["prepare", "send"])

    def test_retry_on_failed_send_result(self):
        calls: list[int] = []

        async def callback():
            calls.append(1)
            return make_result("ok" if len(calls) >= 2 else "failed")

        scheduler = self._scheduler(retry_times=1)

        async def fast_sleep(_delay):
            return None

        async def scenario():
            with patch(
                "maibot_game_daily_plugin.scheduler.asyncio.sleep", new=fast_sleep
            ):
                return await scheduler._run_with_retries(
                    label="发送日报",
                    callback=callback,
                    lock=scheduler._send_lock,
                )

        result = asyncio.run(scenario())
        self.assertIsNotNone(result)
        self.assertEqual(result.status, "ok")
        self.assertEqual(len(calls), 2)

    def test_concurrent_trigger_is_skipped(self):
        started = asyncio.Event()
        release = asyncio.Event()
        calls: list[int] = []

        async def callback():
            calls.append(1)
            started.set()
            await release.wait()
            return make_result("ok")

        scheduler = self._scheduler(send_callback=callback)

        async def scenario():
            first = asyncio.create_task(
                scheduler._run_with_retries(
                    label="发送日报",
                    callback=callback,
                    lock=scheduler._send_lock,
                )
            )
            await started.wait()
            second = await scheduler._run_with_retries(
                label="发送日报",
                callback=callback,
                lock=scheduler._send_lock,
            )
            self.assertIsNone(second)
            release.set()
            await first

        asyncio.run(scenario())
        self.assertEqual(len(calls), 1)

    def test_format_next_run(self):
        self.assertEqual(format_next_run(None), "未安排")
        value = datetime(2026, 10, 18, 8, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
        self.assertEqual(format_next_run(value), "2026-10-18 08:30:00")


if __name__ == "__main__":
    unittest.main()
