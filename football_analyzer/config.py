"""
配置文件
"""

# 竞彩官网API
SPORTTERY_API = "https://webapi.sporttery.cn/gateway/jc/football/getMatchCalculatorV1.qry"
SPORTTERY_MAIN = "https://www.sporttery.cn/"
SPORTTERY_POOL_CODES = "had,hhad,crs"
SPORTTERY_CHANNEL = "c923-jc-jsfb"

# 天气API (Open-Meteo, 免费无需API Key)
OPEN_METEO_API = "https://api.open-meteo.com/v1/forecast"

# 主队所在城市：天气按主队城市 + 开赛时段查询；未收录的球队跳过天气维度（不猜城市）
TEAM_CITIES = {
    "挪超": {
        "罗森博格": "Trondheim",
        "莫尔德": "Molde",
        "布兰": "Bergen",
        "博德闪耀": "Bodo",
        "维京": "Stavanger",
        "利勒斯特罗姆": "Lillestrom",
        "萨普斯堡": "Sarpsborg",
        "瓦勒伦加": "Oslo",
        "特罗姆瑟": "Tromso",
        "汉坎": "Hamar",
        "克里斯蒂安松": "Kristiansund",
        "海于格松": "Haugesund",
        "奥德": "Skien",
        "斯特罗姆加斯特": "Drammen",
        "桑德菲杰": "Sandefjord",
        "费德列斯达": "Fredrikstad",
        "腓特烈": "Fredrikstad",
        "KFUM奥斯陆": "Oslo",
    },
    "芬超": {
        "赫尔辛基": "Helsinki",
        "国际图尔库": "Turku",
        "国际图尔": "Turku",
        "拉赫蒂": "Lahti",
        "哈卡": "Valkeakoski",
        "伊尔韦斯": "Tampere",
        "塞伊奈约基": "Seinajoki",
        "瓦萨": "Vaasa",
        "玛丽港": "Mariehamn",
        "库普斯": "Kuopio",
        "格尼斯坦": "Helsinki",
        "赫尔火花": "Helsinki",
        "科特卡": "Kotka",
        "雅罗": "Pietarsaari",
    },
    "瑞超": {
        "马尔默": "Malmo",
        "哥德堡": "Gothenburg",
        "佐加顿斯": "Stockholm",
        "哈马比": "Stockholm",
        "索尔纳": "Stockholm",
        "北雪平": "Norrkoping",
        "埃尔夫斯堡": "Boras",
        "赫根": "Gothenburg",
        "米亚尔比": "Hallevik",
        "天狼星": "Uppsala",
        "代格福什": "Degerfors",
        "韦纳穆": "Varnamo",
        "盖斯": "Gothenburg",
        "布洛马波卡纳": "Stockholm",
        "奥斯达": "Vaxjo",
        "哈尔姆斯塔德": "Halmstad",
    },
    "韩职": {
        "蔚山现代": "Ulsan",
        "全北现代": "Jeonju",
        "首尔FC": "Seoul",
        "浦项制铁": "Pohang",
        "江原FC": "Chuncheon",
        "大邱FC": "Daegu",
        "仁川联": "Incheon",
        "光州FC": "Gwangju",
        "水原FC": "Suwon",
        "济州联": "Jeju",
        "大田市民": "Daejeon",
        "金泉尚武": "Gimcheon",
    },
    "英超": {
        "阿森纳": "London", "切尔西": "London", "热刺": "London", "水晶宫": "London",
        "西汉姆": "London", "布伦特福德": "London", "富勒姆": "London",
        "曼城": "Manchester", "曼联": "Manchester",
        "利物浦": "Liverpool", "埃弗顿": "Liverpool",
        "阿斯顿维拉": "Birmingham",
        "布莱顿": "Brighton",
        "伯恩茅斯": "Bournemouth",
        "利兹联": "Leeds",
        "纽卡斯尔": "Newcastle",
        "诺丁汉森林": "Nottingham",
        "谢菲尔德联": "Sheffield",
        "伯恩利": "Burnley",
        "卢顿": "Luton",
    },
    "西甲": {
        "巴萨": "Barcelona", "巴塞罗那": "Barcelona",
        "皇马": "Madrid", "皇家马德里": "Madrid", "马德里竞技": "Madrid",
        "马竞": "Madrid",
        "塞维利亚": "Seville", "贝蒂斯": "Seville", "皇家贝蒂斯": "Seville",
        "赫塔费": "Madrid",
        "拉科鲁尼亚": "A Coruna", "拉科": "A Coruna",
        "毕尔巴鄂": "Bilbao",
        "阿拉维斯": "Vitoria",
        "奥萨苏纳": "Pamplona",
        "巴列卡诺": "Madrid",
        "埃尔切": "Elche",
        "莱万特": "Valencia",
        "巴伦西亚": "Valencia", "瓦伦西亚": "Valencia",
        "塞尔塔": "Vigo",
        "格拉纳达": "Granada",
        "马洛卡": "Palma",
        "拉斯帕尔马斯": "Las Palmas",
        "加的斯": "Cadiz",
        "黄潜": "Villarreal",
    },
    "德甲": {
        "拜仁": "Munich", "拜仁慕尼黑": "Munich",
        "多特蒙德": "Dortmund", "多特": "Dortmund",
        "勒沃库森": "Leverkusen",
        "莱红牛": "Leipzig", "RB莱比锡": "Leipzig",
        "斯图加特": "Stuttgart",
        "法兰克福": "Frankfurt",
        "门兴": "Monchengladbach",
        "霍芬海姆": "Sinsheim",
        "不来梅": "Bremen",
        "沙尔克04": "Gelsenkirchen",
        "奥格斯堡": "Augsburg",
        "弗赖堡": "Freiburg",
        "柏林联合": "Berlin",
        "科隆": "Cologne",
        "汉堡": "Hamburg",
        "汉诺威": "Hanover",
        "帕德博恩": "Paderborn",
        "基尔": "Kiel",
    },
    "意甲": {
        "国米": "Milan", "国际米兰": "Milan",
        "AC米兰": "Milan", "米兰": "Milan",
        "尤文": "Turin", "尤文图斯": "Turin", "都灵": "Turin",
        "那不勒斯": "Naples",
        "罗马": "Rome", "拉齐奥": "Rome",
        "亚特兰大": "Bergamo",
        "萨索洛": "Sassuolo",
        "佛罗伦萨": "Florence",
        "博洛尼亚": "Bologna",
        "乌迪内斯": "Udine",
        "热那亚": "Genoa",
        "威尼斯": "Venice",
        "卡利亚里": "Cagliari",
        "莱切": "Lecce",
        "弗洛西诺": "Frosinone",
        "蒙扎": "Monza",
        "帕尔马": "Parma",
        "恩波利": "Empoli",
        "科莫": "Como",
    },
    "法甲": {
        "巴黎圣曼": "Paris", "巴黎圣日耳曼": "Paris",
        "马赛": "Marseille",
        "摩纳哥": "Monaco",
        "里昂": "Lyon",
        "里尔": "Lille",
        "尼斯": "Nice",
        "雷恩": "Rennes",
        "斯特拉斯堡": "Strasbourg",
        "朗斯": "Lens",
        "南特": "Nantes",
        "兰斯": "Reims",
        "图卢兹": "Toulouse",
        "圣埃蒂安": "Saint-Etienne",
        "克莱蒙": "Clermont",
        "勒阿弗尔": "Le Havre",
        "圣旺红星": "Saint-Ouen",
        "南锡": "Nancy",
    },
}

