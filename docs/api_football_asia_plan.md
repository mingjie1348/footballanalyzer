# API-Football 覆盖韩职（K League）与日职（J League）接入方案

- 文档日期：2026-10-31
- 项目：`d:\football-analyzer-master`（Python 3.12，纯标准库）
- 状态：方案文档；本次未修改任何现有代码
- 目标范围：只补 `team_form`（近期战绩）与 `h2h_record`（历史交锋）两个维度；不改维度权重、不改三注资金配比（本文档编写期为 60/30/10，2026-11-03 起调整为 50/40/10）、不改强分歧阈值、不改推荐方向逻辑

---

## 0. 结论先行

**可行性**：有条件可行，但**免费层不可行**。

1. **最大瓶颈不是 100 次/天，而是赛季权限。** API-Football 官方教程（2026-10-26）明确：Free 计划开放赛季为 `Year-4` 到 `Year-2`，按 2026 年口径即 **2022、2023、2024**，拿不到 2026 当前赛季的 K League 1 / J1 League 数据。因此免费层对“当前近期战绩”几乎是 0 覆盖。
2. **需要 Pro 层（官方价 19 美元/月、7,500 次/天，价格与额度以官方页面为准）** 才能访问当前赛季；在该前提下，按本项目每天约 59 场、亚洲 7 场左右的规模，API 调用量远低于额度，**额度不是问题，映射覆盖和赛季口径才是问题**。
3. **最大工程瓶颈是球队中文名 → API-Football 名称/ID 的精确映射**：韩职/日职存在改名、升班马、同名二队（如 Suwon FC 与 Suwon Samsung Bluewings）等情况，映射错一场就会把错误战绩算进分析，必须坚持“不确定就放弃”。
4. **覆盖预期**：Pro + 首批映射 + 缓存，韩职/日职场次中“近期战绩 + 交锋”双成功的目标为 **85%-95%**。以仓库内最新报告 `竞彩策略分析_20261031_152305.html` 为样本：59 场中亚洲 7 场（韩职 3、日职 2、澳超 2），其中 K/J 5 场，预计可覆盖 **4-5 场**；若同批接入澳超，7 场亚洲预计覆盖 **6-7 场**。免费层当前赛季覆盖 **0%**。
5. **现有代码已有基础**：`API_FOOTBALL_KEY_ENV`、`API_FOOTBALL_BASE`、`parse_api_fixtures`、`parse_api_h2h`、`_provider_for`、磁盘缓存、限流、`data/team_aliases.json` 中已登记韩职 292 / 日职 98（**这两个 ID 为现有配置值，需以官方 `/leagues` 核对，不能当作已确认事实**）。本方案是“补赛季、补球队索引、补额度治理、补映射”，不是另起一套架构。

**一句话**：免费层只能拿到 2022-2024 的历史数据，不能用于当前赛季；要真正覆盖韩职/日职，直接上 Pro，并把工作重心放在“赛季判定 + 球队索引 + 精确映射 + 缓存限流”。

---

## 1. 数据能力对照

### 1.1 API-Football 免费层与付费层

官方定价页（2026-10-31 访问）明确：Free 为 **100 次/天**；Pro 为 **19 美元/月、7,500 次/天**；Ultra 为 **29 美元/月、75,000 次/天**；Mega 为 **39 美元/月、150,000 次/天**；更长周期最高约 -30% 折扣；所有计划都开放所有端点与所有赛事，但 **Free 计划在可用赛季上受限**。每分钟限制：Free 常见口径为 **10 次/分钟**（公开资料与现有配置口径，**待官方文档核对**）；付费层的每分钟上限同样**以官方文档为准**。以上价格与额度均**以官方页面为准**，本文只作为测算输入。

| 能力 / 端点 | API-Football 免费层 | API-Football 付费层 | football-data.org 现状 | 本项目用途 |
|---|---|---|---|---|
| `/fixtures?team=&last=&to=` | 端点可用；仅 Year-4~Year-2 赛季（2026 年即 2022-2024，**待实测复核**）；100 次/天；每分钟约 10 次（公开资料口径，**待核对**） | 当前赛季 + 全量 | `/teams/{id}/matches`，仅 fd 已登记赛事 | 近期战绩 `team_form` |
| `/fixtures/headtohead?h2h=&last=` | 同上 | 同上 | `/matches/{id}/head2head` | 历史交锋 `h2h_record` |
| `/standings?league=&season=` | 端点可用，赛季受限 | 同上 | `/competitions/{code}/standings` | 可选；当前排名来自竞彩字符串，本期不改 |
| `/injuries`、`/sidelined` | 端点可用，但各联赛覆盖不一（**待核对**） | 同上 | 无 | 本期不使用；未来可做动机/疲劳，但不能假定有数据 |
| `/fixtures/lineups`、`/fixtures/statistics`、`/fixtures/events` | 端点可用，覆盖不一 | 同上 | 无 | 本期不使用 |
| `/odds` | 端点可用，覆盖不一 | 同上 | 无 | 本期不使用（已有竞彩 + 中国足彩网两路） |
| `/teams?league=&season=` | 端点可用，赛季受限 | 同上 | `/competitions/{code}/teams` | 队名→ID 索引（关键） |
| `/status` | 端点可用 | 同上 | 无 | 套餐/额度自检 |

