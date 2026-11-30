"""
HTML报告生成器
"""
import html as html_lib
from ..models import AnalysisReport, BettingStrategy
from ..config import BETTING_ALLOCATION_TEXT, BETTING_CONFIG, STRONG_DIVERGENCE_AVOID
from ..simple_list import (
    build_simple_list,
    build_mixed_parlay_text,
    pick_text,
    MIXED_PARLAY_TITLE,
)


def log(msg):
    print(msg, flush=True)


class HTMLReportGenerator:
    @staticmethod
    def _odds(value):
        """赔率展示: 缺失/非法赔率显示为 —，避免误读为 0.00"""
        try:
            value = float(value)
        except (TypeError, ValueError):
            return "—"
        return f"{value:.2f}" if value > 1.0 else "—"

    def generate_report(self, report, output_path):
        html = self._build_html(report)
        with open(output_path, "w", encoding="utf-8") as f:
            f.write(html)
        log(f"[OK] 报告已生成: {output_path}")

    def _build_html(self, r):
        matches_html = self._matches(r.matches)
        tickets_html = self._tickets(r.strategy)
        scenarios_html = self._scenarios(r.strategy)
        summary_html = self._summary(r)
        fund_html = self._fund(r.strategy)
        notices_html = self._notices(r.strategy)
        simple_html = self._simple_list(r.strategy)
        mixed_html = self._mixed_parlay(r.strategy)
        mixed_section = (
            f'<div class="section-title">{MIXED_PARLAY_TITLE}</div>{mixed_html}'
            if mixed_html else ""
        )
        overlap_html = self._overlap(r.strategy)
        score_html = self._score_picks(r.strategy)

        return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>竞彩足球策略分析 - {r.report_date}</title>
<style>{self._css()}</style></head>
<body><div class="container">
<h1>⚽ 竞彩足球策略分析</h1>
<p class="subtitle">{r.report_date} | 总资金: {r.strategy.total_budget:.0f}元 | 三注正选 + 参考 {BETTING_CONFIG['reference_legs']}串1（不投入）</p>
<div class="strategy-desc"><strong>投资策略:</strong> 剔除强分歧后按综合置信度排序，三注正选依次取不重合场次，资金按 {BETTING_ALLOCATION_TEXT} 拆分：稳健 2串1（前 2 场）、平衡 3串1（接下来 3 场）、激进 4串1（再接下来 4 场）；另出一注参考 {BETTING_CONFIG['reference_legs']}串1（取前 {BETTING_CONFIG['reference_legs']} 场，<strong>仅供推荐、不投入资金</strong>）。任一注剩余场次不足其腿数时不下注、不降级，并写明“需要 N 场、剩余 M 场”。<br>
<strong>口径说明:</strong> <strong>综合置信度</strong> = 方向支持度加权 × 联赛稳定性 × 分歧惩罚，仅用于排序，不是概率；<strong>单腿去水概率</strong> = 所选市场三项赔率归一化后的概率。<br>
<strong>胜率口径:</strong> 票面胜率为<strong>模型估计值</strong>（各腿单腿去水概率连乘），<strong>非历史命中率</strong>；快照库已支持赛果回填，未回填场次视为未知、不计入命中率统计。三注正选场次不重合，结果相互独立；参考 5串1 与正选可能重叠，仅作观察，不参与联合概率。</div>
{notices_html}
{summary_html}
<div class="section-title">📝 投注简单列表</div>{simple_html}
{mixed_section}
<div class="section-title">📋 可投注赛事与分析</div>{matches_html}
<div class="section-title">💰 资金分配</div>{fund_html}
<div class="section-title">🎫 投注方案</div>{tickets_html}
<div class="section-title">⚽ 比分参考（独立板块）</div>{score_html}
<div class="section-title">🔗 三注正选场次重叠核对</div>{overlap_html}
<div class="section-title">📊 预期结果 (情景分析)</div>{scenarios_html}
<div class="notes"><h4>⚠️ 重要提示</h4><ul>{"".join(f'<li>{n}</li>' for n in r.notes)}</ul></div>
</div></body></html>"""

    def _summary(self, r):
        s = r.strategy
        tickets = s.tickets or []
        positives = [t for t in tickets if not t.reference and t.legs]
        investment = sum(t.investment for t in positives)
        returns = sum(t.expected_return for t in positives)
        profit = returns - investment
        profit_text = f"{profit:+.0f}" if investment else "—"
        profit_cls = "green" if profit > 0 else "yellow"
        conditions = " / ".join(t.name for t in positives) or "未生成投注"
        return f"""<div class="summary-row">
