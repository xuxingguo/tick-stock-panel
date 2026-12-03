"""东财龙虎榜 provider — fuyao 缺失或取数失败时的降级源。

实际取数由 tools/em-source/lhb_source.py（默认 127.0.0.1:3024）完成：它把东财
datacenter-web 的三张报表（个股明细 / 机构汇总 / 营业部逐笔）映射成与
fuyao provider.dragon_tiger 完全一致的容器，因此上层 services.dragon_tiger 的
三榜聚合、按日 JSON 缓存、交易日回退逻辑全部无需改动。

为什么不是新浪/腾讯:
- 腾讯财经无公开龙虎榜接口
- 新浪 vLHBData 只给「区间累计统计」(上榜次数/累计买卖/净额)，缺当日涨跌幅、
  当日榜与 3 日榜区分、机构细分净额、营业部席位明细，填不满前端契约
"""

from __future__ import annotations

import logging
import os

import httpx

logger = logging.getLogger(__name__)

DEFAULT_BASE = "http://127.0.0.1:3024"
BOARD_TYPES = ("all", "org", "hot_money")


class EmLhbError(RuntimeError):
    """东财龙虎榜源不可用 / 该日无数据（调用方据此回退上一交易日）。"""


class EastmoneyDragonTiger:
    """与 fuyao provider 同签名的降级实现（只实现 dragon_tiger 一个方法）。"""

    name = "eastmoney_lhb"

    def __init__(self, base_url: str | None = None, timeout: float = 60.0) -> None:
        base = base_url or os.environ.get("TSP_LHB_SOURCE_URL") or DEFAULT_BASE
        self.base_url = base.rstrip("/")
        self.timeout = timeout

    def dragon_tiger(self, board_type: str = "all", date: str | None = None) -> dict:
        if board_type not in BOARD_TYPES:
            raise EmLhbError(f"不支持的 board_type: {board_type}")
        params: dict[str, str] = {"board_type": board_type}
        if date:
            params["date"] = date
        try:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.get(f"{self.base_url}/dragon_tiger", params=params)
        except httpx.HTTPError as exc:
            raise EmLhbError(f"东财龙虎榜源连接失败({self.base_url}): {exc}") from exc

        if resp.status_code != 200:
            detail = ""
            try:
                body = resp.json()
                detail = str(body.get("detail") or "") if isinstance(body, dict) else ""
            except ValueError:
                detail = resp.text[:120]
            raise EmLhbError(f"东财龙虎榜源返回 {resp.status_code}: {detail}")

        try:
            data = resp.json()
        except ValueError as exc:
            raise EmLhbError("东财龙虎榜源返回非 JSON") from exc
        if not isinstance(data, dict):
            raise EmLhbError("东财龙虎榜源返回结构异常")
        return data
