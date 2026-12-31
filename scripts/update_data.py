#!/usr/bin/env python3
"""
A股高股息观察池 — 每日数据抓取、异常校验、买点判定与邮件提醒脚本
数据源：AKShare（东方财富实时行情 + 乐咕乐咕5年估值/股息分位 + 分红明细 + 财务指标 + 中国10年期国债收益率）
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import smtplib
import time
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any

import akshare as ak
import numpy as np
import pandas as pd

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT_DIR / "config" / "stocks.json"
DATA_DIR = ROOT_DIR / "web" / "data"
LATEST_JSON = DATA_DIR / "latest.json"
PREV_JSON = DATA_DIR / "prev.json"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("dividend_radar")


def safe_float(val: Any) -> float | None:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        if np.isnan(val) or np.isinf(val):
            return None
        return float(val)
    s = str(val).strip().replace("%", "").replace(",", "")
    if not s or s in ("--", "-", "nan", "None", "N/A"):
        return None
    try:
        v = float(s)
        return None if (np.isnan(v) or np.isinf(v)) else v
    except ValueError:
        return None


def retry_call(fn, *args, retries: int = 3, delay: float = 1.5, **kwargs):
    last_err = None
    for i in range(retries):
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            last_err = e
            time.sleep(delay * (i + 1))
    log.warning("调用 %s 失败（已重试 %d 次）: %s", getattr(fn, "__name__", str(fn)), retries, last_err)
    return None


def fetch_china_10y_yield(default_yield: float) -> float:
    df = retry_call(ak.bond_zh_us_rate)
    if df is not None and not df.empty:
        col_candidates = [c for c in df.columns if "中国国债收益率10年" in str(c)]
        if col_candidates:
            series = pd.to_numeric(df[col_candidates[0]], errors="coerce").dropna()
            if not series.empty:
                val = round(float(series.iloc[-1]), 3)
                log.info("获取中国10年期国债收益率: %.3f%%", val)
                return val
    log.warning("未能获取实时10Y国债收益率，使用默认值 %.2f%%", default_yield)
    return default_yield


def fetch_spot_snapshot(codes: set[str]) -> dict[str, dict[str, Any]]:
    """一次性拉取全市场东方财富行情，提取目标 51 只股票的收盘价、涨跌幅、官方 PE-TTM、PB-MRQ。"""
    df = retry_call(ak.stock_zh_a_spot_em)
    result: dict[str, dict[str, Any]] = {}
    if df is None or df.empty:
        log.error("东方财富实时行情拉取失败")
        return result

    df["代码"] = df["代码"].astype(str).str.zfill(6)
    sub = df[df["代码"].isin(codes)]
    for _, row in sub.iterrows():
        code = row["代码"]
        result[code] = {
            "price": safe_float(row.get("最新价")),
            "chg_pct": safe_float(row.get("涨跌幅")),
            "pe_ttm": safe_float(row.get("市盈率-动态")),
            "pb_mrq": safe_float(row.get("市净率")),
            "total_mv": safe_float(row.get("总市值")),
        }
    log.info("东方财富快照成功匹配 %d / %d 只股票", len(result), len(codes))
    return result


def calc_percentile(series: pd.Series, current_val: float | None) -> int | None:
    s = pd.to_numeric(series, errors="coerce").dropna()
    s = s[s > 0]
    if s.empty or current_val is None or current_val <= 0:
        return None
    pct = float((s <= current_val).mean() * 100.0)
    return int(round(pct))


def fetch_5y_valuation_and_dy(code: str) -> dict[str, Any]:
    """
    通过乐咕乐咕接口获取近5年日频 PE-TTM、PB、股息率(TTM) 序列，
    用于计算近5年分位与走势图数据（降采样为近5年每月1个点，约60个点）。
    """
    df = retry_call(ak.stock_a_indicator_lg, symbol=code)
    out: dict[str, Any] = {
        "pe_ttm_lg": None,
        "pb_lg": None,
        "dy_ttm_lg": None,
        "pe_5y_pct": None,
        "pb_5y_pct": None,
        "dy_5y_pct": None,
        "dy_history_5y": [],
    }
    if df is None or df.empty or "trade_date" not in df.columns:
        return out

    df = df.copy()
    df["trade_date"] = pd.to_datetime(df["trade_date"], errors="coerce")
    df = df.dropna(subset=["trade_date"]).sort_values("trade_date")
    cutoff = df["trade_date"].max() - pd.Timedelta(days=365 * 5)
    df5 = df[df["trade_date"] >= cutoff]
    if df5.empty:
        return out

    latest = df5.iloc[-1]
    pe_val = safe_float(latest.get("pe_ttm"))
    pb_val = safe_float(latest.get("pb"))
    dy_val = safe_float(latest.get("dv_ttm"))

    out["pe_ttm_lg"] = round(pe_val, 2) if pe_val is not None else None
    out["pb_lg"] = round(pb_val, 2) if pb_val is not None else None
    out["dy_ttm_lg"] = round(dy_val, 2) if dy_val is not None else None
    out["pe_5y_pct"] = calc_percentile(df5["pe_ttm"], pe_val) if "pe_ttm" in df5.columns else None
    out["pb_5y_pct"] = calc_percentile(df5["pb"], pb_val) if "pb" in df5.columns else None
    out["dy_5y_pct"] = calc_percentile(df5["dv_ttm"], dy_val) if "dv_ttm" in df5.columns else None

    if "dv_ttm" in df5.columns:
        monthly = df5.set_index("trade_date")["dv_ttm"].resample("ME").last().dropna()
        out["dy_history_5y"] = [
            {"date": idx.strftime("%Y-%m"), "dy": round(float(v), 2)}
            for idx, v in monthly.items()
            if v >= 0
        ][-60:]

    return out


def fetch_dividend_details(code: str, today: dt.date) -> dict[str, Any]:
    """
    获取历年分红明细：计算近12个月已实施每股税前分红(元)、连续分红年数、分红频次及最近除权日。
    主接口：新浪分红明细；备用接口：东方财富分红配送明细（防止类似四川路桥0.00%漏抓）。
    """
    out: dict[str, Any] = {
        "dps_ttm": None,
        "continuous_years": None,
        "div_freq": "未知",
        "last_ex_date": None,
        "recent_dividends": [],
    }

    df = retry_call(ak.stock_history_dividend_detail, symbol=code, indicator="分红")
    if df is not None and not df.empty and "派息(税前)(元)" in df.columns:
        df = df.copy()
        # 仅保留已实施的分红
        if "进度" in df.columns:
            impl = df[df["进度"].astype(str).str.contains("实施", na=False)]
            if not impl.empty:
                df = impl
        df["ex_dt"] = pd.to_datetime(df.get("除权除息日"), errors="coerce")
        df["dps"] = pd.to_numeric(df["派息(税前)(元)"], errors="coerce").fillna(0.0) / 10.0  # 新浪接口为每10股派息
        df = df[df["dps"] > 0].dropna(subset=["ex_dt"]).sort_values("ex_dt", ascending=False)

        if not df.empty:
            one_year_ago = pd.Timestamp(today - dt.timedelta(days=366))
            recent_12m = df[(df["ex_dt"] >= one_year_ago) & (df["ex_dt"] <= pd.Timestamp(today))]
            out["dps_ttm"] = round(float(recent_12m["dps"].sum()), 4)
            out["last_ex_date"] = df.iloc[0]["ex_dt"].strftime("%Y-%m-%d")

            # 分红频次：看近12个月实施次数
            cnt_12m = len(recent_12m)
            out["div_freq"] = f"一年{cnt_12m}次" if cnt_12m >= 2 else ("一年1次" if cnt_12m == 1 else "近1年未派息")

            # 计算连续分红年数
            years = sorted(df["ex_dt"].dt.year.unique(), reverse=True)
            streak = 0
            expected_year = years[0]
            if today.year - expected_year <= 1:
                for y in years:
                    if y == expected_year:
                        streak += 1
                        expected_year -= 1
                    else:
                        break
            out["continuous_years"] = streak

            # 近5次分红记录
            out["recent_dividends"] = [
                {"date": r["ex_dt"].strftime("%Y-%m-%d"), "dps": round(float(r["dps"]), 4)}
                for _, r in df.head(6).iterrows()
            ]
            return out

    # 备用：东方财富分红接口
    df_em = retry_call(ak.stock_fhps_detail_em, symbol=code)
    if df_em is not None and not df_em.empty:
        ex_col = next((c for c in df_em.columns if "除权除息日" in str(c)), None)
        dps_col = next((c for c in df_em.columns if "现金分红" in str(c) and "比例" in str(c)), None)
        if ex_col and dps_col:
            df_em = df_em.copy()
            df_em["ex_dt"] = pd.to_datetime(df_em[ex_col], errors="coerce")
            df_em["dps"] = pd.to_numeric(df_em[dps_col], errors="coerce").fillna(0.0) / 10.0
            df_em = df_em[df_em["dps"] > 0].dropna(subset=["ex_dt"]).sort_values("ex_dt", ascending=False)
            if not df_em.empty:
                one_year_ago = pd.Timestamp(today - dt.timedelta(days=366))
                recent_12m = df_em[(df_em["ex_dt"] >= one_year_ago) & (df_em["ex_dt"] <= pd.Timestamp(today))]
                out["dps_ttm"] = round(float(recent_12m["dps"].sum()), 4)
                out["last_ex_date"] = df_em.iloc[0]["ex_dt"].strftime("%Y-%m-%d")
                out["continuous_years"] = len(df_em["ex_dt"].dt.year.unique())
                out["div_freq"] = f"一年{len(recent_12m)}次" if len(recent_12m) >= 1 else "近1年未派息"
    return out


def fetch_financial_health(code: str, is_financial: bool) -> dict[str, Any]:
    """
    获取最新财报核心排雷指标：归母净利润同比增速、ROE、资产负债率、EPS(用于计算分红率)。
    """
    out: dict[str, Any] = {
        "profit_yoy": None,
        "roe_ttm": None,
        "debt_ratio": None,
        "eps": None,
        "fcf_per_share": None,
        "report_period": None,
    }
    df = retry_call(ak.stock_financial_analysis_indicator, symbol=code, start_year=str(dt.date.today().year - 2))
    if df is None or df.empty:
        return out

    df = df.copy()
    if "日期" in df.columns:
        df = df.sort_values("日期", ascending=False)
    latest = df.iloc[0]
    out["report_period"] = str(latest.get("日期", ""))[:10]

    def pick(keywords: list[str]) -> float | None:
        for col in df.columns:
            if all(k in str(col) for k in keywords):
                v = safe_float(latest.get(col))
                if v is not None:
                    return round(v, 2)
        return None

    out["profit_yoy"] = pick(["净利润增长率"])
    out["roe_ttm"] = pick(["净资产收益率"])
    out["debt_ratio"] = None if is_financial else pick(["资产负债率"])
    out["eps"] = pick(["摊薄每股收益"]) or pick(["基本每股收益"])
    out["fcf_per_share"] = None if is_financial else pick(["每股经营性现金流"])
    return out


def evaluate_stock(
    item: dict[str, Any],
    sector_rule: dict[str, Any],
    redlines: dict[str, Any],
    china_10y: float,
) -> dict[str, Any]:
    """执行数据校验、目标买入价反推、基本面排雷与四档买点判定。"""
    anomalies: list[str] = []
    warnings: list[str] = []

    price = item.get("price")
    pe = item.get("pe_ttm")
    pb = item.get("pb_mrq")
    dps = item.get("dps_ttm")

    # 1. 数据异常校验（修复原图中国移动 PB=35.39 / 分众传媒 PB=0.12 / 四川路桥 0% 问题）
    if pb is not None and (pb <= redlines["pb_anomaly_low"] or pb >= redlines["pb_anomaly_high"]):
        anomalies.append(f"PB={pb:.2f} 触发异常阈值，已标记核验")
    if dps is not None and dps == 0:
        anomalies.append("近12个月分红为0，请复核是否暂停分红或接口漏值")

    # 2. TTM 股息率 & 动态预期股息率
    dy_ttm = round(dps / price * 100.0, 2) if (dps is not None and price and price > 0) else item.get("dy_ttm_lg")
    item["dy_ttm"] = dy_ttm

    profit_yoy = item.get("profit_yoy")
    expected_dps = dps
    if dps is not None and profit_yoy is not None and profit_yoy < -5.0:
        # 业绩下滑时保守下调预期分红（下限保留50%）
        adj = max(0.5, 1.0 + profit_yoy / 100.0)
        expected_dps = round(dps * adj, 4)
    forward_dy = (
        round(expected_dps / price * 100.0, 2)
        if (expected_dps is not None and price and price > 0)
        else dy_ttm
    )
    item["expected_dps"] = expected_dps
    item["forward_dy"] = forward_dy
    item["bond_spread"] = round(forward_dy - china_10y, 2) if forward_dy is not None else None

    # 3. 分红率与现金流覆盖率
    eps = item.get("eps")
    payout_ratio = round(dps / eps * 100.0, 1) if (dps is not None and eps and eps > 0) else None
    item["payout_ratio"] = payout_ratio

    fcf_ps = item.get("fcf_per_share")
    fcf_coverage = round(fcf_ps / dps, 2) if (not item["is_financial"] and fcf_ps is not None and dps and dps > 0) else None
    item["fcf_coverage"] = fcf_coverage

    # 4. 目标买入价与距买点空间
    strong_dy = float(sector_rule["strong_dy"])
    batch_dy = float(sector_rule["batch_dy"])
    low_dy = float(sector_rule["low_dy"])

    target_buy_price = round(expected_dps / (strong_dy / 100.0), 2) if (expected_dps and strong_dy > 0) else None
    distance_pct = (
        round((price - target_buy_price) / price * 100.0, 2)
        if (price and target_buy_price and price > 0)
        else None
    )
    item["target_buy_price"] = target_buy_price
    item["distance_to_buy_pct"] = distance_pct  # <= 0 表示现价已低于或等于目标买入价

    # 5. 基本面一票否决排雷
    if profit_yoy is not None and profit_yoy < redlines["max_profit_drop_yoy"]:
        warnings.append(f"最新季报净利润同比 {profit_yoy:+.1f}%（低于 {redlines['max_profit_drop_yoy']}% 红线）")
    if (
        not item["is_financial"]
        and payout_ratio is not None
        and payout_ratio > redlines["max_payout_ratio_non_fin"]
        and (fcf_coverage is None or fcf_coverage < redlines["min_fcf_coverage"])
    ):
        warnings.append(f"分红率 {payout_ratio:.0f}% 偏高且现金流覆盖不足")
    if item.get("cyclical"):
        warnings.append("强周期航运标的，历史高股息波动极大")

    item["anomalies"] = anomalies
    item["warnings"] = warnings

    # 6. 四档买点信号判定
    anchor = sector_rule.get("val_anchor", "PE")
    val_pct = item.get("pb_5y_pct") if anchor == "PB" else item.get("pe_5y_pct")
    dy_pct = item.get("dy_5y_pct")

    if len([w for w in warnings if "强周期" not in w]) > 0:
        signal = "风险警示"
    elif forward_dy is None or forward_dy < low_dy:
        signal = "股息率偏低"
    elif (
        forward_dy >= strong_dy
        and (val_pct is None or val_pct <= sector_rule["max_val_pct"] + 15)
        and (dy_pct is None or dy_pct >= 65)
    ):
        signal = "建议买入"
    elif (
        forward_dy >= batch_dy
        or (distance_pct is not None and distance_pct <= 5.0)
        or (dy_pct is not None and dy_pct >= 60 and forward_dy >= low_dy)
    ):
        signal = "可分批买入"
    elif val_pct is not None and val_pct >= 80:
        signal = "谨慎追高"
    else:
        signal = "持有观望"

    item["signal"] = signal
    return item


def send_email_alerts(payload: dict[str, Any], prev_payload: dict[str, Any] | None, config: dict[str, Any], force_test: bool = False):
    smtp_host = os.getenv("SMTP_HOST", "").strip()
    smtp_port = int(os.getenv("SMTP_PORT", "465").strip() or "465")
    smtp_user = os.getenv("SMTP_USER", "").strip()
    smtp_pass = os.getenv("SMTP_PASS", "").strip()
    alert_to = os.getenv("ALERT_TO", "").strip()
    site_url = os.getenv("SITE_URL", "").strip()

    if not all([smtp_host, smtp_user, smtp_pass, alert_to]):
        log.info("未配置完整 SMTP Secrets（SMTP_HOST/USER/PASS/ALERT_TO），跳过邮件发送。")
        return

    rules = config["alert_rules"]
    prev_signals = {}
    if prev_payload and "stocks" in prev_payload:
        prev_signals = {s["code"]: s.get("signal") for s in prev_payload["stocks"]}

    triggered: list[dict[str, Any]] = []
    for s in payload["stocks"]:
        if s.get("signal") != "建议买入":
            continue
        is_new = prev_signals.get(s["code"]) != "建议买入"
        big_drop = (s.get("chg_pct") or 0.0) <= rules.get("trigger_on_strong_buy_drop_pct", -2.0)
        if force_test or (rules.get("trigger_on_new_strong_buy", True) and is_new) or big_drop:
            s_copy = dict(s)
            s_copy["trigger_reason"] = "新进入强买点" if is_new else f"强买点再跌 {s.get('chg_pct'):+.2f}%"
            triggered.append(s_copy)

    today = dt.date.today()
    is_friday = today.weekday() == 4 and rules.get("friday_weekly_summary", True)

    if not triggered and not is_friday and not force_test:
        log.info("今日无新增强买点且非周五汇总日，不发送打扰邮件。")
        return

    if triggered:
        names = "、".join(x["name"] for x in triggered[:4])
        subject = f"[A股股息雷达] {payload['updated_date']}：{len(triggered)} 只触发强买点（{names}）"
        rows_html = "".join(
            f"""
            <tr>
              <td style="padding:8px;border-bottom:1px solid #eee;"><b>{s['name']}</b> ({s['code']})<br><span style="color:#777;font-size:12px;">{s['sector']}</span></td>
              <td style="padding:8px;border-bottom:1px solid #eee;text-align:right;">{s.get('price', '-')}</td>
              <td style="padding:8px;border-bottom:1px solid #eee;text-align:right;color:#b91c1c;font-weight:700;">{s.get('forward_dy', '-')}%</td>
              <td style="padding:8px;border-bottom:1px solid #eee;text-align:right;">{s.get('target_buy_price', '-')}</td>
              <td style="padding:8px;border-bottom:1px solid #eee;text-align:center;color:#047857;">{s.get('trigger_reason', '')}</td>
            </tr>
            """
            for s in triggered
        )
        intro = f"今日（{payload['updated_date']}）共有 <b>{len(triggered)}</b> 只观察池股票触发强买点提醒（10年期国债基准：{payload['china_10y_yield']}%）："
    else:
        top_n = sorted(
            [s for s in payload["stocks"] if s.get("distance_to_buy_pct") is not None],
            key=lambda x: x["distance_to_buy_pct"],
        )[: rules.get("weekly_top_n", 5)]
        subject = f"[A股股息雷达·周五简报] {payload['updated_date']} 距买点最近的 Top {len(top_n)} 标的"
        rows_html = "".join(
            f"""
            <tr>
              <td style="padding:8px;border-bottom:1px solid #eee;"><b>{s['name']}</b> ({s['code']})</td>
              <td style="padding:8px;border-bottom:1px solid #eee;text-align:right;">{s.get('price', '-')}</td>
              <td style="padding:8px;border-bottom:1px solid #eee;text-align:right;color:#b91c1c;font-weight:700;">{s.get('forward_dy', '-')}%</td>
              <td style="padding:8px;border-bottom:1px solid #eee;text-align:right;">{s.get('target_buy_price', '-')}</td>
              <td style="padding:8px;border-bottom:1px solid #eee;text-align:center;">{s.get('signal', '')}</td>
            </tr>
            """
            for s in top_n
        )
        intro = f"本周五收盘简报（{payload['updated_date']}），以下为当前距离强买点最近的 {len(top_n)} 只标的："

    link_html = f'<p style="margin-top:16px;"><a href="{site_url}" style="display:inline-block;padding:10px 18px;background:#1c1917;color:#fff;text-decoration:none;border-radius:6px;">打开每日股息看板</a></p>' if site_url else ""
    html_body = f"""
    <div style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;max-width:680px;margin:0 auto;color:#1c1917;">
      <h2 style="margin-bottom:6px;">我的 A 股高股息观察池 · 买点提醒</h2>
      <p style="color:#57534e;font-size:14px;">{intro}</p>
      <table style="width:100%;border-collapse:collapse;font-size:14px;margin-top:12px;">
        <thead>
          <tr style="background:#f5f2eb;color:#44403c;">
            <th style="padding:8px;text-align:left;">股票</th>
            <th style="padding:8px;text-align:right;">现价</th>
            <th style="padding:8px;text-align:right;">预期股息率</th>
            <th style="padding:8px;text-align:right;">目标买价</th>
            <th style="padding:8px;text-align:center;">触发/状态</th>
          </tr>
        </thead>
        <tbody>{rows_html}</tbody>
      </table>
      {link_html}
      <p style="margin-top:20px;font-size:12px;color:#a8a29e;">仅为个人数据自动跟踪记录，不构成投资建议。历史分红不代表未来分红水平。</p>
    </div>
    """

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = smtp_user
    msg["To"] = alert_to
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    recipients = [x.strip() for x in alert_to.split(",") if x.strip()]
    try:
        if smtp_port == 465:
            with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=20) as server:
                server.login(smtp_user, smtp_pass)
                server.sendmail(smtp_user, recipients, msg.as_string())
        else:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as server:
                server.starttls()
                server.login(smtp_user, smtp_pass)
                server.sendmail(smtp_user, recipients, msg.as_string())
        log.info("提醒邮件发送成功 -> %s", alert_to)
    except Exception as e:
        log.error("发送提醒邮件失败: %s", e)


def main():
    parser = argparse.ArgumentParser(description="更新A股高股息观察池数据并发送买点提醒")
    parser.add_argument("--dry-run", action="store_true", help="仅测试拉取与计算，不发邮件")
    parser.add_argument("--test-email", action="store_true", help="强制发送一封测试提醒邮件")
    args = parser.parse_args()

    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    stocks_cfg = config["stocks"]
    sector_rules = config["sector_rules"]
    redlines = config["redlines"]

    today = dt.date.today()
    now_str = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")

    # 读取上一次数据作为历史比对基准
    prev_payload = None
    if LATEST_JSON.exists():
        try:
            prev_payload = json.loads(LATEST_JSON.read_text(encoding="utf-8"))
        except Exception:
            prev_payload = None

    china_10y = fetch_china_10y_yield(config["meta"]["default_china_10y_yield"])
    codes = {s["code"] for s in stocks_cfg}
    spot_map = fetch_spot_snapshot(codes)

    results: list[dict[str, Any]] = []
    for idx, sc in enumerate(stocks_cfg, 1):
        code = sc["code"]
        name = sc["name"]
        sector = sc["sector"]
        log.info("[%d/%d] 正在处理 %s (%s)...", idx, len(stocks_cfg), name, code)

        spot = spot_map.get(code, {})
        val5y = fetch_5y_valuation_and_dy(code)
        div_info = fetch_dividend_details(code, today)
        fin_info = fetch_financial_health(code, sc["is_financial"])

        # 优先使用东方财富官方 PE/PB，若缺失则回退乐咕乐咕口径
        pe_ttm = spot.get("pe_ttm") if spot.get("pe_ttm") is not None else val5y.get("pe_ttm_lg")
        pb_mrq = spot.get("pb_mrq") if spot.get("pb_mrq") is not None else val5y.get("pb_lg")

        item = {
            "code": code,
            "name": name,
            "sector": sector,
            "is_financial": sc["is_financial"],
            "cyclical": sc.get("cyclical", False),
            "price": spot.get("price"),
            "chg_pct": spot.get("chg_pct"),
            "pe_ttm": round(pe_ttm, 2) if pe_ttm is not None else None,
            "pe_5y_pct": val5y.get("pe_5y_pct"),
            "pb_mrq": round(pb_mrq, 2) if pb_mrq is not None else None,
            "pb_5y_pct": val5y.get("pb_5y_pct"),
            "dy_ttm_lg": val5y.get("dy_ttm_lg"),
            "dy_5y_pct": val5y.get("dy_5y_pct"),
            "dy_history_5y": val5y.get("dy_history_5y", []),
            "dps_ttm": div_info.get("dps_ttm"),
            "continuous_years": div_info.get("continuous_years"),
            "div_freq": div_info.get("div_freq"),
            "last_ex_date": div_info.get("last_ex_date"),
            "recent_dividends": div_info.get("recent_dividends", []),
            "profit_yoy": fin_info.get("profit_yoy"),
            "roe_ttm": fin_info.get("roe_ttm"),
            "debt_ratio": fin_info.get("debt_ratio"),
            "eps": fin_info.get("eps"),
            "fcf_per_share": fin_info.get("fcf_per_share"),
            "report_period": fin_info.get("report_period"),
        }

        evaluated = evaluate_stock(item, sector_rules[sector], redlines, china_10y)
        results.append(evaluated)
        time.sleep(0.35)  # 礼貌限速，避免触发接口频率限制

    # 保存前备份旧数据
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if prev_payload is not None:
        PREV_JSON.write_text(json.dumps(prev_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    payload = {
        "updated_at": now_str,
        "updated_date": today.strftime("%Y-%m-%d"),
        "data_source": "东方财富 / 乐咕乐咕 / 新浪分红 (AKShare)",
        "china_10y_yield": china_10y,
        "sector_rules": sector_rules,
        "stocks": results,
    }
    LATEST_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info("已写入最新数据 -> %s（共 %d 只）", LATEST_JSON, len(results))

    if not args.dry_run:
        send_email_alerts(payload, prev_payload, config, force_test=args.test_email)


if __name__ == "__main__":
    main()
