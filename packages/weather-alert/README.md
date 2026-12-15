# weather-alert（soapbot 插件）

改编自 [not-zai/weather-watch](https://github.com/not-zai/weather-watch)（MIT）。
原版分工保留：插件只负责**存**与**按队列播报**，说不说、怎么说由 agent/操作者决定。
预警原文来自中央气象台公开接口，当前天气来自 open-meteo——两个端点都无凭据、只读。

## 命令

| 命令 | 作用 |
|---|---|
| `/weather-set <省份> <纬度> <经度>` | 一次性配置；目标会话自动取当前会话；经纬度须有限，纬度 ±90、经度 ±180（0 合法） |
| `/weather` | 当前天气 + 新预警（只读，不标记已说） |
| `/weather-pending` | 看未播报的预警（只读） |
| `/weather-ack` | 管理员确认：把当前预警标记为已说 |
| `/weather-clear` | 清空去重记录 |

## 能力与边界

| 能力 | 用途 | 收窄 |
|---|---|---|
| `http` | 只 GET 两个公开端点（nmc.cn / open-meteo） | 无凭据；宿主做 SSRF 防护（禁重定向/体积与超时上限，但**没有目的地白名单**） |
| `cron` | 每小时抓一次 | 无配置时跳过，不猜默认地点 |
| `storage` | 配置 + 已播报去重键（目标会话+地区+预警 ID，上限 200） | 加密 storage，不出插件命名空间 |
| `send` | 新预警播到配置会话 | 只发往 `/weather-set` 时的那个会话 |
| `command` | 上表四个 | — |

与原版的差异：原版写本地 JSON 文件由外部 daemon 读；soapbot 版没有 daemon——cron
就是 tick，`send` 就是投递，队列就是 storage。三档分区（区/市/周边）在 findAlarm
的返回里没有稳定字段，v1 只按省抓取，分档留给后续版本。

## 0.2.2：查询只读与去重键

- `/weather` 与 `/weather-pending` 只读：不再在查询时写去重表，避免一个会话查看后
  把预警从配置会话的待播队列里吞掉。
- 去重键由「目标会话 + 地区 + 预警 ID」组成；只有 cron 成功 `send` 或管理员
  `/weather-ack` 后写入；`spoken` 为空时不会因文案相同误判。
- 纬度/经度用 `is None` 判断缺失，拒绝 NaN/Inf 与越界值，0 和边界值可用。

## 0.2.5：分批推进与响应校验（修复 0.2.4 隔离加载）

- 当前有效预警的送达状态单独存在 `active_alerts`（按目标会话+地区+预警 ID），
  历史已送达缓存 `spoken_titles` 只收失效记录并保留 200 条；不再在去重前截断前 20 条。
- cron 每轮最多发送 20 条，成功的轮次记录进度，后续轮次继续推进；相同数据重复轮询
  不重发。
- `/weather-pending` 与 `/weather` 对 `data` 非对象、`alert` 非列表、JSON 损坏等
  响应格式异常给出「暂时无法获取预警」，不再抛 `AttributeError`；cron 记录原因并
  保留上次成功状态。
