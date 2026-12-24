"""Five-year FCFF DCF model with TTM quarterly base and optional normalization path."""

from dataclasses import dataclass
from itertools import pairwise
from math import isclose, isfinite

from pydantic import BaseModel, Field, model_validator

from .format import BOUNDS, _date, _diff, _fmt, _number, _pct, _ratio


class DCFInputs(BaseModel):
    revenue_base: float
    ebitda_margin: float = Field(ge=0, le=1)
    da_pct_revenue: float = Field(ge=0, le=0.5)
    capex_pct_revenue: float = Field(ge=0, le=2.0)
    nwc_pct_revenue: float = Field(ge=-0.2, le=0.5)
    tax_rate: float
    net_debt: float
    shares_outstanding: float
    # Optional Year-5 targets: linearly glide from base-period ratios when set.
    target_ebitda_margin: float | None = Field(default=None, ge=0.05, le=0.95)
    target_capex_pct: float | None = Field(default=None, ge=0, le=0.6)

    @model_validator(mode="after")
    def capex_domain(self):
        # Fixed-ratio DCF cannot extrapolate >100% CapEx/revenue without a normalization target.
        if self.target_capex_pct is None and self.capex_pct_revenue > 1.0:
            raise ValueError(
                "固定比率 DCF 不支持资本开支/收入超过 100%，须设定正常化目标"
            )
        return self


@dataclass
class DCFResult:
    projected_revenue: list[float]
    projected_ebitda: list[float]
    projected_fcf: list[float]
    pv_fcf_total: float
    terminal_fcf: float
    terminal_value: float
    pv_terminal: float
    enterprise_value: float
    equity_value: float
    implied_price: float


def calculate_dcf(inputs: DCFInputs, growth: float, wacc: float, g: float) -> DCFResult:
    if not isfinite(inputs.shares_outstanding) or inputs.shares_outstanding <= 0:
        raise ValueError("Invalid share count")
    if not isfinite(wacc) or wacc <= -1:
        raise ValueError("Invalid discount rate")
    revenue, ebitda, fcfs = [], [], []
    sales = inputs.revenue_base
    end_margin = (
        inputs.target_ebitda_margin
        if inputs.target_ebitda_margin is not None
        else inputs.ebitda_margin
    )
    end_capex = (
        inputs.target_capex_pct
        if inputs.target_capex_pct is not None
        else inputs.capex_pct_revenue
    )
    for year_idx in range(1, 6):
        weight = year_idx / 5
        margin = inputs.ebitda_margin + (end_margin - inputs.ebitda_margin) * weight
        capex_pct = (
            inputs.capex_pct_revenue + (end_capex - inputs.capex_pct_revenue) * weight
        )
        sales *= 1 + growth
        revenue.append(sales)
        ebitda.append(sales * margin)
        da = sales * inputs.da_pct_revenue
        fcfs.append(
            (ebitda[-1] - da) * (1 - inputs.tax_rate)
            + da
            - sales * capex_pct
            - sales * inputs.nwc_pct_revenue
        )
    pv = sum(fcf / (1 + wacc) ** t for t, fcf in enumerate(fcfs, 1))

    # Steady state: exclude acquisition amortization and assume no ΔNWC.
    da = sales * min(inputs.da_pct_revenue, end_capex)
    terminal_fcf = (ebitda[-1] - da) * (1 - inputs.tax_rate) + da - da * (1 + g)
    if terminal_fcf <= 0 or wacc - g < 0.015:
        raise ValueError("Invalid Gordon perpetuity")
    terminal_value = terminal_fcf * (1 + g) / (wacc - g)
    pv_terminal = terminal_value / (1 + wacc) ** len(fcfs)
    enterprise = pv + pv_terminal
    equity = enterprise - inputs.net_debt
    implied_price = equity / inputs.shares_outstanding
    if not isfinite(implied_price):
        raise ValueError("Non-finite implied price")
    # Reverse DCF needs signed prices at the bracket endpoints.
    return DCFResult(
        projected_revenue=revenue,
        projected_ebitda=ebitda,
        projected_fcf=fcfs,
        pv_fcf_total=pv,
        terminal_fcf=terminal_fcf,
        terminal_value=terminal_value,
        pv_terminal=pv_terminal,
        enterprise_value=enterprise,
        equity_value=equity,
        implied_price=implied_price,
    )


def scenario_price(inputs, growth, wacc, g):
    try:
        result = calculate_dcf(inputs, growth, wacc, g)
    except ValueError:
        return None
    return result.implied_price if result.equity_value > 0 else None


