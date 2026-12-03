"""券商持仓表格文本 → 批次导入 (持仓提醒页「导入持仓」)。

输入是从券商软件 / Excel / WPS 直接复制的整块持仓表, 分隔符可能是 Tab、逗号或
两列以上空白。这里只做两件事: 把外部事实翻译成批次字段, 以及和现有批次算差异。
落盘 / 派生监控规则沿用 api.lots.sync_lot, 本模块不碰 I/O。

解析要点 (均由真实券商导出验证):
- 代码列可能是 Excel 公式包裹的 ``="688041"``, 需剥到 6 位纯数字
- 交易所优先取「交易市场」列 (上海Ａ股 / 深圳Ａ股), 缺失时按代码首位推断
- 数量 = 股票余额 + 在途数量: 当日买入的票「可用余额 / 股票余额」都是 0,
  只有在途数量有值, 只取余额会把今天买的仓位丢掉
- 成本价保留原始精度 (不 round): 券商给到 3~5 位小数, 截断会让盈亏金额偏差几元
"""
from __future__ import annotations

import re
from typing import Any

# 表头别名 → 内部字段。别名长度 >= 3 才允许「包含」匹配, 短别名只做精确匹配,
# 否则 "成本" 会命中 "成本金额"、"数量" 会命中 "冻结数量"。
_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "symbol": ("证券代码", "股票代码", "代码", "symbol", "ts_code"),
    "name": ("证券名称", "股票名称", "名称", "name"),
    "cost_price": ("成本价", "摊薄成本价", "持仓成本价", "买入均价", "成本"),
    "cost_amount": ("成本金额", "持仓金额", "买入金额", "成本额"),
    "qty_balance": ("股票余额", "股份余额", "持仓数量", "当前持仓", "证券数量"),
    "qty_available": ("可用余额", "可用数量", "可卖数量", "可用股份"),
    "qty_frozen": ("冻结数量", "冻结股份"),
    "qty_pending": ("在途数量", "在途股份", "在途"),
    "qty_generic": ("数量", "持仓"),
    "market": ("交易市场", "市场"),
}

# 表头里出现这些词说明是金额 / 比率列, 不参与字段匹配
_HEADER_BLOCKLIST = ("金额", "盈亏", "比例", "占比", "市值", "比率")

_MARKET_TO_SUFFIX = {
    "上海": "SH",
    "深圳": "SZ",
    "北京": "BJ",
    "沪": "SH",
    "深": "SZ",
    "京": "BJ",
}

_EMPTY_TOKENS = {"", "-", "--", "---", "—", "－"}


# ── 基础清洗 ────────────────────────────────────────────
def _strip_html(raw: str) -> str:
    return re.sub(r"<[^>]+>", "", raw or "")


def _norm_header(raw: str) -> str:
    """表头归一化: 去括号注释、空白、零宽字符。'仓位占比(%)' → '仓位占比'。"""
    s = _strip_html(raw)
    s = s.replace("\ufeff", "").replace("\u200b", "")
    s = re.sub(r"[（(][^）)]*[）)]", "", s)
    s = re.sub(r"\s+", "", s)
    return s.strip()


def _num(raw: Any) -> float | None:
    """宽松数字解析: 去千分位 / 百分号 / 货币符号; 空值返回 None。"""
    if raw is None:
        return None
    s = str(raw).strip().replace(",", "").replace("%", "").replace("￥", "").replace("¥", "")
    s = s.replace('"', "").strip()
    if not s or s in _EMPTY_TOKENS:
        return None
    # 括号负数形态 (1,234.00)
    neg = s.startswith("(") and s.endswith(")")
    if neg:
        s = s[1:-1]
    try:
        v = float(s)
    except ValueError:
        return None
    return -v if neg else v


def _detect_delimiter(lines: list[str]) -> str | None:
    """Tab 优先 (Excel/WPS 复制默认), 其次逗号, 否则返回 None 表示按空白列切分。"""
    probe = lines[:5]
    if any("\t" in ln for ln in probe):
        return "\t"
    # 逗号只有在出现次数稳定时才认, 避免把 "39,607.740" 当分隔符
    comma_counts = {ln.count(",") for ln in probe if ln.strip()}
    if len(comma_counts) == 1 and comma_counts != {0}:
        return ","
    return None


def _split_line(line: str, delim: str | None) -> list[str]:
    if delim is not None:
        return [c.strip() for c in line.split(delim)]
    return [c.strip() for c in re.split(r"\s{2,}|\t", line.strip()) if c.strip()]