<div class="summary-card green"><div class="label">总投入（正选）</div><div class="value">¥{investment:.0f}</div></div>
<div class="summary-card blue"><div class="label">预计回报（正选各注全中）</div><div class="value">¥{returns:.0f}</div></div>
<div class="summary-card {profit_cls}"><div class="label">净收益</div><div class="value">¥{profit_text}</div></div>
<div class="summary-card yellow"><div class="label">中奖条件</div><div class="value">{html_lib.escape(conditions)}<small style="font-size:12px"> 各注对应场次全中</small></div></div>
</div>"""

    def _fund(self, s):
        if not s.tickets:
            return (f'<p style="color:var(--text-dim)">未生成投注方案；实际投入合计 ¥0；'
                    f'总预算 ¥{s.total_budget:.0f} 未分配。</p>')
        rows = []
        icons = ["🟢", "🟡", "🔴", "⚪"]
        base = s.total_budget or sum(t.investment for t in s.tickets) or 1
        for index, t in enumerate(s.tickets):
            icon = icons[index] if index < len(icons) else "⚪"
            if not t.legs:
                status = '<span style="color:var(--text-dim)">— 未生成（腿数不足）</span>'
                pct_text = "0%"
                return_text = "—"
            elif t.reference:
                status = '<span style="color:var(--text-dim)">仅供推荐 · 不投入资金</span>'
                pct_text = "0%"
                return_text = f"¥{t.expected_return:.0f}（名义）"
            else:
                profit = t.expected_return - t.investment
                status = (f'<span class="profit-pos">✓ 中奖净赚 {profit:+.0f} 元</span>'
                          if profit > 0 else '<span class="profit-neg">✗ 无盈利</span>')
                pct_text = f"{t.investment / base * 100:.0f}%"
                return_text = f"¥{t.expected_return:.0f}"
            odds_text = f"{t.total_odds:.2f}x" if t.legs else "—"
            win_text = f"{t.win_probability:.1%}" if t.legs else "—"
            rows.append(f"""<tr><td data-label="票次">{icon} {html_lib.escape(t.name)}</td>
<td data-label="风险">{html_lib.escape(t.risk_level)}</td><td data-label="串法">{len(t.legs)}串1</td><td class="odds-cell" data-label="投入">¥{t.investment:.0f}</td>
<td data-label="占比">{pct_text}</td><td class="odds-cell" data-label="赔率">{odds_text}</td>
<td class="odds-cell" data-label="单腿概率连乘（模型估计）">{win_text}</td>
<td class="odds-cell" data-label="回报" style="color:var(--accent-green)">{return_text}</td>
<td data-label="结果">{status}</td></tr>""")
        investment = sum(t.investment for t in s.tickets if not t.reference)
        allocation_note = (
            f'资金按 {BETTING_ALLOCATION_TEXT} 拆分到正选票；若某票腿数不足则不下注，'
            f'其权重在可下注票间重新归一化，实际投入合计 = 总预算 ¥{s.total_budget:.0f}。'
            if investment else
            f'本轮没有可下注的正选票，实际投入合计 ¥0；总预算 ¥{s.total_budget:.0f} 未分配。'
        )
        note = ('<p style="color:var(--text-dim);margin-top:8px">'
                + allocation_note
                + '金额按元四舍五入取整，尾差计入金额最大的一注。'
                '参考 5串1 不分配资金，其“回报”为按总预算测算的名义值。</p>')
        return f"""<div class="table-wrap"><table class="fund-table"><thead><tr>