# 联赛稳定性系数 (0-1, 越高越稳定可预测)
# 基于各联赛历史爆冷率、球队实力差距、主场优势等因素
LEAGUE_STABILITY = {
    "世界杯": 0.85,  # 大赛强队发挥稳定，但淘汰赛有不确定性
    "欧冠": 0.82,
    "欧联": 0.75,
    "英超": 0.78,
    "德甲": 0.80,
    "西甲": 0.80,
    "意甲": 0.78,
    "法甲": 0.76,
    "挪超": 0.72,  # 主场优势明显，强弱较分明
    "芬超": 0.78,  # 头部球队碾压明显，可预测性高
    "瑞超": 0.70,  # 竞争较激烈
    "韩职": 0.55,  # 实力差距小，容易爆冷
    "日职": 0.58,  # 类似韩职，爆冷率偏高
    "澳超": 0.52,  # 非常不稳定
    "美职": 0.50,  # 非常不稳定
    "中超": 0.55,
    "世预赛": 0.72,
}
# 未列入的联赛默认值
DEFAULT_LEAGUE_STABILITY = 0.60

import os

# 分析权重配置
#
# 三档 profile（FA_WEIGHT_PROFILE 环境变量切换，默认 converged）：
#   converged — 收敛版：权重集中到覆盖率稳定的核心维度；home_advantage 已用
#               真实主/客场战绩救活；weather 已补五大联赛城市
#   v1        — 调整前等效权重（孤儿维度本来就被跳过，这里按运行时的重归一化结果落表）
#   legacy    — 更早的老版权重（仅赔率/战绩/交锋/主场/排名/天气），供一键回退对比
#
# 三档权重总和均为 1.00。缺失数据的维度自动按可用维度重新归一化，
# 不用 0.5 / 随机 / 赔率反推兜底。

