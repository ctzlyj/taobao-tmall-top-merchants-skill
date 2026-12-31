import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from cache_db import MerchantCacheDB
from cn_identity import compute_uscc_with_check_digit
from contact_waterfall import ContactWaterfallEngine
from phone_collectors import (
    BaiduPublicHuntCollector,
    QccLaneCollector,
    RiskbirdLaneCollector,
    StaticWebCollector,
)


VALID_USCC_ENT = compute_uscc_with_check_digit("9132032159558848X")
VALID_USCC_INST = compute_uscc_with_check_digit("12320321595588481")


class RiskbirdCollectorTests(unittest.TestCase):
    def test_parse_search_cards_strips_former_name_and_tracking_params(self):
        collector = RiskbirdLaneCollector()
        payload = {
            "cards": [
                {
                    "title": "徐州瑞利木业有限公司（曾用名：徐州老瑞利厂）",
                    "credit_code": VALID_USCC_ENT,
                    "url": "https://www.riskbird.com/ent/abc123.html?entid=E999&fuzzyId=fuzz1&position=2",
                    "text": "电话：15862198552 客服 18911918041 邮箱：sales@ruili.com contact@riskbird.com",
                }
            ]
        }
        parsed = collector.parse_riskbird_search_cards(payload, "徐州瑞利木业有限公司", VALID_USCC_ENT)
        self.assertIsNotNone(parsed["matched"])
        self.assertEqual(parsed["detail_url"], "https://www.riskbird.com/ent/abc123.html?entid=E999")
        self.assertNotIn("fuzzyId", parsed["detail_url"])
        self.assertNotIn("position", parsed["detail_url"])
        vals = [f["value"] for f in parsed["fragments"]]
        self.assertIn("15862198552", vals)
        self.assertNotIn("18911918041", vals)
        self.assertIn("sales@ruili.com", parsed["emails"])
        self.assertNotIn("contact@riskbird.com", parsed["emails"])

    def test_parse_riskbird_ip_text(self):
        collector = RiskbirdLaneCollector()
        raw = "知识产权\n商标信息(3)\n已注册商标：瑞利、瑞利家居、RUILI HOME\n专利信息(1)"
        parsed = collector.parse_riskbird_ip_text(raw)
        self.assertEqual(parsed["trademark_count"], 3)
        self.assertIn("瑞利", parsed["trademarks"])
        self.assertIn("瑞利家居", parsed["trademarks"])

    def test_fetch_respects_reserved_quota_interval_and_gate_no_burn(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = MerchantCacheDB(Path(tmp) / "cache.db")
            try:
                # Consume 45 of 50 -> remaining 5 (reserved for priority <= 2)
                self.assertTrue(db.try_consume_quota("riskbird", 50, count=45))
                sleeps = []
                now = [1000.0]

                async def fake_open(session, url):
                    return {"url": url, "status": "ok"}

                async def fake_eval(session, script):
                    return {"cards": [{"title": "徐州瑞利木业有限公司", "credit_code": VALID_USCC_ENT,
                                       "url": "https://www.riskbird.com/ent/x.html?entid=1&fuzzyId=2",
                                       "text": "电话：15862198552"}]}

                async def fake_sleep(seconds):
                    sleeps.append(seconds)
                    now[0] += seconds

                collector = RiskbirdLaneCollector(
                    min_interval=20.0,
                    daily_limit=50,
                    reserved_quota=5,
                    browser_open=fake_open,
                    browser_eval=fake_eval,
                    sleep_fn=fake_sleep,
                    clock_fn=lambda: now[0],
                )
                entity = {"company_name": "徐州瑞利木业有限公司", "credit_code": VALID_USCC_ENT}

                # Priority 3 must be skipped when only 5 quota remain
                res_low = asyncio.run(collector.fetch(entity, "zs-rb-1", db, "job1", priority=3))
                self.assertEqual(res_low["status"], "quota_skipped")
                self.assertEqual(db.quota_remaining("riskbird", 50), 5)

                # Priority 2 CAN use reserved quota and enforces 20s interval
                db.record_last_call("riskbird", timestamp=990.0)
                res_high = asyncio.run(collector.fetch(entity, "zs-rb-1", db, "job1", priority=2))
                self.assertEqual(res_high["status"], "ok")
                self.assertEqual(sleeps, [10.0])
                self.assertEqual(db.quota_remaining("riskbird", 50), 4)

                # Challenge/Auth gate must enqueue pending_gates WITHOUT burning quota
                async def gate_eval(session, script):
                    return {"text": "请完成安全验证后继续访问", "url": "https://www.riskbird.com/verify"}

                collector_gate = RiskbirdLaneCollector(
                    min_interval=0.0,
                    browser_open=fake_open,
                    browser_eval=gate_eval,
                    clock_fn=lambda: now[0],
                )
                res_gate = asyncio.run(collector_gate.fetch(entity, "zs-rb-2", db, "job1", priority=1))
                self.assertTrue(res_gate["gate_enqueued"])
                self.assertEqual(db.quota_remaining("riskbird", 50), 4)
                gates = db.list_pending_gates("job1")
                self.assertEqual(len(gates), 1)
                self.assertEqual(gates[0]["site"], "riskbird")
            finally:
                db.close()


class QccCollectorTests(unittest.TestCase):
    def test_parse_qcc_filters_institution_uscc_and_extracts_metadata(self):
        collector = QccLaneCollector()
        payload = {
            "cards": [
                {
                    "title": "某事业单位研究中心",
                    "credit_code": VALID_USCC_INST,
                    "text": "电话：13900001111 邮箱：inst@gov.cn",
                },
                {
                    "title": "温州亮鑫工具有限公司",
                    "credit_code": VALID_USCC_ENT,
                    "text": "电话：135**** 邮箱：sales@liangxin.cn 官网：https://liangxin.cn 同号企业4家",
                },
            ]
        }
        parsed = collector.parse_qcc_search_cards(payload, "温州亮鑫工具有限公司", VALID_USCC_ENT)
        self.assertEqual(len(parsed["filtered_institutions"]), 1)
        self.assertEqual(parsed["filtered_institutions"][0]["credit_code"], VALID_USCC_INST)
        self.assertEqual(parsed["phone_prefixes"], ["135"])
        self.assertEqual(parsed["emails"], ["sales@liangxin.cn"])
        self.assertEqual(parsed["shared_entity_count"], 4)
        self.assertIn("https://liangxin.cn", parsed["websites"])

    def test_fetch_trips_circuit_breaker_on_three_blank_pages_and_respects_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = MerchantCacheDB(Path(tmp) / "cache.db")
            try:
                async def fake_open(session, url):
                    return {"url": url}

                async def blank_eval(session, script):
                    return {"bodyLength": 0, "cards": []}

                collector = QccLaneCollector(round_budget=18, blank_trip=3, browser_open=fake_open, browser_eval=blank_eval)
                entity = {"company_name": "测试公司", "credit_code": VALID_USCC_ENT}

                r1 = asyncio.run(collector.fetch(entity, "zs-qcc", db, "job1"))
                r2 = asyncio.run(collector.fetch(entity, "zs-qcc", db, "job1"))
                r3 = asyncio.run(collector.fetch(entity, "zs-qcc", db, "job1"))
                self.assertEqual(r1["status"], "blank_page")
                self.assertEqual(r2["status"], "blank_page")
                self.assertEqual(r3["status"], "circuit_tripped")
                self.assertTrue(db.is_circuit_open("qcc"))

                r4 = asyncio.run(collector.fetch(entity, "zs-qcc", db, "job1"))
                self.assertEqual(r4["status"], "circuit_open")

                # Round budget enforcement
                db2 = MerchantCacheDB(Path(tmp) / "cache2.db")
                try:
                    async def ok_eval(session, script):
                        return {"bodyLength": 500, "cards": []}

                    c_budget = QccLaneCollector(round_budget=2, browser_open=fake_open, browser_eval=ok_eval)
                    self.assertEqual(asyncio.run(c_budget.fetch(entity, "zs-qcc", db2, "job2"))["status"], "ok")
                    self.assertEqual(asyncio.run(c_budget.fetch(entity, "zs-qcc", db2, "job2"))["status"], "ok")
                    self.assertEqual(asyncio.run(c_budget.fetch(entity, "zs-qcc", db2, "job2"))["status"], "round_budget_exhausted")
                finally:
                    db2.close()
            finally:
                db.close()


class BaiduCollectorTests(unittest.TestCase):
    def test_parse_baidu_blocks_tags_sources_and_rejects_cross_city_contamination(self):
        collector = BaiduPublicHuntCollector()
        payload = {
            "blocks": [
                {
                    "title": "安徽亮鑫科技有限公司 - 爱企查",
                    "url": "https://aiqicha.baidu.com/company_detail_123",
                    "snippet": "2025年报 电话：1586219****",
                },
                {
                    "title": "安徽亮鑫科技有限公司 - 黄页",
                    "url": "https://91340100ma2xxxxx.yellowurl.cn/",
                    "snippet": "电话：****2198552 邮箱：info@ahliangxin.com",
                },
                {
                    "title": "山东亮鑫科技有限公司",
                    "url": "https://www.tianyancha.com/company/999",
                    "snippet": "山东亮鑫科技有限公司 济南 电话：13999998888",
                },
                {
                    "title": "南通亮鑫机械有限公司",
                    "url": "https://map.baidu.com/poi/456",
                    "snippet": "南通亮鑫机械 电话：0513-88887777",
                },
                {
                    "title": "安徽亮鑫科技有限公司 - 企查查快照",
                    "url": "https://www.qcc.com/firm/abc.html",
                    "snippet": "安徽亮鑫科技有限公司 电话：0551-8677****",
                },
            ]
        }
        parsed = collector.parse_baidu_blocks(
            payload,
            company_name="安徽亮鑫科技有限公司",
            address="安徽省合肥市蜀山区",
            credit_code="91340100MA2XXXXX11",
        )
        vals = [f["value"] for f in parsed["fragments"]]
        self.assertIn("1586219****", vals)
        self.assertIn("****2198552", vals)
        self.assertIn("0551-8677****", vals)
        self.assertNotIn("13999998888", vals)
        self.assertNotIn("0513-88887777", vals)
        sources = {f["source"] for f in parsed["fragments"]}
        self.assertTrue({"aiqicha_card", "yellowurl", "qcc_snapshot"}.issubset(sources))
        self.assertEqual(len(parsed["rejected_blocks"]), 2)


class StaticWebCollectorTests(unittest.TestCase):
    def test_derive_domains_yellowurl_and_html_extraction(self):
        collector = StaticWebCollector()
        domains = collector.derive_official_domains([
            "15252112888@qq.com",
            "a@163.com",
            "b@126.com",
            "c@139.com",
            "d@sina.com",
            "e@foxmail.com",
            "f@gmail.com",
            "g@aliyun.com",
            "h@sohu.com",
            "i@yeah.net",
            "j@outlook.com",
            "k@hotmail.com",
            "l@189.cn",
            "shuangyou@cnbrush.com",
            "sales@cnbrush.com",
        ])
        self.assertEqual(domains, ["https://cnbrush.com"])
        self.assertEqual(
            collector.yellowurl_candidate(VALID_USCC_ENT),
            f"https://{VALID_USCC_ENT.lower()}.yellowurl.cn/",
        )
        self.assertEqual(collector.yellowurl_candidate(VALID_USCC_INST), "")

        html = """
        <html><body>
          <div class="contact">
            <p>商务联系人：陈经理 15868662888</p>
            <p>招商邮箱：shuangyou@cnbrush.com</p>
          </div>
          <footer>客服电话：18911918041 contact@riskbird.com</footer>
        </body></html>
        """
        extracted = collector.extract_contacts_from_html(html, "https://cnbrush.com/contact", "金华双友刷业有限公司")
        vals = [f["value"] for f in extracted["fragments"]]
        self.assertIn("15868662888", vals)
        self.assertNotIn("18911918041", vals)
        self.assertIn("shuangyou@cnbrush.com", extracted["emails"])
        self.assertNotIn("contact@riskbird.com", extracted["emails"])
        self.assertTrue(len(extracted["contact_evidence"]) >= 1)
        self.assertEqual(extracted["contact_evidence"][0]["person"], "陈经理")

    def test_fetch_uses_injected_http_client(self):
        class FakeResponse:
            def __init__(self, text, status_code=200):
                self.text = text
                self.status_code = status_code

        class FakeAsyncClient:
            def __init__(self):
                self.visited = []

            async def get(self, url, **_kwargs):
                self.visited.append(url)
                if "cnbrush.com/contact" in url:
                    return FakeResponse("<p>联系人：王经理 15868662888</p>")
                if "yellowurl.cn" in url:
                    return FakeResponse("<p>电话：****8662888</p>")
                return FakeResponse("", status_code=404)

        collector = StaticWebCollector(max_concurrency=4, timeout=8.0)
        client = FakeAsyncClient()
        res = asyncio.run(collector.fetch(
            {"company_name": "金华双友刷业有限公司", "credit_code": VALID_USCC_ENT},
            emails=["shuangyou@cnbrush.com"],
            http_client=client,
        ))
        self.assertEqual(res["status"], "ok")
        vals = [f["value"] for f in res["fragments"]]
        self.assertIn("15868662888", vals)
        self.assertIn("****8662888", vals)


class ContactWaterfallEngineTests(unittest.TestCase):
    def test_parallel_lanes_graceful_skip_and_cache_hit(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = MerchantCacheDB(Path(tmp) / "cache.db")
            try:
                # Exhaust Riskbird quota & trip QCC circuit breaker -> Baidu + Web MUST still run!
                db.try_consume_quota("riskbird", 50, count=50)
                db.trip_circuit_breaker("qcc", "blank_pages_x3", cooldown_seconds=3600)

                calls = {"baidu": 0, "web": 0}

                class StubRiskbird(RiskbirdLaneCollector):
                    pass

                class StubQcc(QccLaneCollector):
                    pass

                class StubBaidu(BaiduPublicHuntCollector):
                    async def fetch(self, entity, session, db, job_id):
                        calls["baidu"] += 1
                        return {
                            "status": "ok",
                            "fragments": [{"value": "1586219****", "source": "aiqicha_card", "label": "2025年报"}],
                            "emails": ["info@ruili.cn"],
                        }

                class StubWeb(StaticWebCollector):
                    async def fetch(self, entity, emails=None, http_client=None):
                        calls["web"] += 1
                        return {
                            "status": "ok",
                            "fragments": [{"value": "****2198552", "source": "yellowurl", "label": ""}],
                            "emails": [],
                            "contact_evidence": [],
                        }

                engine = ContactWaterfallEngine(
                    db,
                    riskbird_collector=StubRiskbird(),
                    qcc_collector=StubQcc(),
                    baidu_collector=StubBaidu(),
                    web_collector=StubWeb(),
                )
                entity = {
                    "entity_id": VALID_USCC_ENT,
                    "company_name": "徐州瑞利木业有限公司",
                    "credit_code": VALID_USCC_ENT,
                    "address": "江苏省徐州市",
                }
                first = asyncio.run(engine.hunt_entity(entity, "job-wf", role="license_holder", priority=3))
                self.assertFalse(first["cache_hit"])
                self.assertEqual(first["lane_statuses"]["riskbird"], "quota_skipped")
                self.assertEqual(first["lane_statuses"]["qcc"], "circuit_open")
                self.assertEqual(first["lane_statuses"]["baidu"], "ok")
                self.assertEqual(first["lane_statuses"]["web"], "ok")
                self.assertEqual(first["contacts"][0]["phone"], "15862198552")
                self.assertEqual(first["contacts"][0]["confidence_grade"], "A")
                self.assertEqual(calls["baidu"], 1)

                # Second call MUST hit SQLite cache with 0 lane calls
                second = asyncio.run(engine.hunt_entity(entity, "job-wf", role="license_holder", priority=3))
                self.assertTrue(second["cache_hit"])
                self.assertEqual(second["lane_calls"], 0)
                self.assertEqual(calls["baidu"], 1)
            finally:
                db.close()

    def test_three_tier_waterfall_escalates_through_brand_and_factory(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = MerchantCacheDB(Path(tmp) / "cache.db")
            try:
                class MapBaidu(BaiduPublicHuntCollector):
                    async def fetch(self, entity, session, db, job_id):
                        name = entity["company_name"]
                        if "壳贸易" in name:
                            return {"status": "ok", "fragments": [], "emails": []}
                        if "品牌控股" in name:
                            return {"status": "ok", "fragments": [{"value": "057188881234", "source": "baidu_poi"}], "emails": []}
                        if "精工制造厂" in name:
                            return {
                                "status": "ok",
                                "fragments": [
                                    {"value": "0577-86778888", "source": "aiqicha_card"},
                                    {"value": "0577-86778888", "source": "yellowurl"},
                                ],
                                "emails": [],
                            }
                        return {"status": "ok", "fragments": [], "emails": []}

                class EmptyWeb(StaticWebCollector):
                    async def fetch(self, entity, emails=None, http_client=None):
                        return {"status": "ok", "fragments": [], "emails": [], "contact_evidence": []}

                async def brand_tracer(shop_record, tier1_result):
                    return {
                        "entity_id": "ENT_BRAND",
                        "company_name": "杭州某品牌控股有限公司",
                        "credit_code": compute_uscc_with_check_digit("91330100MA2BRAND1"),
                        "address": "浙江省杭州市",
                    }

                async def factory_tracer(shop_record, tier1_result, tier2_result):
                    return {
                        "entity_id": "ENT_FACTORY",
                        "company_name": "温州某精工制造厂有限公司",
                        "credit_code": compute_uscc_with_check_digit("91330300MA2FACTR1"),
                        "address": "浙江省温州市",
                    }

                engine = ContactWaterfallEngine(
                    db,
                    baidu_collector=MapBaidu(),
                    web_collector=EmptyWeb(),
                    brand_tracer=brand_tracer,
                    factory_tracer=factory_tracer,
                )
                shop = {
                    "platform": "tmall",
                    "shop_key": "shop-001",
                    "license_entity": {
                        "entity_id": "ENT_SHELL",
                        "company_name": "义乌某壳贸易有限公司",
                        "credit_code": compute_uscc_with_check_digit("91330782MA29HELL1"),
                        "address": "浙江省金华市义乌市",
                    },
                }
                result = asyncio.run(engine.run_three_tier_waterfall(shop, "job-3t"))
                self.assertIsNotNone(result["tiers"]["tier1_license_holder"])
                self.assertIsNotNone(result["tiers"]["tier2_brand_owner"])
                self.assertIsNotNone(result["tiers"]["tier3_factory_or_affiliate"])
                self.assertTrue(result["has_callable_ab"])
                self.assertEqual(result["best_grade"], "A")
                links = db.get_shop_links("tmall", "shop-001")
                roles = {link["role"] for link in links}
                self.assertEqual(roles, {"license_holder", "brand_owner", "factory"})
            finally:
                db.close()

    def test_extract_company_candidates_rejects_generic_suffixes_and_date_prefixes(self):
        from phone_collectors import extract_company_candidates_from_text
        snippet = (
            "2026年5月1日辽宁老汤家居用品有限公司成立于丹东；"
            "每时美家品牌隶属于义乌市水芙蓉日用品厂；"
            "四川逸舍服饰有限公司 与 东阳市逸舍家居用品有限公司；"
            "河南立达老汤食品有限公司；服饰贸易有限公司 科技有限公司 电子商务有限公司"
        )
        cands_lt = extract_company_candidates_from_text(snippet, brand_hint="老汤")
        self.assertEqual(cands_lt[0], "辽宁老汤家居用品有限公司")
        self.assertNotIn("科技有限公司", cands_lt)
        self.assertNotIn("服饰贸易有限公司", cands_lt)
        self.assertFalse(any(c.startswith("日") for c in cands_lt))
        self.assertIn("义乌市水芙蓉日用品厂", cands_lt)
        self.assertFalse(any("隶属于" in c for c in cands_lt))

        cands_ys = extract_company_candidates_from_text(
            "四川逸舍服饰有限公司 东阳市逸舍家居用品有限公司", brand_hint="逸舍"
        )
        self.assertEqual(cands_ys[0], "东阳市逸舍家居用品有限公司")

    def test_extract_phone_candidates_rejects_placeholders_and_truncated_major_city_landlines(self):
        from phone_collectors import extract_phone_candidates
        text = "占位 020-88888888 截断杭州 0571-8886666 截断青岛 0532-8780790 有效杭州 0571-88886666 有效手机 13738067660"
        found = extract_phone_candidates(text)
        self.assertNotIn("020-88888888", found)
        self.assertNotIn("0571-8886666", found)
        self.assertNotIn("0532-8780790", found)
        self.assertIn("0571-88886666", found)
        self.assertIn("13738067660", found)


if __name__ == "__main__":
    unittest.main()
