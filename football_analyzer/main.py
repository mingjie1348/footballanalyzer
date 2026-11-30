"""
竞彩足球分析系统 - 主程序
"""
import argparse
import math
import os
import sys
from datetime import datetime
from pathlib import Path

from .models import AnalysisReport
from .config import (
    EURO_ODDS_SOURCE_NAME, SNAPSHOT_ENABLED, ACTIVE_WEIGHT_PROFILE, REPORT_DIR,
    BETTING_ALLOCATION_TEXT,
)
from .data_fetchers.sporttery import SportteryFetcher
from .data_fetchers.euro_odds import EuroOddsFetcher
from .analyzers.match_analyzer import MatchAnalyzer
from .analyzers.strategy import StrategyGenerator
from .generators.html_report import HTMLReportGenerator
from .snapshots import save_round, baseline_records_by_match

# 修复Windows控制台编码问题
if sys.platform == "win32":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


PROJECT_ROOT = Path(__file__).resolve().parents[1]

# 退出码：0 成功；1 未预期异常；2 无比赛数据/参数错误；3 报告写入失败
EXIT_OK = 0
EXIT_FATAL = 1
EXIT_NO_DATA = 2
EXIT_REPORT_FAILED = 3


def log(msg):
    """带flush的打印，确保实时输出"""
    print(msg, flush=True)


def parse_args(argv=None):
    """解析命令行参数；不传参时行为与旧版交互式运行保持一致"""
    parser = argparse.ArgumentParser(description="竞彩足球智能分析系统")
    parser.add_argument("--budget", type=float,
                        help="本轮投资金额（元）；不传则交互输入，直接回车默认 100")
    parser.add_argument("--no-open", action="store_true",
                        help="生成报告后不自动打开")
    parser.add_argument("--output-dir",
                        help=f"报告输出目录，默认项目根目录下的 {REPORT_DIR}/")
    parser.add_argument("--fixture-dir",
                        help="离线 fixture 目录（含 round.json）；启用后不联网、不读 Key")
    parser.add_argument("--snapshot-dir",
                        help="快照输出目录；fixture 模式默认写到输出目录下的 _fixture_snapshots/")
    return parser.parse_args(argv)


def get_budget_input():
    """获取用户输入的投资金额"""
    log("[输入] 请输入今日投资金额（元），直接回车默认100:")
    while True:
        try:
            budget_str = input("金额: ").strip()
            if not budget_str:
                budget_str = "100"
            budget = float(budget_str)
            if not math.isfinite(budget) or budget < 1:
                log("[错误] 金额必须为有效数字且至少为 1 元，请重新输入")
                continue
            if budget > 10000:
                log("[警告] 金额较大，确认继续吗？(y/n)")
                confirm = input().strip().lower()
                if confirm != 'y':
                    continue
            return budget
        except ValueError:
            log("[错误] 请输入有效的数字")
        except EOFError:
            log("\n[WARN] 未检测到输入，使用默认金额 100 元")
            return 100.0
        except KeyboardInterrupt:
            log("\n[退出] 用户取消")
            raise


def _resolve_output_dir(raw: str) -> Path:
    target = Path(raw) if raw else PROJECT_ROOT / REPORT_DIR
    return target if target.is_absolute() else PROJECT_ROOT / target