<th>票次</th><th>风险</th><th>串法</th><th>投入</th><th>占比</th><th>赔率</th><th>单腿概率连乘（模型估计）</th><th>回报</th><th>结果</th>
</tr></thead><tbody>{"".join(rows)}</tbody></table></div>{note}"""

    @staticmethod
    def _euro_odds(external):
        """第二路欧赔展示: 无数据时显示 —"""
        if not external:
            return "—"
        try:
            return (f"{float(external.home):.2f}/{float(external.draw):.2f}/"
                    f"{float(external.away):.2f}")
        except (TypeError, ValueError, AttributeError):
            return "—"

    @staticmethod
    def _cross_check(market_divergence):
        """交叉校验列: 分歧度、两路返还率、分歧标记"""
        if not market_divergence:
            return '<span style="color:var(--text-dim)">—</span>'
        try:
            divergence = float(market_divergence.get("divergence", 0.0)) * 100
        except (TypeError, ValueError):
            divergence = 0.0
        try:
            jc_rate = float(market_divergence.get("jc_return_rate", 0.0)) * 100
            ext_rate = float(market_divergence.get("external_return_rate", 0.0)) * 100
        except (TypeError, ValueError):
            jc_rate = ext_rate = 0.0
        parts = [f'<div class="divergence">分歧 {divergence:.1f}%</div>',
                 f'<small style="color:var(--text-dim)">返还 {jc_rate:.1f}% / {ext_rate:.1f}%</small>']
        flag = market_divergence.get("flag") or ""
        if flag == "数据分歧(强)" and STRONG_DIVERGENCE_AVOID:
            flag = "强分歧·已回避"
        if flag:
            cls = "flag-strong" if ("强" in flag or "回避" in flag) else "flag-notice"
            parts.append(f'<span class="{cls}">{flag}</span>')
        return "<br>".join(parts)

    @staticmethod
    def _notices(strategy):
        """强分歧回避与串关降级提示"""
        items = []
        excluded = getattr(strategy, "excluded_matches", None) or []
        if excluded:
            names = "、".join(
                f"{html_lib.escape(str(e.get('match_num', '')))} "
                f"{html_lib.escape(str(e.get('home_team', '')))}vs"
                f"{html_lib.escape(str(e.get('away_team', '')))}"
                f"({float(e.get('divergence', 0)) * 100:.1f}%)"
                for e in excluded
            )
            items.append(f"<strong>强分歧·已回避 {len(excluded)} 场：</strong>{names}"
                         f"（仍保留在下方比赛列表，不进入投注推荐）")
        for note in getattr(strategy, "notes", None) or []:
            items.append(html_lib.escape(str(note)))
        if not items:
            return ""
        body = "".join(f"<div>{item}</div>" for item in items)
        return f'<div class="avoid-notice">{body}</div>'

    def _simple_list(self, strategy):
        """纯文本投注清单：与终端输出同一份文本，便于整段复制"""
        text = "\n".join(build_simple_list(strategy))
        return f'<pre class="simple-list">{html_lib.escape(text)}</pre>'

    def _mixed_parlay(self, strategy):
        """混合过关参考组合：与终端输出同一份文本，投入 0 元"""
        text = "\n".join(build_mixed_parlay_text(strategy))
        if not text:
            return ""
        return f'<pre class="simple-list">{html_lib.escape(text)}</pre>'

    @staticmethod
    def _hhad_cell(match):
        """让球胜平负赔率列: 让球数 + 主/平/客赔率，缺失显示 —"""
        odds = getattr(match, "hhad_odds", None) or {}
        try:
            h = float(odds["h"])
            d = float(odds["d"])
            a = float(odds["a"])
        except (KeyError, TypeError, ValueError):
            return '<td class="hhad-cell" data-label="让球">—</td>'
        if any(value <= 1.0 for value in (h, d, a)):
            return '<td class="hhad-cell" data-label="让球">—</td>'
        line = odds.get("line")
        prefix = f"{html_lib.escape(str(line))} " if line not in (None, "") else ""
        return (f'<td class="hhad-cell" data-label="让球">{prefix}'
                f"{h:.2f}/{d:.2f}/{a:.2f}</td>")

    def _matches(self, matches):
        e = html_lib.escape
        rows = []
        for m in matches:
            h = m.had_odds
            d = m.analysis_details or {}
            hs, aws = d.get("home_stats"), d.get("away_stats")
            w = d.get("weather")
            parts = []
            if hs and getattr(hs, "recent_form", None): parts.append(f"主队近况: {' '.join(hs.recent_form[:3])}")
            if aws and getattr(aws, "recent_form", None): parts.append(f"客队近况: {' '.join(aws.recent_form[:3])}")
            if w: parts.append(f"天气: {w.condition}")
            feat = d.get("market_features") or {}
            if feat.get("lean"):
                favors = feat.get("lean_favors") or ""
                side = {"h": "主胜", "d": "平局", "a": "客胜"}.get(favors, "")
                value = feat["lean"].get(favors, 0)
                if side:
                    parts.append(f"两路倾向: {side}{value * 100:+.1f}pp")
            if feat.get("return_gap") is not None:
                parts.append(f"返还: {feat.get('jc_return', 0) * 100:.1f}%/"
                             f"{feat.get('euro_return', 0) * 100:.1f}%"
                             f" 差{feat['return_gap'] * 100:.1f}%")
            if feat.get("drift_total") is not None:
                parts.append(f"盘口漂移: {feat['drift_total'] * 100:.1f}%")
            sources = d.get("sources") or {}
            if sources.get("team_form"):
                parts.append("战绩✓")
            if sources.get("h2h"):
                parts.append("交锋✓")
            if sources.get("no_source"):
                parts.append(f"无数据源({sources['no_source']})")
            analysis = " | ".join(parts) if parts else "赔率与排名分析"
            if m.recommendation and m.recommendation != "无推荐":
                rec_text = m.recommendation
                if "让球" in rec_text:
                    # 让球推荐显式带上盘口线；缺线时只显示推荐，不补默认盘口
                    line = str(getattr(m, "hhad_line", "") or
                               (getattr(m, "hhad_odds", None) or {}).get("line") or "").strip()
                    if line:
                        rec_text = f"{rec_text} {line}"
                rec = (f'<span class="pick">{e(rec_text)}</span>'
                       f'<br><small style="color:var(--text-dim)">综合置信度（排序分，非胜率） {m.confidence * 100:.1f}%</small>')
            else:
                rec = '<span style="color:var(--text-dim)">—</span>'
            euro = self._euro_odds(getattr(m, "external_odds", None))
            cross = self._cross_check(d.get("market_divergence"))
            rows.append(f"""<tr><td data-label="场次">{e(str(m.match_num))}</td><td data-label="联赛"><span class="league-tag">{e(m.league)}</span></td>
