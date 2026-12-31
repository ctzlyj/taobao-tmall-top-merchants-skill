# AGENTS.md — 仓库工程手册与避坑索引

本文件面向维护与使用本仓库的 AI Agent 及开发者，确保新会话零摸索复用既有脚本与合规基线。**严禁在本文件写入个人路径、盘符、密钥、Cookie 或固定本地端口。**

## 1. 核心架构与脚本入口

| 模块 | 职责 | 入口 |
|---|---|---|
| 一键全网招商总控 | 单命令串联词表规划、跨平台并发发现、流式四泳道找号、主体归并、8 表作战簿与 `--resume` 续跑 | `scripts/run_category.py` |
| 智能类目理解与纯度打分 | 10 大高频类目库 + 通用类目启发式扩展、多平台检索词、配件/电动排除与引流价异常识别 | `scripts/category_planner.py` |
| 多平台 Provider 插件层 | 淘宝/天猫、抖音（双轨）、拼多多（双轨）、1688/小红书扩展桩，统一 `(platform, shop_key)` | `scripts/providers/` |
| 四泳道找号与三级瀑布流 | 风鸟 ∥ 企查查 ∥ 百度聚合卡 ∥ 官网/黄页异步并发，自动下钻 执照方→品牌方→工厂 | `scripts/phone_collectors.py`、`scripts/contact_waterfall.py` |
| 跨平台归并与 2/8 表作战簿 | 按 GB 32100-2015 有效 USCC 归并跨平台主体，默认生成人人秒懂的 2 表极简作战簿（`招商拨打清单` + `核对与淘汰明细`），支持 `--full-workbook` 8 表审计版与 `--legacy-workbook` 6 表兼容版 | `scripts/entity_rollup.py`、`scripts/build_workbook.py`、`scripts/verify_job.py` |
| 统一 WebCLI 运行时 | 跨平台直连 `node` + `@jd/webcli`（避开 Windows `.cmd` 包装与 30s 重派缺陷），强制 `WEBCLI_WINDOW=background` 与域名隔离 Session | `scripts/webcli_runtime.py` |
| SQLite WAL 持久化库 | 跨任务店铺/主体/电话观测缓存（24h/7d TTL）、跨进程节流锁、风鸟/企查查配额与集中门禁队列 | `scripts/cache_db.py` |
| 离线身份与号段校验 | GB 32100-2015 统一社会信用代码校验/区划解析、`phonenumbers` 0ms 离线号段归属地、同音字/模糊名匹配与特别区（如杭州湾新区→宁波）修正 | `scripts/cn_identity.py` |
| 企业浏览器执行器 | 默认零付费网页模式，经风鸟适配器读详情并逐号码核验联系人证据 | `scripts/enterprise_pipeline.py`、`scripts/browser_enterprise.py` |
| 公开碎片找号校验 | 会员墙场景下多免费公开源遮罩碎片交叉验证、信用代码子串剔除、邮箱线索分离 | `scripts/public_phone_hunt.py` |
| 淘天发现与审计 | 关键词发现、店名反聚合样本初筛、店铺身份与天猫 `liangzhao.htm` 执照页抓取 | `scripts/mine_taobao.py`、`scripts/audit_shops.py`、`scripts/audit_storefronts.py` |
| 区域产业带走访 | 企查查检索 + 风鸟详情/IP商标 + 公开找号 + 可选 `--allow-paid-api` 兜底 | `scripts/local_belt_discovery.py` |
| 审核筛选与工作簿交付 | 审核表回填、招商表构建（含固定公式缓存）与独立回读验收 | `scripts/review_workbook.py`、`scripts/build_workbook.py`、`scripts/verify_job.py` |
| 洁净发布打包 | 排除缓存/运行产物/个人路径，构建 SkillHub `10749` 发布包 | `scripts/package_skill.py` |

## 2. 常用验证命令

```powershell
# 全量 Python 离线回归（必须 100% 通过）
python -X utf8 -B -m unittest discover -s tests -v

# 洁净打包校验（扫描个人路径、缓存、UTF-8 BOM、SKILL.md < 6000 字符）
python -X utf8 -B scripts/package_skill.py --output skillhub-package

# 配套风鸟适配器单测与离线浏览器夹具冒烟
node --test <riskbird-adapter-dir>/company.test.js
node tests/browser_fixture_smoke.mjs <playwright-runtime-root> <riskbird-adapter-dir>/company-core.js <out-dir>/browser-fixture.json
```

## 3. 必守红线与实战避坑清单