def main(argv=None) -> int:
    """主入口；返回退出码，供命令行/批处理判断成功与否"""
    args = parse_args(argv)

    log("=" * 60)
    log("  竞彩足球智能分析系统")
    log("=" * 60)
    log("")

    report_date = datetime.now().strftime("%Y-%m-%d")
    log(f"[INFO] 分析日期: {report_date}")
    log("")

    # 获取投资金额：--budget 优先，否则交互输入
    budget = args.budget
    if budget is not None:
        if not math.isfinite(budget) or budget < 1:
            log(f"[ERROR] --budget 必须为有效数字且至少为 1 元，当前为 {budget}")
            return EXIT_NO_DATA
        log(f"[INFO] 投资金额: {budget:.0f}元（命令行指定）")
    else:
        budget = get_budget_input()
        log(f"[INFO] 投资金额: {budget:.0f}元")
    log("")

    # 1. 抓取竞彩数据；fixture 模式下直接读取离线固定输入
    fixture_mode = bool(args.fixture_dir)
    fixture_origins = {}
    if fixture_mode:
        log(f"[1/4] 离线 fixture 模式，读取固定轮次数据: {args.fixture_dir}")
        from .fixture_mode import load_round_fixture
        matches, fixture_origins = load_round_fixture(args.fixture_dir)
        purchasable = matches
        log(f"[OK] fixture 载入 {len(purchasable)} 场（{', '.join(sorted(set(fixture_origins.values())))}）")
    else:
        log("[1/4] 抓取竞彩赔率数据...")
        sporttery = SportteryFetcher()
        matches = sporttery.fetch_matches()

        if not matches:
            log("[ERROR] 未获取到任何比赛数据，程序退出")
            return EXIT_NO_DATA

        # 过滤可购买的比赛
        purchasable = sporttery.filter_purchasable_matches(matches)
        if not purchasable:
            log("[WARN] 当前没有可购买的比赛，仍将生成空报告")

    log("")

    # 1.5 第二路欧赔（独立源，失败自动降级为仅用竞彩赔率）；fixture 已内置真实欧赔
    if fixture_mode:
        matched_with_euro = sum(1 for match in purchasable if match.external_odds)
        log(f"[1.5/4] 使用 fixture 内置欧赔 {matched_with_euro}/{len(purchasable)} 场（不联网）")
    else:
        log("[1.5/4] 抓取第二路欧赔用于交叉校验...")
        external_matched = 0
        try:
            external_map = EuroOddsFetcher().fetch_for_matches(purchasable)
            for match in purchasable:
                external = external_map.get(match.match_id or match.match_num)
                if external:
                    match.external_odds = external
                    external_matched += 1
            if external_matched:
                log(f"[OK] 欧赔交叉校验已挂载 {external_matched}/{len(purchasable)} 场"
                    f"（{EURO_ODDS_SOURCE_NAME}）")
            else:
                log("[WARN] 第二路欧赔不可用，自动退回仅使用竞彩赔率（主流程继续）")
        except Exception as e:
            # 第二路源任何异常都不影响主流程
            log(f"[WARN] 第二路欧赔加载失败，退回仅使用竞彩赔率: {e}")
    log("")

    # 2. 多维度分析
    log("[2/4] 多维度分析比赛...")
    analyzer = MatchAnalyzer()
    if fixture_mode:
        # 离线模式不读取线上快照历史，保证同一 fixture 每次结果一致且不发起网络请求
        from .fixture_mode import apply_offline_mode
        apply_offline_mode(analyzer)
        prior_map = {}
    else:
        # 盘口漂移基准：同一场比赛最早一条有概率的快照（没有历史则自动跳过该维度）
        try:
            prior_map = baseline_records_by_match()
        except Exception as e:
            prior_map = {}
            log(f"[WARN] 读取快照基准失败，盘口漂移维度跳过: {e}")
    analyzed_matches = analyzer.analyze_all_matches(purchasable, prior_map=prior_map)
    real_summary = []
    try:
        real_summary = analyzer.team_fetcher.summary_lines()
        for line in real_summary:
            log(f"[INFO] {line}")
    except Exception as e:
        log(f"[WARN] 真实数据统计汇总失败: {e}")
    log("")

    # 3. 生成策略
    log("[3/4] 生成投注策略...")
    strategy_gen = StrategyGenerator(total_budget=budget)
    strategy = strategy_gen.generate_strategy(analyzed_matches)
    log("")

    # 4. 生成报告
    log("[4/4] 生成HTML报告...")
    report = AnalysisReport(
        report_date=report_date,
        matches=analyzed_matches,
        strategy=strategy,
        notes=[
            "<strong>竞彩停售时间 23:00</strong> — 所有投注必须在23:00前完成购买",
            "部分比赛可能已开赛，请确认是否仍可购买滚球",
            "串关规则: 同一场比赛在同一张票中只能选择一个选项",
            "<strong>比分参考（独立板块）</strong>: 从强分歧过滤后的有效场次中按综合置信度取前 "
            "2 场，每场给出比分玩法去水概率最高的 Top1–Top3；"
            "<strong>不计入资金、不参与串关、仅作参考</strong>。比分概率只来自竞彩比分玩法"
            "真实赔率去水归一化，不用胜平负概率拆分；无比分赔率或选项不足时不生成推荐"
            "并标注原因。结算按常规时间（90 分钟含伤停补时）比分，加时/点球不计入；"
            "延期/取消/腰斩/中断的场次不结算，不计入比分板块统计",
            "竞彩为娱乐性质，请理性投注，切勿超出可承受范围",
            "本分析仅供参考，不构成任何投注建议",
            f"<strong>投资策略</strong>: 三注正选 2串1 / 3串1 / 4串1（资金 {BETTING_ALLOCATION_TEXT}）"
            " + 参考 5串1（仅供推荐、不投入资金）；剔除强分歧后按综合置信度排序，"
            "三注正选依次取不重合场次，某注剩余场次不足时不下注、不降级，"
            "并写明“需要 N 场、剩余 M 场”",
            "<strong>口径说明</strong>: 综合置信度 = 方向支持度加权 × 联赛稳定性 × 分歧惩罚，"
            "仅用于排序，不是概率；单腿去水概率 = 所选市场三项赔率归一化后的概率",
            "<strong>胜率口径</strong>: 票面胜率为各腿单腿去水概率连乘的模型估计值，"
            "非历史命中率；快照库已支持赛果回填，未回填场次视为未知、不计入命中率统计。"
            "三注正选场次不重合，结果相互独立；参考 5串1 与正选可能重叠，"
            "仅作观察、不参与联合概率",
            (f"<strong>权重方案</strong>: {ACTIVE_WEIGHT_PROFILE}（converged=收敛版，v1=调整前等效，legacy=老版）；"
             "设置环境变量 <code>FA_WEIGHT_PROFILE</code> 可一键切换"),
            "孤儿维度（赛程疲劳/比赛动机）已从权重表移除；主场优势改用真实主/客场战绩；"
            "天气已补五大联赛主要城市，但覆盖仍不足一半场次，权重已降到 2%，仍只影响综合置信度排序、不判方向",
            "新维度数据依赖: 两路倾向与返还率差需要第二路欧赔，盘口漂移需要快照库同一场比赛的多个时点；"
            "数据缺失时该维度自动跳过，不填充默认值",
            *[f"<strong>真实球队数据</strong>: {line}" for line in real_summary],
        ],
    )

    generator = HTMLReportGenerator()

    # 报告统一输出到 reports/（或 --output-dir 指定目录），历史文件保留不被覆盖
    output_dir = _resolve_output_dir(args.output_dir)
    output_file = str(
        output_dir / f"竞彩策略分析_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.html"
    )

    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        generator.generate_report(report, output_file)
    except Exception as e:
        log(f"[ERROR] 报告生成或写入失败: {e}")
        return EXIT_REPORT_FAILED

    # 4.5 结构化快照落盘：报告已真实生成，再把真实路径写入快照血缘
    if SNAPSHOT_ENABLED:
        snapshot_dir = args.snapshot_dir
        if not snapshot_dir and fixture_mode:
            snapshot_dir = str(output_dir / "_fixture_snapshots")
        if fixture_mode:
            source = "fixture"
            source_detail = ",".join(sorted(set(fixture_origins.values())))
        else:
            source = "live"
            source_detail = "sporttery+zgzcw"
        log("[4.5/4] 写入结构化快照...")
        save_round(
            analyzed_matches, strategy, run_time=datetime.now(),
            match_date_default=report_date, source=source,
            source_detail=source_detail, report_file=output_file,
            snapshot_dir=snapshot_dir,
        )
        log("")

    log("")
    log("=" * 60)
    log("  分析完成！")
    log(f"  报告位置: {output_file}")
    log("=" * 60)
    log("")

    if os.environ.get("FA_ADAPTER_STATS", "").strip() not in ("", "0"):
        from .infra import DEFAULT_STATS
        stats = DEFAULT_STATS.snapshot()
        log("[统计] 适配器请求计数（发起/缓存/负缓存/重试/回放/状态）:")
        for key in sorted(stats):
            row = stats[key]
            log(f"  {key:<28} 发起={row['calls']} 缓存命中={row['cache_hits']} "
                f"负缓存={row['negative_hits']} 重试={row['retries']} "
                f"回放命中={row['replay_hits']} 状态={row['statuses']}")
        log("")

    if args.no_open:
        log(f"[INFO] 已指定 --no-open，请手动打开报告: {output_file}")
        return EXIT_OK

    # 尝试打开报告
    try:
        if sys.platform == "win32":
            os.startfile(output_file)
        else:
            import webbrowser
            webbrowser.open(f"file://{output_file}")
    except Exception:
        log(f"[INFO] 请手动打开报告: {output_file}")
    return EXIT_OK


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log("\n[退出] 用户取消")
        sys.exit(130)
    except Exception as e:
        log(f"[ERROR] 程序异常终止: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(EXIT_FATAL)
