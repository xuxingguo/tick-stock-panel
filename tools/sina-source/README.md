# 新浪财经免费数据源（sina-source）

给 Tick Stock Panel 补 **财务数据（financial）** 能力。用新浪财经网页自身的开放接口，
**不需要 API Key、不产生费用**。

## 为什么只做 financial

行情类能力（日K / 实时 / 五档 / 分钟K / 除权因子）已由 `tencent_qq` 接管，
新浪免费接口在这几项上没有增量价值。真正缺的是财务——腾讯没有免费财务接口，
TickFlow 需要付费 Key。

## 启动

```bash
cd D:\Githubresource\tick-stock-panel
backend\.venv\Scripts\python.exe tools\sina-source\sina_source.py
```

默认监听 `127.0.0.1:3022`。桌面「Tick Stock Panel 启动.bat」已自动拉起这个窗口（TSP-SinaSource）。

环境变量：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `SINA_SOURCE_PORT` | 3022 | 监听端口 |
| `SINA_SOURCE_WORKERS` | 5 | 上游并发，别调太高，新浪有限流 |
| `SINA_SOURCE_PERIODS` | 40 | 每股取最近 N 个报告期（40 期约 10 年，上限 200） |
| `SINA_SOURCE_MIN_GAP` | 0.12 | 两次上游请求最小间隔（秒） |

## 上游接口

```
https://quotes.sina.cn/cn/api/openapi.php/
  CompanyFinanceService.getFinanceReport2022
  ?paperCode=sh600519&source=gjzb&type=0&page=1&num=40
```

`source` 与 TSP 五表的对应：

| 新浪 source | TSP table | 内容 |
| --- | --- | --- |
| `gjzb` | `metrics` | 关键指标（EPS、ROE、毛利率、资产负债率、周转率…） |
| `lrb` | `income` | 利润表 |
| `fzb` | `balance_sheet` | 资产负债表 |
| `llb` | `cash_flow` | 现金流量表 |
| — | `shares` | 新浪无免费股本接口，返回空，TSP 回退维表最新股本 |

响应结构：`result.data.report_list` 是以报告期 `YYYYMMDD` 为 key 的字典，
每个 block 含 `rType`（合并期末）、`publish_date`（公告日）、`is_audit`（是否审计）、
`data[]`（`item_field` / `item_title` / `item_value` / `item_tongbi`）。

## 单位口径

- 金额：**元**
- 百分比：**百分点**（`33.5` 表示 33.5%）—— 新浪原生就是此口径，不需要乘 100，
  这一点和 `realtime` 的小数制不同，误乘会让毛利率变成 3350。

## 两个踩过的坑

1. **`item_display == "大类"` 不能用来过滤分组标题。**
   新浪把「营业利润」(PERPROFIT)、「利润总额」(TOTPROFIT) 这类**有真实数值**的字段
   也标成了「大类」。按这个字段过滤会导致这两项永远丢失。正确做法是按
   `item_field` 为空来排除真正的分组标题行。

2. **同一个 `item_field` 会在响应里重复出现**（如 EPSBASIC、NAPS 各出现两次，
   分属不同指标分组，值相同）。取值时用「先到先得」，重复项直接跳过。

## 银行股与非银行股字段名不同

同一含义的科目在两类公司里 `item_field` 不一样，适配服务里对每个 canonical 列
都配了候选列表，按顺序取第一个非空值：

| canonical 列 | 一般行业 | 银行 |
| --- | --- | --- |
| `operating_cost` | `BIZCOST` | `BIZEXPE` |
| `admin_expense` | `MANAEXPE` | `BIZADMINEXPEN` |
| `non_operating_income` | `NONOREVE` | `NONBUSIINCO` |
| `income_tax` | `INCOTAXEXPE` | `INCOTAX` |
| `net_income_attributable` | `PARENETP` | `NETPARECOMPPROF` |
| `cash_and_equivalents` | `CURFDS` | `CASHANDDEPOCENB` |

## 同步节奏

- `metrics`：每周一次全市场（约 10~20 分钟）
- `income` / `balance_sheet` / `cash_flow`：手动触发，全量较慢
- 单股按需查询很快（1 次上游请求约 1 秒返回 40 期）

触发方式（页面「财务」页点同步，或直接调接口）：

```bash
curl -X POST http://127.0.0.1:3018/api/financials/sync/metrics
curl http://127.0.0.1:3018/api/financials/status
```

## 限制

- 非官方接口，字段名可能变动，没有 SLA；只能自用研究。
- 新浪限流较松但存在，并发别超过 8。
- 没有 `shares` 股本表，换手率历史会回退维表最新股本。
- 财务数据是**报告期累积**口径（一季报/半年报/三季报/年报），不是单季，做季度同比时要注意。

---

# 板块数据源（sector_source.py）

给 Tick Stock Panel 的 **概念板块 / 行业板块** 页提供数据，同样免 Key、免费用。

## 为什么需要它

板块页的数据来自 ext_data 的 fanout 两级拉取（目录 → 逐板块成分股）：
出厂配方指向 fuyao 同花顺指数接口，需要 `X-api-key`。没有 Key 时第一级就 401，
页面直接显示「未获取行业数据」。本服务用新浪免费接口实现同一套契约，
只需把配置里的 URL 指过来，**TSP 通用逻辑零改动**。

