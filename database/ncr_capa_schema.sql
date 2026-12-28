-- ============================================================================
-- NCR & CAPA Management System - MySQL schema v2
-- ----------------------------------------------------------------------------
-- Requires MySQL 8.0.16 or later (CHECK constraints are enforced from 8.0.16).
-- Companion document: "NCR & CAPA Database Schema Guide (MySQL, v2)".
--
-- Conventions
--   * All DATETIME(3) values are stored in UTC. Set time_zone = '+00:00' on
--     every connection.
--   * Every foreign key uses ON DELETE RESTRICT. Business records are never
--     deleted.
--   * Tables are created in dependency order, so the script runs top to bottom.
-- ============================================================================

CREATE DATABASE IF NOT EXISTS ncr_capa_db
  DEFAULT CHARACTER SET utf8mb4
  DEFAULT COLLATE utf8mb4_unicode_ci;

USE ncr_capa_db;

-- ============================================================================
-- 1. USER ACCESS & SUPPLIER ISOLATION
-- ============================================================================

CREATE TABLE suppliers (
    supplier_id           BIGINT AUTO_INCREMENT PRIMARY KEY,
    supplier_code         VARCHAR(50)  NOT NULL UNIQUE,
    supplier_name         VARCHAR(255) NOT NULL,
    portal_access_enabled BOOLEAN      NOT NULL DEFAULT TRUE,
    contact_number        VARCHAR(50)  NOT NULL,
    address_line          VARCHAR(200) NOT NULL,
    city                  VARCHAR(100) NOT NULL,
    state                 VARCHAR(100) NOT NULL,
    country               VARCHAR(100) NOT NULL,
    postal_code           VARCHAR(20)  NULL,
    created_at            DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    updated_at            DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3)
) ENGINE=InnoDB;

CREATE TABLE users (
    user_id        BIGINT AUTO_INCREMENT PRIMARY KEY,
    full_name      VARCHAR(150) NOT NULL,
    email          VARCHAR(255) NOT NULL UNIQUE,
    password_hash  VARCHAR(255) NOT NULL,
    pin_hash       VARCHAR(255) NULL COMMENT 'Optional PIN for 21 CFR Part 11 e-signature re-authentication (hash only)',
    role_enum      ENUM(
        'OPERATOR',
        'MRB_MEMBER',
        'QUALITY_ENGINEER',
        'ACTION_OWNER',
        'EXTERNAL_SUPPLIER',
        'QUALITY_MANAGER',
        'SYSTEM_AUTOMATION'
    ) NOT NULL,
    supplier_id    BIGINT NULL COMMENT 'Only for EXTERNAL_SUPPLIER: the key for supplier data isolation',
    is_mrb_chair   BOOLEAN NOT NULL DEFAULT FALSE COMMENT 'TRUE only for Quality Engineers allowed to finalize dispositions',
    manager_id     BIGINT NULL COMMENT 'Operations manager: target of Level 1 SLA escalation',
    shift          VARCHAR(30) NULL COMMENT 'Operators see records from their own shift only',
    is_active      BOOLEAN NOT NULL DEFAULT TRUE,
    created_at     DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),

    CONSTRAINT fk_users_supplier FOREIGN KEY (supplier_id) REFERENCES suppliers(supplier_id) ON DELETE RESTRICT,
    CONSTRAINT fk_users_manager  FOREIGN KEY (manager_id)  REFERENCES users(user_id)         ON DELETE RESTRICT,
    CONSTRAINT chk_users_supplier_role CHECK (
        (role_enum = 'EXTERNAL_SUPPLIER' AND supplier_id IS NOT NULL)
        OR (role_enum <> 'EXTERNAL_SUPPLIER' AND supplier_id IS NULL)
    ),
    CONSTRAINT chk_users_chair_role CHECK (is_mrb_chair = FALSE OR role_enum = 'QUALITY_ENGINEER')
) ENGINE=InnoDB;

-- ============================================================================
-- 2. MASTER DATA
-- ============================================================================

CREATE TABLE defect_categories (
    category_id   INT AUTO_INCREMENT PRIMARY KEY,
    category_name VARCHAR(100) NOT NULL UNIQUE,
    base_weight   TINYINT UNSIGNED NOT NULL COMMENT 'Points added to the Rules v1 severity score',
    is_active     BOOLEAN NOT NULL DEFAULT TRUE,
    CONSTRAINT chk_category_weight CHECK (base_weight <= 100)
) ENGINE=InnoDB;

