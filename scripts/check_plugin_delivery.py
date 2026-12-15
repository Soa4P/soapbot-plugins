#!/usr/bin/env python
"""Deterministic delivery regressions for scheduled/sending plugins.

第五轮审计 P-08..P-14 的内置回归：不联网、不用真实账号、不写生产数据库，
用固定时钟与模拟 storage/http/send 驱动真实插件代码（runpy 加载 main.py）。
覆盖空间草稿、自动聊天跨日额度与演练同源、B 站失败重试与提示时间、
心情日记周年独立判定、同日 upsert 与送达状态。

用法：
    python scripts/check_plugin_delivery.py
    python scripts/check_plugin_delivery.py --plugins qzone-composer,auto-chat
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import random
import runpy
import sys
import time
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

PACKAGES = Path(__file__).resolve().parent.parent / "packages"
USER = SimpleNamespace(session_key="demo")

_REAL_DATETIME = dt.datetime
_REAL_DATE = dt.date
_REAL_TIME = time.time
_REAL_RANDINT = random.randint


class Store(dict):
    def set(self, key, value):
        self[key] = deepcopy(value)

    def get(self, key, default=None):
        return deepcopy(super().get(key, default))


class Context:
    def __init__(self):
        self.storage = Store()
        self.commands = {}
        self.sent = []
        self.fail = False
        self.schedule = ""
        self.bilibili = self.http = self

    def command(self, name, **kwargs):
        return lambda fn: self.commands.setdefault(name, fn)

    def cron(self, schedule, **kwargs):
        self.schedule = schedule
        return self.command("tick")

    def on_message(self, fn):
        self.observe = fn
        return fn

    async def send(self, text, *, session_key):
        if self.fail:
            raise RuntimeError("simulated offline")
        self.sent.append((session_key, text))

    async def get_json(self, *args, **kwargs):
        return {
            "code": 0,
            "data": {"list": [{"bvid": "BVdemo", "title": "python demo"}]},
        }

    async def fetch(self, url, **kwargs):
        return (
            200,
            b"<rss><channel><item><title>New science discoveries today</title></item></channel></rss>",
        )

    async def invoke(self, command, *args):
        return await self.commands[command](USER, list(args))

    async def tick(self):
        await self.commands["tick"]()


class Clock:
    """固定时钟：同时替换 datetime.datetime / datetime.date / time.time / random.randint。"""

    def __init__(self, packages: Path):
        self.packages = packages
        self.point = [_REAL_DATETIME(2026, 12, 15, 10, 0)]

    def __enter__(self):
        point = self.point
        real_datetime = _REAL_DATETIME

        class FixedDatetime(real_datetime):
            @classmethod
            def now(cls, tz=None):
                return point[0] if tz is None else point[0].astimezone(tz)

        class FixedDate(_REAL_DATE):
            @classmethod
            def today(cls):
                return point[0].date()

        dt.datetime = FixedDatetime
        dt.date = FixedDate
        time.time = lambda: point[0].timestamp()
        random.randint = lambda lower, upper: lower
        return self

    def __exit__(self, *exc):
        dt.datetime = _REAL_DATETIME
        dt.date = _REAL_DATE
        time.time = _REAL_TIME
        random.randint = _REAL_RANDINT
        return False

    def set(self, value: dt.datetime):
        self.point[0] = value

    def add(self, **kwargs):
        self.point[0] = self.point[0] + dt.timedelta(**kwargs)


async def setup(packages: Path, name: str) -> Context:
    ctx = Context()
    module = runpy.run_path(str(packages / name / "main.py"))
    cls_name = "".join(part.capitalize() for part in name.split("-")) + "Plugin"
    await module[cls_name]().setup(ctx)
    return ctx


async def scenario_auto_chat_daily_reset(packages: Path, clock: Clock) -> None:
    ctx = await setup(packages, "auto-chat")
    await ctx.invoke("autochat-set", "0")
    start = clock.point[0]
    counts = []
    for hours in (0, 5, 10, 25, 30):
        clock.set(start + dt.timedelta(hours=hours))
        await ctx.observe(USER, "topic " + str(hours))
        await ctx.tick()
        counts.append(len(ctx.sent))
    assert counts == [1, 2, 2, 3, 4], counts


async def scenario_auto_dry_after_send(packages: Path, clock: Clock) -> None:
    ctx = await setup(packages, "auto-chat")
    await ctx.invoke("autochat-set", "0")
    await ctx.observe(USER, "first")
    await ctx.tick()
    clock.add(minutes=30)
    await ctx.observe(USER, "second")
    report = await ctx.invoke("autochat-dry")
    await ctx.tick()
    assert len(ctx.sent) == 1, ctx.sent
    assert "不会开口" in report, report


async def scenario_bili_retry(packages: Path, clock: Clock) -> None:
    ctx = await setup(packages, "bili-scroll")
    await ctx.invoke("bili-scroll-set", "python")
    clock.set(clock.point[0].replace(hour=21))
    ctx.fail = True
    await ctx.tick()
    seen_after_failure = ctx.storage.get("seen_bvids", [])
    clock.add(days=1)
    ctx.fail = False
    await ctx.tick()
    assert (seen_after_failure, len(ctx.sent)) == ([], 1), (seen_after_failure, ctx.sent)


async def scenario_bili_schedule(packages: Path, clock: Clock) -> None:
    ctx = await setup(packages, "bili-scroll")
    message = await ctx.invoke("bili-scroll-set", "python")
    minute, hour = ctx.schedule.split()[:2]
    expected = f"{int(hour):02d}:{int(minute):02d}"
    assert expected in message, (expected, message)


async def scenario_bili_no_repeat(packages: Path, clock: Clock) -> None:
    ctx = await setup(packages, "bili-scroll")
    await ctx.invoke("bili-scroll-set", "python")
    clock.set(clock.point[0].replace(hour=21))
    await ctx.tick()
    clock.add(days=1)
    await ctx.tick()
    assert len(ctx.sent) == 1, ctx.sent


async def scenario_qzone_draft_manual(packages: Path, clock: Clock) -> None:
    ctx = await setup(packages, "qzone-composer")
    await ctx.invoke("qzc-set")
    await ctx.invoke("qzc-draft-now")
    assert ctx.storage["draft"]["demo"]["text"]


async def scenario_qzone_draft_tick(packages: Path, clock: Clock) -> None:
    ctx = await setup(packages, "qzone-composer")
    await ctx.invoke("qzc-set")
    await ctx.tick()
    assert len(ctx.sent) == 1, ctx.sent
    assert ctx.storage["draft"]["demo"]["text"]


async def scenario_mood_anniversary(packages: Path, clock: Clock) -> None:
    for count in (0, 1, 6, 15):
        ctx = await setup(packages, "mood-diary")
        await ctx.invoke("mood-on")
        ctx.storage["first_talk"] = {"demo": {"date": "2025-12-15", "anniversaries": []}}
        ctx.storage["stats"] = {
            "demo": {"day": "2026-12-15", "count": count, "snippets": ["hello"]}
        }
        await ctx.tick()
        marked = ctx.storage["first_talk"]["demo"]["anniversaries"]
        assert (marked, any("365" in text for _, text in ctx.sent)) == ([2026], True), (
            count, marked, ctx.sent
        )


async def scenario_mood_failed_send(packages: Path, clock: Clock) -> None:
    ctx = await setup(packages, "mood-diary")
    await ctx.invoke("mood-on")
    ctx.storage["first_talk"] = {"demo": {"date": "2025-12-15", "anniversaries": []}}
    ctx.fail = True
    await ctx.tick()
    assert not ctx.storage["first_talk"]["demo"]["anniversaries"]


async def scenario_mood_once(packages: Path, clock: Clock) -> None:
    ctx = await setup(packages, "mood-diary")
    await ctx.invoke("mood-on")
    await ctx.tick()
    await ctx.tick()
    assert (len(ctx.storage["timeline"]["demo"]), len(ctx.sent)) == (1, 1), (
        ctx.storage["timeline"], ctx.sent
    )


async def scenario_mood_retry_same_day(packages: Path, clock: Clock) -> None:
    ctx = await setup(packages, "mood-diary")
    await ctx.invoke("mood-on")
    ctx.storage["first_talk"] = {"demo": {"date": "2025-12-15", "anniversaries": []}}
    ctx.fail = True
    await ctx.tick()
    ctx.fail = False
    await ctx.tick()
    assert len(ctx.sent) == 1 and "365" in ctx.sent[0][1], ctx.sent
    assert len(ctx.storage["timeline"]["demo"]) == 1, ctx.storage["timeline"]


async def scenario_mood_next_day(packages: Path, clock: Clock) -> None:
    ctx = await setup(packages, "mood-diary")
    await ctx.invoke("mood-on")
    await ctx.tick()
    clock.add(days=1)
    await ctx.tick()
    assert len(ctx.sent) == 2 and len(ctx.storage["timeline"]["demo"]) == 2, (
        ctx.sent, ctx.storage["timeline"]
    )


async def scenario_nudge_retry(packages: Path, clock: Clock) -> None:
    ctx = await setup(packages, "self-nudge")
    await ctx.invoke("nudge", "1m", "test")
    clock.add(minutes=2)
    ctx.fail = True
    await ctx.tick()
    assert len(ctx.storage["nudges"]) == 1, ctx.storage["nudges"]
    ctx.fail = False
    await ctx.tick()
    await ctx.tick()
    assert not ctx.storage["nudges"] and len(ctx.sent) == 1, (
        ctx.storage["nudges"], ctx.sent
    )


async def scenario_nudge_midnight(packages: Path, clock: Clock) -> None:
    ctx = await setup(packages, "self-nudge")
    clock.set(clock.point[0].replace(hour=23, minute=59))
    await ctx.invoke("nudge", "00:01", "tomorrow")
    await ctx.tick()
    assert not ctx.sent, ctx.sent
    clock.add(minutes=2)
    await ctx.tick()
    assert len(ctx.sent) == 1, ctx.sent


SCENARIOS: dict[str, list[tuple[str, object]]] = {
    "auto-chat": [
        ("auto_chat_daily_reset", scenario_auto_chat_daily_reset),
        ("auto_dry_after_send", scenario_auto_dry_after_send),
    ],
    "bili-scroll": [
        ("bili_retry", scenario_bili_retry),
        ("bili_schedule", scenario_bili_schedule),
        ("bili_no_repeat", scenario_bili_no_repeat),
    ],
    "qzone-composer": [
        ("qzone_draft_manual", scenario_qzone_draft_manual),
        ("qzone_draft_tick", scenario_qzone_draft_tick),
    ],
    "mood-diary": [
        ("mood_anniversary", scenario_mood_anniversary),
        ("mood_failed_send", scenario_mood_failed_send),
        ("mood_once", scenario_mood_once),
        ("mood_retry_same_day", scenario_mood_retry_same_day),
        ("mood_next_day", scenario_mood_next_day),
    ],
    "self-nudge": [
        ("nudge_retry", scenario_nudge_retry),
        ("nudge_midnight", scenario_nudge_midnight),
    ],
}


async def run(packages: Path, wanted: list[str]) -> int:
    failures: list[str] = []
    cases = 0
    for plugin, scenarios in SCENARIOS.items():
        if wanted and plugin not in wanted:
            continue
        if not (packages / plugin / "main.py").is_file():
            print(f"[skip] {plugin}: 包不存在")
            continue
        for name, scenario in scenarios:
            with Clock(packages) as clock:
                try:
                    await scenario(packages, clock)
                    cases += 1
                    print(f"[ok  ] {plugin}/{name}")
                except AssertionError as exc:
                    failures.append(f"{plugin}/{name}: {exc}")
                    print(f"[FAIL] {plugin}/{name}: {exc}")
                except Exception as exc:  # noqa: BLE001 - 单个场景失败不中断整轮
                    failures.append(f"{plugin}/{name}: {type(exc).__name__}: {exc}")
                    print(f"[FAIL] {plugin}/{name}: {type(exc).__name__}: {exc}")
    print()
    if failures:
        print(f"{len(failures)} 项失败（通过 {cases} 项）：")
        for item in failures:
            print(" - " + item)
        return 1
    print(f"全部通过（{cases} 项场景）")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="插件交付回归：定时任务、跨日额度与送达状态")
    parser.add_argument("--packages-dir", default=str(PACKAGES), help="插件包根目录")
    parser.add_argument("--plugins", default="", help="逗号分隔；空 = 全部")
    args = parser.parse_args()
    wanted = [item.strip() for item in args.plugins.split(",") if item.strip()]
    return asyncio.run(run(Path(args.packages_dir), wanted))


if __name__ == "__main__":
    sys.exit(main())