ANALYSIS_WEIGHTS_LEGACY = {
    # 旧版运行时的等效权重：旧表里的孤儿维度（赛程疲劳/比赛动机）本来就被跳过，
    # 这里直接按“跳过 + 重归一化”后的结果落表，权重总和仍为 1.00。
    "odds_probability": 0.29,
    "team_form": 0.24,
    "h2h_record": 0.18,
    "home_advantage": 0.12,
    "rank_strength": 0.12,
    "weather_impact": 0.05,
}

# v1：调整前等效权重（含三个市场维度；孤儿权重的 14% 按运行时“跳过 + 重归一化”
#     后的比例落到其余维度），用于和 converged 做同口径对比；权重总和 100%
ANALYSIS_WEIGHTS_V1 = {
    "odds_probability": 0.26,
    "team_form": 0.19,
    "h2h_record": 0.14,
    "home_advantage": 0.09,
    "rank_strength": 0.12,
    "weather_impact": 0.05,
    "market_lean": 0.08,
    "market_efficiency": 0.03,
    "market_drift": 0.04,
}

# converged（默认）：集中到覆盖率稳定的核心维度；
#   home_advantage 用真实主/客场战绩（与 team_form 同一次请求，零额外 API），
#   保留 8% 但略低于 team_form，避免与近期战绩重复计权；
#   market_lean 与 odds_probability 共同锚定方向，合计 35%；
#   team_form + h2h 合计 32%，无真实数据时自动重归一化到剩余维度；
#   weather 已补五大联赛城市，但按当前赛程覆盖率仍偏低（约一半场次无主队城市），
#   权重降到 2%，仍只影响综合置信度排序、不判方向。
ANALYSIS_WEIGHTS_CONVERGED = {
    "odds_probability": 0.27,
    "rank_strength": 0.12,
    "market_lean": 0.09,
    "market_efficiency": 0.05,
    "market_drift": 0.05,
    "team_form": 0.18,
    "h2h_record": 0.14,
    "home_advantage": 0.08,
    "weather_impact": 0.02,
}

ANALYSIS_WEIGHTS_PROFILE = os.environ.get("FA_WEIGHT_PROFILE", "converged").strip().lower()
_PROFILE_MAP = {
    "legacy": ANALYSIS_WEIGHTS_LEGACY,
    "v1": ANALYSIS_WEIGHTS_V1,
    "converged": ANALYSIS_WEIGHTS_CONVERGED,
}
ANALYSIS_WEIGHT_PROFILES = tuple(_PROFILE_MAP)
# 实际生效档位：环境变量非法值时明确回落到 converged，快照记录以该值为准
ACTIVE_WEIGHT_PROFILE = (
    ANALYSIS_WEIGHTS_PROFILE
    if ANALYSIS_WEIGHTS_PROFILE in _PROFILE_MAP
    else "converged"
)
ANALYSIS_WEIGHTS = _PROFILE_MAP[ACTIVE_WEIGHT_PROFILE]

