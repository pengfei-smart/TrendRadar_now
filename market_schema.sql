-- 本文件定义短线机会雷达独立SQLite数据库的完整表结构、索引、唯一约束及版本标记，便于后续证券主数据与行情接入。
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
INSERT INTO schema_meta(key, value) VALUES ('schema_version', '10')
ON CONFLICT(key) DO NOTHING;

CREATE TABLE IF NOT EXISTS data_sources (
    source_id TEXT PRIMARY KEY,
    source_name TEXT NOT NULL,
    source_type TEXT NOT NULL CHECK (source_type IN ('security_master','sector','quote','news','macro','mapping')),
    provider_url TEXT NOT NULL DEFAULT '',
    terms_url TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    priority INTEGER NOT NULL DEFAULT 100,
    last_success_at TEXT NOT NULL DEFAULT '',
    last_failure_at TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_data_sources_type_enabled
    ON data_sources(source_type, enabled, priority);

CREATE TABLE IF NOT EXISTS security_master (
    code TEXT PRIMARY KEY CHECK (length(code) = 6 AND code NOT GLOB '*[^0-9]*'),
    name TEXT NOT NULL,
    name_en TEXT NOT NULL DEFAULT '',
    exchange TEXT NOT NULL CHECK (exchange IN ('SH','SZ','BJ','')),
    board TEXT NOT NULL DEFAULT '',
    listing_status TEXT NOT NULL DEFAULT 'unknown'
        CHECK (listing_status IN ('active','suspended','delisted','pending','unknown')),
    risk_flag INTEGER NOT NULL DEFAULT 0 CHECK (risk_flag IN (0, 1)),
    listing_date TEXT NOT NULL DEFAULT '',
    delisting_date TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    source_updated_at TEXT NOT NULL DEFAULT '',
    listing_status_source TEXT NOT NULL DEFAULT '',
    listing_status_updated_at TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_security_status_risk
    ON security_master(listing_status, risk_flag, exchange);
CREATE INDEX IF NOT EXISTS idx_security_name ON security_master(name);
CREATE INDEX IF NOT EXISTS idx_security_board_status ON security_master(board, listing_status);

CREATE TABLE IF NOT EXISTS sector_master (
    sector_code TEXT PRIMARY KEY,
    sector_name TEXT NOT NULL,
    sector_type TEXT NOT NULL DEFAULT 'industry'
        CHECK (sector_type IN ('industry','concept','theme','index','supply_chain','other')),
    parent_sector_code TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    source_updated_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_sector_type_name ON sector_master(sector_type, sector_name);
CREATE INDEX IF NOT EXISTS idx_sector_parent ON sector_master(parent_sector_code);

CREATE TABLE IF NOT EXISTS sector_membership (
    membership_id INTEGER PRIMARY KEY AUTOINCREMENT,
    security_code TEXT NOT NULL,
    sector_code TEXT NOT NULL,
    valid_from TEXT NOT NULL DEFAULT '',
    valid_to TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL DEFAULT 1.0 CHECK (confidence >= 0 AND confidence <= 1),
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(security_code, sector_code, valid_from),
    FOREIGN KEY (security_code) REFERENCES security_master(code) ON UPDATE CASCADE,
    FOREIGN KEY (sector_code) REFERENCES sector_master(sector_code) ON UPDATE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_sector_membership_sector_period
    ON sector_membership(sector_code, valid_to, valid_from);
CREATE INDEX IF NOT EXISTS idx_sector_membership_security_period
    ON sector_membership(security_code, valid_to, valid_from);

CREATE TABLE IF NOT EXISTS cross_market_map (
    relation_id INTEGER PRIMARY KEY AUTOINCREMENT,
    us_entity TEXT NOT NULL,
    us_ticker TEXT NOT NULL DEFAULT '',
    cn_security_code TEXT NOT NULL,
    mapping_type TEXT NOT NULL
        CHECK (mapping_type IN ('direct_business','supply_chain','industry_sentiment','macro_transmission','competitor','customer_supplier','other')),
    direction TEXT NOT NULL DEFAULT 'neutral'
        CHECK (direction IN ('positive','negative','mixed','neutral','unknown')),
    confidence REAL NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
    evidence TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','verified','rejected','stale')),
    reviewer TEXT NOT NULL DEFAULT '',
    verified_at TEXT NOT NULL DEFAULT '',
    valid_from TEXT NOT NULL DEFAULT '',
    valid_to TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(us_entity, us_ticker, cn_security_code, mapping_type, source_url),
    FOREIGN KEY (cn_security_code) REFERENCES security_master(code) ON UPDATE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_cross_map_entity_status_confidence
    ON cross_market_map(us_entity, status, confidence DESC);
CREATE INDEX IF NOT EXISTS idx_cross_map_ticker_status
    ON cross_market_map(us_ticker, status, confidence DESC);
CREATE INDEX IF NOT EXISTS idx_cross_map_security_status
    ON cross_market_map(cn_security_code, status, mapping_type);

CREATE TABLE IF NOT EXISTS market_events (
    event_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    source_event_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    published_at TEXT NOT NULL,
    event_type TEXT NOT NULL DEFAULT 'unknown',
    direction TEXT NOT NULL DEFAULT 'neutral'
        CHECK (direction IN ('positive','negative','mixed','neutral','unknown')),
    region TEXT NOT NULL DEFAULT 'US',
    language TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    content_hash TEXT NOT NULL DEFAULT '',
    collected_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
-- Source IDs may be unavailable for RSS feeds; only non-empty source_event_id values are unique per source.
CREATE UNIQUE INDEX IF NOT EXISTS idx_market_events_source_external_id
    ON market_events(source, source_event_id) WHERE source_event_id <> '';
CREATE INDEX IF NOT EXISTS idx_market_events_published ON market_events(published_at DESC);
CREATE INDEX IF NOT EXISTS idx_market_events_source_published ON market_events(source, published_at DESC);
CREATE INDEX IF NOT EXISTS idx_market_events_type_published ON market_events(event_type, published_at DESC);
CREATE INDEX IF NOT EXISTS idx_market_events_hash ON market_events(content_hash);

CREATE TABLE IF NOT EXISTS event_candidates (
    candidate_id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL,
    target_code TEXT NOT NULL,
    mapping_type TEXT NOT NULL,
    confidence REAL NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
    evidence TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL DEFAULT 'neutral'
        CHECK (direction IN ('positive','negative','mixed','neutral','unknown')),
    verified INTEGER NOT NULL DEFAULT 0 CHECK (verified IN (0, 1)),
    evidence_hash TEXT NOT NULL DEFAULT '',
    evidence_type TEXT NOT NULL DEFAULT 'legacy_unknown'
        CHECK (evidence_type IN ('direct','official_name','upstream','downstream','legacy_unknown')),
    related_sector_code TEXT NOT NULL DEFAULT '',
    relation_evidence TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(event_id, target_code, mapping_type),
    FOREIGN KEY (event_id) REFERENCES market_events(event_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_event_candidate_target_confidence
    ON event_candidates(target_code, confidence DESC);
CREATE INDEX IF NOT EXISTS idx_event_candidate_event_verified
    ON event_candidates(event_id, verified, confidence DESC);
CREATE INDEX IF NOT EXISTS idx_event_candidate_source ON event_candidates(source, source_url);

CREATE TABLE IF NOT EXISTS market_snapshots (
    snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    trading_date TEXT NOT NULL DEFAULT '',
    price REAL CHECK (price IS NULL OR price >= 0),
    change_pct REAL,
    turnover REAL CHECK (turnover IS NULL OR turnover >= 0),
    volume_ratio REAL CHECK (volume_ratio IS NULL OR volume_ratio >= 0),
    source TEXT NOT NULL DEFAULT '',
    delayed INTEGER NOT NULL DEFAULT 1 CHECK (delayed IN (0, 1)),
    collected_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    source_timestamp TEXT NOT NULL DEFAULT '',
    timestamp_quality TEXT NOT NULL DEFAULT 'legacy_unknown'
        CHECK (timestamp_quality IN ('provider','missing','invalid','legacy_unknown')),
    UNIQUE(code, timestamp, source),
    FOREIGN KEY (code) REFERENCES security_master(code) ON UPDATE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_market_snapshot_time ON market_snapshots(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_market_snapshot_code_time ON market_snapshots(code, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_market_snapshot_trading_date ON market_snapshots(trading_date, code);

CREATE TABLE IF NOT EXISTS radar_runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_at TEXT NOT NULL,
    run_type TEXT NOT NULL DEFAULT 'snapshot'
        CHECK (run_type IN ('snapshot','intraday','backfill','manual','scheduled')),
    status TEXT NOT NULL DEFAULT 'started'
        CHECK (status IN ('started','success','partial','failed')),
    candidate_count INTEGER NOT NULL DEFAULT 0,
    pushed_count INTEGER NOT NULL DEFAULT 0,
    source_status TEXT NOT NULL DEFAULT '',
    quote_source TEXT NOT NULL DEFAULT '',
    quote_data_at TEXT NOT NULL DEFAULT '',
    duration_ms INTEGER NOT NULL DEFAULT 0 CHECK (duration_ms >= 0),
    notes TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_radar_runs_time_status ON radar_runs(run_at DESC, status);

CREATE TABLE IF NOT EXISTS radar_candidates (
    run_id INTEGER NOT NULL,
    code TEXT NOT NULL,
    tier TEXT NOT NULL CHECK (tier IN ('A','B','C')),
    score REAL NOT NULL DEFAULT 0,
    causal_status TEXT NOT NULL DEFAULT 'unverified'
        CHECK (causal_status IN ('verified','unverified','conflicting','unknown')),
    reasons TEXT NOT NULL DEFAULT '',
    evidence_json TEXT NOT NULL DEFAULT '[]',
    quote_timestamp TEXT NOT NULL DEFAULT '',
    pushed INTEGER NOT NULL DEFAULT 0 CHECK (pushed IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(run_id, code),
    FOREIGN KEY (run_id) REFERENCES radar_runs(run_id) ON DELETE CASCADE,
    FOREIGN KEY (code) REFERENCES security_master(code) ON UPDATE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_radar_candidates_code_time ON radar_candidates(code, run_id DESC);
CREATE INDEX IF NOT EXISTS idx_radar_candidates_run_score ON radar_candidates(run_id, score DESC);

CREATE TABLE IF NOT EXISTS ingestion_state (
    source_id TEXT NOT NULL,
    feed_key TEXT NOT NULL DEFAULT '',
    cursor_value TEXT NOT NULL DEFAULT '',
    last_success_at TEXT NOT NULL DEFAULT '',
    last_attempt_at TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(source_id, feed_key)
);
CREATE INDEX IF NOT EXISTS idx_ingestion_state_success ON ingestion_state(last_success_at DESC);

CREATE TABLE IF NOT EXISTS remote_sync_state (
    object_key TEXT PRIMARY KEY,
    remote_version TEXT NOT NULL DEFAULT '',
    remote_etag TEXT NOT NULL DEFAULT '',
    local_sha256 TEXT NOT NULL DEFAULT '',
    last_download_at TEXT NOT NULL DEFAULT '',
    last_upload_at TEXT NOT NULL DEFAULT '',
    last_success_at TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Each validated source snapshot is recorded independently; failed refreshes never replace it.
CREATE TABLE IF NOT EXISTS listing_status_snapshots (
    snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id TEXT NOT NULL,
    exchange TEXT NOT NULL CHECK (exchange IN ('SH','SZ')),
    board_scope TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    source_as_of TEXT NOT NULL DEFAULT '',
    record_count INTEGER NOT NULL CHECK (record_count > 0),
    content_sha256 TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(source_id, exchange, board_scope, fetched_at)
);
CREATE INDEX IF NOT EXISTS idx_listing_status_snapshot_latest
    ON listing_status_snapshots(source_id, exchange, board_scope, fetched_at DESC);
CREATE TABLE IF NOT EXISTS listing_status_evidence (
    evidence_id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_id INTEGER NOT NULL,
    code TEXT NOT NULL,
    listing_status TEXT NOT NULL CHECK (listing_status IN ('active','suspended','delisted','pending','unknown')),
    source_url TEXT NOT NULL DEFAULT '',
    source_as_of TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(snapshot_id, code),
    FOREIGN KEY (snapshot_id) REFERENCES listing_status_snapshots(snapshot_id) ON DELETE CASCADE,
    FOREIGN KEY (code) REFERENCES security_master(code) ON UPDATE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_listing_status_evidence_code
    ON listing_status_evidence(code, created_at DESC);


-- v4 证券生命周期与公司行动模型
CREATE TABLE IF NOT EXISTS corporate_actions (
    corporate_action_id TEXT PRIMARY KEY,
    action_type TEXT NOT NULL CHECK (action_type IN (
        'share_swap_merger','cash_tender_offer','asset_restructuring',
        'delisted_then_relisted','code_change','spin_off','other')),
    action_name TEXT NOT NULL DEFAULT '',
    announced_date TEXT,
    effective_date TEXT,
    status TEXT NOT NULL DEFAULT 'unknown' CHECK (
        status IN ('announced','in_progress','completed','cancelled','unknown')),
    evidence_grade TEXT NOT NULL DEFAULT 'unknown' CHECK (
        evidence_grade IN ('official','reliable_secondary','unverified','unknown')),
    source_title TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS security_lifecycle_events (
    event_id TEXT PRIMARY KEY,
    security_code TEXT NOT NULL,
    exchange TEXT NOT NULL DEFAULT '',
    event_type TEXT NOT NULL CHECK (event_type IN (
        'listing','trading_suspension','trading_resumption','delisting_decision',
        'last_trading_day','delisting_effective','transfer_market_entry',
        'relisting','code_change','status_correction','other')),
    event_date TEXT,
    decision_issued_date TEXT,
    decision_received_date TEXT,
    last_trading_date TEXT,
    delisting_effective_date TEXT,
    transfer_market_code TEXT,
    transfer_market_start_date TEXT,
    date_status TEXT NOT NULL DEFAULT 'unknown' CHECK (
        date_status IN ('confirmed','approximate','pending','unknown')),
    evidence_grade TEXT NOT NULL DEFAULT 'unknown' CHECK (
        evidence_grade IN ('official','reliable_secondary','unverified','unknown')),
    source_title TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    corporate_action_id TEXT REFERENCES corporate_actions(corporate_action_id),
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- v9：正式生命周期事件与审核证据候选的可追溯关联。
CREATE TABLE IF NOT EXISTS security_lifecycle_event_evidence (
    event_id TEXT NOT NULL,
    candidate_id TEXT NOT NULL,
    relation_type TEXT NOT NULL DEFAULT 'supports_procedure'
        CHECK (relation_type IN ('supports_procedure')),
    linked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (event_id, candidate_id, relation_type),
    FOREIGN KEY (event_id) REFERENCES security_lifecycle_events(event_id) ON DELETE RESTRICT,
    FOREIGN KEY (candidate_id) REFERENCES lifecycle_evidence_candidates(candidate_id) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS idx_lifecycle_event_evidence_candidate
    ON security_lifecycle_event_evidence(candidate_id, event_id);

CREATE TABLE IF NOT EXISTS security_relationships (
    relationship_id TEXT PRIMARY KEY,
    corporate_action_id TEXT REFERENCES corporate_actions(corporate_action_id),
    from_security_code TEXT NOT NULL,
    to_security_code TEXT NOT NULL,
    relationship_type TEXT NOT NULL CHECK (relationship_type IN (
        'share_swap_merger','cash_tender_offer','same_entity_code_change',
        'delisted_transfer','delisted_then_relisted','spin_off',
        'merger_into','restructuring_successor','other')),
    effective_date TEXT,
    ratio_from REAL,
    ratio_to REAL,
    is_listed_successor INTEGER NOT NULL DEFAULT 0 CHECK (is_listed_successor IN (0,1)),
    evidence_grade TEXT NOT NULL DEFAULT 'unknown' CHECK (
        evidence_grade IN ('official','reliable_secondary','unverified','unknown')),
    source_title TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (from_security_code <> to_security_code),
    UNIQUE (corporate_action_id,from_security_code,to_security_code,relationship_type)
);
CREATE INDEX IF NOT EXISTS idx_lifecycle_events_security_date
    ON security_lifecycle_events(security_code,event_date);
CREATE INDEX IF NOT EXISTS idx_lifecycle_events_type_date
    ON security_lifecycle_events(event_type,event_date);
CREATE INDEX IF NOT EXISTS idx_lifecycle_events_action
    ON security_lifecycle_events(corporate_action_id);
CREATE INDEX IF NOT EXISTS idx_security_relationships_from
    ON security_relationships(from_security_code);
CREATE INDEX IF NOT EXISTS idx_security_relationships_to
    ON security_relationships(to_security_code);
CREATE INDEX IF NOT EXISTS idx_security_relationships_action
    ON security_relationships(corporate_action_id);


-- v5 生命周期证据候选池：仅保存采集线索和审核状态，不自动写入正式生命周期表。
CREATE TABLE IF NOT EXISTS lifecycle_evidence_candidates (
    candidate_id TEXT PRIMARY KEY,
    candidate_kind TEXT NOT NULL CHECK (candidate_kind IN ('event','corporate_action','relationship')),
    security_code TEXT NOT NULL DEFAULT '',
    related_security_code TEXT NOT NULL DEFAULT '',
    exchange TEXT NOT NULL DEFAULT '',
    event_type TEXT NOT NULL DEFAULT '',
    action_type TEXT NOT NULL DEFAULT '',
    relationship_type TEXT NOT NULL DEFAULT '',
    event_date TEXT NOT NULL DEFAULT '',
    date_status TEXT NOT NULL DEFAULT 'unknown'
        CHECK (date_status IN ('confirmed','approximate','pending','unknown')),
    source_name TEXT NOT NULL,
    source_title TEXT NOT NULL,
    source_url TEXT NOT NULL,
    source_published_at TEXT NOT NULL DEFAULT '',
    retrieved_at TEXT NOT NULL,
    content_sha256 TEXT NOT NULL CHECK (length(content_sha256) = 64),
    evidence_excerpt TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    evidence_grade TEXT NOT NULL DEFAULT 'unknown'
        CHECK (evidence_grade IN ('official','reliable_secondary','unverified','unknown')),
    review_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (review_status IN ('pending','verified','rejected','needs_more_evidence')),
    reviewer TEXT NOT NULL DEFAULT '',
    reviewed_at TEXT NOT NULL DEFAULT '',
    review_notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_lifecycle_candidates_review
    ON lifecycle_evidence_candidates(review_status, candidate_kind, retrieved_at DESC);
CREATE INDEX IF NOT EXISTS idx_lifecycle_candidates_security
    ON lifecycle_evidence_candidates(security_code, event_date);
CREATE INDEX IF NOT EXISTS idx_lifecycle_candidates_hash
    ON lifecycle_evidence_candidates(content_sha256);
CREATE INDEX IF NOT EXISTS idx_lifecycle_candidates_source
    ON lifecycle_evidence_candidates(source_name, source_published_at DESC);


-- v15 正式证券关系证据关联：正式关系必须保留其审核证据来源。
CREATE TABLE IF NOT EXISTS security_relationship_evidence (
    relationship_id TEXT NOT NULL,
    candidate_id TEXT NOT NULL,
    relation_type TEXT NOT NULL DEFAULT 'supports_relationship'
        CHECK (relation_type IN ('supports_relationship')),
    linked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (relationship_id, candidate_id, relation_type),
    FOREIGN KEY (relationship_id)
        REFERENCES security_relationships(relationship_id) ON DELETE RESTRICT,
    FOREIGN KEY (candidate_id)
        REFERENCES lifecycle_evidence_candidates(candidate_id) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS idx_security_relationship_evidence_candidate
    ON security_relationship_evidence(candidate_id, relationship_id);


-- v6 NEEQ发行人身份档案：与A股security_master隔离；公告元数据先进入候选池，审核后才建立主档。
CREATE TABLE IF NOT EXISTS neeq_issuer_identity_candidates (
    identity_candidate_id TEXT PRIMARY KEY,
    company_code TEXT NOT NULL CHECK (length(company_code) = 6 AND company_code NOT GLOB '*[^0-9]*'),
    company_name TEXT NOT NULL DEFAULT '',
    disclosure_title TEXT NOT NULL DEFAULT '',
    publish_date TEXT NOT NULL DEFAULT '',
    attachment_url TEXT NOT NULL,
    metadata_source_url TEXT NOT NULL,
    metadata_response_sha256 TEXT NOT NULL CHECK (length(metadata_response_sha256) = 64),
    retrieved_at TEXT NOT NULL,
    raw_record_json TEXT NOT NULL DEFAULT '{}',
    review_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (review_status IN ('pending','verified','rejected','needs_more_evidence')),
    reviewer TEXT NOT NULL DEFAULT '',
    reviewed_at TEXT NOT NULL DEFAULT '',
    review_notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(company_code, attachment_url, metadata_response_sha256)
);
CREATE INDEX IF NOT EXISTS idx_neeq_identity_candidates_review
    ON neeq_issuer_identity_candidates(review_status, retrieved_at DESC);
CREATE INDEX IF NOT EXISTS idx_neeq_identity_candidates_company
    ON neeq_issuer_identity_candidates(company_code, publish_date DESC);

CREATE TABLE IF NOT EXISTS neeq_issuer_master (
    company_code TEXT PRIMARY KEY CHECK (length(company_code) = 6 AND company_code NOT GLOB '*[^0-9]*'),
    current_name TEXT NOT NULL,
    full_name TEXT NOT NULL DEFAULT '',
    market_layer TEXT NOT NULL DEFAULT 'unknown'
        CHECK (market_layer IN ('base','innovation','unknown')),
    issuer_status TEXT NOT NULL DEFAULT 'unknown'
        CHECK (issuer_status IN ('active','delisting_arrangement','terminated','unknown')),
    identity_status TEXT NOT NULL DEFAULT 'verified'
        CHECK (identity_status IN ('verified','needs_review')),
    source_name TEXT NOT NULL,
    source_url TEXT NOT NULL,
    source_sha256 TEXT NOT NULL CHECK (length(source_sha256) = 64),
    source_retrieved_at TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_neeq_issuer_name ON neeq_issuer_master(current_name);
CREATE INDEX IF NOT EXISTS idx_neeq_issuer_status ON neeq_issuer_master(issuer_status, market_layer);

CREATE TABLE IF NOT EXISTS neeq_issuer_aliases (
    alias_id TEXT PRIMARY KEY,
    company_code TEXT NOT NULL,
    alias_name TEXT NOT NULL,
    alias_type TEXT NOT NULL DEFAULT 'historical_name'
        CHECK (alias_type IN ('historical_name','short_name','full_name','other')),
    valid_from TEXT NOT NULL DEFAULT '',
    valid_to TEXT NOT NULL DEFAULT '',
    review_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (review_status IN ('pending','verified','rejected')),
    source_name TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    source_sha256 TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (company_code) REFERENCES neeq_issuer_master(company_code) ON UPDATE CASCADE,
    UNIQUE(company_code, alias_name, valid_from)
);
CREATE INDEX IF NOT EXISTS idx_neeq_issuer_alias_name
    ON neeq_issuer_aliases(alias_name, review_status);
CREATE INDEX IF NOT EXISTS idx_neeq_issuer_alias_company_period
    ON neeq_issuer_aliases(company_code, valid_from, valid_to);


-- v7 NEEQ历史终止挂牌证据台账。与A股security_master及正式生命周期事实隔离。
CREATE TABLE IF NOT EXISTS neeq_termination_case (
    case_id TEXT PRIMARY KEY,
    company_code TEXT NOT NULL CHECK (length(company_code) = 6 AND company_code NOT GLOB '*[^0-9]*'),
    company_name_snapshot TEXT NOT NULL DEFAULT '',
    source_record_id TEXT NOT NULL DEFAULT '',
    source_api TEXT NOT NULL DEFAULT '',
    interface_result_date TEXT NOT NULL DEFAULT '',
    interface_create_at TEXT NOT NULL DEFAULT '',
    raw_record_json TEXT NOT NULL DEFAULT '{}',
    raw_record_sha256 TEXT NOT NULL CHECK (length(raw_record_sha256) = 64),
    case_status TEXT NOT NULL DEFAULT 'pending_review'
        CHECK (case_status IN ('pending_review','evidence_gathering','ready_for_review','reviewed','closed','invalid')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(company_code, source_api, source_record_id, raw_record_sha256)
);
CREATE INDEX IF NOT EXISTS idx_neeq_termination_case_company
    ON neeq_termination_case(company_code, interface_result_date);
CREATE INDEX IF NOT EXISTS idx_neeq_termination_case_status
    ON neeq_termination_case(case_status, updated_at DESC);

CREATE TABLE IF NOT EXISTS neeq_termination_evidence (
    evidence_id TEXT PRIMARY KEY,
    evidence_kind TEXT NOT NULL CHECK (evidence_kind IN (
        'batch_notice','formal_decision','review_application','review_decision',
        'supplementary_decision','final_termination_notice','transfer_exit_record',
        'issuer_notice','sponsor_notice','third_party_lead','other')),
    source_authority TEXT NOT NULL DEFAULT 'unknown'
        CHECK (source_authority IN ('neeq_official','issuer_official','sponsor_official',
        'government_or_registry','reliable_secondary','third_party','unknown')),
    notice_number TEXT NOT NULL DEFAULT '',
    document_title TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL,
    published_date TEXT NOT NULL DEFAULT '',
    retrieved_at TEXT NOT NULL,
    content_sha256 TEXT NOT NULL DEFAULT ''
        CHECK (content_sha256 = '' OR length(content_sha256) = 64),
    evidence_status TEXT NOT NULL DEFAULT 'located'
        CHECK (evidence_status IN ('located','downloaded','extracted','crosschecked','unverified','rejected')),
    content_excerpt TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_neeq_termination_evidence_notice
    ON neeq_termination_evidence(notice_number, published_date);
CREATE INDEX IF NOT EXISTS idx_neeq_termination_evidence_kind_status
    ON neeq_termination_evidence(evidence_kind, evidence_status);
CREATE INDEX IF NOT EXISTS idx_neeq_termination_evidence_hash
    ON neeq_termination_evidence(content_sha256);

CREATE TABLE IF NOT EXISTS neeq_termination_procedure (
    procedure_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    procedure_type TEXT NOT NULL CHECK (procedure_type IN (
        'decision_issued','decision_received','review_filed','review_accepted',
        'review_rejected','supplementary_decision','conditional_termination',
        'final_termination','transfer_market_entry','transfer_exit','other')),
    event_date TEXT NOT NULL DEFAULT '',
    date_semantics TEXT NOT NULL DEFAULT 'unknown'
        CHECK (date_semantics IN ('decision_issued','decision_received','announcement',
        'conditional_termination','last_trading_day','actual_termination','transfer_start',
        'transfer_exit','unknown')),
    date_status TEXT NOT NULL DEFAULT 'unknown'
        CHECK (date_status IN ('confirmed','approximate','pending','unknown')),
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (case_id) REFERENCES neeq_termination_case(case_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_neeq_termination_procedure_case_date
    ON neeq_termination_procedure(case_id, event_date, procedure_type);

CREATE TABLE IF NOT EXISTS neeq_termination_evidence_link (
    link_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    evidence_id TEXT NOT NULL,
    procedure_id TEXT,
    relation_type TEXT NOT NULL DEFAULT 'supports_case'
        CHECK (relation_type IN ('supports_case','supports_procedure','contradicts','context_only')),
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (case_id) REFERENCES neeq_termination_case(case_id) ON DELETE CASCADE,
    FOREIGN KEY (evidence_id) REFERENCES neeq_termination_evidence(evidence_id) ON DELETE RESTRICT,
    FOREIGN KEY (procedure_id) REFERENCES neeq_termination_procedure(procedure_id) ON DELETE CASCADE,
    CHECK ((relation_type = 'supports_procedure' AND procedure_id IS NOT NULL)
        OR (relation_type <> 'supports_procedure'))
);
CREATE INDEX IF NOT EXISTS idx_neeq_termination_evidence_link_case
    ON neeq_termination_evidence_link(case_id, relation_type);
CREATE INDEX IF NOT EXISTS idx_neeq_termination_evidence_link_evidence
    ON neeq_termination_evidence_link(evidence_id);

CREATE TABLE IF NOT EXISTS neeq_termination_review (
    review_id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL,
    evidence_id TEXT,
    procedure_id TEXT,
    review_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (review_status IN ('pending','verified','rejected','needs_more_evidence')),
    conclusion_code TEXT NOT NULL DEFAULT '',
    reviewer TEXT NOT NULL DEFAULT '',
    reviewed_at TEXT NOT NULL DEFAULT '',
    review_notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (case_id) REFERENCES neeq_termination_case(case_id) ON DELETE CASCADE,
    FOREIGN KEY (evidence_id) REFERENCES neeq_termination_evidence(evidence_id) ON DELETE RESTRICT,
    FOREIGN KEY (procedure_id) REFERENCES neeq_termination_procedure(procedure_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_neeq_termination_review_case_time
    ON neeq_termination_review(case_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_neeq_termination_review_status
    ON neeq_termination_review(review_status, reviewed_at);

-- v8 NEEQ证据调查状态历史。无记录代表not_searched；每次检索追加一条，不覆盖旧调查。
CREATE TABLE IF NOT EXISTS neeq_termination_evidence_search (
    search_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    evidence_kind TEXT NOT NULL CHECK (evidence_kind IN (
        'batch_notice','formal_decision','review_application','review_decision',
        'supplementary_decision','final_termination_notice','transfer_exit_record',
        'issuer_notice','sponsor_notice','third_party_lead','other')),
    search_status TEXT NOT NULL CHECK (search_status IN (
        'not_searched','searched_not_found','found_not_registered','registered','manually_verified')),
    searched_at TEXT NOT NULL,
    search_scope TEXT NOT NULL DEFAULT '',
    search_notes TEXT NOT NULL DEFAULT '',
    source_urls_json TEXT NOT NULL DEFAULT '[]',
    reviewer TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (case_id) REFERENCES neeq_termination_case(case_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_neeq_termination_evidence_search_case_kind
    ON neeq_termination_evidence_search(case_id,evidence_kind,searched_at DESC,search_id);


-- v12：AI事件审查委员会的追加式审核运行记录与证据/裁决/质量门禁快照。
-- 一次审核运行拥有独立review_run_id；重复审核不会覆盖历史运行。
CREATE TABLE IF NOT EXISTS event_review_runs (
    review_run_id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL,
    run_status TEXT NOT NULL CHECK (
        run_status IN ('running','incomplete','chief_error','adjudicated','failed')),
    board_status TEXT NOT NULL CHECK (
        board_status IN ('incomplete','ready_for_adjudication','adjudicated')),
    rubric_version TEXT NOT NULL DEFAULT '',
    reviewer_prompt_version TEXT NOT NULL DEFAULT '',
    chief_prompt_version TEXT NOT NULL DEFAULT '',
    reviewer_model TEXT NOT NULL DEFAULT '',
    chief_model TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    completed_at TEXT NOT NULL DEFAULT '',
    error_code TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (event_id) REFERENCES market_events(event_id) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS idx_event_review_runs_event_time
    ON event_review_runs(event_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_event_review_runs_status_time
    ON event_review_runs(run_status, started_at DESC);

CREATE TABLE IF NOT EXISTS event_review_evidence (
    review_run_id TEXT NOT NULL,
    evidence_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    source TEXT NOT NULL,
    source_url TEXT NOT NULL DEFAULT '',
    excerpt TEXT NOT NULL,
    evidence_kind TEXT NOT NULL CHECK (
        evidence_kind IN ('primary','secondary','contradictory','context')),
    published_at TEXT NOT NULL DEFAULT '',
    captured_at TEXT NOT NULL DEFAULT '',
    supports_dimensions_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (review_run_id, evidence_id),
    FOREIGN KEY (review_run_id) REFERENCES event_review_runs(review_run_id) ON DELETE RESTRICT,
    FOREIGN KEY (event_id) REFERENCES market_events(event_id) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS idx_event_review_evidence_event
    ON event_review_evidence(event_id, published_at);

CREATE TABLE IF NOT EXISTS event_reviewer_assessments (
    review_run_id TEXT NOT NULL,
    reviewer_role TEXT NOT NULL CHECK (reviewer_role IN (
        'fact_checker','macro_policy_analyst',
        'industry_chain_analyst','market_expectations_analyst')),
    event_id TEXT NOT NULL,
    recommendation TEXT NOT NULL CHECK (
        recommendation IN ('support','concern','abstain')),
    completion_status TEXT NOT NULL CHECK (
        completion_status IN ('complete','insufficient_evidence','error')),
    dimension_scores_json TEXT NOT NULL,
    dimension_rationales_json TEXT NOT NULL,
    evidence_ids_json TEXT NOT NULL,
    confidence REAL NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
    summary TEXT NOT NULL,
    concerns_json TEXT NOT NULL DEFAULT '[]',
    model_provider TEXT NOT NULL DEFAULT '',
    model_name TEXT NOT NULL DEFAULT '',
    model_version TEXT NOT NULL DEFAULT '',
    prompt_version TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (review_run_id, reviewer_role),
    FOREIGN KEY (review_run_id) REFERENCES event_review_runs(review_run_id) ON DELETE RESTRICT,
    FOREIGN KEY (event_id) REFERENCES market_events(event_id) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS idx_event_reviewer_assessments_event
    ON event_reviewer_assessments(event_id, reviewer_role);

CREATE TABLE IF NOT EXISTS event_review_adjudications (
    review_run_id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('accepted','conditional','needs_evidence','rejected')),
    final_dimension_scores_json TEXT NOT NULL,
    rationale TEXT NOT NULL,
    reviewer_roles_considered_json TEXT NOT NULL,
    dissenting_views_json TEXT NOT NULL DEFAULT '[]',
    unresolved_issues_json TEXT NOT NULL DEFAULT '[]',
    required_followups_json TEXT NOT NULL DEFAULT '[]',
    chair_model_provider TEXT NOT NULL DEFAULT '',
    chair_model_name TEXT NOT NULL DEFAULT '',
    chair_model_version TEXT NOT NULL DEFAULT '',
    prompt_version TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (review_run_id) REFERENCES event_review_runs(review_run_id) ON DELETE RESTRICT,
    FOREIGN KEY (event_id) REFERENCES market_events(event_id) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS idx_event_review_adjudications_event
    ON event_review_adjudications(event_id, created_at DESC);

CREATE TABLE IF NOT EXISTS event_review_quality_results (
    review_run_id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('passed','blocked')),
    eligible_for_scoring INTEGER NOT NULL CHECK (eligible_for_scoring IN (0,1)),
    reasons_json TEXT NOT NULL DEFAULT '[]',
    evaluated_at TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (
        (status='passed' AND eligible_for_scoring=1 AND reasons_json='[]')
        OR (status='blocked' AND eligible_for_scoring=0)
    ),
    FOREIGN KEY (review_run_id) REFERENCES event_review_runs(review_run_id) ON DELETE RESTRICT,
    FOREIGN KEY (event_id) REFERENCES market_events(event_id) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS idx_event_review_quality_event
    ON event_review_quality_results(event_id, evaluated_at DESC);

-- 审核历史为追加式数据：阻止常规UPDATE/DELETE意外改写历史结论。
CREATE TRIGGER IF NOT EXISTS trg_event_review_runs_no_update
BEFORE UPDATE ON event_review_runs BEGIN
    SELECT RAISE(ABORT, 'event review runs are append-only');
END;
CREATE TRIGGER IF NOT EXISTS trg_event_review_runs_no_delete
BEFORE DELETE ON event_review_runs BEGIN
    SELECT RAISE(ABORT, 'event review runs are append-only');
END;
CREATE TRIGGER IF NOT EXISTS trg_event_review_evidence_no_update
BEFORE UPDATE ON event_review_evidence BEGIN
    SELECT RAISE(ABORT, 'event review evidence is append-only');
END;
CREATE TRIGGER IF NOT EXISTS trg_event_review_evidence_no_delete
BEFORE DELETE ON event_review_evidence BEGIN
    SELECT RAISE(ABORT, 'event review evidence is append-only');
END;
CREATE TRIGGER IF NOT EXISTS trg_event_reviewer_assessments_no_update
BEFORE UPDATE ON event_reviewer_assessments BEGIN
    SELECT RAISE(ABORT, 'reviewer assessments are append-only');
END;
CREATE TRIGGER IF NOT EXISTS trg_event_reviewer_assessments_no_delete
BEFORE DELETE ON event_reviewer_assessments BEGIN
    SELECT RAISE(ABORT, 'reviewer assessments are append-only');
END;
CREATE TRIGGER IF NOT EXISTS trg_event_review_adjudications_no_update
BEFORE UPDATE ON event_review_adjudications BEGIN
    SELECT RAISE(ABORT, 'review adjudications are append-only');
END;
CREATE TRIGGER IF NOT EXISTS trg_event_review_adjudications_no_delete
BEFORE DELETE ON event_review_adjudications BEGIN
    SELECT RAISE(ABORT, 'review adjudications are append-only');
END;
CREATE TRIGGER IF NOT EXISTS trg_event_review_quality_no_update
BEFORE UPDATE ON event_review_quality_results BEGIN
    SELECT RAISE(ABORT, 'review quality results are append-only');
END;
CREATE TRIGGER IF NOT EXISTS trg_event_review_quality_no_delete
BEFORE DELETE ON event_review_quality_results BEGIN
    SELECT RAISE(ABORT, 'review quality results are append-only');
END;

-- v13：逐次模型调用的Token用量与请求状态审计；缺失用量保持NULL，不做估算。
CREATE TABLE IF NOT EXISTS event_review_model_usage (
    usage_id INTEGER PRIMARY KEY AUTOINCREMENT,
    review_run_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    reviewer_role TEXT NOT NULL CHECK (reviewer_role IN (
        'fact_checker','macro_policy_analyst','industry_chain_analyst',
        'market_expectations_analyst','chief_reviewer')),
    request_status TEXT NOT NULL CHECK (request_status IN ('success','error')),
    provider TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    request_id TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    prompt_tokens INTEGER CHECK (prompt_tokens IS NULL OR prompt_tokens >= 0),
    completion_tokens INTEGER CHECK (completion_tokens IS NULL OR completion_tokens >= 0),
    total_tokens INTEGER CHECK (total_tokens IS NULL OR total_tokens >= 0),
    usage_complete INTEGER NOT NULL CHECK (usage_complete IN (0,1)),
    call_started_at TEXT NOT NULL,
    call_completed_at TEXT NOT NULL,
    error_code TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (call_completed_at >= call_started_at),
    CHECK (
        (usage_complete=1 AND prompt_tokens IS NOT NULL
         AND completion_tokens IS NOT NULL AND total_tokens IS NOT NULL)
        OR usage_complete=0
    ),
    UNIQUE(review_run_id, reviewer_role),
    FOREIGN KEY (review_run_id) REFERENCES event_review_runs(review_run_id) ON DELETE RESTRICT,
    FOREIGN KEY (event_id) REFERENCES market_events(event_id) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS idx_event_review_model_usage_event_time
    ON event_review_model_usage(event_id, call_started_at DESC);
CREATE INDEX IF NOT EXISTS idx_event_review_model_usage_model_time
    ON event_review_model_usage(model, call_started_at DESC);

CREATE TRIGGER IF NOT EXISTS trg_event_review_model_usage_no_update
BEFORE UPDATE ON event_review_model_usage BEGIN
    SELECT RAISE(ABORT, 'event review model usage is append-only');
END;
CREATE TRIGGER IF NOT EXISTS trg_event_review_model_usage_no_delete
BEFORE DELETE ON event_review_model_usage BEGIN
    SELECT RAISE(ABORT, 'event review model usage is append-only');
END;



-- v14：模型供应商价格版本目录。价格记录只追加，不覆盖历史版本。
CREATE TABLE IF NOT EXISTS event_review_model_pricing (
    pricing_id TEXT PRIMARY KEY,
    provider TEXT NOT NULL CHECK (length(trim(provider)) > 0),
    model TEXT NOT NULL CHECK (length(trim(model)) > 0),
    currency TEXT NOT NULL CHECK (currency GLOB '[A-Z][A-Z][A-Z]'),
    input_price_per_million TEXT NOT NULL,
    output_price_per_million TEXT NOT NULL,
    valid_from TEXT NOT NULL,
    valid_until TEXT,
    source_url TEXT NOT NULL CHECK (length(trim(source_url)) > 0),
    source_checked_at TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (valid_until IS NULL OR julianday(valid_until) > julianday(valid_from))
);
CREATE INDEX IF NOT EXISTS idx_event_review_model_pricing_lookup
    ON event_review_model_pricing(provider, model, valid_from DESC);

CREATE TRIGGER IF NOT EXISTS trg_event_review_model_pricing_no_update
BEFORE UPDATE ON event_review_model_pricing BEGIN
    SELECT RAISE(ABORT, 'event review model pricing is append-only');
END;
CREATE TRIGGER IF NOT EXISTS trg_event_review_model_pricing_no_delete
BEFORE DELETE ON event_review_model_pricing BEGIN
    SELECT RAISE(ABORT, 'event review model pricing is append-only');
END;


-- v16：正式公司行为与审核证据候选关联。
-- 历史公司行为不自动补造证据关联。
CREATE TABLE IF NOT EXISTS corporate_action_evidence (
    corporate_action_id TEXT NOT NULL,
    candidate_id TEXT NOT NULL,
    relation_type TEXT NOT NULL DEFAULT 'supports_corporate_action'
        CHECK (relation_type IN ('supports_corporate_action')),
    linked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (corporate_action_id, candidate_id, relation_type),
    FOREIGN KEY (corporate_action_id)
        REFERENCES corporate_actions(corporate_action_id) ON DELETE RESTRICT,
    FOREIGN KEY (candidate_id)
        REFERENCES lifecycle_evidence_candidates(candidate_id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_corporate_action_evidence_candidate
    ON corporate_action_evidence(candidate_id);

CREATE TRIGGER IF NOT EXISTS trg_corporate_action_evidence_no_update
BEFORE UPDATE ON corporate_action_evidence BEGIN
    SELECT RAISE(ABORT, 'corporate action evidence is append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_corporate_action_evidence_no_delete
BEFORE DELETE ON corporate_action_evidence BEGIN
    SELECT RAISE(ABORT, 'corporate action evidence is append-only');
END;

-- 正式证据关联后，禁止修改公司行为的核心事实字段。
-- 正式证据关联后，候选证据事实字段在数据库层统一冻结。
-- 审核元数据（review_status、reviewer、reviewed_at、review_notes）
-- 与采集时间 retrieved_at 不属于证据事实冻结范围。
CREATE TRIGGER IF NOT EXISTS trg_linked_lifecycle_candidate_facts_immutable
BEFORE UPDATE OF
    candidate_kind, security_code, related_security_code, exchange,
    event_type, action_type, relationship_type, event_date, date_status,
    source_name, source_title, source_url, source_published_at,
    content_sha256, evidence_excerpt, payload_json, evidence_grade
ON lifecycle_evidence_candidates
WHEN (
    EXISTS (
        SELECT 1 FROM security_lifecycle_event_evidence
        WHERE candidate_id=OLD.candidate_id
    )
    OR EXISTS (
        SELECT 1 FROM security_relationship_evidence
        WHERE candidate_id=OLD.candidate_id
    )
    OR EXISTS (
        SELECT 1 FROM corporate_action_evidence
        WHERE candidate_id=OLD.candidate_id
    )
)
AND (
    OLD.candidate_kind IS NOT NEW.candidate_kind
    OR OLD.security_code IS NOT NEW.security_code
    OR OLD.related_security_code IS NOT NEW.related_security_code
    OR OLD.exchange IS NOT NEW.exchange
    OR OLD.event_type IS NOT NEW.event_type
    OR OLD.action_type IS NOT NEW.action_type
    OR OLD.relationship_type IS NOT NEW.relationship_type
    OR OLD.event_date IS NOT NEW.event_date
    OR OLD.date_status IS NOT NEW.date_status
    OR OLD.source_name IS NOT NEW.source_name
    OR OLD.source_title IS NOT NEW.source_title
    OR OLD.source_url IS NOT NEW.source_url
    OR OLD.source_published_at IS NOT NEW.source_published_at
    OR OLD.content_sha256 IS NOT NEW.content_sha256
    OR OLD.evidence_excerpt IS NOT NEW.evidence_excerpt
    OR OLD.payload_json IS NOT NEW.payload_json
    OR OLD.evidence_grade IS NOT NEW.evidence_grade
)
BEGIN
    SELECT RAISE(ABORT, 'linked lifecycle evidence candidate facts are immutable');
END;

-- 正式关联的候选必须保持 verified，数据库层禁止直接降级。
CREATE TRIGGER IF NOT EXISTS trg_linked_lifecycle_candidate_review_verified
BEFORE UPDATE OF review_status ON lifecycle_evidence_candidates
WHEN NEW.review_status <> 'verified'
AND (
    EXISTS (
        SELECT 1 FROM security_lifecycle_event_evidence
        WHERE candidate_id=OLD.candidate_id
    )
    OR EXISTS (
        SELECT 1 FROM security_relationship_evidence
        WHERE candidate_id=OLD.candidate_id
    )
    OR EXISTS (
        SELECT 1 FROM corporate_action_evidence
        WHERE candidate_id=OLD.candidate_id
    )
)
BEGIN
    SELECT RAISE(ABORT, 'linked lifecycle evidence candidate must remain verified');
END;

-- 正式证据关联后，禁止修改公司行为的核心事实字段。
CREATE TRIGGER IF NOT EXISTS trg_linked_corporate_action_facts_immutable
BEFORE UPDATE ON corporate_actions
WHEN EXISTS (
    SELECT 1 FROM corporate_action_evidence
    WHERE corporate_action_id=OLD.corporate_action_id
)
AND (
    OLD.action_type IS NOT NEW.action_type
    OR OLD.action_name IS NOT NEW.action_name
    OR OLD.announced_date IS NOT NEW.announced_date
    OR OLD.effective_date IS NOT NEW.effective_date
    OR OLD.source_title IS NOT NEW.source_title
    OR OLD.source_url IS NOT NEW.source_url
)
BEGIN
    SELECT RAISE(ABORT, 'linked corporate action facts are immutable');
END;

-- 公司行为一旦进入 completed，数据库层禁止直接降级。
CREATE TRIGGER IF NOT EXISTS trg_completed_corporate_action_status_immutable
BEFORE UPDATE OF status ON corporate_actions
WHEN OLD.status = 'completed'
AND NEW.status IS NOT 'completed'
BEGIN
    SELECT RAISE(ABORT, 'completed corporate action status cannot be downgraded');
END;

-- 官方证据等级一旦确立，数据库层禁止直接降级。
CREATE TRIGGER IF NOT EXISTS trg_official_corporate_action_grade_immutable
BEFORE UPDATE OF evidence_grade ON corporate_actions
WHEN OLD.evidence_grade = 'official'
AND NEW.evidence_grade IS NOT 'official'
BEGIN
    SELECT RAISE(ABORT, 'official corporate action evidence grade cannot be downgraded');
END;


-- v20: 交易所交易日历采集批次。
CREATE TABLE IF NOT EXISTS trading_calendar_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    exchange TEXT NOT NULL
        CHECK (exchange IN ('SSE', 'SZSE')),
    calendar_month TEXT NOT NULL,
    source_name TEXT NOT NULL,
    source_url TEXT NOT NULL,
    retrieved_at TEXT NOT NULL,
    source_nowdate TEXT,
    http_status INTEGER,
    record_count INTEGER NOT NULL DEFAULT 0
        CHECK (record_count >= 0),
    content_sha256 TEXT,
    validation_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (
            validation_status IN (
                'pending', 'valid', 'invalid',
                'unavailable', 'source_error'
            )
        ),
    mapping_rule_version TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_trading_calendar_snapshots_month
    ON trading_calendar_snapshots(
        exchange, calendar_month, retrieved_at
    );

-- v20: 交易日历逐日明细。原始标志必须保留；
-- 未知标志允许 is_trading_day 为空，禁止猜测。
CREATE TABLE IF NOT EXISTS trading_calendar_days (
    snapshot_id TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    raw_flag TEXT NOT NULL,
    is_trading_day INTEGER
        CHECK (is_trading_day IS NULL OR is_trading_day IN (0, 1)),
    mapping_rule_version TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (snapshot_id, trade_date),
    FOREIGN KEY (snapshot_id)
        REFERENCES trading_calendar_snapshots(snapshot_id)
        ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_trading_calendar_days_date
    ON trading_calendar_days(trade_date);

