# Airport Deal Monitor · 机场与 VPN 优惠监控台

零成本、免服务器的公开优惠监控系统：用 **GitHub Actions** 每 6 小时自动抓取公开来源 → 写入 **SQLite**（带历史记录）→ 生成网页 JSON 数据 → 由 **GitHub Pages** 发布中文静态网页。

- 网页地址：`https://<你的GitHub用户名>.github.io/airport-deal-monitor/`
- 仓库地址：`https://github.com/<你的GitHub用户名>/airport-deal-monitor`
- 运行成本：**0 元**（公共仓库 + 标准 GitHub 托管 Runner + GitHub Pages 免费额度，不需要 VPS、域名、付费 API 或付费数据库）

> 「机场」在这里指代理订阅服务商（网络加速订阅）。本项目只整理公开可见的优惠信息，**不提供代理节点、不代注册账号、不绕过登录或验证码、不提交任何订单**。

---

## 一、它做什么

1. **自动采集公开优惠**
   - 国内机场：抓取 5 个长期更新的 GitHub 公开汇总仓库（Markdown 表格 / 分节解析），自动识别服务商、优惠码、优惠内容、有效期。
   - 海外 VPN：抓取 7 家 VPN 服务商官网的免费套餐页面，每次运行都重新核验页面原文是否仍存在。
2. **自动识别与分类**：免费试用、免费套餐、新人福利、优惠码/折扣、限时活动。
3. **自动提取优惠码**：仅从「优惠码」列或明确写着「优惠码：XXX」的上下文提取；不猜大写单词，避免误报。
4. **去重**：同一来源内按「服务商 + 类型 + 优惠码（或优惠描述）」生成稳定 ID，重复出现只更新不新增。
   - **免费试用筛选**：只展示明确标注时长 ≥ 7 天的免费试用；1 天、24 小时、3 小时等短试用以及未标注时长的试用只在数据库保留历史记录，不导出到网页（`TRIAL_MIN_DAYS = 7`）。
5. **状态机（验证状态）**：
   | 状态 | 含义 | 触发方式 |
   |---|---|---|
   | 待验证 | 来自第三方公开汇总，未在服务商官网确认 | 自动（第三方来源） |
   | 来源页面确认 | 服务商官网页面能检测到对应原文表述 | 自动（官网核验通过） |
   | 结算页面确认 | 人工在结算页核对过（本项目不会自动下单） | 手动写 `data/overrides.json` |
   | 已过期 | 过了有效期 / 官网连续 2 次检测不到原文 / 来源连续 2 次不再列出 | 自动 |
6. **历史记录**：`deals` 表保留所有记录（含已过期），`deal_events` 表记录每次「首次发现 / 信息更新 / 状态变更 / 恢复有效」；网页可勾选「显示历史过期记录」，每张卡片可展开历史时间线。
7. **风险标记**：第三方来源统一提示「第三方汇总信息，非服务商官方页面，请以官网结算页为准」；官网核验失败、来源中消失等情况会单独提示。
8. **数据源健康状态**：每次运行记录每个来源的检查时间、HTTP 状态、解析条数、错误信息，网页底部「数据源与最后检查时间」实时展示。

## 二、目录结构

```text
airport-deal-monitor/
├── .github/workflows/monitor.yml   # 每 6 小时 + 手动触发；采集 → 提交 → 发布 Pages
├── monitor.py                      # 采集器（Markdown/RSS/HTML 解析 + 官网核验 + SQLite + JSON 导出）
├── sources.json                    # 第三方公开数据源（GitHub 汇总仓库）
├── official_offers.json            # 海外 VPN 官网免费方案（人工核对后收录，每次运行自动复验）
├── requirements.txt
├── data/
│   ├── deals.db                    # SQLite 数据库（运行后生成并自动提交回仓库）
│   └── overrides.json              # 可选：人工确认「结算页面确认」等
├── web/
│   ├── index.html                  # 中文静态网页
│   └── deals.json                  # 网页数据（每次运行自动生成）
└── README.md
```

## 三、工作原理

```text
GitHub Actions（cron: 17 */6 * * * UTC，每天 4 次 + 可手动 Run workflow）
   └─ collect job（ubuntu-latest，Python 3.12）
        1. pip install -r requirements.txt
        2. python monitor.py
             ├─ 读取 sources.json → 抓取 5 个 GitHub 汇总仓库的 README.md
             ├─ 读取 official_offers.json → 抓取 7 个 VPN 官网页面并核验原文
             ├─ 写入 data/deals.db（SQLite，增量更新，不覆盖历史）
             ├─ 导出 web/deals.json（含统计、来源状态、优惠列表与历史事件）
             └─ 写 GitHub Actions 运行摘要（Actions 页面可见）
        3. 若数据有变化 → git commit & push（提交回 data/deals.db 和 web/deals.json）
        4. 上传 web/ 目录为 Pages artifact
   └─ deploy job → actions/deploy-pages 发布到 https://<用户名>.github.io/airport-deal-monitor/
```

- **数据库不会被覆盖**：每次运行都从仓库里上一次提交的 `data/deals.db` 继续增量更新；`CREATE TABLE IF NOT EXISTS` 不会删表；只有旧版不兼容的 v1 表结构会被迁移重建（原项目未提交过数据库）。
- **不会丢失历史**：即使某个来源永久消失，记录也只是被标记「已过期」，不会删除。
- **失败了也不会破坏数据**：某个来源抓取失败时只记录错误，不会改动该来源已有优惠的状态。

## 四、数据来源说明

### 1. 第三方公开汇总（`sources.json`，`trust: third_party` → 状态「待验证」）

