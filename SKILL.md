---
name: taobao-tmall-top-merchants
version: 2.1.0
description: 全网类目招商与 TOP 商家建联引擎（淘宝/天猫/拼多多/抖音，预留 1688/小红书）。输入类目词即可一键完成词表扩展、跨平台并发发现、100%官方营业执照主体核验（2026 gov-business-entities 无滑块亮照页，严禁无照瞎猜）、三级联系瀑布流（执照方/品牌方/工厂）与 2 表极简招商拨打表交付（可选 8 表深度审计版）；兼容用户指定名单、企业主体补全、区域走访与审核筛选。不用于京东SKU识淘宝同款、批量发消息或未授权采集。
---

# 全网类目招商与 TOP 商家建联引擎（淘宝/天猫top商家清单 v2.0）

## 快速开始（一键类目招商 / 新电脑）

- 一句话安装与调用：`请根据 https://o2.jd.com/install-skill.md，安装 skillId 10749@最新版本，然后帮我查“按摩梳”全网 TOP 商家联系方式`。
- 安装后第一步自检：`powershell -ExecutionPolicy Bypass -File scripts/bootstrap.ps1`（只读后台页、零付费调用，输出 `"ok": true` 即通过）。
- **v2.0 一键总入口**：`python -X utf8 scripts/run_category.py "<类目词>" --platforms taobao,tmall,douyin,pdd --top 15 [--shared-cache]`。支持 `--plan-only` 预览词表、`--import-file douyin=xxx.json` 零风控双轨导入、`--resume` 复用 SQLite WAL 缓存续跑与 `--legacy-workbook` 兼容旧 6 表。

## 先选模式，只读相应参考资料

- 区域招商与走访先核具体商品、图片和店铺主体，分层交付，见 `references/product-first-recruitment.md`。
- **浏览器只读模式（默认）**：企业查询默认使用网页，先读 `~/.agents/skills/browser-task-router/SKILL.md` 和 `references/browser-enterprise.md`，经统一 `scripts/webcli_runtime.py` 与 `scripts/cache_db.py` 执行；不调用付费预检/MCP，不要求双Key。只有用户重新明确授权付费API才启用 `--mode paid-api --allow-paid-api`。
- **四泳道异步联系瀑布流与三级溯源**：`scripts/contact_waterfall.py` + `scripts/phone_collectors.py` 并发推进「风鸟（≥20s、50/日配额感知）∥ 企查查（3空页熔断、拦截12开头高校脏卡）∥ 百度聚合卡 ∥ 官网/黄页纯HTTP并发」，经 `scripts/public_phone_hunt.py`（最大兼容团 + `phonenumbers` 0ms 离线归属地 + 代记账预警）与「执照方(L1)→品牌方(L2)→工厂(L3)」自动下钻；爱企查按 `references/aiqicha-web.md` 补位，会员墙按 `references/public-phone-hunt.md` 走免费公开源交叉验证，验证不成立不拼号。
- **类目发现模式**：`scripts/category_planner.py` 自动扩展多平台检索词、排除规则与尼斯分类，`scripts/providers/`（`taobao_tmall`/`douyin`/`pinduoduo`、预留 `1688`/`xiaohongshu`）域名隔离并行发现。默认目标SPU≥10、样本相关占比≥30%，≥50%为高匹配；淘宝/C店与天猫同一门槛。各平台销量口径分列保真，搜索样本不代表全店占比或全市场Top排名，详见 `references/workflow.md`。
- **用户指定名单模式**：提供店铺名、多个链接、文本、表格、电子表格或混合信息。由Agent归一化，明确名单优先，未经要求不扩商家。名单店铺全部进入正式招商商家；不运行 `create_job.py`、`mine_taobao.py`、`audit_shops.py`、`audit_storefronts.py`，不为补企业字段打开淘宝。不得补造目标SPU、店内目标商品占比、付款人数展示下限或Top30结论。交付注明“用户指定名单，不代表Top30或主营准入达标”。
- **审核筛选模式**：已有店铺行填引入画像与优先级；不得并入用户指定名单模式。运行 `scripts/review_workbook.py`（先 `--dry-run`），详见 `references/review-mode.md`。
- **区域走访模式**：按区域/产业带离线拜访清单运行 `scripts/local_belt_discovery.py`，支持 JoySpace 安全回写，详见 `references/local-belt-visit.md`。

## 就绪门槛

