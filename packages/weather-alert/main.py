"""weather-alert: turn official weather warnings into a "to say" queue.

Adapted from https://github.com/not-zai/weather-watch (MIT). The original's
division of labour is preserved: the plugin only *stores* what it fetched;
whether and how to say it stays with the agent (here: the operator asks, or the
hourly tick reads the pending queue aloud to the session that configured it).

Endpoints (both public, no credentials, GET only):

* central meteorological observatory warnings:
  ``https://www.nmc.cn/rest/findAlarm?province=<省>``  (as used by the original)
* current conditions: ``https://api.open-meteo.com/v1/forecast?...``

Capability mapping:

* ``http``    — the two endpoints above only; the sandbox pins destination hosts
  via the host's http allow-list configuration and forbids redirects;
* ``storage`` — active warning state + historical delivered keys (capped);
* ``cron``    — hourly fetch (the original daemon's tick);
* ``send``    — deliver *new* warnings to the configuring session only;
* ``command`` — /weather (now), /weather-pending, /weather-ack, /weather-clear.

配置三件套存在 storage 里，由 /weather-set 写入：省份（findAlarm 用）、经纬度
（open-meteo 用）、目标会话（自动取 caller.session_key）。无配置时命令返回设置指引，
cron 直接跳过——不猜默认地点。

查询命令（/weather、/weather-pending）只读；只有 cron 成功投递或管理员
/weather-ack 确认后才写入送达状态。当前仍然有效的预警状态按「目标会话 + 地区 + 预警 ID」
保存在 active_alerts，失效后已送达的键才进入有界的 spoken_titles 历史缓存；这样
一次返回超过 20 条时后续轮次还能继续推进，也不会因历史缓存淘汰而重发仍在生效的预警。
"""

from __future__ import annotations

import inspect
import json
import logging
import math
import time
from typing import Any

from soapbot.plugins.base import Plugin
from soapbot.plugins.context import CallerContext, PluginContext
from soapbot.security.principal import Role

logger = logging.getLogger(__name__)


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


CFG_KEY = "config"
SPOKEN_KEY = "spoken_titles"
ACTIVE_KEY = "active_alerts"
MAX_SPOKEN = 200
MAX_ACTIVE = 2000
MAX_BATCH = 20
UA = "soapbot-weather-alert/0.1 (+https://github.com/Soa4P/soapbot-plugins)"

NMC_URL = "https://www.nmc.cn/rest/findAlarm"
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"


def _load_json(body: bytes) -> dict | None:
    try:
        payload = json.loads(body.decode("utf-8", errors="replace"))
        return payload if isinstance(payload, dict) else None
    except ValueError:
        return None


def _finite_coord(cfg: dict, key: str) -> float | None:
    value = cfg.get(key)
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _has_location(cfg: dict) -> bool:
    lat = _finite_coord(cfg, "lat")
    lon = _finite_coord(cfg, "lon")
    return (
        lat is not None
        and lon is not None
        and -90.0 <= lat <= 90.0
        and -180.0 <= lon <= 180.0
    )


