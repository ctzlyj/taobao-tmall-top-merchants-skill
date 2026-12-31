import asyncio
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import cn_identity
import run_category
from contact_waterfall import ContactWaterfallEngine
from providers.base import (
    GateEvent,
    PlatformCapability,
    PlatformProvider,
    ProviderGateError,
    QualificationRecord,
    ShopCandidate,
    make_shop_key,
)


VALID_USCC_A = cn_identity.compute_uscc_with_check_digit("91330303MAKLJH1RX")
VALID_USCC_BRAND = cn_identity.compute_uscc_with_check_digit("91310112MA1GCBFX4")
VALID_USCC_SHELL = cn_identity.compute_uscc_with_check_digit("91331002MADPQ8YP8")


class FakeProvider(PlatformProvider):
    def __init__(self, platform_code, display_name, sales_label, candidates=None, quals=None, fail_gate=False):
        self.capability = PlatformCapability(
            platform=platform_code,
            display_name=display_name,
            implemented=True,
            supports_discovery=True,
            supports_audit=True,
            supports_qualification=True,
            supports_import=True,
            sales_metric_label=sales_label,
        )
        self._candidates = candidates or []
        self._quals = quals or {}
        self._fail_gate = fail_gate
        self.discover_calls = 0

    async def discover(self, plan, max_shops=15, session=None, db=None, job_id=""):
        self.discover_calls += 1
        if self._fail_gate:
            gate = GateEvent(
                site=self.capability.platform,
                reason="AUTH_REQUIRED",
                action="login",
                job_id=job_id,
                message=f"请先登录{self.capability.display_name}",
            )
            if db is not None:
                db.enqueue_gate(job_id, gate.site, gate.action, gate.reason, message=gate.message)
            raise ProviderGateError(gate)
        return self._candidates[:max_shops]

    async def audit_shop(self, candidate, plan, session=None, db=None, job_id=""):
        return {
            "platform": candidate.platform,
            "shop_key": candidate.shop_key,
            "shop_name": candidate.shop_name,
            "shop_url": candidate.shop_url,
            "brand": candidate.brand,
            "shop_type": candidate.shop_type or f"{candidate.platform}店",
            "target_spu": 16,
            "exact_shop_spu_seen": 20,
            "target_share": 0.80,
            "passes_minimum": True,
            "match_grade": "高匹配",
            "sales_value": candidate.sales_lower_bound or 15000,
            "sales_metric_label": self.capability.sales_metric_label,
        }

    async def fetch_qualification(self, candidate, session=None, db=None, job_id=""):
        return self._quals.get(candidate.shop_key)

    def import_records(self, rows, plan):
        return [], []


class FakeCollector:
    def __init__(self, responses):
        self.responses = responses
        self.calls = 0

    async def fetch(self, entity, *args, **kwargs):
        self.calls += 1
        key = entity.get("credit_code") or entity.get("company_name") or ""
        return self.responses.get(key, {"status": "not_found", "fragments": [], "emails": []})


