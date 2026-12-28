from datetime import datetime
import logging
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, model_validator
from mysql.connector import Error
from mysql.connector.errors import IntegrityError

from db import get_db_connection
from auth import require_roles


logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/capa",
    tags=["CAPA Management"]
)


# ---------------------------------------
# CAPA DECISION REQUEST MODEL
# ---------------------------------------

class CAPADecisionRequest(BaseModel):

    ncr_id: int = Field(gt=0)

    decision: Literal[
        "REQUIRED",
        "NOT_REQUIRED"
    ]

    observation_window_days: Optional[
        Literal[30, 60, 90]
    ] = None

    justification: str = Field(
        min_length=10,
        max_length=2000
    )

    
class FiveWhyItem(BaseModel):
    level: int = Field(ge=1, le=5)
    question: str = Field(min_length=5, max_length=500)
    answer: str = Field(min_length=5, max_length=2000)


class FishboneAnalysis(BaseModel):
    Man: list[str] = Field(default_factory=list)
    Machine: list[str] = Field(default_factory=list)
    Method: list[str] = Field(default_factory=list)
    Material: list[str] = Field(default_factory=list)
    Measurement: list[str] = Field(default_factory=list)
    Environment: list[str] = Field(default_factory=list)


class RCARequest(BaseModel):
    capa_id: int = Field(gt=0)

    five_why: Optional[list[FiveWhyItem]] = None

    ishikawa: Optional[FishboneAnalysis] = None


    @model_validator(mode="after")
    def validate_rca(self):

        if not self.five_why and not self.ishikawa:
            raise ValueError(
                "At least one RCA method must be provided."
            )

        if self.five_why:

            if len(self.five_why) < 3:
                raise ValueError(
                    "Five Whys analysis must contain at least 3 levels."
                )

            levels = [item.level for item in self.five_why]

            if levels != list(range(1, len(levels) + 1)):
                raise ValueError(
                    "Five Whys levels must be sequential starting from 1."
                )

        if self.ishikawa:

            categories = [
                self.ishikawa.Man,
                self.ishikawa.Machine,
                self.ishikawa.Method,
                self.ishikawa.Material,
                self.ishikawa.Measurement,
                self.ishikawa.Environment
            ]

            if not any(categories):
                raise ValueError(
                    "At least one Fishbone category must contain a cause."
                )

        return self

class RemediationActionRequest(BaseModel):
    capa_id: int = Field(gt=0)

    action_type: Literal[
        "CORRECTIVE",
        "PREVENTIVE"
    ]

    owner_id: int = Field(gt=0)

    description: str = Field(
        min_length=10,
        max_length=5000
    )

    due_date: datetime

class CompleteActionRequest(BaseModel):
    execution_notes: str = Field(
        min_length=10,
        max_length=5000
    )

    evidence_files: list[str] = Field(
        min_length=1
    )

class EffectivenessReviewRequest(BaseModel):
    capa_id: int = Field(gt=0)

    effectiveness_result: Literal[
        "EFFECTIVE",
        "INEFFECTIVE"
    ]

    effectiveness_notes: str = Field(
        min_length=10,
        max_length=5000
    )

class FinalizeEffectivenessRequest(BaseModel):
    capa_id: int = Field(gt=0)

class CAPAClosureRequest(BaseModel):
    capa_id: int = Field(gt=0)

# ---------------------------------------
# CAPA DECISION API
# ---------------------------------------

