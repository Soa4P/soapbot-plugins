"""auto-chat: occasionally speak first, in sessions the operator opted in.

被动应答是管线的事；这个插件只做一件事——在**被显式开启**的会话里，隔一阵子用
最近的话题自己开一次口。五道自我克制，每一道都对着一个具体的滥用：

1. **会话白名单**：宿主 ledger 本来只放行观察过的会话；本插件再收窄为
   「/autochat-set 显式开启的会话」。没被开启的会话，温度再高也不说话。
2. **频率上限**：同一会话两条主动发言 ≥4 小时、每会话每天 ≤2 条、每轮 cron 全局
   只挑一个会话。硬编码，不可配置——配置化等于让「打扰」变成可调参数。
3. **温度阈值**：warmth 由消息钩子计数近似（近 7 天交互的对数归一 × 最近交互的
   时间衰减），低于阈值不开口。阈值可调（/autochat-set），公式不可调。
4. **掷骰判定**（0.4.0，dsh-speak-up 的本地掷骰思想）：过了温度与冷却的会话还要
   过一次本地掷骰——峰时（工作日 9-12/14-18）命中线 60%，其余 20%；连败补偿
   每次 +10、上限 +40，命中即清零。掷骰是 Math.random 级别的本地判定，零 token：
   它解决的是「温度达标就必开口」的机械感，而不是要不要说话。
5. **话题问过即退**（0.4.0，private_companion「未完话头 48h 语义复核不机械追问」
   的确定性版）：开口用过的话题立即从片段池退役——同一句话头不会被追问第二次。
   没有模型复核（本插件刻意不含模型能力），用「问过即退 + 片段池自然换血」实现
   同一件事：宁可沉默，不做复读机。

开口内容来自消息钩子攒下的**话题片段**（每会话最近 3 条、各 ≤120 字符），套进
有限的模板。没有模型调用——本插件能力集刻意不含跑模型；更自然的开口走人格卡的
autonomy 演进（宿主侧，见 main 仓库 docs/qq-autonomy-design.md）。
"""

from __future__ import annotations

import datetime as dt
import inspect
import math
import random
import time

from soapbot.plugins.base import Plugin
from soapbot.plugins.context import CallerContext, PluginContext
from soapbot.security.principal import Role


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


CFG_KEY = "sessions"
SNIPPETS_KEY = "topics"
WARMTH_KEY = "warmth"

MIN_GAP_SECONDS = 4 * 3600
DAILY_CAP = 2
WARMTH_FLOOR = 0.6
SNIPPET_CHARS = 120

OPENERS = [
    "之前聊到「{topic}」，后来怎么样了？",
    "忽然想起「{topic}」这事，有下文吗？",
    "{topic}——想到这个，顺便问一句。",
]

MORNING_OPENERS = [
    "早。昨晚想到「{topic}」，总觉得该问问。",
    "刚起来就想起来「{topic}」这事，有后续吗？",
]

#: 深夜不打扰（23:00-07:30）。private_companion 的「生活作息」思想、longing 的
#: 「会累」思想，soapbot 式的落法：一条确定性时间规则，温度极高也只放行轻声模板，
#: 而不是把夜话写成另一种人格。判断标准硬编码。
QUIET_START_HOUR = 23
QUIET_END_HOUR = 7
DEEP_NIGHT_WARMTH = 0.9

#: 掷骰判定（dsh-speak-up 的公式形状，数字按本插件的重写）：峰时命中线高、
#: 谷时低——「该说话的时段更容易开口」；连败补偿防止「一直不开口」的死角。
PEAK_HIT_LINE = 60
VALLEY_HIT_LINE = 20
STREAK_BOOST = 10
STREAK_CAP = 40
#: 刚聊过不久（<2 小时）命中线打折：刚说完话又主动插一句，像监视。
FRESH_FACTOR = 0.15
#: 太久没聊（>72 小时）命中线上浮：再不开口，这个会话就真的凉了。
COLD_FACTOR = 1.5
FRESH_SECONDS = 2 * 3600
COLD_SECONDS = 72 * 3600

PEAK_START_HOURS = (9, 14)
PEAK_END_HOURS = (12, 18)


