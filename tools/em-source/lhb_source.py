r"""东方财富 → Tick Stock Panel 龙虎榜适配服务（复盘页三榜）。

背景
----
复盘页龙虎榜原本只走 fuyao（同花顺特色数据）。腾讯无公开龙虎榜接口，
新浪 vLHBData 只给「区间累计统计」（缺涨跌幅 / 当日榜与3日榜区分 / 机构细分 /
营业部席位明细），填不满前端契约。东方财富 datacenter-web 公开接口三张报表
正好一一对应，且免费、无需 key：

  all       RPT_DAILYBILLBOARD_DETAILSNEW   每日龙虎榜个股明细
  org       RPT_ORGANIZATION_TRADE_DETAILS  机构专用席位汇总
  hot_money RPT_BILLBOARD_DAILYDETAILSBUY / ...SELL  营业部逐笔买卖
            （按营业部名聚合为席位 + 关联个股明细）

对外契约与 fuyao provider.dragon_tiger 完全一致：
  {trade_date, count, stock_count, stock_items[], hot_money_items[]}

单位换算（对齐 fuyao / 前端）
----------------------------
  change     东财 CHANGE_RATE 是百分数(10.01) → /100 得小数(0.1001)
  net_rate   东财 DEAL_NET_RATIO 同上 → /100
  net_value / buy_value / sell_value   已是元，直接用
  range_days EXPLANATION 含「连续三个交易日」→ 3，否则 1

运行
----
  backend\.venv\Scripts\python.exe tools\em-source\lhb_source.py
  默认监听 127.0.0.1:3024
"""
from __future__ import annotations

import logging
import os
from datetime import date as date_cls
from datetime import timedelta
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request