CREATE TABLE parts (
    part_number         VARCHAR(100) PRIMARY KEY,
    part_description    VARCHAR(255) NOT NULL,
    criticality         ENUM('SAFETY_CRITICAL', 'IMPORTANT', 'STANDARD') NOT NULL DEFAULT 'STANDARD',
    unit_cost           DECIMAL(12,4) NOT NULL DEFAULT 0.0000,
    active_lot          VARCHAR(100) NULL,
    active_lot_quantity INT UNSIGNED NULL COMMENT 'Lot size: denominator for the affected-lot-proportion score',
    supplier_id         BIGINT NULL COMMENT 'Usual supplier of this part',
    is_active           BOOLEAN NOT NULL DEFAULT TRUE,
    created_at          DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    updated_at          DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),
    CONSTRAINT fk_parts_supplier FOREIGN KEY (supplier_id) REFERENCES suppliers(supplier_id) ON DELETE RESTRICT
) ENGINE=InnoDB;

CREATE TABLE ncr_number_sequences (
    seq_date   DATE PRIMARY KEY COMMENT 'UTC date',
    last_sequence_value INT UNSIGNED NOT NULL DEFAULT 0 COMMENT 'Last sequence number issued on that date'
) ENGINE=InnoDB;

-- ============================================================================
-- 3. NCR LIFECYCLE (THE DEFECT)
-- ============================================================================

CREATE TABLE ncrs (
    ncr_id            BIGINT AUTO_INCREMENT PRIMARY KEY,
    ncr_number        VARCHAR(50) NOT NULL UNIQUE COMMENT 'Format: NCR-YYYYMMDD-XXXX, from ncr_number_sequences',
    client_request_id CHAR(36) NULL UNIQUE COMMENT 'UUID created on the device; stops duplicates when an offline queue retries',

    -- Traceability (part data is copied so the NCR keeps what was true on the day)
    part_number       VARCHAR(100) NOT NULL,
    part_description  VARCHAR(255) NOT NULL,
    part_criticality  ENUM('SAFETY_CRITICAL', 'IMPORTANT', 'STANDARD') NOT NULL DEFAULT 'STANDARD',
    active_lot        VARCHAR(100) NOT NULL,
    lot_quantity      INT UNSIGNED NOT NULL,
    affected_quantity INT UNSIGNED NOT NULL,
    station_routing   VARCHAR(100) NOT NULL,
    shift             VARCHAR(30) NULL,
    supplier_id       BIGINT NULL,

    -- Defect details
    defect_category_id INT NOT NULL,
    description        TEXT NOT NULL COMMENT 'At least 10 characters',
    photos_json        JSON NULL COMMENT 'Array of up to 3 photo references (max 1600x1200 JPEG, under 280 kB each)',

    -- Workflow, severity, and decisions
    status ENUM(
        'PENDING_MRB',
        'REWORK_IN_PROGRESS',
        'SCAR_ISSUED',
        'PENDING_QM_APPROVAL',
        'CAPA_DECISION',
        'CAPA_IN_PROGRESS',
        'AWAITING_CLOSURE_APPROVAL',
        'CONTAINMENT_FAILED',
        'CLOSED'
    ) NOT NULL DEFAULT 'PENDING_MRB',
    severity                  ENUM('CRITICAL', 'MAJOR', 'MINOR') NOT NULL COMMENT 'Current severity (may be a QE override)',
    defect_score              TINYINT UNSIGNED NOT NULL COMMENT 'Rules v1 score 0 to 100. Never edited, even after an override',
    classification_overridden BOOLEAN NOT NULL DEFAULT FALSE,
    repeat_flag               BOOLEAN NOT NULL DEFAULT FALSE COMMENT 'Set when the repeat rule fires',
    mrb_round                 INT UNSIGNED NOT NULL DEFAULT 1 COMMENT 'Increases each time the NCR returns to the MRB',
    capa_decision             ENUM('PENDING', 'REQUIRED', 'NOT_REQUIRED') NOT NULL DEFAULT 'PENDING',
    capa_not_required_reason  TEXT NULL COMMENT 'Mandatory when capa_decision is NOT_REQUIRED',

    -- Containment and ERP
    red_tag_number  VARCHAR(50)  NULL,
    erp_hold_ref    VARCHAR(100) NULL,
    quarantine_bay  VARCHAR(50)  NULL,

    -- Concurrency and audit metadata
    created_by_id BIGINT NOT NULL,
    version       INT UNSIGNED NOT NULL DEFAULT 1 COMMENT 'Optimistic lock: WHERE version = ? and bump on every update (HTTP 409 guard)',
    revision      INT UNSIGNED NOT NULL DEFAULT 1 COMMENT 'Increases when the Quality Manager reopens the record',
    created_at    DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    updated_at    DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),
    closed_at     DATETIME(3) NULL,

    CONSTRAINT fk_ncrs_part     FOREIGN KEY (part_number)        REFERENCES parts(part_number)               ON DELETE RESTRICT,
    CONSTRAINT fk_ncrs_category FOREIGN KEY (defect_category_id) REFERENCES defect_categories(category_id)   ON DELETE RESTRICT,
    CONSTRAINT fk_ncrs_supplier FOREIGN KEY (supplier_id)        REFERENCES suppliers(supplier_id)           ON DELETE RESTRICT,
    CONSTRAINT fk_ncrs_creator  FOREIGN KEY (created_by_id)      REFERENCES users(user_id)                   ON DELETE RESTRICT,

    CONSTRAINT chk_ncr_desc_len   CHECK (CHAR_LENGTH(description) >= 10),
    CONSTRAINT chk_ncr_qty        CHECK (affected_quantity > 0 AND affected_quantity <= lot_quantity),
    CONSTRAINT chk_ncr_photos     CHECK (photos_json IS NULL OR JSON_LENGTH(photos_json) <= 3),
    CONSTRAINT chk_ncr_score      CHECK (defect_score <= 100),
    CONSTRAINT chk_ncr_capa_reason CHECK (capa_decision <> 'NOT_REQUIRED' OR capa_not_required_reason IS NOT NULL),

    INDEX idx_ncrs_status      (status),
    INDEX idx_ncrs_part_lot    (part_number, active_lot),
    INDEX idx_ncrs_part_date   (part_number, created_at),
    INDEX idx_ncrs_shift       (shift),
    INDEX idx_ncrs_creator     (created_by_id)
) ENGINE=InnoDB;