> 重要：官方文档站可能被 Cloudflare 拦截，但 API 域名 `https://v3.football.api-sports.io` 正常直连；不要把“文档页打不开”当成 API 不可用。
>
> 另一个坑：**API-Football 在 Key 无效或套餐/赛季无权限时可能返回 HTTP 200，把错误放在 `errors` 对象里，而不是 4xx**。现有 `_request` 只判断返回是否为 dict，若不改，会继续把空 `response` 当成“无数据”反复请求，持续烧额度。

### 1.2 与 football-data.org 的字段差异

| 语义 | football-data.org | API-Football | 现有解析 |
|---|---|---|---|
| 比赛日期 | `utcDate` | `fixture.date` | `_safe_date` 统一取前 10 位 |
| 完赛状态 | `status = "FINISHED"` | `fixture.status.short in (FT, AET, PEN)` | 已有两套解析 |
| 比分 | `score.fullTime.home/away` | `goals.home/away` | 已有两套解析 |
| 主客队 ID | `homeTeam.id` / `awayTeam.id` | `teams.home.id` / `teams.away.id` | 已有两套解析 |
| 赛事 | `competition.code`（如 PL） | `league.id` + `season` | 联赛编码不同 |
| 赛季 | 由竞赛与日期隐含 | 显式 `season` 参数（赛季起始年） | **当前代码未处理赛季** |
| 错误 | HTTP 4xx/429 | 可能 HTTP 200 + `errors` | **当前代码未检查 `errors`** |
| 分页 | 无 | `paging.current/total` | 用 `last=5` 避免分页 |
| 时区 | UTC | UTC，可传 `timezone` | 统一按 UTC 日期截断 |

### 1.3 哪些维度能补、哪些不能补

| 维度 | 能否用 API-Football 补 | 说明 |
|---|---|---|
| `team_form` 近期战绩 | **能补** | `/fixtures?team&last&to`，按球队取近 5 场；需处理赛季与映射 |
| `h2h_record` 历史交锋 | **能补** | `/fixtures/headtohead?h2h&last`；需两队 ID 都解析成功 |
| `rank_strength` 排名实力 | 有条件补 | `/standings` 可提供，但当前排名来自竞彩 `[韩职1]` 字符串；本期**不改**，避免口径冲突 |
| `weather_impact` 天气 | 不需要 | 已有 Open-Meteo |
| `schedule_fatigue` 赛程疲劳 | 不能直接补 | API 无“疲劳”字段，需自行按赛程密度推导，本期不做 |
| `motivation` 比赛动机 | 不能可靠补 | 伤停/轮换只能做弱信号，且 K/J 覆盖待核对；本期不做 |
| 赔率类维度 | 不需要 | 已有竞彩 + 足彩网平均欧赔 |
| 伤停/阵容 | 可试用但不建议纳入本期 | 覆盖与时效不稳定，且会增加调用；先只补 form/h2h |

---

## 2. 联赛与球队编码

### 2.1 联赛 ID 与赛季模式

| 竞彩联赛 | API-Football league id | season 模式 | 赛季区间（官方口径） | 2026-10-31 当前赛季 | 核对方式 |
|---|---|---|---|---|---|
| 韩职（K League 1） | **292（现有配置值，待核对）** | calendar（自然年） | 通常 2 月-12 月（以官方赛程为准） | 2026 | `/leagues?id=292&season=2026` |
| 日职（J1 League） | **98（现有配置值，待核对）** | split（8 月跨年） | 2026-08-07 至 2027-06-06（J.League 官方） | 2026 | `/leagues?id=98&season=2026` |
| 澳超（A-League） | 188（现有配置值，待核对） | split（约 10 月跨年，**待核对**） | 以官方为准 | 2026（待核对） | `/leagues?id=188` |
| 韩职 K League 2 | 293（第三方列表可见，**待核对**；本期不用） | calendar | 以官方为准 | 2026 | `/leagues?id=293` |
| 日职 J2 | **待核对，不臆造** | split | 以官方为准 | 待核对 | `/leagues?search=J2` |

> `292` / `98` 来自仓库现有 `data/team_aliases.json`，第三方列表也能看到 `292 = K League 1`，但**最终必须以官方 `/leagues` 返回或 dashboard coverage 为准**。本文不写死任何球队 ID。

