# 腾讯财经 / 新浪财经 数据源适配器

给 Tick Stock Panel（TSP）用的本地数据源代理。TSP 的数据源契约要求「批量」接口，
而腾讯/新浪全是单股接口，这一层负责：批量聚合、字段映射、单位换算、限速与容错。

## 覆盖能力

| TSP 数据集 | 上游 | 说明 |
| :--- | :--- | :--- |
| `daily` | 腾讯 `newfqkline` | 不复权 OHLC + 量(手) + 额(万元→元) |
| `realtime` | 腾讯 `qt.gtimg.cn` | 全市场快照，5896 只约 118 个上游请求 |
| `depth5` | 同上响应 | 买卖五档 |
| `minute` | 新浪 `getKLineData` scale=1 | 1 分钟 K，含成交额；单次最多 1023 根（约 5 个交易日） |
| `adj_factor` | 腾讯 `day` vs `qfqday` | 比值阶跃反推单事件因子 |

**不覆盖**：`full_minute`（腾讯无全市场批量分钟接口）、`financial`（无免费财务接口）。
这两项保持 TickFlow 路由；没有 Key 时它们就是不可用状态。

## 启动

```powershell
cd D:\Githubresource\tick-stock-panel
.\backend\.venv\Scripts\python.exe tools\qq-source\qq_source.py
```

默认监听 `127.0.0.1:3021`。桌面「Tick Stock Panel 启动.bat」会自动带起它。

## 接入 TSP

1. 数据源声明：`data/data_sources/tencent_qq.yaml`（已就位）
2. 重载：设置 → 数据源 →「重新加载」，或
   ```bash
   curl -X POST http://127.0.0.1:3018/api/settings/data-sources/reload
   ```
3. 能力路由：设置 → 数据源 → 能力路由，把 日K / 除权因子 / 实时行情 / 分钟K / 五档盘口 切到「腾讯财经（自建适配）」

也可以直接写偏好：

```bash
curl -X PUT http://127.0.0.1:3018/api/settings/preferences/data-providers \
  -H "Content-Type: application/json" \
  -d '{"daily_data_provider":"tencent_qq","adj_factor_provider":"tencent_qq","realtime_data_provider":"tencent_qq","depth5_data_provider":"tencent_qq","minute_data_provider":"tencent_qq"}'
```

## 环境变量

| 变量 | 默认 | 说明 |
| :--- | :--- | :--- |
| `QQ_SOURCE_PORT` | 3021 | 监听端口 |
| `QQ_SOURCE_WORKERS` | 16 | 上游并发数，太高易被限 |
| `QQ_SOURCE_MIN_GAP` | 0.01 | 每次上游请求后的间隔（秒） |
| `TSP_DATA_DIR` | `D:\Githubresource\tick-stock-panel\data` | 用于读 instruments 维表 |

## 已知限制

1. **非官方接口**。字段和可用性随时可能变，没有 SLA；高频会被限流或返回空。
2. **日K的 count 语义**是「从最新往前数 N 根」，不能指定历史区间。适配器按
   「start 到今天」的距离估算根数，再本地过滤，所以取很久以前的数据会多拉无用行。
3. **单次最多约 2000 根**（约 8 年）。更长历史需要分页，当前未实现。
4. **复权因子靠反推**：qfq 与不复权收盘的比值只在除权日阶跃。qfq 价只有 2 位小数，
   低价股有舍入噪声，因此要求「跳变 >0.5% 且跳变后 4 日保持稳定」才算事件。
   结果：小额分红（<0.5%）会漏检；极小概率仍有误判。回测复权价可能有个位数分钱偏差。
5. **分钟K 只有约 5 个交易日**（新浪 datalen 上限 1023），无法做长周期分钟回测。
6. **全市场实时一轮 10~20 秒**，不是真正「全市场 1 秒」。自选池（几十只）可以 1-3 秒。
7. 仅限自用研究，接口数据版权归上游，不要商用或二次分发。

## 排查

```bash
curl http://127.0.0.1:3021/health          # 适配器存活 + 标的总数
curl -X POST http://127.0.0.1:3021/daily \
  -H "Content-Type: application/json" \
  -d '{"symbols":["600000.SH"],"start_time":"2026-11-01","end_time":"2026-12-03"}'
curl http://127.0.0.1:3021/refresh -X POST  # 重载全市场代码表
```

TSP 侧单数据集连通性测试：

```bash
curl -X POST http://127.0.0.1:3018/api/settings/data-sources/test \
  -H "Content-Type: application/json" \
  -d '{"provider":"tencent_qq","dataset":"daily","symbols":["600000.SH"]}'
```

## 实测耗时（5896 只全市场）

| 任务 | 耗时 |
| :--- | :--- |
| 日K 全市场一年 | 约 2 分钟（按 symbol 分批，每批 40 只） |
| 除权因子 全市场 2 年 | 约 13 分钟（每只 2 个上游请求，共约 11792 次） |
| 实时快照 全市场一轮 | 10~20 秒 |
