"""新浪财经免费开放接口适配服务 —— 为 Tick Stock Panel 提供 financial 五表。

为什么单独做一个服务：
  TSP 的 financial 契约要求「批量符号 + 五张表」，而新浪是「单股 + 单一报表」，
  且返回的是 item_field 拼音缩写，需要语义映射成 TSP 的 canonical 列。

上游（全部免 API Key，实测 2026-12 可用）：
  https://quotes.sina.cn/cn/api/openapi.php/CompanyFinanceService.getFinanceReport2022
    ?paperCode=sh600519&source=gjzb|lrb|fzb|llb&type=0&page=1&num=N
  source 与 TSP 五表的对应：
    gjzb 关键指标      -> metrics
    lrb  利润表        -> income
    fzb  资产负债表    -> balance_sheet
    llb  现金流量表    -> cash_flow
    （shares 股本：新浪无免费接口，返回空，TSP 会回退维表最新股本）

启动：
  backend\\.venv\\Scripts\\python.exe tools\\sina-source\\sina_source.py
  默认监听 127.0.0.1:3022

单位口径（已对齐 TSP）：
  金额 = 元；百分比 = 百分点（33.5 表示 33.5%），新浪原生即此口径，无需换算。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Iterable

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

LOG = logging.getLogger("sina-source")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

APP_PORT = int(os.environ.get("SINA_SOURCE_PORT", "3022"))
UPSTREAM = (
    "https://quotes.sina.cn/cn/api/openapi.php/"
    "CompanyFinanceService.getFinanceReport2022"
)
MAX_WORKERS = int(os.environ.get("SINA_SOURCE_WORKERS", "5"))
# 每只股票取最近多少期（40 期约等于 10 年，足够回测；调大可到 200 取全部历史）
PERIODS = int(os.environ.get("SINA_SOURCE_PERIODS", "40"))
MIN_GAP = float(os.environ.get("SINA_SOURCE_MIN_GAP", "0.12"))
RETRY = 3

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Referer": "https://finance.sina.com.cn",
}

# TSP table -> 新浪 source
TABLE_SOURCE = {
    "metrics": "gjzb",
    "income": "lrb",
    "balance_sheet": "fzb",
    "cash_flow": "llb",
}

# ---------------------------------------------------------------- 字段映射
# 外部字段(item_field) -> TSP canonical 列。
# 注意：新浪同一字段在不同行业可能不同名（银行股营业成本是 BIZEXPE，一般行业是 BIZCOST），
# 因此同一个 canonical 列允许有多个候选项，按顺序取第一个非空值。

# metrics 核心指标（百分比列新浪原生即百分点）
MAP_METRICS = {
    "eps_basic": ["EPSBASIC"],
    "eps_diluted": ["EPSFULLDILUTED", "EPSDILUTEDNEWP"],
    "bps": ["NAPS"],
    "ocfps": ["OPNCFPS"],
    "roe": ["ROEWEIGHTED", "ROEAVG"],
    "roe_diluted": ["ROEDILUTED"],
    "roa": ["ROA", "NPTOAVGTA"],
    "gross_margin": ["SGPMARGIN"],
    "net_margin": ["SNPMARGINCONMS"],
    "debt_to_asset_ratio": ["ASSLIABRT"],
    "revenue_yoy": ["TAGRT"],
    "net_income_yoy": ["NPGRT"],
    "operating_cash_to_revenue": ["OPNCFTOSI", "OPNCFTOOPTI"],
    "inventory_turnover": ["INVTURNRT"],
}

# income 利润表（单位元）
MAP_INCOME = {
    "revenue": ["BIZINCO", "TOTBIZINCO"],
    "operating_cost": ["BIZCOST", "BIZEXPE"],
    "operating_profit": ["PERPROFIT"],
    "selling_expense": ["SALESEXPE"],
    "admin_expense": ["MANAEXPE", "BIZADMINEXPEN"],
    "rd_expense": ["DEVEEXPE"],
    "financial_expense": ["FINEXPE"],
    "non_operating_income": ["NONOREVE", "NONBUSIINCO"],
    "non_operating_expense": ["NONOEXPE"],
    "total_profit": ["TOTPROFIT"],
    "income_tax": ["INCOTAXEXPE", "INCOTAX"],
    "net_income": ["NETPROFIT", "CONOPERNPROFIT"],
    "net_income_attributable": ["PARENETP", "NETPARECOMPPROF"],
    "basic_eps": ["EPSBASIC"],
    "diluted_eps": ["EPSFULLDILUTED"],
}

# balance_sheet 资产负债表（单位元）
MAP_BALANCE = {
    "total_assets": ["TOTASSET"],
    "total_current_assets": ["TOTCURRASSET"],
    "total_non_current_assets": ["TOTALNONCASSETS"],
    "cash_and_equivalents": ["CURFDS", "CASHANDDEPOCENB"],
    "accounts_receivable": ["ACCORECE", "NOTESACCORECE"],
    "inventory": ["INVE"],
    "fixed_assets": ["FIXEDASSECLEATOT", "FIXEDASSENET"],
    "intangible_assets": ["INTAASSET"],
    "goodwill": ["GOODWILL"],
    "total_liabilities": ["TOTLIAB"],
    "total_current_liabilities": ["TOTALCURRLIAB"],
    "total_non_current_liabilities": ["TOTALNONCLIAB"],
    "short_term_borrowing": ["SHORTTERMBORR"],
    "long_term_borrowing": ["LONGBORR", "LONGTERMBORR"],
    "accounts_payable": ["ACCOPAYA", "NOTESACCOPAYA"],
    "total_equity": ["RIGHAGGR", "TOTSHAREQUI"],
    "equity_attributable": ["PARESHARRIGH"],
    "retained_earnings": ["UNDIPROF"],
    "minority_interest": ["MINYSHARRIGH"],
}

# cash_flow 现金流量表（单位元）
MAP_CASHFLOW = {
    "net_operating_cash_flow": ["MANANETR"],
    "net_investing_cash_flow": ["INVNETCASHFLOW"],
    "net_financing_cash_flow": ["FINNETCFLOW"],
    "capex": ["ACQUASSETCASH"],
    "net_cash_change": ["CASHNETR"],
}

TABLE_MAP = {
    "metrics": MAP_METRICS,
    "income": MAP_INCOME,
    "balance_sheet": MAP_BALANCE,
    "cash_flow": MAP_CASHFLOW,
}

_client = httpx.Client(headers=HEADERS, timeout=40.0, follow_redirects=True)
_gap_lock = threading.Lock()
_last_call = [0.0]


def to_sina(symbol: str) -> str:
    """600519.SH -> sh600519；000001.SZ -> sz000001。"""
    s = symbol.strip()
    if "." in s:
        code, market = s.split(".", 1)
        return market.lower() + code
    if s[:2].lower() in ("sh", "sz", "bj"):
        return s.lower()
    # 无后缀时按首位推断
    return ("sh" if s.startswith(("6", "5", "9")) else "sz") + s


def from_sina(code: str) -> str:
    """sh600519 -> 600519.SH。"""
    c = code.strip().lower()
    if c[:2] in ("sh", "sz", "bj"):
        return f"{c[2:]}.{c[:2].upper()}"
    return c


def _num(value: Any) -> float | None:
    if value is None:
        return None
    s = str(value).strip()
    if s in ("", "None", "null", "--", "-"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _fmt_date(raw: str) -> str | None:
    """20260930 -> 2026-09-30。"""
    s = str(raw).strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return None


def _throttle() -> None:
    with _gap_lock:
        now = time.time()
        wait = MIN_GAP - (now - _last_call[0])
        if wait > 0:
            time.sleep(wait)
        _last_call[0] = time.time()


def _fetch(sina_code: str, source: str) -> dict[str, Any] | None:
    """拉单股单表全部报告期，返回 {报告期: block}。失败重试后返回 None。"""
    params = {
        "paperCode": sina_code,
        "source": source,
        "type": "0",
        "page": "1",
        "num": str(PERIODS),
    }
    for attempt in range(RETRY):
        _throttle()
        try:
            resp = _client.get(UPSTREAM, params=params)
            resp.raise_for_status()
            payload = resp.json()
            data = (payload.get("result") or {}).get("data") or {}
            reports = data.get("report_list")
            if isinstance(reports, dict):
                return reports
            if isinstance(reports, list):
                merged: dict[str, Any] = {}
                for item in reports:
                    if isinstance(item, dict):
                        merged.update(item)
                return merged
            return {}
        except Exception as exc:  # noqa: BLE001
            LOG.warning("fetch %s %s attempt %d failed: %s", sina_code, source, attempt + 1, exc)
            time.sleep(0.4 * (attempt + 1))
    return None


def _build_rows(symbol: str, reports: dict[str, Any], table: str) -> list[dict[str, Any]]:
    field_map = TABLE_MAP[table]
    rows: list[dict[str, Any]] = []
    for period, block in reports.items():
        if not isinstance(block, dict):
            continue
        period_end = _fmt_date(period)
        if not period_end:
            continue
        announce = _fmt_date(block.get("publish_date") or "")
        # 同一 item_field 可能在大类下重复出现，先到先得
        raw: dict[str, float] = {}
        for item in block.get("data") or []:
            # 不要按 item_display=="大类" 过滤：新浪把「营业利润」「利润总额」
            # 这类有值的字段也误标成大类。真正的分组标题行 item_field 为空，靠它排除即可。
            fld = (item.get("item_field") or "").strip()
            if not fld or fld in raw:
                continue
            val = _num(item.get("item_value"))
            if val is not None:
                raw[fld] = val
        row: dict[str, Any] = {"symbol": symbol, "period_end": period_end}
        if announce:
            row["announce_date"] = announce
        for col, candidates in field_map.items():
            for cand in candidates:
                if cand in raw:
                    row[col] = raw[cand]
                    break
        # 只有 symbol/period_end 的行没有信息量，丢弃
        if len(row) > 2:
            rows.append(row)
    rows.sort(key=lambda r: r["period_end"])
    return rows


def _job(symbol: str, table: str) -> list[dict[str, Any]]:
    source = TABLE_SOURCE.get(table)
    if not source:
        return []
    reports = _fetch(to_sina(symbol), source)
    if not reports:
        return []
    return _build_rows(symbol, reports, table)


app = FastAPI(title="Sina Finance Free Source", version="1.0.0")


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "ok": True,
        "service": "sina-source",
        "tables": list(TABLE_SOURCE.keys()) + ["shares(empty)"],
        "periods": PERIODS,
        "workers": MAX_WORKERS,
    }


@app.post("/financial")
async def financial(request: Request) -> JSONResponse:
    body = await request.json()
    symbols: Iterable[str] = body.get("symbols") or []
    table = (body.get("table") or "metrics").strip()
    if isinstance(symbols, str):
        symbols = [s for s in symbols.split(",") if s.strip()]
    symbols = [str(s).strip() for s in symbols if str(s).strip()]

    if table == "shares":
        # 新浪无免费股本接口，返回空让 TSP 回退维表
        return JSONResponse({"data": []})
    if table not in TABLE_SOURCE:
        return JSONResponse(
            {"data": [], "error": f"unsupported table: {table}"}, status_code=400
        )
    if not symbols:
        return JSONResponse({"data": []})

    rows: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        for part in pool.map(lambda s: _job(s, table), symbols):
            rows.extend(part)

    LOG.info("financial table=%s symbols=%d rows=%d", table, len(symbols), len(rows))
    return JSONResponse({"data": rows})


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=APP_PORT, log_level="info")