<td data-label="日期">{e(m.match_date or '日期未知')}<br><small style="color:var(--text-dim)">{e(m.match_time[:5])}</small></td>
<td data-label="对阵"><div class="team-cell"><div>{e(m.home_team)}<small style="color:var(--text-dim)">{e(m.home_rank)}</small></div><div>vs {e(m.away_team)}<small style="color:var(--text-dim)">{e(m.away_rank)}</small></div></div></td>
<td class="odds-cell" data-label="主胜">{self._odds(h.get('h'))}</td><td class="odds-cell" data-label="平局">{self._odds(h.get('d'))}</td><td class="odds-cell" data-label="客胜">{self._odds(h.get('a'))}</td>
{self._hhad_cell(m)}<td class="odds-cell" data-label="欧赔">{euro}</td>
<td data-label="推荐">{rec}</td><td data-label="交叉校验">{cross}</td><td data-label="分析"><small>{e(analysis)}</small></td></tr>""")
        return f"""<div class="table-wrap"><table class="match-table"><thead><tr>
<th>场次</th><th>联赛</th><th>日期</th><th>对阵</th><th>主胜</th><th>平局</th><th>客胜</th><th>让球(主/平/客)</th><th>欧赔(主/平/客)</th><th>推荐</th><th>交叉校验</th><th>分析</th>
</tr></thead><tbody>{"".join(rows)}</tbody></table></div>"""

    def _tickets(self, s):
        e = html_lib.escape
        cards = []
        badges = ["badge-safe", "badge-mid", "badge-high", "badge-ref"]
        emojis = ["🟢", "🟡", "🔴", "⚪"]
        for i, t in enumerate(s.tickets):
            badge = badges[i] if i < len(badges) else "badge-ref"
            icon = emojis[i] if i < len(emojis) else "⚪"
            if not t.legs:
                cards.append(f"""<div class="ticket"><div class="ticket-header">
<span class="ticket-name">{icon} {e(t.name)}</span>
<span class="ticket-badge {badge}">未生成</span></div>
<div class="ticket-body"><p style="color:var(--text-dim)">{e(t.strategy_desc)}</p></div></div>""")
                continue
            legs = "".join(f"""<div class="leg"><div class="leg-match">
<small class="leg-date">{e(l.match.match_date or '日期未知')} {e(str(l.match.match_num))}</small>
<span class="leg-league">{e(l.match.league)}</span><br>
{e(l.match.home_team)} vs {e(l.match.away_team)}</div>
<div class="leg-pick">{e(pick_text(l))}</div>
<div class="leg-odds">@ {l.odds:.2f} · 单腿去水概率 {l.probability:.2%}</div></div>""" for l in t.legs)
            if t.reference:
                footer = f"""<div class="invest">投入: <span>¥0（仅供推荐、不投入资金）</span> | 赔率: <span style="color:var(--accent-blue)">{t.total_odds:.2f}x</span> | 单腿概率连乘（模型估计）: <span>{t.win_probability:.1%}</span></div>
<div class="return">潜在回报: <span>¥{t.expected_return:.0f}（按预算名义测算）</span></div>"""
                badge_text = "参考 · 不投入"
            else:
                profit = t.expected_return - t.investment
                tag = ("yes" if profit > 0 else "no")
                text = ("✓ 中奖净赚 " + f"{profit:+.0f}元" if profit > 0 else "✗ 无盈利")
                footer = f"""<div class="invest">投入: <span>¥{t.investment:.0f}</span> | 赔率: <span style="color:var(--accent-blue)">{t.total_odds:.2f}x</span> | 单腿概率连乘（模型估计）: <span>{t.win_probability:.1%}</span> | <span class="breakeven-tag {tag}">{text}</span></div>
<div class="return">预计回报: <span>¥{t.expected_return:.0f}</span></div>"""
                badge_text = f"{t.risk_level} · {len(t.legs)}串1"
            cards.append(f"""<div class="ticket"><div class="ticket-header">