# 投注策略配置（strategy.py 直接读取）：三注正选（2/3/4串1，60%/30%/10%）
# + 一注参考 5串1（不分配资金）。任一票可用场次不足其腿数时不下注、不降级；
# 有可下注正选票时，权重在正选票之间重新归一化，实际投入合计等于总预算（按元取整）
BETTING_CONFIG = {
    "total_budget": 100.0,
    "tickets": [
        {"legs": 2, "weight": 0.60, "name": "稳健2串1", "risk_level": "低风险"},
        {"legs": 3, "weight": 0.30, "name": "平衡3串1", "risk_level": "中风险"},
        {"legs": 4, "weight": 0.10, "name": "激进4串1", "risk_level": "高风险"},
    ],
    "reference_legs": 5,
}
BETTING_ALLOCATION_TEXT = " / ".join(
    f"{ticket['weight']:.0%}" for ticket in BETTING_CONFIG["tickets"]
)

# 比分参考板块（独立于四注票：不占资金、不参与串关）
# 从强分歧过滤后的有效场次里按综合置信度取前 N 场；每场给出去水概率最高的
# M 个比分选项。概率只来自竞彩比分玩法（crs）真实赔率去水归一化。
SCORE_PICK_MATCHES = 2      # 最多推荐场次
SCORE_PICK_TOP_N = 3        # 每场首选 + 备选选项数（Top1–Top3）
SCORE_PICK_EXPECTED_OPTIONS = 31  # 竞彩比分玩法标准选项数（接口不全时按实际返回）

# 混合过关参考组合（独立展示：投入 0 元、不占资金、不参与三注）
# 规则：同一场比赛只能选 1 个玩法；横跨不同比赛；含比分玩法时官方最高 4 关
MIXED_PARLAY_MIN_LEGS = 3          # 建议最少腿数；实际不足时降级并说明
MIXED_PARLAY_MAX_LEGS = 4          # 含比分玩法时的官方关数上限
MIXED_PARLAY_LEG_ODDS_MIN = 1.50   # 单腿赔率下限，避免组合过低
MIXED_PARLAY_LEG_ODDS_MAX = 9.00   # 单腿赔率上限，避免单腿爆炸
MIXED_PARLAY_TOTAL_ODDS_MIN = 8.00   # 组合赔率下限
MIXED_PARLAY_TOTAL_ODDS_MAX = 60.00  # 组合赔率上限

# 请求配置
REQUEST_TIMEOUT = 15
REQUEST_RETRIES = 3          # 单次请求最大尝试次数（含首次）
REQUEST_RETRY_BACKOFF = 1.0  # 重试退避基数（秒），第 n 次重试等待 n * 该值

# 第二路欧赔交叉校验（中国足彩网公开平均欧赔，无需密钥）
EURO_ODDS_BASE_URL = "https://live.zgzcw.com/"
EURO_ODDS_SOURCE_NAME = "中国足彩网·平均欧赔"
EURO_ODDS_MAX_DATES = 5          # 最多抓取的比赛日期数，控制访问频率
EURO_ODDS_PAGE_DELAY = 0.4       # 日期页之间的间隔（秒）
EURO_ODDS_DIVERGENCE_NOTICE = 0.03   # 概率分歧达到该值标注“数据分歧”
EURO_ODDS_DIVERGENCE_STRONG = 0.05   # 强分歧阈值（同时用于“数据分歧(强)”标记与回避过滤）
EURO_ODDS_PENALTY_FACTOR = 3.0       # 综合置信度惩罚系数: 1 - 分歧*系数
EURO_ODDS_PENALTY_FLOOR = 0.70       # 综合置信度最大折扣下限

# 强分歧回避：开启后，达到 EURO_ODDS_DIVERGENCE_STRONG 的比赛不进入三注
# 阈值沿用欧赔交叉校验的强分歧阈值，不另设标准
STRONG_DIVERGENCE_AVOID = True

# 结构化快照落盘：每轮分析后按比赛日追加写入 JSONL，写失败不影响主流程
SNAPSHOT_ENABLED = True
SNAPSHOT_DIR = "snapshots"   # 相对项目根目录；也可写绝对路径
SNAPSHOT_SCHEMA_VERSION = 1  # 记录格式版本；旧记录缺字段时读取端按“未知”容忍
SNAPSHOT_LOCK_FILE = ".snapshot.lock"
SNAPSHOT_LOCK_TIMEOUT = 60.0       # 等锁上限（秒）
SNAPSHOT_LOCK_STALE_SECONDS = 600  # 锁文件超过该时长视为异常残留，可回收
SNAPSHOT_LOCK_POLL = 0.05          # 轮询间隔（秒）