### 2.2 赛季跨年处理

- API-Football 的 `season` 参数是**赛季起始年**。
- **K League 1**：自然年赛季，`season = 比赛日期年份`。例如 2026-10-31 的比赛用 `season=2026`。
- **J1 League**：2026/27 赛季从 2026-08-07 开始、2027-06-06 结束，`season` 预计为 **2026**；2027 年 1-6 月的比赛仍属于 2026/27 赛季，**不能简单用比赛年份 2027**。若官方 `/leagues` 的 `seasons` 数组把该赛季标为 2027，则以接口返回为准，不硬编码。
- **澳超**：跨年赛季，具体分界月**待核对**；在未核对前不要接入，或按 J 联赛同样的 split 规则保守处理。

建议的赛季判定函数（实现时放在 `team_mapping.py` 或 `providers.py`，通过 `league_meta` 配置）：

```python
def api_season(meta: dict, match_date: str) -> int:
    """按联赛赛季模式计算 API-Football 的 season（起始年）。"""
    year = int(match_date[:4])
    month = int(match_date[5:7])
    if meta.get("season_mode") == "split":
        split_month = int(meta.get("split_month", 8))
        return year if month >= split_month else year - 1
    return year
```

- 赛季切换期要当作“正常无数据”：
  - K League 1 通常在 12 月-次年 2 月无联赛；
  - J1 2026/27 在 2026-12-19 至 2027-02-13 有冬歇（J.League 官方赛程）；
  - 这期间的 `results=0` 不能反复重试，也不能伪造数据。
- **升降级与改名**：每个赛季开始前用 `/teams?league=&season=` 重新拉取球队索引，不写死整季名单；升班马未映射时放弃该场并记录，赛季中再补别名。

---

## 3. 调用预算测算

### 3.1 先看真实样本

仓库最新报告 `竞彩策略分析_20261031_152305.html`：

- 总场次：59
- 亚洲场次：7（韩职 3、日职 2、澳超 2）
- 其中韩职 + 日职：5 场

以下按“K/J 5 场”“亚洲 7 场”“亚洲 12-15 场”和“全量 59 场”分别测算。

### 3.2 单次调用的组成

| 动作 | 次数 | 缓存键 | 建议 TTL | 说明 |
|---|---|---|---|---|
| 联赛球队索引 `/teams?league=&season=` | 1 次/联赛/赛季 | `league + season` | 7 天 | 替代现有逐队 `/teams?search`，把解析成本压到每联赛 1 次 |
| 近期战绩 `/fixtures?team=&last=&to=` | 1 次/唯一球队/天 | `team + to + last` | 24 小时 | 设 `U` 为唯一球队数，最多 `2 × 场次` |
| 历史交锋 `/fixtures/headtohead?h2h=&last=` | 1 次/唯一对阵/天 | `pair + to + last` | 24 小时 | 设 `M` 为场次数 |
| 球队 ID 解析 | 0 次（索引内匹配） | — | — | 不再逐队发 `/teams?search` |
| 重试 | 仅失败时 | — | — | 3 次退避；429 额外等待 |
| `/status` 自检 | 1 次/天 | — | — | 可选，用于读取额度 |

### 3.3 单轮调用估算区间

| 场景 | 场次 | 唯一球队 U（上限） | 交锋 M | 冷缓存、用球队索引 | 冷缓存、沿用现有逐队搜索 | 热缓存（24h 内） |
|---|---:|---:|---:|---:|---:|---:|
| 样本日 K/J | 5 | 10 | 5 | 2 + 10 + 5 = **17** | 10 + 10 + 5 = **25** | **0** |
| 样本日含澳超 | 7 | 14 | 7 | 3 + 14 + 7 = **24** | 14 + 14 + 7 = **35** | **0** |
| 亚洲 12 场 | 12 | 24 | 12 | 2 + 24 + 12 = **38** | 24 + 24 + 12 = **60** | **0-2** |
| 亚洲 15 场 | 15 | 30 | 15 | 2 + 30 + 15 = **47** | 30 + 30 + 15 = **75** | **0-2** |
| 全量 59 场都走 API（不推荐） | 59 | 118 | 59 | 2 + 118 + 59 = **179** | 118 + 118 + 59 = **295** | 0-5 |

> `U` 取上限 `2 × 场次`；同一球队在同轮重复出现会降低实际值。重试、429 等待、空结果重查不计入。

**单轮实际要打多少次（结论口径）**：

- 样本日（K/J 5 场、亚洲 7 场）：冷启动 **17-35 次**，热缓存 **0-2 次**；规划带取 **20-40 次/轮**。
- 亚洲 12-15 场：冷启动 **38-75 次**，热缓存 **0-5 次**；规划带取 **40-75 次/轮**。
- 全量 59 场：冷启动 **179-295 次**，按 10 次/分保守估算约 18-30 分钟（实际速率以套餐为准），**不可接受**；必须只对亚洲联赛启用，并预热缓存。