1. **合规与零造假红线**：
   - 浏览器只读 + 免费公开源默认优先；所有付费入口（`enterprise_pipeline.py --mode paid-api`、`enrich_companies.py`、`run_fengniao.py`、`crosscheck_trademarks.py`、`local_belt_discovery.py contact-fallback`）必须显式传入 `--allow-paid-api`。
   - 绝不绕过登录墙/验证码/滑块/会员墙，绝不导出或落盘 Cookie/Token/API Key；登录/验证码受限必须明确升级为人工门禁，不得误报成“无电话”。
   - 证据优先级：`平台营业执照 > 信用代码逐字一致 > 商标/官网 > 名称相似 > 电话邮箱`；11 位手机形态邮箱前缀 + 企查查 3 位前缀仅作线索，**不得**升格为已核验电话；法人不等于号码使用人。
2. **Windows PowerShell 5.1、WebCLI 与防风控实战避坑**：
   - `.ps1` 脚本必须带 **UTF-8 BOM**，否则 PowerShell 5.1 按 GBK 解析截断中文。
   - 禁止通过 `cmd.exe` / `.cmd` shim 传递含 `||`/`=>`/`()` 的 JS 给 WebCLI，统一走 `scripts/webcli_runtime.py`。
   - **Windows 瞬态子进程回收守护进程**：普通一次性命令拉起的 `webcli daemon` 会在命令退出时被 Windows Job Object 回收导致 Chrome 扩展长期断连；批量抓取前须以独立常驻后台进程启动 `@jd/webcli` `daemon.js` 并确认 `extensionConnected: true`。
   - **淘宝/天猫 2026 官方无滑块亮照页（`gov-business-entities`）与 MTOP 控频**：
     - 实测旧入口 `zhaoshang.tmall.com/maintaininfo/liangzhao.htm` 会即时弹滑块，但淘宝/天猫 2026 法定亮照公示页 `https://huodong.taobao.com/wow/tbiz/pegasus-project/gov-business-entities/home?sellerId=<数字sellerId>` 对**天猫与淘宝店铺均零滑块直出真实营业执照经营主体全称**（且淘宝个人 C 店会如实返回空主体，可直接识别为 `individual_c_store`）。从店铺页提取数字 `sellerId`（`window.shop_config.userId` / HTML 正则 / `mtop.taobao.shop.simple.fetch` 资源 URL）后直接访问该页，**严禁跳过营业执照并用店名去百度盲猜公司**！
     - 实测 `s.taobao.com` 单 20 分钟窗口约 50~55 次搜索页即触顶风控；默认单店精确审计 `audit_pages=1` + 随机抖动节流，发现结果落盘 SQLite 支持 `--use-discovered-cache` 零请求复用。
   - **百度候选主体噪声、假座机占位号与地址区划误判**：百度摘要常含“品牌隶属于XX公司”前缀、跨行业无关公司（食品/酒业/电器）、英文品牌侧边栏串扰、占位/截断座机（如 `020-88888888`、杭州 7 位 `0571-8886666`、青岛 7 位 `0532-8780790`）及“浙江省台州市...山西村”类村路名撞省陷阱；`phone_collectors` 已做隶属拆分、跨行业/英文品牌过滤与 6 连号/8 位大城市固话长度拦截，`cn_identity.classify_city_from_address` 已按全称优先+最早位置+有效 USCC 省码校核。
   - 风鸟详情 URL 必须先剥离 `fuzzyId`/`position` 等搜索跟踪参数，仅保留 `entid`，否则适配器报 `INVALID_REQUEST`。
   - 企查查免费账号搜索约 13~20 次可能出现连续空白页（`bodyLength=0`）软限流，连续 3 次空白即整泳道熔断切流（已实测零崩溃切换至风鸟+百度）；企查查相邻卡可能污染 `12` 开头高校/事业单位信用代码，用 `cn_identity.decode_uscc()` 自动拦截。
   - 风鸟单日免费查询配额 50 次，详情/IP 导航间隔 `>= 20s`，高价值目标优先消费配额。
3. **同步与发布纪律**：
   - 源码仓库为唯一真相源；运行时安装目录（如 `~/.joycode/skills/taobao-tmall-top-merchants`）保留历史 `work/` 且内部 `.git` 可能滞后，同步时**严禁**执行 `git pull/checkout/reset` 或整目录覆盖，按 `references/maintenance.md` 执行三方哈希增量同步。
   - 未经用户明确要求，不自动执行 `git commit`、`git push` 或 SkillHub 发布。
