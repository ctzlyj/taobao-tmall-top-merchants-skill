"""Persistent SQLite WAL cache, entity graph, quota tracker, and human-gate queue.

Designed for multi-lane concurrent execution (Python stdlib `sqlite3`, zero
third-party dependencies). Enforces hard compliance invariants:
- Rejects any write containing cookies, tokens, Authorization headers, or API keys.
- Never returns blocked/auth-required/rate-limited records as valid TTL cache hits.
- Uses WAL mode + busy_timeout so parallel discovery/contact lanes never overwrite each other.
"""

import hashlib
import json
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path


SECRET_PATTERN = re.compile(
    r"(?:cookie|authorization|api[-_]?key|access[-_]?token|refresh[-_]?token|password|fn_api_key|qcc_auth)\s*[:=]",
    re.I,
)
URL_SECRET_PARAM = re.compile(r"[?&](?:cookie|token|auth|api_?key|password|session)=", re.I)

BLOCKED_STATUSES = {
    "auth_required",
    "challenge_required",
    "rate_limited",
    "contact_access_required",
    "access_blocked",
    "risk_control",
    "failed",
    "error",
}

DEFAULT_SHOP_TTL = 24 * 3600
DEFAULT_ENTITY_TTL = 7 * 24 * 3600
DEFAULT_PHONE_TTL = 24 * 3600


def _now_utc():
    return datetime.now(timezone.utc)


def _iso_now():
    return _now_utc().isoformat()


def _parse_iso(value):
    try:
        dt = datetime.fromisoformat(str(value))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _assert_no_secret(value):
    if value is None:
        return
    if isinstance(value, str):
        if SECRET_PATTERN.search(value) or URL_SECRET_PARAM.search(value):
            raise ValueError("SECRET_LEAK_REJECTED")
        return
    if isinstance(value, dict):
        for k, v in value.items():
            _assert_no_secret(str(k))
            _assert_no_secret(v)
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _assert_no_secret(item)


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'category_discovery',
    rule_fingerprint TEXT NOT NULL DEFAULT '',
    config_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'created',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS shops (
    platform TEXT NOT NULL,
    shop_key TEXT NOT NULL,
    shop_name TEXT NOT NULL,
    shop_url TEXT NOT NULL DEFAULT '',
    brand TEXT NOT NULL DEFAULT '',
    shop_type TEXT NOT NULL DEFAULT '',
    metrics_json TEXT NOT NULL DEFAULT '{}',
    purity_grade TEXT NOT NULL DEFAULT '',
    rule_fingerprint TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ok',
    captured_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY (platform, shop_key)
);

CREATE INDEX IF NOT EXISTS idx_shops_name ON shops (shop_name);
CREATE INDEX IF NOT EXISTS idx_shops_brand ON shops (brand);

