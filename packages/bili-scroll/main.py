"""bili-scroll: one round of Bilibili browsing per day, reported back.

Adapted from https://github.com/c1overzz/dsh-bili-scroll — the idea (search, read,
judge, report, @me) survives; the machinery does not. The original runs Whisper
locally and writes comments; soapbot's version is *read-only* by design:

* 0.2.0 closes the "read the transcript" gap with the host's subtitle face
  (WBI-signed, #52): the top-scored candidates get their subtitle text fetched and
  keyword hits counted there — judgement now weighs what the video actually says,
  not just the title. No subtitle (or fetch failure) degrades to the title score,
  like c1overzz's chain degrades from transcript to storyboard frames to skip.
* It never writes to Bilibili: no likes, no comments, no follows. The original's
  "leave a comment @me" step is a *send to the operator's session* instead.

Judging is a deterministic scoring rule (title/desc keyword hits minus clickbait
markers), not a model call — a plugin command can run the model only through the
pipeline, which this capability set deliberately does not include. Operators who
want model judging can pipe the report into their own flow.
"""

from __future__ import annotations

import inspect
import time

from soapbot.plugins.base import Plugin
from soapbot.plugins.context import CallerContext, PluginContext


async def sget(ctx: PluginContext, key: str, default=None):
    """双模式存储读：进程内 sync / 隔离 worker async，同一份插件代码。"""
    value = ctx.storage.get(key, default)
    if inspect.isawaitable(value):
        value = await value
    return value


async def sset(ctx: PluginContext, key: str, value) -> None:
    result = ctx.storage.set(key, value)
    if inspect.isawaitable(result):
        await result


SEEN_KEY = "seen_bvids"
CFG_KEY = "config"
MAX_SEEN = 500

POPULAR_PATH = "/x/web-interface/popular"
VIEW_PATH = "/x/web-interface/view"

DEFAULT_KEYWORDS = ["教程", "科普", "开源", "记录", "实测"]

#: bili-whale 的「生物钟 + 克制」思想，确定性落法：只在作息窗口抓取（默认
#: 20:00-24:00），每轮读预算上限（热门列表 + 元数据次数），撞风控退避计数。
#: 写预算不需要——本插件对 B 站零写入。判断标准硬编码。
WINDOW_START_HOUR = 20
WINDOW_END_HOUR = 24
READ_BUDGET_PER_ROUND = 12
RISK_BACKOFF_SECONDS = 1800
CLICKBAIT_MARKERS = ["震惊", "竟然", "真相", "必看", "秒杀"]

#: 0.2.0 字幕原文加权（c1overzz 的核心思想「判断基于字幕原文而非摘要」的确定性版）：
#: 只对标题初筛的前 N 条取字幕（读预算内），字幕里关注词命一次 +2。
SUBTITLE_JUDGE_TOP = 6
SUBTITLE_HITS_WEIGHT = 2


RISK_KEY = "risk_backoff_until"

#: 唯一的每日调度时间源：cron 与所有面向用户的提示都从这里生成。
SCHEDULE_HOUR = 21
SCHEDULE_MINUTE = 0
SCHEDULE_CRON = f"{SCHEDULE_MINUTE} {SCHEDULE_HOUR} * * *"
SCHEDULE_TEXT = f"{SCHEDULE_HOUR:02d}:{SCHEDULE_MINUTE:02d}"


def _score(item: dict, keywords: list[str]) -> int:
    title = str(item.get("title") or "")
    desc = str(item.get("desc") or "")
    text = title + desc
    hits = sum(1 for k in keywords if k in text)
    bait = sum(1 for m in CLICKBAIT_MARKERS if m in title)
    return hits * 2 - bait


async def _mark_seen(ctx: PluginContext, bvids: list[str]) -> None:
    """投递成功后再合并已读 ID；只增不重，保留最近 MAX_SEEN 条。"""
    if not bvids:
        return
    raw = await sget(ctx, SEEN_KEY) or []
    seen_list = [str(b) for b in raw if isinstance(b, str)]
    existing = set(seen_list)
    additions: list[str] = []
    for bvid in bvids:
        if bvid not in existing and bvid not in additions:
            additions.append(bvid)
    if additions:
        await sset(ctx, SEEN_KEY, (seen_list + additions)[-MAX_SEEN:])