## 启动

```bash
backend\.venv\Scripts\python.exe tools/sina-source\sector_source.py
```

默认 `127.0.0.1:3023`。桌面启动器已包含窗口 `TSP-SectorSource`。

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `SINA_SECTOR_PORT` | 3023 | 监听端口 |
| `SINA_SECTOR_CONCURRENCY` | 4 | 上游并发 |
| `SINA_SECTOR_MIN_GAP` | 0.06 | 上游请求最小间隔（秒） |
| `SINA_SECTOR_TIMEOUT` | 20 | 单请求超时 |

## 对外契约（刻意与 fuyao 同名同构）

```
GET /api/a-share-index/catalog/ths-index-list?tag=<tag>
    -> {"code":0,"message":"ok","data":{"item":[{"thscode":"gn_hwqc","name":"华为汽车"}]}}

GET /api/a-share-index/constituents/ths-stock-list?thscode=<node>
    -> {"code":0,"message":"ok","data":{"item":[{"thscode":"600006.SH","name":"东风股份"}]}}
```

tag 取值：

| tag | 新浪分类 | 数量 | 用途 |
| --- | --- | --- | --- |
| `cn_concept` | 概念板块 | 213 | 概念板块页（出厂默认） |
| `industry` | 申万二级 | 131 | 行业板块页（出厂默认） |
| `sw1` / `sw2` / `sw3` | 申万一级 / 二级 / 三级 | 31 / 131 / 336 | 想要更粗/更细的行业粒度 |
| `new_hy` | 新浪行业 | 48 | 新浪自有粗分类 |
| `hot_concept` | 热门概念 | 705 | 含大量短周期题材，噪音较大 |

调试用简版端点：`GET /catalog?tag=industry`、`GET /constituents?node=sw2_730200`。

## 上游接口

```
https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/
  Market_Center.getHQNodes                    # 整棵板块树（一次拿全，约 30KB）
  Market_Center.getHQNodeData?node=<node>&page=1&num=1000   # 单板块成分股
```

## 改配置（两处，走接口热更新，无需重启后端）

```bash
# 概念
curl -X PUT http://127.0.0.1:3018/api/ext-data/ext_gn_ths/pull \
  -H "Content-Type: application/json" -b cookie.txt -d @upd_gn.json
# 行业同理换 ext_hy_ths
```

关键字段：

```json
{
  "url": "http://127.0.0.1:3023/api/a-share-index/catalog/ths-index-list?tag=cn_concept",
  "response_path": "data.item",
  "auth": {"type": "none"},
  "fanout": {
    "url": "http://127.0.0.1:3023/api/a-share-index/constituents/ths-stock-list",
    "param": "thscode", "id_field": "thscode", "label_field": "name",
    "items_path": "data.item", "member_id_field": "thscode",
    "member_label_field": "name",
    "symbol_col": "股票代码", "name_col": "股票简称",
    "value_col": "所属概念", "separator": ";",
    "concurrency": 6, "retries": 2
  }
}
```

行业版把 tag 换 `industry`、`value_col` 换 `所属同花顺行业`、`separator` 换 `-`。

`auth` 必须显式传 `{"type":"none"}`——接口对 auth 缺省的处理是"沿用旧值"，
不传会继续带着 fuyao 的 `key_ref` 去取 Key。

## 两个必须知道的坑

1. **symbol 格式必须在本服务转换**。
   新浪返回 `sh600000`，TSP 的 `normalize_symbol` 只认「6 位纯数字」或「已含点」，
   `sh600000` 会被原样保留，导致 `symbol` 与维表对不上、板块聚合全是 0 只。
   本服务统一转成 `600000.SH` / `920045.BJ`。

2. **板块树的递归不能只看前两个子节点**。
   `getHQNodes` 是深层嵌套数组，A股 下「申万二级」排在第 5 位。
   第一版写成 `for child in node[:2]` 直接找不到分类，报「找不到分类 申万二级」。

## 实测结果

| 表 | 配置 id | 板块数 | 股票数 | 拉取耗时 |
| --- | --- | --- | --- | --- |
| 概念 | `ext_gn_ths` | 213（有成分的 173） | 2,850 | 约 3 秒 |
| 行业 | `ext_hy_ths` | 131 | 4,730 | 约 5 秒 |

抽样核对：

| 股票 | 概念 | 行业 |
| --- | --- | --- |
| 600519 贵州茅台 | 白酒概念;奢侈品;保险重仓;QFII重仓;基金重仓 | 白酒Ⅱ |
| 300750 宁德时代 | 钠电池;固态电池 | 电池 |
| 600000 浦发银行 | 融资融券;国企改革;保险重仓;信托重仓;上海本地;超大盘;基金重仓 | 股份制银行Ⅱ |
| 688111 金山办公 | 科创50 | 软件开发 |

## 局限

- 新浪概念只覆盖约 2850 只股票（约全市场一半），小盘股常无概念归属；
  行业覆盖 4730 只，接近全市场。
- 概念分类会随热点调整，`schedule_minutes=1440` 每天拉一次即可。
- 非官方接口，随时可能改字段或封 IP；只适合自用研究。