def solve_for_implied_growth(inputs, target, wacc, g):
    def price(rate):
        return calculate_dcf(inputs, rate, wacc, g).implied_price

    lo, hi = -0.5, 1.0
    try:
        if not price(lo) <= target <= price(hi):
            return None
        while hi - lo >= 1e-10:
            mid = (lo + hi) / 2
            computed = price(mid)
            if computed < target:
                lo = mid
            else:
                hi = mid
    except ValueError:
        return None
    return (mid, computed) if isclose(computed, target, rel_tol=1e-7) else None


def ttm_base(
    annual_row: dict,
    quarters: list[dict],
    quote,
    *,
    allow_high_capex: bool = False,
) -> tuple[dict | None, str | None]:
    """Select the newest complete 4-quarter TTM base newer than the annual filing.

    When allow_high_capex=True (normalizing CapEx target provided), permits TTM
    capex/revenue up to 200% so heavy-investment companies stay anchored to the
    latest quarterly disclosures rather than falling back to stale annuals.
    """
    if not quarters:
        return None, None
    eligible = [
        q
        for q in quarters
        if isinstance(q, dict)
        and _date(q.get("year"))
        and (not quote or q["year"] <= str(quote))
    ]
    post_annual = [q for q in eligible if q["year"] > annual_row["year"]]
    if not post_annual:
        return None, None

    flows = ("revenue", "ebit", "da", "capex")
    max_capex = 2.0 if allow_high_capex else 1.0
    ratio_note = None
    for end_idx in range(len(eligible), 3, -1):
        window = eligible[end_idx - 4 : end_idx]
        latest = window[-1]
        if latest["year"] <= annual_row["year"]:
            break
        dates = [_date(q["year"]) for q in window]
        if not all(dates) or any(
            not 75 <= (b - a).days <= 107 for a, b in pairwise(dates)
        ):
            continue
        if quote and (quote - dates[-1]).days > 135:
            continue
        flow_sums = {}
        ok = True
        for k in flows:
            vals = [_number(q.get(k)) for q in window]
            if None in vals:
                ok = False
                break
            flow_sums[k] = _number(sum(vals))
        if not ok or flow_sums["revenue"] <= 0 or flow_sums["ebit"] <= 0:
            continue
        cash, debt, shares = (
            _number(latest.get(k)) for k in ("cash", "debt", "shares")
        )
        if None in (cash, debt, shares) or shares <= 0 or min(cash, debt) < 0:
            continue
        ni_vals = [_number(q.get("net_income")) for q in window]
        ocf_vals = [_number(q.get("ocf")) for q in window]
        nwc_vals = [_number(q.get("delta_nwc")) for q in window]
        rev = flow_sums["revenue"]
        ebitda_margin = (flow_sums["ebit"] + flow_sums["da"]) / rev
        da_pct = flow_sums["da"] / rev
        capex_pct = flow_sums["capex"] / rev
        nwc_sum = _number(sum(nwc_vals)) if None not in nwc_vals else None
        nwc_pct = (nwc_sum or 0) / rev
        notes_parts: list[str] = []
        if not (-0.2 <= nwc_pct <= 0.5):
            ann_rev = _number(annual_row.get("revenue")) or 0
            ann_nwc = _number(annual_row.get("delta_nwc")) or 0
            fallback_pct = ann_nwc / ann_rev if ann_rev > 0 else 0.0
            if not (-0.2 <= fallback_pct <= 0.5):
                fallback_pct = 0.0
            notes_parts.append(
                f"滚动四季（截至 {latest['year']}）营运资本变动占收入达 {nwc_pct:.1%}，"
                f"为避免将一次性预收或应付波动机械外推，DCF 营运资本占比按年报口径（{fallback_pct:.1%}）平滑处理。"
            )
            nwc_sum = round(fallback_pct * rev, 2)
        if not (
            0 <= ebitda_margin <= 1
            and 0 <= da_pct <= 0.5
            and 0 <= capex_pct <= max_capex
        ):
            ratio_note = (
                f"滚动四季（截至 {latest['year']}）资本开支/收入达 {capex_pct:.1%}，超出固定比率模型边界，"
                f"暂以最近完整年报（{annual_row['year']}）为基期；建议配置资本开支正常化目标参数。"
            )
            continue
        if latest["year"] < post_annual[-1]["year"]:
            notes_parts.append(
                f"最新单季（{post_annual[-1]['year']}）现金流或资产负债字段尚未完整补齐，"
                f"估值基期采用最新完整连续四季滚动数据（截至 {latest['year']} TTM），并结合年报（{annual_row['year']}）对照。"
            )
        return {
            "year": latest["year"],
            **flow_sums,
            "net_income": _number(sum(ni_vals)) if None not in ni_vals else None,
            "ocf": _number(sum(ocf_vals)) if None not in ocf_vals else None,
            "delta_nwc": nwc_sum,
            "cash": cash,
            "debt": debt,
            "shares": shares,
            "is_ttm": True,
        }, ("".join(notes_parts) or None)

    if ratio_note:
        return None, ratio_note
    newest = post_annual[-1]["year"]
    return (
        None,
        f"年报后最新单季（截至 {newest}）缺少完整连续四季现金流或资产负债字段，五年 DCF 暂以最近完整年报（{annual_row['year']}）为基期，估值解读须结合最新单季变化。",
    )