# ── 代码 / 市场 ─────────────────────────────────────────
def _parse_symbol(raw: str, market: str | None) -> tuple[str, str | None]:
    """→ (6 位代码, 交易所后缀或 None)。支持 ="688041" / 688041.SH / sh688041。"""
    s = _strip_html(raw).strip().strip('"').strip("'")
    s = s.lstrip("=").strip().strip('"').strip("'")
    m = re.search(r"(\d{6})", s)
    if not m:
        return "", None
    code = m.group(1)

    # 代码自带的交易所信息优先于「交易市场」列
    upper = s.upper()
    mu = re.search(r"[.\-_\s](SH|SZ|BJ)$", upper) or re.match(r"^(SH|SZ|BJ)\d{6}$", upper)
    if mu:
        return code, mu.group(1)
    if market:
        for key, suf in _MARKET_TO_SUFFIX.items():
            if key in market:
                return code, suf
    return code, None


def _guess_suffix(code: str) -> str:
    """按代码首位推断交易所: 6→沪, 0/3→深, 5→沪基金, 1→深基金, 4/8→北。"""
    if not code:
        return "SH"
    head = code[0]
    if head == "6":
        return "SH"
    if head in ("0", "3", "2"):
        return "SZ"
    if head == "5":
        return "SH"
    if head == "1":
        return "SZ"
    if head in ("4", "8"):
        return "BJ"
    if head == "9":
        return "SH"
    return "SH"


# ── 表头映射 ────────────────────────────────────────────
def _map_header(cells: list[str]) -> dict[int, str] | None:
    """表头单元格 → {列下标: 字段名}; 不含代码列则返回 None。"""
    mapping: dict[int, str] = {}
    used: set[str] = set()
    norm = [_norm_header(c) for c in cells]

    # 精确匹配优先, 保证 "成本价" 不被 "成本金额" 抢走
    for idx, header in enumerate(norm):
        if not header:
            continue
        for field, aliases in _FIELD_ALIASES.items():
            if field in used:
                continue
            if header in aliases:
                mapping[idx] = field
                used.add(field)
                break

    # 再补包含匹配 (长别名), 用于 "成本价(摊薄)" 之类的变体
    for idx, header in enumerate(norm):
        if idx in mapping or not header:
            continue
        if any(blk in header for blk in _HEADER_BLOCKLIST):
            continue
        for field, aliases in _FIELD_ALIASES.items():
            if field in used:
                continue
            if any(len(a) >= 3 and a in header for a in aliases):
                mapping[idx] = field
                used.add(field)
                break

    if "symbol" not in used:
        return None
    return mapping


def _find_header(lines: list[str], delim: str | None) -> tuple[int, dict[int, str]] | None:
    for i, line in enumerate(lines[:12]):
        cells = _split_line(line, delim)
        if len(cells) < 2:
            continue
        mp = _map_header(cells)
        if mp is not None:
            return i, mp
    return None


# ── 主解析 ──────────────────────────────────────────────
def parse_holdings(text: str) -> dict:
    """解析持仓表格文本。

    返回 ``{"rows": [...], "skipped": [...], "header_note": str}``;
    rows 每项含 symbol / name / qty / cost_price。
    """
    cleaned = _strip_html(text or "")
    lines = [ln for ln in cleaned.splitlines() if ln.strip()]
    if not lines:
        return {"rows": [], "skipped": [], "note": "内容为空"}

    delim = _detect_delimiter(lines)
    found = _find_header(lines, delim)
    if found is None:
        return {
            "rows": [],
            "skipped": [],
            "note": "没找到表头 (需要包含「证券代码」或「代码」列), 请连同表头一起复制",
        }

    header_idx, mapping = found
    rows: list[dict] = []
    skipped: list[dict] = []
    seen: dict[str, dict] = {}

    for line in lines[header_idx + 1:]:
        cells = _split_line(line, delim)
        if not cells or all(not c for c in cells):
            continue
        rec = {field: (cells[idx] if idx < len(cells) else "") for idx, field in mapping.items()}

        code, suffix = _parse_symbol(rec.get("symbol", ""), rec.get("market"))
        if not code:
            skipped.append({"raw": line.strip()[:80], "reason": "代码无法识别"})
            continue
        symbol = f"{code}.{suffix or _guess_suffix(code)}"

        # 数量: 余额 + 在途 (当日买入 余额=0 在途有值); 无余额列时回落 可用 + 冻结
        bal = _num(rec.get("qty_balance"))
        pend = _num(rec.get("qty_pending")) or 0.0
        avl = _num(rec.get("qty_available"))
        frozen = _num(rec.get("qty_frozen")) or 0.0
        generic = _num(rec.get("qty_generic"))
        if bal is not None:
            qty = bal + pend
        elif generic is not None:
            qty = generic + pend
        elif avl is not None:
            qty = avl + frozen + pend
        else:
            qty = pend

        if qty is None or qty <= 0:
            skipped.append({"raw": line.strip()[:80], "symbol": symbol, "reason": "持仓数量为 0 (已清仓)"})
            continue

        # 成本价: 券商界面只展示 3 位小数 (0.950 / 31.410), 直接用会让盈亏金额偏差几元;
        # 有「成本金额」时用 金额 / 数量 反推, 可精确到分, 与券商盈亏列完全对齐。
        cost = _num(rec.get("cost_price"))
        amount = _num(rec.get("cost_amount"))
        if amount is not None and amount > 0:
            # round 到 6 位: 浮点除法的二进制尾差 (198.03869999999998) 会原样进库,
            # 之后任何直接渲染的地方都会露馅。6 位对 100 万股也偏差 < 1 元。
            cost = round(amount / qty, 6)
        if cost is None or cost <= 0:
            skipped.append({"raw": line.strip()[:80], "symbol": symbol, "reason": "成本价缺失或非正数"})
            continue

        # 同一 symbol 出现多行 (不同股东账户) 时合并, 按成本金额加权;
        # rows 与 seen 共享同一对象, 后续合并直接改写即可。
        if symbol in seen:
            prev = seen[symbol]
            total_cost = prev["cost_price"] * prev["qty"] + cost * qty
            prev["qty"] += qty
            prev["cost_price"] = round(total_cost / prev["qty"], 6) if prev["qty"] else 0.0
            continue
        entry = {"symbol": symbol, "name": (rec.get("name") or "").strip(),
                 "qty": float(qty), "cost_price": float(cost)}
        seen[symbol] = entry
        rows.append(entry)

    return {"rows": rows, "skipped": skipped, "note": ""}