class RunCategoryTests(unittest.TestCase):
    def test_plan_only_cli_writes_job_json_without_browser(self):
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp) / "paojiaotong"
            completed = subprocess.run(
                [
                    sys.executable, "-X", "utf8",
                    str(ROOT / "scripts" / "run_category.py"),
                    "泡脚桶",
                    "--platforms", "taobao,tmall,douyin,pdd",
                    "--job-dir", str(job_dir),
                    "--exclude-electric",
                    "--plan-only",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
            payload = json.loads(completed.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["mode"], "plan_only")
            self.assertEqual(payload["category"], "泡脚桶")
            self.assertTrue((job_dir / "job.json").is_file())
            self.assertTrue(payload["plan"]["exclude_electric"])
            self.assertIn("douyin", payload["plan"]["platform_queries"])

    def test_end_to_end_multi_platform_streaming_rollup_and_verified_v2_workbook(self):
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp) / "comb_job"
            db_path = Path(tmp) / "shared.db"

            tmall_key = make_shop_key("tmall", shop_id="tm_101", shop_name="清风官方旗舰店")
            dy_key = make_shop_key("douyin", shop_id="dy_201", shop_name="清风个护抖店")
            dy_shell_key = make_shop_key("douyin", shop_id="dy_202", shop_name="新锐沐浴旗舰店")

            tmall_cand = ShopCandidate(
                platform="天猫", shop_key=tmall_key, shop_name="清风官方旗舰店",
                shop_id="tm_101", shop_url="https://qingfeng.tmall.com",
                brand="清风", shop_type="天猫旗舰店", sales_lower_bound=23000,
            )
            dy_cand1 = ShopCandidate(
                platform="抖音", shop_key=dy_key, shop_name="清风个护抖店",
                shop_id="dy_201", shop_url="https://haohuo.jinritemai.com/shop/201",
                brand="清风", shop_type="抖店旗舰店", sales_lower_bound=58000,
            )
            dy_cand2 = ShopCandidate(
                platform="抖音", shop_key=dy_shell_key, shop_name="新锐沐浴旗舰店",
                shop_id="dy_202", shop_url="https://haohuo.jinritemai.com/shop/202",
                brand="新锐", shop_type="抖店旗舰店", sales_lower_bound=12000,
            )

            quals = {
                tmall_key: QualificationRecord(
                    platform="天猫", shop_key=tmall_key, shop_name="清风官方旗舰店",
                    status="verified", source_url="https://zhaoshang.tmall.com/maintaininfo/liangzhao.htm?x=1",
                    company_name="温州清风电器科技有限公司", credit_code=VALID_USCC_A,
                    credit_code_valid=True, legal_person="林一", address="浙江省温州市龙湾区工业园1号",
                    brand="清风",
                ),
                dy_key: QualificationRecord(
                    platform="抖音", shop_key=dy_key, shop_name="清风个护抖店",
                    status="verified", source_url="https://haohuo.jinritemai.com/license/201",
                    company_name="温州清风电器科技有限公司", credit_code=VALID_USCC_A,
                    credit_code_valid=True, legal_person="林一", address="浙江省温州市龙湾区工业园1号",
                    brand="清风",
                ),
                dy_shell_key: QualificationRecord(
                    platform="抖音", shop_key=dy_shell_key, shop_name="新锐沐浴旗舰店",
                    status="verified", source_url="https://haohuo.jinritemai.com/license/202",
                    company_name="台州新设电商有限公司", credit_code=VALID_USCC_SHELL,
                    credit_code_valid=True, legal_person="周二", address="浙江省台州市椒江区1号",
                    brand="新锐",
                    brand_owner="上海新锐品牌管理有限公司",
                    brand_owner_credit=VALID_USCC_BRAND,
                    brand_owner_legal="王三",
                ),
            }

            providers = {
                "taobao_tmall": FakeProvider("taobao_tmall", "淘宝/天猫", "淘宝/天猫付款人数展示下限（非月销）", [tmall_cand], quals),
                "douyin": FakeProvider("douyin", "抖音", "抖店展示已售（非淘宝付款下限）", [dy_cand1, dy_cand2], quals),
            }

            rb_collector = FakeCollector({
                VALID_USCC_A: {
                    "status": "ok",
                    "fragments": [{"value": "13958881234", "source": "riskbird_web", "source_url": "https://www.riskbird.com/ent/a.html"}],
                    "emails": ["sales@qingfeng-example.cn"],
                },
                VALID_USCC_SHELL: {"status": "not_disclosed", "fragments": [], "emails": []},
                VALID_USCC_BRAND: {
                    "status": "ok",
                    "fragments": [{"value": "1381666****", "source": "riskbird_web", "source_url": "https://www.riskbird.com/ent/b.html"}],
                    "emails": [],
                },
            })
            baidu_collector = FakeCollector({
                VALID_USCC_A: {
                    "status": "ok",
                    "fragments": [{"value": "1395888****", "source": "aiqicha_card", "source_url": "https://www.baidu.com/s?wd=a"}],
                    "emails": [],
                },
                VALID_USCC_BRAND: {
                    "status": "ok",
                    "fragments": [{"value": "****6669988", "source": "yellowurl", "source_url": "https://www.baidu.com/s?wd=b"}],
                    "emails": [],
                },
            })

            summary = asyncio.run(
                run_category.run_category_async(
                    category="按摩梳",
                    job_dir=job_dir,
                    platforms=["taobao_tmall", "douyin"],
                    top=15,
                    cache_db_path=db_path,
                    providers_override=providers,
                    waterfall_factory=lambda db: ContactWaterfallEngine(
                        db, riskbird_collector=rb_collector, baidu_collector=baidu_collector
                    ),
                )
            )
            self.assertTrue(summary["ok"])
            self.assertTrue(summary["verified"])
            self.assertEqual(summary["formal_shops"], 3)
            # 清风天猫 + 清风抖音归并成 1 组，新锐抖音独立 1 组 -> 共 2 组
            self.assertEqual(summary["merchant_groups"], 2)
            # 2 组均拿到 A 级跨源核验可拨电话（其中新锐通过 Tier 2 品牌方溯源拿到！）
            self.assertEqual(summary["callable_ab_groups"], 2)
            self.assertTrue(Path(summary["workbook"]).is_file())
            self.assertTrue((job_dir / "run_summary.json").is_file())

    def test_gate_in_one_platform_does_not_block_healthy_platform_and_resume_uses_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp) / "gate_job"
            db_path = Path(tmp) / "shared.db"
            tmall_key = make_shop_key("tmall", shop_id="tm_301", shop_name="稳健旗舰店")
            tmall_cand = ShopCandidate(
                platform="天猫", shop_key=tmall_key, shop_name="稳健旗舰店",
                shop_id="tm_301", shop_url="https://wenjian.tmall.com",
                brand="稳健", sales_lower_bound=18000,
            )
            quals = {
                tmall_key: QualificationRecord(
                    platform="天猫", shop_key=tmall_key, shop_name="稳健旗舰店",
                    status="verified", source_url="https://zhaoshang.tmall.com/maintaininfo/liangzhao.htm?x=3",
                    company_name="温州稳健科技有限公司", credit_code=VALID_USCC_A,
                    credit_code_valid=True, address="浙江省温州市龙湾区2号",
                )
            }
            rb1 = FakeCollector({
                VALID_USCC_A: {
                    "status": "ok",
                    "fragments": [{"value": "13958881234", "source": "riskbird_web"}],
                    "emails": [],
                }
            })
            providers_wave1 = {
                "taobao_tmall": FakeProvider("taobao_tmall", "淘宝/天猫", "淘宝/天猫付款人数展示下限（非月销）", [tmall_cand], quals),
                "douyin": FakeProvider("douyin", "抖音", "抖店展示已售（非淘宝付款下限）", fail_gate=True),
            }
            summary1 = asyncio.run(
                run_category.run_category_async(
                    category="按摩梳",
                    job_dir=job_dir,
                    platforms=["taobao_tmall", "douyin"],
                    cache_db_path=db_path,
                    providers_override=providers_wave1,
                    waterfall_factory=lambda db: ContactWaterfallEngine(db, riskbird_collector=rb1),
                )
            )
            self.assertTrue(summary1["ok"])
            self.assertEqual(summary1["formal_shops"], 1)
            self.assertEqual(len(summary1["pending_gates"]), 1)
            self.assertEqual(summary1["pending_gates"][0]["site"], "douyin")

            # Resume after user unlocks Douyin -> Tmall entity hits SQLite cache (rb2.calls == 0 for VALID_USCC_A!)
            rb2 = FakeCollector({})
            providers_wave2 = {
                "taobao_tmall": FakeProvider("taobao_tmall", "淘宝/天猫", "淘宝/天猫付款人数展示下限（非月销）", [tmall_cand], quals),
                "douyin": FakeProvider("douyin", "抖音", "抖店展示已售（非淘宝付款下限）", [], {}),
            }
            summary2 = asyncio.run(
                run_category.run_category_async(
                    category="按摩梳",
                    job_dir=job_dir,
                    platforms=["taobao_tmall", "douyin"],
                    cache_db_path=db_path,
                    resume=True,
                    providers_override=providers_wave2,
                    waterfall_factory=lambda db: ContactWaterfallEngine(db, riskbird_collector=rb2),
                )
            )
            self.assertTrue(summary2["ok"])
            self.assertGreaterEqual(summary2["cache_hits"], 1)
            self.assertEqual(rb2.calls, 0)
            self.assertEqual(summary2["pending_gates"], [])

    def test_import_file_mode_runs_zero_browser_discovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp) / "import_job"
            db_path = Path(tmp) / "shared.db"
            dy_import = Path(tmp) / "douyin_shops.json"
            dy_import.write_text(
                json.dumps({
                    "shops": [{
                        "shop": "导入抖店旗舰店",
                        "brand": "导入品牌",
                        "license_entity": "温州导入电子有限公司",
                        "credit_code": VALID_USCC_A,
                        "legal": "赵四",
                        "phones": ["13958886666"],
                    }]
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            summary = asyncio.run(
                run_category.run_category_async(
                    category="按摩梳",
                    job_dir=job_dir,
                    platforms=["douyin"],
                    cache_db_path=db_path,
                    import_files={"douyin": str(dy_import)},
                    waterfall_factory=lambda db: ContactWaterfallEngine(db),
                )
            )
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["formal_shops"], 1)
            self.assertTrue(summary["verified"])


if __name__ == "__main__":
    unittest.main()