LOG = logging.getLogger("lhb_source")
logging.basicConfig(
    level=os.environ.get("LHB_SOURCE_LOG_LEVEL", "INFO"),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

PORT = int(os.environ.get("LHB_SOURCE_PORT", "3024"))
EM_BASE = "https://datacenter-web.eastmoney.com/api/data/v1/get"
EM_HEADERS = {
    "Referer": "https://data.eastmoney.com/",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
}
PAGE_SIZE = 500
MAX_PAGES = 20
# 机构专用席位归机构榜，不进游资榜
EXCLUDED_SEATS = {"机构专用"}

app = FastAPI(title="tsp-eastmoney-lhb")
_client = httpx.Client(timeout=30.0, headers=EM_HEADERS, follow_redirects=True)

_BOARDS = ("all", "org", "hot_money")


class LhbError(RuntimeError):
    """上游无数据 / 请求失败。调用方据此回退上一交易日。"""


# ---------------------------------------------------------------- 上游取数


def _em_fetch(report: str, iso: str, page: int = 1) -> dict[str, Any]:
    params = {
        "reportName": report,
        "columns": "ALL",
        "filter": f"(TRADE_DATE='{iso}')",
        "pageNumber": str(page),
        "pageSize": str(PAGE_SIZE),
        "source": "WEB",
        "client": "WEB",
    }
    try:
        r = _client.get(EM_BASE, params=params)
        r.raise_for_status()
        payload = r.json()
    except Exception as exc:  # noqa: BLE001
        raise LhbError(f"东财请求失败 {report}: {exc}") from exc
    if not payload.get("success") and payload.get("result") is None:
        raise LhbError(f"东财返回异常 {report}: {payload.get('message')}")
    return payload.get("result") or {}


def _em_all_rows(report: str, iso: str) -> list[dict[str, Any]]:
    """按 count 翻页取全量（pageSize=500，正常一日 1~2 页）。"""
    rows: list[dict[str, Any]] = []
    total = None
    for page in range(1, MAX_PAGES + 1):
        result = _em_fetch(report, iso, page)
        batch = result.get("data") or []
        if total is None:
            total = result.get("count")
        rows.extend(batch)
        if not batch or (total is not None and len(rows) >= int(total)):
            break
    return rows


def _num(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _pct(value: Any) -> float | None:
    """东财百分数 → 小数；缺失返回 None（前端按 null 兜底）。"""
    if value is None or value == "":
        return None
    try:
        return float(value) / 100.0
    except (TypeError, ValueError):
        return None


def _opt_num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _range_days(explanation: Any) -> int:
    """「连续三个交易日内…」= 3日榜，其余按当日榜。"""
    return 3 if explanation and "连续三个交易日" in str(explanation) else 1


def _split_thscode(secucode: Any, security_code: Any) -> tuple[str | None, str | None]:
    """东财 SECUCODE=000158.SZ 直接可用；缺失时退回 ticker（上层会推导）。"""
    code = str(secucode).strip() if secucode else ""
    ticker = str(security_code).strip() if security_code else ""
    return (code or None), (ticker or None)


# ---------------------------------------------------------------- 三榜构造


def _build_all(rows: list[dict[str, Any]]) -> tuple[list[dict], dict[str, dict]]:
    """个股榜。同股同 range_days 多行（不同上榜原因）合并 → 保留净额绝对值最大那条。

    前端 row key 是 `${thscode}-${range_days}`，不合并会撞 key。
    """
    picked: dict[tuple[str, int], dict] = {}
    for r in rows:
        thscode, ticker = _split_thscode(r.get("SECUCODE"), r.get("SECURITY_CODE"))
        if not thscode and not ticker:
            continue
        rd = _range_days(r.get("EXPLANATION"))
        item = {
            "thscode": thscode,
            "ticker": ticker,
            "name": r.get("SECURITY_NAME_ABBR"),
            "change": _pct(r.get("CHANGE_RATE")),
            "net_value": _opt_num(r.get("BILLBOARD_NET_AMT")),
            "net_rate": _pct(r.get("DEAL_NET_RATIO")),
            "buy_value": _opt_num(r.get("BILLBOARD_BUY_AMT")),
            "sell_value": _opt_num(r.get("BILLBOARD_SELL_AMT")),
            "range_days": rd,
        }
        key = (thscode or ticker or "", rd)
        prev = picked.get(key)
        if prev is None or abs(_num(item["net_value"])) > abs(_num(prev["net_value"])):
            picked[key] = item
    items = sorted(picked.values(), key=lambda x: abs(_num(x["net_value"])), reverse=True)
    by_code = {(i["thscode"] or i["ticker"]): i for i in items}
    return items, by_code


def _build_org(rows: list[dict[str, Any]], all_by_code: dict[str, dict]) -> list[dict]:
    """机构榜。机构表没有龙虎榜总净额，用个股榜同代码行补齐 net_value 等。"""
    picked: dict[tuple[str, int], dict] = {}
    for r in rows:
        thscode, ticker = _split_thscode(r.get("SECUCODE"), r.get("SECURITY_CODE"))
        if not thscode and not ticker:
            continue
        rd = _range_days(r.get("EXPLANATION"))
        base = all_by_code.get(thscode or ticker or "", {})
        item = {
            "thscode": thscode,
            "ticker": ticker,
            "name": r.get("SECURITY_NAME_ABBR"),
            "change": _pct(r.get("CHANGE_RATE")),
            "net_value": base.get("net_value"),
            "net_rate": base.get("net_rate"),
            "buy_value": base.get("buy_value"),
            "sell_value": base.get("sell_value"),
            "range_days": rd,
            "org_net_value": _opt_num(r.get("NET_BUY_AMT")),
            "org_net_rate": _pct(r.get("RATIO")),
            "org_buy_num": _opt_num(r.get("BUY_TIMES")),
            "org_sell_num": _opt_num(r.get("SELL_TIMES")),
        }
        key = (thscode or ticker or "", rd)
        prev = picked.get(key)
        if prev is None or abs(_num(item["org_net_value"])) > abs(_num(prev["org_net_value"])):
            picked[key] = item
    return sorted(
        picked.values(), key=lambda x: abs(_num(x["org_net_value"])), reverse=True
    )


def _build_hot_money(
    buy_rows: list[dict[str, Any]],
    sell_rows: list[dict[str, Any]],
    all_by_code: dict[str, dict],
) -> list[dict]:
    """营业部逐笔 → 席位聚合。buying = 该席位当日净买入合计（买入-卖出）。

    去重（实测 2026-12-02）:
      - BUY / SELL 两张表对同一条「席位×股票×榜单类型×上榜原因」记录是重复的
        （同一键的 BUY/SELL/NET 完全一致，当日跨表重复约 120 条），直接累加会翻倍
      - 剔除「机构专用」(席位代码恒为 0, 多个机构席位同名) 后，表内记录已严格唯一；
        机构数据走独立的 org 榜，所以这里排除它
      - 同一股票在当日榜与 3 日榜是两条记录（CHANGE_TYPE / EXPLANATION 不同），
        分别聚合到不同 range_days 的行，前端按行分别展示
    """
    seats: dict[str, dict] = {}
    seen: set[tuple] = set()

    for r in list(buy_rows) + list(sell_rows):
        seat = str(r.get("OPERATEDEPT_NAME") or "").strip()
        if not seat or seat in EXCLUDED_SEATS:
            continue
        thscode, ticker = _split_thscode(r.get("SECUCODE"), r.get("SECURITY_CODE"))
        code = thscode or ticker or ""
        if not code:
            continue
        explanation = str(r.get("EXPLANATION") or "")
        dedup_key = (code, seat, str(r.get("CHANGE_TYPE") or ""), explanation)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        rd = _range_days(explanation)
        amount = _num(r.get("BUY")) - _num(r.get("SELL"))

        entry = seats.setdefault(seat, {"name": seat, "buying": 0.0, "rows": {}})
        entry["buying"] += amount

        row_key = (code, rd)
        row = entry["rows"].get(row_key)
        if row is None:
            base = all_by_code.get(code, {})
            change = _pct(r.get("CHANGE_RATE"))
            row = {
                "thscode": thscode,
                "ticker": ticker,
                "name": base.get("name") or r.get("SECURITY_NAME_ABBR"),
                "change": change if change is not None else base.get("change"),
                "net_value": 0.0,
                "hot_money_net_value": 0.0,
                "hot_money_item_net_value": 0.0,
                "range_days": rd,
            }
            entry["rows"][row_key] = row
        row["net_value"] = round(_num(row["net_value"]) + amount, 2)
        row["hot_money_net_value"] = row["net_value"]
        row["hot_money_item_net_value"] = row["net_value"]

    out: list[dict] = []
    for seat in seats.values():
        rows = sorted(seat["rows"].values(), key=lambda x: abs(_num(x["net_value"])), reverse=True)
        out.append({"name": seat["name"], "buying": round(seat["buying"], 2), "rows": rows})
    out.sort(key=lambda x: _num(x["buying"]), reverse=True)
    return out


# ---------------------------------------------------------------- 服务


def _normalize_date(raw: Any) -> str | None:
    text = str(raw or "").strip()
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        return text
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return None


def _latest_available(start: date_cls, lookback: int = 10) -> str:
    """从 start 往前找第一个有龙虎榜的交易日（含 start）。"""
    for i in range(lookback):
        iso = (start - timedelta(days=i)).isoformat()
        result = _em_fetch("RPT_DAILYBILLBOARD_DETAILSNEW", iso, 1)
        if result.get("data"):
            return iso
    raise LhbError(f"{start.isoformat()} 前 {lookback} 天均无龙虎榜数据")


def build_board(board_type: str, iso: str) -> dict:
    if board_type == "hot_money":
        buy_rows = _em_all_rows("RPT_BILLBOARD_DAILYDETAILSBUY", iso)
        sell_rows = _em_all_rows("RPT_BILLBOARD_DAILYDETAILSSELL", iso)
        if not buy_rows and not sell_rows:
            raise LhbError(f"{iso} 无营业部数据")
        _, all_by_code = _build_all(_em_all_rows("RPT_DAILYBILLBOARD_DETAILSNEW", iso))
        items = _build_hot_money(buy_rows, sell_rows, all_by_code)
        return {
            "trade_date": iso,
            "count": len(items),
            "stock_count": len({r["thscode"] for s in items for r in s["rows"] if r["thscode"]}),
            "stock_items": [],
            "hot_money_items": items,
        }

    all_rows = _em_all_rows("RPT_DAILYBILLBOARD_DETAILSNEW", iso)
    if not all_rows:
        raise LhbError(f"{iso} 无龙虎榜数据")
    all_items, all_by_code = _build_all(all_rows)

    if board_type == "all":
        return {
            "trade_date": iso,
            "count": len(all_items),
            "stock_count": len({i["thscode"] or i["ticker"] for i in all_items}),
            "stock_items": all_items,
            "hot_money_items": [],
        }

    if board_type == "org":
        org_rows = _em_all_rows("RPT_ORGANIZATION_TRADE_DETAILS", iso)
        items = _build_org(org_rows, all_by_code)
        return {
            "trade_date": iso,
            "count": len(items),
            "stock_count": len({i["thscode"] or i["ticker"] for i in items}),
            "stock_items": items,
            "hot_money_items": [],
        }

    raise LhbError(f"未知 board_type: {board_type}")


async def _params(request: Request) -> dict[str, Any]:
    if request.method != "POST":
        return dict(request.query_params)
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


@app.get("/dragon_tiger")
@app.post("/dragon_tiger")
async def dragon_tiger(request: Request) -> dict[str, Any]:
    req = await _params(request)
    board_type = str(req.get("board_type") or "all").strip()
    if board_type not in _BOARDS:
        raise HTTPException(status_code=400, detail=f"board_type 需为 {_BOARDS}")

    iso = _normalize_date(req.get("date"))
    if iso is None:
        try:
            iso = _latest_available(date_cls.today())
        except LhbError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    # 显式日期非交易日 / 无数据 → 502，由上层做「回退上一交易日」
    try:
        data = build_board(board_type, iso)
    except LhbError as exc:
        LOG.warning("dragon_tiger %s %s 失败: %s", board_type, iso, exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    LOG.info(
        "dragon_tiger %s %s -> stock=%d seat=%d",
        board_type, iso, len(data.get("stock_items") or []), len(data.get("hot_money_items") or []),
    )
    return data


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "service": "eastmoney-lhb", "port": PORT}


if __name__ == "__main__":
    LOG.info("starting lhb_source on 127.0.0.1:%d", PORT)
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
