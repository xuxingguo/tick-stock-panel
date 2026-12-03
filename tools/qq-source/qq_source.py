"""腾讯财经 / 新浪财经 → Tick Stock Panel 自定义数据源适配服务。

背景
----
TSP 的数据源契约要「批量」接口（一次 50-100 只），而腾讯/新浪全是单股接口，
所以需要这一层做批量聚合 + 字段映射 + 单位换算。

提供的数据集
------------
  POST /daily      腾讯 newfqkline（含成交额，单位万元→元）
  GET  /realtime   腾讯 qt.gtimg.cn 全市场快照（分批复用同一响应解析五档）
  POST /depth5     同上响应里的买卖五档
  POST /minute     新浪 getKLineData scale=1（1 分钟，含成交额）
  POST /adj_factor 腾讯 day 与 qfqday 收盘价比值突变反推单事件因子
  GET  /health     健康检查
  POST /refresh    重载全市场代码表

单位约定（与 TSP 本地 parquet 对齐）
-----------------------------------
  volume : 手   （新浪分钟接口返回股，已 /100）
  amount : 元   （腾讯日K返回万元，已 ×10000）
  pct    : 接口返回百分数，YAML 里用 pct_unit: percent 交给 TSP 归一

运行
----
  backend\\.venv\\Scripts\\python.exe tools\\qq_source\\qq_source.py
  默认监听 127.0.0.1:3021
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Iterable

import duckdb
import httpx
from fastapi import FastAPI, Request
from starlette.concurrency import run_in_threadpool

LOG = logging.getLogger("qq_source")
logging.basicConfig(
    level=os.environ.get("QQ_SOURCE_LOG_LEVEL", "INFO"),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

PORT = int(os.environ.get("QQ_SOURCE_PORT", "3021"))
TSP_DATA_DIR = Path(os.environ.get("TSP_DATA_DIR", r"D:\Githubresource\tick-stock-panel\data"))
MAX_WORKERS = int(os.environ.get("QQ_SOURCE_WORKERS", "16"))
# 每只标的两次上游请求之间的最小间隔（秒），防反爬
MIN_GAP = float(os.environ.get("QQ_SOURCE_MIN_GAP", "0.01"))

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

_client = httpx.Client(
    timeout=httpx.Timeout(20.0),
    headers={"User-Agent": UA, "Referer": "https://gu.qq.com/"},
    follow_redirects=True,
)

app = FastAPI(title="TSP Tencent/Sina data source adapter")

# ---------------------------------------------------------------- symbol 转换


def to_qq(symbol: str) -> str:
    """600000.SH -> sh600000 ; 000001.SZ -> sz000001 ; 920001.BJ -> bj920001"""
    s = symbol.strip().upper()
    if "." not in s:
        return s.lower()
    code, _, suffix = s.partition(".")
    prefix = {"SH": "sh", "SZ": "sz", "BJ": "bj"}.get(suffix, suffix.lower())
    return f"{prefix}{code}"


def from_qq(qq: str) -> str:
    """sh600000 -> 600000.SH"""
    q = qq.strip().lower()
    if len(q) < 3:
        return q.upper()
    prefix, code = q[:2], q[2:]
    suffix = {"sh": "SH", "sz": "SZ", "bj": "BJ"}.get(prefix, prefix.upper())
    return f"{code}.{suffix}"


# ---------------------------------------------------------------- 全市场代码表

_universe_lock = threading.Lock()
_universe: list[str] = []
_universe_at = 0.0


def load_universe(force: bool = False) -> list[str]:
    """从 TSP 的 instruments.parquet 读全市场股票代码（缓存 300 秒）。"""
    global _universe, _universe_at
    with _universe_lock:
        if not force and _universe and time.time() - _universe_at < 300:
            return _universe
        path = TSP_DATA_DIR / "instruments" / "instruments.parquet"
        if not path.exists():
            LOG.warning("instruments.parquet not found: %s", path)
            return _universe
        try:
            con = duckdb.connect()
            rows = con.execute(
                f"select symbol from read_parquet('{path.as_posix()}')"
            ).fetchall()
            con.close()
            syms = sorted({str(r[0]).strip() for r in rows if r[0]})
            _universe = syms
            _universe_at = time.time()
            LOG.info("universe loaded: %d symbols", len(syms))
        except Exception as exc:  # noqa: BLE001
            LOG.error("load universe failed: %s", exc)
        return _universe


# ---------------------------------------------------------------- 腾讯实时快照


def _parse_tencent_quotes(text: str) -> list[dict[str, Any]]:
    """解析 qt.gtimg.cn 的 v_sh600000="..." 响应；同时产出 realtime 与 depth5。"""
    out: list[dict[str, Any]] = []
    for part in text.split(";"):
        part = part.strip()
        if '="' not in part:
            continue
        key, body = part.split('="', 1)
        qq = key.replace("v_", "").strip()
        f = body.rstrip('"').split("~")
        if len(f) < 45:
            continue

        def num(idx: int) -> float:
            try:
                return float(f[idx])
            except (TypeError, ValueError):
                return 0.0

        bids: list[list[float]] = []
        asks: list[list[float]] = []
        for i in range(5):
            bp, bv = num(9 + i * 2), num(10 + i * 2)
            ap, av = num(19 + i * 2), num(20 + i * 2)
            if bp > 0:
                bids.append([bp, bv])
            if ap > 0:
                asks.append([ap, av])

        out.append(
            {
                "symbol": from_qq(qq),
                "name": f[1].strip(),
                "last_price": num(3),
                "prev_close": num(4),
                "open": num(5),
                "high": num(33),
                "low": num(34),
                "volume": num(6),               # 手
                "amount": num(37) * 10000.0,    # 万元 -> 元
                "change_pct": num(32),          # 百分数，YAML 声明 pct_unit: percent
                "change_amount": num(31),
                "amplitude": num(43),
                "turnover_rate": num(38),
                "ts": f[30].strip(),
                "asks": asks,
                "bids": bids,
            }
        )
    return out


def _fetch_quotes_batch(symbols: list[str]) -> list[dict[str, Any]]:
    codes = [to_qq(s) for s in symbols if s]
    if not codes:
        return []
    try:
        r = _client.get("http://qt.gtimg.cn/q=" + ",".join(codes))
        r.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        LOG.warning("tencent quotes failed (%d codes): %s", len(codes), exc)
        return []
    return _parse_tencent_quotes(r.content.decode("gbk", "ignore"))


def _parallel(items: list[str], fn, chunk: int) -> list[Any]:
    """按 chunk 分片并并发执行，单批失败不影响其他批。"""
    batches = [items[i : i + chunk] for i in range(0, len(items), chunk)]
    rows: list[Any] = []
    if not batches:
        return rows
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {pool.submit(fn, b): b for b in batches}
        for fut in as_completed(futures):
            try:
                rows.extend(fut.result() or [])
            except Exception as exc:  # noqa: BLE001
                LOG.warning("batch failed: %s", exc)
            time.sleep(MIN_GAP)
    return rows


# ---------------------------------------------------------------- 日K / 复权


def _fetch_kline_one(symbol: str, start: str, end: str, adj: str) -> list[list]:
    """adj = '' (不复权) / 'qfq' (前复权)。返回腾讯原始二维数组。

    注意：腾讯 newfqkline 的 count 语义是「从最新一根往前数 N 根」，起止日期参数
    基本被忽略（实测 count=2000 会返回 2018 年起的数据，且无法指定历史区间）。
    因此根数必须按「start 到今天」的距离估算，再由调用方按 start/end 本地过滤。
    """
    from datetime import date

    qq = to_qq(symbol)
    try:
        span = (date.today() - date.fromisoformat(start)).days
    except ValueError:
        span = 365
    span = max(30, span)
    count = max(30, min(2000, int(span / 7 * 5 * 1.35) + 30))
    param = f"{qq},day,,,{count},{adj}"
    url = f"https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get?param={param}"
    r = _client.get(url)
    r.raise_for_status()
    payload = r.json()
    node = (payload.get("data") or {}).get(qq) or {}
    key = "qfqday" if adj else "day"
    return node.get(key) or node.get("day") or []


def _num(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _daily_rows(symbols: Iterable[str], start: str, end: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for sym in symbols:
        try:
            raw = _fetch_kline_one(sym, start, end, "")
        except Exception as exc:  # noqa: BLE001
            LOG.warning("daily %s failed: %s", sym, exc)
            time.sleep(MIN_GAP)
            continue
        for x in raw:
            if len(x) < 6:
                continue
            date_s = str(x[0])
            if date_s < start or date_s > end:
                continue
            amt = _num(x[8]) * 10000.0 if len(x) > 8 and x[8] not in ("", None) else 0.0
            rows.append(
                {
                    "symbol": sym,
                    "date": date_s,
                    "open": _num(x[1]),
                    "close": _num(x[2]),   # 腾讯第 2 位是收盘
                    "high": _num(x[3]),
                    "low": _num(x[4]),
                    "volume": _num(x[5]),  # 手
                    "amount": amt,         # 元
                }
            )
        time.sleep(MIN_GAP)
    return rows


def _adj_factor_rows(symbols: Iterable[str], start: str, end: str) -> list[dict[str, Any]]:
    """用 qfq 与不复权收盘的比值阶跃，反推单事件因子。

    ratio_t = qfq_close_t / raw_close_t = f_t / f_latest
    除权日 d 满足 ratio_d / ratio_{d-1} = ex_factor_d （>1，价格被除下去）
    ex_factor 语义（TSP）= 除权前收盘价 / 除权参考价

    精度处理：qfq 价只有 2 位小数，低价股的 ratio 会有 0.1%~1% 的舍入抖动。
    只按「单日跳变」判断会把噪声误判成除权（实测 002582.SZ 被误判 39 次）。
    因此要求跳变后比值**保持稳定**（阶跃特征），噪声会在次日回弹被排除。
    """
    MIN_JUMP = 1.005      # 跳变下限：0.5%（覆盖小额分红，高于舍入噪声）
    MAX_JITTER = 0.003    # 跳变后允许的抖动
    out: list[dict[str, Any]] = []
    for sym in symbols:
        try:
            raw = _fetch_kline_one(sym, start, end, "")
            adj = _fetch_kline_one(sym, start, end, "qfq")
        except Exception as exc:  # noqa: BLE001
            LOG.warning("adj_factor %s failed: %s", sym, exc)
            time.sleep(MIN_GAP)
            continue
        raw_close = {
            str(x[0]): _num(x[2])
            for x in raw
            if len(x) >= 3 and start <= str(x[0]) <= end
        }
        series: list[tuple[str, float]] = []
        for x in adj:
            if len(x) < 3:
                continue
            date = str(x[0])
            if date < start or date > end:
                continue
            base = raw_close.get(date)
            if not base:
                continue
            series.append((date, _num(x[2]) / base))

        for i in range(1, len(series)):
            date, ratio = series[i]
            prev_ratio = series[i - 1][1]
            if prev_ratio <= 0 or ratio <= 0:
                continue
            jump = ratio / prev_ratio
            # 除权必使 ratio 上跳；下跳是噪声
            if jump < MIN_JUMP:
                continue
            # 阶跃校验：除权后若干日比值应维持在新水平
            tail = [r for _, r in series[i : min(i + 4, len(series))]]
            if len(tail) >= 2 and max(abs(r / ratio - 1.0) for r in tail) > MAX_JITTER:
                continue
            out.append(
                {
                    "symbol": sym,
                    "trade_date": date,
                    "ex_factor": round(jump, 6),
                    "prev_close": round(raw_close[date], 4),
                }
            )
        time.sleep(MIN_GAP)
    return out


# ---------------------------------------------------------------- 分钟K（新浪）


def _minute_rows(symbols: Iterable[str], dtype: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    url = "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
    for sym in symbols:
        code = to_qq(sym)
        try:
            r = _client.get(
                url,
                params={"symbol": code, "scale": 1, "ma": "no", "datalen": 1023},
                headers={"Referer": "https://finance.sina.com.cn"},
            )
            r.raise_for_status()
            data = r.json()
        except Exception as exc:  # noqa: BLE001
            LOG.warning("minute %s failed: %s", sym, exc)
            time.sleep(MIN_GAP)
            continue
        if not isinstance(data, list):
            time.sleep(MIN_GAP)
            continue
        for x in data:
            rows.append(
                {
                    "symbol": sym,
                    "datetime": x.get("day"),
                    "open": _num(x.get("open")),
                    "high": _num(x.get("high")),
                    "low": _num(x.get("low")),
                    "close": _num(x.get("close")),
                    "volume": _num(x.get("volume")) / 100.0,  # 股 -> 手
                    "amount": _num(x.get("amount")),           # 元
                }
            )
        time.sleep(MIN_GAP)
    return rows


# ---------------------------------------------------------------- 请求体解析


async def _body(request: Request) -> dict[str, Any]:
    if request.method != "POST":
        return {k: v for k, v in request.query_params.items()}
    try:
        data = await request.json()
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _symbols(req: dict[str, Any]) -> list[str]:
    raw = req.get("symbols") or req.get("codes") or []
    if isinstance(raw, str):
        raw = [s for s in raw.split(",") if s]
    return [str(s).strip() for s in raw if str(s).strip()]


def _date_range(req: dict[str, Any]) -> tuple[str, str]:
    def norm(v: Any, fallback: str) -> str:
        if not v:
            return fallback
        s = str(v).strip()
        if len(s) >= 10 and s[4] == "-":
            return s[:10]
        # 毫秒时间戳
        try:
            ts = float(s) / (1000.0 if len(s) > 10 else 1.0)
            return time.strftime("%Y-%m-%d", time.localtime(ts))
        except (TypeError, ValueError):
            return fallback

    today = time.strftime("%Y-%m-%d")
    return norm(req.get("start_time"), "2015-01-01"), norm(req.get("end_time"), today)


# ---------------------------------------------------------------- 路由


@app.get("/health")
def health() -> dict[str, Any]:
    return {"ok": True, "universe": len(load_universe()), "port": PORT}


@app.post("/refresh")
def refresh() -> dict[str, Any]:
    n = len(load_universe(force=True))
    return {"ok": True, "universe": n}


@app.post("/daily")
async def daily(request: Request) -> dict[str, Any]:
    req = await _body(request)
    symbols = _symbols(req)
    start, end = _date_range(req)
    if not symbols:
        return {"data": []}
    rows = await run_in_threadpool(
        _parallel, symbols, lambda b: _daily_rows(b, start, end), 20
    )
    LOG.info("daily: %d symbols -> %d rows [%s ~ %s]", len(symbols), len(rows), start, end)
    return {"data": rows}


@app.get("/realtime")
@app.post("/realtime")
async def realtime(request: Request) -> dict[str, Any]:
    req = await _body(request)
    symbols = _symbols(req) or load_universe()
    if not symbols:
        return {"data": []}
    rows = await run_in_threadpool(_parallel, symbols, _fetch_quotes_batch, 50)
    LOG.info("realtime: %d symbols -> %d quotes", len(symbols), len(rows))
    return {"data": rows}


@app.get("/depth5")
@app.post("/depth5")
async def depth5(request: Request) -> dict[str, Any]:
    req = await _body(request)
    symbols = _symbols(req)
    if not symbols:
        return {"data": []}
    quotes = await run_in_threadpool(_parallel, symbols, _fetch_quotes_batch, 50)
    data = [
        {"symbol": q["symbol"], "asks": q["asks"], "bids": q["bids"]}
        for q in quotes
        if q.get("asks") and q.get("bids")
    ]
    LOG.info("depth5: %d symbols -> %d rows", len(symbols), len(data))
    return {"data": data}


@app.get("/minute")
@app.post("/minute")
async def minute(request: Request) -> dict[str, Any]:
    req = await _body(request)
    symbols = _symbols(req)
    if not symbols:
        return {"data": []}
    dtype = str(req.get("asset_type") or "stock")
    rows = await run_in_threadpool(
        _parallel, symbols, lambda b: _minute_rows(b, dtype), 10
    )
    LOG.info("minute: %d symbols -> %d rows", len(symbols), len(rows))
    return {"data": rows}


@app.get("/adj_factor")
@app.post("/adj_factor")
async def adj_factor(request: Request) -> dict[str, Any]:
    req = await _body(request)
    symbols = _symbols(req)
    start, end = _date_range(req)
    if not symbols:
        return {"data": []}
    rows = await run_in_threadpool(
        _parallel, symbols, lambda b: _adj_factor_rows(b, start, end), 10
    )
    LOG.info("adj_factor: %d symbols -> %d events", len(symbols), len(rows))
    return {"data": rows}


if __name__ == "__main__":
    import uvicorn

    LOG.info("starting qq_source on 127.0.0.1:%d (data dir: %s)", PORT, TSP_DATA_DIR)
    load_universe()
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