def _as_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _business_day(now_local: dt.datetime) -> str:
    """统一业务日期：本地时区日历日（YYYY-MM-DD）。"""
    return now_local.date().isoformat()


def _warmth(count: int, last_seen: float, *, now_ts: float | None = None) -> float:
    """近 7 天交互的对数归一 × 最近交互衰减（7 天半衰）。"""
    if count <= 0 or last_seen <= 0:
        return 0.0
    base = math.log1p(min(count, 200)) / math.log1p(200)
    current = time.time() if now_ts is None else now_ts
    age_days = max(0.0, (current - last_seen) / 86400)
    decay = 0.5 ** (age_days / 7)
    return round(min(1.0, base * decay), 3)


def _is_peak(now_local: dt.datetime) -> bool:
    """工作日的两个峰时段（speak-up 的峰谷表，写死不配置）。"""
    if now_local.weekday() >= 5:  # 周末没有「工作时间」
        return False
    return any(start <= now_local.hour < end for start, end in zip(PEAK_START_HOURS, PEAK_END_HOURS))


def _hit_line(
    now_local: dt.datetime,
    last_interaction: float,
    streak: int,
    *,
    now_ts: float | None = None,
) -> int:
    """命中线（0-100）。掷出 random() * 100 低于它就开口。"""
    line = PEAK_HIT_LINE if _is_peak(now_local) else VALLEY_HIT_LINE
    current = time.time() if now_ts is None else now_ts
    since = current - last_interaction if last_interaction > 0 else None
    if since is not None and since < FRESH_SECONDS:
        line = int(line * FRESH_FACTOR)
    elif since is None or since > COLD_SECONDS:
        line = int(line * COLD_FACTOR)
    line += min(STREAK_CAP, max(0, streak) * STREAK_BOOST)
    return max(0, min(100, line))


def _spoke_day_state(entry: dict, now_local: dt.datetime) -> tuple[str, int]:
    """当日已主动发言次数（只读，不迁移写回）。

    新数据按 ``spoke_day`` 切日；旧数据没有发送日期时，从 ``last_spoke``
    推导其日期：若就是今天，保留当日额度；否则归零。这样跨午夜不会因为
    日期翻页顺带绕过 4 小时最小间隔（间隔看 ``last_spoke``，与日期无关）。
    """
    today = _business_day(now_local)
    if entry.get("spoke_day") == today:
        return today, max(0, _as_int(entry.get("day_count_spoke", 0)))
    if not entry.get("spoke_day"):
        last_spoke = _as_float(entry.get("last_spoke", 0))
        if last_spoke > 0:
            try:
                derived = dt.datetime.fromtimestamp(last_spoke).date().isoformat()
            except (OverflowError, OSError, ValueError):
                derived = ""
            if derived == today:
                return today, max(0, _as_int(entry.get("day_count_spoke", 0)))
    return today, 0


def _decide_auto_chat(
    *,
    conf: object,
    entry: dict,
    pieces: list[str],
    now_local: dt.datetime,
    now_ts: float,
    roll: int,
) -> tuple[bool, str, float, int, bool]:
    """正式 tick 与 /autochat-dry 共用的只读判定。

    返回 ``(allowed, reason, warmth, hit_line, is_peak)``；拒绝时 ``reason``
    是第一个阻止原因。不写存储、不改计数、不消耗连败补偿。
    """
    peak = _is_peak(now_local)
    warmth = _warmth(_as_int(entry.get("count", 0)), _as_float(entry.get("last", 0)), now_ts=now_ts)
    line = _hit_line(
        now_local,
        _as_float(entry.get("last", 0)),
        _as_int(entry.get("streak", 0)),
        now_ts=now_ts,
    )
    if not isinstance(conf, dict):
        return False, "未开启", warmth, line, peak
    threshold = _as_float(conf.get("threshold", WARMTH_FLOOR), WARMTH_FLOOR)
    if warmth < threshold:
        return False, "温度未达阈值", warmth, line, peak
    quiet = now_local.hour >= QUIET_START_HOUR or now_local.hour < QUIET_END_HOUR
    if quiet and warmth < DEEP_NIGHT_WARMTH:
        return False, "深夜安静时段", warmth, line, peak
    _today, spoke_count = _spoke_day_state(entry, now_local)
    if spoke_count >= DAILY_CAP:
        return False, "今日主动发言额度已用完", warmth, line, peak
    last_spoke = _as_float(entry.get("last_spoke", 0))
    if now_ts - last_spoke < MIN_GAP_SECONDS:
        return False, "距上次主动发言不足 4 小时", warmth, line, peak
    if not pieces:
        return False, "没有可用话题", warmth, line, peak
    if roll >= line:
        return False, "掷骰未命中", warmth, line, peak
    return True, "", warmth, line, peak