### 3.4 对照免费层额度与现有配置

- **Free 100 次/天；每分钟约 10 次（公开资料口径，待核对）**：
  - 样本日冷启动 17-35 次，额度足够；
  - 亚洲 12-15 场冷启动 38-75 次，一轮够、两轮可能超（75 × 2 = 150）；
  - 但免费层赛季限制使当前赛季数据为 0，**额度不是决定性因素**。
- **Pro 7,500 次/天**：即使全量 59 场走 API（179-295 次）也只占约 2.4%-4%，额度充裕；真正的约束是每分钟速率和运行时长。
- **现有配置的硬上限**：`REAL_STATS_MAX_CALLS_PER_RUN=30`、`REAL_STATS_MAX_MATCHES_PER_RUN=10`。
  - 样本日 7 场冷启动 35 次 → 30 次上限会在第 6 场左右截断；
  - 亚洲 12 场冷启动 60 次 → 只能覆盖一半；
  - 全局 10 场上限按竞彩返回顺序截断，**亚洲场次可能被欧洲场次“饿死”**。
- **建议的额度与缓存策略**：
  - 亚洲池单独设 `ASIA_MAX_MATCHES_PER_RUN=20`、`ASIA_MAX_CALLS_PER_RUN=60`；
  - 全局保留 `REAL_STATS_MAX_CALLS_PER_RUN`，但亚洲池优先；
  - 日软上限 `API_FOOTBALL_DAILY_LIMIT=90`（Free）/按套餐配置，预留约 10 次给 `/status` 和重试；
  - 球队索引 7 天、战绩/交锋 24 小时；URL 带 `to=比赛日期`，避免跨日复用导致“近 5 场”被截断；
  - 持久化“日期 + 已用次数”计数文件，按 UTC 00:00 重置，防止一天多轮把额度打穿；
  - 预跑/预热脚本在开盘前把亚洲球队索引和战绩缓存好，正式运行时只补新场次。

---

## 4. 模块结构

### 4.1 现有调用链

```
main.py
  └─ MatchAnalyzer.analyze_all_matches
       └─ TeamStatsFetcher.get_team_stats / get_h2h_record
            └─ RealStatsFetcher.ensure_match / fetch_h2h
                 ├─ TeamMapper（data/team_aliases.json）
                 ├─ _request（football_data / api_football，磁盘缓存 + 限流）
                 └─ parse_fd_* / parse_api_*
```

现有已经具备：`API_FOOTBALL_KEY_ENV`、`API_FOOTBALL_BASE`、API 解析函数、`_provider_for` 选择、`cache/real_stats` 缓存、`RateLimiter`、失败降级。缺的是：**赛季参数、球队索引、额度持久化、按联赛分池、payload `errors` 检查**。

### 4.2 建议的 provider 抽象（最小改动）

新增 `football_analyzer/data_fetchers/providers.py`，用一个轻量协议把 fd 与 API-Football 统一起来，**不改变 `RealStatsFetcher.ensure_match/fetch_h2h` 的对外签名**，因此 `team_stats.py`、`match_analyzer.py`、`strategy.py`、`html_report.py` 都不需要改。

```python
from typing import Optional, Protocol

class StatsProvider(Protocol):
    name: str

    def team_index(self, league_code: int, season: int) -> Optional[list[dict]]:
        """返回 [{name, id}, ...]；失败返回 None"""

    def team_form(self, team_id: int, before_date: str, limit: int) -> Optional[dict]:
        """返回 {recent_form, goals_scored, goals_conceded}；失败返回 None"""

    def head2head(self, home_id: int, away_id: int, before_date: str, limit: int) -> Optional[dict]:
        """返回 {total_matches, home_wins, draws, away_wins, recent_results}；失败返回 None"""
```

- `ApiFootballProvider`：封装 `/teams?league&season`、`/fixtures?team&last&to`、`/fixtures/headtohead?h2h&last`，复用现有 `parse_api_fixtures` / `parse_api_h2h`。
- `FootballDataProvider`：封装现有 `/competitions/{code}/teams`、`/teams/{id}/matches`、`/matches/{id}/head2head`，复用现有 `parse_fd_*`。
- `RealStatsFetcher._provider_for(meta)` 从“返回字符串”改为“返回 provider 对象”；`ensure_match` 返回结构保持 `{"provider": "api_football", "home_id", "away_id", "home", "away"}`，其中 `provider` 仍写字符串，兼容现有报告与统计。
- `_resolve_team` 改为：先查 `provider.team_index(league_code, season)`，再用 `TeamMapper.match_payload_team` 精确匹配；不再逐队 `/teams?search`。