def _dedupe_key(session_key: str, province: str, alert_id: str) -> str:
    """Stable key across target session, region and warning identity."""
    return json.dumps(
        ["v2", str(session_key), str(province), str(alert_id)],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _alert_identity(alert: dict) -> tuple[str, str]:
    title = str(alert.get("title") or alert.get("alertDesc") or "").strip()
    raw_id = alert.get("alertId") or alert.get("id") or alert.get("alert_id") or ""
    alert_id = str(raw_id).strip() or title
    if not title:
        title = alert_id
    return alert_id, title[:200]


class AlertFetch:
    """Result of one NMC fetch; plain class so isolated worker import is safe."""

    __slots__ = ("alerts", "error")

    def __init__(self, alerts: list[dict[str, Any]] | None = None, error: str = "") -> None:
        self.alerts = alerts if alerts is not None else []
        self.error = error

    @property
    def ok(self) -> bool:
        return not self.error


def _warn(ctx: PluginContext | None, message: str) -> None:
    """Record a diagnostic on both module logger and the host-facing plugin log."""
    logger.warning(message)
    if ctx is None:
        return
    log = getattr(ctx, "log", None)
    if callable(log):
        try:
            log(message, level="warning")
        except TypeError:
            try:
                log(message)
            except Exception:
                pass
    elif log is not None and hasattr(log, "warning"):
        try:
            log.warning(message)
        except Exception:
            pass


def _trim_history(history: list[str]) -> list[str]:
    seen: set[str] = set()
    unique: list[str] = []
    for key in reversed(history):
        if key not in seen:
            seen.add(key)
            unique.append(key)
    unique.reverse()
    return unique[-MAX_SPOKEN:]


async def _load_state(
    ctx: PluginContext,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    active_raw = await sget(ctx, ACTIVE_KEY)
    active: dict[str, dict[str, Any]] = {}
    if isinstance(active_raw, dict):
        for key, meta in active_raw.items():
            if isinstance(key, str) and isinstance(meta, dict):
                active[key] = {
                    "delivered": bool(meta.get("delivered")),
                    "title": str(meta.get("title") or ""),
                }
    history_raw = await sget(ctx, SPOKEN_KEY)
    history = (
        [item for item in history_raw if isinstance(item, str)]
        if isinstance(history_raw, list)
        else []
    )
    return active, _trim_history(history)


async def _save_state(
    ctx: PluginContext,
    active: dict[str, dict[str, Any]],
    history: list[str],
) -> None:
    await sset(ctx, ACTIVE_KEY, active)
    await sset(ctx, SPOKEN_KEY, _trim_history(history))


def _merge_active(
    active: dict[str, dict[str, Any]],
    history: list[str],
    alerts: list[dict[str, Any]],
    target: str,
    province: str,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Merge a complete valid response into active state + inactive history."""
    history_set = set(history)
    new_active: dict[str, dict[str, Any]] = {}
    for alert in alerts:
        key = _dedupe_key(target, province, alert["id"])
        previous = active.get(key)
        delivered = (
            bool(previous.get("delivered"))
            if previous is not None
            else key in history_set
        )
        new_active[key] = {"delivered": delivered, "title": alert["title"]}
    new_history = list(history)
    for key, meta in active.items():
        if key not in new_active and meta.get("delivered") and key not in history_set:
            new_history.append(key)
            history_set.add(key)
    return new_active, _trim_history(new_history)


def _pending_from_response(
    active: dict[str, dict[str, Any]],
    history: list[str],
    alerts: list[dict[str, Any]],
    target: str,
    province: str,
) -> list[dict[str, Any]]:
    """Read-only view: warnings in this response that are not delivered yet."""
    history_set = set(history)
    result: list[dict[str, Any]] = []
    for alert in alerts:
        key = _dedupe_key(target, province, alert["id"])
        previous = active.get(key)
        delivered = (
            bool(previous.get("delivered"))
            if previous is not None
            else key in history_set
        )
        if not delivered:
            result.append({**alert, "key": key})
    return result


class WeatherAlertPlugin(Plugin):
    async def setup(self, ctx: PluginContext) -> None:
        await super().setup(ctx)

        # 全局配置（唯一一份，含投递会话）与共享去重表——此前任意群成员可把预警
        # 改发到自己的群（S-SUP-06），因此这三个写命令要求 bot 管理员。
        @ctx.command("weather-set", description="配置预警关注的省份与经纬度（仅 bot 管理员）",
                     usage="/weather-set <省份名> <纬度> <经度>", min_role=Role.ADMIN)
        async def weather_set(caller: CallerContext, args: list[str]) -> str:
            if len(args) < 3:
                return "用法：/weather-set 北京市 39.90 116.40"
            province = args[0].strip()
            if not province:
                return "省份不能为空，例如：/weather-set 北京市 39.90 116.40"
            try:
                lat, lon = float(args[1]), float(args[2])
            except ValueError:
                return "经纬度要是数字，例如：/weather-set 北京市 39.90 116.40"
            if not math.isfinite(lat) or not math.isfinite(lon):
                return "经纬度必须是有限数值，例如：/weather-set 北京市 39.90 116.40"
            if not -90.0 <= lat <= 90.0 or not -180.0 <= lon <= 180.0:
                return "纬度要在 -90 到 90 之间，经度要在 -180 到 180 之间。"
            await sset(ctx, CFG_KEY, {
                "province": province,
                "lat": lat,
                "lon": lon,
                "session_key": caller.session_key,
                "set_at": time.time(),
            })
            return f"已配置：{province}（{lat}, {lon}）。预警会播报到这个会话。"

        @ctx.command("weather", description="看当前天气与最新一次抓到的预警", usage="/weather")
        async def weather(caller: CallerContext, args: list[str]) -> str:
            cfg = await sget(ctx, CFG_KEY) or {}
            if not _has_location(cfg):
                return "先用 /weather-set <省份> <纬度> <经度> 配置一次。"
            # SafeHttpClient.fetch 不接受单独的 params：查询串手工拼，值都来自
            # 配置里的两个 float，无注入面。
            lat = _finite_coord(cfg, "lat")
            lon = _finite_coord(cfg, "lon")
            url = f"{OPEN_METEO_URL}?latitude={lat}&longitude={lon}&current_weather=true"
            status, body = await ctx.http.fetch(url, headers={"User-Agent": UA})
            payload = _load_json(body) if status == 200 else None
            if payload is None:
                return f"open-meteo 没答上来（HTTP {status}）。"
            current = payload.get("current_weather") or {}
            temp = current.get("temperature", "?")
            wind = current.get("windspeed", "?")
            lines = [f"当前气温 {temp}°C，风速 {wind} km/h。"]
            fetch = await _fetch_alerts(ctx, cfg)
            if not fetch.ok:
                lines.append(f"暂时无法获取预警（{fetch.error}）。")
            else:
                active, history = await _load_state(ctx)
                pending = _pending_from_response(
                    active,
                    history,
                    fetch.alerts,
                    str(cfg.get("session_key") or ""),
                    str(cfg.get("province") or "").strip(),
                )
                if pending:
                    lines.append("新预警：" if len(pending) <= MAX_BATCH else "新预警（尚有更多待播报）：")
                    lines.extend(f"- {item['title']}" for item in pending[:MAX_BATCH])
                    if len(pending) > MAX_BATCH:
                        lines.append(f"……还有 {len(pending) - MAX_BATCH} 条")
                else:
                    lines.append("没有新的预警。")
            # 查询只读：不把预警从配置会话的待播队列里标记掉；/weather-ack 或
            # cron 成功投递才写送达状态。
            return "\n".join(lines)

        @ctx.command("weather-pending", description="看还没播报过的预警", usage="/weather-pending")
        async def weather_pending(caller: CallerContext, args: list[str]) -> str:
            cfg = await sget(ctx, CFG_KEY) or {}
            fetch = await _fetch_alerts(ctx, cfg)
            if not fetch.ok:
                return f"暂时无法获取预警（{fetch.error}）。"
            active, history = await _load_state(ctx)
            pending = _pending_from_response(
                active,
                history,
                fetch.alerts,
                str(cfg.get("session_key") or ""),
                str(cfg.get("province") or "").strip(),
            )
            if not pending:
                return "没有未播报的预警。"
            lines = [f"- {item['title']}" for item in pending[:MAX_BATCH]]
            if len(pending) > MAX_BATCH:
                lines.append(f"……还有 {len(pending) - MAX_BATCH} 条")
            return "未播报的预警：\n" + "\n".join(lines)

        @ctx.command("weather-ack", description="把当前预警标记为已说", usage="/weather-ack",
                     min_role=Role.ADMIN)
        async def weather_ack(caller: CallerContext, args: list[str]) -> str:
            cfg = await sget(ctx, CFG_KEY) or {}
            if not str(cfg.get("province") or "").strip():
                return "先用 /weather-set <省份> <纬度> <经度> 配置一次。"
            fetch = await _fetch_alerts(ctx, cfg)
            if not fetch.ok:
                return f"暂时无法获取预警（{fetch.error}），未更新任何状态。"
            target = str(cfg.get("session_key") or "")
            province = str(cfg.get("province") or "").strip()
            active, history = await _load_state(ctx)
            new_active, new_history = _merge_active(
                active, history, fetch.alerts, target, province
            )
            for meta in new_active.values():
                meta["delivered"] = True
            await _save_state(ctx, new_active, new_history)
            return f"已标记 {len(new_active)} 条为已说。"

        @ctx.command("weather-clear", description="清空去重记录", usage="/weather-clear",
                     min_role=Role.ADMIN)
        async def weather_clear(caller: CallerContext, args: list[str]) -> str:
            await sset(ctx, ACTIVE_KEY, {})
            await sset(ctx, SPOKEN_KEY, [])
            return "已清空去重记录。"

        @ctx.cron("0 * * * *", name="weather-alert-tick")
        async def tick() -> None:
            """Hourly: fetch, filter to unseen, deliver up to 20, save progress."""
            cfg = await sget(ctx, CFG_KEY) or {}
            if not _has_location(cfg) or not cfg.get("session_key"):
                return
            fetch = await _fetch_alerts(ctx, cfg)
            if not fetch.ok:
                _warn(
                    ctx,
                    f"weather-alert tick: 无法获取预警（{fetch.error}）；"
                    "保留上次成功状态，下次重试",
                )
                return
            target = str(cfg["session_key"])
            province = str(cfg.get("province") or "").strip()
            active, history = await _load_state(ctx)
            new_active, new_history = _merge_active(
                active, history, fetch.alerts, target, province
            )
            # Advance active state only after a complete valid response; a request or
            # format failure above leaves the previous state untouched.
            await _save_state(ctx, new_active, new_history)
            pending = [
                (key, meta)
                for key, meta in new_active.items()
                if not meta.get("delivered")
            ]
            if not pending:
                return
            batch = pending[:MAX_BATCH]
            text = "气象台有新预警，你附近可能用得上：\n" + "\n".join(
                f"- {meta['title']}" for _key, meta in batch
            )
            try:
                await ctx.send(text, session_key=target)
            except (PermissionError, RuntimeError, ValueError) as exc:
                _warn(
                    ctx,
                    f"weather-alert tick: 发送失败（{type(exc).__name__}），"
                    "保留待播报状态，下次重试",
                )
                return
            for key, _meta in batch:
                new_active[key]["delivered"] = True
            await _save_state(ctx, new_active, new_history)


async def _fetch_alerts(ctx: PluginContext, cfg: dict) -> AlertFetch:
    """Fetch and validate NMC warnings; never raise on malformed responses."""
    province = str(cfg.get("province") or "").strip()
    if not province:
        return AlertFetch(error="未配置省份")
    from urllib.parse import quote

    url = f"{NMC_URL}?province={quote(province)}"
    try:
        status, body = await ctx.http.fetch(url, headers={"User-Agent": UA})
    except (PermissionError, RuntimeError, ValueError) as exc:
        return AlertFetch(error=f"请求失败（{type(exc).__name__}）")
    if status != 200:
        return AlertFetch(error=f"HTTP {status}")
    payload = _load_json(body)
    if payload is None:
        return AlertFetch(error="响应不是有效 JSON 对象")
    data = payload.get("data")
    if not isinstance(data, dict):
        return AlertFetch(error="响应格式异常：data 不是对象")
    alerts_raw = data.get("alert")
    if not isinstance(alerts_raw, list):
        return AlertFetch(error="响应格式异常：alert 不是列表")
    parsed: list[dict[str, Any]] = []
    seen: set[str] = set()
    for alert in alerts_raw:
        if not isinstance(alert, dict):
            continue
        alert_id, title = _alert_identity(alert)
        if not alert_id or not title or alert_id in seen:
            continue
        seen.add(alert_id)
        parsed.append({"id": alert_id, "title": title})
        if len(parsed) >= MAX_ACTIVE:
            break
    return AlertFetch(alerts=parsed)


async def _mark_spoken(ctx: PluginContext, fresh: list[dict[str, Any]]) -> None:
    """Backward-compatible helper: mark explicit fresh items as delivered."""
    active, history = await _load_state(ctx)
    for item in fresh:
        key = str(item.get("key") or "")
        if key:
            active[key] = {
                "delivered": True,
                "title": str(item.get("title") or ""),
            }
    await _save_state(ctx, active, history)
