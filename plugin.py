"""MaiBot 游戏资讯日报插件。

功能：
- 采集公开 RSS/Atom 与 Steam 官方新闻，按时间窗过滤并去重；
- 可选使用 MaiBot 宿主模型或外部 OpenAI 兼容接口生成中文标题/摘要/分类；
- 使用 Pillow 在本地绘制 3:4 竖版游戏资讯海报与 Steam 折扣板块；
- 每日定时推送到配置的群聊/用户，并支持手动命令与 LLM 工具调用。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, ClassVar, List, Literal
import asyncio
import base64

from maibot_sdk import Command, Field, MaiBotPlugin, PluginConfigBase, Tool

from .ai_service import AIService
from .config import PluginConfig, PushTarget
from .models import (
    ReportResult,
    ReportStats,
    prepared_report_from_dict,
    prepared_report_to_dict,
)
from .news_service import DailyReportService, RunBusyError, text_fallback
from .news_sources import NewsFetcher, SteamDealFetcher
from .poster import PosterRenderer
from .scheduler import DailyScheduler, format_next_run
from .storage import Storage

PLUGIN_VERSION = "1.0.0"


class GroupTarget(PluginConfigBase):
    """推送目标：群聊。``name`` 仅用于展示，身份由 platform/type/id 决定。"""

    platform: str = Field(default="", description="平台标识；留空由目标选择器返回实际平台")
    type: Literal["group"] = "group"
    id: str = Field(default="", description="群组 ID")
    name: str = Field(default="", description="显示名称")


class UserTarget(PluginConfigBase):
    """推送目标：私聊用户。``name`` 仅用于展示，身份由 platform/type/id 决定。"""

    platform: str = Field(default="", description="平台标识；留空由目标选择器返回实际平台")
    type: Literal["user"] = "user"
    id: str = Field(default="", description="用户 ID")
    name: str = Field(default="", description="显示名称")


class RSSSourceEntry(PluginConfigBase):
    """自定义 RSS/Atom 新闻源条目。"""

    enabled: bool = Field(default=True, description="启用该 RSS 源")
    name: str = Field(default="", description="显示名称；留空使用域名")
    url: str = Field(default="", description="RSS / Atom 地址（http/https）")
    category: str = Field(default="综合", description="默认分类")
    weight: float = Field(default=1.0, ge=0.1, le=3.0, description="来源权重 0.1～3.0")
    id: str = Field(default="", description="可选来源 ID；留空自动生成")


class PluginSectionConfig(PluginConfigBase):
    """插件基础配置。"""

    __ui_label__ = "插件"
    __ui_icon__ = "package"
    __ui_order__ = 0

    enabled: bool = Field(
        default=True,
        description="启用插件与每日定时推送；关闭后不会注册定时任务，手动命令仍可用于调试",
    )
    config_version: str = Field(default=PLUGIN_VERSION, description="配置版本")


class PushSectionConfig(PluginConfigBase):
    """定时推送配置。"""

    __ui_label__ = "定时推送"
    __ui_icon__ = "send"
    __ui_order__ = 1

    push_time: str = Field(
        default="08:30",
        description="每日推送时间（24 小时制 HH:MM），会提前 30 分钟预生成日报",
        json_schema_extra={"placeholder": "08:30"},
    )
    timezone: str = Field(
        default="Asia/Shanghai",
        description="IANA 时区名，例如 Asia/Shanghai、Asia/Tokyo、UTC",
    )
    push_groups: List[GroupTarget] = Field(
        default_factory=list,
        description="接收每日游戏日报的群聊；在 WebUI 中搜索并选择即可",
        json_schema_extra={
            "x-widget": "target",
            "label": "推送群聊",
            "hint": "搜索并选择要接收日报的群；留空则不向群聊推送",
        },
    )
    push_users: List[UserTarget] = Field(
        default_factory=list,
        description="接收每日游戏日报的私聊用户；在 WebUI 中搜索并选择即可",
        json_schema_extra={
            "x-widget": "target",
            "label": "推送用户",
            "hint": "搜索并选择要接收日报的用户；留空则不向私聊推送",
        },
    )
    no_news_policy: Literal["text", "skip"] = Field(
        default="text",
        description="当天没有合格新闻时的策略：text 发送简短提示；skip 跳过推送并记录状态",
    )
    empty_report_text: str = Field(
        default="今日暂无符合条件的游戏资讯，明天见。",
        description="无新闻提示文案",
    )
    notify_on_failure: bool = Field(
        default=True,
        description="定时生成最终失败时是否向推送目标发送简短失败提示",
    )


class NewsSectionConfig(PluginConfigBase):
    """新闻采集与筛选配置。"""

    __ui_label__ = "新闻"
    __ui_icon__ = "newspaper"
    __ui_order__ = 2

    news_window_hours: int = Field(
        default=24,
        ge=1,
        le=168,
        description="新闻时间范围（小时）",
    )
    include_missing_time: bool = Field(
        default=True,
        description="保留缺少发布时间的新闻（海报标注“时间未标注”）",
    )
    max_news: int = Field(
        default=6,
        ge=4,
        le=6,
        description="海报展示新闻数（4～6 条）",
    )
    max_per_source: int = Field(
        default=2,
        ge=1,
        le=6,
        description="同一来源最多入选条数",
    )
    max_source_items: int = Field(
        default=8,
        ge=1,
        le=30,
        description="单个来源进入打分前的候选上限",
    )
    max_candidates: int = Field(
        default=60,
        ge=10,
        le=200,
        description="去重后候选池上限",
    )
    categories_preferred: List[str] = Field(
        default_factory=lambda: ["发售", "更新", "免费/福利", "电竞", "行业"],
        description="规则排序中加权的偏好分类",
    )
    excluded_keywords: List[str] = Field(
        default_factory=list,
        description="标题或摘要命中任一关键词即丢弃的排除词列表",
    )
    enable_steam_news_api: bool = Field(
        default=True,
        description="启用 Steam 官方公告 API（ISteamNews/GetNewsForApp/v2）",
    )
    steam_appids: List[str] = Field(
        default_factory=lambda: [
            "730",
            "570",
            "578080",
            "1172470",
            "1091500",
            "1245620",
        ],
        description="Steam 官方公告 appid 列表，默认覆盖 CS2、Dota 2、PUBG、Apex、赛博朋克 2077、艾尔登法环",
    )
    disabled_sources: List[str] = Field(
        default_factory=list,
        description="禁用的内置新闻源 ID，例如 steam_store_news、steam_new_releases、steam_api",
    )
    rss_sources: List[RSSSourceEntry] = Field(
        default_factory=list,
        description="附加或覆盖 RSS/Atom 源；URL 与内置源相同时覆盖其名称/分类/权重",
    )


class NetworkSectionConfig(PluginConfigBase):
    """网络请求配置。"""

    __ui_label__ = "网络"
    __ui_icon__ = "globe"
    __ui_order__ = 3

    request_timeout: int = Field(default=20, ge=5, le=120, description="单次请求超时（秒）")
    request_interval: float = Field(
        default=0.5,
        ge=0.0,
        le=10.0,
        description="所有外部请求共享的最小间隔（秒）",
    )
    max_concurrency: int = Field(default=4, ge=1, le=8, description="最大并发请求数")
    retry_times: int = Field(default=2, ge=0, le=3, description="网络/定时任务有限重试次数")
    max_response_bytes: int = Field(
        default=4 * 1024 * 1024,
        ge=256 * 1024,
        le=16 * 1024 * 1024,
        description="单个响应体大小上限（字节）",
    )
    use_proxy_env: bool = Field(
        default=True,
        description="读取 HTTP_PROXY / HTTPS_PROXY 环境变量",
    )
    proxy_url: str = Field(
        default="",
        description="可选固定代理地址（如 http://127.0.0.1:7897）；留空时按 use_proxy_env 读取环境变量",
        json_schema_extra={"placeholder": "http://127.0.0.1:7897"},
    )
    user_agent: str = Field(
        default=(
            "Mozilla/5.0 (compatible; MaiBotGameDaily/1.0; +https://docs.maibot.chat) "
            "MaiBot-GameDaily/1.0"
        ),
        description="外部请求使用的 User-Agent",
    )


class AiSectionConfig(PluginConfigBase):
    """AI 摘要与分类配置。"""

    __ui_label__ = "AI"
    __ui_icon__ = "sparkles"
    __ui_order__ = 4

    ai_enabled: bool = Field(
        default=True,
        description="启用 AI 中文标题/摘要/分类；关闭或失败时自动使用规则模式",
    )
    ai_use_host_provider: bool = Field(
        default=True,
        description="没有外部 API Key 时使用 MaiBot 聊天模型（ctx.llm）",
    )
    ai_host_task: str = Field(
        default="utils",
        description="MaiBot 模型任务名，默认 utils",
    )
    ai_host_model: str = Field(
        default="",
        description="可选的 MaiBot 具体模型名；留空使用任务配置的模型",
    )
    ai_host_max_tokens: int = Field(
        default=8192,
        ge=1024,
        le=32768,
        description="宿主模型单次最大输出 token；给中文摘要与推理留足空间，避免截断返回空内容",
    )
    ai_api_base: str = Field(
        default="https://api.openai.com/v1",
        description="外部 OpenAI 兼容 API Base URL",
    )
    ai_model: str = Field(default="gpt-4o-mini", description="外部 API 模型名")
    ai_api_key: str = Field(
        default="",
        description="外部 AI API Key；留空读取环境变量 ai_api_key_env，不会写入日志或状态输出",
        repr=False,
        json_schema_extra={"x-widget": "password"},
    )
    ai_api_key_env: str = Field(
        default="GAMEDAILY_AI_API_KEY",
        description="读取外部 AI Key 的环境变量名",
    )
    ai_timeout: int = Field(
        default=180,
        ge=10,
        le=600,
        description="AI 请求超时（秒）；宿主模型调用至少按 180 秒执行，避免默认 60 秒 RPC 超时",
    )
    ai_max_input_chars: int = Field(
        default=12000,
        ge=2000,
        le=60000,
        description="单批 AI 输入字符上限",
    )
    ai_batch_size: int = Field(
        default=20,
        ge=1,
        le=50,
        description="AI 批处理条数；使用 MaiBot 宿主模型时插件会自动限制为每批最多 10 条",
    )
    ai_temperature: float = Field(
        default=0.2,
        ge=0.0,
        le=1.0,
        description="AI 生成温度",
    )
    ai_json_mode: bool = Field(
        default=False,
        description="仅当外部 OpenAI 兼容服务支持 response_format=json_object 时开启",
    )
    ai_max_candidates: int = Field(
        default=20,
        ge=5,
        le=60,
        description="送入 AI 的候选新闻数（控制费用与耗时）",
    )


class PosterSectionConfig(PluginConfigBase):
    """海报与去重配置。"""

    __ui_label__ = "海报"
    __ui_icon__ = "image"
    __ui_order__ = 5

    poster_width: int = Field(default=1200, ge=800, le=2400, description="海报宽度")
    poster_height: int = Field(
        default=1600,
        ge=1000,
        le=3200,
        description="海报高度；3:4 竖版，比例不符时会自动校正",
    )
    font_path: str = Field(
        default="",
        description="中文字体路径（可选）；留空自动检测 Noto Sans CJK / 思源黑体 / 微软雅黑等",
    )
    output_dir: str = Field(
        default="",
        description="海报输出目录（相对插件数据目录）；留空使用 data_dir/posters",
    )
    keep_posters_days: int = Field(
        default=7,
        ge=1,
        le=365,
        description="只清理本插件生成的 gamedaily-*.png / preview-*.png",
    )
    send_caption: bool = Field(default=True, description="图片后附带简短文字摘要")
    send_text_fallback: bool = Field(
        default=True,
        description="海报生成/发送失败时发送文字版",
    )
    dedupe_retention_days: int = Field(
        default=30,
        ge=1,
        le=3650,
        description="去重记录保留天数",
    )
    steam_deal_cooldown_days: int = Field(
        default=7,
        ge=1,
        le=30,
        description="同一款 Steam 折扣游戏尽量不在这 N 天内重复出现",
    )


class GameDailyPluginConfig(PluginConfigBase):
    """游戏资讯日报插件配置。"""

    plugin: PluginSectionConfig = Field(default_factory=PluginSectionConfig)
    push: PushSectionConfig = Field(default_factory=PushSectionConfig)
    news: NewsSectionConfig = Field(default_factory=NewsSectionConfig)
    network: NetworkSectionConfig = Field(default_factory=NetworkSectionConfig)
    ai: AiSectionConfig = Field(default_factory=AiSectionConfig)
    poster: PosterSectionConfig = Field(default_factory=PosterSectionConfig)


class GameDailyPlugin(MaiBotPlugin):
    """游戏资讯日报插件。"""

    config_model: ClassVar[type[PluginConfigBase] | None] = GameDailyPluginConfig

    def __init__(self) -> None:
        super().__init__()
        self._lock: asyncio.Lock | None = None
        self._cfg: PluginConfig | None = None
        self._storage: Storage | None = None
        self._service: DailyReportService | None = None
        self._scheduler: DailyScheduler | None = None
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._loaded = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def on_load(self) -> None:
        """加载插件、初始化数据库与定时任务。"""

        self._lock = asyncio.Lock()
        async with self._lock:
            await self._apply_config()
            if self._service is not None:
                await self._service.purge_old_records()
            self._loaded = True
            self._log_startup()

    async def on_unload(self) -> None:
        """停止后台任务并关闭数据库。"""

        lock = self._lock or asyncio.Lock()
        async with lock:
            scheduler = self._scheduler
            if scheduler is not None:
                await scheduler.stop()
                self._scheduler = None
            await self._cancel_background_tasks()
            storage = self._storage
            if storage is not None:
                await asyncio.to_thread(storage.close)
                self._storage = None
            self._service = None
            self._cfg = None
            self._loaded = False
            self.ctx.logger.info("游戏资讯日报插件已卸载")

    async def on_config_update(
        self, scope: str, config_data: dict[str, Any], version: str
    ) -> None:
        """配置热重载：重建运行组件并重启定时任务。"""

        del scope
        del config_data
        lock = self._lock or asyncio.Lock()
        async with lock:
            await self._apply_config()
            self._log_startup()
            self.ctx.logger.info("游戏资讯日报配置已更新：version=%s", version)

    async def _apply_config(self) -> None:
        if self._scheduler is not None:
            await self._scheduler.stop()
            self._scheduler = None
        cfg = PluginConfig.from_mapping(
            self.get_plugin_config_data(),
            self.ctx.paths.data_dir,
            self.ctx.logger,
        )
        await self._refresh_ai_availability(cfg)
        for warning in cfg.warnings:
            self.ctx.logger.warning(warning)
        if self._storage is None:
            self._storage = Storage(cfg.db_path, self.ctx.logger)
        ai = AIService(cfg, self.ctx.logger)
        ai.set_provider_chat(self._host_provider_chat)
        poster = PosterRenderer(cfg, self.ctx.logger)
        service = DailyReportService(
            cfg,
            self._storage,
            NewsFetcher(cfg, self.ctx.logger),
            ai,
            poster,
            self.ctx.logger,
            deals_fetcher=SteamDealFetcher(cfg, self.ctx.logger),
        )
        scheduler = DailyScheduler(
            cfg,
            self._prepare_pipeline,
            self._scheduled_pipeline,
            self.ctx.logger,
        )
        self._cfg = cfg
        self._service = service
        self._scheduler = scheduler
        await scheduler.start()

    def _log_startup(self) -> None:
        cfg = self._cfg
        if cfg is None:
            return
        if cfg.ai_api_key:
            ai_mode = f"外部 API（{cfg.ai_model}）"
        elif cfg.ai_enabled and cfg.ai_use_host_provider and cfg.ai_host_available:
            ai_mode = f"MaiBot 模型（任务 {cfg.ai_host_task}）"
        else:
            ai_mode = "规则模式"
        self.ctx.logger.info(
            "游戏资讯日报已加载：定时=%s %s %s，推送目标=%s，AI=%s，海报=%sx%s",
            cfg.enabled,
            cfg.push_time,
            cfg.timezone_name,
            len(cfg.push_targets),
            ai_mode,
            cfg.poster_width,
            cfg.poster_height,
        )

    async def _refresh_ai_availability(self, cfg: PluginConfig) -> None:
        if not cfg.ai_enabled or not cfg.ai_use_host_provider:
            cfg.ai_host_available = False
            return
        try:
            models = await self.ctx.llm.get_available_models()
            cfg.ai_host_available = bool(models)
        except Exception as exc:  # noqa: BLE001
            cfg.ai_host_available = False
            message = cfg.redact(f"{type(exc).__name__}: {exc}")
            self.ctx.logger.warning("检测 MaiBot 可用模型失败，将使用规则模式：%s", message)

    async def _host_provider_chat(self, messages: list[dict[str, Any]]) -> str:
        """使用 MaiBot 宿主模型生成文本，失败时由 AIService 回退规则模式。"""

        cfg = self._cfg
        if cfg is None:
            raise RuntimeError("插件配置尚未加载")
        host_timeout = max(int(cfg.ai_timeout), 180)
        kwargs: dict[str, Any] = {
            "prompt": messages,
            "task_name": cfg.ai_host_task or "utils",
            "temperature": cfg.ai_temperature,
            "max_tokens": cfg.ai_host_max_tokens,
            "timeout_ms": host_timeout * 1000,
        }
        if cfg.ai_host_model.strip():
            kwargs["model_name"] = cfg.ai_host_model.strip()
        try:
            raw = await asyncio.wait_for(
                self.ctx.llm.generate(**kwargs),
                timeout=host_timeout + 5,
            )
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError as exc:
            raise RuntimeError(f"MaiBot 模型调用超时（{host_timeout} 秒）") from exc
        result = self._unwrap_result(raw)
        if not isinstance(result, dict):
            raise RuntimeError("MaiBot 模型返回格式异常")
        if not bool(result.get("success", False)):
            error = str(result.get("error") or "未知错误")
            raise RuntimeError(f"MaiBot 模型调用失败：{error}")
        text = (
            result.get("response")
            or result.get("content")
            or result.get("text")
            or ""
        )
        if not isinstance(text, str) or not text.strip():
            raise RuntimeError("MaiBot 模型返回空内容（可能达到 max_tokens 限制）")
        return text.strip()

    @staticmethod
    def _unwrap_result(value: Any) -> Any:
        current = value
        while (
            isinstance(current, dict)
            and isinstance(current.get("result"), dict)
            and "response" not in current
        ):
            current = current["result"]
        return current

    # ------------------------------------------------------------------
    # Delivery helpers
    # ------------------------------------------------------------------
    async def _send_text(self, stream_id: str, text: str) -> bool:
        if not stream_id or not text:
            return False
        try:
            ok = await asyncio.wait_for(
                self.ctx.send.text(text, stream_id), timeout=90
            )
            if not ok:
                self.ctx.logger.warning("文本发送失败：stream_id=%s", stream_id)
            return bool(ok)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            message = self._redact(f"{type(exc).__name__}: {exc}")
            self.ctx.logger.error("文本发送异常：stream_id=%s，%s", stream_id, message)
            return False

    async def _send_image(self, stream_id: str, image_path: Path) -> bool:
        if not stream_id or not image_path.is_file():
            return False
        try:
            data = await asyncio.to_thread(image_path.read_bytes)
            image_base64 = base64.b64encode(data).decode("ascii")
            ok = await asyncio.wait_for(
                self.ctx.send.image(image_base64, stream_id), timeout=120
            )
            if not ok:
                self.ctx.logger.warning("图片发送失败：stream_id=%s", stream_id)
            return bool(ok)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            message = self._redact(f"{type(exc).__name__}: {exc}")
            self.ctx.logger.error("图片发送异常：stream_id=%s，%s", stream_id, message)
            return False

    def _redact(self, text: str) -> str:
        cfg = self._cfg
        return cfg.redact(text) if cfg is not None else text

    async def _deliver_to_stream(
        self,
        result: ReportResult,
        stream_id: str,
        *,
        include_caption: bool = True,
        extra_text: str = "",
    ) -> bool:
        cfg = self._cfg
        if cfg is None:
            return False
        poster_path = Path(result.poster_path) if result.poster_path else None
        if poster_path is not None and poster_path.is_file():
            if await self._send_image(stream_id, poster_path):
                if include_caption and cfg.send_caption and result.caption:
                    await self._send_text(stream_id, result.caption)
                if extra_text:
                    await self._send_text(stream_id, extra_text)
                return True
            self.ctx.logger.warning("海报发送失败，尝试发送文字版")
        if cfg.send_text_fallback:
            text = text_fallback(result, cfg)
        elif result.caption:
            text = result.caption
        else:
            text = ""
        if extra_text:
            text = f"{text}\n{extra_text}" if text else extra_text
        if not text:
            return False
        return await self._send_text(stream_id, text)

    @staticmethod
    def _extract_stream_id(value: Any) -> str:
        if isinstance(value, dict):
            for key in ("stream_id", "session_id"):
                candidate = str(value.get(key) or "").strip()
                if candidate:
                    return candidate
            stream = value.get("stream")
            if isinstance(stream, dict):
                return GameDailyPlugin._extract_stream_id(stream)
            result = value.get("result")
            if isinstance(result, dict):
                return GameDailyPlugin._extract_stream_id(result)
        return ""

    async def _resolve_target_stream(self, target: PushTarget) -> str:
        platform = target.platform or "qq"
        if target.type == "group":
            stream = await self.ctx.chat.get_stream_by_group_id(
                target.id, platform=platform
            )
        else:
            stream = await self.ctx.chat.get_stream_by_user_id(
                target.id, platform=platform
            )
        stream_id = self._extract_stream_id(stream)
        if stream_id:
            return stream_id
        if target.type == "group":
            opened = await self.ctx.chat.open_session(
                platform=platform,
                chat_type="group",
                group_id=target.id,
            )
        else:
            opened = await self.ctx.chat.open_session(
                platform=platform,
                chat_type="private",
                user_id=target.id,
            )
        if isinstance(opened, dict) and opened.get("success") is False:
            self.ctx.logger.warning(
                "打开目标会话失败：%s，%s", target.label, opened.get("error", "")
            )
            return ""
        return self._extract_stream_id(opened)

    async def _send_text_to_targets(self, targets: list[PushTarget], text: str) -> list[str]:
        sent: list[str] = []
        for target in targets:
            try:
                stream_id = await self._resolve_target_stream(target)
                if not stream_id:
                    self.ctx.logger.warning("推送目标不可用：%s", target.label)
                    continue
                if await self._send_text(stream_id, text):
                    sent.append(target.label)
                    self.ctx.logger.info("提示文本已推送到 %s", target.label)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                message = self._redact(f"{type(exc).__name__}: {exc}")
                self.ctx.logger.error("推送文本到 %s 失败：%s", target.label, message)
            await asyncio.sleep(0.3)
        return sent

    async def _send_targets(
        self, result: ReportResult
    ) -> tuple[list[str], list[dict[str, str]]]:
        cfg = self._cfg
        if cfg is None:
            return [], [{"target": "-", "error": "插件配置尚未加载"}]
        targets = list(cfg.push_targets)
        sent: list[str] = []
        failed: list[dict[str, str]] = []
        if not targets:
            result.errors.append("未配置推送目标，定时推送未发送。")
            self.ctx.logger.warning("未配置推送目标，跳过定时推送")
            return sent, failed
        for target in targets:
            try:
                stream_id = await self._resolve_target_stream(target)
                if not stream_id:
                    failed.append({"target": target.label, "error": "未找到目标会话"})
                    self.ctx.logger.warning("推送目标不可用：%s", target.label)
                    continue
                if await self._deliver_to_stream(result, stream_id, include_caption=True):
                    sent.append(target.label)
                    self.ctx.logger.info("日报已推送到 %s", target.label)
                else:
                    failed.append({"target": target.label, "error": "发送失败"})
                    self.ctx.logger.warning("推送目标发送失败：%s", target.label)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                message = self._redact(f"{type(exc).__name__}: {exc}")[:300]
                failed.append({"target": target.label, "error": message})
                self.ctx.logger.error("推送到 %s 失败：%s", target.label, message)
            await asyncio.sleep(0.4)
        return sent, failed

    # ------------------------------------------------------------------
    # Scheduled pipelines
    # ------------------------------------------------------------------
    async def _prepare_pipeline(self) -> ReportResult:
        """在推送给定时间前 30 分钟生成并持久化日报。"""

        cfg = self._cfg
        service = self._service
        storage = self._storage
        if cfg is None or service is None or storage is None:
            raise RuntimeError("插件尚未完成初始化")
        started = datetime.now(cfg.timezone)
        try:
            async with service.exclusive("prepare"):
                result = await service.generate(
                    mode="scheduled",
                    use_sent_filter=True,
                    make_poster=True,
                    poster_when_empty=False,
                )
                payload = prepared_report_to_dict(result, cfg.timezone)
                payload["prepared_at"] = datetime.now(cfg.timezone).isoformat()
                await asyncio.to_thread(storage.save_prepared_report, payload)
                self.ctx.logger.info(
                    "日报预生成完成：状态=%s，新闻=%s，海报=%s；等待到点发送",
                    result.status,
                    len(result.items),
                    result.poster_path,
                )
                return result
        except RunBusyError as exc:
            self.ctx.logger.warning("日报预生成跳过：%s", exc)
            return ReportResult(
                status="failed",
                items=[],
                stats=ReportStats(),
                source_reports=[],
                started_at=started,
                finished_at=datetime.now(cfg.timezone),
                errors=[str(exc)],
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            message = cfg.redact(f"{type(exc).__name__}: {exc}")
            self.ctx.logger.error("日报预生成异常：%s", message, exc_info=True)
            return ReportResult(
                status="failed",
                items=[],
                stats=ReportStats(),
                source_reports=[],
                started_at=started,
                finished_at=datetime.now(cfg.timezone),
                errors=[message],
            )

    async def _load_prepared_result(self) -> ReportResult | None:
        cfg = self._cfg
        storage = self._storage
        if cfg is None or storage is None:
            return None
        payload = await asyncio.to_thread(storage.load_prepared_report)
        if not payload:
            return None
        prepared_at_raw = payload.get("prepared_at")
        try:
            prepared_at = datetime.fromisoformat(str(prepared_at_raw))
            if prepared_at.tzinfo is None:
                prepared_at = prepared_at.replace(tzinfo=cfg.timezone)
            age = (datetime.now(cfg.timezone) - prepared_at).total_seconds()
        except (TypeError, ValueError):
            age = 999999
        if age < 0 or age > 3 * 3600:
            self.ctx.logger.warning("预生成日报已过期（%.0f 秒前），改为现场生成", age)
            return None
        try:
            return prepared_report_from_dict(payload)
        except Exception:  # noqa: BLE001
            self.ctx.logger.warning("预生成日报数据损坏，改为现场生成", exc_info=True)
            return None

    async def _clear_prepared(self) -> None:
        storage = self._storage
        if storage is None:
            return
        try:
            await asyncio.to_thread(storage.clear_prepared_report)
        except Exception:  # noqa: BLE001
            self.ctx.logger.warning("清理预生成日报失败", exc_info=True)

    async def _scheduled_pipeline(self) -> ReportResult:
        """在设定时间发送预生成日报，必要时现场生成。"""

        cfg = self._cfg
        service = self._service
        storage = self._storage
        scheduler = self._scheduler
        if cfg is None or service is None or storage is None or scheduler is None:
            raise RuntimeError("插件尚未完成初始化")
        started = datetime.now(cfg.timezone)
        try:
            async with service.exclusive("scheduled"):
                result = await self._load_prepared_result()
                if result is None:
                    self.ctx.logger.warning("没有可用预生成日报，现场生成后发送")
                    result = await service.generate(
                        mode="scheduled",
                        use_sent_filter=True,
                        make_poster=True,
                        poster_when_empty=False,
                    )
                result.finished_at = datetime.now(cfg.timezone)

                # 若手动命令已发送预生成中的新闻，避免定时重复推送。
                if result.items:
                    _unsent, dropped = await asyncio.to_thread(
                        storage.filter_unsent, result.items
                    )
                    if dropped:
                        self.ctx.logger.info(
                            "预生成日报中的 %s 条新闻已被手动推送，跳过本次定时重复发送",
                            dropped,
                        )
                        await self._clear_prepared()
                        return result

                if result.fatal_source_error:
                    text = (
                        "游戏日报生成失败：新闻源均不可用或配置错误。\n"
                        + "\n".join(result.errors[:3])
                    )
                    final_attempt = scheduler.current_attempt >= (
                        cfg.retry_times + 1
                    )
                    if cfg.notify_on_failure and final_attempt:
                        result.sent_targets = await self._send_text_to_targets(
                            list(cfg.push_targets), cfg.redact(text)
                        )
                        await self._clear_prepared()
                    if final_attempt:
                        await service.finalize_run(result, "scheduled")
                    return result

                if not result.items:
                    if cfg.no_news_policy == "text":
                        result.sent_targets = await self._send_text_to_targets(
                            list(cfg.push_targets),
                            result.caption or cfg.empty_report_text,
                        )
                    else:
                        self.ctx.logger.info("今日无合格新闻，按配置跳过推送")
                    await service.finalize_run(result, "scheduled")
                    await self._clear_prepared()
                    return result

                if not cfg.push_targets:
                    result.errors.append("未配置推送目标，定时推送未发送。")
                    self.ctx.logger.warning("未配置推送目标，跳过定时推送")
                    await service.finalize_run(result, "scheduled")
                    await self._clear_prepared()
                    return result

                sent, failed = await self._send_targets(result)
                result.sent_targets = sent
                result.failed_targets = failed
                if sent:
                    await service.mark_sent(result)
                if failed and not sent:
                    result.status = "failed"
                    result.errors.append("所有推送目标发送失败")
                    await service.finalize_run(result, "scheduled")
                    return result
                await service.finalize_run(result, "scheduled")
                await service.purge_old_records()
                await self._clear_prepared()
                return result
        except RunBusyError as exc:
            self.ctx.logger.warning("定时日报跳过：%s", exc)
            return ReportResult(
                status="failed",
                items=[],
                stats=ReportStats(),
                source_reports=[],
                started_at=started,
                finished_at=datetime.now(cfg.timezone),
                errors=[str(exc)],
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            message = cfg.redact(f"{type(exc).__name__}: {exc}")
            self.ctx.logger.error("定时日报异常：%s", message, exc_info=True)
            return ReportResult(
                status="failed",
                items=[],
                stats=ReportStats(),
                source_reports=[],
                started_at=started,
                finished_at=datetime.now(cfg.timezone),
                errors=[message],
            )

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------
    @staticmethod
    def _force_requested(raw_message: str, matched_groups: dict[str, Any]) -> bool:
        text = f"{matched_groups.get('arg', '')} {raw_message}".lower()
        return any(token in text for token in ("force", "全部", "强制", "刷新"))

    @staticmethod
    def _preview_suffix(extra: str = "") -> str:
        text = "预览模式：未发送到推送目标，也未写入已发送记录。"
        return f"{extra}\n{text}" if extra else text

    async def _require_ready(self) -> bool:
        if not self._loaded or self._service is None or self._cfg is None:
            self.ctx.logger.warning("插件尚未完成初始化")
            return False
        return True

    def _spawn_background(self, coro: Any, *, name: str) -> None:
        """把耗时任务放到插件后台执行，避免占用 60 秒的命令 RPC 超时。"""

        task = asyncio.create_task(coro, name=name)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _cancel_background_tasks(self) -> None:
        tasks = list(self._background_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._background_tasks.clear()

    @Command(
        "gamedaily",
        description="立即采集游戏资讯并生成日报（发送到当前会话）",
        pattern=r"^/(?:gamedaily|游戏日报)(?:\s+(?P<arg>\S+))?$",
        permission="operator",
    )
    async def cmd_gamedaily(self, stream_id: str = "", **kwargs: Any) -> tuple[bool, str, int]:
        if not await self._require_ready():
            return False, "插件尚未就绪", 1
        service = self._service
        cfg = self._cfg
        assert service is not None and cfg is not None
        matched = kwargs.get("matched_groups")
        if not isinstance(matched, dict):
            matched = {}
        raw_message = str(kwargs.get("raw_message") or "")
        self._spawn_background(
            self._run_gamedaily(
                service, cfg, stream_id, raw_message, matched
            ),
            name="gamedaily-manual",
        )
        return True, "已开始生成游戏日报", 2

    async def _run_gamedaily(
        self,
        service: DailyReportService,
        cfg: PluginConfig,
        stream_id: str,
        raw_message: str,
        matched: dict[str, Any],
    ) -> None:
        await self._send_text(stream_id, "正在采集游戏资讯并生成海报，请稍候…")
        try:
            async with service.exclusive("manual"):
                result = await service.generate(
                    mode="manual",
                    use_sent_filter=not self._force_requested(raw_message, matched),
                    make_poster=True,
                    poster_when_empty=False,
                )
                if result.fatal_source_error:
                    await service.finalize_run(result, "manual")
                    await self._send_text(
                        stream_id,
                        "日报生成失败：\n" + "\n".join(result.errors[:4]),
                    )
                    return
                if not result.items:
                    await service.finalize_run(result, "manual")
                    await self._send_text(
                        stream_id, result.caption or cfg.empty_report_text
                    )
                    return
                delivered = await self._deliver_to_stream(
                    result, stream_id, include_caption=True
                )
                if not delivered:
                    await service.finalize_run(result, "manual")
                    await self._send_text(stream_id, "日报发送失败，请查看插件日志。")
                    return
                result.sent_targets = [stream_id]
                await service.mark_sent(result)
                await service.finalize_run(result, "manual")
                await service.purge_old_records()
        except RunBusyError as exc:
            await self._send_text(stream_id, str(exc))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            message = cfg.redact(f"{type(exc).__name__}: {exc}")
            self.ctx.logger.error("手动日报失败：%s", message, exc_info=True)
            await self._send_text(stream_id, f"日报生成失败：{message}")

    @Command(
        "gamedaily_preview",
        description="生成游戏资讯日报预览海报（不写入已发送记录）",
        pattern=r"^/(?:gamedaily_preview|游戏日报预览)$",
        permission="operator",
    )
    async def cmd_gamedaily_preview(self, stream_id: str = "", **kwargs: Any) -> tuple[bool, str, int]:
        del kwargs
        if not await self._require_ready():
            return False, "插件尚未就绪", 1
        service = self._service
        cfg = self._cfg
        assert service is not None and cfg is not None
        self._spawn_background(
            self._run_gamedaily_preview(service, cfg, stream_id),
            name="gamedaily-preview",
        )
        return True, "已开始生成预览", 2

    async def _run_gamedaily_preview(
        self,
        service: DailyReportService,
        cfg: PluginConfig,
        stream_id: str,
    ) -> None:
        await self._send_text(stream_id, "正在生成预览海报…")
        try:
            async with service.exclusive("preview"):
                result = await service.generate(
                    mode="preview",
                    use_sent_filter=False,
                    make_poster=True,
                    poster_when_empty=True,
                )
                extra = result.stats.summary_text()
                if result.errors:
                    extra += "\n提示：" + "；".join(result.errors[:2])
                delivered = await self._deliver_to_stream(
                    result,
                    stream_id,
                    include_caption=False,
                    extra_text=self._preview_suffix(extra),
                )
                if not delivered:
                    await self._send_text(stream_id, self._preview_suffix(extra))
        except RunBusyError as exc:
            await self._send_text(stream_id, str(exc))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            message = cfg.redact(f"{type(exc).__name__}: {exc}")
            self.ctx.logger.error("预览失败：%s", message, exc_info=True)
            await self._send_text(stream_id, f"预览生成失败：{message}")

    @Command(
        "gamedaily_push",
        description="立即生成游戏资讯日报并推送到配置的推送目标",
        pattern=r"^/gamedaily_push$",
        permission="operator",
    )
    async def cmd_gamedaily_push(self, stream_id: str = "", **kwargs: Any) -> tuple[bool, str, int]:
        del kwargs
        if not await self._require_ready():
            return False, "插件尚未就绪", 1
        service = self._service
        cfg = self._cfg
        assert service is not None and cfg is not None
        if not cfg.push_targets:
            await self._send_text(stream_id, "尚未配置推送目标，请在 WebUI 插件配置的「定时推送」中选择群聊或用户。")
            return False, "未配置推送目标", 1
        self._spawn_background(
            self._run_gamedaily_push(service, cfg, stream_id),
            name="gamedaily-push",
        )
        return True, "已开始推送", 2

    async def _run_gamedaily_push(
        self,
        service: DailyReportService,
        cfg: PluginConfig,
        stream_id: str,
    ) -> None:
        await self._send_text(stream_id, "正在生成并推送到配置的推送目标，请稍候…")
        try:
            async with service.exclusive("manual_push"):
                result = await service.generate(
                    mode="manual",
                    use_sent_filter=True,
                    make_poster=True,
                    poster_when_empty=False,
                )
                if result.fatal_source_error:
                    await service.finalize_run(result, "manual")
                    await self._send_text(stream_id, "日报生成失败：" + "；".join(result.errors[:3]))
                    return
                if not result.items:
                    if cfg.no_news_policy == "text":
                        result.sent_targets = await self._send_text_to_targets(
                            list(cfg.push_targets),
                            result.caption or cfg.empty_report_text,
                        )
                    await service.finalize_run(result, "manual")
                    await self._send_text(stream_id, "今日暂无符合条件的游戏资讯。")
                    return
                sent, failed = await self._send_targets(result)
                result.sent_targets = sent
                result.failed_targets = failed
                if sent:
                    await service.mark_sent(result)
                await service.finalize_run(result, "manual")
                if sent:
                    await service.purge_old_records()
                summary = f"已推送到 {len(sent)} 个目标"
                if failed:
                    summary += f"，失败 {len(failed)} 个"
                await self._send_text(stream_id, summary)
        except RunBusyError as exc:
            await self._send_text(stream_id, str(exc))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            message = cfg.redact(f"{type(exc).__name__}: {exc}")
            self.ctx.logger.error("立即推送失败：%s", message, exc_info=True)
            await self._send_text(stream_id, f"推送失败：{message}")

    @Command(
        "gamedaily_status",
        description="查看游戏资讯日报定时任务与运行状态",
        pattern=r"^/(?:gamedaily_status|游戏日报状态)$",
    )
    async def cmd_gamedaily_status(self, stream_id: str = "", **kwargs: Any) -> tuple[bool, str, int]:
        del kwargs
        try:
            if self._cfg is None or self._storage is None or self._scheduler is None:
                await self._send_text(stream_id, "插件尚未就绪。")
                return False, "插件尚未就绪", 1
            cfg = self._cfg
            scheduler_status = self._scheduler.status()
            latest = await asyncio.to_thread(self._storage.latest_run)
            health = await asyncio.to_thread(self._storage.source_health)
            db_stats = await asyncio.to_thread(self._storage.stats)
            lines = ["游戏日报状态", ""]
            if cfg.enabled:
                lines.append(
                    f"定时推送：开启 · 每天 {cfg.push_time}（{cfg.timezone_name}）"
                )
                lines.append(
                    f"下次预生成：{format_next_run(scheduler_status.get('next_prepare'))}"
                    f" · 下次发送：{format_next_run(scheduler_status.get('next_run'))}"
                )
                lines.append(
                    f"调度任务：{'运行中' if scheduler_status.get('registered') else '未运行'}"
                )
            else:
                lines.append("定时推送：已关闭（plugin.enabled=false）")
            if scheduler_status.get("error"):
                lines.append(f"调度错误：{scheduler_status['error']}")
            targets = cfg.push_targets
            lines.append(
                f"推送目标：{len(targets)} 个"
                + (
                    ""
                    if targets
                    else "（请在 WebUI 插件配置的「定时推送」中选择目标）"
                )
            )
            if cfg.ai_api_key:
                ai_label = f"外部 API（{cfg.ai_model}）"
            elif cfg.ai_enabled and cfg.ai_use_host_provider and cfg.ai_host_available:
                ai_label = f"MaiBot 模型（任务 {cfg.ai_host_task}）"
            elif not cfg.ai_enabled:
                ai_label = "未启用（规则模式）"
            else:
                ai_label = "规则模式（未检测到可用模型或未配置 Key）"
            lines.append(f"AI：{ai_label}")
            lines.append(
                f"已发送去重键：{db_stats['sent_keys']} · 运行记录：{db_stats['runs']}"
            )
            if latest:
                lines.append("")
                lines.append("上次执行：")
                lines.append(
                    f"- 时间：{self._fmt_time(latest.get('started_at'), cfg.timezone)}"
                    f" · 模式：{latest.get('mode')} · 状态：{latest.get('status')}"
                )
                lines.append(
                    f"- 采集 {latest.get('total_collected', 0)} 条 → "
                    f"去重后 {latest.get('total_after_dedupe', 0)} 条 → "
                    f"展示 {latest.get('total_selected', 0)} 条"
                )
                sent_targets = latest.get("sent_targets") or []
                failed_targets = latest.get("failed_targets") or []
                lines.append(
                    f"- 已发送 {len(sent_targets)} 个目标"
                    + (
                        f"，失败 {len(failed_targets)} 个"
                        if failed_targets
                        else ""
                    )
                )
                if latest.get("poster_path"):
                    lines.append(f"- 海报：{Path(str(latest['poster_path'])).name}")
                errors = latest.get("errors") or []
                if errors:
                    lines.append(
                        "- 提示：" + "；".join(str(item) for item in errors[:3])
                    )
                items = latest.get("items") or []
                if items:
                    lines.append("- 最近条目：")
                    for item in items[:3]:
                        lines.append(
                            f"  · [{item.get('category', '综合')}] "
                            f"{item.get('title', '')}"
                        )
            else:
                lines.append("")
                lines.append("上次执行：暂无记录")
            failed_sources = [
                row for row in health if row.get("consecutive_failures")
            ]
            if failed_sources:
                lines.append("")
                lines.append("异常新闻源：")
                for row in failed_sources[:5]:
                    lines.append(
                        f"- {row.get('name')}：连续失败 "
                        f"{row.get('consecutive_failures')} 次"
                        f"（{str(row.get('last_error', ''))[:60]}）"
                    )
            if cfg.warnings:
                lines.append("")
                lines.append("配置提示：" + "；".join(cfg.warnings[:3]))
            text = "\n".join(lines)
            await self._send_text(stream_id, text)
            return True, "已显示状态", 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            message = self._redact(f"{type(exc).__name__}: {exc}")
            self.ctx.logger.error("读取状态失败：%s", message, exc_info=True)
            await self._send_text(stream_id, f"读取状态失败：{message}")
            return False, message, 1

    @Command(
        "gamedaily_test",
        description="测试游戏资讯日报的新闻源、AI 与本地海报生成",
        pattern=r"^/(?:gamedaily_test|游戏日报测试)$",
        permission="operator",
    )
    async def cmd_gamedaily_test(self, stream_id: str = "", **kwargs: Any) -> tuple[bool, str, int]:
        del kwargs
        if not await self._require_ready():
            return False, "插件尚未就绪", 1
        service = self._service
        cfg = self._cfg
        assert service is not None and cfg is not None
        self._spawn_background(
            self._run_gamedaily_test(service, cfg, stream_id),
            name="gamedaily-test",
        )
        return True, "已开始测试", 1

    async def _run_gamedaily_test(
        self,
        service: DailyReportService,
        cfg: PluginConfig,
        stream_id: str,
    ) -> None:
        await self._send_text(
            stream_id,
            "开始测试：将请求全部已启用新闻源（每源 1 条）、AI 与本地海报。",
        )
        try:
            async with service.exclusive("test"):
                result = await service.self_test()
            await self._send_text(stream_id, result.summary())
            if result.poster_path:
                poster = Path(result.poster_path)
                if poster.is_file():
                    await self._send_image(stream_id, poster)
        except RunBusyError as exc:
            await self._send_text(stream_id, str(exc))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            message = cfg.redact(f"{type(exc).__name__}: {exc}")
            self.ctx.logger.error("测试失败：%s", message, exc_info=True)
            await self._send_text(stream_id, f"测试失败：{message}")

    @Command(
        "gamedaily_target",
        description="查看当前会话的 stream_id 与目标信息",
        pattern=r"^/(?:gamedaily_target|游戏日报目标)$",
    )
    async def cmd_gamedaily_target(self, stream_id: str = "", **kwargs: Any) -> tuple[bool, str, int]:
        message = kwargs.get("message")
        if not isinstance(message, dict):
            message = {}
        info = message.get("message_info")
        if not isinstance(info, dict):
            info = {}
        user_info = info.get("user_info")
        if not isinstance(user_info, dict):
            user_info = {}
        group_info = info.get("group_info")
        if not isinstance(group_info, dict):
            group_info = {}
        platform = str(message.get("platform") or "").strip()
        group_id = str(group_info.get("group_id") or message.get("group_id") or "").strip()
        user_id = str(user_info.get("user_id") or message.get("user_id") or "").strip()
        lines = ["当前会话信息：", f"stream_id：{stream_id or '（未知）'}"]
        if platform:
            lines.append(f"platform：{platform}")
        if group_id:
            lines.append(f"group_id：{group_id}")
        if user_id:
            lines.append(f"user_id：{user_id}")
        lines.append("")
        lines.append(
            "请在 WebUI 插件配置的「定时推送」中使用目标选择器选择群聊或用户，无需手抄 ID。"
        )
        text = "\n".join(lines)
        await self._send_text(stream_id, text)
        return True, "已显示当前会话信息", 1

    @staticmethod
    def _fmt_time(value: Any, tz: Any) -> str:
        if not value:
            return "-"
        try:
            parsed = datetime.fromisoformat(str(value))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError):
            return str(value)

    # ------------------------------------------------------------------
    # LLM Tool
    # ------------------------------------------------------------------
    @Tool(
        "get_game_daily_news",
        description=(
            "获取最新游戏资讯文本摘要。当用户询问最近有什么游戏新闻、游戏发售/更新/折扣、"
            "电竞赛事或行业动态时调用。该工具会联网采集公开 RSS/Steam 新闻，可能耗时十几秒；"
            "只返回文本摘要，不发送图片，也不会写入定时推送记录。"
        ),
        timeout_ms=600000,
    )
    async def tool_game_daily_news(self, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        if not await self._require_ready():
            return {"success": False, "content": "游戏资讯插件尚未就绪，请稍后再试。"}
        service = self._service
        cfg = self._cfg
        assert service is not None and cfg is not None
        try:
            async with service.exclusive("tool"):
                result = await service.generate(
                    mode="tool",
                    use_sent_filter=False,
                    make_poster=False,
                    poster_when_empty=False,
                )
            if result.fatal_source_error:
                return {
                    "success": False,
                    "content": "获取游戏资讯失败：" + "；".join(result.errors[:3]),
                }
            if not result.items:
                return {
                    "success": True,
                    "content": result.caption or cfg.empty_report_text,
                }
            text = text_fallback(result, cfg)
            if len(text) > 6000:
                text = text[:5999].rstrip() + "…"
            return {
                "success": True,
                "content": f"游戏资讯摘要（{len(result.items)} 条）：\n{text}",
            }
        except RunBusyError as exc:
            return {"success": False, "content": str(exc)}
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            message = cfg.redact(f"{type(exc).__name__}: {exc}")
            self.ctx.logger.error("工具获取游戏资讯失败：%s", message, exc_info=True)
            return {"success": False, "content": f"获取游戏资讯失败：{message}"}


def create_plugin() -> GameDailyPlugin:
    """创建游戏资讯日报插件实例。"""

    return GameDailyPlugin()
