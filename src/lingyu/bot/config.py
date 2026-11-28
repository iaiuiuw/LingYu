"""常驻自动回复 bot 的配置与本地持久化。

配置以 JSON 存在用户私有目录（默认 ``%APPDATA%\\lingyu\\bot.json``），
可用环境变量 ``WECHAT_BOT_CONFIG`` 指定其他路径。``api_key`` 仅落盘在该
本地私有文件中，不进入仓库、不随包分发。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .recall import parse_keywords as parse_recall_keywords


def default_config_path() -> Path:
    """返回 bot 配置文件路径：WECHAT_BOT_CONFIG 优先，否则 %APPDATA%\\lingyu。"""
    raw = os.environ.get("WECHAT_BOT_CONFIG", "").strip()
    if raw:
        return Path(raw)
    appdata = os.environ.get("APPDATA", "").strip()
    base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
    return base / "lingyu" / "bot.json"


@dataclass
class BotConfig:
    """自动回复运行参数（均可在桌面界面修改）。"""

    # 自动回复总开关。
    enabled: bool = False

    # ---- 触发条件 ----
    reply_private: bool = True   # 私聊：每条入站消息都回复
    trigger_at: bool = True     # 群聊：@我 时回复
    trigger_reply: bool = True  # 群聊：引用/回复我的消息时回复
    # 会话延续：刚被回复过的发送者在该窗口内再次发言也回复（0=关闭）。
    # 用于「回复 A 之后 A 继续补充，机器人接着回」的连续对话。
    continuation_seconds: float = 120.0

    # ---- 作用范围 ----
    # True=所有群；False=仅 groups 白名单内的群。
    all_groups: bool = True
    groups: list[str] = field(default_factory=list)

    # ---- 大模型（OpenAI 兼容 /chat/completions）----
    api_base: str = "https://api.deepseek.com"
    api_key: str = ""
    model: str = "deepseek-chat"
    temperature: float = 0.9
    max_tokens: int = 300
    timeout_seconds: float = 30.0

    # ---- 本地 Codex Agent（默认关闭）----
    # 开启后，普通回复请求交给本机 Codex CLI，可在指定工作区内使用工具。
    agent_enabled: bool = False
    agent_self_reply: bool = False
    agent_workspace: str = ""
    agent_command: str = "codex"
    agent_timeout_seconds: float = 180.0
    agent_session_file: str = ""
    # Codex 子进程的命令执行沙箱；full-access 由用户显式启用。
    agent_sandbox_mode: str = "danger-full-access"
    # 纯触发模式下由 Agent 发送微信消息的协议：mcp 或 http。
    agent_reply_transport: str = "mcp"
    # ---- HTTP Webhook（通用模型发送接口）----
    # 开启后，引擎会自动启动本地 HTTP webhook 服务
    # 任何模型都能通过 HTTP POST 主动发送消息
    webhook_enabled: bool = False
    webhook_port: int = 18765
    webhook_token: str = ''
    # 允许 Agent 通过微信发送文件的根目录；其所有子目录也允许。
    allow_send_dirs: list[str] = field(default_factory=list)


    # ---- 上下文与节流 ----
    context_messages: int = 20       # 送给模型的最近消息条数
    cooldown_seconds: float = 3.0    # 同一会话同一发送者的冷却秒数

    # ---- 人设 ----
    # 用户自定义人设；空串（默认）表示不注入任何人设。
    persona_custom: str = ""

    # ---- 拟人化：让自动回复更像真人 ----
    # 总开关；关闭后恢复「收到即整段回复」的旧行为。
    humanize: bool = True
    # 触发后实际回复的概率（0~1）。1 = 每条都回；越小越像真人（会漏回）。
    reply_probability: float = 0.85
    # 把较长回复拆成多条短消息发出，模拟真人分句连发。
    split_replies: bool = True
    # 单次最多拆成几条。
    split_max_parts: int = 3
    # 仅当回复长度超过该字数才分条（避免把一句短话也拆开）。
    split_min_length: int = 40
    # 分条之间的间隔区间（秒）。
    split_delay_min: float = 0.4
    split_delay_max: float = 1.2

    # ---- 静默：降低存在感，避免打扰 ----
    # 静默时段内不回复任何人（含主动参与）。支持跨零点，如 23:00-08:00。
    quiet_hours_enabled: bool = False
    quiet_hours_start: str = "23:00"
    quiet_hours_end: str = "08:00"
    # 群级节流：每个群在窗口内最多回复多少条，超出则静默（0 = 不限制）。
    group_rate_enabled: bool = True
    group_rate_window_minutes: float = 30.0
    group_rate_max_replies: int = 5

    # ---- 偶发参与（主动水群）----
    # 默认关闭：开启后引擎会周期性检查群聊，偶发主动接一句。
    proactive_enabled: bool = False
    # 检查间隔区间（秒）：每隔这个随机时间检查一次。
    proactive_interval_min: float = 300.0
    proactive_interval_max: float = 900.0
    # 单次检查中实际主动发言的概率。
    proactive_probability: float = 0.1
    # 仅当群里最近这段时间（秒）内有过新消息才考虑主动发言。
    proactive_recent_seconds: float = 600.0
    # 同一群两次主动发言之间的最小间隔（秒）。
    proactive_per_group_cooldown: float = 1800.0

    # ---- 自由活动（定时唤醒已有 Codex 会话）----
    # 与上面的主动水群完全独立：默认关闭；启动后先等待一个随机间隔再触发。
    free_activity_enabled: bool = False
    # 相邻两次自由活动的随机间隔（秒）。默认 2–6 小时。
    free_activity_interval_min: float = 7200.0
    free_activity_interval_max: float = 21600.0
    # 目标微信会话，每行一个；会话必须先已建立过 Codex thread。
    free_activity_targets: str = ""

    # ---- 图像识别（需模型支持视觉）----
    # 关闭时图片只以「[图片]」文本形式进入上下文，不发送图片数据。
    vision_enabled: bool = False
    # 单次请求最多附带几张上下文图片（0 = 不带图）。
    vision_max_images: int = 3

    # ---- 链接解析（检测到链接时自动解析并喂给模型）----
    # 开启后，上下文里出现的链接会被解析（标题/作者/时长/简介），
    # 结果作为「[链接] …」注入模型上下文，让机器人能就链接内容回应。
    link_parse_enabled: bool = True
    # 单次请求最多解析多少个链接（含已缓存的）。
    link_parse_max: int = 3
    # 单个链接的解析超时（秒）。
    link_parse_timeout: float = 20.0
    # Netscape 格式 cookies.txt 的路径（留空 = 不使用）。
    # 微博、小红书等站点会对未带 Cookie 的请求返回 403，yt-dlp 明确要求
    # 「新鲜 cookie（不必登录）」；用浏览器扩展导出一次 cookies.txt 填到这里即可。
    # 注意**抖音不需要**：它另有 a_bogus 签名门槛，走浏览器桥解决（见 bot/douyin.py）。
    link_cookies_file: str = ""
    # 下载音视频并发回当前聊天。默认**关闭**：会向真实聊天发送文件。
    link_download_enabled: bool = False
    # 单次触发最多下载几个链接。
    link_download_max: int = 1
    # 下载目录；空串表示使用默认目录（%APPDATA%\lingyu\downloads）。
    link_download_dir: str = ""
    # 单文件体积上限（MB），超过则跳过下载（0 = 不限制）。
    link_download_max_mb: int = 100
    # 下载目录**总占用**上限（MB）：超出后自动删除最旧的文件，直到降到上限以内。
    # 0 = 不限制。默认 1 GB——长期运行不至于把磁盘吃满，正常使用也很少触发。
    link_download_quota_mb: int = 1024
    # 下载失败后最多尝试几次（含首次，默认 3）。
    # 只对**值得重试**的失败生效：B 站偶发的「Unable to extract initial state」、
    # 超时、连接被重置、5xx 这些换个时机可能就好了；体积超限、图文作品、
    # 站点不支持属于确定性失败，不会白重试，直接放弃。
    link_download_attempts: int = 3
    # 下载最终失败时往聊天里发一句提示（含失败原因），免得链接发出去像石沉大海。
    # 关闭后只写日志。
    link_download_fail_notice: bool = True
    # 附件**没发成功**时最多再试几次（0 = 不重试，默认 2）。
    # 每次重试都会回查数据库确认，两个方向都会用上这个次数：
    #   1) 微信明确拒绝（附件压根没粘上去）→ 整条重来；
    #   2) 附件粘进去了、但回车被微信吞掉（大文件粘贴后微信还在拷原始文件、
    #      生成卡片，这期间的回车会被丢掉）→ 只补按回车、不重新粘贴，
    #      所以**不会重复发送**。
    # 调大更耐折腾，代价是发送失败时占用发送闸门的时间更久。
    link_send_attempts: int = 2
    # X（Twitter）推文额外发一张本地渲染的卡片图（头像/昵称/正文/配图）。
    # 仅对 X 推文生效；推文含视频时还会下载视频一并回发。
    link_tweet_card_enabled: bool = True
    # 推文正文**自动翻译**：外文推文先翻成中文再渲染卡片，译文当正文、
    # 原文缩成灰色小字附在下面。走已配置的大模型；未配 Key 时自动跳过，
    # 卡片仍按原文渲染（不会因为翻译失败而不发卡片）。
    link_tweet_translate: bool = True
    # 译文目标语言。
    link_tweet_translate_target: str = "简体中文"
    # 小红书笔记额外发一张本地渲染的卡片图（与推文卡片同一套版式：
    # 头像/昵称/正文/竖排长图/页脚）。图文笔记只发卡片（不下载原图），
    # 视频笔记在卡片之后再下载视频回发。
    link_xhs_card_enabled: bool = True
    # 识别到链接时先回一句**固定**提示（不经过大模型），让用户知道正在处理。
    # 私聊与群聊都生效（群聊里不必 @ 机器人）。
    link_ack_enabled: bool = True
    # 固定提示的文案；留空则不发送提示。
    link_ack_text: str = "正在解析链接"
    # 发完固定提示后，是否仍让大模型就这条消息接话。
    # 默认 True：私聊等原本会回复的场景保持原样（多一条提示）。
    # 设为 False 则「带链接的消息只回固定提示 + 回发解析结果」，不烧 token。
    link_llm_followup: bool = True
    # 只处理「能真正解析出东西」的媒体站点链接（抖音/B 站/YouTube/X/小红书…）。
    # 购物、团购、新闻、公众号等普通网页链接**不解析、不下载、也不提示失败**——
    # 它们既没有音视频可发，逐条解析只会多一次无用的网络请求和一句噪音。
    link_supported_only: bool = True
    # 白名单之外还想解析的站点（逗号/换行分隔的域名，子域同样命中）。
    # 命中这些域名的链接按「其它媒体」处理，走内置 yt-dlp 通用提取。
    link_extra_sites: str = ""

    # ---- 撤回（违规内容应急下架）----
    # 开启后，聊天里有人发「@机器人 撤回」就会撤回机器人最新发出的媒体消息。
    recall_enabled: bool = True
    # 指令词（逗号分隔）。识别时只认「指令词 + 允许的后缀」（撤回一下 / 撤回吧…），
    # 像「别撤回」「撤回的消息看不到」这类日常对话不会被误判。
    recall_keywords: str = "撤回"
    # 群里是否必须 @ 机器人才算指令（推荐开启，避免把日常聊天里的「撤回」当指令）。
    recall_require_at: bool = True
    # 只允许指定成员下指令（默认 False：群里任何人都能喊停，违规内容越快撤掉越好）。
    recall_admin_only: bool = False
    recall_admins: list[str] = field(default_factory=list)
    # 只撤这个时间窗内发出的消息（微信撤回时限 2 分钟，留点余量）。
    recall_window_seconds: float = 110.0
    # 最多一次撤几条：要撤到媒体，可能得连它后面发的提示一起撤。
    recall_max_messages: int = 2
    # 撤回时顺带取消该会话还没发出去的下载任务（避免刚撤完又冒出来一条）。
    recall_stop_download: bool = True
    # 撤回后是否回一句结果（固定文案，不经过大模型）。
    recall_notice_enabled: bool = True
    recall_ok_text: str = "已撤回上一条消息"
    recall_fail_text: str = "撤回失败，可能需要手动撤回"

    def normalized_api_base(self) -> str:
        """去掉末尾斜杠，便于拼接 /chat/completions。"""
        return self.api_base.strip().rstrip("/")

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "BotConfig":
        """从 dict 构造；忽略未知键、补齐缺失键，容忍旧版本配置。"""
        if not isinstance(data, dict):
            return cls()
        valid = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        clean = {key: value for key, value in data.items() if key in valid}
        config = cls(**clean)
        # 类型纠正，避免坏配置导致后续崩溃。
        config.groups = [str(item) for item in config.groups if str(item).strip()]
        config.context_messages = max(1, int(config.context_messages))
        config.cooldown_seconds = max(0.0, float(config.cooldown_seconds))
        config.continuation_seconds = max(
            0.0, float(config.continuation_seconds)
        )
        config.temperature = float(config.temperature)
        config.max_tokens = max(1, int(config.max_tokens))
        config.timeout_seconds = max(1.0, float(config.timeout_seconds))
        config.agent_enabled = bool(config.agent_enabled)
        config.agent_workspace = str(config.agent_workspace or "").strip()
        config.agent_command = str(config.agent_command or "codex").strip()
        config.agent_timeout_seconds = max(10.0, float(config.agent_timeout_seconds))
        config.agent_session_file = str(config.agent_session_file or "").strip()
        config.agent_sandbox_mode = str(
            config.agent_sandbox_mode or "danger-full-access"
        ).strip().lower()
        if config.agent_sandbox_mode not in {
            "read-only", "workspace-write", "danger-full-access"
        }:
            config.agent_sandbox_mode = "workspace-write"
        config.agent_reply_transport = str(config.agent_reply_transport or "mcp").strip().lower()
        if config.agent_reply_transport not in {"mcp", "http"}:
            config.agent_reply_transport = "mcp"
        config.webhook_enabled = bool(config.webhook_enabled)
        config.webhook_port = max(1, min(65535, int(config.webhook_port or 18765)))
        config.webhook_token = str(config.webhook_token or "").strip()
        raw_send_dirs = config.allow_send_dirs or []
        if isinstance(raw_send_dirs, str):
            raw_send_dirs = raw_send_dirs.splitlines()
        config.allow_send_dirs = [
            str(item).strip() for item in raw_send_dirs if str(item).strip()
        ]

        # 拟人化参数：概率钳制到 [0,1]，条数与间隔取合法范围。
        config.humanize = bool(config.humanize)
        config.reply_probability = min(
            1.0, max(0.0, float(config.reply_probability))
        )
        config.split_replies = bool(config.split_replies)
        config.split_max_parts = max(1, int(config.split_max_parts))
        config.split_min_length = max(0, int(config.split_min_length))
        config.split_delay_min = max(0.0, float(config.split_delay_min))
        config.split_delay_max = max(
            config.split_delay_min, float(config.split_delay_max)
        )
        # 静默 / 节流 / 主动参与参数。
        config.quiet_hours_enabled = bool(config.quiet_hours_enabled)
        config.quiet_hours_start = str(config.quiet_hours_start or "").strip()
        config.quiet_hours_end = str(config.quiet_hours_end or "").strip()
        config.group_rate_enabled = bool(config.group_rate_enabled)
        config.group_rate_window_minutes = max(
            0.0, float(config.group_rate_window_minutes)
        )
        config.group_rate_max_replies = max(0, int(config.group_rate_max_replies))
        config.proactive_enabled = bool(config.proactive_enabled)
        config.proactive_interval_min = max(1.0, float(config.proactive_interval_min))
        config.proactive_interval_max = max(
            config.proactive_interval_min, float(config.proactive_interval_max)
        )
        config.proactive_probability = min(
            1.0, max(0.0, float(config.proactive_probability))
        )
        config.proactive_recent_seconds = max(
            0.0, float(config.proactive_recent_seconds)
        )
        config.proactive_per_group_cooldown = max(
            0.0, float(config.proactive_per_group_cooldown)
        )
        # 自由活动：最短 1 分钟，上限跟随下限；目标按行保存并去重。
        config.free_activity_enabled = bool(config.free_activity_enabled)
        config.free_activity_interval_min = max(
            60.0, float(config.free_activity_interval_min)
        )
        config.free_activity_interval_max = max(
            config.free_activity_interval_min, float(config.free_activity_interval_max)
        )
        raw_targets = config.free_activity_targets or ""
        if isinstance(raw_targets, (list, tuple)):
            target_items = [str(item) for item in raw_targets]
        else:
            target_items = str(raw_targets).splitlines()
        seen_targets: set[str] = set()
        normalized_targets: list[str] = []
        for item in target_items:
            target = str(item).strip()
            if target and target not in seen_targets:
                seen_targets.add(target)
                normalized_targets.append(target)
        config.free_activity_targets = "\n".join(normalized_targets)
        config.vision_enabled = bool(config.vision_enabled)
        config.vision_max_images = max(0, int(config.vision_max_images))
        # 链接解析参数。
        config.link_parse_enabled = bool(config.link_parse_enabled)
        config.link_parse_max = max(0, int(config.link_parse_max))
        config.link_parse_timeout = max(1.0, float(config.link_parse_timeout))
        config.link_cookies_file = str(config.link_cookies_file or "").strip()
        config.link_download_enabled = bool(config.link_download_enabled)
        config.link_download_max = max(0, int(config.link_download_max))
        config.link_download_dir = str(config.link_download_dir or "").strip()
        config.link_download_max_mb = max(0, int(config.link_download_max_mb))
        config.link_download_quota_mb = max(0, int(config.link_download_quota_mb))
        # 至少 1 次（0 会让「下载」这件事直接不执行，语义上说不通）。
        config.link_download_attempts = min(
            10, max(1, int(config.link_download_attempts))
        )
        config.link_download_fail_notice = bool(config.link_download_fail_notice)
        # 重试次数上限给到 10：再多也只是让发送闸门被占更久，收益递减。
        config.link_send_attempts = min(10, max(0, int(config.link_send_attempts)))
        config.link_tweet_card_enabled = bool(config.link_tweet_card_enabled)
        config.link_tweet_translate = bool(config.link_tweet_translate)
        config.link_xhs_card_enabled = bool(config.link_xhs_card_enabled)
        # 目标语言留空即回到默认值——空串会让提示词变成「翻译成」这种半句话。
        config.link_tweet_translate_target = (
            str(config.link_tweet_translate_target or "").strip() or "简体中文"
        )
        config.link_ack_enabled = bool(config.link_ack_enabled)
        # 文案留空即视为「不发提示」，故不做默认值回填（只去空白与换行）。
        config.link_ack_text = " ".join(str(config.link_ack_text or "").split())
        config.link_llm_followup = bool(config.link_llm_followup)
        config.link_supported_only = bool(config.link_supported_only)
        config.link_extra_sites = str(config.link_extra_sites or "").strip()
        # 撤回参数。
        config.recall_enabled = bool(config.recall_enabled)
        # 指令词留空会变成「没有指令」，这与「关掉撤回」重复，故空串回填默认值。
        config.recall_keywords = (
            " ".join(str(config.recall_keywords or "").split()) or "撤回"
        )
        config.recall_require_at = bool(config.recall_require_at)
        config.recall_admin_only = bool(config.recall_admin_only)
        # 手改配置文件时可能把名单写成一行字符串，这里一并兼容。
        raw_admins = config.recall_admins
        if isinstance(raw_admins, str):
            raw_admins = re.split(r"[,，、;；\s]+", raw_admins)
        config.recall_admins = [
            str(item).strip() for item in (raw_admins or []) if str(item).strip()
        ]
        # 超过 120 秒微信就不让撤了，钳到上限免得给出一个做不到的承诺。
        config.recall_window_seconds = min(
            120.0, max(0.0, float(config.recall_window_seconds))
        )
        config.recall_max_messages = min(
            5, max(1, int(config.recall_max_messages))
        )
        config.recall_stop_download = bool(config.recall_stop_download)
        config.recall_notice_enabled = bool(config.recall_notice_enabled)
        config.recall_ok_text = " ".join(str(config.recall_ok_text or "").split())
        config.recall_fail_text = " ".join(
            str(config.recall_fail_text or "").split()
        )
        return config

    def link_extra_site_list(self) -> tuple[str, ...]:
        """白名单之外的站点域名（配置里用逗号/换行分隔）。"""
        raw = re.split(r"[,，、;；\s]+", str(self.link_extra_sites or ""))
        return tuple(item.strip().lower() for item in raw if item.strip())

    def recall_keyword_list(self) -> list[str]:
        """撤回指令词列表。"""
        return parse_recall_keywords(self.recall_keywords)

    def free_activity_target_list(self) -> list[str]:
        """自由活动目标会话；每行一个，兼容手改配置中的列表。"""
        raw = self.free_activity_targets
        items = raw if isinstance(raw, (list, tuple)) else str(raw or "").splitlines()
        result: list[str] = []
        seen: set[str] = set()
        for item in items:
            target = str(item).strip()
            if target and target not in seen:
                seen.add(target)
                result.append(target)
        return result

    def download_dir(self) -> Path:
        """链接下载目录：显式配置优先，否则用 %APPDATA%\\lingyu\\downloads。"""
        raw = self.link_download_dir.strip()
        if raw:
            return Path(raw).expanduser()
        return default_config_path().parent / "downloads"

    def download_quota_bytes(self) -> int:
        """下载目录总占用上限（字节）；0 表示不限制。"""
        return max(0, int(self.link_download_quota_mb)) * 1024 * 1024

    def save(self, path: Path | None = None) -> Path:
        target = path or default_config_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return target

    @classmethod
    def load(cls, path: Path | None = None) -> "BotConfig":
        target = path or default_config_path()
        if not target.is_file():
            return cls()
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return cls()
        return cls.from_dict(data)