-- ============================================================================
-- 4. MRB TRIAGE, DISPOSITION, AND REWORK
-- ============================================================================

CREATE TABLE mrb_reviews (
    review_id               BIGINT AUTO_INCREMENT PRIMARY KEY,
    ncr_id                  BIGINT NOT NULL,
    mrb_round               INT UNSIGNED NOT NULL DEFAULT 1,
    reviewer_id             BIGINT NOT NULL,
    functional_role         ENUM('ENGINEERING', 'PRODUCTION', 'PROCUREMENT', 'QUALITY') NOT NULL,
    recommendation          ENUM('USE_AS_IS', 'REWORK', 'SCRAP', 'SUPPLIER_FAULT') NOT NULL,
    technical_justification TEXT NOT NULL,
    created_at              DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),

    CONSTRAINT fk_mrb_ncr      FOREIGN KEY (ncr_id)      REFERENCES ncrs(ncr_id)   ON DELETE RESTRICT,
    CONSTRAINT fk_mrb_reviewer FOREIGN KEY (reviewer_id) REFERENCES users(user_id) ON DELETE RESTRICT,
    CONSTRAINT uq_review_once UNIQUE (ncr_id, mrb_round, reviewer_id)
) ENGINE=InnoDB;

CREATE TABLE mrb_dispositions (
    disposition_id          BIGINT AUTO_INCREMENT PRIMARY KEY,
    ncr_id                  BIGINT NOT NULL,
    mrb_round               INT UNSIGNED NOT NULL DEFAULT 1,
    chair_id                BIGINT NOT NULL COMMENT 'Quality Engineer acting as MRB Chair',
    disposition_decision    ENUM('USE_AS_IS', 'REWORK', 'SCRAP', 'SUPPLIER_FAULT') NOT NULL,
    technical_instructions  TEXT NULL COMMENT 'Mandatory for Rework',
    rework_assignee_id      BIGINT NULL COMMENT 'Production user assigned to the rework',
    scrap_code              VARCHAR(50) NULL COMMENT 'Mandatory for Scrap',
    unit_cost               DECIMAL(12,4) NOT NULL DEFAULT 0.0000,
    affected_quantity_cache INT UNSIGNED NOT NULL,
    copq_amount             DECIMAL(14,2) GENERATED ALWAYS AS (
                                IF(disposition_decision = 'SCRAP', affected_quantity_cache * unit_cost, 0)
                            ) STORED COMMENT 'Calculated by MySQL. Never write to this column',
    traveler_ref            VARCHAR(100) NULL COMMENT 'Electronic traveler generated for Rework',
    erp_scrap_ref           VARCHAR(100) NULL,
    requires_qm_approval    BOOLEAN NOT NULL DEFAULT FALSE COMMENT 'TRUE for Critical Use As Is',
    qm_decision             ENUM('APPROVED', 'REJECTED') NULL,
    qm_decision_notes       TEXT NULL,
    qm_decided_by_id        BIGINT NULL,
    qm_decided_at           DATETIME(3) NULL,
    finalized_at            DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),

    CONSTRAINT fk_disp_ncr      FOREIGN KEY (ncr_id)             REFERENCES ncrs(ncr_id)   ON DELETE RESTRICT,
    CONSTRAINT fk_disp_chair    FOREIGN KEY (chair_id)           REFERENCES users(user_id) ON DELETE RESTRICT,
    CONSTRAINT fk_disp_assignee FOREIGN KEY (rework_assignee_id) REFERENCES users(user_id) ON DELETE RESTRICT,
    CONSTRAINT fk_disp_qm       FOREIGN KEY (qm_decided_by_id)   REFERENCES users(user_id) ON DELETE RESTRICT,
    CONSTRAINT uq_disp_round UNIQUE (ncr_id, mrb_round),
    CONSTRAINT chk_disp_rework CHECK (disposition_decision <> 'REWORK' OR technical_instructions IS NOT NULL),
    CONSTRAINT chk_disp_scrap  CHECK (disposition_decision <> 'SCRAP'  OR scrap_code IS NOT NULL),
    CONSTRAINT chk_disp_qm     CHECK (qm_decision IS NULL OR requires_qm_approval = TRUE)
) ENGINE=InnoDB;