### 4.3 文件与函数边界

| 文件 | 动作 | 边界 |
|---|---|---|
| `football_analyzer/data_fetchers/providers.py` | 新增 | `StatsProvider` 协议、`ApiFootballProvider`、`FootballDataProvider`、`_check_api_errors` |
| `football_analyzer/data_fetchers/real_stats.py` | 改造 | `_provider_for` 返回对象；`_resolve_team` 用索引；`_request` 支持 provider + 日额度；新增 `prepare(matches)` 只预热亚洲场次；`ensure_match`/`fetch_h2h` 签名不变 |
| `football_analyzer/data_fetchers/team_mapping.py` | 小改 | `league_meta` 读取 `season_mode` / `split_month`；`resolve` 逻辑不变 |
| `football_analyzer/config.py` | 新增常量 | 不改 `ANALYSIS_WEIGHTS`、`BETTING_CONFIG`、强分歧阈值 |
| `data/team_aliases.json` | 扩充 | `leagues` 增加 `season_mode` / `split_month`；`teams` 增加韩职/日职别名；**不写 ID** |
| `scripts/check_asia_coverage.py` | 新增（建议） | 只读校验：联赛/赛季/球队索引/映射覆盖率，不参与主流程 |
| `tests/fixtures/api_*_asia.json` | 可选 | 离线解析样本，供现有 `scripts/check_real_stats_fixtures.py` 复用 |

`prepare(matches)` 的作用：在 `MatchAnalyzer.analyze_all_matches` 开头调用一次，先对亚洲联赛的场次执行 `ensure_match` / `fetch_h2h`，把结果放进 `_match_cache` / `_memory`；后续正常循环命中内存缓存，不额外发请求。**只影响取数顺序，不改变分析顺序、评分和推荐。**

### 4.4 密钥读取

- 只读环境变量 `API_FOOTBALL_KEY`；`FOOTBALL_DATA_TOKEN` 保持现状。
- **绝不写盘、不写进报告、不写进日志。** 现有 `summary_lines` 只展示额度头，不展示 Key；新增 provider 必须沿用。
- 推荐启动方式：

```powershell
$env:API_FOOTBALL_KEY = "<your-key>"
python -X utf8 -u -m football_analyzer.main
```

- 未配置 Key 时：`available=False`，不发任何请求，`team_form` / `h2h_record` 两个维度整体跳过，报告写明“未配置 Key”，不伪造数据。

### 4.5 缓存目录与失效策略

建议沿用现有目录形状，按 provider/kind 分目录：

```
cache/real_stats/
├─ football_data/
│  ├─ team_index/ team_matches/ fixtures/ h2h/
└─ api_football/
   ├─ team_index/       # 7 天
   ├─ team_matches/     # 24 小时，URL 带 to=比赛日期
   ├─ h2h/              # 24 小时，URL 带 to=比赛日期
   └─ quota.json        # {"date_utc": "...", "count": N, "limit": M}
```

- 缓存键：`sha1(provider + url)[:16]`，沿用现有 `_cache_path`。
- TTL：球队索引 7 天；战绩/交锋 24 小时；空结果建议 6 小时；**错误响应不缓存**。
- 赛季切换：球队索引键包含 `season`，新赛季自然换键；旧赛季缓存可保留，不必主动删。
- 额度文件只存日期与次数，不含密钥；按 UTC 00:00 重置。

### 4.6 失败降级

| 场景 | 行为 |
|---|---|
| 无 Key | 整体关闭，不请求，两维度跳过 |
| HTTP 401/403 | 本轮禁用该 provider，记录一次警告，不重试 |
| HTTP 200 + `errors` 含认证/套餐错误 | **先检查 `errors`，立即禁用该 provider 本轮**，不把空 `response` 当正常数据 |
| HTTP 200 + `errors` 含赛季/联赛无权限 | 仅跳过对应联赛/赛季并记录，不重试；不因此禁用其他可用联赛 |
| HTTP 429 | 等待 60 秒重试一次；仍失败则禁用本轮 |
| 5xx / 超时 | 退避重试 3 次；仍失败跳过该请求 |
| `response=[]` / `results=0` | 返回 None，由分析层跳过维度；不填默认值 |
| 日额度耗尽 | 停止调用并记录；已缓存结果继续用，剩余场次跳过 |
| 球队映射失败 | 放弃该场，计入 `unmapped_matches`，不猜、不模糊匹配 |

> 现有代码的 `_request` 对 HTTP 200 的 `errors` 不敏感，这是接入前必须补的第一件事。

---

## 5. 球队中文名映射

### 5.1 映射策略

