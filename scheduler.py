"""Async scheduling lifecycle for Game Daily in a MaiBot plugin.

Two stages are scheduled every day inside the plugin's background task:

* ``push_time - 30 minutes``: generate and persist the report/poster.
* ``push_time``: deliver the prepared report to configured targets.

The task is cancelled and awaited on unload or config reload, so no stale task
keeps running after the plugin is disabled.
"""

from __future__ import annotations

from contextlib import suppress
from datetime import datetime, timedelta
from typing import Awaitable, Callable
import asyncio
import logging

from .config import PluginConfig

PREPARE_LEAD_MINUTES = 30

logger = logging.getLogger(__name__)


class DailyScheduler:
    def __init__(
        self,
        config: PluginConfig,
        prepare_callback: Callable[[], Awaitable[object | None]],
        send_callback: Callable[[], Awaitable[object | None]],
        log=None,
    ) -> None:
        self.config = config
        self.prepare_callback = prepare_callback
        self.send_callback = send_callback
        self.log = log or logger
        self._task: asyncio.Task[None] | None = None
        self._closing = False
        self._prepare_lock = asyncio.Lock()
        self._send_lock = asyncio.Lock()
        self.registration_error = ""
        self.current_attempt = 0

    @property
    def running(self) -> bool:
        return self._prepare_lock.locked() or self._send_lock.locked()

    @property
    def active(self) -> bool:
        return self._task is not None and not self._task.done()

    def _now(self) -> datetime:
        return datetime.now(self.config.timezone)

    def _push_hour_minute(self) -> tuple[int, int]:
        hour_text, minute_text = self.config.push_time.split(":", 1)
        return int(hour_text), int(minute_text)

    def next_times(self, now: datetime | None = None) -> tuple[datetime, datetime]:
        current = now or self._now()
        if current.tzinfo is None:
            current = current.replace(tzinfo=self.config.timezone)
        else:
            current = current.astimezone(self.config.timezone)
        hour, minute = self._push_hour_minute()
        send_at = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if send_at <= current:
            send_at += timedelta(days=1)
        prepare_at = send_at - timedelta(minutes=PREPARE_LEAD_MINUTES)
        return prepare_at, send_at

    async def start(self) -> None:
        if not self.config.enabled:
            self.log.info("每日推送已关闭（plugin.enabled=false）")
            return
        if self.active:
            return
        self._closing = False
        self.registration_error = ""
        self._task = asyncio.create_task(self._loop(), name="gamedaily-scheduler")
        prepare_at, send_at = self.next_times()
        self.log.info(
            "每日推送已启动：%s（%s），下次预生成 %s，下次发送 %s",
            self.config.push_time,
            self.config.timezone_name,
            prepare_at.strftime("%Y-%m-%d %H:%M:%S"),
            send_at.strftime("%Y-%m-%d %H:%M:%S"),
        )

    async def stop(self) -> None:
        self._closing = True
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        self.log.info("每日推送任务已停止")

    async def _sleep_until(self, target: datetime) -> None:
        """Sleep in bounded chunks so wall-clock changes are noticed."""

        while not self._closing:
            now = self._now()
            remaining = (target - now).total_seconds()
            if remaining <= 0:
                return
            await asyncio.sleep(min(remaining, 300.0))

    async def _loop(self) -> None:
        while not self._closing:
            try:
                prepare_at, send_at = self.next_times()
                if prepare_at > self._now():
                    await self._sleep_until(prepare_at)
                if self._closing:
                    return
                await self._run_with_retries(
                    label="预生成日报",
                    callback=self.prepare_callback,
                    lock=self._prepare_lock,
                )
                if self._closing:
                    return
                await self._sleep_until(send_at)
                if self._closing:
                    return
                await self._run_with_retries(
                    label="发送日报",
                    callback=self.send_callback,
                    lock=self._send_lock,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.registration_error = (
                    f"调度循环异常：{type(exc).__name__}: {exc}"
                )
                self.log.error(self.registration_error, exc_info=True)
                await asyncio.sleep(60)

    async def _run_with_retries(
        self,
        *,
        label: str,
        callback: Callable[[], Awaitable[object | None]],
        lock: asyncio.Lock,
    ) -> object | None:
        if self._closing:
            self.log.info("插件正在卸载，跳过本次%s", label)
            return None
        if lock.locked():
            self.log.warning("%s仍在运行，跳过本次触发", label)
            return None
        async with lock:
            attempts = self.config.retry_times + 1
            last_error = ""
            for attempt in range(1, attempts + 1):
                self.current_attempt = attempt
                try:
                    self.log.info("%s开始（第 %s/%s 次）", label, attempt, attempts)
                    result = await callback()
                    if result is None:
                        return None
                    status = str(getattr(result, "status", ""))
                    items = getattr(result, "items", [])
                    sent_targets = getattr(result, "sent_targets", [])
                    if status in {"ok", "no_news"}:
                        return result
                    if items and sent_targets:
                        return result
                    if attempt < attempts:
                        errors = getattr(result, "errors", [])
                        self.log.warning(
                            "%s失败，准备重试：%s",
                            label,
                            "; ".join(str(item) for item in errors[:2]),
                        )
                    else:
                        return result
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    last_error = f"{type(exc).__name__}: {exc}"
                    self.log.error("%s异常：%s", label, last_error, exc_info=True)
                    if attempt >= attempts:
                        break
                if self._closing:
                    return None
                await asyncio.sleep(min(30.0, 8.0 * attempt))
            self.log.error("%s重试结束仍未成功：%s", label, last_error)
            return None

    def status(self) -> dict:
        next_prepare: datetime | None = None
        next_run: datetime | None = None
        if self.config.enabled:
            next_prepare, next_run = self.next_times()
        return {
            "enabled": self.config.enabled,
            "registered": self.active,
            "next_prepare": next_prepare,
            "next_run": next_run,
            "push_time": self.config.push_time,
            "timezone": self.config.timezone_name,
            "running": self.running,
            "error": self.registration_error,
        }


def format_next_run(value: datetime | None) -> str:
    if value is None:
        return "未安排"
    return value.strftime("%Y-%m-%d %H:%M:%S")