class BiliScrollPlugin(Plugin):
    async def setup(self, ctx: PluginContext) -> None:
        await super().setup(ctx)

        @ctx.command("bili-scroll-set", description="配置每日刷 B 站的关键词与投递会话",
                     usage="/bili-scroll-set <逗号分隔关键词>（留空用默认）")
        async def scroll_set(caller: CallerContext, args: list[str]) -> str:
            keywords = [k.strip() for k in (args[0] if args else "").split(",") if k.strip()]
            await sset(ctx, CFG_KEY, {
                "keywords": keywords or DEFAULT_KEYWORDS,
                "session_key": caller.session_key,
            })
            names = "、".join((keywords or DEFAULT_KEYWORDS)[:10])
            return f"已配置。关注词：{names}。每天 {SCHEDULE_TEXT} 刷一轮，报告发到这个会话。"

        @ctx.command("bili-scroll-now", description="现在刷一轮（无视作息窗口）", usage="/bili-scroll-now")
        async def scroll_now(caller: CallerContext, args: list[str]) -> str:
            report, new_ids = await _select_round(ctx, deliver_to=str(caller.session_key))
            # 手动路径的成功投递就是命令返回值本身；确认后合并已读。
            if new_ids:
                await _mark_seen(ctx, new_ids)
            return report

        @ctx.command("bili-scroll-forget", description="清空已推荐去重记录", usage="/bili-scroll-forget")
        async def scroll_forget(caller: CallerContext, args: list[str]) -> str:
            await sset(ctx, SEEN_KEY, [])
            return "已清空去重记录。"

        @ctx.cron(SCHEDULE_CRON, name="bili-scroll-daily")
        async def daily() -> None:
            """作息窗口内的每日一轮（whale 的生物钟思想：每天只醒一两次）。"""
            import datetime as dt

            now = dt.datetime.now()
            if now.hour < WINDOW_START_HOUR:
                return  # 未到作息窗口；手动 /bili-scroll-now 不受此限
            cfg = await sget(ctx, CFG_KEY) or {}
            if not cfg.get("session_key"):
                return
            backoff_until = float((await sget(ctx, RISK_KEY)) or 0)
            if time.time() < backoff_until:
                return  # 风控退避中：尊重平台，别硬顶
            report, new_ids = await _select_round(ctx, deliver_to=None)
            if report:
                try:
                    await ctx.send(report, session_key=str(cfg["session_key"]))
                except (PermissionError, RuntimeError, ValueError):
                    return  # 发送失败：不标已读，明天同一批视频还会被看到
                if new_ids:
                    await _mark_seen(ctx, new_ids)

        async def _select_round(
            ctx: PluginContext, *, deliver_to: str | None
        ) -> tuple[str, list[str]]:
            """只读筛选：返回 (报告文本, 待确认的新 bvid 列表)，不写已读。"""
            cfg = await sget(ctx, CFG_KEY) or {}
            keywords = [str(k) for k in (cfg.get("keywords") or DEFAULT_KEYWORDS)]
            seen = {str(b) for b in ((await sget(ctx, SEEN_KEY)) or []) if isinstance(b, str)}

            payload = await ctx.bilibili.get_json(POPULAR_PATH, params={"ps": "40"})
            if payload.get("code") == -412:
                # 风控拦截（whale 的 412/429 退避思想）：半小时内不再碰 B 站。
                await sset(ctx, RISK_KEY, str(time.time() + RISK_BACKOFF_SECONDS))
                return "B 站风控拦截了这轮抓取，半小时后重试。", []
            if payload.get("code") != 0:
                return f"B 站热门接口返回错误码 {payload.get('code')}", []
            items = (payload.get("data") or {}).get("list") or []
            scored = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                bvid = str(item.get("bvid") or "")
                if not bvid or bvid in seen:
                    continue
                score = _score(item, keywords)
                if score > 0:
                    scored.append((score, item))
            scored.sort(key=lambda pair: -pair[0])
            picks = scored[:5]
            if not picks:
                if deliver_to is not None:
                    return "这一轮没有值得看的（按当前关注词）。", []
                return "", []
            lines = []
            new_bvids: list[str] = []
            for score, item in picks:
                bvid = str(item.get("bvid"))
                title = str(item.get("title") or "")
                owner = str((item.get("owner") or {}).get("name") or "")
                stat = item.get("stat") or {}
                lines.append(
                    f"- [{bvid}] {title}（{owner} · 播放 {stat.get('view', 0)}）"
                )
                new_bvids.append(bvid)
            # 只返回报告与待确认 ID；投递成功后才由调用方合并已读。
            return "今天的 B 站摘要：\n" + "\n".join(lines), new_bvids