<span class="ticket-name">{icon} {e(t.name)}</span>
<span class="ticket-badge {badge}">{badge_text}</span></div>
<div class="ticket-body"><p class="ticket-strategy">{e(t.strategy_desc)}</p>
<div class="ticket-legs">{legs}</div></div>
<div class="ticket-footer">{footer}</div></div>""")
        return f'<div class="ticket-grid">{"".join(cards)}</div>'

    def _score_picks(self, s):
        """比分参考：独立板块，位置在四注票之后，不占资金、不参与串关"""
        e = html_lib.escape
        picks = getattr(s, "score_picks", None) or []
        notice = (
            '<div class="score-notice">'
            '<strong>不计入资金、不参与串关、仅作参考</strong>'
            '<br><small>概率只来自竞彩比分玩法真实赔率去水归一化'
            '（p=(1/赔率)/Σ(1/赔率)），不用胜平负概率拆分；'
            '排序按去水概率降序；结算按常规时间（90 分钟含伤停补时）比分，'
            '加时/点球不计入。</small></div>'
        )
        if not picks:
            return (notice + '<p style="color:var(--text-dim)">'
                    '本轮无可用的比分推荐（无有效场次）。</p>')

        cards = []
        for pick in picks:
            head = (f'<div class="ticket-header"><span class="ticket-name">⚽ '
                    f'{e(str(pick.match_num))} {e(pick.home_team)} vs '
                    f'{e(pick.away_team)}</span>')
            if getattr(pick, "status", "") != "ok":
                cards.append(
                    '<div class="ticket score-card">' + head
                    + '<span class="ticket-badge badge-high">未生成</span></div>'
                    '<div class="ticket-body"><p style="color:var(--text-dim)">'
                    f'{e(pick.missing_reason or "比分赔率未获取")}'
                    '，不生成比分推荐（不填充、不推断）。</p></div></div>')
                continue
            rows = "".join(
                f'<tr><td class="score-rank">{option.rank}</td>'
                f'<td><strong>{e(option.label)}</strong></td>'
                f'<td class="odds-cell">@{option.odds:.2f}</td>'
                f'<td class="odds-cell">{option.probability:.2%}</td></tr>'
                for option in pick.options
            )
            count_text = f"比分赔率 {pick.option_count} 项"
            if getattr(pick, "expected_count", 0) and pick.option_count != pick.expected_count:
                count_text += f"（标准 {pick.expected_count} 项，按实际返回归一化）"
            cards.append(
                '<div class="ticket score-card">' + head
                + '<span class="ticket-badge badge-ref">比分参考</span></div>'
                '<div class="ticket-body"><div class="table-wrap">'
                '<table class="score-table"><thead><tr>'
                '<th>排名</th><th>比分选项</th><th>赔率</th><th>去水概率</th>'
                f'</tr></thead><tbody>{rows}</tbody></table></div>'
                f'<p class="score-meta">{e(count_text)}｜按去水概率降序；'
                '首选 = 第 1 行</p></div></div>'
            )
        return notice + f'<div class="score-grid">{"".join(cards)}</div>'

    def _overlap(self, s):
        """三注正选场次重叠核对：正选票按排序依次取不重合场次"""
        tickets = [t for t in (s.tickets or []) if t.legs and not t.reference]
        if len(tickets) < 2:
            return '<p style="color:var(--text-dim)">三注正选可下注票不足两注，无需做重叠核对。</p>'
        rows = []
        for i, left in enumerate(tickets):
            for right in tickets[i + 1:]:
                right_keys = {getattr(l.match, "match_id", "") or l.match.match_num
                              for l in right.legs}
                shared = [l.match.match_num for l in left.legs
                          if (getattr(l.match, "match_id", "") or l.match.match_num) in right_keys]
                if not shared:
                    continue
                rows.append(f"""<tr><td data-label="票对">{html_lib.escape(left.name)} × {html_lib.escape(right.name)}</td>
<td data-label="共用场次">{len(shared)} 场</td>
<td data-label="场次编号">{html_lib.escape('、'.join(map(str, shared)))}</td></tr>""")
        reference = [t for t in (s.tickets or []) if t.reference and t.legs]
        tail = ("参考 5串1 取排序前 5 场，与正选可能重叠，不投入资金、不参与联合概率。"
                if reference else "")
        if not rows:
            return ('<p style="color:var(--text-dim)">三注正选场次不重合，各注结果相互独立。'
                    + tail + '</p>')
        return f"""<div class="table-wrap"><table class="scenario-table"><thead><tr>
<th>票对</th><th>共用场次</th><th>场次编号</th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>
<p style="color:var(--text-dim);margin-top:8px">三注正选出现重叠场次，以下场次被多注复用，串关结果相关。{tail}</p>"""

    def _scenarios(self, s):
        ts = [t for t in (s.tickets or []) if t.legs]
        if not ts:
            return '<p style="color:var(--text-dim)">可用场次不足，本场未生成任何投注组合。</p>'
        rows = []
        for t in ts:
            investment = t.investment
            label = "参考票（不投入）" if t.reference else t.name
            for desc, hit in ((f"{len(t.legs)}场全中", True), ("有任意1场未中", False)):
                ret = t.expected_return if hit else 0
                profit = ret - investment
                if t.reference and hit:
                    ps = f"0（名义 +{ret:.0f}）"
                elif t.reference:
                    ps = "0"
                else:
                    ps = f"+{profit:.0f}" if profit >= 0 else f"{profit:.0f}"
                pc = "profit-pos" if profit >= 0 else "profit-neg"
                rows.append(f"""<tr><td data-label="票">{html_lib.escape(label)}</td>
<td data-label="情景">{desc}</td>
<td class="{'profit-pos' if hit else 'profit-neg'}" data-label="结果">{'✓' if hit else '✗'}</td>
<td class="odds-cell" data-label="总回报">¥{ret:.0f}</td>
<td class="{pc}" data-label="净利润">{ps}{'' if t.reference else '元'}</td></tr>""")
        return f"""<div class="table-wrap"><table class="scenario-table"><thead><tr>