CREATE TABLE rework_executions (
    rework_id           BIGINT AUTO_INCREMENT PRIMARY KEY,
    ncr_id              BIGINT NOT NULL,
    disposition_id      BIGINT NOT NULL COMMENT 'The disposition that ordered this rework',
    operator_id         BIGINT NOT NULL,
    labor_hours         DECIMAL(6,2) NOT NULL,
    reinspection_result ENUM('PASS', 'FAIL') NOT NULL,
    rework_loop_count   INT UNSIGNED NOT NULL DEFAULT 1 COMMENT '1 for the first attempt, 2 for the second, ...',
    execution_notes     TEXT NULL,
    executed_at         DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),

    CONSTRAINT fk_rework_ncr  FOREIGN KEY (ncr_id)          REFERENCES ncrs(ncr_id)                      ON DELETE RESTRICT,
    CONSTRAINT fk_rework_disp FOREIGN KEY (disposition_id)  REFERENCES mrb_dispositions(disposition_id)  ON DELETE RESTRICT,
    CONSTRAINT fk_rework_op   FOREIGN KEY (operator_id)     REFERENCES users(user_id)                    ON DELETE RESTRICT,
    CONSTRAINT uq_rework_loop UNIQUE (ncr_id, rework_loop_count),
    CONSTRAINT chk_rework_hours CHECK (labor_hours >= 0)
) ENGINE=InnoDB;

-- ============================================================================
-- 5. SCAR & SUPPLIER 8D PORTAL
-- Supplier isolation: every supplier query must filter on scars.supplier_id using the
-- id from the login token, and select only safe columns (no costs, no MRB data, no
-- internal photos). This schema defines no views.
-- ============================================================================

