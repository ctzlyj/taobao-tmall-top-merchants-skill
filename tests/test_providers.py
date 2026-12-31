import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import cache_db
import category_planner as cp
import cn_identity
import providers
from providers import (
    Alibaba1688Provider,
    DouyinProvider,
    GateEvent,
    PinduoduoProvider,
    ProviderGateError,
    TaobaoTmallProvider,
    XiaohongshuProvider,
    get_provider,
    list_providers,
    make_shop_key,
)
from providers.douyin import (
    DOUYIN_LICENSE_EXTRACT,
    DOUYIN_SEARCH_EXTRACT,
    DOUYIN_SHOP_EXTRACT,
    parse_douyin_license_text,
    parse_douyin_sales,
)
from providers.pinduoduo import (
    PDD_VISIBLE_EXTRACT,
    parse_pdd_sales,
    parse_pdd_share_link,
)


VALID_USCC_A = cn_identity.compute_uscc_with_check_digit("91330100MA2000001")
VALID_USCC_B = cn_identity.compute_uscc_with_check_digit("91440300MA5000002")
VALID_USCC_C = cn_identity.compute_uscc_with_check_digit("91320500MA1000003")


class ProvidersBaseAndRegistryTests(unittest.TestCase):
    def test_shop_key_never_collides_across_platforms(self):
        k_tb = make_shop_key("taobao", shop_name=" 示例旗舰店 ")
        k_tm = make_shop_key("tmall", shop_name="示例旗舰店")
        k_dy = make_shop_key("douyin", shop_name="示例旗舰店")
        k_pdd = make_shop_key("pinduoduo", shop_name="示例旗舰店")
        self.assertEqual(len({k_tb, k_tm, k_dy, k_pdd}), 4)
        self.assertTrue(k_tb.startswith("taobao:"))
        self.assertTrue(k_dy.startswith("douyin:"))
        self.assertEqual(
            make_shop_key("douyin", shop_id="12345", shop_name="店A"),
            make_shop_key("douyin", shop_id="12345", shop_name="店B"),
        )

    def test_registry_supports_all_platforms_and_aliases(self):
        listing = list_providers()
        names = {entry["platform"] for entry in listing}
        self.assertTrue(
            {"taobao", "tmall", "taobao_tmall", "douyin", "pinduoduo", "1688", "xiaohongshu"}.issubset(names)
        )
        self.assertIsInstance(get_provider("taobao"), TaobaoTmallProvider)
        self.assertIsInstance(get_provider("tmall"), TaobaoTmallProvider)
        self.assertIsInstance(get_provider("taobao_tmall"), TaobaoTmallProvider)
        self.assertIsInstance(get_provider("douyin"), DouyinProvider)
        self.assertIsInstance(get_provider("pinduoduo"), PinduoduoProvider)
        self.assertIsInstance(get_provider("1688"), Alibaba1688Provider)
        self.assertIsInstance(get_provider("xiaohongshu"), XiaohongshuProvider)
        self.assertIsInstance(get_provider("抖音"), DouyinProvider)
        self.assertIsInstance(get_provider("拼多多"), PinduoduoProvider)
        with self.assertRaises(KeyError):
            get_provider("unknown_platform_xyz")


class TaobaoTmallProviderTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db = cache_db.MerchantCacheDB(Path(self.tmpdir.name) / "test.db")
        self.plan = cp.plan_category("按摩梳", platforms=["taobao", "tmall"])

    def tearDown(self):
        self.db.close()
        self.tmpdir.cleanup()

    def test_sales_metric_label(self):
        p = TaobaoTmallProvider()
        self.assertEqual(p.capability.sales_metric_label, "淘宝/天猫付款人数展示下限（非月销）")

    def test_discover_audit_and_cache_offline(self):
        opened_urls = []
        eval_calls = []

        sample_items = [
            {
                "query": "按摩梳",
                "page": 1,
                "item_id": f"item-{i}",
                "title": f"天然檀木气垫按摩梳 头皮经络梳 {i}",
                "shop": "示例养生旗舰店",
                "shop_url": "https://example.tmall.com",
                "user_id": "9001001",
                "sales": "100+人付款",
                "iconList": "tmall",
                "auctionURL": f"https://detail.tmall.com/item.htm?id={i}",
            }
            for i in range(12)
        ]

        async def fake_open(session, url, timeout=90):
            opened_urls.append((session, url))
            return {"url": url}

        async def fake_eval(session, script, timeout=90):
            eval_calls.append((session, script))
            return sample_items

        provider = TaobaoTmallProvider(
            platform_filter="tmall",
            open_fn=fake_open,
            eval_fn=fake_eval,
            pages=1,
            interval_seconds=0.0,
        )
        candidates = asyncio.run(
            provider.discover(self.plan, max_shops=5, db=self.db, job_id="job-tb-1")
        )
        self.assertEqual(len(candidates), 1)
        cand = candidates[0]
        self.assertEqual(cand.platform, "tmall")
        self.assertEqual(cand.discovered_target_spu, 12)
        self.assertEqual(cand.sales_metric_label, "淘宝/天猫付款人数展示下限（非月销）")
        self.assertTrue(any("mtop.relationrecommend.WirelessRecommend.recommend" in s for _, s in eval_calls))

        # Audit shop -> writes cache
        audit = asyncio.run(
            provider.audit_shop(cand, self.plan, db=self.db, job_id="job-tb-1")
        )
        self.assertTrue(audit["passes_minimum"])
        self.assertEqual(audit["match_grade"], "高匹配")
        calls_after_first_audit = len(eval_calls)

        # Second audit hits SQLite cache without extra browser calls
        cached_audit = asyncio.run(
            provider.audit_shop(cand, self.plan, db=self.db, job_id="job-tb-1")
        )
        self.assertEqual(len(eval_calls), calls_after_first_audit)
        self.assertTrue(cached_audit["from_cache"])
        self.assertEqual(cached_audit["match_grade"], "高匹配")

    def test_risk_control_emits_gate_event_and_records_db(self):
        async def fake_open(session, url, timeout=90):
            return {"url": url}

        async def fake_eval(session, script, timeout=90):
            raise RuntimeError("TAOBAO_RISK_CONTROL: _____tmd__ challenge detected")

        provider = TaobaoTmallProvider(open_fn=fake_open, eval_fn=fake_eval)
        with self.assertRaises(ProviderGateError) as ctx:
            asyncio.run(provider.discover(self.plan, db=self.db, job_id="job-gate-tb"))
        self.assertIsInstance(ctx.exception.event, GateEvent)
        self.assertEqual(ctx.exception.event.site, "taobao")
        gates = self.db.list_pending_gates(job_id="job-gate-tb")
        self.assertEqual(len(gates), 1)
        self.assertEqual(gates[0]["site"], "taobao")

    def test_fetch_qualification_parses_liangzhao_and_caches_entity(self):
        liangzhao_text = (
            f"企业名称：杭州示例养生用品有限公司（曾用名：杭州老示例）\n"
            f"统一社会信用代码：{VALID_USCC_A}\n"
            f"法定代表人：张测试\n"
            f"住所：浙江省杭州市滨江区示例路1号\n"
        )
        step = {"n": 0}

        async def fake_open(session, url, timeout=90):
            return {"url": url}

        async def fake_eval(session, script, timeout=90):
            step["n"] += 1
            if "查看商家公示信息" in script or "liangzhao.htm" in script:
                return {"blocked": False, "url": "https://img.example.invalid/liangzhao.htm?id=1"}
            return {
                "url": "https://img.example.invalid/liangzhao.htm?id=1",
                "blocked": False,
                "relevant": True,
                "text": liangzhao_text,
            }

        provider = TaobaoTmallProvider(platform_filter="tmall", open_fn=fake_open, eval_fn=fake_eval)
        imported = provider.import_records(
            [{"shop_name": "示例旗舰店", "platform": "tmall", "user_id": "9001001"}],
            self.plan,
        )
        cand = imported["candidates"][0]
        qual = asyncio.run(provider.fetch_qualification(cand, db=self.db, job_id="job-q-1"))
        self.assertEqual(qual.status, "verified")
        self.assertEqual(qual.credit_code, VALID_USCC_A)
        self.assertTrue(qual.credit_code_valid)
        self.assertEqual(qual.company_name, "杭州示例养生用品有限公司")
        self.assertEqual(qual.province, "浙江省")
        self.assertEqual(qual.city, "杭州市")
        entity = self.db.get_entity(credit_code=VALID_USCC_A)
        self.assertIsNotNone(entity)
        links = self.db.get_shop_links("tmall", cand.shop_key.split(":", 1)[1])
        self.assertEqual(len(links), 1)

    def test_fetch_qualification_prefers_2026_gov_business_entities_and_detects_c_store(self):
        gov_corp_text = (
            "根据国家市场监督总局《网络交易监督管理办法》要求对营业执照信息公示如下：\n"
            "店铺经营主体\n"
            "任丘市示例商贸有限公司\n"
            "营业执照\n"
            "任丘市示例商贸有限公司\n"
            "查看\n"
            "备注：以上收货区域及匹配亮照可能因各主体覆盖销售区域发生变化等原因..."
        )
        gov_c_store_text = (
            "根据国家市场监督总局《网络交易监督管理办法》要求对营业执照信息公示如下：\n"
            "店铺经营主体\n"
            "营业执照\n"
            "备注：以上收货区域及匹配亮照可能因各主体覆盖销售区域发生变化等原因..."
        )
        opened = []

        async def fake_open(session, url, timeout=90):
            opened.append(url)
            return {"url": url}

        async def fake_eval_corp(session, script, timeout=90):
            if "查看商家公示信息" in script:
                return {
                    "blocked": False,
                    "url": "https://zhaoshang.tmall.com/maintaininfo/liangzhao.htm?xid=legacy",
                    "sellerId": "2217325826179",
                }
            return {
                "url": opened[-1],
                "blocked": False,
                "relevant": True,
                "text": gov_corp_text,
            }

        provider = TaobaoTmallProvider(platform_filter="tmall", open_fn=fake_open, eval_fn=fake_eval_corp)
        cand = provider.import_records(
            [{"shop_name": "示例旗舰店", "platform": "tmall", "user_id": "RAzN8HWUrEtnpU2NkQF"}],
            self.plan,
        )["candidates"][0]
        qual = asyncio.run(provider.fetch_qualification(cand, db=self.db, job_id="job-gov-1"))
        self.assertIn("gov-business-entities/home?sellerId=2217325826179", opened[-1])
        self.assertEqual(qual.status, "verified_platform_entity")
        self.assertEqual(qual.evidence_type, "platform_gov_business_entities")
        self.assertEqual(qual.company_name, "任丘市示例商贸有限公司")
        links = self.db.get_shop_links("tmall", cand.shop_key.split(":", 1)[1])
        self.assertEqual(links[0]["evidence_level"], 1)

        async def fake_eval_c(session, script, timeout=90):
            if "查看商家公示信息" in script:
                return {"blocked": False, "url": "", "sellerId": "849090736"}
            return {"url": opened[-1], "blocked": False, "relevant": True, "text": gov_c_store_text}

        provider_c = TaobaoTmallProvider(platform_filter="taobao", open_fn=fake_open, eval_fn=fake_eval_c)
        cand_c = provider_c.import_records(
            [{"shop_name": "示例个人C店", "platform": "taobao", "user_id": "RAzN8HWMvFhi"}],
            self.plan,
        )["candidates"][0]
        qual_c = asyncio.run(provider_c.fetch_qualification(cand_c, db=self.db, job_id="job-gov-2"))
        self.assertEqual(qual_c.status, "individual_c_store")
        self.assertEqual(qual_c.company_name, "")


class DouyinProviderTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db = cache_db.MerchantCacheDB(Path(self.tmpdir.name) / "dy.db")
        self.plan = cp.plan_category("泡脚桶", platforms=["douyin"])

    def tearDown(self):
        self.db.close()
        self.tmpdir.cleanup()

    def test_js_snippets_and_sales_parser(self):
        self.assertIn("mall.douyin.com", DOUYIN_SEARCH_EXTRACT)
        self.assertIn("营业执照", DOUYIN_LICENSE_EXTRACT)
        self.assertIn("location.href", DOUYIN_SHOP_EXTRACT)
        self.assertEqual(parse_douyin_sales("已售1.2万+"), 12000)
        self.assertEqual(parse_douyin_sales("已售 358"), 358)
        self.assertEqual(parse_douyin_sales("销量0.5万"), 5000)
        self.assertIsNone(parse_douyin_sales(""))

    def test_license_text_parser(self):
        text = (
            f"企业名称：深圳示例科技有限公司\n"
            f"统一社会信用代码：{VALID_USCC_B}\n"
            f"法定代表人：李测试\n"
            f"住所：广东省深圳市南山区示例路8号\n"
        )
        parsed = parse_douyin_license_text(text, source_url="https://haohuo.jinritemai.com/license")
        self.assertEqual(parsed["status"], "verified")
        self.assertEqual(parsed["company_name"], "深圳示例科技有限公司")
        self.assertEqual(parsed["credit_code"], VALID_USCC_B)

    def test_track1_discover_and_gate_detection(self):
        async def fake_open(session, url, timeout=90):
            return {"url": url}

        async def fake_eval_ok(session, script, timeout=90):
            return {
                "blocked": False,
                "url": "https://mall.douyin.com/search",
                "items": [
                    {
                        "item_id": "dy-1",
                        "title": "折叠恒温泡脚桶 足浴盆",
                        "shop_name": "抖店示例泡脚旗舰店",
                        "shop_id": "dyshop1",
                        "shop_url": "https://haohuo.jinritemai.com/views/shop/index?id=dyshop1",
                        "price": "￥129.00",
                        "sales_text": "已售1.2万+",
                    }
                ],
            }

        p = DouyinProvider(open_fn=fake_open, eval_fn=fake_eval_ok)
        self.assertEqual(p.capability.sales_metric_label, "抖店展示已售（非淘宝付款下限）")
        cands = asyncio.run(p.discover(self.plan, db=self.db, job_id="job-dy-1"))
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0].sales_lower_bound, 12000)
        self.assertEqual(cands[0].sales_metric_label, "抖店展示已售（非淘宝付款下限）")

        async def fake_eval_gate(session, script, timeout=90):
            return {"blocked": True, "gate_reason": "滑动验证", "url": "https://mall.douyin.com/verify"}

        pg = DouyinProvider(open_fn=fake_open, eval_fn=fake_eval_gate)
        with self.assertRaises(ProviderGateError) as ctx:
            asyncio.run(pg.discover(self.plan, db=self.db, job_id="job-dy-gate"))
        self.assertEqual(ctx.exception.event.site, "douyin")
        self.assertEqual(len(self.db.list_pending_gates(job_id="job-dy-gate")), 1)

    def test_track2_import_records_contacts_schema_json_csv_and_urls(self):
        p = DouyinProvider()
        payload = {
            "task": "test",
            "shops": [
                {
                    "shop": "示例抖店旗舰店",
                    "brand": "示例牌",
                    "license_entity": "杭州示例商贸有限公司",
                    "credit_code": VALID_USCC_A,
                    "legal": "王测试",
                    "license_entity_phone": "0571-80000001",
                    "brand_owner": "苏州示例品牌有限公司",
                    "brand_owner_credit": VALID_USCC_C,
                    "brand_owner_legal": "赵测试",
                    "brand_owner_phones": ["13800000001"],
                    "brand_owner_phone_evidence": "官网公示",
                    "factory": "深圳示例制造厂",
                    "factory_phone": "0755-80000002",
                    "factory_email": "contact@example.invalid",
                    "factory_evidence": "企查查年报",
                }
            ],
        }
        res = p.import_records(json.dumps(payload, ensure_ascii=False), self.plan)
        self.assertEqual(len(res["candidates"]), 1)
        self.assertEqual(len(res["qualifications"]), 1)
        q = res["qualifications"][0]
        self.assertTrue(q.credit_code_valid)
        self.assertEqual(q.brand_owner, "苏州示例品牌有限公司")
        self.assertEqual(q.factory, "深圳示例制造厂")
        self.assertEqual(q.brand_owner_phones, ["13800000001"])

        csv_text = "shop,brand,license_entity,credit_code,legal\nCSV示例店,某牌,深圳示例公司," + VALID_USCC_B + ",陈测试\n"
        res_csv = p.import_records(csv_text, self.plan)
        self.assertEqual(len(res_csv["candidates"]), 1)
        self.assertEqual(res_csv["qualifications"][0].credit_code, VALID_USCC_B)

        res_url = p.import_records(["https://haohuo.jinritemai.com/views/shop/index?id=8899"], self.plan)
        self.assertEqual(len(res_url["candidates"]), 1)
        self.assertEqual(res_url["candidates"][0].shop_id, "8899")


class PinduoduoProviderTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db = cache_db.MerchantCacheDB(Path(self.tmpdir.name) / "pdd.db")
        self.plan = cp.plan_category("磁吸充电宝", platforms=["pinduoduo"])

    def tearDown(self):
        self.db.close()
        self.tmpdir.cleanup()

    def test_compliance_no_anticontent_forging_or_cookie_reads(self):
        src = (ROOT / "scripts" / "providers" / "pinduoduo.py").read_text(encoding="utf-8")
        self.assertNotIn("document.cookie", src)
        self.assertNotIn("get_cookie", src)
        self.assertIn("anti-content", src.lower())  # documented as forbidden in docstring only
        self.assertNotIn("document.cookie", PDD_VISIBLE_EXTRACT)

    def test_sales_and_share_link_parsers(self):
        self.assertEqual(parse_pdd_sales("已拼10万+件"), 100000)
        self.assertEqual(parse_pdd_sales("总售2.3万件"), 23000)
        self.assertEqual(parse_pdd_sales("已拼568件"), 568)
        self.assertIsNone(parse_pdd_sales("暂无销量"))
        parsed = parse_pdd_share_link("https://mobile.yangkeduo.com/goods.html?goods_id=123456&mall_id=7788")
        self.assertEqual(parsed["goods_id"], "123456")
        self.assertEqual(parsed["mall_id"], "7788")

    def test_track1_passive_extract_and_gate(self):
        async def fake_open(session, url, timeout=90):
            return {"url": url}

        async def fake_eval_ok(session, script, timeout=90):
            return {
                "blocked": False,
                "url": "https://mobile.yangkeduo.com/search_result.html",
                "items": [
                    {
                        "goods_id": "g-1",
                        "mall_id": "m-1",
                        "shop_name": "示例数码官方旗舰店",
                        "title": "磁吸无线充电宝 10000毫安",
                        "price": "￥79.00",
                        "sales": "已拼10万+件",
                    }
                ],
            }

        p = PinduoduoProvider(open_fn=fake_open, eval_fn=fake_eval_ok)
        self.assertEqual(p.capability.sales_metric_label, "拼多多已拼件数（累计展示口径）")
        cands = asyncio.run(p.discover(self.plan, db=self.db, job_id="job-pdd-1"))
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0].sales_lower_bound, 100000)

        async def fake_eval_gate(session, script, timeout=90):
            return {"blocked": True, "gate_reason": "登录验证", "url": "https://mobile.yangkeduo.com/login.html"}

        pg = PinduoduoProvider(open_fn=fake_open, eval_fn=fake_eval_gate)
        with self.assertRaises(ProviderGateError) as ctx:
            asyncio.run(pg.discover(self.plan, db=self.db, job_id="job-pdd-gate"))
        self.assertEqual(ctx.exception.event.site, "pinduoduo")
        self.assertEqual(len(self.db.list_pending_gates(job_id="job-pdd-gate")), 1)

    def test_track2_import_records_rows_and_links(self):
        p = PinduoduoProvider()
        rows = [
            {
                "mall_id": "998877",
                "shop_name": "拼多多示例数码店",
                "goods_id": "554433",
                "title": "超薄磁吸充电宝 便携快充",
                "price": "69.9",
                "已拼": "已拼10万+件",
                "brand": "示例宝",
                "license_entity": "深圳示例电子有限公司",
                "credit_code": VALID_USCC_B,
            },
            "https://mobile.yangkeduo.com/goods.html?goods_id=112233&mall_id=445566",
        ]
        res = p.import_records(rows, self.plan)
        self.assertEqual(len(res["candidates"]), 2)
        self.assertEqual(len(res["qualifications"]), 1)
        self.assertEqual(res["qualifications"][0].credit_code, VALID_USCC_B)
        self.assertTrue(res["qualifications"][0].credit_code_valid)
        first = next(c for c in res["candidates"] if c.shop_id == "998877")
        self.assertEqual(first.sales_lower_bound, 100000)