class AutoChatPlugin(Plugin):
    async def setup(self, ctx: PluginContext) -> None:
        await super().setup(ctx)

        @ctx.on_message
        async def observe(caller: CallerContext, text: str) -> None:
            # 计数与话题片段都在这里攒——钩子有 caller（可信的会话身份），
            # cron 里没有。原文不落盘：只留前 120 字符的片段。
            session = caller.session_key
            warmth = await sget(ctx, WARMTH_KEY) or {}
            entry = warmth.get(session) or {"count": 0, "last": 0.0}
            now_local = dt.datetime.now()
            now_ts = time.time()
            today = _business_day(now_local)
            if entry.get("day_count_day") != today:
                entry["day_count"] = 0
                entry["day_count_day"] = today
                entry["day_start"] = now_ts
            spoke_day, spoke_count = _spoke_day_state(entry, now_local)
            if entry.get("spoke_day") != spoke_day or _as_int(entry.get("day_count_spoke", 0)) != spoke_count:
                entry["spoke_day"] = spoke_day
                entry["day_count_spoke"] = spoke_count
            entry["count"] = _as_int(entry.get("count", 0)) + 1
            entry["last"] = now_ts
            entry["day_count"] = _as_int(entry.get("day_count", 0)) + 1
            warmth[session] = entry
            await sset(ctx, WARMTH_KEY, warmth)

            snippets = await sget(ctx, SNIPPETS_KEY) or {}
            pieces = [p for p in (snippets.get(session) or []) if isinstance(p, str)]
            snippet = text.strip()[:SNIPPET_CHARS]
            if snippet and snippet not in pieces:
                pieces = (pieces + [snippet])[-3:]
                snippets[session] = pieces
                await sset(ctx, SNIPPETS_KEY, snippets)

        # 开关的是「bot 在这个群主动开口」——群级行为变更与清空本会话片段，要求
        # bot 管理员（S-SUP-06：此前任意群成员都能开启/关闭）。
        @ctx.command("autochat-set", description="在当前会话开启主动开口（仅 bot 管理员）",
                     usage="/autochat-set [阈值0-1，默认0.6]", min_role=Role.ADMIN)
        async def autochat_set(caller: CallerContext, args: list[str]) -> str:
            try:
                threshold = max(0.0, min(1.0, float(args[0]))) if args else WARMTH_FLOOR
            except ValueError:
                return "阈值要是 0 到 1 之间的小数，例如 /autochat-set 0.6"
            cfg = await sget(ctx, CFG_KEY) or {}
            cfg[caller.session_key] = {"threshold": threshold, "set_at": time.time()}
            await sset(ctx, CFG_KEY, cfg)
            return (f"已开启（阈值 {threshold}）。我会按温度和掷骰偶尔自己开口，"
                    "两次之间至少隔 4 小时；/autochat-off 关掉。")

        @ctx.command("autochat-off", description="在当前会话关闭主动开口", usage="/autochat-off",
                     min_role=Role.ADMIN)
        async def autochat_off(caller: CallerContext, args: list[str]) -> str:
            cfg = await sget(ctx, CFG_KEY) or {}
            cfg.pop(caller.session_key, None)
            await sset(ctx, CFG_KEY, cfg)
            return "已关闭。"

        @ctx.command("autochat-clear", description="清空话题片段与计数", usage="/autochat-clear",
                     min_role=Role.ADMIN)
        async def autochat_clear(caller: CallerContext, args: list[str]) -> str:
            await sset(ctx, SNIPPETS_KEY, {})
            await sset(ctx, WARMTH_KEY, {})
            return "已清空。"

        @ctx.command("autochat-dry", description="演练一次掷骰判定（绝不真发、不改计数）",
                     usage="/autochat-dry")
        async def autochat_dry(caller: CallerContext, args: list[str]) -> str:
            """dsh-speak-up 的「演练一次（绝不真发）」：把判定摊开给人看。

            读同样的存储、算同样的公式、掷同样的骰子——只是不发送、不推进任何
            计数。演练结果与真发完全同源，才配叫「演练」。
            """
            session = caller.session_key
            warmth = await sget(ctx, WARMTH_KEY) or {}
            entry = warmth.get(session) or {}
            if not isinstance(entry, dict):
                entry = {}
            cfg = await sget(ctx, CFG_KEY) or {}
            conf = cfg.get(session) if isinstance(cfg, dict) else None
            enabled = isinstance(conf, dict)
            pieces_raw = ((await sget(ctx, SNIPPETS_KEY)) or {}).get(session) or []
            pieces = [p for p in pieces_raw if isinstance(p, str)]
            now_local = dt.datetime.now()
            now_ts = time.time()
            roll = random.randint(0, 99)
            allowed, reason, w, line, peak_flag = _decide_auto_chat(
                conf=conf, entry=entry, pieces=pieces,
                now_local=now_local, now_ts=now_ts, roll=roll,
            )
            peak = "峰时" if peak_flag else "谷时"
            verdict = "会开口" if allowed else f"不会开口（{reason}）"
            return (
                f"演练（不发送、不改计数）：{peak} 命中线 {line}%，掷出 {roll}，"
                f"温度 {w:.2f}，话题片段 {len(pieces)} 条，开关{'已开' if enabled else '未开'}"
                f" → {verdict}。"
            )

        @ctx.cron("*/30 * * * *", name="auto-chat-tick")
        async def tick() -> None:
            cfg = await sget(ctx, CFG_KEY) or {}
            warmth = await sget(ctx, WARMTH_KEY) or {}
            snippets = await sget(ctx, SNIPPETS_KEY) or {}
            now = time.time()
            now_local = dt.datetime.now()
            morning = QUIET_END_HOUR <= now_local.hour < 9
            for session, conf in cfg.items():
                if not isinstance(conf, dict):
                    continue
                entry = warmth.get(session) or {}
                if not isinstance(entry, dict):
                    entry = {}
                pieces = [p for p in (snippets.get(session) or []) if isinstance(p, str)]
                # 掷骰判定：本地随机，零 token。连败补偿在命中线里。
                roll = random.randint(0, 99)
                allowed, reason, _w, _line, _peak = _decide_auto_chat(
                    conf=conf, entry=entry, pieces=pieces,
                    now_local=now_local, now_ts=now, roll=roll,
                )
                if not allowed:
                    if reason == "掷骰未命中":
                        entry["streak"] = _as_int(entry.get("streak", 0)) + 1
                        warmth[session] = entry
                        await sset(ctx, WARMTH_KEY, warmth)
                    continue
                entry["streak"] = 0
                topic = pieces[-1]
                pool = MORNING_OPENERS if morning else OPENERS
                template = pool[int(now) % len(pool)]
                text = template.format(topic=topic)
                try:
                    await ctx.send(text, session_key=session)
                except (PermissionError, RuntimeError, ValueError):
                    continue  # 会话失效/未授权：跳过，不改计数
                # 话题问过即退：同一句话头不被追问第二次（见模块 docstring 第 5 条）。
                snippets[session] = [p for p in pieces if p != topic]
                await sset(ctx, SNIPPETS_KEY, snippets)
                spoke_day, spoke_count = _spoke_day_state(entry, now_local)
                entry["spoke_day"] = spoke_day
                entry["day_count_spoke"] = spoke_count + 1
                entry["last_spoke"] = now
                warmth[session] = entry
                await sset(ctx, WARMTH_KEY, warmth)
                return  # 每轮只挑一个会话