@router.post(
    "/decision",
    status_code=status.HTTP_200_OK
)
def make_capa_decision(
    request: CAPADecisionRequest,
    current_user: dict = Depends(
        require_roles("QUALITY_ENGINEER")
    )
):

    connection = None
    cursor = None

    try:

        connection = get_db_connection()

        if connection is None:
            raise HTTPException(
                status_code=503,
                detail="Database connection failed"
            )

        cursor = connection.cursor(dictionary=True)

        # --------------------------------
        # 1. Fetch NCR
        # --------------------------------

        cursor.execute("""
            SELECT
                ncr_id,
                ncr_number,
                status,
                capa_decision,
                version
            FROM ncrs
            WHERE ncr_id = %s
            FOR UPDATE
        """, (request.ncr_id,))

        ncr = cursor.fetchone()

        if not ncr:
            raise HTTPException(
                status_code=404,
                detail="NCR not found"
            )

        if ncr["status"] != "CAPA_DECISION":
            raise HTTPException(
                status_code=409,
                detail="NCR is not awaiting a CAPA decision."
            )

        if ncr["capa_decision"] != "PENDING":
            raise HTTPException(
                status_code=409,
                detail="CAPA decision has already been recorded."
            )

        # --------------------------------
        # 2. Validate decision
        # --------------------------------

        if (
            request.decision == "REQUIRED"
            and request.observation_window_days is None
        ):
            raise HTTPException(
                status_code=422,
                detail="Observation window is required: 30, 60, or 90 days."
            )

        if (
            request.decision == "NOT_REQUIRED"
            and request.observation_window_days is not None
        ):
            raise HTTPException(
                status_code=422,
                detail="Observation window must be omitted when CAPA is not required."
            )

        engineer_id = current_user.get("user_id")

        if not engineer_id:
            raise HTTPException(
                status_code=401,
                detail="Authenticated user ID is missing."
            )

        old_state = {
            "status": ncr["status"],
            "capa_decision": ncr["capa_decision"],
            "version": ncr["version"]
        }

        # --------------------------------
        # 3. CAPA REQUIRED
        # --------------------------------

        if request.decision == "REQUIRED":

            cursor.execute("""
                INSERT INTO capas (
                    ncr_id,
                    lead_qe_id,
                    observation_window_days
                )
                VALUES (%s, %s, %s)
            """, (
                request.ncr_id,
                engineer_id,
                request.observation_window_days
            ))

            capa_id = cursor.lastrowid

            new_status = "CAPA_IN_PROGRESS"

        # --------------------------------
        # 4. CAPA NOT REQUIRED
        # --------------------------------

        else:

            capa_id = None

            new_status = "AWAITING_CLOSURE_APPROVAL"

        # --------------------------------
        # 5. Update NCR
        # --------------------------------

        cursor.execute("""
            UPDATE ncrs
            SET
                capa_decision = %s,
                status = %s,
                version = version + 1
            WHERE
                ncr_id = %s
                AND version = %s
                AND capa_decision = 'PENDING'
        """, (
            request.decision,
            new_status,
            request.ncr_id,
            ncr["version"]
        ))

        if cursor.rowcount != 1:
            raise HTTPException(
                status_code=409,
                detail="NCR was modified by another request. Please refresh."
            )

        new_state = {
            "status": new_status,
            "capa_decision": request.decision,
            "version": ncr["version"] + 1,
            "capa_id": capa_id
        }

        # --------------------------------
        # 6. Record audit log
        # --------------------------------

        cursor.execute("""
            INSERT INTO audit_logs (
                record_type,
                record_id,
                action_type,
                performed_by_id,
                old_state_json,
                new_state_json,
                audit_notes
            )
            VALUES (
                'NCR',
                %s,
                'CAPA_DECISION_RECORDED',
                %s,
                %s,
                %s,
                %s
            )
        """, (
            request.ncr_id,
            engineer_id,
            __import__("json").dumps(old_state),
            __import__("json").dumps(new_state),
            request.justification
        ))

        connection.commit()

        return {
            "message": "CAPA decision recorded successfully.",
            "ncr_id": request.ncr_id,
            "ncr_number": ncr["ncr_number"],
            "capa_id": capa_id,
            "decision": request.decision,
            "observation_window_days": request.observation_window_days,
            "next_status": new_status,
            "decided_by": engineer_id
        }

    except HTTPException:
        if connection:
            connection.rollback()
        raise

    except IntegrityError:
        if connection:
            connection.rollback()

        raise HTTPException(
            status_code=409,
            detail="A CAPA record already exists for this NCR."
        )

    except Error:
        if connection:
            connection.rollback()

        logger.exception("Database error during CAPA decision")

        raise HTTPException(
            status_code=500,
            detail="Database error while recording CAPA decision."
        )

    except Exception:
        if connection:
            connection.rollback()

        logger.exception("Unexpected error during CAPA decision")

        raise HTTPException(
            status_code=500,
            detail="Unexpected error while recording CAPA decision."
        )

    finally:

        if cursor:
            cursor.close()

        if connection and connection.is_connected():
            connection.close()

# ---------------------------------------
# GET PENDING RCA
# ---------------------------------------

@router.get("/pending-rca")
def get_pending_rca(
    current_user: dict = Depends(
        require_roles("QUALITY_ENGINEER")
    )
):

    connection = None
    cursor = None

    try:

        connection = get_db_connection()

        if connection is None:
            raise HTTPException(
                status_code=503,
                detail="Database connection failed"
            )

        cursor = connection.cursor(dictionary=True)

        cursor.execute("""
            SELECT
                c.capa_id,
                c.ncr_id,
                n.ncr_number,
                n.part_number,
                n.description AS defect_description,
                n.severity,
                c.status AS capa_status,
                c.cycle_counter,
                c.lead_qe_id,
                c.created_at

            FROM capas c

            JOIN ncrs n
                ON c.ncr_id = n.ncr_id

            WHERE c.status = 'RCA'

            ORDER BY c.created_at ASC
        """)

        records = cursor.fetchall()

        return {
            "message": "Pending RCA records retrieved successfully.",
            "total": len(records),
            "records": records
        }

    except HTTPException:
        raise

    except Error:

        logger.exception("Error retrieving pending RCA records")

        raise HTTPException(
            status_code=500,
            detail="Database error while retrieving pending RCA records."
        )

    finally:

        if cursor:
            cursor.close()

        if connection and connection.is_connected():
            connection.close()