# ── 差异计算 ────────────────────────────────────────────
_QTY_EPS = 1e-6
_PRICE_EPS = 1e-5


def _same(prev: dict, qty: float, cost: float) -> bool:
    try:
        pq = float(prev.get("qty") or 0)
        pc = float(prev.get("cost_price") or 0)
    except (TypeError, ValueError):
        return False
    return abs(pq - qty) < _QTY_EPS and abs(pc - cost) < _PRICE_EPS


def build_plan(text: str, existing: list[dict], mode: str = "sync") -> dict:
    """解析文本并与现有批次对比, 产出差异计划 (不落盘)。

    mode: ``sync`` 以导入为准 (系统多出来的批次会删除) / ``merge`` 只新增与更新。
    """
    parsed = parse_holdings(text)
    rows = parsed["rows"]
    if not rows and not parsed.get("note"):
        parsed["note"] = "没有解析到任何持仓行"

    by_symbol: dict[str, list[dict]] = {}
    for lot in existing:
        sym = str(lot.get("symbol") or "")
        if sym:
            by_symbol.setdefault(sym, []).append(lot)

    items: list[dict] = []
    matched: set[str] = set()

    for row in rows:
        sym = row["symbol"]
        targets = by_symbol.get(sym) or []
        base = {
            "symbol": sym,
            "name": row.get("name") or "",
            "qty": row["qty"],
            "cost_price": row["cost_price"],
        }
        if not targets:
            items.append({**base, "action": "create", "prev_qty": None, "prev_cost": None,
                          "prev_target_pct": None, "prev_stop_pct": None})
            continue
        if len(targets) > 1:
            items.append({**base, "action": "conflict", "prev_qty": sum(float(t.get("qty") or 0) for t in targets),
                          "prev_cost": None, "prev_target_pct": None, "prev_stop_pct": None,
                          "note": f"系统内有 {len(targets)} 个批次, 需先合并或手动处理"})
            matched.add(sym)
            continue
        lot = targets[0]
        matched.add(sym)
        same = _same(lot, row["qty"], row["cost_price"])
        items.append({
            **base,
            "action": "unchanged" if same else "update",
            "lot_id": lot.get("id"),
            "prev_qty": float(lot.get("qty") or 0),
            "prev_cost": float(lot.get("cost_price") or 0),
            "prev_target_pct": float(lot.get("target_pct") or 0),
            "prev_stop_pct": float(lot.get("stop_pct") or 0),
        })

    # 系统有、导入没有的批次
    for sym, targets in by_symbol.items():
        if sym in matched:
            continue
        for lot in targets:
            items.append({
                "symbol": sym,
                "name": "",
                "qty": 0.0,
                "cost_price": 0.0,
                "prev_qty": float(lot.get("qty") or 0),
                "prev_cost": float(lot.get("cost_price") or 0),
                "prev_target_pct": float(lot.get("target_pct") or 0),
                "prev_stop_pct": float(lot.get("stop_pct") or 0),
                "lot_id": lot.get("id"),
                "action": "delete" if mode == "sync" else "keep",
            })

    order = {"create": 0, "update": 1, "conflict": 2, "delete": 3, "keep": 4, "unchanged": 5}
    items.sort(key=lambda x: (order.get(x["action"], 9), x["symbol"]))

    summary = {k: 0 for k in ("create", "update", "unchanged", "delete", "conflict", "keep")}
    for it in items:
        summary[it["action"]] = summary.get(it["action"], 0) + 1

    return {
        "items": items,
        "summary": summary,
        "parsed": len(rows),
        "skipped": parsed["skipped"],
        "note": parsed.get("note", ""),
        "mode": mode,
    }
