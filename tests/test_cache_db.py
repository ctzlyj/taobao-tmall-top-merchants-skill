import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import cache_db


class CacheDbTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "merchants.db"
        self.db = cache_db.MerchantCacheDB(self.db_path)

    def tearDown(self):
        self.db.close()
        self.tmpdir.cleanup()

    def test_wal_mode_and_all_core_tables_initialized(self):
        self.assertEqual(self.db.journal_mode().lower(), "wal")
        tables = self.db.list_tables()
        for expected in (
            "jobs",
            "shops",
            "entities",
            "shop_entity_links",
            "phone_observations",
            "resolved_contacts",
            "site_quotas",
            "pending_gates",
        ):
            self.assertIn(expected, tables)

    def test_shops_keyed_by_platform_and_shop_key_with_ttl_and_rule_fingerprint(self):
        self.db.upsert_shop(
            platform="天猫",
            shop_key="shop_1001",
            shop_name="同名旗舰店",
            shop_url="https://example.tmall.com",
            brand="示例品牌",
            metrics={"target_spu": 25, "sales_metric": "payment_lower_bound"},
            purity_grade="高匹配",
            rule_fingerprint="fp-v1",
            status="ok",
        )
        self.db.upsert_shop(
            platform="抖音",
            shop_key="dy_9001",
            shop_name="同名旗舰店",
            shop_url="https://haohuo.jinritemai.com/shop/9001",
            brand="示例品牌",
            metrics={"target_spu": 18, "sales_metric": "douyin_sold"},
            purity_grade="达标",
            rule_fingerprint="fp-v1",
            status="ok",
        )
        tb = self.db.get_shop("天猫", "shop_1001", rule_fingerprint="fp-v1")
        dy = self.db.get_shop("抖音", "dy_9001", rule_fingerprint="fp-v1")
        self.assertIsNotNone(tb)
        self.assertIsNotNone(dy)
        self.assertEqual(tb["metrics"]["sales_metric"], "payment_lower_bound")
        self.assertEqual(dy["metrics"]["sales_metric"], "douyin_sold")
        # 规则指纹变更立即失效
        self.assertIsNone(self.db.get_shop("天猫", "shop_1001", rule_fingerprint="fp-v2"))

        # 过期 TTL 返回 None
        past = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        self.db.upsert_shop(
            platform="拼多多",
            shop_key="pdd_1",
            shop_name="过期店",
            rule_fingerprint="fp-v1",
            status="ok",
            captured_at=past,
            ttl_seconds=3600,
        )
        self.assertIsNone(self.db.get_shop("拼多多", "pdd_1", rule_fingerprint="fp-v1"))

    def test_blocked_or_failed_shop_is_not_returned_as_valid_cache_hit(self):
        self.db.upsert_shop(
            platform="抖音",
            shop_key="dy_blocked",
            shop_name="受限店铺",
            rule_fingerprint="fp-v1",
            status="auth_required",
        )
        self.assertIsNone(self.db.get_shop("抖音", "dy_blocked", rule_fingerprint="fp-v1"))

    def test_entities_and_three_tier_links_and_secret_rejection(self):
        self.db.upsert_entity(
            entity_id="91330303MAKLJH1RXT",
            credit_code="91330303MAKLJH1RXT",
            company_name="温州市示例电子科技有限公司",
            legal_name="张某",
            address="浙江省温州市龙湾区示例路1号",
            source="riskbird_web",
        )
        self.db.link_shop_entity(
            platform="抖音",
            shop_key="dy_9001",
            entity_id="91330303MAKLJH1RXT",
            role="license_holder",
            evidence_type="platform_qualification",
            evidence_level=1,
            source_url="https://example.com/license",
        )
        self.db.link_shop_entity(
            platform="抖音",
            shop_key="dy_9001",
            entity_id="91310112MA1GCBFX4U",
            role="brand_owner",
            evidence_type="trademark_registry",
            evidence_level=3,
            source_url="https://example.com/tm",
        )
        links = self.db.get_shop_links("抖音", "dy_9001")
        self.assertEqual([row["role"] for row in links], ["license_holder", "brand_owner"])

        with self.assertRaises(ValueError):
            self.db.record_phone_observation(
                entity_id="91330303MAKLJH1RXT",
                raw_value="13900000000",
                source="baidu_card",
                source_url="https://example.com/?cookie=secret123",
            )

    def test_site_quota_circuit_breaker_and_pending_gates(self):
        for _ in range(3):
            self.assertTrue(self.db.try_consume_quota("riskbird", daily_limit=3))
        self.assertFalse(self.db.try_consume_quota("riskbird", daily_limit=3))
        self.assertEqual(self.db.quota_remaining("riskbird", daily_limit=3), 0)

        self.db.trip_circuit_breaker("qcc", reason="blank_pages_x3", cooldown_seconds=3600)
        self.assertTrue(self.db.is_circuit_open("qcc"))

        self.db.record_last_call("riskbird", timestamp=1000.0)
        self.assertAlmostEqual(self.db.get_last_call("riskbird"), 1000.0)

        gate_id = self.db.enqueue_gate(
            job_id="job-1",
            site="douyin",
            action="login",
            reason="AUTH_REQUIRED",
            target_ref="dy_9001",
            message="请先登录抖音网页端",
        )
        pending = self.db.list_pending_gates("job-1")
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["site"], "douyin")
        self.db.resolve_gate(gate_id)
        self.assertEqual(self.db.list_pending_gates("job-1"), [])

    def test_concurrent_multi_thread_wal_writes(self):
        errors = []

        def worker(idx):
            try:
                conn = cache_db.MerchantCacheDB(self.db_path)
                try:
                    for n in range(15):
                        conn.upsert_entity(
                            entity_id=f"cand_{idx}_{n}",
                            credit_code="",
                            company_name=f"并发测试公司_{idx}_{n}",
                            source="baidu_card",
                        )
                        conn.record_phone_observation(
                            entity_id=f"cand_{idx}_{n}",
                            raw_value=f"138{idx:02d}00{n:04d}",
                            source="baidu_card",
                            source_url="https://www.baidu.com/s?wd=test",
                        )
                finally:
                    conn.close()
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        self.assertEqual(self.db.count_entities(), 60)


if __name__ == "__main__":
    unittest.main()
