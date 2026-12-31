# 全网类目招商与 TOP 商家建联引擎（`taobao-tmall-top-merchants` v2.0）

SkillHub ID **`10749`** 原位大版本升级（向后 100% 兼容 v1.x 全部脚本、6 表招商簿、用户指定名单、审核筛选与区域产业带走访模式）。

输入一个**类目关键词**（如“按摩梳”“泡脚桶”“磁吸充电宝”），即可一键完成智能词表扩展、**淘宝 / 天猫 / 抖音 / 拼多多** 跨平台并行发现、SQLite WAL 共享缓存、**四泳道异步联系瀑布流**（风鸟 ∥ 企查查 ∥ 百度聚合卡 ∥ 官网/黄页纯 HTTP 并发）、**三级主体溯源**（店铺执照方 → 品牌/商标方 → 生产工厂）、跨平台同主体归一化与 **2 表极简招商拨打清单**（可选 `--full-workbook` 8 表审计版）交付。

## v2.0 核心升级亮点

1. **极简一键入口（`scripts/run_category.py`）**：
   ```powershell
   # 先 dry-run 预览多平台词表、排除规则与尼斯分类（零浏览器调用）
   python -X utf8 scripts/run_category.py "泡脚桶" --platforms taobao,tmall,douyin,pdd --exclude-electric --plan-only

   # 全网一键并发发现 + 官方无滑块亮照主体核验 + 三级找号瀑布流 + 2 表极简招商拨打表交付
   python -X utf8 scripts/run_category.py "按摩梳" --platforms taobao,tmall,douyin,pdd --top 15 --shared-cache

   # 零风控本地导入双轨（适用抖音/拼多多导出清单）
   python -X utf8 scripts/run_category.py "沐浴洗漱" --import-file douyin=shops.json --platforms douyin

   # 人工处理完登录/验证码门禁后精准续跑（已查主体/店铺 0 秒命中 SQLite 缓存）
   python -X utf8 scripts/run_category.py "按摩梳" --job-dir work/按摩梳 --resume
   ```
2. **多平台插件化 Provider 架构（`scripts/providers/`）**：
   - `taobao_tmall`：WebCLI 隔离后台页 + `mtop` 搜索 + 店内抽样 + **2026 淘宝/天猫官方 `gov-business-entities` 无滑块亮照页**（直接读取真实营业执照企业全称，并准确区分无企业亮照的淘宝个人 C 店；严禁默认百度瞎猜；销量口径：`淘宝/天猫付款人数展示下限`）。
   - `douyin`：抖店网页只读采集 + 链接/榜单导入双轨 + 壳公司自动三级溯源（销量口径：`抖店展示已售`）。
   - `pinduoduo`：已登录页只读观察 + 本地导出导入双轨，绝不逆向/伪造 `anti-content`（销量口径：`拼多多已拼件数（累计展示口径）`）。
   - 预留 `1688` 与 `xiaohongshu` 协议桩与导入解析器，支持后续无缝插拔。
3. **提速数量级跃升**：
   - 统一 `scripts/webcli_runtime.py`（Windows 直连 `node` + `@jd/webcli` 入口 + 可选 `webcli-browser-runtime` preload，强制 `WEBCLI_WINDOW=background`）；
   - `asyncio` 跨平台发现并行 + 生产者-消费者流式下推 + 四泳道异步找号（单站内严守礼貌间隔）；
   - `scripts/cache_db.py` 本地持久化 **SQLite WAL 8 表共享库**（店铺 24h / 主体 7d / 电话 24h TTL、跨进程节流锁、风鸟 50/日配额计数、企查查 3 空页熔断、集中门禁待办队列）；
   - 复用经过审查的开源库：`python-phonenumbers`（Apache-2.0，**0ms 纯离线全国手机与固话归属地校验**）、`httpx` + `beautifulsoup4`（官网/黄页异步并发）、`pypinyin` + `rapidfuzz`（营业执照 OCR 同音/形近错字识别）与纯 Python GB 32100-2015 统一社会信用代码校验。
4. **智能化跃升**：
   - `scripts/category_planner.py`：内置 10 大高频招商类目词库 + 通用类目启发式扩展，自动生成多平台检索词、配件/电动排除词与价格引流异常识别；
   - `scripts/public_phone_hunt.py` v2：基于最大兼容团（Bron-Kerbosch）解决碎片聚类冲突，自动识别代记账/多企共用号与跨省号段异常，严格执行 2026-10-11 校准规则（邮箱 11 位前缀 + 企查查 3 位前缀不升格已核验），逐号码输出 A/B/C/D 置信度与角色化开场话术；
   - `scripts/entity_rollup.py` + `scripts/build_workbook.py --v2` + `scripts/verify_job.py --v2`：按 18 位有效信用代码归并跨平台同主体/同品牌方店铺，默认交付人人秒懂的 **2 表极简招商拨打表**（`招商拨打清单` + `核对与淘汰明细`），支持 `--full-workbook` 输出 8 表深度审计版与 `--legacy-workbook` 保留原 6 表兼容。

## 安装与自检

推荐通过 SkillHub ID `10749` 安装或原地升级：

```text
请根据 https://o2.jd.com/install-skill.md，安装 skillId 10749@最新版本，然后帮我查“按摩梳”全网 TOP 商家联系方式
```

```bash
o2 launch oxygenskills -- add 10749
powershell -ExecutionPolicy Bypass -File scripts/bootstrap.ps1
```

可选推荐加速依赖（未安装时所有模块均自动优雅降级，不影响基础运行）：

```bash
pip install phonenumbers httpx beautifulsoup4 pypinyin rapidfuzz
```

## 经典模式（全部保留兼容）

- **用户指定名单模式**：直接输入店名/链接/表格，不重新采淘宝，详见 `references/workflow.md`。
- **审核筛选模式**：`powershell -ExecutionPolicy Bypass -File scripts/bootstrap.ps1 -AuditOnly` 后运行 `scripts/review_workbook.py`（先 `--dry-run`），详见 `references/review-mode.md`。
- **区域产业带走访模式**：运行 `scripts/local_belt_discovery.py`，详见 `references/local-belt-visit.md`。
- **付费 API 双源模式（需明确授权）**：仅在用户明确授权后启用 `--mode paid-api --allow-paid-api` 或 `bootstrap.ps1 -AllowPaidApi`，经 `scripts/configure_enterprise_keys.py` 隐藏输入配置企查查（<https://agent.qcc.com/profile/api-key>）与风鸟（<https://www.riskbird.com/center/apiKey>）私有 Key。

## 测试与打包验收

```powershell
python -X utf8 -B -m unittest discover -s tests -v
python -X utf8 -B scripts/package_skill.py --output skillhub-package
```

同步更新、JoyCode 副本保护与回滚规则见 `references/maintenance.md`；仓库工程手册见 `AGENTS.md`。
