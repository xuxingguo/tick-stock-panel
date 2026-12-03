"""新浪财经 板块（概念/行业）数据源适配服务。

作用
----
TSP 的「概念板块 / 行业板块」页依赖 ext_data 的 fanout 两级拉取契约：
    第一级  板块目录  -> 条目列表（每项含 id + name）
    第二级  板块成分  -> 单板块成员列表
出厂配方指向 fuyao 同花顺指数接口，需要 X-api-key；没 Key 时板块页直接报
「未获取行业数据」。本服务用新浪财经的免费公开接口实现同一套契约，只需把
两个 ExtConfig 的 pull.url / fanout.url 指过来即可，无需改 TSP 任何代码。

对外契约（刻意模仿 fuyao 的路径与信封，便于直接替换）
--------------------------------------------------
GET /api/a-share-index/catalog/ths-index-list?tag=<tag>
    -> {"code":0,"message":"ok","data":{"item":[{"thscode":..,"name":..}, ...]}}

GET /api/a-share-index/constituents/ths-stock-list?thscode=<node>
    -> {"code":0,"message":"ok","data":{"item":[{"thscode":"600000.SH","name":"浦发银行"}, ...]}}

tag 取值
--------
    cn_concept  概念板块     新浪「概念板块」214 项
    industry    行业板块     新浪「申万二级」131 项（默认）
    sw1 / sw2 / sw3          申万一级 31 / 二级 131 / 三级 336
    new_hy      新浪行业     48 项（较粗）

上游接口（新浪财经网页自身使用，免 Key）
--------------------------------------
    板块树  vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodes
    成分股  .../Market_Center.getHQNodeData?node=<node>&page=1&num=1000

注意
----
* 新浪返回的 symbol 是 sh600000 形式，这里统一转成 TSP 内部格式 600000.SH。
  TSP 的 normalize_symbol 只认「6位纯数字」或「已含点」，sh600000 会被原样
  保留导致匹配不上，因此**格式转换必须在本服务完成**。
* 单板块成分一次拉满（num=1000），实测最大板块也不到 1000，无需翻页。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any

import httpx
from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse

LOG = logging.getLogger("sina-sector")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)

PORT = int(os.environ.get("SINA_SECTOR_PORT", "3023"))
# 新浪对高频抓取敏感；并发压到 4，并给每次上游请求留最小间隔
CONCURRENCY = int(os.environ.get("SINA_SECTOR_CONCURRENCY", "4"))
MIN_GAP = float(os.environ.get("SINA_SECTOR_MIN_GAP", "0.06"))
TIMEOUT = float(os.environ.get("SINA_SECTOR_TIMEOUT", "20"))
# 目录缓存 30 分钟，成分股缓存 10 分钟（板块成分变动不频繁，停牌/调仓容忍）
CATALOG_TTL = 1800
MEMBER_TTL = 600

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
_HEADERS = {"User-Agent": UA, "Referer": "https://finance.sina.com.cn"}

_NODES_URL = (
    "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
    "Market_Center.getHQNodes"
)
_MEMBERS_URL = (
    "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
    "Market_Center.getHQNodeData"
)

# tag -> 新浪板块树里的分类名
TAG_MAP = {
    "cn_concept": "概念板块",
    "concept": "概念板块",
    "hot_concept": "热门概念",
    "industry": "申万二级",
    "sw1": "申万一级",
    "sw2": "申万二级",
    "sw3": "申万三级",
    "new_hy": "新浪行业",
    "csrc": "证监会行业",
}

app = FastAPI(title="Sina Sector Adapter", version="1.0.0")

_sem = asyncio.Semaphore(CONCURRENCY)
_last_call = 0.0
_catalog_cache: dict[str, tuple[float, list[dict]]] = {}
_member_cache: dict[str, tuple[float, list[dict]]] = {}
_client: httpx.AsyncClient | None = None


@app.on_event("startup")
async def _startup() -> None:
    global _client
    _client = httpx.AsyncClient(headers=_HEADERS, timeout=TIMEOUT, follow_redirects=True)
    LOG.info("sina sector adapter ready on :%s (concurrency=%s)", PORT, CONCURRENCY)


@app.on_event("shutdown")
async def _shutdown() -> None:
    if _client:
        await _client.aclose()


async def _get_json(url: str) -> Any:
    """带并发闸门与最小间隔的 GET，解析 JSON（新浪返回非严格 JSON，但可 json.loads）。"""
    global _last_call
    assert _client is not None
    async with _sem:
        gap = time.monotonic() - _last_call
        if gap < MIN_GAP:
            await asyncio.sleep(MIN_GAP - gap)
        _last_call = time.monotonic()
        resp = await _client.get(url)
        resp.raise_for_status()
        text = resp.text.strip()
    if not text or text in ("null", "[]"):
        return []
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # 新浪极少数情况下返回未加引号的键，做一次兜底清洗
        import re

        cleaned = re.sub(r"([{,])\s*([A-Za-z_][A-Za-z0-9_]*)\s*:", r'\1"\2":', text)
        return json.loads(cleaned)


def _to_tsp_symbol(raw: str) -> str:
    """sh600000 -> 600000.SH；已含点的原样返回。"""
    s = (raw or "").strip()
    if not s:
        return ""
    if "." in s:
        return s.upper()
    low = s.lower()
    if low[:2] in ("sh", "sz", "bj") and len(low) >= 8:
        return f"{low[2:]}.{low[:2].upper()}"
    if len(s) == 6 and s.isdigit():
        if s[0] == "6":
            return f"{s}.SH"
        if s[0] in ("4", "8", "9"):
            return f"{s}.BJ"
        return f"{s}.SZ"
    return s


def _find_bucket(node: Any, bucket_name: str) -> list | None:
    """在板块树里按分类名取子项列表。

    树结构为嵌套数组，分类节点形如 ["概念板块", [ ["华为汽车","","gn_hwqc"], ... ]]
    """
    if not isinstance(node, list) or not node:
        return None
    # 「名称 + 子项」结构：只在子项里继续找（避免把同级的其他分类当子节点）
    if len(node) >= 2 and isinstance(node[0], str) and isinstance(node[1], list):
        if node[0].strip() == bucket_name:
            return node[1]
        return _find_bucket(node[1], bucket_name)
    # 纯列表结构：必须遍历全部元素（「申万二级」在 A股 下排第 5，只看前两个会漏）
    for child in node:
        found = _find_bucket(child, bucket_name)
        if found is not None:
            return found
    return None


def _leaf_of(item: Any) -> tuple[str, str] | None:
    """从叶子项取 (name, node_code)。叶子 = 元素全为字符串。"""
    if not isinstance(item, list) or not item:
        return None
    if not all(isinstance(x, str) for x in item):
        return None
    name = item[0].strip()
    code = ""
    for x in reversed(item):
        x = x.strip()
        if x and not x.startswith("<"):
            code = x
            break
    if not name or not code:
        return None
    return name, code


async def _load_catalog(tag: str) -> list[dict]:
    now = time.monotonic()
    hit = _catalog_cache.get(tag)
    if hit and now - hit[0] < CATALOG_TTL:
        return hit[1]

    bucket_name = TAG_MAP.get(tag, TAG_MAP["industry"])
    tree = await _get_json(_NODES_URL)
    bucket = _find_bucket(tree, bucket_name)
    if bucket is None:
        raise ValueError(f"新浪板块树中找不到分类 {bucket_name}")

    items: list[dict] = []
    seen: set[str] = set()
    for raw in bucket:
        leaf = _leaf_of(raw)
        if not leaf:
            continue
        name, code = leaf
        if code in seen:
            continue
        seen.add(code)
        # 契约要求 thscode/name 两个字段，thscode 即第二级请求参数
        items.append({"thscode": code, "name": name})

    _catalog_cache[tag] = (now, items)
    LOG.info("catalog tag=%s bucket=%s -> %d boards", tag, bucket_name, len(items))
    return items


async def _load_members(node: str) -> list[dict]:
    now = time.monotonic()
    hit = _member_cache.get(node)
    if hit and now - hit[0] < MEMBER_TTL:
        return hit[1]

    url = f"{_MEMBERS_URL}?page=1&num=1000&sort=symbol&asc=1&node={node}"
    rows = await _get_json(url)
    items: list[dict] = []
    if isinstance(rows, list):
        for r in rows:
            if not isinstance(r, dict):
                continue
            sym = _to_tsp_symbol(str(r.get("symbol") or r.get("code") or ""))
            if not sym:
                continue
            items.append({"thscode": sym, "name": str(r.get("name") or "").strip()})
    _member_cache[node] = (now, items)
    return items


def _envelope(items: list[dict]) -> JSONResponse:
    return JSONResponse({"code": 0, "message": "ok", "data": {"item": items}})


@app.get("/health")
async def health() -> dict:
    return {
        "ok": True,
        "service": "sina-sector",
        "port": PORT,
        "catalog_cached": len(_catalog_cache),
        "member_cached": len(_member_cache),
        "tags": sorted(TAG_MAP),
    }


@app.get("/api/a-share-index/catalog/ths-index-list")
async def catalog(
    tag: str = Query("industry"),
    filter: str | None = Query(None, description="兼容 fuyao 的可选过滤，忽略"),
) -> JSONResponse:
    try:
        return _envelope(await _load_catalog(tag))
    except Exception as exc:  # noqa: BLE001
        LOG.warning("catalog tag=%s failed: %s", tag, exc)
        return JSONResponse({"code": 500, "message": str(exc), "data": {"item": []}})


@app.get("/api/a-share-index/constituents/ths-stock-list")
async def constituents(
    thscode: str = Query(..., description="板块节点代码，如 gn_hwqc / sw2_730200"),
    filter: str | None = Query(None, description="兼容 fuyao 的可选过滤，忽略"),
) -> JSONResponse:
    try:
        return _envelope(await _load_members(thscode))
    except Exception as exc:  # noqa: BLE001
        LOG.warning("constituents thscode=%s failed: %s", thscode, exc)
        return JSONResponse({"code": 500, "message": str(exc), "data": {"item": []}})


# ---- 调试用简版端点（不带 fuyao 路径，便于人工核对） ----
@app.get("/catalog")
async def catalog_simple(tag: str = Query("industry")) -> dict:
    items = await _load_catalog(tag)
    return {"tag": tag, "count": len(items), "items": items}


@app.get("/constituents")
async def constituents_simple(node: str = Query(...)) -> dict:
    items = await _load_members(node)
    return {"node": node, "count": len(items), "items": items[:50]}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="info")