1. `league_meta` 提供 API league id 与 `season_for(match_date)`。
2. 调 `/teams?league={id}&season={season}` 一次，构建 `normalize_name(team.name) -> team.id` 索引。
3. `TeamMapper.resolve(league, 中文名)` 返回现有 `aliases`（英文候选名）。
4. 对每个 alias 做 `normalize_name`，在索引中**精确匹配**；命中唯一 ID 才算成功。
5. 0 个命中或多于 1 个命中 → `None`，放弃该场并记录；**不做子串、模糊、翻译猜测**。
6. 球队索引缓存 7 天；解析出的 `{league, season, 中文名 -> id}` 也建议落盘缓存，避免每日重复解析。
7. 改名/升班马：手动把新名称加入 `data/team_aliases.json`，不要靠模糊匹配自动吸收。

> API-Football 不返回中文名；中文映射是本地职责，不能指望接口自动翻译。

### 5.2 首批清单（示例，不含 ID）

以下为现有 `data/team_aliases.json` 中的韩职/日职条目摘要。**API 名称候选需以 `/teams?league=&season=` 返回核对**；球队 ID 一律运行时从索引取，文档不写。

**韩职（K League 1，现有 12 队）**

| 中文名 | API 名称候选 | 备注 |
|---|---|---|
| 蔚山现代 | Ulsan HD / Ulsan Hyundai FC | 近年有改名，保留两个别名 |
| 全北现代 | Jeonbuk Hyundai Motors / Jeonbuk Motors | 常见两种写法 |
| 首尔FC | FC Seoul | — |
| 浦项制铁 | Pohang Steelers | — |
| 江原FC | Gangwon FC | — |
| 大邱FC | Daegu FC | — |
| 仁川联 | Incheon United | — |
| 光州FC | Gwangju FC | — |
| 水原FC | Suwon FC | 注意与 Suwon Samsung Bluewings 区分 |
| 济州联 | Jeju United / Jeju SK FC | 改名情况**待核对** |
| 大田市民 | Daejeon Hana Citizen | — |
| 金泉尚武 | Gimcheon Sangmu | 军队球队，名称稳定 |

**日职（J1 League，现有 19 队）**

| 中文名 | API 名称候选 | 备注 |
|---|---|---|
| 鹿岛鹿角 | Kashima Antlers | — |
| 柏太阳神 | Kashiwa Reysol | — |
| 神户胜利船 | Vissel Kobe | — |
| 广岛三箭 | Sanfrecce Hiroshima | — |
| 川崎前锋 | Kawasaki Frontale | — |
| 浦和红钻 | Urawa Red Diamonds | — |
| 横滨水手 | Yokohama F. Marinos | — |
| 大阪钢巴 | Gamba Osaka | — |
| 大阪樱花 | Cerezo Osaka | — |
| 名古屋鲸八 | Nagoya Grampus | — |
| 东京FC | FC Tokyo | — |
| 町田泽维亚 | Machida Zelvia | — |
| 京都不死鸟 | Kyoto Sanga | — |
| 湘南海洋 | Shonan Bellmare | — |
| 新潟天鹅 | Albirex Niigata | — |
| 横滨FC | Yokohama FC | 与横滨水手区分 |
| 清水心跳 | Shimizu S-Pulse | — |
| 冈山绿雉 | Fagiano Okayama | — |
| 福冈黄蜂 | Avispa Fukuoka | — |

> 2026 赛季 J1 参赛队数量与具体名单**待官方名单核对**；若出现未收录的升班马，按“未映射放弃”处理，并在赛季初补齐。韩职同理。

### 5.3 不确定时放弃的规则

- 只接受规范化后的**精确同名**；不接受子串、编辑距离、拼音/翻译猜测。
- 同一联赛索引中出现多个同名候选 → 放弃。
- 候选属于二队/青年队（名称含 `II`、`B`、`U21`、`Reserves` 等）→ 放弃，除非别名明确指向。
- 目标球队不在该联赛索引中 → 放弃；**不要退化为全局 `/teams?search`**，否则可能映射到其他联赛同名队。
- 名称变体未收录 → 放弃并记录，人工补别名后再启用。
- 每次放弃都输出 `[WARN] 球队映射失败`，包含联赛、中文名、赛季、候选数量，便于补别名。

---

## 6. 上线步骤与验证清单

### 6.1 步骤序列