CREATE TABLE scars (
    scar_id                     BIGINT AUTO_INCREMENT PRIMARY KEY,
    ncr_id                      BIGINT NOT NULL UNIQUE,
    supplier_id                 BIGINT NOT NULL COMMENT 'Isolation key: supplier queries filter on this',
    status                      ENUM('ISSUED', 'ACKNOWLEDGED', 'EIGHT_D_SUBMITTED', 'REJECTED', 'ACCEPTED') NOT NULL DEFAULT 'ISSUED',
    scar_round                  INT UNSIGNED NOT NULL DEFAULT 1 COMMENT 'Increases on each QE rejection of the 8D',
    approved_photos_json        JSON NULL COMMENT 'Photos the QE approved for the supplier to see',
    containment_timer_start     DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    containment_acknowledged_at DATETIME(3) NULL,
    target_containment_hours    INT UNSIGNED NOT NULL DEFAULT 24,
    version                     INT UNSIGNED NOT NULL DEFAULT 1,
    created_at                  DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    updated_at                  DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),
    accepted_at                 DATETIME(3) NULL,

    CONSTRAINT fk_scar_ncr      FOREIGN KEY (ncr_id)      REFERENCES ncrs(ncr_id)           ON DELETE RESTRICT,
    CONSTRAINT fk_scar_supplier FOREIGN KEY (supplier_id) REFERENCES suppliers(supplier_id) ON DELETE RESTRICT,
    INDEX idx_scars_supplier (supplier_id, status)
) ENGINE=InnoDB;

CREATE TABLE scar_8d_reports (
    report_8d_id         BIGINT AUTO_INCREMENT PRIMARY KEY,
    scar_id              BIGINT NOT NULL,
    scar_round_number    INT UNSIGNED NOT NULL,
    d1_team              TEXT NULL,
    d2_problem_5w2h      TEXT NULL,
    d3_containment       TEXT NULL,
    d4_root_cause        TEXT NULL,
    d5_corrective_action TEXT NULL,
    d6_validation_cpk    DECIMAL(5,2) NULL COMMENT 'Process capability. BRD target: Cpk 1.67 or higher',
    d7_prevention_pfmea  TEXT NULL,
    d8_closure_signoff   VARCHAR(255) NULL,
    attached_files_json  JSON NULL,
    audit_status         ENUM('DRAFT', 'PENDING_AUDIT', 'ACCEPTED', 'REJECTED') NOT NULL DEFAULT 'DRAFT',
    rejection_notes      TEXT NULL,
    submitted_by_id      BIGINT NULL,
    submitted_at         DATETIME(3) NULL,
    audited_by_id        BIGINT NULL,
    audited_at           DATETIME(3) NULL,
    created_at           DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    updated_at           DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),

    CONSTRAINT fk_8d_scar      FOREIGN KEY (scar_id)         REFERENCES scars(scar_id) ON DELETE RESTRICT,
    CONSTRAINT fk_8d_submitter FOREIGN KEY (submitted_by_id) REFERENCES users(user_id) ON DELETE RESTRICT,
    CONSTRAINT fk_8d_auditor   FOREIGN KEY (audited_by_id)   REFERENCES users(user_id) ON DELETE RESTRICT,
    CONSTRAINT uq_8d_round UNIQUE (scar_id, scar_round_number),
    -- A draft may be incomplete. Anything else must have all eight disciplines.
    CONSTRAINT chk_8d_complete CHECK (
        audit_status = 'DRAFT' OR (
            d1_team IS NOT NULL AND d2_problem_5w2h IS NOT NULL AND d3_containment IS NOT NULL
            AND d4_root_cause IS NOT NULL AND d5_corrective_action IS NOT NULL
            AND d6_validation_cpk IS NOT NULL AND d7_prevention_pfmea IS NOT NULL
            AND d8_closure_signoff IS NOT NULL AND submitted_at IS NOT NULL
        )
    )
) ENGINE=InnoDB;

-- ============================================================================
-- 6. CAPA & ROOT CAUSE ANALYSIS WORKSPACE
-- ============================================================================

