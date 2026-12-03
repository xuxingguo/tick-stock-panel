"""批次登记 API — 薄"批次"页 (持仓提醒), 只做胶水, 不含会计语义。

映射/校验/持久化在 strategy.lots 域; 写完派生规则后复用 monitor_rules 的 _sync_engine 同步引擎。
"""
from __future__ import annotations

import logging
import secrets
import threading
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app.strategy import lots as lots_domain
from app.strategy import monitor_rules

router = APIRouter(prefix="/api/lots", tags=["lots"])

# 批次 + 派生规则 + 引擎重载的跨请求互斥; 规则全部校验通过才落盘, 避免半成品 (镜像 watchlist 服务层)。
_write_lock = threading.Lock()


def _data_dir(request: Request) -> Path:
    return request.app.state.repo.store.data_dir


def _resolve_asset_type(request: Request, symbol: str) -> str:
    """按 symbol 解析资产类型 (stock/etf); 解析失败默认 stock (fail-safe)。"""
    repo = getattr(request.app.state, "repo", None)
    try:
        return repo.resolve_asset_type(symbol) if repo is not None else "stock"
    except Exception:
        # 回退为 stock 会让 etf 批次的止盈止损规则落入错误的监控轮, 必须留痕排查
        logging.getLogger(__name__).warning(
            "resolve_asset_type failed for %s, falling back to stock", symbol, exc_info=True
        )
        return "stock"


class LotModel(BaseModel):
    id: str | None = None
    symbol: str
    qty: float = 0
    cost_price: float = 0
    buy_date: str | None = None
    target_pct: float = 0
    stop_pct: float = 0
    remind_date: str | None = None
    lead_days: int = 1


def _reload_engine(request: Request) -> None:
    """批次规则保存/删除后重载引擎 — 复用监控规则 API 的共享重载 (含指数纠正)。"""
    from app.api.monitor_rules import _sync_engine

    _sync_engine(request)


def sync_lot(request: Request, lot: dict, *, reload_engine: bool = True) -> None:
    """写批次文件 + 同步其两条派生监控规则 + 重载引擎。

    派生规则继承用户默认推送渠道 (webhook_default_channels), 否则批次告警会静默只走应用内。
    批量导入时传 ``reload_engine=False``, 由调用方在整批写完后统一重载一次。
    """
    from app.services import preferences

    data_dir = _data_dir(request)
    with _write_lock:
        default_channels = preferences.get_webhook_default_channels()
        # ETF/指数等资产类型解析 (止盈止损价格规则须走对应资产监控轮才会触发)
        asset_type = _resolve_asset_type(request, lot["symbol"])
        price_rule, date_rule = lots_domain.lot_to_rules(lot)
        rules_to_write: list[dict] = []
        rules_to_delete: list[str] = []
        for rid, rule in ((f"{lot['id']}_p", price_rule), (f"{lot['id']}_d", date_rule)):
            if rule is None:
                rules_to_delete.append(rid)
                continue
            rule["asset_type"] = asset_type
            rule.setdefault("webhook_channels", list(default_channels))
            # 保留旧 created_at, 避免编辑批次后派生规则在监控中心列表跳位
            existing = monitor_rules.load_one(data_dir, rid)
            if existing and existing.get("created_at"):
                rule["created_at"] = existing["created_at"]
            try:
                monitor_rules.validate(rule)
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e)) from e
            rules_to_write.append(monitor_rules.normalize(rule))
        lots_domain.save_one(data_dir, lot)
        for rid in rules_to_delete:
            monitor_rules.delete_one(data_dir, rid)
        for rule in rules_to_write:
            monitor_rules.save_one(data_dir, rule)
    if reload_engine:
        _reload_engine(request)


@router.get("")
def list_lots(request: Request):
    return {"lots": lots_domain.load_all(_data_dir(request))}


@router.post("")
def upsert_lot(lot_in: LotModel, request: Request):
    """新建/更新一个批次。id 缺省时服务端生成 (紧凑, 保证 {id}_p/_d 规则 id ≤ 40 字符)。"""
    lot = lot_in.model_dump()
    if not lot.get("id"):
        lot["id"] = f"lot_{int(time.time() * 1000):x}_{secrets.token_hex(2)}"
    try:
        lots_domain.validate_lot(lot)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    lot = lots_domain.normalize_lot(lot)
    sync_lot(request, lot)
    return {"ok": True, "lot": lot}