| 阶段 | 动作 | 命令 / 判据 | 失败处理 |
|---|---|---|---|
| 0 | 申请 Key，设置环境变量 | `$env:API_FOOTBALL_KEY="<key>"`；`python -c "import os; print(bool(os.environ.get('API_FOOTBALL_KEY')))"` | 未设置则不启用 |
| 1 | 套餐与额度自检 | `Invoke-RestMethod -Headers @{ "x-apisports-key"=$env:API_FOOTBALL_KEY } "https://v3.football.api-sports.io/status"` | 判据：`errors` 为空；`subscription.plan` 为 Pro+；`requests.limit_day` 符合预期 |
| 2 | 联赛/赛季核对 | `/leagues?id=292&season=2026`、`/leagues?id=98&season=2026` | 判据：`seasons` 含 2026；`coverage.fixtures=true`；否则停在该阶段 |
| 3 | 球队索引核对 | `/teams?league=292&season=2026`、`/teams?league=98&season=2026` | 判据：队伍数与官方名单一致；首批清单能精确匹配 |
| 4 | 单队/单对取样 | `/fixtures?team={id}&last=5&to=2026-10-31`、`/fixtures/headtohead?h2h={id1}-{id2}&last=5` | 判据：`results>=1`；状态 FT/AET/PEN；比分非空 |
| 5 | 离线解析测试 | `python scripts/check_real_stats_fixtures.py`；补充 K/J 样本后应通过 | 解析失败则先修解析，不接主流程 |
| 6 | 映射预检 | `python scripts/check_asia_coverage.py --date 2026-10-31 --dry-run`（建议新增脚本） | 判据：亚洲球队映射覆盖率 ≥90%；未映射清单可解释 |
| 7 | 实跑 | `python -X utf8 -u -m football_analyzer.main`（或 `run.bat`） | 判据见 6.2；失败则回滚 |
| 8 | 一致性与降级 | 同一份数据重跑两次；清空 Key；设置错误 Key；指向不可达地址 | 判据见 6.3 |
| 9 | 回滚 | 见 6.4 | 配置级回滚，不动代码 |

> 本次只写方案，未执行第 1-8 步；上述命令供实现后验证使用。

### 6.2 成功判据

| 指标 | 目标 |
|---|---|
| 联赛/赛季校验 | `/leagues` 的 2026 赛季与 `coverage.fixtures` 均通过 |
| 球队映射覆盖率 | 亚洲场次双方球队 ≥90%（目标 95%） |
| 真实数据场次 | 亚洲场次 `form_ok` ≥85%，`h2h_ok` ≥80% |
| 单轮调用 | 样本日冷启动 ≤40 次；亚洲 12-15 场冷启动 ≤75 次 |
| 热缓存 | 同一天第二轮 ≤5 次 |
| 日额度 | ≤90 次（Free）或不超过套餐的 10% |
| 推荐变化 | 只允许韩职/日职等亚洲场次变化；欧洲场次与无 Key 基线一致 |
| 策略不变 | 三注资金配比 50% / 40% / 10%（2026-11-03 起定稿，编写期为 60% / 30% / 10%）；强分歧阈值不变 |
| 数据真实性 | 无随机数、无赔率反推、无固定默认值；缺失维度重新归一化 |

具体检查点：

- 终端汇总应出现类似：`真实战绩/交锋：映射成功 X 场，映射失败 Y 场...`、`近期战绩成功 A 队，历史交锋成功 B 场，API 调用 C 次，缓存命中 D 次`。
- HTML 报告中韩职/日职场次应出现真实数据来源标记，且没有“模拟/默认”值。
- 对比接入前后：欧洲场次的推荐方向与置信度应完全一致；只有亚洲场次允许变化。
- 同批数据重跑：推荐、置信度、快照内容一致（允许缓存命中次数不同）。

### 6.3 降级验证

| 场景 | 期望 |
|---|---|
| 清空 `API_FOOTBALL_KEY` | 不发请求，亚洲 form/h2h 跳过，报告正常生成 |
| 错误 Key | HTTP 200 + `errors` 被识别，本轮禁用，程序不崩、不反复请求 |
| 429 / 日额度耗尽 | 停止调用并告警；已缓存结果继续用 |
| 域名不可达/超时 | 3 次重试后跳过，主流程完成 |
| `/leagues` 无 2026 赛季 | 明确告警“当前套餐无该赛季”，不把空数据当正常 |
| 球队改名/升班马未映射 | 仅该场跳过，其他场次不受影响 |

### 6.4 回滚方式

1. 新增开关 `REAL_STATS_ASIA_ENABLED=0`：亚洲联赛全部跳过，欧洲 fd 路径不变。
2. 删除/清空 `API_FOOTBALL_KEY`：API 路径整体关闭，fd 仍可用。
3. `REAL_STATS_ENABLED=0`：所有真实数据维度关闭，回到纯赔率/排名/天气基线。
4. 删除 `cache/real_stats/api_football`：强制冷启动，排除坏缓存影响。
5. 因为不改权重、资金配比、阈值和报告结构，回滚只需环境变量，不需要回退代码。

---

## 7. 风险与成本