@router.post("/rca")
def submit_root_cause_analysis(
    request: RCARequest,
    current_user: dict = Depends(
        require_roles("QUALITY_ENGINEER")
    )
):
    connection = None
    cursor = None

    try:
        connection = get_db_connection()

        if connection is None:
            raise HTTPException(
                status_code=503,
                detail="Database connection failed."
            )

        cursor = connection.cursor(dictionary=True)

        # 1. Lock and retrieve the CAPA record
        cursor.execute("""
            SELECT
                capa_id,
                ncr_id,
                status,
                cycle_counter
            FROM capas
            WHERE capa_id = %s
            FOR UPDATE
        """, (request.capa_id,))

        capa = cursor.fetchone()

        if not capa:
            raise HTTPException(
                status_code=404,
                detail="CAPA record not found."
            )

        if capa["status"] != "RCA":
            raise HTTPException(
                status_code=409,
                detail="This CAPA is not currently awaiting RCA."
            )

        cycle_number = capa["cycle_counter"]
        author_id = current_user["user_id"]

        # 2. Check whether RCA already exists for this cycle
        cursor.execute("""
            SELECT rca_id
            FROM root_cause_analyses
            WHERE capa_id = %s
              AND cycle_number = %s
        """, (request.capa_id, cycle_number))

        if cursor.fetchone():
            raise HTTPException(
                status_code=409,
                detail="RCA has already been submitted for this CAPA cycle."
            )

        # 3. Convert the RCA data into JSON
        five_why_json = (
            __import__("json").dumps([
                item.model_dump()
                for item in request.five_why
            ])
            if request.five_why else None
        )

        ishikawa_json = (
            __import__("json").dumps(
                request.ishikawa.model_dump()
            )
            if request.ishikawa else None
        )

        # 4. Save RCA
        cursor.execute("""
            INSERT INTO root_cause_analyses (
                capa_id,
                cycle_number,
                author_id,
                five_why_json,
                ishikawa_json
            )
            VALUES (%s, %s, %s, %s, %s)
        """, (
            request.capa_id,
            cycle_number,
            author_id,
            five_why_json,
            ishikawa_json
        ))

        rca_id = cursor.lastrowid

        # 5. Record audit log
        cursor.execute("""
            INSERT INTO audit_logs (
                record_type,
                record_id,
                action_type,
                performed_by_id,
                old_state_json,
                new_state_json,
                audit_notes
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (
            "CAPA",
            request.capa_id,
            "RCA_SUBMITTED",
            author_id,
            __import__("json").dumps({
                "status": capa["status"],
                "cycle_counter": cycle_number,
                "rca_submitted": False
            }),
            __import__("json").dumps({
                "status": capa["status"],
                "cycle_counter": cycle_number,
                "rca_submitted": True,
                "rca_id": rca_id
            }),
            "Root Cause Analysis submitted successfully."
        ))

        connection.commit()

        return {
            "message": "Root Cause Analysis submitted successfully.",
            "rca_id": rca_id,
            "capa_id": request.capa_id,
            "ncr_id": capa["ncr_id"],
            "cycle_number": cycle_number,
            "author_id": author_id,
            "next_step": "Define corrective and preventive actions."
        }

    except HTTPException:
        if connection:
            connection.rollback()
        raise

    except Error:
        if connection:
            connection.rollback()

        logger.exception("Error submitting Root Cause Analysis")

        raise HTTPException(
            status_code=500,
            detail="Database error while submitting RCA."
        )

    finally:
        if cursor:
            cursor.close()

        if connection and connection.is_connected():
            connection.close()

@router.post("/actions", status_code=201)
def create_remediation_action(
    request: RemediationActionRequest,
    current_user: dict = Depends(
        require_roles("QUALITY_ENGINEER")
    )
):
    connection = None
    cursor = None

    try:
        connection = get_db_connection()

        if connection is None:
            raise HTTPException(
                status_code=503,
                detail="Database connection failed."
            )

        cursor = connection.cursor(dictionary=True)

        # 1. Verify CAPA and its current cycle
        cursor.execute("""
            SELECT
                capa_id,
                status,
                cycle_counter
            FROM capas
            WHERE capa_id = %s
            FOR UPDATE
        """, (request.capa_id,))

        capa = cursor.fetchone()

        if not capa:
            raise HTTPException(
                status_code=404,
                detail="CAPA record not found."
            )

        if capa["status"] != "RCA":
            raise HTTPException(
                status_code=409,
                detail="CAPA is not in the RCA stage."
            )

        # 2. Verify RCA has been submitted for this cycle
        cursor.execute("""
            SELECT rca_id
            FROM root_cause_analyses
            WHERE capa_id = %s
              AND cycle_number = %s
        """, (
            request.capa_id,
            capa["cycle_counter"]
        ))

        if not cursor.fetchone():
            raise HTTPException(
                status_code=409,
                detail="Submit RCA before creating actions."
            )

        # 3. Verify action owner
        cursor.execute("""
            SELECT user_id, role_enum, is_active
            FROM users
            WHERE user_id = %s
        """, (request.owner_id,))

        owner = cursor.fetchone()

        if not owner or not owner["is_active"]:
            raise HTTPException(
                status_code=400,
                detail="Action owner does not exist or is inactive."
            )

        if owner["role_enum"] not in (
            "OPERATOR",
            "QUALITY_ENGINEER",
            "QUALITY_MANAGER"
        ):
            raise HTTPException(
                status_code=400,
                detail="This user role cannot own remediation actions."
            )

        # 4. Validate due date
        if request.due_date.tzinfo is not None:
            due_date = request.due_date.astimezone(
                __import__("datetime").timezone.utc
            ).replace(tzinfo=None)
        else:
            due_date = request.due_date

        from datetime import datetime as dt

        if due_date <= dt.utcnow():
            raise HTTPException(
                status_code=400,
                detail="Due date must be in the future."
            )

        # 5. Insert remediation action
        cursor.execute("""
            INSERT INTO remediation_actions (
                capa_id,
                cycle_number,
                action_type,
                owner_id,
                description,
                due_date
            )
            VALUES (%s, %s, %s, %s, %s, %s)
        """, (
            request.capa_id,
            capa["cycle_counter"],
            request.action_type,
            request.owner_id,
            request.description,
            due_date
        ))

        action_id = cursor.lastrowid

        # 6. Audit log
        cursor.execute("""
            INSERT INTO audit_logs (
                record_type,
                record_id,
                action_type,
                performed_by_id,
                old_state_json,
                new_state_json,
                audit_notes
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (
            "ACTION",
            action_id,
            "ACTION_CREATED",
            current_user["user_id"],
            None,
            __import__("json").dumps({
                "capa_id": request.capa_id,
                "cycle_number": capa["cycle_counter"],
                "action_type": request.action_type,
                "owner_id": request.owner_id,
                "description": request.description,
                "due_date": due_date.isoformat(),
                "status": "PENDING"
            }),
            "Corrective or preventive action created."
        ))

        connection.commit()

        return {
            "message": "Remediation action created successfully.",
            "action_id": action_id,
            "capa_id": request.capa_id,
            "cycle_number": capa["cycle_counter"],
            "action_type": request.action_type,
            "owner_id": request.owner_id,
            "due_date": due_date,
            "status": "PENDING"
        }

    except HTTPException:
        if connection:
            connection.rollback()
        raise

    except Error:
        if connection:
            connection.rollback()

        logger.exception("Error creating remediation action")

        raise HTTPException(
            status_code=500,
            detail="Database error while creating remediation action."
        )

    finally:
        if cursor:
            cursor.close()

        if connection and connection.is_connected():
            connection.close()

@router.get("/actions/my")
def get_my_remediation_actions(
    current_user: dict = Depends(
        require_roles(
            "OPERATOR",
            "QUALITY_ENGINEER",
            "QUALITY_MANAGER"
        )
    )
):
    connection = None
    cursor = None

    try:
        connection = get_db_connection()

        if connection is None:
            raise HTTPException(
                status_code=503,
                detail="Database connection failed."
            )

        cursor = connection.cursor(dictionary=True)

        cursor.execute("""
            SELECT
                a.action_id,
                a.capa_id,
                a.cycle_number,
                a.action_type,
                a.description,
                a.due_date,
                a.status,
                a.evidence_files_json,
                a.execution_notes,
                a.completed_at,
                n.ncr_number,
                n.part_number
            FROM remediation_actions a
            JOIN capas c
                ON a.capa_id = c.capa_id
            JOIN ncrs n
                ON c.ncr_id = n.ncr_id
            WHERE a.owner_id = %s
            ORDER BY a.due_date ASC
        """, (current_user["user_id"],))

        records = cursor.fetchall()

        return {
            "message": "Assigned remediation actions retrieved successfully.",
            "logged_in_user": current_user["user_id"],
            "total": len(records),
            "records": records
        }

    except HTTPException:
        raise

    except Error:
        logger.exception(
            "Error retrieving assigned remediation actions"
        )
        raise HTTPException(
            status_code=500,
            detail="Database error while retrieving assigned actions."
        )

    finally:
        if cursor:
            cursor.close()

        if connection and connection.is_connected():
            connection.close()

@router.post("/actions/{action_id}/start")
def start_remediation_action(
    action_id: int,
    current_user: dict = Depends(
        require_roles(
            "OPERATOR",
            "QUALITY_ENGINEER",
            "QUALITY_MANAGER"
        )
    )
):
    connection = None
    cursor = None

    try:
        connection = get_db_connection()

        if connection is None:
            raise HTTPException(
                status_code=503,
                detail="Database connection failed."
            )

        cursor = connection.cursor(dictionary=True)

        # 1. Retrieve and lock the action
        cursor.execute("""
            SELECT
                action_id,
                capa_id,
                cycle_number,
                owner_id,
                status,
                version
            FROM remediation_actions
            WHERE action_id = %s
            FOR UPDATE
        """, (action_id,))

        action = cursor.fetchone()

        if not action:
            raise HTTPException(
                status_code=404,
                detail="Remediation action not found."
            )

        # 2. Verify assigned owner
        if action["owner_id"] != current_user["user_id"]:
            raise HTTPException(
                status_code=403,
                detail="You are not assigned to this action."
            )

        # 3. Check current status
        if action["status"] != "PENDING":
            raise HTTPException(
                status_code=409,
                detail="Only pending actions can be started."
            )

        # 4. Update status using version control
        cursor.execute("""
            UPDATE remediation_actions
            SET
                status = 'IN_PROGRESS',
                version = version + 1
            WHERE action_id = %s
              AND version = %s
              AND status = 'PENDING'
        """, (
            action_id,
            action["version"]
        ))

        if cursor.rowcount != 1:
            raise HTTPException(
                status_code=409,
                detail="Action was modified. Please refresh and try again."
            )

        # 5. Record audit log
        cursor.execute("""
            INSERT INTO audit_logs (
                record_type,
                record_id,
                action_type,
                performed_by_id,
                old_state_json,
                new_state_json,
                audit_notes
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (
            "ACTION",
            action_id,
            "ACTION_STARTED",
            current_user["user_id"],
            __import__("json").dumps({
                "status": "PENDING",
                "version": action["version"]
            }),
            __import__("json").dumps({
                "status": "IN_PROGRESS",
                "version": action["version"] + 1
            }),
            "Assigned user started the remediation action."
        ))

        connection.commit()

        return {
            "message": "Remediation action started successfully.",
            "action_id": action_id,
            "capa_id": action["capa_id"],
            "status": "IN_PROGRESS",
            "owner_id": current_user["user_id"],
            "version": action["version"] + 1
        }

    except HTTPException:
        if connection:
            connection.rollback()
        raise

    except Error:
        if connection:
            connection.rollback()

        logger.exception("Error starting remediation action")

        raise HTTPException(
            status_code=500,
            detail="Database error while starting remediation action."
        )

    finally:
        if cursor:
            cursor.close()

        if connection and connection.is_connected():
            connection.close()

@router.post("/actions/{action_id}/complete")
def complete_remediation_action(
    action_id: int,
    request: CompleteActionRequest,
    current_user: dict = Depends(
        require_roles(
            "OPERATOR",
            "QUALITY_ENGINEER",
            "QUALITY_MANAGER"
        )
    )
):
    connection = None
    cursor = None

    try:
        connection = get_db_connection()

        if connection is None:
            raise HTTPException(
                status_code=503,
                detail="Database connection failed."
            )

        cursor = connection.cursor(dictionary=True)

        # 1. Retrieve and lock action
        cursor.execute("""
            SELECT
                action_id,
                capa_id,
                cycle_number,
                owner_id,
                status,
                version
            FROM remediation_actions
            WHERE action_id = %s
            FOR UPDATE
        """, (action_id,))

        action = cursor.fetchone()

        if not action:
            raise HTTPException(
                status_code=404,
                detail="Remediation action not found."
            )

        # 2. Verify assigned owner
        if action["owner_id"] != current_user["user_id"]:
            raise HTTPException(
                status_code=403,
                detail="You are not assigned to this action."
            )

        # 3. Only IN_PROGRESS actions can be completed
        if action["status"] != "IN_PROGRESS":
            raise HTTPException(
                status_code=409,
                detail="Only in-progress actions can be completed."
            )

        # 4. Prepare completion data
        import json
        from datetime import datetime, timezone

        evidence_json = json.dumps(request.evidence_files)

        completed_at = datetime.now(timezone.utc).replace(
            tzinfo=None
        )

        # 5. Update action
        cursor.execute("""
            UPDATE remediation_actions
            SET
                status = 'DONE',
                execution_notes = %s,
                evidence_files_json = %s,
                completed_at = %s,
                version = version + 1
            WHERE action_id = %s
              AND version = %s
              AND status = 'IN_PROGRESS'
        """, (
            request.execution_notes,
            evidence_json,
            completed_at,
            action_id,
            action["version"]
        ))

        if cursor.rowcount != 1:
            raise HTTPException(
                status_code=409,
                detail="Action was modified. Please refresh and try again."
            )

        # 6. Record audit log
        cursor.execute("""
            INSERT INTO audit_logs (
                record_type,
                record_id,
                action_type,
                performed_by_id,
                old_state_json,
                new_state_json,
                audit_notes
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (
            "ACTION",
            action_id,
            "ACTION_COMPLETED",
            current_user["user_id"],
            json.dumps({
                "status": "IN_PROGRESS",
                "version": action["version"]
            }),
            json.dumps({
                "status": "DONE",
                "version": action["version"] + 1,
                "evidence_files": request.evidence_files,
                "completed_at": completed_at.isoformat()
            }),
            request.execution_notes
        ))

        connection.commit()

        return {
            "message": "Remediation action completed successfully.",
            "action_id": action_id,
            "capa_id": action["capa_id"],
            "status": "DONE",
            "completed_by": current_user["user_id"],
            "completed_at": completed_at,
            "evidence_count": len(request.evidence_files),
            "version": action["version"] + 1
        }

    except HTTPException:
        if connection:
            connection.rollback()
        raise

    except Error:
        if connection:
            connection.rollback()

        logger.exception("Error completing remediation action")

        raise HTTPException(
            status_code=500,
            detail="Database error while completing remediation action."
        )

    finally:
        if cursor:
            cursor.close()

        if connection and connection.is_connected():
            connection.close()

@router.post("/effectiveness/start")
def start_effectiveness_monitoring(
    capa_id: int,
    current_user: dict = Depends(
        require_roles("QUALITY_ENGINEER")
    )
):
    connection = None
    cursor = None

    try:
        connection = get_db_connection()

        if connection is None:
            raise HTTPException(
                status_code=503,
                detail="Database connection failed."
            )

        cursor = connection.cursor(dictionary=True)

        # 1. Lock CAPA record
        cursor.execute("""
            SELECT
                capa_id,
                ncr_id,
                status,
                cycle_counter,
                observation_window_days,
                version
            FROM capas
            WHERE capa_id = %s
            FOR UPDATE
        """, (capa_id,))

        capa = cursor.fetchone()

        if not capa:
            raise HTTPException(
                status_code=404,
                detail="CAPA record not found."
            )

        if capa["status"] != "RCA":
            raise HTTPException(
                status_code=409,
                detail="CAPA is not in the RCA stage."
            )

        if not capa["observation_window_days"]:
            raise HTTPException(
                status_code=400,
                detail="CAPA observation window is not configured."
            )

        # 2. Verify RCA exists for current cycle
        cursor.execute("""
            SELECT rca_id
            FROM root_cause_analyses
            WHERE capa_id = %s
              AND cycle_number = %s
        """, (
            capa_id,
            capa["cycle_counter"]
        ))

        if not cursor.fetchone():
            raise HTTPException(
                status_code=409,
                detail="RCA must be submitted first."
            )

        # 3. Verify all current-cycle actions are completed
        cursor.execute("""
            SELECT
                COUNT(*) AS total_actions,
                SUM(
                    CASE
                        WHEN status <> 'DONE' THEN 1
                        ELSE 0
                    END
                ) AS incomplete_actions
            FROM remediation_actions
            WHERE capa_id = %s
              AND cycle_number = %s
        """, (
            capa_id,
            capa["cycle_counter"]
        ))

        action_summary = cursor.fetchone()

        if action_summary["total_actions"] == 0:
            raise HTTPException(
                status_code=409,
                detail="At least one remediation action is required."
            )

        if (action_summary["incomplete_actions"] or 0) > 0:
            raise HTTPException(
                status_code=409,
                detail="Complete all remediation actions first."
            )

        # 4. Start effectiveness monitoring
        cursor.execute("""
            UPDATE capas
            SET
                status = 'AWAITING_EFFECTIVENESS',
                effectiveness_start_date = CURRENT_DATE,
                effectiveness_due_date = DATE_ADD(
                    CURRENT_DATE,
                    INTERVAL observation_window_days DAY
                ),
                version = version + 1
            WHERE capa_id = %s
              AND version = %s
              AND status = 'RCA'
        """, (
            capa_id,
            capa["version"]
        ))

        if cursor.rowcount != 1:
            raise HTTPException(
                status_code=409,
                detail="CAPA was modified. Refresh and try again."
            )

        # 5. Retrieve updated dates
        cursor.execute("""
            SELECT
                effectiveness_start_date,
                effectiveness_due_date,
                version
            FROM capas
            WHERE capa_id = %s
        """, (capa_id,))

        updated_capa = cursor.fetchone()

        # 6. Create audit log
        cursor.execute("""
            INSERT INTO audit_logs (
                record_type,
                record_id,
                action_type,
                performed_by_id,
                old_state_json,
                new_state_json,
                audit_notes
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (
            "CAPA",
            capa_id,
            "EFFECTIVENESS_MONITORING_STARTED",
            current_user["user_id"],
            __import__("json").dumps({
                "status": "RCA",
                "version": capa["version"]
            }),
            __import__("json").dumps({
                "status": "AWAITING_EFFECTIVENESS",
                "effectiveness_start_date": str(
                    updated_capa["effectiveness_start_date"]
                ),
                "effectiveness_due_date": str(
                    updated_capa["effectiveness_due_date"]
                ),
                "version": updated_capa["version"]
            }),
            "All current-cycle remediation actions completed."
        ))

        connection.commit()

        return {
            "message": "CAPA effectiveness monitoring started successfully.",
            "capa_id": capa_id,
            "status": "AWAITING_EFFECTIVENESS",
            "observation_window_days": capa["observation_window_days"],
            "effectiveness_start_date": str(
                updated_capa["effectiveness_start_date"]
            ),
            "effectiveness_due_date": str(
                updated_capa["effectiveness_due_date"]
            ),
            "version": updated_capa["version"]
        }

    except HTTPException:
        if connection:
            connection.rollback()
        raise

    except Error:
        if connection:
            connection.rollback()

        logger.exception(
            "Error starting CAPA effectiveness monitoring"
        )

        raise HTTPException(
            status_code=500,
            detail="Database error while starting effectiveness monitoring."
        )

    finally:
        if cursor:
            cursor.close()

        if connection and connection.is_connected():
            connection.close()

@router.get("/effectiveness/pending")
def get_pending_effectiveness(
    current_user: dict = Depends(
        require_roles("QUALITY_ENGINEER", "QUALITY_MANAGER")
    )
):
    connection = None
    cursor = None

    try:
        connection = get_db_connection()

        if connection is None:
            raise HTTPException(
                status_code=503,
                detail="Database connection failed."
            )

        cursor = connection.cursor(dictionary=True)

        cursor.execute("""
            SELECT
                c.capa_id,
                c.ncr_id,
                n.ncr_number,
                c.status AS capa_status,
                c.observation_window_days,
                c.effectiveness_start_date,
                c.effectiveness_due_date,
                c.cycle_counter,
                c.version,
                CASE
                    WHEN CURRENT_DATE >= c.effectiveness_due_date
                    THEN 'READY_FOR_REVIEW'
                    ELSE 'MONITORING'
                END AS monitoring_status,
                DATEDIFF(
                    c.effectiveness_due_date,
                    CURRENT_DATE
                ) AS days_remaining
            FROM capas c
            JOIN ncrs n
                ON c.ncr_id = n.ncr_id
            WHERE c.status = 'AWAITING_EFFECTIVENESS'
            ORDER BY c.effectiveness_due_date ASC
        """)

        records = cursor.fetchall()

        return {
            "total_records": len(records),
            "effectiveness_records": records
        }

    except HTTPException:
        raise

    except Error:
        logger.exception(
            "Error retrieving pending effectiveness records"
        )

        raise HTTPException(
            status_code=500,
            detail="Database error while retrieving effectiveness records."
        )

    finally:
        if cursor:
            cursor.close()

        if connection and connection.is_connected():
            connection.close()

@router.post("/effectiveness/review")
def submit_effectiveness_review(
    request: EffectivenessReviewRequest,
    current_user: dict = Depends(
        require_roles("QUALITY_ENGINEER")
    )
):
    connection = None
    cursor = None

    try:
        connection = get_db_connection()

        if connection is None:
            raise HTTPException(
                status_code=503,
                detail="Database connection failed."
            )

        cursor = connection.cursor(dictionary=True)

        # 1. Lock CAPA record
        cursor.execute("""
            SELECT
                capa_id,
                ncr_id,
                status,
                effectiveness_due_date,
                effectiveness_result,
                version,
                cycle_counter
            FROM capas
            WHERE capa_id = %s
            FOR UPDATE
        """, (request.capa_id,))

        capa = cursor.fetchone()

        if not capa:
            raise HTTPException(
                status_code=404,
                detail="CAPA record not found."
            )

        if capa["status"] != "AWAITING_EFFECTIVENESS":
            raise HTTPException(
                status_code=409,
                detail="CAPA is not awaiting effectiveness review."
            )

        if not capa["effectiveness_due_date"]:
            raise HTTPException(
                status_code=400,
                detail="Effectiveness due date is not configured."
            )

        # 2. Verify observation period has ended
        cursor.execute("""
            SELECT CURRENT_DATE AS today
        """)

        today = cursor.fetchone()["today"]

        if today < capa["effectiveness_due_date"]:
            raise HTTPException(
                status_code=409,
                detail="Observation period has not ended yet."
            )

        # 3. Move into effectiveness review
        cursor.execute("""
            UPDATE capas
            SET
                status = 'EFFECTIVENESS_REVIEW',
                effectiveness_result = %s,
                effectiveness_notes = %s,
                version = version + 1
            WHERE capa_id = %s
              AND status = 'AWAITING_EFFECTIVENESS'
              AND version = %s
        """, (
            request.effectiveness_result,
            request.effectiveness_notes,
            request.capa_id,
            capa["version"]
        ))

        if cursor.rowcount != 1:
            raise HTTPException(
                status_code=409,
                detail="CAPA was modified. Refresh and try again."
            )

        # 4. Record audit log
        cursor.execute("""
            INSERT INTO audit_logs (
                record_type,
                record_id,
                action_type,
                performed_by_id,
                old_state_json,
                new_state_json,
                audit_notes
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (
            "CAPA",
            request.capa_id,
            "EFFECTIVENESS_REVIEW_SUBMITTED",
            current_user["user_id"],
            __import__("json").dumps({
                "status": "AWAITING_EFFECTIVENESS",
                "version": capa["version"]
            }),
            __import__("json").dumps({
                "status": "EFFECTIVENESS_REVIEW",
                "effectiveness_result": request.effectiveness_result,
                "effectiveness_notes": request.effectiveness_notes,
                "version": capa["version"] + 1
            }),
            "Quality Engineer submitted CAPA effectiveness review."
        ))

        connection.commit()

        return {
            "message": "Effectiveness review submitted successfully.",
            "capa_id": request.capa_id,
            "effectiveness_result": request.effectiveness_result,
            "status": "EFFECTIVENESS_REVIEW",
            "version": capa["version"] + 1
        }

    except HTTPException:
        if connection:
            connection.rollback()
        raise

    except Error:
        if connection:
            connection.rollback()

        logger.exception(
            "Error submitting CAPA effectiveness review"
        )

        raise HTTPException(
            status_code=500,
            detail="Database error while submitting effectiveness review."
        )

    finally:
        if cursor:
            cursor.close()

        if connection and connection.is_connected():
            connection.close()

@router.post("/effectiveness/finalize")
def finalize_effectiveness_review(
    request: FinalizeEffectivenessRequest,
    current_user: dict = Depends(
        require_roles("QUALITY_MANAGER")
    )
):
    connection = None
    cursor = None

    try:
        connection = get_db_connection()

        if connection is None:
            raise HTTPException(
                status_code=503,
                detail="Database connection failed."
            )

        cursor = connection.cursor(dictionary=True)

        # 1. Lock CAPA record
        cursor.execute("""
            SELECT
                capa_id,
                ncr_id,
                status,
                effectiveness_result,
                effectiveness_notes,
                cycle_counter,
                version
            FROM capas
            WHERE capa_id = %s
            FOR UPDATE
        """, (request.capa_id,))

        capa = cursor.fetchone()

        if not capa:
            raise HTTPException(
                status_code=404,
                detail="CAPA record not found."
            )

        if capa["status"] != "EFFECTIVENESS_REVIEW":
            raise HTTPException(
                status_code=409,
                detail="CAPA is not awaiting finalization."
            )

        if not capa["effectiveness_result"]:
            raise HTTPException(
                status_code=409,
                detail="Effectiveness result is missing."
            )

        old_cycle = capa["cycle_counter"]

        # 2. Determine final status
        if capa["effectiveness_result"] == "EFFECTIVE":

            new_status = "PENDING_CLOSURE"
            new_cycle = old_cycle

            # Preserve the completed effectiveness review
            cursor.execute("""
                UPDATE capas
                SET
                    status = 'PENDING_CLOSURE',
                    version = version + 1
                WHERE capa_id = %s
                  AND version = %s
                  AND status = 'EFFECTIVENESS_REVIEW'
            """, (
                request.capa_id,
                capa["version"]
            ))

            message = (
                "Effectiveness approved. CAPA is pending closure."
            )

        else:

            new_status = "RCA"
            new_cycle = old_cycle + 1

            # Start a new RCA cycle
            cursor.execute("""
                UPDATE capas
                SET
                    status = 'RCA',
                    cycle_counter = cycle_counter + 1,
                    effectiveness_start_date = NULL,
                    effectiveness_due_date = NULL,
                    effectiveness_result = NULL,
                    effectiveness_notes = NULL,
                    version = version + 1
                WHERE capa_id = %s
                  AND version = %s
                  AND status = 'EFFECTIVENESS_REVIEW'
            """, (
                request.capa_id,
                capa["version"]
            ))

            message = (
                "Effectiveness failed. A new RCA cycle has started."
            )

        if cursor.rowcount != 1:
            raise HTTPException(
                status_code=409,
                detail="CAPA was modified. Refresh and try again."
            )

        # 3. Record audit log
        cursor.execute("""
            INSERT INTO audit_logs (
                record_type,
                record_id,
                action_type,
                performed_by_id,
                old_state_json,
                new_state_json,
                audit_notes
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (
            "CAPA",
            request.capa_id,
            "EFFECTIVENESS_REVIEW_FINALIZED",
            current_user["user_id"],
            __import__("json").dumps({
                "status": "EFFECTIVENESS_REVIEW",
                "effectiveness_result": capa["effectiveness_result"],
                "cycle_counter": old_cycle,
                "version": capa["version"]
            }),
            __import__("json").dumps({
                "status": new_status,
                "cycle_counter": new_cycle,
                "version": capa["version"] + 1
            }),
            "Quality Manager finalized the effectiveness review."
        ))

        connection.commit()

        return {
            "message": message,
            "capa_id": request.capa_id,
            "effectiveness_result": capa["effectiveness_result"],
            "status": new_status,
            "cycle_counter": new_cycle,
            "version": capa["version"] + 1
        }

    except HTTPException:
        if connection:
            connection.rollback()
        raise

    except Error:
        if connection:
            connection.rollback()

        logger.exception(
            "Error finalizing CAPA effectiveness review"
        )

        raise HTTPException(
            status_code=500,
            detail="Database error while finalizing effectiveness review."
        )

    finally:
        if cursor:
            cursor.close()

        if connection and connection.is_connected():
            connection.close()

@router.post("/closure/approve")
def approve_capa_closure(
    request: CAPAClosureRequest,
    current_user: dict = Depends(
        require_roles("QUALITY_MANAGER")
    )
):
    connection = None
    cursor = None

    try:
        connection = get_db_connection()

        if connection is None:
            raise HTTPException(
                status_code=503,
                detail="Database connection failed."
            )

        cursor = connection.cursor(dictionary=True)

        # 1. Lock CAPA record
        cursor.execute("""
            SELECT
                capa_id,
                ncr_id,
                status,
                effectiveness_result,
                version
            FROM capas
            WHERE capa_id = %s
            FOR UPDATE
        """, (request.capa_id,))

        capa = cursor.fetchone()

        if not capa:
            raise HTTPException(
                status_code=404,
                detail="CAPA record not found."
            )

        if capa["status"] != "PENDING_CLOSURE":
            raise HTTPException(
                status_code=409,
                detail="CAPA is not pending closure approval."
            )

        if capa["effectiveness_result"] != "EFFECTIVE":
            raise HTTPException(
                status_code=409,
                detail="Only an effective CAPA can be closed."
            )

        # 2. Lock linked NCR record
        cursor.execute("""
            SELECT
                ncr_id,
                ncr_number,
                status,
                version
            FROM ncrs
            WHERE ncr_id = %s
            FOR UPDATE
        """, (capa["ncr_id"],))

        ncr = cursor.fetchone()

        if not ncr:
            raise HTTPException(
                status_code=404,
                detail="Linked NCR record not found."
            )

        if ncr["status"] not in (
            "CAPA_IN_PROGRESS",
            "AWAITING_CLOSURE_APPROVAL"
        ):
            raise HTTPException(
                status_code=409,
                detail="Linked NCR is not ready for closure."
            )

        # 3. Close CAPA
        cursor.execute("""
            UPDATE capas
            SET
                status = 'CLOSED',
                closed_at = CURRENT_TIMESTAMP(3),
                version = version + 1
            WHERE capa_id = %s
              AND version = %s
              AND status = 'PENDING_CLOSURE'
        """, (
            request.capa_id,
            capa["version"]
        ))

        if cursor.rowcount != 1:
            raise HTTPException(
                status_code=409,
                detail="CAPA was modified. Refresh and try again."
            )

        # 4. Close linked NCR
        cursor.execute("""
            UPDATE ncrs
            SET
                status = 'CLOSED',
                closed_at = CURRENT_TIMESTAMP(3),
                version = version + 1
            WHERE ncr_id = %s
              AND version = %s
              AND status = %s
        """, (
            ncr["ncr_id"],
            ncr["version"],
            ncr["status"]
        ))

        if cursor.rowcount != 1:
            raise HTTPException(
                status_code=409,
                detail="NCR was modified. Refresh and try again."
            )

        # 5. Record CAPA audit log
        cursor.execute("""
            INSERT INTO audit_logs (
                record_type,
                record_id,
                action_type,
                performed_by_id,
                old_state_json,
                new_state_json,
                audit_notes
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (
            "CAPA",
            request.capa_id,
            "CAPA_CLOSED",
            current_user["user_id"],
            __import__("json").dumps({
                "status": "PENDING_CLOSURE",
                "version": capa["version"]
            }),
            __import__("json").dumps({
                "status": "CLOSED",
                "version": capa["version"] + 1
            }),
            "Quality Manager approved CAPA closure."
        ))

        # 6. Record NCR audit log
        cursor.execute("""
            INSERT INTO audit_logs (
                record_type,
                record_id,
                action_type,
                performed_by_id,
                old_state_json,
                new_state_json,
                audit_notes
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (
            "NCR",
            ncr["ncr_id"],
            "NCR_CLOSED",
            current_user["user_id"],
            __import__("json").dumps({
                "status": ncr["status"],
                "version": ncr["version"]
            }),
            __import__("json").dumps({
                "status": "CLOSED",
                "version": ncr["version"] + 1
            }),
            "NCR closed following successful CAPA closure."
        ))

        connection.commit()

        return {
            "message": "CAPA and linked NCR closed successfully.",
            "capa_id": request.capa_id,
            "capa_status": "CLOSED",
            "ncr_id": ncr["ncr_id"],
            "ncr_number": ncr["ncr_number"],
            "ncr_status": "CLOSED",
            "approved_by": current_user["user_id"]
        }

    except HTTPException:
        if connection:
            connection.rollback()
        raise

    except Error:
        if connection:
            connection.rollback()

        logger.exception(
            "Error approving CAPA closure"
        )

        raise HTTPException(
            status_code=500,
            detail="Database error while approving CAPA closure."
        )

    finally:
        if cursor:
            cursor.close()

        if connection and connection.is_connected():
            connection.close()