CREATE TABLE capas (
    capa_id                  BIGINT AUTO_INCREMENT PRIMARY KEY,
    ncr_id                   BIGINT NOT NULL UNIQUE,
    lead_qe_id               BIGINT NOT NULL,
    status                   ENUM('RCA', 'AWAITING_EFFECTIVENESS', 'EFFECTIVENESS_REVIEW', 'PENDING_CLOSURE', 'CLOSED') NOT NULL DEFAULT 'RCA',
    observation_window_days  SMALLINT UNSIGNED NULL COMMENT '30, 60, or 90',
    effectiveness_start_date DATE NULL,
    effectiveness_due_date   DATE NULL,
    effectiveness_result     ENUM('EFFECTIVE', 'INEFFECTIVE') NULL,
    effectiveness_notes      TEXT NULL,
    cycle_counter            INT UNSIGNED NOT NULL DEFAULT 1 COMMENT 'Increases if ineffective or reopened',
    preventive_waiver_reason TEXT NULL COMMENT 'Engineering waiver when no preventive action is planned',
    version                  INT UNSIGNED NOT NULL DEFAULT 1,
    created_at               DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    updated_at               DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),
    closed_at                DATETIME(3) NULL,

    CONSTRAINT fk_capa_ncr FOREIGN KEY (ncr_id)     REFERENCES ncrs(ncr_id)   ON DELETE RESTRICT,
    CONSTRAINT fk_capa_qe  FOREIGN KEY (lead_qe_id) REFERENCES users(user_id) ON DELETE RESTRICT,
    CONSTRAINT chk_capa_window CHECK (observation_window_days IS NULL OR observation_window_days IN (30, 60, 90)),
    INDEX idx_capas_status (status)
) ENGINE=InnoDB;

CREATE TABLE root_cause_analyses (
    rca_id          BIGINT AUTO_INCREMENT PRIMARY KEY,
    capa_id         BIGINT NOT NULL,
    cycle_number    INT UNSIGNED NOT NULL DEFAULT 1 COMMENT 'Matches capas.cycle_counter',
    author_id       BIGINT NOT NULL COMMENT 'The closure signer may never be this person',
    five_why_json   JSON NULL COMMENT 'Ordered why-levels. At least 3 levels are needed (checked in the app)',
    ishikawa_json   JSON NULL COMMENT 'Keys: Man, Machine, Method, Material, Measurement, Environment',
    supplier_d4_ref BIGINT NULL COMMENT 'Imported supplier 8D root cause',
    created_at      DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    updated_at      DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),

    CONSTRAINT fk_rca_capa   FOREIGN KEY (capa_id)         REFERENCES capas(capa_id)                  ON DELETE RESTRICT,
    CONSTRAINT fk_rca_author FOREIGN KEY (author_id)       REFERENCES users(user_id)                  ON DELETE RESTRICT,
    CONSTRAINT fk_rca_d4     FOREIGN KEY (supplier_d4_ref) REFERENCES scar_8d_reports(report_8d_id)   ON DELETE RESTRICT,
    CONSTRAINT uq_rca_cycle UNIQUE (capa_id, cycle_number)
) ENGINE=InnoDB;

CREATE TABLE remediation_actions (
    action_id           BIGINT AUTO_INCREMENT PRIMARY KEY,
    capa_id             BIGINT NOT NULL,
    cycle_number        INT UNSIGNED NOT NULL DEFAULT 1 COMMENT 'CAPA cycle this action belongs to',
    action_type         ENUM('CORRECTIVE', 'PREVENTIVE') NOT NULL,
    owner_id            BIGINT NOT NULL,
    description         TEXT NOT NULL,
    due_date            DATETIME(3) NOT NULL,
    status              ENUM('PENDING', 'IN_PROGRESS', 'DONE') NOT NULL DEFAULT 'PENDING',
    evidence_files_json JSON NULL COMMENT 'Uploaded proof files and photos',
    execution_notes     TEXT NULL,
    completed_at        DATETIME(3) NULL,
    version             INT UNSIGNED NOT NULL DEFAULT 1,
    created_at          DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    updated_at          DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),

    CONSTRAINT fk_actions_capa  FOREIGN KEY (capa_id)  REFERENCES capas(capa_id)  ON DELETE RESTRICT,
    CONSTRAINT fk_actions_owner FOREIGN KEY (owner_id) REFERENCES users(user_id)  ON DELETE RESTRICT,
    -- An action can be DONE only with at least one evidence file and a completion time.
    CONSTRAINT chk_action_done_evidence CHECK (
        status <> 'DONE' OR (
            evidence_files_json IS NOT NULL AND JSON_LENGTH(evidence_files_json) >= 1 AND completed_at IS NOT NULL
        )
    ),
    INDEX idx_actions_capa_cycle (capa_id, cycle_number),
    INDEX idx_actions_owner (owner_id, status)
) ENGINE=InnoDB;