class StubProvidersTests(unittest.TestCase):
    def setUp(self):
        self.plan = cp.plan_category("地漏")

    def test_1688_stub_unimplemented_live_but_imports_factory_leads(self):
        p = Alibaba1688Provider()
        self.assertFalse(p.capability.implemented)
        self.assertEqual(p.capability.sales_metric_label, "1688累计已售（非月销）")
        with self.assertRaises(NotImplementedError):
            asyncio.run(p.discover(self.plan))
        res = p.import_records(
            [
                {
                    "company_name": "温州示例卫浴五金厂",
                    "shop_name": "示例五金源头工厂",
                    "credit_code": VALID_USCC_A,
                    "factory_phone": "0577-80000001",
                    "title": "304不锈钢防臭地漏",
                }
            ],
            self.plan,
        )
        self.assertEqual(len(res["candidates"]), 1)
        self.assertEqual(len(res["qualifications"]), 1)
        self.assertEqual(res["qualifications"][0].factory, "温州示例卫浴五金厂")

    def test_xiaohongshu_stub_unimplemented_live_but_imports_brand_leads(self):
        p = XiaohongshuProvider()
        self.assertFalse(p.capability.implemented)
        with self.assertRaises(NotImplementedError):
            asyncio.run(p.discover(self.plan))
        res = p.import_records(
            [
                {
                    "brand": "示例家居",
                    "shop_name": "示例家居官方店",
                    "shop_url": "https://www.xiaohongshu.com/user/profile/demo",
                    "license_entity": "杭州示例家居有限公司",
                    "credit_code": VALID_USCC_A,
                }
            ],
            self.plan,
        )
        self.assertEqual(len(res["candidates"]), 1)
        self.assertEqual(len(res["qualifications"]), 1)
        self.assertEqual(res["candidates"][0].brand, "示例家居")


if __name__ == "__main__":
    unittest.main()
