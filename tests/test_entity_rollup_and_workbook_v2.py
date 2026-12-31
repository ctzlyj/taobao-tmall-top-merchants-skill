"""Tests for Workstream C: Cross-Platform Entity Rollup, Dynamic Formulas, 8-Sheet v2.0 Workbook & Verifier."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from build_workbook import V2_COMPACT_SHEET_NAMES, V2_SHEET_NAMES, build, build_v2_workbook
from cache_db import MerchantCacheDB
from cn_identity import compute_uscc_with_check_digit
from common import load_job, write_json
from create_job import create_job
from entity_rollup import load_job_evidence, rollup_merchants
from verify_job import verify, verify_v2_workbook
from workbook_formulas import cache_generated_formulas, expected_formulas


def make_uscc(prefix17):
    return compute_uscc_with_check_digit(prefix17)


USCC_A = make_uscc("91330106MA2800011")  # Hangzhou
USCC_B = make_uscc("91330201MA2800022")  # Ningbo
USCC_C = make_uscc("91440300MA5F00033")  # Shenzhen
USCC_BRAND = make_uscc("91310115MA1K00044")  # Shanghai brand owner
USCC_FACTORY = make_uscc("91330782MA2900055")  # Yiwu factory


class EntityRollupTests(unittest.TestCase):
    def test_merge_rule_1_exact_license_uscc(self):
        shops = [
            {
                "platform": "天猫",
                "shop_key": "tm-1",
                "shop_name": "云舒旗舰店",
                "brand": "云舒",
                "target_spu": 12,
                "exact_shop_spu_seen": 20,
                "match_grade": "高匹配",
                "sales_display_value": 23000,
                "sales_display_unit": "天猫付款下限",
            },
            {
                "platform": "抖音",
                "shop_key": "dy-1",
                "shop_name": "云舒官方直播间",
                "brand": "云舒",
                "target_spu": 15,
                "exact_shop_spu_seen": 25,
                "match_grade": "高匹配",
                "sales_display_value": 58000,
                "sales_display_unit": "抖音已售",
            },
        ]
        entities = {
            "e1": {
                "entity_id": "e1",
                "company_name": "杭州云舒家居有限公司",
                "credit_code": USCC_A,
                "address": "浙江省杭州市西湖区文三路1号",
            }
        }
        links = {
            ("天猫", "tm-1"): [{"entity_id": "e1", "role": "license_holder", "evidence_level": 1}],
            ("抖音", "dy-1"): [{"entity_id": "e1", "role": "license_holder", "evidence_level": 1}],
        }
        contacts = {
            "e1": [
                {
                    "phone": "13800138001",
                    "status": "single_source",
                    "confidence_grade": "C",
                    "is_agency_suspect": True,
                    "agency_reasons": ["同号关联15家企业"],
                },
                {
                    "phone": "057188886666",
                    "status": "cross_validated",
                    "confidence_grade": "A",
                    "is_agency_suspect": False,
                    "contact_person": "张经理",
                    "contact_title": "电商负责人",
                },
            ]
        }

        groups = rollup_merchants(shops, entities, links, contacts)
        self.assertEqual(len(groups), 1)
        g = groups[0]
        self.assertEqual(g["rollup_basis"], "credit_code_exact")
        self.assertEqual(g["group_id"], f"MG-{USCC_A}")
        self.assertEqual(g["platforms"], ["天猫", "抖音"])
        self.assertEqual(g["shop_count"], 2)
        self.assertEqual(g["priority_tier"], "P0-头部全网")
        # Never sum incompatible platform metrics
        self.assertIn("天猫付款下限: 23,000", g["sales_by_platform_summary"])
        self.assertIn("抖音已售: 58,000", g["sales_by_platform_summary"])
        self.assertNotIn("81,000", g["sales_by_platform_summary"])
        # Non-agency A-grade contact sorts first and preserves leading-zero landline
        self.assertEqual(g["best_contacts"][0]["phone"], "057188886666")
        self.assertEqual(g["best_contacts"][0]["confidence_grade"], "A")
        self.assertFalse(g["best_contacts"][0]["is_agency_suspect"])
        self.assertTrue(g["best_contacts"][1]["is_agency_suspect"])

    def test_merge_rule_2_brand_owner_uscc_lists_all_license_holders(self):
        shops = [
            {
                "platform": "天猫",
                "shop_key": "tm-flag",
                "shop_name": "森风旗舰店",
                "brand": "森风",
                "target_spu": 10,
                "exact_shop_spu_seen": 16,
                "match_grade": "高匹配",
                "sales_display_value": 12000,
            },
            {
                "platform": "抖音",
                "shop_key": "dy-auth",
                "shop_name": "森风授权专卖店",
                "brand": "森风",
                "target_spu": 8,
                "exact_shop_spu_seen": 20,
                "match_grade": "达标",
                "sales_display_value": 34000,
            },
        ]
        entities = {
            "lic1": {"entity_id": "lic1", "company_name": "杭州森风商贸有限公司", "credit_code": USCC_A},
            "lic2": {"entity_id": "lic2", "company_name": "宁波授权运营有限公司", "credit_code": USCC_B},
            "bo": {"entity_id": "bo", "company_name": "上海森风品牌管理有限公司", "credit_code": USCC_BRAND},
            "fac": {"entity_id": "fac", "company_name": "义乌森风实业工厂", "credit_code": USCC_FACTORY},
        }
        links = {
            ("天猫", "tm-flag"): [
                {"entity_id": "lic1", "role": "license_holder", "evidence_level": 1},
                {"entity_id": "bo", "role": "brand_owner", "evidence_level": 3, "evidence_type": "trademark_verified"},
                {"entity_id": "fac", "role": "factory", "evidence_level": 3},
            ],
            ("抖音", "dy-auth"): [
                {"entity_id": "lic2", "role": "license_holder", "evidence_level": 1},
                {"entity_id": "bo", "role": "brand_owner", "evidence_level": 3, "evidence_type": "brand_authorization"},
            ],
        }
        contacts = {
            "bo": [{"phone": "02155551234", "status": "cross_validated", "confidence_grade": "A"}],
            "lic1": [{"phone": "057181112222", "status": "single_source", "confidence_grade": "B"}],
        }

        groups = rollup_merchants(shops, entities, links, contacts)
        self.assertEqual(len(groups), 1)
        g = groups[0]
        self.assertEqual(g["rollup_basis"], "brand_owner_uscc")
        self.assertEqual(g["group_id"], f"MG-BO-{USCC_BRAND}")
        lic_names = {e["company_name"] for e in g["license_entities"]}
        self.assertEqual(lic_names, {"杭州森风商贸有限公司", "宁波授权运营有限公司"})
        self.assertEqual(g["brand_owner_entity"]["credit_code"], USCC_BRAND)
        self.assertEqual(g["factory_entity"]["credit_code"], USCC_FACTORY)
        self.assertEqual(g["platforms"], ["天猫", "抖音"])

    def test_merge_rule_3_no_guessing_and_invalid_uscc_blocked(self):
        shops = [
            {"platform": "淘宝", "shop_key": "tb-1", "shop_name": "晨光好物店", "brand": "晨光家品", "target_spu": 6, "exact_shop_spu_seen": 15},
            {"platform": "拼多多", "shop_key": "pdd-1", "shop_name": "晨光百货店", "brand": "晨光 家品", "target_spu": 6, "exact_shop_spu_seen": 15},
        ]
        # Deliberately invalid USCC check digit — must NOT merge!
        bad_uscc = USCC_A[:-1] + ("0" if USCC_A[-1] != "0" else "1")
        entities = {
            "bad1": {"entity_id": "bad1", "company_name": "未核验甲", "credit_code": bad_uscc},
        }
        links = {
            ("淘宝", "tb-1"): [{"entity_id": "bad1", "role": "license_holder", "evidence_level": 2}],
            ("拼多多", "pdd-1"): [{"entity_id": "bad1", "role": "license_holder", "evidence_level": 2}],
        }
        groups = rollup_merchants(shops, entities, links, {})
        self.assertEqual(len(groups), 2)
        for g in groups:
            self.assertEqual(g["rollup_basis"], "unverified_shop")
            self.assertTrue(g["suspected_brand_cluster"])
            self.assertEqual(g["priority_tier"], "P3-待核验")

    def test_load_job_evidence_bridges_sqlite_browser_cache_phone_hunt_and_legacy(self):
        with tempfile.TemporaryDirectory() as directory:
            job_dir = Path(directory)
            create_job("按摩梳", job_dir)
            db_path = job_dir / "merchants.db"

            # 1. SQLite cache with Douyin shop, entity, contact, and pending gate
            with MerchantCacheDB(db_path) as db:
                db.upsert_shop(
                    platform="抖音",
                    shop_key="dy-100",
                    shop_name="青禾抖音官方店",
                    shop_url="https://v.douyin.com/example/",
                    brand="青禾",
                    shop_type="抖音旗舰店",
                    metrics={
                        "target_spu": 12,
                        "exact_shop_spu_seen": 20,
                        "target_share": 0.6,
                        "match_grade": "高匹配",
                        "passes_minimum": True,
                        "sold_count": 42000,
                    },
                )
                db.upsert_entity(
                    entity_id="ent-qh",
                    company_name="杭州青禾科技有限公司",
                    credit_code=USCC_A,
                    address="浙江省杭州市滨江区江南大道1号",
                    source="sqlite_seed",
                )
                db.link_shop_entity(
                    platform="抖音",
                    shop_key="dy-100",
                    entity_id="ent-qh",
                    role="license_holder",
                    evidence_type="platform_qualification",
                    evidence_level=1,
                    confidence="已核验",
                )
                db.save_resolved_contact(
                    entity_id="ent-qh",
                    phone="057188001122",
                    role="license_holder",
                    status="cross_validated",
                    confidence_grade="A",
                    is_agency_suspect=False,
                    contact_person="李总",
                    contact_title="创始人",
                    evidence={"sources": ["年报", "官网"], "source_url": "https://example.invalid/contact"},
                )
                db.enqueue_gate(
                    job_id="job-1",
                    site="riskbird",
                    action="captcha",
                    reason="CHALLENGE_REQUIRED",
                    target_ref="青禾抖音官方店",
                    source_url="https://www.riskbird.com/example",
                    message="请在浏览器完成验证后继续",
                )

            # 2. Legacy assortment_audit.json + platform_qualifications.json
            write_json(job_dir / "assortment_audit.json", {
                "tm-qh": {
                    "category": "按摩梳",
                    "shop_name": "青禾天猫旗舰店",
                    "platform": "天猫",
                    "brand": "青禾",
                    "exact_shop_spu_seen": 20,
                    "target_spu": 14,
                    "electric_spu": 2,
                    "accessory_spu": 0,
                    "unrelated_spu": 6,
                    "target_share": 0.7,
                    "passes_minimum": True,
                    "match_grade": "高匹配",
                    "shop_url": "https://qinghe.tmall.com/",
                    "target_items": [{"sales": "1.5万人付款"}],
                },
                "rej-1": {
                    "category": "按摩梳",
                    "shop_name": "杂货小店",
                    "platform": "淘宝",
                    "exact_shop_spu_seen": 30,
                    "target_spu": 2,
                    "electric_spu": 0,
                    "accessory_spu": 5,
                    "unrelated_spu": 23,
                    "target_share": 2 / 30,
                    "passes_minimum": False,
                    "match_grade": "不达标",
                    "shop_url": "https://shop.example/rej",
                },
            })
            write_json(job_dir / "platform_qualifications.json", {
                "青禾天猫旗舰店": {
                    "status": "verified",
                    "company_name": "杭州青禾科技有限公司",
                    "credit_code": USCC_A,
                    "legal_person": "李青禾",
                    "address": "浙江省杭州市滨江区江南大道1号",
                    "source_url": "https://zhaoshang.tmall.com/maintaininfo/liangzhao.htm",
                    "evidence_type": "platform_qualification",
                }
            })

            # 3. Riskbird browser_cache.json (fixing v1.1.3 disconnect!)
            write_json(job_dir / "browser_cache.json", {
                "schema_version": 1,
                "records": {
                    "hash-1": {
                        "shop_name": "青禾天猫旗舰店",
                        "company": "杭州青禾科技有限公司",
                        "credit_code": USCC_A,
                        "phones": ["13900001111"],
                        "emails": ["biz@qinghe.example"],
                        "contact_status": "visible_records",
                        "source": "riskbird_web",
                        "source_url": "https://www.riskbird.com/ent/qh",
                        "captured_at": "2026-12-30T10:00:00+00:00",
                    }
                },
            })

            # 4. public_phone_hunt output (phone_hunt_reconciled.json)
            write_json(job_dir / "phone_hunt_reconciled.json", {
                "companies": [
                    {
                        "company": "杭州青禾科技有限公司",
                        "credit_code": USCC_A,
                        "phones": [
                            {
                                "number": "13700002222",
                                "status": "cross_validated",
                                "sources": ["qcc_public", "aiqicha_public"],
                                "labels": ["年报电话"],
                                "fragments": [{"value": "137****2222", "source": "qcc_public", "source_url": "https://example.invalid/ph"}],
                            }
                        ],
                        "unresolved": [{"masked": ["136****9999"], "sources": ["public_dir"]}],
                    }
                ]
            })

            evidence = load_job_evidence(job_dir, db_path=db_path)
            self.assertEqual(len(evidence["shops"]), 2)
            self.assertEqual(len(evidence["rejected_shops"]), 1)
            self.assertEqual(evidence["cache_stats"]["browser_cache_count"], 1)
            self.assertEqual(evidence["cache_stats"]["phone_hunt_count"], 1)
            self.assertEqual(len(evidence["pending_gates"]), 1)

            groups = rollup_merchants(
                evidence["shops"],
                evidence["entities_by_id"],
                evidence["links_by_shop"],
                evidence["contacts_by_entity"],
                pending_gates=evidence["pending_gates"],
            )
            self.assertEqual(len(groups), 1)
            g = groups[0]
            self.assertEqual(g["group_id"], f"MG-{USCC_A}")
            self.assertEqual(g["platforms"], ["天猫", "抖音"])
            phones = {c["phone"] for c in g["best_contacts"]}
            self.assertTrue({"057188001122", "13900001111", "13700002222"}.issubset(phones))
            self.assertEqual(len(g["pending_gates"]), 1)


class WorkbookFormulaAndV2Tests(unittest.TestCase):
    def _build_rich_v2_job(self, directory):
        job_dir = Path(directory)
        create_job("按摩梳", job_dir)
        db_path = job_dir / "merchants.db"

        with MerchantCacheDB(db_path) as db:
            db.upsert_shop(
                platform="抖音",
                shop_key="dy-200",
                shop_name="云舒抖音旗舰店",
                shop_url="https://v.douyin.com/yunshu",
                brand="云舒",
                shop_type="抖音旗舰店",
                metrics={
                    "target_spu": 15,
                    "exact_shop_spu_seen": 25,
                    "target_share": 0.6,
                    "match_grade": "高匹配",
                    "passes_minimum": True,
                    "sold_count": 58000,
                },
            )
            db.upsert_entity(
                entity_id="e-ys",
                company_name="杭州云舒科技有限公司",
                credit_code=USCC_A,
                address="浙江省杭州市西湖区学院路88号",
                source="sqlite_cache",
            )
            db.link_shop_entity(
                platform="抖音",
                shop_key="dy-200",
                entity_id="e-ys",
                role="license_holder",
                evidence_type="platform_qualification",
                evidence_level=1,
            )
            db.save_resolved_contact(
                entity_id="e-ys",
                phone="057188886666",
                role="license_holder",
                status="cross_validated",
                confidence_grade="A",
                is_agency_suspect=False,
                contact_person="王经理",
                contact_title="运营总监",
                evidence={"sources": ["年报", "风鸟网页"], "source_url": "https://example.invalid/ys"},
            )
            db.enqueue_gate(
                job_id="job-v2",
                site="qcc",
                action="login",
                reason="AUTH_REQUIRED",
                target_ref="云舒天猫旗舰店",
                source_url="https://agent.qcc.com/",
                message="请登录后继续",
            )

        write_json(job_dir / "assortment_audit.json", {
            "tm-ys": {
                "category": "按摩梳",
                "shop_name": "云舒天猫旗舰店",
                "platform": "天猫",
                "brand": "云舒",
                "exact_shop_spu_seen": 20,
                "target_spu": 12,
                "electric_spu": 1,
                "accessory_spu": 0,
                "unrelated_spu": 8,
                "target_share": 0.6,
                "passes_minimum": True,
                "match_grade": "高匹配",
                "shop_url": "https://yunshu.tmall.com/",
                "target_items": [{"sales": "2.3万人付款"}],
            },
            "pdd-unv": {
                "category": "按摩梳",
                "shop_name": "星野拼多多店",
                "platform": "拼多多",
                "brand": "星野",
                "exact_shop_spu_seen": 30,
                "target_spu": 10,
                "electric_spu": 0,
                "accessory_spu": 0,
                "unrelated_spu": 20,
                "target_share": 1 / 3,
                "passes_minimum": True,
                "match_grade": "达标",
                "shop_url": "https://mobile.yangkeduo.com/example",
                "sales_display_value": 100000,
                "sales_display_unit": "拼多多累计已拼",
            },
        })
        write_json(job_dir / "platform_qualifications.json", {
            "云舒天猫旗舰店": {
                "status": "verified",
                "company_name": "杭州云舒科技有限公司",
                "credit_code": USCC_A,
                "legal_person": "王云舒",
                "address": "浙江省杭州市西湖区学院路88号",
                "source_url": "https://zhaoshang.tmall.com/maintaininfo/liangzhao.htm",
                "evidence_type": "platform_qualification",
            }
        })
        return job_dir, db_path

    def test_expected_formulas_preserves_legacy_default_and_supports_shifted_cols(self):
        with tempfile.TemporaryDirectory() as directory:
            job = create_job("按摩梳", directory)
            legacy = expected_formulas(4, job)
            self.assertTrue(legacy[0].startswith("=IFERROR(E4/F4,0)"))
            self.assertIn("G4>=", legacy[1])
            shifted = expected_formulas(4, job, target_col="F", total_col="G", share_col="H")
            self.assertEqual(shifted[0], "=IFERROR(F4/G4,0)")
            self.assertIn("H4>=", shifted[1])

    def test_build_and_verify_v2_compact_2_sheet_default(self):
        with tempfile.TemporaryDirectory() as directory:
            job_dir, db_path = self._build_rich_v2_job(directory)
            wb_path = build_v2_workbook(job_dir, db_path=db_path)

            res = verify_v2_workbook(job_dir, wb_path, db_path=db_path)
            self.assertTrue(res["ok"])
            self.assertEqual(res["version"], "2.0")
            self.assertEqual(res["layout"], "compact_2sheet")
            self.assertEqual(res["formal_shops"], 3)
            self.assertEqual(res["merchant_groups"], 2)

            vbook = load_workbook(wb_path, data_only=True)
            try:
                self.assertEqual(vbook.sheetnames, V2_COMPACT_SHEET_NAMES)
                call = vbook["招商拨打清单"]
                ch = {c.value: c.column for c in call[3]}
                self.assertEqual(call.cell(4, ch["统一社会信用代码"]).number_format, "@")
                self.assertEqual(call.cell(4, ch["首选电话"]).value, "057188886666")
                self.assertEqual(call.cell(4, ch["首选电话"]).number_format, "@")
                self.assertEqual(call.cell(4, ch["主体核验状态"]).value, "已核验营业执照")
                self.assertIn("多源交叉一致", call.cell(4, ch["电话靠谱度"]).value)
                # Ensure zero raw engineering MG-U- IDs leak into Sheet 1 headers
                self.assertNotIn("主体组ID", ch)
            finally:
                vbook.close()

    def test_build_and_verify_v2_8_sheet_workbook(self):
        with tempfile.TemporaryDirectory() as directory:
            job_dir, db_path = self._build_rich_v2_job(directory)
            wb_path = build_v2_workbook(job_dir, db_path=db_path, layout="full")

            res = verify_v2_workbook(job_dir, wb_path, db_path=db_path)
            self.assertTrue(res["ok"])
            self.assertEqual(res["version"], "2.0")
            self.assertEqual(res["formal_shops"], 3)
            self.assertEqual(res["merchant_groups"], 2)
            self.assertEqual(res["platforms"], ["天猫", "抖音", "拼多多"])

            fbook = load_workbook(wb_path, data_only=False)
            vbook = load_workbook(wb_path, data_only=True)
            try:
                self.assertEqual(fbook.sheetnames, V2_SHEET_NAMES)
                war = vbook["主体招商作战表"]
                war_h = {c.value: c.column for c in war[3]}
                self.assertEqual(war.cell(4, war_h["主体组ID"]).value, f"MG-{USCC_A}")
                self.assertEqual(war.cell(4, war_h["统一社会信用代码"]).number_format, "@")
                self.assertIsInstance(war.cell(4, war_h["统一社会信用代码"]).value, str)
                self.assertEqual(war.cell(4, war_h["首选可拨电话"]).value, "057188886666")
                self.assertEqual(war.cell(4, war_h["首选可拨电话"]).number_format, "@")
                self.assertIn("天猫付款下限: 23,000", war.cell(4, war_h["各平台销量口径摘要"]).value)
                self.assertIn("抖音已售: 58,000", war.cell(4, war_h["各平台销量口径摘要"]).value)

                detail = vbook["全平台店铺明细"]
                dh = {c.value: c.column for c in detail[3]}
                self.assertEqual(dh["目标SPU"], 6)
                self.assertEqual(dh["精确店铺SPU"], 7)
                self.assertEqual(dh["相关占比"], 8)
                self.assertEqual(dh["匹配等级"], 9)

                gates = vbook["未确认与门禁待办"]
                gate_vals = [c.value for r in gates.iter_rows(min_row=3, max_row=5) for c in r if c.value]
                self.assertIn("qcc", gate_vals)
                self.assertIn("AUTH_REQUIRED", gate_vals)
            finally:
                fbook.close()
                vbook.close()

    def test_verify_v2_rejects_uncomputed_formula_and_corrupted_uscc_and_license(self):
        with tempfile.TemporaryDirectory() as directory:
            job_dir, db_path = self._build_rich_v2_job(directory)
            wb_path = build_v2_workbook(job_dir, db_path=db_path, layout="full")

            # 1. Re-saving with openpyxl clears cached formula values
            wb = load_workbook(wb_path)
            wb.save(wb_path)
            wb.close()
            with self.assertRaisesRegex(AssertionError, "uncomputed formula"):
                verify_v2_workbook(job_dir, wb_path, db_path=db_path)

            # 2. Rebuild, then corrupt USCC into numeric float
            wb_path = build_v2_workbook(job_dir, db_path=db_path, layout="full")
            wb = load_workbook(wb_path)
            war = wb["主体招商作战表"]
            wh = {c.value: c.column for c in war[3]}
            war.cell(4, wh["统一社会信用代码"], 9.1330106e17)
            wb.save(wb_path)
            wb.close()
            cache_generated_formulas(wb_path, load_job(job_dir), sheet_name="全平台店铺明细")
            with self.assertRaisesRegex(AssertionError, "must be stored as text string"):
                verify_v2_workbook(job_dir, wb_path, db_path=db_path)

            # 3. Rebuild, then tamper platform license company
            wb_path = build_v2_workbook(job_dir, db_path=db_path, layout="full")
            wb = load_workbook(wb_path)
            det = wb["全平台店铺明细"]
            dh = {c.value: c.column for c in det[3]}
            for r in range(4, det.max_row + 1):
                if det.cell(r, dh["店铺名"]).value == "云舒天猫旗舰店":
                    det.cell(r, dh["平台营业执照公司名称"], "篡改后的公司")
            wb.save(wb_path)
            wb.close()
            cache_generated_formulas(wb_path, load_job(job_dir), sheet_name="全平台店铺明细")
            with self.assertRaisesRegex(AssertionError, "平台营业执照公司名称不一致"):
                verify_v2_workbook(job_dir, wb_path, db_path=db_path)

            # 4. Rebuild, then tamper group_id
            wb_path = build_v2_workbook(job_dir, db_path=db_path, layout="full")
            wb = load_workbook(wb_path)
            war = wb["主体招商作战表"]
            wh = {c.value: c.column for c in war[3]}
            war.cell(4, wh["主体组ID"], "MG-TAMPERED")
            wb.save(wb_path)
            wb.close()
            cache_generated_formulas(wb_path, load_job(job_dir), sheet_name="全平台店铺明细")
            with self.assertRaisesRegex(AssertionError, "主体组集合与归并结果不一致"):
                verify_v2_workbook(job_dir, wb_path, db_path=db_path)

    def test_cli_flags_v2_and_legacy_default(self):
        with tempfile.TemporaryDirectory() as directory:
            job_dir, db_path = self._build_rich_v2_job(directory)
            # Legacy default build -> 6 sheets
            legacy_out = Path(directory) / "legacy.xlsx"
            cp = subprocess.run(
                [sys.executable, "-X", "utf8", str(ROOT / "scripts" / "build_workbook.py"),
                 "--job-dir", str(job_dir), "--output", str(legacy_out)],
                capture_output=True, text=True, check=True,
            )
            self.assertTrue(legacy_out.is_file(), cp.stderr)
            res_leg = verify(job_dir, legacy_out)
            self.assertTrue(res_leg["ok"])

            # --v2 build & verify -> 8 sheets
            v2_out = Path(directory) / "v2.xlsx"
            subprocess.run(
                [sys.executable, "-X", "utf8", str(ROOT / "scripts" / "build_workbook.py"),
                 "--job-dir", str(job_dir), "--output", str(v2_out), "--v2", "--db", str(db_path)],
                capture_output=True, text=True, check=True,
            )
            cp_v = subprocess.run(
                [sys.executable, "-X", "utf8", str(ROOT / "scripts" / "verify_job.py"),
                 "--job-dir", str(job_dir), "--workbook", str(v2_out), "--v2", "--db", str(db_path)],
                capture_output=True, text=True, check=True,
            )
            payload = json.loads(cp_v.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["version"], "2.0")
            self.assertEqual(payload["merchant_groups"], 2)


if __name__ == "__main__":
    unittest.main()