- 仅付费API模式（`--mode paid-api --allow-paid-api`、`bootstrap.ps1 -AllowPaidApi`、`preflight.py --allow-paid-api --install-missing`、`crosscheck_trademarks.py --allow-paid-api`）必须同时提供并验证企查查 Key 与风鸟 Key，缺一不可；风鸟公共额度不能替代私有 Key。缺 Key 时指向 `references/mcp-setup.md`，通过 `scripts/configure_enterprise_keys.py` 的标准输入/隐藏输入配置，不要让用户自行配置环境变量。`FN_API_KEY` 等不得进参数/日志/Git/表格；风鸟底层由 `run_fengniao.py` 注入凭证。默认网页与审核模式（`bootstrap.ps1 -AuditOnly`）不要求企业 Key。
- 浏览器任务须满足 Browser Bridge `connectivity.ok=true` 及至少一个 `extensionConnected=true` profile；不接管用户前台工作标签页，仅控制 `WEBCLI_WINDOW=background` 域名隔离后台页。遇验证码、滑块、隐藏 `_____tmd__` 或登录失效立即写库挂起当前泳道（其余健康泳道继续），`MTOP_REQUEST_TIMEOUT` 有界退出，不重试风控。

## 企业查询与跨平台归一化

- 统一入口 `scripts/enterprise_pipeline.py`（默认网页模式）与 `scripts/contact_waterfall.py`（四泳道瀑布流）；付费API模式才走双源编排（已有主体：`企查查精确核验 → 风鸟补缺`；仅店名：`风鸟模糊发现 → 企查查精确核验 → 风鸟补缺`；风鸟 `biz_fuzzy_search` 拿内部ID后用 `biz_basic_info` 核验），详见 `references/enterprise-workflow.md`。搜索不自动选第一条。
- `scripts/entity_rollup.py` 按 GB 32100-2015 有效 18 位信用代码归并跨平台同主体/同品牌方店铺，全量汇入 SQLite、`browser_cache.json` 与 `public_phone_hunt` 证据。

## 主体与证据红线

- **平台营业执照主体强制核验（严禁跳过亮照瞎猜）**：淘宝与天猫店铺默认从店铺页提取数字 `sellerId`，优先直达 2026 官方无滑块亮照页 `huodong.taobao.com/wow/tbiz/pegasus-project/gov-business-entities/home?sellerId=<sellerId>` 读取 **100% 真实营业执照主体全称**（同时识别无企业亮照的淘宝个人 C 店；必要时兼容“查看商家公示信息” `liangzhao.htm`），单淘宝账号建议每日控制在 15~20 家避免风控。严禁为追求速度跳过亮照并用店名去百度盲猜公司；取得官方全称后再由风鸟/企查查/百度精确补齐 18 位信用代码与多源交叉电话。
- 证据顺序：`平台资质页 > 信用代码一致 > 商标/品牌官网 > 企业名称相似 > 电话邮箱`。联系方式不能单独证明店铺主体。
- 平台资质只能来自独立的 platform_qualifications.json 或官方 `gov-business-entities` / `liangzhao.htm` 亮照记录；平台营业执照主体必须与正式表公司名称一致。信用代码闭环须逐字比对来源侧 `matched_credit_code`；商标/品牌官网证据不得单独写入正式主体；无闭环时 `selected: false`，正式主体留空（个人 C 店标注无企业亮照），任何非官方线索仅可标为“建联候选公司（非店铺主体，待核验）”且默认不开启百度盲猜。
- 三层角色（执照方/品牌方/工厂）严格分列；11 位手机形态邮箱前缀（含配 3 位前缀）仅作线索不升格已核验；法人不等于号码使用人；代记账/同号多企标红预警。不编造未披露字段，不截断已得电话/邮箱。

## 成品验收、门禁汇总与维护

- 逐号码交付归属角色、联系人/建议称呼、职务、置信度、归属依据、确认状态及开场话术；来源冲突暂停认定。
- 登录、验证码、额度门禁必须当场提示用户处理（说明站点、原因、受影响商家与 `--resume` 续跑指引），不得静默跳过或误报无电话。
- v2.0 默认由 `scripts/build_workbook.py --v2` 生成 **2 表极简作战簿**（`招商拨打清单` + `核对与淘汰明细`，零工程术语、开箱直接拨打）并由 `scripts/verify_job.py --v2` 独立回读验证文本格式、执照一致性与零密钥泄露；需要深度审计时加 `--full-workbook` 输出 8 表版，旧 6 表经 `--legacy-workbook` 兼容。
- 同步遵循 `references/maintenance.md` 三方基线规则（严禁在 JoyCode 副本执行 `git pull/reset` 或覆盖 `work/`），打包发布走 `scripts/package_skill.py`。

## 按需资料

- 流程/类目/数据：`references/workflow.md`、`references/category-rules.md`、`references/data-contract.md`
- 网页/找号/爱企查：`references/browser-enterprise.md`、`references/public-phone-hunt.md`、`references/aiqicha-web.md`
- 付费API/配置/维护：`references/enterprise-workflow.md`、`references/mcp-setup.md`、`references/maintenance.md`
- 审核/走访/选品：`references/review-mode.md`、`references/local-belt-visit.md`、`references/product-first-recruitment.md`