| 风险 | 影响 | 概率 | 缓解 |
|---|---|---|---|
| **免费层赛季限制** | 当前赛季 0 数据，方案对免费层不可用 | 确定（官方口径） | 直接使用 Pro；不要用 2022-2024 数据冒充当前状态 |
| 100 次/天；每分钟限制（Free 约 10 次/分，待核对） | 多轮运行/冷启动易超 | 中 | 缓存、球队索引、日额度计数、预留 10 次余量 |
| 付费价格 | Pro 19 美元/月、Ultra 29、Mega 39（以官方为准） | — | 先 Pro；按实际调用量再升级 |
| 球队映射覆盖 | 升班马、改名、同名二队 → 该场放弃 | 中高 | 精确匹配 + 人工别名 + 每赛季刷新索引 |
| API 数据覆盖 | K/J 的 fixtures/standings/h2h 覆盖**待核对**；伤停/阵容更低 | 中 | 接前用 `/leagues` 的 `coverage` 校验；只补 form/h2h |
| 接口稳定性 | 据公开资料未见官方 SLA、状态页与 webhook（**待核对**）；数据 as-is | 中 | 超时、重试、缓存、无 Key/坏 Key 降级 |
| 文档站 Cloudflare | 文档页可能 403，但 API 域名可直连 | 低 | 用 API 域名；不要抓官网页面 |
| HTTP 200 + `errors` | 坏 Key/无赛季被当空数据，持续烧额度 | 高（若不改） | 解析前检查 `errors`，认证/套餐/赛季错误立即停用 |
| ToS 约束 | 禁止转售数据、禁止多开免费号；投注平台/大规模分发可能需额外授权 | 中 | 仅内部个人分析使用；商用前联系官方并核对条款 |
| 赛季切换缺口 | K 联赛 12-2 月、J 联赛冬歇 12/19-2/13；年初赛季参数切换 | 中 | 用 `season_for` 规则；空结果不重试、不伪造 |
| 时区差异 | UTC 日期与北京时间跨日 | 低 | URL 带 `to=比赛日期`；过滤 `< match_date`；必要时 ±1 天 |
| 口径冲突 | API 排名/队名与竞彩不一致 | 中 | 只补 form/h2h，不用 API 排名覆盖竞彩排名 |

**成本小结**

- 免费层：0 元，但对当前赛季不可用，等于不可行。
- Pro：19 美元/月（官方价，待核对汇率与折扣），7,500 次/天；本项目亚洲补数据每天约 40-75 次，占用不到 1%。
- Ultra/Mega：本项目无必要。
- 工程成本：1 个新 provider 文件、1 个改造 fetcher、配置与别名扩充、1 个只读校验脚本；仍然零第三方依赖。
- 运行时间：冷启动 40-75 次按 10 次/分保守估算约 4-8 分钟（实际速率以套餐为准）；热缓存基本 <1 分钟。建议开盘前预热。

---

## 8. 参考与核对来源

- API-Football 定价：<https://www.api-football.com/pricing>（Free 100 次/天；Pro 19 美元/7,500；Ultra 29/75,000；Mega 39/150,000；2026-10-31 访问，**以官方为准**）。每分钟限制未在该页展示，Free 约 10 次/分为公开资料口径，**待核对**。
- API-Football 免费层赛季说明：<https://www.api-football.com/news/post/how-to-get-all-data-from-a-league-with-api-football>（Free 覆盖 `Year-4` ~ `Year-2`，2026 年即 2022-2024；2026-10-31 访问）
- API-Football 条款：<https://www.api-football.com/terms>（禁止转售、账号个人使用、数据 as-is、投注/大规模分发可能需额外授权；2026-10-31 访问）
- API-Football 覆盖查询：<https://www.api-football.com/coverage>（K/J 的 fixtures/standings/h2h/伤停覆盖**待核对**）
- J.League 2026/27 赛季：<https://www.jleague.jp/corporate/about_competitions/season/>、<https://www.jleague.jp/news/article/34183/>（2026-08-07 至 2027-06-06；冬歇 2026-12-19 至 2027-02-13）
- 现有实现：[real_stats.py](../football_analyzer/data_fetchers/real_stats.py)、[team_mapping.py](../football_analyzer/data_fetchers/team_mapping.py)、[team_aliases.json](../data/team_aliases.json)、[config.py](../football_analyzer/config.py)、[check_real_stats_fixtures.py](../scripts/check_real_stats_fixtures.py)
- 样本报告：`竞彩策略分析_20261031_152305.html`（59 场，亚洲 7 场：韩职 3、日职 2、澳超 2）

> 所有标注“待核对 / 以官方为准”的 ID、额度、价格、球队名单与覆盖信息，必须在实现前用官方 `/leagues`、`/teams`、`/status`、dashboard coverage 或官方定价页逐项复核；不要把本文的现有配置值当成已验证事实。