def run_dcf(
    tables,
    summary,
    notes,
    warnings,
    row,
    currency,
    price,
    assumptions,
    *,
    annual_row=None,
):
    for key, (lo, hi) in BOUNDS.items():
        value = _number(assumptions.get(key))
        if value is None or not lo <= value <= hi:
            warnings.append(f"{key} 缺失或超出 {_pct(lo)} 至 {_pct(hi)}，不做 DCF。")
            return None
    growth, wacc = assumptions["growth"], assumptions["wacc"]
    g, tax = assumptions["terminal_growth"], assumptions["tax_rate"]
    target_margin = _number(assumptions.get("target_ebitda_margin"))
    target_capex = _number(assumptions.get("target_capex_pct"))
    if assumptions.get("target_ebitda_margin") is not None and target_margin is None:
        warnings.append("target_ebitda_margin 数值无效，不做 DCF。")
        return None
    if assumptions.get("target_capex_pct") is not None and target_capex is None:
        warnings.append("target_capex_pct 数值无效，不做 DCF。")
        return None

    assume_parts = [
        f"未来五年收入年增 {_pct(growth)}",
        f"WACC {_pct(wacc)}",
        f"永续增长 g={_pct(g)}",
        f"税率 {_pct(tax)}",
    ]
    if target_margin is not None:
        assume_parts.append(f"第 5 年目标 EBITDA 率 {_pct(target_margin)}")
    if target_capex is not None:
        assume_parts.append(f"第 5 年正常化资本开支率 {_pct(target_capex)}")
    notes.append(
        "【核心假设】自主假设（非一致预期）：" + "，".join(assume_parts) + "。"
    )

    rev = row["revenue"]
    if row["delta_nwc"] is None:
        notes.append(
            "【营运资本】缺少 ΔNWC，预测期假设营运资本增量为零，可能高估现金流。"
        )
    try:
        inputs = DCFInputs(
            revenue_base=rev,
            ebitda_margin=(row["ebit"] + row["da"]) / rev,
            da_pct_revenue=row["da"] / rev,
            capex_pct_revenue=row["capex"] / rev,
            nwc_pct_revenue=(row["delta_nwc"] or 0) / rev,
            net_debt=row["debt"] - row["cash"],
            shares_outstanding=row["shares"],
            tax_rate=tax,
            target_ebitda_margin=target_margin,
            target_capex_pct=target_capex,
        )
        base = calculate_dcf(inputs, growth, wacc, g)
        if base.equity_value <= 0:
            raise ValueError("Non-positive equity")
    except ValueError:
        warnings.append(
            "财务比率超出 V2 适用范围，或稳态现金流、股权价值非正，不采用 DCF。"
        )
        return None

    fair = base.implied_price
    if row.get("is_ttm"):
        base_desc = (
            f"以截至 {row['year']} 的滚动四季（TTM）流量及期末资产负债/股数为估值基期"
        )
        if annual_row and annual_row.get("revenue"):
            base_desc += f"（对照最近年报 {annual_row['year']} 收入 {_fmt(annual_row['revenue'])} 百万 {currency}）"
    else:
        base_desc = f"以最新完整财年（{row['year']}）作为年化基数，按未来完整年度末折现，不调整年内进度"
    ratio_desc = (
        f"基期 EBITDA 率 {_pct(inputs.ebitda_margin)}"
        + (
            f"（5年线性过渡至 {_pct(target_margin)}）"
            if target_margin is not None
            else ""
        )
        + f"、折旧摊销率 {_pct(inputs.da_pct_revenue)}、"
        + f"资本开支率 {_pct(inputs.capex_pct_revenue)}"
        + (
            f"（5年线性正常化至 {_pct(target_capex)}）"
            if target_capex is not None
            else "（预测期保持不变）"
        )
        + f"、ΔNWC/收入 {_pct(inputs.nwc_pct_revenue)}"
    )
    notes.append(
        f"【模型公式】{base_desc}。{ratio_desc}。\n"
        "FCFF=EBIT×(1−税率)+折旧摊销−资本开支−ΔNWC；稳态按第五年收入计算，折旧率取原折旧率与末年资本开支率较低者，"
        "EBIT=EBITDA−稳态折旧，资本开支=稳态折旧×(1+g)，ΔNWC 假设为零；终值=稳态 FCFF×(1+g)/(WACC−g)；"
        "每股价值=(五年 FCFF 现值+终值现值−净负债)/股数。表内四舍五入，计算用原值。"
    )
    if target_capex is None and inputs.capex_pct_revenue > max(
        0.35, inputs.ebitda_margin
    ):
        warnings.append(
            f"基期资本开支率（{_pct(inputs.capex_pct_revenue)}）处于异常扩张高位，固定比率外推会显著压低前五年自由现金流，估值结果需结合资本开支正常化路径审慎解读。"
        )
    forecast = [
        ["基期后", "收入", "EBITDA", "EBIT", "税后经营利润", "FCFF", "FCFF 现值"]
    ]
    for t, (sales, ebitda, fcf) in enumerate(
        zip(base.projected_revenue, base.projected_ebitda, base.projected_fcf), 1
    ):
        ebit = ebitda - sales * inputs.da_pct_revenue
        discounted = fcf / (1 + wacc) ** t
        forecast.append(
            [
                f"第{t}年",
                *map(_fmt, [sales, ebitda, ebit, ebit * (1 - tax), fcf, discounted]),
            ]
        )
    tables.append({"title": f"自主预测（百万 {currency}）", "rows": forecast})
    bridge = [
        ["DCF 估值桥", f"百万 {currency}（另注除外）"],
        ["五年 FCFF 现值", _fmt(base.pv_fcf_total)],
        ["稳态 FCFF", _fmt(base.terminal_fcf)],
        ["终值", _fmt(base.terminal_value)],
        ["终值现值", _fmt(base.pv_terminal)],
        ["企业价值", _fmt(base.enterprise_value)],
        ["减：净负债", _fmt(inputs.net_debt)],
        ["股权价值", _fmt(base.equity_value)],
        ["股数（百万）", _fmt(row["shares"])],
        [f"每股价值（{currency}）", _fmt(fair)],
    ]
    tables.append({"title": "基准估值", "rows": bridge})
    dcf_line = (
        f"五年 DCF 基准每股价值 {_fmt(fair)} {currency}"
        f"（基期 {row['year']}{' TTM' if row.get('is_ttm') else ''}，收入年增 {_pct(growth)}、WACC {_pct(wacc)}、永续增长 {_pct(g)}"
        + (
            f"、资本开支正常化至 {_pct(target_capex)}"
            if target_capex is not None
            else ""
        )
        + "）。"
    )
    if price:
        dcf_line += f"相对现价差幅 {_pct(fair / price - 1)}。"
        reverse = solve_for_implied_growth(inputs, price, wacc, g)
        notes.append(
            "【反向估值】反向 DCF 仅改变五年收入年增速，在 −50% 至 100% 内二分反求，并复核价格；不是市场一致预期。"
        )
        if reverse is not None:
            implied, computed = reverse
            dcf_line += f"现价隐含收入年增 {_pct(implied)}，基准减隐含为 {(growth - implied) * 100:+.2f} 个百分点。"
            bridge.extend(
                [
                    ["隐含收入年增", _pct(implied)],
                    [f"反算股价（{currency}）", _fmt(computed)],
                ]
            )
        else:
            warnings.append(
                "现价超出反向 DCF 求解区间或未通过价格复核，无法确认隐含增长率。"
            )
    summary.append(dcf_line)

    scenarios = [["情景", "收入年增", f"每股价值（{currency}）", "相对现价"]]
    for label, rate in [
        ("悲观", growth - 0.05),
        ("基准", growth),
        ("乐观", growth + 0.05),
    ]:
        value = scenario_price(inputs, rate, wacc, g)
        scenarios.append(
            [label, _pct(rate), _fmt(value), _pct(_diff(_ratio(value, price), 1))]
        )
    tables.append({"title": "收入增速情景（其他假设不变）", "rows": scenarios})

    rates = [wacc - 0.01, wacc, wacc + 0.01]
    terminal = sorted({max(0, g - 0.005), g, g + 0.005})
    sensitivity = [["WACC / 永续增长", *map(_pct, terminal)]]
    sensitivity.extend(
        [_pct(w), *(_fmt(scenario_price(inputs, growth, w, tg)) for tg in terminal)]
        for w in rates
    )
    tables.append({"title": f"每股价值敏感性（{currency}）", "rows": sensitivity})
    return row["year"]
