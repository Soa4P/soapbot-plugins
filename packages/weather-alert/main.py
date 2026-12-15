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
* ``storage`` — dedup keys of already-delivered/acknowledged warnings (capped);
* ``cron``    — hourly fetch (the original daemon's tick);
* ``send``    — deliver *new* warnings to the configuring session only;
* ``command`` — /weather (now), /weather-pending, /weather-ack, /weather-clear.

配置三件套存在 storage 里，由 /weather-set 写入：省份（findAlarm 用）、经纬度
（open-meteo 用）、目标会话（自动取 caller.session_key）。无配置时命令返回设置指引，
cron 直接跳过——不猜默认地点。

查询命令（/weather、/weather-pending）只读；只有 cron 成功投递或管理员
/weather-ack 确认后才写入去重记录。去重键按「目标会话 + 地区 + 预警 ID」组合，
查看不会把预警从配置会话的待播队列里吞掉。
"""

from __future__ import annotations

import inspect
import json
import math
import time
from typing import Any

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


CFG_KEY = "config"
SPOKEN_KEY = "spoken_titles"
MAX_SPOKEN = 200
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
            spoken = await sget(ctx, SPOKEN_KEY) or []
            fresh = await _fetch_new_alerts(ctx, cfg, spoken)
            if fresh:
                lines.append("新预警：")
                lines.extend(f"- {item['title']}" for item in fresh)
            else:
                lines.append("没有新的预警。")
            # 查询只读：不把预警从配置会话的待播队列里标记掉；/weather-ack 或
            # cron 成功投递才写 spoken。
            return "\n".join(lines)

        @ctx.command("weather-pending", description="看还没播报过的预警", usage="/weather-pending")
        async def weather_pending(caller: CallerContext, args: list[str]) -> str:
            fresh = await _fetch_new_alerts(
                ctx,
                (await sget(ctx, CFG_KEY)) or {},
                (await sget(ctx, SPOKEN_KEY)) or [],
            )
            if not fresh:
                return "没有未播报的预警。"
            return "未播报的预警：\n" + "\n".join(
                f"- {item['title']}" for item in fresh
            )

        @ctx.command("weather-ack", description="把当前预警标记为已说", usage="/weather-ack",
                     min_role=Role.ADMIN)
        async def weather_ack(caller: CallerContext, args: list[str]) -> str:
            cfg = await sget(ctx, CFG_KEY) or {}
            if not str(cfg.get("province") or "").strip():
                return "先用 /weather-set <省份> <纬度> <经度> 配置一次。"
            spoken = await sget(ctx, SPOKEN_KEY) or []
            fresh = await _fetch_new_alerts(ctx, cfg, spoken)
            await _mark_spoken(ctx, fresh)
            return f"已标记 {len(fresh)} 条为已说。"

        @ctx.command("weather-clear", description="清空去重记录", usage="/weather-clear",
                     min_role=Role.ADMIN)
        async def weather_clear(caller: CallerContext, args: list[str]) -> str:
            await sset(ctx, SPOKEN_KEY, [])
            return "已清空去重记录。"

        @ctx.cron("0 * * * *", name="weather-alert-tick")
        async def tick() -> None:
            """Hourly: fetch, filter to unseen, deliver to the configuring session."""
            cfg = await sget(ctx, CFG_KEY) or {}
            if not _has_location(cfg) or not cfg.get("session_key"):
                return
            spoken = await sget(ctx, SPOKEN_KEY) or []
            fresh = await _fetch_new_alerts(ctx, cfg, spoken)
            if not fresh:
                return
            text = "气象台有新预警，你附近可能用得上：\n" + "\n".join(
                f"- {item['title']}" for item in fresh
            )
            try:
                await ctx.send(text, session_key=str(cfg["session_key"]))
            except (PermissionError, RuntimeError, ValueError):
                return  # 发送失败不动 spoken：下次 tick 重试同样的预警
            await _mark_spoken(ctx, fresh)


async def _fetch_alerts(ctx: PluginContext, cfg: dict) -> list[dict[str, Any]]:
    province = str(cfg.get("province") or "").strip()
    if not province:
        return []
    from urllib.parse import quote

    url = f"{NMC_URL}?province={quote(province)}"
    try:
        status, body = await ctx.http.fetch(url, headers={"User-Agent": UA})
    except (PermissionError, RuntimeError, ValueError):
        return []
    if status != 200:
        return []
    payload = _load_json(body)
    if payload is None:
        return []
    # findAlarm 的返回形状：{"data": {"alert": [{"title"/"alertId"...}]}}；
    # 官方接口字段偶有调整，这里只取稳定字段，取不到就当本次没有。
    data = payload.get("data") or {}
    alerts = data.get("alert") or []
    if not isinstance(alerts, list):
        return []
    parsed: list[dict[str, Any]] = []
    for alert in alerts:
        if not isinstance(alert, dict):
            continue
        alert_id, title = _alert_identity(alert)
        if not alert_id or not title:
            continue
        parsed.append({"id": alert_id, "title": title})
    return parsed[:20]


async def _fetch_new_alerts(
    ctx: PluginContext, cfg: dict, spoken: list
) -> list[dict[str, Any]]:
    """Return unseen warnings for the configured target session and province."""
    province = str(cfg.get("province") or "").strip()
    if not province:
        return []
    target = str(cfg.get("session_key") or "")
    seen = {str(item) for item in spoken if isinstance(item, str)}
    fresh: list[dict[str, Any]] = []
    local: set[str] = set()
    for alert in await _fetch_alerts(ctx, cfg):
        key = _dedupe_key(target, province, alert["id"])
        if key in seen or key in local:
            continue
        local.add(key)
        fresh.append({**alert, "key": key})
    return fresh[:20]


async def _mark_spoken(ctx: PluginContext, fresh: list[dict[str, Any]]) -> None:
    keys = [
        str(item.get("key") or "")
        for item in fresh
        if isinstance(item, dict) and item.get("key")
    ]
    if not keys:
        return
    spoken = [t for t in ((await sget(ctx, SPOKEN_KEY)) or []) if isinstance(t, str)]
    for key in keys:
        if key not in spoken:
            spoken.append(key)
    await sset(ctx, SPOKEN_KEY, spoken[-MAX_SPOKEN:])