@router.delete("/{lot_id}")
def delete_lot(lot_id: str, request: Request):
    if not monitor_rules.ID_RE.match(lot_id):
        raise HTTPException(status_code=400, detail="批次 id 非法")
    data_dir = _data_dir(request)
    with _write_lock:
        deleted = lots_domain.delete_one(data_dir, lot_id)
        # 两条派生规则都要删 (用 or 会短路跳过第二条)
        deleted_p = monitor_rules.delete_one(data_dir, f"{lot_id}_p")
        deleted_d = monitor_rules.delete_one(data_dir, f"{lot_id}_d")
    if deleted or deleted_p or deleted_d:
        _reload_engine(request)
    return {"ok": True}


class LotImportModel(BaseModel):
    """持仓表格文本导入。dry_run=True 只返回差异预览, 不落盘。"""

    text: str = ""
    mode: str = "sync"  # sync 以导入为准 (系统多余的批次删除) | merge 只新增/更新
    dry_run: bool = False
    default_stop_pct: float = 5.0  # 新建批次的默认止损%, 满足"至少一项监控点"的校验


@router.post("/import")
def import_lots(payload: LotImportModel, request: Request):
    """从券商持仓表格文本导入: 解析 → 与现有批次对比 → (可选) 落盘。

    数量取「股票余额 + 在途数量」, 成本价保留原精度; 已有批次只改 qty/cost_price,
    止盈止损 / 到期日等提醒配置原样保留。
    """
    from app.services import lots_import

    if not (payload.text or "").strip():
        raise HTTPException(status_code=400, detail="请先粘贴持仓表格")

    data_dir = _data_dir(request)
    existing = lots_domain.load_all(data_dir)
    mode = payload.mode if payload.mode in ("sync", "merge") else "sync"
    plan = lots_import.build_plan(payload.text, existing, mode)
    if payload.dry_run:
        return {"ok": True, "dry_run": True, **plan}

    # 兜底: 一行都没解析出来却按 sync 执行, 会把现有批次全部删除, 必须拒绝。
    if not plan["parsed"]:
        raise HTTPException(
            status_code=400,
            detail=plan.get("note") or "没有解析到任何持仓行, 已中止 (避免误删全部批次)",
        )

    by_id = {lot.get("id"): lot for lot in existing if lot.get("id")}
    created = updated = deleted = 0
    errors: list[dict] = []
    default_stop = max(0.0, float(payload.default_stop_pct or 0))

    for item in plan["items"]:
        action = item["action"]
        try:
            if action == "create":
                lot = {
                    "id": f"lot_{int(time.time() * 1000):x}_{secrets.token_hex(3)}",
                    "symbol": item["symbol"],
                    "qty": item["qty"],
                    "cost_price": item["cost_price"],
                    "buy_date": None,
                    "target_pct": 0,
                    "stop_pct": default_stop,
                    "remind_date": None,
                    "lead_days": 1,
                }
                lots_domain.validate_lot(lot)
                sync_lot(request, lots_domain.normalize_lot(lot), reload_engine=False)
                created += 1

            elif action == "update":
                lot = by_id.get(item.get("lot_id"))
                if lot is None:
                    raise ValueError("批次已不存在 (可能被其他页面删除)")
                lot["qty"] = item["qty"]
                lot["cost_price"] = item["cost_price"]
                # 原批次若没有任何监控点, 补一个默认止损, 否则 validate_lot 会拒绝
                if not (lot.get("target_pct") or lot.get("stop_pct") or lot.get("remind_date")):
                    lot["stop_pct"] = default_stop
                lots_domain.validate_lot(lot)
                sync_lot(request, lot, reload_engine=False)
                updated += 1

            elif action == "delete":
                lot_id = item.get("lot_id")
                if not lot_id:
                    continue
                lots_domain.delete_one(data_dir, lot_id)
                monitor_rules.delete_one(data_dir, f"{lot_id}_p")
                monitor_rules.delete_one(data_dir, f"{lot_id}_d")
                deleted += 1

        except Exception as exc:  # 单条失败不影响其余批次
            logging.getLogger(__name__).warning("导入批次 %s 失败: %s", item.get("symbol"), exc)
            errors.append({"symbol": item.get("symbol"), "action": action, "error": str(exc)})

    if created or updated or deleted:
        _reload_engine(request)

    return {
        "ok": not errors,
        "dry_run": False,
        "mode": mode,
        "executed": {"create": created, "update": updated, "delete": deleted},
        "summary": plan["summary"],
        "items": plan["items"],
        "skipped": plan["skipped"],
        "errors": errors,
    }