<th>票</th><th>情景</th><th>结果</th><th>总回报</th><th>净利润</th>
</tr></thead><tbody>{"".join(rows)}</tbody></table></div>
<p style="color:var(--text-dim);margin-top:8px">三注正选场次不重合，情景按各注独立假设展示；参考 5串1 与正选可能重叠，仅作观察、不参与联合概率。票面胜率为各腿单腿去水概率连乘的模型估计值，非历史命中率。</p>"""

    def _css(self):
        return """
:root{--bg:#0f1923;--card:#1a2733;--card-hover:#1f3040;--accent-green:#00e676;--accent-yellow:#ffd740;--accent-red:#ff5252;--accent-blue:#448aff;--text:#e0e0e0;--text-dim:#78909c;--border:#263238}
*{margin:0;padding:0;box-sizing:border-box}
body{font-family:-apple-system,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;background:var(--bg);color:var(--text);line-height:1.55;padding:clamp(10px,2vw,20px);font-size:15px}
.container{width:100%;max-width:1200px;margin:0 auto}
h1{text-align:center;font-size:clamp(22px,3vw,28px);margin-bottom:8px;background:linear-gradient(135deg,var(--accent-green),var(--accent-blue));-webkit-background-clip:text;-webkit-text-fill-color:transparent}
.subtitle{text-align:center;color:var(--text-dim);margin-bottom:10px;font-size:14px}
.strategy-desc{text-align:center;background:rgba(0,230,118,0.08);border:1px solid rgba(0,230,118,0.2);border-radius:10px;padding:clamp(9px,1.4vw,12px) clamp(12px,2vw,20px);margin-bottom:clamp(16px,3vw,24px);font-size:15px;color:var(--accent-green)}
.section-title{font-size:clamp(17px,2vw,20px);font-weight:700;margin:clamp(22px,4vw,30px) 0 clamp(12px,2vw,16px);padding-left:12px;border-left:4px solid var(--accent-blue)}
.summary-row{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:clamp(10px,1.6vw,14px);margin-bottom:clamp(16px,3vw,24px)}
.summary-card{background:var(--card);border-radius:12px;padding:clamp(12px,2vw,18px);text-align:center;border:1px solid var(--border)}
.summary-card .label{font-size:13px;color:var(--text-dim);margin-bottom:6px}.summary-card .value{font-size:clamp(20px,2.6vw,26px);font-weight:800}
.green .value{color:var(--accent-green)}.yellow .value{color:var(--accent-yellow)}.red .value{color:var(--accent-red)}.blue .value{color:var(--accent-blue)}
.table-wrap{width:100%;max-width:100%;overflow-x:auto;-webkit-overflow-scrolling:touch}
.match-table,.fund-table,.scenario-table{width:100%;border-collapse:collapse;table-layout:auto;background:var(--card);border-radius:12px;overflow:hidden;border:1px solid var(--border)}
.match-table,.fund-table,.scenario-table{min-width:max-content}
.match-table th,.fund-table th,.scenario-table th{background:#162230;padding:10px;text-align:left;font-size:13px;color:var(--text-dim);font-weight:600;white-space:nowrap}
.match-table td,.fund-table td,.scenario-table td{padding:clamp(8px,1vw,12px) 10px;border-top:1px solid var(--border);font-size:13px;vertical-align:middle}
.match-table tr:hover td,.fund-table tr:hover td,.scenario-table tr:hover td{background:var(--card-hover)}
.match-table td[data-label="场次"],.match-table td[data-label="日期"],.match-table td[data-label="对阵"],.match-table td[data-label="推荐"],.match-table td[data-label="交叉校验"],.match-table th,.match-table td.odds-cell,.match-table td.hhad-cell,.fund-table td{white-space:nowrap}
.match-table td[data-label="分析"]{white-space:normal;max-width:340px}
.match-table td[data-label="分析"] small{display:inline-block;max-width:340px;line-height:1.45;white-space:normal;overflow-wrap:anywhere}
.team-cell div{display:block}
.league-tag{display:inline-block;padding:2px 8px;border-radius:20px;font-size:11px;background:#0d47a1;color:#90caf9}
.odds-cell,.hhad-cell{font-family:'Consolas',monospace;font-weight:600}
.pick{background:rgba(0,230,118,0.12);color:var(--accent-green);padding:3px 8px;border-radius:6px;font-weight:700;font-size:12px;white-space:nowrap}
.ticket-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(360px,1fr));gap:clamp(12px,2vw,20px)}
.ticket{background:var(--card);border-radius:14px;border:1px solid var(--border);overflow:hidden}
.ticket-header{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;padding:clamp(12px,2vw,16px) clamp(14px,2.5vw,20px);border-bottom:1px solid var(--border)}
.ticket-name{font-size:clamp(15px,2vw,18px);font-weight:700}.ticket-badge{padding:5px 14px;border-radius:20px;font-size:13px;font-weight:700;white-space:nowrap}
.badge-safe{background:rgba(0,230,118,0.15);color:var(--accent-green)}.badge-mid{background:rgba(255,215,64,0.15);color:var(--accent-yellow)}.badge-high{background:rgba(255,82,82,0.15);color:var(--accent-red)}.badge-ref{background:rgba(68,138,255,0.15);color:var(--accent-blue)}
.ticket-body{padding:clamp(12px,2vw,16px) clamp(14px,2.5vw,20px)}.ticket-strategy{color:var(--text-dim);font-size:13px;margin-bottom:12px;font-style:italic}
.ticket-legs{display:flex;gap:10px;flex-wrap:wrap}
.simple-list{background:#162230;border:1px solid var(--border);border-radius:12px;padding:clamp(10px,1.6vw,16px);font-family:'Consolas','Courier New',monospace;font-size:clamp(12px,1.2vw,12.5px);line-height:1.7;white-space:pre-wrap;overflow-wrap:anywhere;word-break:break-word;overflow-x:auto;color:var(--text)}
.leg{background:#162230;border:1px solid var(--border);border-radius:10px;padding:10px 14px;font-size:13px;flex:1 1 190px;min-width:0}
.leg .leg-match{color:var(--text-dim);font-size:12px;margin-bottom:4px}.leg .leg-pick{font-weight:700;color:var(--accent-green);font-size:15px}.leg .leg-odds{color:var(--accent-blue);font-family:'Consolas',monospace;margin-top:4px}
.leg-date{color:var(--accent-blue);font-family:'Consolas',monospace;font-weight:600;white-space:nowrap}
.leg-league{margin-left:6px;color:var(--text-dim);font-size:11px}
.ticket-footer{display:flex;justify-content:space-between;align-items:center;padding:12px clamp(14px,2.5vw,20px);background:#162230;border-top:1px solid var(--border);flex-wrap:wrap;gap:8px}
.ticket-footer .invest{font-size:14px;color:var(--text-dim)}.ticket-footer .invest span{color:var(--text);font-weight:700}
.ticket-footer .return{font-size:14px}.ticket-footer .return span{font-weight:800;font-size:20px;color:var(--accent-green)}
.breakeven-tag{font-size:12px;font-weight:700;padding:2px 8px;border-radius:10px}
.breakeven-tag.yes{background:rgba(0,230,118,0.15);color:var(--accent-green)}.breakeven-tag.no{background:rgba(255,82,82,0.15);color:var(--accent-red)}
.profit-pos{color:var(--accent-green);font-weight:700}.profit-neg{color:var(--accent-red);font-weight:700}
.highlight-row{background:rgba(0,230,118,0.05)!important}
.divergence{font-family:'Consolas',monospace;font-weight:600}
.flag-notice{display:inline-block;margin-top:3px;padding:1px 6px;border-radius:10px;font-size:11px;background:rgba(255,215,64,0.15);color:var(--accent-yellow)}
.flag-strong{display:inline-block;margin-top:3px;padding:1px 6px;border-radius:10px;font-size:11px;background:rgba(255,82,82,0.15);color:var(--accent-red)}
.score-notice{background:rgba(255,215,64,0.08);border:1px solid rgba(255,215,64,0.35);border-radius:10px;padding:clamp(10px,1.6vw,12px) clamp(12px,2.4vw,18px);margin-bottom:clamp(12px,2vw,16px);font-size:14px;color:var(--accent-yellow)}
.score-notice small{color:var(--text-dim)}
.score-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:clamp(12px,2vw,20px)}
.score-card{background:var(--card);border-radius:14px;border:1px solid var(--border);overflow:hidden}
.score-table{width:100%;border-collapse:collapse;background:#162230;border-radius:10px;overflow:hidden;border:1px solid var(--border)}
.score-table th{background:#162230;padding:8px 10px;text-align:left;font-size:12px;color:var(--text-dim);font-weight:600;white-space:nowrap}
.score-table td{padding:8px 10px;border-top:1px solid var(--border);font-size:13px;white-space:nowrap}
.score-rank{color:var(--accent-blue);font-family:'Consolas',monospace;font-weight:700}
.score-meta{color:var(--text-dim);font-size:12px;margin-top:8px}
.avoid-notice{background:rgba(255,82,82,0.08);border:1px solid rgba(255,82,82,0.25);border-radius:10px;padding:clamp(10px,1.6vw,12px) clamp(12px,2.4vw,18px);margin-bottom:clamp(14px,2.5vw,20px);font-size:13px;color:#ff8a80}
.avoid-notice div{margin:3px 0}
.notes{background:var(--card);border-radius:12px;padding:clamp(12px,2vw,18px);border:1px solid var(--border);margin-top:clamp(20px,3.5vw,30px)}
.notes h4{color:var(--accent-yellow);margin-bottom:8px;font-size:14px}.notes li{font-size:13px;color:var(--text-dim);line-height:1.8;margin-left:18px}
@media(min-width:1400px){body{font-size:16px}}
@media screen and (max-width:820px){body{font-size:14px}.summary-row{grid-template-columns:repeat(2,1fr)}.section-title{margin:20px 0 12px}
.table-wrap{overflow-x:auto}
.match-table,.fund-table,.scenario-table{min-width:0;width:100%;border:0;background:transparent;display:block;border-radius:0}
.match-table thead,.fund-table thead,.scenario-table thead{display:none}
.match-table tbody,.fund-table tbody,.scenario-table tbody{display:block}
.match-table tr,.fund-table tr,.scenario-table tr{display:block;background:var(--card);border:1px solid var(--border);border-radius:12px;margin-bottom:12px;overflow:hidden}
.match-table tr:hover td,.fund-table tr:hover td,.scenario-table tr:hover td{background:transparent}
.match-table td,.fund-table td,.scenario-table td{display:flex;justify-content:space-between;align-items:flex-start;gap:14px;border-top:1px solid rgba(38,50,56,0.7);padding:9px 14px;text-align:right;white-space:normal;max-width:none}
.match-table tr td:first-child,.fund-table tr td:first-child,.scenario-table tr td:first-child{border-top:0}
.match-table td:before,.fund-table td:before,.scenario-table td:before{content:attr(data-label);flex:0 0 76px;text-align:left;color:var(--text-dim);font-size:12px;font-weight:600;white-space:nowrap}
.match-table td[data-label="对阵"]{align-items:center}.match-table td[data-label="对阵"] .team-cell{text-align:right}
.match-table td[data-label="交叉校验"]{flex-direction:column;align-items:flex-end;gap:2px}
.match-table td[data-label="交叉校验"]:before{align-self:flex-start}
.ticket-grid{grid-template-columns:1fr}.leg{flex:1 1 100%}}
@media screen and (max-width:420px){.summary-row{grid-template-columns:1fr}.ticket-footer .invest,.ticket-footer .return{font-size:13px}.section-title{padding-left:10px}}
@media print{
@page{size:A4 portrait;margin:10mm}
body{background:#fff!important;color:#000!important;padding:0;font-size:10pt}
.container{max-width:none}
h1{background:none!important;-webkit-text-fill-color:#000!important;color:#000!important}
.subtitle,.strategy-desc,.section-title{color:#000!important}
.strategy-desc,.avoid-notice,.summary-card,.ticket,.notes,.simple-list,.leg,.ticket-footer{background:#fff!important;border:1px solid #999!important;box-shadow:none!important;color:#000!important}
.summary-card .label,.ticket-strategy,.ticket-footer .invest{color:#333!important}
.table-wrap{overflow:visible}
.match-table,.fund-table,.scenario-table{min-width:0!important;width:100%!important;table-layout:fixed;border:1px solid #999!important;background:#fff!important;border-radius:0}
.match-table th,.match-table td,.fund-table th,.fund-table td,.scenario-table th,.scenario-table td{border:1px solid #bbb!important;background:#fff!important;color:#000!important;padding:3px 2px!important;font-size:8.5pt;white-space:normal!important}
.match-table thead,.fund-table thead,.scenario-table thead{display:table-header-group}
.match-table tr,.fund-table tr,.scenario-table tr{display:table-row!important;page-break-inside:avoid;break-inside:avoid;background:#fff!important;border:0!important;margin:0!important}
.match-table tbody,.fund-table tbody,.scenario-table tbody{display:table-row-group!important}
.match-table td,.fund-table td,.scenario-table td{display:table-cell!important}
.match-table th:nth-child(1),.match-table td:nth-child(1){width:7%}
.match-table th:nth-child(2),.match-table td:nth-child(2){width:8%}
.match-table th:nth-child(3),.match-table td:nth-child(3){width:10%}
.match-table th:nth-child(4),.match-table td:nth-child(4){width:14%}
.match-table th:nth-child(5),.match-table td:nth-child(5){width:5%}
.match-table th:nth-child(6),.match-table td:nth-child(6){width:5%}
.match-table th:nth-child(7),.match-table td:nth-child(7){width:5%}
.match-table th:nth-child(8),.match-table td:nth-child(8){width:9%}
.match-table th:nth-child(9),.match-table td:nth-child(9){width:9%}
.match-table th:nth-child(10),.match-table td:nth-child(10){width:8%}
.match-table th:nth-child(11),.match-table td:nth-child(11){width:9%}
.match-table th:nth-child(12),.match-table td:nth-child(12){width:11%;max-width:none}
.pick,.league-tag,.flag-notice,.flag-strong,.breakeven-tag{background:#fff!important;color:#000!important;border:1px solid #999;font-weight:700}
.profit-pos,.profit-neg,.green .value,.yellow .value,.blue .value,.red .value{color:#000!important}
.leg-pick,.leg-odds,.leg-date,.ticket-badge,.ticket-footer .invest span,.ticket-footer .return span,.notes h4,.notes li,.notes strong,.notes code,.match-table td small,.scenario-table td span{color:#000!important}
.ticket-badge{background:#fff!important;border:1px solid #999!important}
.leg-match,.leg-league{color:#333!important}
.ticket-grid{display:block}
.ticket{margin-bottom:10px;page-break-inside:avoid}
.notes{page-break-inside:avoid}
.section-title{page-break-after:avoid}
}"""