| 来源 | 说明 |
|---|---|
| jctz123/jichangtizi-youhuima | 机场优惠码大全：优惠码表 + 试用机场表 |
| tbnei/JiChangTuiJian（VPSPO） | 每日同步的「最新优惠码动态」表 + 历史过期优惠码表（内容来自其官网公开的机场官方公告整理） |
| everett7623/airport-recommendations-2026 | 机场推荐清单：每个机场的「优惠」行 + 免费试用专区 |
| zuimengyun/pianyijichang | 「注册即送体验」表 + 推荐机场优惠码 |
| Vikutorika/Airports | 个人机场汇总里的免费额度条目 |

第三方汇总可能含推广链接、过期信息或未核实内容，网页已逐条标注来源与风险提示。

### 2. 海外 VPN 官网（`official_offers.json`，`trust: official`）

Proton VPN、hide.me、TunnelBear、ZoogVPN、PrivadoVPN、Windscribe、Hotspot Shield 的官网免费套餐页面。每条都带 `verify_any` 原文短语，每次运行自动重新抓取核验：

- 页面可访问且命中原文 → 「来源页面确认」，更新「最后确认」时间；
- 页面可访问但未命中 → 「待验证」+ 风险提示，连续 2 次未命中 → 「已过期」；
- 页面暂时访问失败（超时/5xx）→ 保留上次状态，只在来源表里显示「失败」。

### 3. 为什么没有直接抓「国内机场官网」？

国内机场官网普遍：域名频繁更换、启用 Cloudflare/JS 人机验证、页面需登录、或条款禁止自动抓取。本项目不绕过这些限制，因此国内机场优惠通过上述每日更新的公开汇总仓库采集（其中 VPSPO 明确说明其优惠码表同步自各机场官网公告）。如果以后想增加某个官网，只需在 `sources.json` 中加一条 `kind: "html"` 并填写 `provider`。

### 4. 新增来源

编辑 `sources.json`（不要改代码）：

```json
{
  "id": "my-source",
  "name": "来源显示名",
  "homepage": "https://github.com/xxx/yyy",
  "url": "https://raw.githubusercontent.com/xxx/yyy/main/README.md",
  "kind": "markdown",
  "region": "国内",
  "trust": "third_party",
  "enabled": true
}
```

- `kind`：`markdown`（Markdown 表格/分节自动解析）、`rss`（RSS/Atom，需同时填 `provider`）、`html`（保守提取）。
- `include_headers` / `include_headers_all`：只解析表头包含指定关键词的表格（避免同一信息在推荐表、新闻表里重复出现）。
- `parse_prose`：`true` 时额外解析「带链接 + 含优惠关键词」的列表行。
- `stale_after_misses`：连续几次检查未在来源中出现后标记过期，默认 2。

## 五、网页功能

- 搜索：服务商、优惠内容、优惠码
- 地区筛选：国内 / 海外
- 优惠类型筛选：免费试用 / 免费套餐 / 新人福利 / 优惠码/折扣 / 限时活动
- 状态筛选：待验证 / 来源页面确认 / 结算页面确认 / 已过期
- 排序：**免费试用优先**（默认）、最新发现、最近确认、即将到期
- 优惠码一键复制：每张卡片都固定显示「优惠码」栏——有码显示优惠码 + 复制按钮，无码显示「无（该优惠无需优惠码，或来源未提供优惠码）」
- 免费试用类卡片额外显示「试用时长」（仅 ≥ 7 天）
- 页面为米白色浅色主题
- 每条优惠展示：来源页面、官网/入口、首次发现时间、最后确认时间、有效期与剩余天数、状态说明、风险提示、历史记录时间线
- 勾选「显示历史过期记录」查看历史优惠
- 底部数据源最后检查状态表

## 六、免费与安全

- GitHub Free + 公共仓库 + 标准 `ubuntu-latest` Runner + GitHub Pages，无任何付费服务、无第三方付费 API、无自建服务器。
- 公共仓库的 GitHub Actions 运行不消耗个人免费额度；工作流限制 `timeout-minutes`，每次运行约 1 分钟以内。
- GitHub 定时任务在高峰期可能延迟甚至偶尔跳过，属于平台行为；需要时在 Actions 页面点「Run workflow」手动触发即可。
- 工作流权限最小化：`contents: write`（提交数据）、`pages: write` + `id-token: write`（发布 Pages）。
- 不在仓库保存账号、密码、Cookie、订阅链接或支付信息；`overrides.json` 只记录优惠状态。

## 七、本地运行（可选）

```bash
pip install -r requirements.txt
python monitor.py
python -m http.server 8000 --directory web   # 浏览器打开 http://localhost:8000
```

需要 Python 3.10+（GitHub Actions 使用 3.12）。

## 八、常见问题

**Actions 里的官网核验失败了？**
GitHub 托管 Runner 在海外，可以正常访问这些 VPN 官网；若某天某官网改版或超时，来源表会显示失败原因，下次运行会自动重试，不会误删已有优惠。

**为什么某条优惠显示「已过期」？**
三种原因：有效期已过、官网页面连续 2 次检测不到原文、来源页面连续 2 次不再列出该条。可在网页展开卡片看「历史记录」里的具体原因。

**想人工确认某条优惠？**
把 `web/deals.json` 里该条优惠的 `id` 写入 `data/overrides.json`：

```json
{ "3f2a9c1b7d4e5f60": { "status": "结算页面确认", "note": "2027-01-02 在官网结算页看到折扣生效" } }
```

下次运行会更新状态并记录「人工确认」事件。本项目不会代替你下单。

**免责声明**
仅用于整理公开优惠信息。请遵守当地法律法规与网站服务条款，理性消费、优先月付，避免大额年付。