# HTML 报告输出目录（相对项目根目录；历史报告保留在同一目录）
REPORT_DIR = "reports"

# 真实球队数据（近期战绩 / 历史交锋）
# 无 Key 时两路能力整体关闭：不请求、不伪造、不参与权重
FOOTBALL_DATA_BASE = "https://api.football-data.org/v4"
FOOTBALL_DATA_TOKEN_ENV = "FOOTBALL_DATA_TOKEN"   # 环境变量名，禁止写死密钥
API_FOOTBALL_BASE = "https://v3.football.api-sports.io"
API_FOOTBALL_KEY_ENV = "API_FOOTBALL_KEY"
REAL_STATS_ENABLED = True
REAL_STATS_CACHE_DIR = "cache/real_stats"          # 相对项目根目录
REAL_STATS_CACHE_TTL = 86400                       # 缓存有效期（秒）
REAL_STATS_TIMEOUT = 15
REAL_STATS_RETRIES = 3
REAL_STATS_RATE_LIMIT_PER_MIN = 10                 # 免费额度实测 10 次/分钟，不得调高
API_FOOTBALL_DAILY_CAP = 100                       # API-Football 免费套餐约 100 次/天（单独记账）
API_FOOTBALL_SPLIT_SEASON_LEAGUES = {39, 40, 140, 78, 79, 135, 136, 61, 62,
                                    88, 94, 2, 3, 17, 119, 188}
API_FOOTBALL_SPLIT_SEASON_START_MONTH = 7          # 跨年联赛默认 7 月开启新赛季，赛季字段取起始年
REAL_STATS_FORM_MATCHES = 5                        # 近期战绩取近 5 场
REAL_STATS_H2H_MATCHES = 5                         # 历史交锋取近 5 次
REAL_STATS_MAX_MATCHES_PER_RUN = 24                # 单轮最多「网络新抓」场次（缓存直出不占预算）
REAL_STATS_MAX_CALLS_PER_RUN = 120                 # 单轮最多 API 调用次数（约 12 分钟，仍受 10 次/分钟节流）
REAL_STATS_DAILY_CALL_CAP = 400                    # 日累计调用上限（本地记账，超限本轮只读缓存）
REAL_STATS_DEGRADE_CALLS_LEFT = 12                 # 单轮剩余额度低于该值时降级：只抓战绩，跳过交锋
REAL_STATS_LEDGER_FILE = "cache/real_stats/_daily_ledger.json"  # 仅记录日期与调用计数，不含密钥
REAL_STATS_TEAM_ALIAS_FILE = "data/team_aliases.json"
REAL_STATS_LEARNED_ALIAS_FILE = "data/team_aliases_learned.json"  # 自动学习别名（仅落已验证映射）
REAL_STATS_UNAVAILABLE_FILE = "data/unavailable_sources.json"  # 已知缺口清单，到期自动复查

# 赛果回填（只读取公开免费赛果源；取不到就留空并记录原因，绝不编造/推断比分）
# 源站实测：竞彩官方开奖接口不可用（403 / E0001），改用 football-data.org。
RESULTS_SOURCE_NAME = "football-data.org"
RESULTS_TOKEN_ENV = FOOTBALL_DATA_TOKEN_ENV   # 复用同一个环境变量，禁止写死密钥
RESULTS_CACHE_DIR = "cache/results"            # 相对项目根目录
RESULTS_CACHE_TTL = 43200                      # 历史比赛日缓存 12 小时
RESULTS_TODAY_CACHE_TTL = 3600                 # 当天赛果可能尚未结束，1 小时后重查
RESULTS_TIMEOUT = 20
RESULTS_RETRIES = 3
RESULTS_RATE_LIMIT_PER_MIN = 10                # 与免费额度一致，不得调高
RESULTS_COMPETITIONS = "PL,ELC,PD,BL1,SA,FL1,DED,PPL,BSA,CL"
RESULTS_MAX_DATES_PER_RUN = 12                 # 单次回填最多查询的比赛日数
RESULTS_MAX_RANGE_DAYS = 7                     # 单次请求覆盖的最大日期跨度

REQUEST_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
}