-- ============================================================================
-- 7. 21 CFR PART 11 E-SIGNATURES & APPEND-ONLY AUDIT TRAIL
-- ============================================================================

CREATE TABLE electronic_signatures (
    signature_id        BIGINT AUTO_INCREMENT PRIMARY KEY,
    record_type         ENUM('NCR', 'CAPA', 'CRITICAL_USE_AS_IS') NOT NULL,
    record_id           BIGINT NOT NULL COMMENT 'ncr_id, capa_id, or disposition_id (matching record_type)',
    signer_id           BIGINT NOT NULL,
    signer_name         VARCHAR(150) NOT NULL,
    signing_meaning     ENUM('Approved & Closed', 'Critical Use As Is Approved', 'Record Reopened') NOT NULL,
    justification       TEXT NULL COMMENT 'Mandatory when the meaning is Record Reopened',
    canonical_json_hash CHAR(64) NOT NULL COMMENT 'SHA-256 of the canonical snapshot. The server recomputes and compares it',
    password_verified   BOOLEAN NOT NULL COMMENT 'Must be TRUE. A failed verification never creates a row',
    signed_at           DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),

    CONSTRAINT fk_esign_signer FOREIGN KEY (signer_id) REFERENCES users(user_id) ON DELETE RESTRICT,
    CONSTRAINT chk_sig_verified CHECK (password_verified = TRUE),
    CONSTRAINT chk_sig_reopen   CHECK (signing_meaning <> 'Record Reopened' OR justification IS NOT NULL),
    INDEX idx_esign_record (record_type, record_id)
) ENGINE=InnoDB;

CREATE TABLE audit_logs (
    audit_id        BIGINT AUTO_INCREMENT PRIMARY KEY,
    record_type     ENUM('NCR', 'CAPA', 'SCAR', 'ACTION', 'DISPOSITION', 'MRB_REVIEW', 'SIGNATURE') NOT NULL,
    record_id       BIGINT NOT NULL,
    action_type     VARCHAR(100) NOT NULL COMMENT 'e.g. CREATED, CLASSIFICATION_OVERRIDDEN, ERP_HOLD_PLACED, SIGNED, RECORD_REOPENED_BY_QM',
    performed_by_id BIGINT NOT NULL,
    old_state_json  JSON NULL,
    new_state_json  JSON NULL,
    audit_notes     TEXT NULL,
    timestamp       DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),

    CONSTRAINT fk_audit_user FOREIGN KEY (performed_by_id) REFERENCES users(user_id) ON DELETE RESTRICT,
    INDEX idx_audit_record (record_type, record_id, timestamp),
    INDEX idx_audit_user   (performed_by_id),
    INDEX idx_audit_time   (timestamp)
) ENGINE=InnoDB;

-- Immutability (21 CFR Part 11 section 11.10(e)). Each trigger body is a single
-- statement, so no DELIMITER change is needed.
CREATE TRIGGER trg_audit_logs_no_update BEFORE UPDATE ON audit_logs
FOR EACH ROW SIGNAL SQLSTATE '45000'
    SET MESSAGE_TEXT = '21 CFR Part 11 violation: UPDATE is forbidden on audit_logs.';

CREATE TRIGGER trg_audit_logs_no_delete BEFORE DELETE ON audit_logs
FOR EACH ROW SIGNAL SQLSTATE '45000'
    SET MESSAGE_TEXT = '21 CFR Part 11 violation: DELETE is forbidden on audit_logs.';

CREATE TRIGGER trg_esign_no_update BEFORE UPDATE ON electronic_signatures
FOR EACH ROW SIGNAL SQLSTATE '45000'
    SET MESSAGE_TEXT = '21 CFR Part 11 violation: UPDATE is forbidden on electronic_signatures.';

CREATE TRIGGER trg_esign_no_delete BEFORE DELETE ON electronic_signatures
FOR EACH ROW SIGNAL SQLSTATE '45000'
    SET MESSAGE_TEXT = '21 CFR Part 11 violation: DELETE is forbidden on electronic_signatures.';

-- ============================================================================
-- 8. SLA TIMERS & ESCALATION ENGINE
-- ============================================================================