CREATE TABLE IF NOT EXISTS entities (
    entity_id TEXT PRIMARY KEY,
    credit_code TEXT NOT NULL DEFAULT '',
    company_name TEXT NOT NULL,
    former_names_json TEXT NOT NULL DEFAULT '[]',
    legal_name TEXT NOT NULL DEFAULT '',
    address TEXT NOT NULL DEFAULT '',
    province TEXT NOT NULL DEFAULT '',
    city TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ok',
    trademarks_json TEXT NOT NULL DEFAULT '[]',
    raw_json TEXT NOT NULL DEFAULT '{}',
    source TEXT NOT NULL DEFAULT '',
    captured_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_entities_credit ON entities (credit_code);
CREATE INDEX IF NOT EXISTS idx_entities_name ON entities (company_name);

CREATE TABLE IF NOT EXISTS shop_entity_links (
    platform TEXT NOT NULL,
    shop_key TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    role TEXT NOT NULL,
    evidence_type TEXT NOT NULL DEFAULT '',
    evidence_level INTEGER NOT NULL DEFAULT 5,
    confidence TEXT NOT NULL DEFAULT '',
    conflict_note TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    captured_at TEXT NOT NULL,
    PRIMARY KEY (platform, shop_key, entity_id, role)
);

CREATE TABLE IF NOT EXISTS phone_observations (
    obs_id TEXT PRIMARY KEY,
    entity_id TEXT NOT NULL,
    raw_value TEXT NOT NULL,
    normalized_pattern TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL,
    source_url TEXT NOT NULL DEFAULT '',
    label TEXT NOT NULL DEFAULT '',
    shared_entity_count INTEGER,
    geo_province TEXT NOT NULL DEFAULT '',
    geo_city TEXT NOT NULL DEFAULT '',
    carrier TEXT NOT NULL DEFAULT '',
    explicit_contact_json TEXT NOT NULL DEFAULT '{}',
    captured_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_phone_obs_entity ON phone_observations (entity_id);

CREATE TABLE IF NOT EXISTS resolved_contacts (
    entity_id TEXT NOT NULL,
    phone TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'license_holder',
    status TEXT NOT NULL,
    confidence_grade TEXT NOT NULL DEFAULT 'C',
    is_agency_suspect INTEGER NOT NULL DEFAULT 0,
    agency_reasons_json TEXT NOT NULL DEFAULT '[]',
    contact_person TEXT NOT NULL DEFAULT '未披露/未确认',
    contact_title TEXT NOT NULL DEFAULT '未披露/未确认',
    opening_script TEXT NOT NULL DEFAULT '',
    evidence_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (entity_id, phone)
);

CREATE TABLE IF NOT EXISTS site_quotas (
    site TEXT NOT NULL,
    date_key TEXT NOT NULL,
    used_count INTEGER NOT NULL DEFAULT 0,
    last_call_at REAL NOT NULL DEFAULT 0.0,
    circuit_open_until REAL NOT NULL DEFAULT 0.0,
    circuit_reason TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (site, date_key)
);

CREATE TABLE IF NOT EXISTS pending_gates (
    gate_id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    site TEXT NOT NULL,
    action TEXT NOT NULL,
    reason TEXT NOT NULL,
    target_ref TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    resolved_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_gates_job_status ON pending_gates (job_id, status);
"""


def default_cache_db_path():
    return Path.home() / ".zhaoshang_cache" / "merchants.db"


class MerchantCacheDB:
    """Thread- and multi-process-safe SQLite WAL store for v2.0 merchant discovery."""

    def __init__(self, db_path=None):
        self.db_path = Path(db_path) if db_path else default_cache_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA synchronous=NORMAL;")
        self.conn.execute("PRAGMA busy_timeout=10000;")
        self.conn.executescript(SCHEMA_SQL)

    def close(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def journal_mode(self):
        row = self.conn.execute("PRAGMA journal_mode;").fetchone()
        return str(row[0]) if row else ""

    def list_tables(self):
        rows = self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        return sorted(row[0] for row in rows)

    # --- Jobs ---

    def upsert_job(self, job_id, category, mode="category_discovery", rule_fingerprint="", config=None, status="running"):
        _assert_no_secret(config)
        now = _iso_now()
        self.conn.execute(
            """
            INSERT INTO jobs (job_id, category, mode, rule_fingerprint, config_json, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_id) DO UPDATE SET
                category=excluded.category,
                mode=excluded.mode,
                rule_fingerprint=excluded.rule_fingerprint,
                config_json=excluded.config_json,
                status=excluded.status,
                updated_at=excluded.updated_at
            """,
            (job_id, category, mode, rule_fingerprint, json.dumps(config or {}, ensure_ascii=False), status, now, now),
        )

    def get_job(self, job_id):
        row = self.conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if not row:
            return None
        data = dict(row)
        data["config"] = json.loads(data.pop("config_json") or "{}")
        return data

    # --- Shops ---

    def upsert_shop(
        self,
        platform,
        shop_key,
        shop_name,
        shop_url="",
        brand="",
        shop_type="",
        metrics=None,
        purity_grade="",
        rule_fingerprint="",
        status="ok",
        captured_at=None,
        ttl_seconds=DEFAULT_SHOP_TTL,
    ):
        _assert_no_secret([platform, shop_key, shop_name, shop_url, brand, metrics])
        ts = _parse_iso(captured_at) if captured_at else _now_utc()
        if ts is None:
            ts = _now_utc()
        expires = (ts + timedelta(seconds=ttl_seconds)).isoformat()
        self.conn.execute(
            """
            INSERT INTO shops (platform, shop_key, shop_name, shop_url, brand, shop_type,
                               metrics_json, purity_grade, rule_fingerprint, status, captured_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(platform, shop_key) DO UPDATE SET
                shop_name=excluded.shop_name,
                shop_url=excluded.shop_url,
                brand=excluded.brand,
                shop_type=excluded.shop_type,
                metrics_json=excluded.metrics_json,
                purity_grade=excluded.purity_grade,
                rule_fingerprint=excluded.rule_fingerprint,
                status=excluded.status,
                captured_at=excluded.captured_at,
                expires_at=excluded.expires_at
            """,
            (
                platform, shop_key, shop_name, shop_url, brand, shop_type,
                json.dumps(metrics or {}, ensure_ascii=False), purity_grade,
                rule_fingerprint, status, ts.isoformat(), expires,
            ),
        )

    def get_shop(self, platform, shop_key, rule_fingerprint=None, allow_expired=False):
        row = self.conn.execute(
            "SELECT * FROM shops WHERE platform=? AND shop_key=?",
            (platform, shop_key),
        ).fetchone()
        if not row:
            return None
        if str(row["status"]).lower() in BLOCKED_STATUSES:
            return None
        if rule_fingerprint is not None and row["rule_fingerprint"] != rule_fingerprint:
            return None
        if not allow_expired:
            exp = _parse_iso(row["expires_at"])
            if exp is None or exp < _now_utc():
                return None
        data = dict(row)
        data["metrics"] = json.loads(data.pop("metrics_json") or "{}")
        return data

    # --- Entities & Links ---

    def upsert_entity(
        self,
        entity_id,
        company_name,
        credit_code="",
        former_names=None,
        legal_name="",
        address="",
        province="",
        city="",
        status="ok",
        trademarks=None,
        raw=None,
        source="",
        captured_at=None,
        ttl_seconds=DEFAULT_ENTITY_TTL,
    ):
        _assert_no_secret([entity_id, company_name, credit_code, legal_name, address, raw, source])
        ts = _parse_iso(captured_at) if captured_at else _now_utc()
        if ts is None:
            ts = _now_utc()
        expires = (ts + timedelta(seconds=ttl_seconds)).isoformat()
        self.conn.execute(
            """
            INSERT INTO entities (entity_id, credit_code, company_name, former_names_json, legal_name,
                                  address, province, city, status, trademarks_json, raw_json, source,
                                  captured_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(entity_id) DO UPDATE SET
                credit_code=excluded.credit_code,
                company_name=excluded.company_name,
                former_names_json=excluded.former_names_json,
                legal_name=excluded.legal_name,
                address=excluded.address,
                province=excluded.province,
                city=excluded.city,
                status=excluded.status,
                trademarks_json=excluded.trademarks_json,
                raw_json=excluded.raw_json,
                source=excluded.source,
                captured_at=excluded.captured_at,
                expires_at=excluded.expires_at
            """,
            (
                entity_id, credit_code, company_name,
                json.dumps(former_names or [], ensure_ascii=False),
                legal_name, address, province, city, status,
                json.dumps(trademarks or [], ensure_ascii=False),
                json.dumps(raw or {}, ensure_ascii=False),
                source, ts.isoformat(), expires,
            ),
        )

    def get_entity(self, entity_id=None, credit_code=None, allow_expired=False):
        if entity_id:
            row = self.conn.execute("SELECT * FROM entities WHERE entity_id=?", (entity_id,)).fetchone()
        elif credit_code:
            row = self.conn.execute("SELECT * FROM entities WHERE credit_code=?", (credit_code,)).fetchone()
        else:
            return None
        if not row or str(row["status"]).lower() in BLOCKED_STATUSES:
            return None
        if not allow_expired:
            exp = _parse_iso(row["expires_at"])
            if exp is None or exp < _now_utc():
                return None
        data = dict(row)
        data["former_names"] = json.loads(data.pop("former_names_json") or "[]")
        data["trademarks"] = json.loads(data.pop("trademarks_json") or "[]")
        data["raw"] = json.loads(data.pop("raw_json") or "{}")
        return data

    def count_entities(self):
        return int(self.conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0])

    def link_shop_entity(
        self,
        platform,
        shop_key,
        entity_id,
        role,
        evidence_type="",
        evidence_level=5,
        confidence="",
        conflict_note="",
        source_url="",
        captured_at=None,
    ):
        _assert_no_secret([platform, shop_key, entity_id, role, evidence_type, conflict_note, source_url])
        ts = captured_at or _iso_now()
        self.conn.execute(
            """
            INSERT INTO shop_entity_links (platform, shop_key, entity_id, role, evidence_type,
                                           evidence_level, confidence, conflict_note, source_url, captured_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(platform, shop_key, entity_id, role) DO UPDATE SET
                evidence_type=excluded.evidence_type,
                evidence_level=excluded.evidence_level,
                confidence=excluded.confidence,
                conflict_note=excluded.conflict_note,
                source_url=excluded.source_url,
                captured_at=excluded.captured_at
            """,
            (platform, shop_key, entity_id, role, evidence_type, int(evidence_level), confidence, conflict_note, source_url, ts),
        )

    def get_shop_links(self, platform, shop_key):
        rows = self.conn.execute(
            "SELECT * FROM shop_entity_links WHERE platform=? AND shop_key=? ORDER BY evidence_level ASC, role ASC",
            (platform, shop_key),
        ).fetchall()
        return [dict(row) for row in rows]

    # --- Phone observations & resolved contacts ---

    def record_phone_observation(
        self,
        entity_id,
        raw_value,
        source,
        source_url="",
        normalized_pattern="",
        label="",
        shared_entity_count=None,
        geo_province="",
        geo_city="",
        carrier="",
        explicit_contact=None,
        captured_at=None,
        ttl_seconds=DEFAULT_PHONE_TTL,
    ):
        _assert_no_secret([entity_id, raw_value, source, source_url, label, explicit_contact])
        ts = _parse_iso(captured_at) if captured_at else _now_utc()
        if ts is None:
            ts = _now_utc()
        expires = (ts + timedelta(seconds=ttl_seconds)).isoformat()
        obs_id = hashlib.sha256(
            f"{entity_id}|{source}|{raw_value}|{label}|{source_url}".encode("utf-8")
        ).hexdigest()[:24]
        self.conn.execute(
            """
            INSERT INTO phone_observations (
                obs_id, entity_id, raw_value, normalized_pattern, source, source_url, label,
                shared_entity_count, geo_province, geo_city, carrier, explicit_contact_json,
                captured_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(obs_id) DO UPDATE SET
                normalized_pattern=excluded.normalized_pattern,
                shared_entity_count=excluded.shared_entity_count,
                geo_province=excluded.geo_province,
                geo_city=excluded.geo_city,
                carrier=excluded.carrier,
                explicit_contact_json=excluded.explicit_contact_json,
                captured_at=excluded.captured_at,
                expires_at=excluded.expires_at
            """,
            (
                obs_id, entity_id, raw_value, normalized_pattern, source, source_url, label,
                shared_entity_count, geo_province, geo_city, carrier,
                json.dumps(explicit_contact or {}, ensure_ascii=False),
                ts.isoformat(), expires,
            ),
        )
        return obs_id

    def get_phone_observations(self, entity_id, allow_expired=False):
        rows = self.conn.execute(
            "SELECT * FROM phone_observations WHERE entity_id=? ORDER BY captured_at DESC",
            (entity_id,),
        ).fetchall()
        now = _now_utc()
        out = []
        for row in rows:
            if not allow_expired:
                exp = _parse_iso(row["expires_at"])
                if exp is None or exp < now:
                    continue
            item = dict(row)
            item["explicit_contact"] = json.loads(item.pop("explicit_contact_json") or "{}")
            out.append(item)
        return out

    def save_resolved_contact(
        self,
        entity_id,
        phone,
        role="license_holder",
        status="single_source",
        confidence_grade="C",
        is_agency_suspect=False,
        agency_reasons=None,
        contact_person="未披露/未确认",
        contact_title="未披露/未确认",
        opening_script="",
        evidence=None,
    ):
        _assert_no_secret([entity_id, phone, role, contact_person, contact_title, opening_script, evidence])
        self.conn.execute(
            """
            INSERT INTO resolved_contacts (
                entity_id, phone, role, status, confidence_grade, is_agency_suspect,
                agency_reasons_json, contact_person, contact_title, opening_script, evidence_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(entity_id, phone) DO UPDATE SET
                role=excluded.role,
                status=excluded.status,
                confidence_grade=excluded.confidence_grade,
                is_agency_suspect=excluded.is_agency_suspect,
                agency_reasons_json=excluded.agency_reasons_json,
                contact_person=excluded.contact_person,
                contact_title=excluded.contact_title,
                opening_script=excluded.opening_script,
                evidence_json=excluded.evidence_json,
                updated_at=excluded.updated_at
            """,
            (
                entity_id, phone, role, status, confidence_grade, int(bool(is_agency_suspect)),
                json.dumps(agency_reasons or [], ensure_ascii=False),
                contact_person, contact_title, opening_script,
                json.dumps(evidence or {}, ensure_ascii=False),
                _iso_now(),
            ),
        )

    def get_resolved_contacts(self, entity_id):
        rows = self.conn.execute(
            "SELECT * FROM resolved_contacts WHERE entity_id=? ORDER BY confidence_grade ASC, is_agency_suspect ASC",
            (entity_id,),
        ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["is_agency_suspect"] = bool(item["is_agency_suspect"])
            item["agency_reasons"] = json.loads(item.pop("agency_reasons_json") or "[]")
            item["evidence"] = json.loads(item.pop("evidence_json") or "{}")
            out.append(item)
        return out

    # --- Quotas, Circuit Breakers, Cross-Process Throttling & Human Gates ---

    @staticmethod
    def _today_key():
        return datetime.now().strftime("%Y-%m-%d")

    def _ensure_quota_row(self, site, date_key=None):
        dk = date_key or self._today_key()
        self.conn.execute(
            "INSERT OR IGNORE INTO site_quotas (site, date_key) VALUES (?, ?)",
            (site, dk),
        )
        return dk

    def try_consume_quota(self, site, daily_limit, count=1, date_key=None):
        dk = self._ensure_quota_row(site, date_key)
        self.conn.execute("BEGIN IMMEDIATE;")
        try:
            row = self.conn.execute(
                "SELECT used_count FROM site_quotas WHERE site=? AND date_key=?",
                (site, dk),
            ).fetchone()
            used = int(row["used_count"]) if row else 0
            if used + count > daily_limit:
                self.conn.execute("ROLLBACK;")
                return False
            self.conn.execute(
                "UPDATE site_quotas SET used_count = used_count + ? WHERE site=? AND date_key=?",
                (count, site, dk),
            )
            self.conn.execute("COMMIT;")
            return True
        except Exception:
            self.conn.execute("ROLLBACK;")
            raise

    def quota_remaining(self, site, daily_limit, date_key=None):
        dk = self._ensure_quota_row(site, date_key)
        row = self.conn.execute(
            "SELECT used_count FROM site_quotas WHERE site=? AND date_key=?",
            (site, dk),
        ).fetchone()
        used = int(row["used_count"]) if row else 0
        return max(0, daily_limit - used)

    def trip_circuit_breaker(self, site, reason, cooldown_seconds=3600, date_key=None):
        dk = self._ensure_quota_row(site, date_key)
        until = time.time() + cooldown_seconds
        self.conn.execute(
            "UPDATE site_quotas SET circuit_open_until=?, circuit_reason=? WHERE site=? AND date_key=?",
            (until, reason, site, dk),
        )

    def is_circuit_open(self, site, date_key=None):
        dk = self._ensure_quota_row(site, date_key)
        row = self.conn.execute(
            "SELECT circuit_open_until FROM site_quotas WHERE site=? AND date_key=?",
            (site, dk),
        ).fetchone()
        return bool(row and float(row["circuit_open_until"]) > time.time())

    def record_last_call(self, site, timestamp=None, date_key=None):
        dk = self._ensure_quota_row(site, date_key)
        ts = float(timestamp if timestamp is not None else time.time())
        self.conn.execute(
            "UPDATE site_quotas SET last_call_at=? WHERE site=? AND date_key=?",
            (ts, site, dk),
        )

    def get_last_call(self, site, date_key=None):
        dk = self._ensure_quota_row(site, date_key)
        row = self.conn.execute(
            "SELECT last_call_at FROM site_quotas WHERE site=? AND date_key=?",
            (site, dk),
        ).fetchone()
        return float(row["last_call_at"]) if row else 0.0

    def enqueue_gate(self, job_id, site, action, reason, target_ref="", source_url="", message=""):
        _assert_no_secret([job_id, site, action, reason, target_ref, source_url, message])
        cur = self.conn.execute(
            """
            INSERT INTO pending_gates (job_id, site, action, reason, target_ref, source_url, message, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)
            """,
            (job_id, site, action, reason, target_ref, source_url, message, _iso_now()),
        )
        return int(cur.lastrowid)

    def list_pending_gates(self, job_id=None):
        if job_id:
            rows = self.conn.execute(
                "SELECT * FROM pending_gates WHERE job_id=? AND status='pending' ORDER BY gate_id ASC",
                (job_id,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM pending_gates WHERE status='pending' ORDER BY gate_id ASC"
            ).fetchall()
        return [dict(row) for row in rows]

    def resolve_gate(self, gate_id):
        self.conn.execute(
            "UPDATE pending_gates SET status='resolved', resolved_at=? WHERE gate_id=?",
            (_iso_now(), int(gate_id)),
        )