CREATE TABLE sla_trackers (
    sla_id           BIGINT AUTO_INCREMENT PRIMARY KEY,
    entity_type      ENUM('NCR_MRB', 'SCAR_CONTAINMENT', 'SCAR_8D', 'CAPA_ACTION') NOT NULL,
    entity_id        BIGINT NOT NULL COMMENT 'ncr_id, scar_id, or action_id (matching entity_type)',
    timer_start      DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    due_at           DATETIME(3) NOT NULL COMMENT 'Deadline, computed by the app (handles working days)',
    warning_sent     BOOLEAN NOT NULL DEFAULT FALSE COMMENT 'Set at 80% elapsed',
    breached_at      DATETIME(3) NULL COMMENT 'Set at 100% elapsed',
    escalation_level TINYINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '0=Normal, 1=Operations manager, 2=Quality Manager (48 h after breach)',
    stopped_at       DATETIME(3) NULL COMMENT 'Set when the task is finished; stopped timers are ignored',
    created_at       DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    updated_at       DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3),

    CONSTRAINT chk_sla_due CHECK (due_at > timer_start),
    INDEX idx_sla_entity (entity_type, entity_id),
    INDEX idx_sla_open   (stopped_at, due_at)
) ENGINE=InnoDB;

-- ============================================================================
-- 9. SEED DATA
-- ============================================================================

-- The audit log needs a user on every row. This one cannot log in.
INSERT INTO users (full_name, email, password_hash, role_enum)
VALUES ('System Automation', 'system@ncr.local', '!DISABLED-NOT-A-VALID-HASH!', 'SYSTEM_AUTOMATION');

-- Only the two weights defined in the BRD. Add other categories after Quality confirms their weights.
INSERT INTO defect_categories (category_name, base_weight) VALUES
    ('Dimensional', 35),
    ('Structural', 50);

-- ============================================================================
-- 10. EXAMPLE: LEAST-PRIVILEGE DATABASE USER (adapt, then run as an administrator)
-- MySQL cannot remove one table from a schema-wide grant, so grant table by table.
-- No table receives DELETE.
-- ============================================================================
-- CREATE USER 'ncr_app'@'%' IDENTIFIED BY '<use a strong secret>';
--
-- GRANT SELECT, INSERT, UPDATE ON ncr_capa_db.suppliers            TO 'ncr_app'@'%';
-- GRANT SELECT, INSERT, UPDATE ON ncr_capa_db.users                TO 'ncr_app'@'%';
-- GRANT SELECT, INSERT, UPDATE ON ncr_capa_db.defect_categories    TO 'ncr_app'@'%';
-- GRANT SELECT, INSERT, UPDATE ON ncr_capa_db.parts                TO 'ncr_app'@'%';
-- GRANT SELECT, INSERT, UPDATE ON ncr_capa_db.ncr_number_sequences TO 'ncr_app'@'%';
-- GRANT SELECT, INSERT, UPDATE ON ncr_capa_db.ncrs                 TO 'ncr_app'@'%';
-- GRANT SELECT, INSERT, UPDATE ON ncr_capa_db.mrb_dispositions     TO 'ncr_app'@'%';
-- GRANT SELECT, INSERT, UPDATE ON ncr_capa_db.scars                TO 'ncr_app'@'%';
-- GRANT SELECT, INSERT, UPDATE ON ncr_capa_db.scar_8d_reports      TO 'ncr_app'@'%';
-- GRANT SELECT, INSERT, UPDATE ON ncr_capa_db.capas                TO 'ncr_app'@'%';
-- GRANT SELECT, INSERT, UPDATE ON ncr_capa_db.root_cause_analyses  TO 'ncr_app'@'%';
-- GRANT SELECT, INSERT, UPDATE ON ncr_capa_db.remediation_actions  TO 'ncr_app'@'%';
-- GRANT SELECT, INSERT, UPDATE ON ncr_capa_db.sla_trackers         TO 'ncr_app'@'%';
--
-- -- Append-only tables
-- GRANT SELECT, INSERT ON ncr_capa_db.mrb_reviews          TO 'ncr_app'@'%';
-- GRANT SELECT, INSERT ON ncr_capa_db.rework_executions    TO 'ncr_app'@'%';
-- GRANT SELECT, INSERT ON ncr_capa_db.electronic_signatures TO 'ncr_app'@'%';
-- GRANT SELECT, INSERT ON ncr_capa_db.audit_logs           TO 'ncr_app'@'%';
