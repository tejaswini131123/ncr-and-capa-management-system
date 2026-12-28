import logging

from typing import Literal

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    status
)

from pydantic import BaseModel, Field

from mysql.connector import Error
from mysql.connector.errors import IntegrityError

from db import get_db_connection
from auth import require_roles


logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/mrb",
    tags=["MRB Management"]
)
# ---------------------------------------------
# MRB RECOMMENDATION REQUEST MODEL
# ---------------------------------------------

class MRBRecommendationRequest(BaseModel):

    ncr_id: int = Field(gt=0)

    functional_role: Literal[
        "ENGINEERING",
        "PRODUCTION",
        "PROCUREMENT",
        "QUALITY"
    ]

    recommendation: Literal[
        "USE_AS_IS",
        "REWORK",
        "SCRAP",
        "SUPPLIER_FAULT"
    ]

    technical_justification: str = Field(
        min_length=10,
        max_length=5000
    )
# ---------------------------------------------
# MRB DISPOSITION REQUEST MODEL
# ---------------------------------------------

class MRBDispositionRequest(BaseModel):

    ncr_id: int = Field(gt=0)

    disposition_decision: Literal[
        "USE_AS_IS",
        "REWORK",
        "SCRAP",
        "SUPPLIER_FAULT"
    ]

    technical_instructions: str | None = Field(
        default=None,
        max_length=5000
    )

    rework_assignee_id: int | None = Field(
        default=None,
        gt=0
    )

    scrap_code: str | None = Field(
        default=None,
        max_length=50
    )
# ---------------------------------------------
# GET PENDING MRB NCR LIST API
# ---------------------------------------------

@router.get("/pending")
def get_pending_mrb_ncrs(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),

    ncr_number: str | None = Query(
        default=None,
        max_length=50
    ),

    part_number: str | None = Query(
        default=None,
        max_length=100
    ),

    severity: str | None = Query(
        default=None,
        pattern="^(CRITICAL|MAJOR|MINOR)$"
    ),

    current_user: dict = Depends(
        require_roles(
            "MRB_MEMBER",
            "QUALITY_ENGINEER",
            "QUALITY_MANAGER"
        )
    )
):

    connection = None
    cursor = None

    try:

        user_id = current_user.get("user_id")

        if not user_id:
            raise HTTPException(
                status_code=401,
                detail="Invalid authenticated user."
            )

        # -------------------------------------
        # DATABASE CONNECTION
        # -------------------------------------

        connection = get_db_connection()

        if connection is None:
            raise HTTPException(
                status_code=503,
                detail="Database connection failed."
            )

        cursor = connection.cursor(
            buffered=True,
            dictionary=True
        )

        cursor.execute(
            "SET time_zone = '+00:00'"
        )

        # -------------------------------------
        # BUILD FILTER CONDITIONS
        # -------------------------------------

        conditions = [
            "n.status = 'PENDING_MRB'",
            "d.disposition_id IS NULL"
        ]

        parameters = []

        if ncr_number:
            conditions.append(
                "n.ncr_number LIKE %s"
            )
            parameters.append(
                f"%{ncr_number.strip()}%"
            )

        if part_number:
            conditions.append(
                "n.part_number = %s"
            )
            parameters.append(
                part_number.strip()
            )

        if severity:
            conditions.append(
                "n.severity = %s"
            )
            parameters.append(severity)

        where_clause = (
            " WHERE " + " AND ".join(conditions)
        )

        # -------------------------------------
        # COUNT PENDING NCR RECORDS
        # -------------------------------------

        count_query = """
            SELECT COUNT(*) AS total
            FROM ncrs n

            LEFT JOIN mrb_dispositions d
                ON d.ncr_id = n.ncr_id
                AND d.mrb_round = n.mrb_round
        """ + where_clause

        cursor.execute(
            count_query,
            tuple(parameters)
        )

        total_records = cursor.fetchone()["total"]

        # -------------------------------------
        # GET RECOMMENDATION COUNTS
        # -------------------------------------

        list_query = """
            SELECT
                n.ncr_id,
                n.ncr_number,

                n.part_number,
                n.part_description,
                n.part_criticality,

                n.active_lot,
                n.lot_quantity,
                n.affected_quantity,

                n.station_routing,
                n.shift,

                n.supplier_id,
                s.supplier_code,
                s.supplier_name,

                n.defect_category_id,
                dc.category_name AS defect_category,

                n.description,
                n.photos_json,

                n.severity,
                n.defect_score,
                n.repeat_flag,

                n.status,
                n.mrb_round,

                n.created_by_id,
                u.full_name AS created_by,

                COALESCE(
                    reviews.review_count,
                    0
                ) AS recommendations_submitted,

                n.created_at,
                n.updated_at

            FROM ncrs n

            LEFT JOIN suppliers s
                ON s.supplier_id = n.supplier_id

            LEFT JOIN defect_categories dc
                ON dc.category_id = n.defect_category_id

            LEFT JOIN users u
                ON u.user_id = n.created_by_id

            LEFT JOIN (
                SELECT
                    ncr_id,
                    mrb_round,
                    COUNT(*) AS review_count
                FROM mrb_reviews
                GROUP BY
                    ncr_id,
                    mrb_round
            ) reviews
                ON reviews.ncr_id = n.ncr_id
                AND reviews.mrb_round = n.mrb_round

            LEFT JOIN mrb_dispositions d
                ON d.ncr_id = n.ncr_id
                AND d.mrb_round = n.mrb_round

        """ + where_clause + """

            ORDER BY
                FIELD(
                    n.severity,
                    'CRITICAL',
                    'MAJOR',
                    'MINOR'
                ),
                n.created_at ASC

            LIMIT %s OFFSET %s
        """

        query_parameters = (
            parameters + [limit, offset]
        )

        cursor.execute(
            list_query,
            tuple(query_parameters)
        )

        records = cursor.fetchall()

        # -------------------------------------
        # SUCCESS RESPONSE
        # -------------------------------------

        return {
            "message": (
                "Pending MRB NCR records "
                "retrieved successfully."
            ),

            "logged_in_user": user_id,

            "role": (
                current_user.get("role_enum")
                or current_user.get("role")
            ),

            "total_records": total_records,

            "limit": limit,
            "offset": offset,

            "applied_filters": {
                "ncr_number": ncr_number,
                "part_number": part_number,
                "severity": severity
            },

            "records": records
        }

    except HTTPException:
        raise

    except Error:

        logger.exception(
            "Database error while retrieving pending MRB NCRs."
        )

        raise HTTPException(
            status_code=500,
            detail=(
                "Database error while retrieving "
                "pending MRB NCR records."
            )
        )

    finally:

        if cursor:
            cursor.close()

        if connection and connection.is_connected():
            connection.close()

# ---------------------------------------------
# POST MRB RECOMMENDATION API
# ---------------------------------------------

@router.post(
    "/recommendations",
    status_code=status.HTTP_201_CREATED
)
def submit_mrb_recommendation(
    request: MRBRecommendationRequest,
    current_user: dict = Depends(
        require_roles(
            "MRB_MEMBER",
            "QUALITY_ENGINEER"
        )
    )
):

    connection = None
    cursor = None

    try:
        user_id = current_user.get("user_id")

        if not user_id:
            raise HTTPException(
                status_code=401,
                detail="Invalid authenticated user."
            )

        connection = get_db_connection()

        if connection is None:
            raise HTTPException(
                status_code=503,
                detail="Database connection failed."
            )

        cursor = connection.cursor(
            buffered=True,
            dictionary=True
        )

        cursor.execute("SET time_zone = '+00:00'")

        connection.start_transaction()

        # -------------------------------------
        # VERIFY AUTHENTICATED USER
        # -------------------------------------

        cursor.execute(
            """
            SELECT
                user_id,
                role_enum,
                is_active
            FROM users
            WHERE user_id = %s
            """,
            (user_id,)
        )

        reviewer = cursor.fetchone()

        if not reviewer or not reviewer["is_active"]:
            raise HTTPException(
                status_code=401,
                detail="User account is inactive or unavailable."
            )

        if reviewer["role_enum"] not in (
            "MRB_MEMBER",
            "QUALITY_ENGINEER"
        ):
            raise HTTPException(
                status_code=403,
                detail="You cannot submit MRB recommendations."
            )

        # -------------------------------------
        # LOCK AND VERIFY NCR
        # -------------------------------------

        cursor.execute(
            """
            SELECT
                ncr_id,
                ncr_number,
                status,
                mrb_round
            FROM ncrs
            WHERE ncr_id = %s
            FOR UPDATE
            """,
            (request.ncr_id,)
        )

        ncr = cursor.fetchone()

        if not ncr:
            raise HTTPException(
                status_code=404,
                detail="NCR record not found."
            )

        if ncr["status"] != "PENDING_MRB":
            raise HTTPException(
                status_code=409,
                detail="This NCR is not awaiting MRB recommendations."
            )

        current_round = ncr["mrb_round"]

        # -------------------------------------
        # CHECK FINAL DISPOSITION
        # -------------------------------------

        cursor.execute(
            """
            SELECT disposition_id
            FROM mrb_dispositions
            WHERE ncr_id = %s
              AND mrb_round = %s
            """,
            (
                request.ncr_id,
                current_round
            )
        )

        disposition = cursor.fetchone()

        if disposition:
            raise HTTPException(
                status_code=409,
                detail="This NCR already has a final MRB disposition."
            )

        # -------------------------------------
        # CHECK EXISTING REVIEW
        # -------------------------------------

        cursor.execute(
            """
            SELECT review_id
            FROM mrb_reviews
            WHERE ncr_id = %s
              AND mrb_round = %s
              AND reviewer_id = %s
            """,
            (
                request.ncr_id,
                current_round,
                user_id
            )
        )

        existing_review = cursor.fetchone()

        if existing_review:
            raise HTTPException(
                status_code=409,
                detail="You have already submitted a recommendation for this NCR round."
            )

        # -------------------------------------
        # INSERT MRB RECOMMENDATION
        # -------------------------------------

        justification = (
            request.technical_justification.strip()
        )

        if len(justification) < 10:
            raise HTTPException(
                status_code=422,
                detail="Technical justification must contain at least 10 characters."
            )

        cursor.execute(
            """
            INSERT INTO mrb_reviews (
                ncr_id,
                mrb_round,
                reviewer_id,
                functional_role,
                recommendation,
                technical_justification
            )
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (
                request.ncr_id,
                current_round,
                user_id,
                request.functional_role,
                request.recommendation,
                justification
            )
        )

        review_id = cursor.lastrowid

        connection.commit()

        # -------------------------------------
        # SUCCESS RESPONSE
        # -------------------------------------

        return {
            "message": "MRB recommendation submitted successfully.",
            "review_id": review_id,
            "ncr_id": ncr["ncr_id"],
            "ncr_number": ncr["ncr_number"],
            "mrb_round": current_round,
            "reviewer_id": user_id,
            "functional_role": request.functional_role,
            "recommendation": request.recommendation,
            "technical_justification": justification,
            "status": "SUBMITTED"
        }

    except HTTPException:
        if connection and connection.is_connected():
            connection.rollback()
        raise

    except IntegrityError:
        if connection and connection.is_connected():
            connection.rollback()

        raise HTTPException(
            status_code=409,
            detail="A recommendation already exists for this reviewer and NCR round."
        )

    except Error:
        if connection and connection.is_connected():
            connection.rollback()

        logger.exception(
            "Database error while submitting MRB recommendation."
        )

        raise HTTPException(
            status_code=500,
            detail="Database error while submitting recommendation."
        )

    except Exception:
        if connection and connection.is_connected():
            connection.rollback()

        logger.exception(
            "Unexpected error while submitting MRB recommendation."
        )

        raise HTTPException(
            status_code=500,
            detail="Unexpected error while submitting recommendation."
        )

    finally:
        if cursor:
            cursor.close()

        if connection and connection.is_connected():
            connection.close()

# ---------------------------------------------
# GET MRB RECOMMENDATION HISTORY API
# ---------------------------------------------

@router.get("/{ncr_id}/recommendations")
def get_mrb_recommendation_history(
    ncr_id: int,
    current_user: dict = Depends(
        require_roles(
            "MRB_MEMBER",
            "QUALITY_ENGINEER",
            "QUALITY_MANAGER"
        )
    )
):

    connection = None
    cursor = None

    try:
        if ncr_id < 1:
            raise HTTPException(
                status_code=422,
                detail="Invalid NCR ID."
            )

        connection = get_db_connection()

        if connection is None:
            raise HTTPException(
                status_code=503,
                detail="Database connection failed."
            )

        cursor = connection.cursor(
            buffered=True,
            dictionary=True
        )

        cursor.execute("SET time_zone = '+00:00'")

        # Verify NCR exists
        cursor.execute(
            """
            SELECT
                ncr_id,
                ncr_number,
                status,
                mrb_round
            FROM ncrs
            WHERE ncr_id = %s
            """,
            (ncr_id,)
        )

        ncr = cursor.fetchone()

        if not ncr:
            raise HTTPException(
                status_code=404,
                detail="NCR record not found."
            )

        # Retrieve all recommendations
        cursor.execute(
            """
            SELECT
                r.review_id,
                r.ncr_id,
                r.mrb_round,
                r.reviewer_id,
                u.full_name AS reviewer_name,
                r.functional_role,
                r.recommendation,
                r.technical_justification,
                r.created_at

            FROM mrb_reviews r

            INNER JOIN users u
                ON u.user_id = r.reviewer_id

            WHERE r.ncr_id = %s

            ORDER BY
                r.mrb_round ASC,
                r.created_at ASC,
                r.review_id ASC
            """,
            (ncr_id,)
        )

        recommendations = cursor.fetchall()

        return {
            "message": (
                "MRB recommendation history "
                "retrieved successfully."
            ),

            "ncr_id": ncr["ncr_id"],
            "ncr_number": ncr["ncr_number"],
            "ncr_status": ncr["status"],
            "current_mrb_round": ncr["mrb_round"],

            "total_recommendations": len(
                recommendations
            ),

            "recommendations": recommendations
        }

    except HTTPException:
        raise

    except Error:
        logger.exception(
            "Database error retrieving MRB history."
        )

        raise HTTPException(
            status_code=500,
            detail="Database error retrieving MRB history."
        )

    finally:
        if cursor:
            cursor.close()

        if connection and connection.is_connected():
            connection.close()

# ---------------------------------------------
# POST MRB FINAL DISPOSITION API
# ---------------------------------------------

@router.post(
    "/dispositions",
    status_code=status.HTTP_201_CREATED
)
def finalize_mrb_disposition(
    request: MRBDispositionRequest,
    current_user: dict = Depends(
        require_roles("QUALITY_ENGINEER")
    )
):

    connection = None
    cursor = None

    try:

        user_id = current_user.get("user_id")

        if not user_id:
            raise HTTPException(
                status_code=401,
                detail="Invalid authenticated user."
            )

        # -------------------------------------
        # DATABASE CONNECTION
        # -------------------------------------

        connection = get_db_connection()

        if connection is None:
            raise HTTPException(
                status_code=503,
                detail="Database connection failed."
            )

        cursor = connection.cursor(
            buffered=True,
            dictionary=True
        )

        cursor.execute("SET time_zone = '+00:00'")
        connection.start_transaction()

        # -------------------------------------
        # VERIFY MRB CHAIR PERMISSION
        # -------------------------------------

        cursor.execute(
            """
            SELECT
                user_id,
                full_name,
                role_enum,
                is_mrb_chair,
                is_active
            FROM users
            WHERE user_id = %s
            FOR UPDATE
            """,
            (user_id,)
        )

        chair = cursor.fetchone()

        if not chair or not chair["is_active"]:
            raise HTTPException(
                status_code=401,
                detail="User account is inactive."
            )

        if (
            chair["role_enum"] != "QUALITY_ENGINEER"
            or not chair["is_mrb_chair"]
        ):
            raise HTTPException(
                status_code=403,
                detail="Only an authorized MRB Chair can finalize dispositions."
            )

        # -------------------------------------
        # VERIFY NCR AND LOCK RECORD
        # -------------------------------------

        cursor.execute(
            """
            SELECT
                n.ncr_id,
                n.ncr_number,
                n.status,
                n.mrb_round,
                n.severity,
                n.supplier_id,
                n.affected_quantity,
                n.version,
                p.unit_cost

            FROM ncrs n

            INNER JOIN parts p
                ON p.part_number = n.part_number

            WHERE n.ncr_id = %s
            FOR UPDATE
            """,
            (request.ncr_id,)
        )

        ncr = cursor.fetchone()

        if not ncr:
            raise HTTPException(
                status_code=404,
                detail="NCR record not found."
            )

        if ncr["status"] != "PENDING_MRB":
            raise HTTPException(
                status_code=409,
                detail="This NCR is not awaiting MRB disposition."
            )

        current_round = ncr["mrb_round"]

        # -------------------------------------
        # CHECK EXISTING DISPOSITION
        # -------------------------------------

        cursor.execute(
            """
            SELECT disposition_id
            FROM mrb_dispositions
            WHERE ncr_id = %s
              AND mrb_round = %s
            """,
            (request.ncr_id, current_round)
        )

        existing = cursor.fetchone()

        if existing:
            raise HTTPException(
                status_code=409,
                detail="A final disposition already exists for this NCR round."
            )

        # -------------------------------------
        # COUNT RECOMMENDATIONS
        # -------------------------------------

        cursor.execute(
            """
            SELECT COUNT(*) AS total
            FROM mrb_reviews
            WHERE ncr_id = %s
              AND mrb_round = %s
            """,
            (request.ncr_id, current_round)
        )

        recommendation_count = cursor.fetchone()["total"]

        # -------------------------------------
        # VALIDATE DECISION DETAILS
        # -------------------------------------

        decision = request.disposition_decision

        instructions = (
            request.technical_instructions.strip()
            if request.technical_instructions
            else None
        )

        scrap_code = (
            request.scrap_code.strip()
            if request.scrap_code
            else None
        )

        rework_assignee_id = None

        if decision == "REWORK":

            if not instructions:
                raise HTTPException(
                    status_code=422,
                    detail="Technical instructions are required for Rework."
                )

            if not request.rework_assignee_id:
                raise HTTPException(
                    status_code=422,
                    detail="A Rework assignee is required."
                )

            # Verify assigned Production Operator
            cursor.execute(
                """
                SELECT user_id
                FROM users
                WHERE user_id = %s
                  AND role_enum = 'OPERATOR'
                  AND is_active = 1
                """,
                (request.rework_assignee_id,)
            )

            assignee = cursor.fetchone()

            if not assignee:
                raise HTTPException(
                    status_code=404,
                    detail="Active Operator assignee not found."
                )

            rework_assignee_id = assignee["user_id"]

        if decision == "SCRAP":

            if not scrap_code:
                raise HTTPException(
                    status_code=422,
                    detail="Scrap code is required for Scrap disposition."
                )

        # -------------------------------------
        # MAP DECISION TO NEXT NCR STATUS
        # -------------------------------------

        requires_qm_approval = False
        scar_id = None

        if decision == "USE_AS_IS":

            if ncr["severity"] == "CRITICAL":

                next_status = "PENDING_QM_APPROVAL"
                requires_qm_approval = True

            else:

                next_status = "CAPA_DECISION"

        elif decision == "REWORK":

            next_status = "REWORK_IN_PROGRESS"

        elif decision == "SCRAP":

            next_status = "CAPA_DECISION"

        elif decision == "SUPPLIER_FAULT":

            next_status = "SCAR_ISSUED"

            if not ncr["supplier_id"]:
                raise HTTPException(
                    status_code=409,
                    detail="A supplier must be assigned before Supplier Fault disposition."
                )

        # -------------------------------------
        # INSERT FINAL DISPOSITION
        # -------------------------------------

        cursor.execute(
            """
            INSERT INTO mrb_dispositions (
                ncr_id,
                mrb_round,
                chair_id,
                disposition_decision,
                technical_instructions,
                rework_assignee_id,
                scrap_code,
                unit_cost,
                affected_quantity_cache,
                requires_qm_approval
            )
            VALUES (
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s
            )
            """,
            (
                ncr["ncr_id"],
                current_round,
                user_id,
                decision,
                instructions,
                rework_assignee_id,
                scrap_code,
                ncr["unit_cost"],
                ncr["affected_quantity"],
                requires_qm_approval
            )
        )

        disposition_id = cursor.lastrowid

        # -------------------------------------
        # CREATE SCAR FOR SUPPLIER FAULT
        # -------------------------------------

        if decision == "SUPPLIER_FAULT":

            cursor.execute(
                """
                INSERT INTO scars (
                    ncr_id,
                    supplier_id
                )
                VALUES (%s, %s)
                """,
                (
                    ncr["ncr_id"],
                    ncr["supplier_id"]
                )
            )

            scar_id = cursor.lastrowid

        # -------------------------------------
        # UPDATE NCR WORKFLOW STATUS
        # -------------------------------------

        cursor.execute(
            """
            UPDATE ncrs
            SET
                status = %s,
                version = version + 1
            WHERE ncr_id = %s
            """,
            (
                next_status,
                ncr["ncr_id"]
            )
        )

        # -------------------------------------
        # GET GENERATED COPQ AMOUNT
        # -------------------------------------

        cursor.execute(
            """
            SELECT copq_amount
            FROM mrb_dispositions
            WHERE disposition_id = %s
            """,
            (disposition_id,)
        )

        disposition = cursor.fetchone()

        copq_amount = (
            str(disposition["copq_amount"])
            if disposition["copq_amount"] is not None
            else "0.00"
        )

        connection.commit()

        # -------------------------------------
        # SUCCESS RESPONSE
        # -------------------------------------

        return {
            "message": "MRB disposition finalized successfully.",
            "disposition_id": disposition_id,
            "ncr_id": ncr["ncr_id"],
            "ncr_number": ncr["ncr_number"],
            "mrb_round": current_round,
            "chair_id": user_id,
            "chair_name": chair["full_name"],
            "disposition_decision": decision,
            "recommendations_submitted": recommendation_count,
            "rework_assignee_id": rework_assignee_id,
            "requires_qm_approval": requires_qm_approval,
            "next_status": next_status,
            "scar_id": scar_id,
            "copq_amount": copq_amount
        }

    except HTTPException:

        if connection and connection.is_connected():
            connection.rollback()

        raise

    except IntegrityError:

        if connection and connection.is_connected():
            connection.rollback()

        raise HTTPException(
            status_code=409,
            detail="A conflicting MRB disposition was detected."
        )

    except Error:

        if connection and connection.is_connected():
            connection.rollback()

        logger.exception(
            "Database error while finalizing MRB disposition."
        )

        raise HTTPException(
            status_code=500,
            detail="Database error while finalizing disposition."
        )

    except Exception:

        if connection and connection.is_connected():
            connection.rollback()

        logger.exception(
            "Unexpected error while finalizing MRB disposition."
        )

        raise HTTPException(
            status_code=500,
            detail="Unexpected error while finalizing disposition."
        )

    finally:

        if cursor:
            cursor.close()

        if connection and connection.is_connected():
            connection.close()

# ---------------------------------------------
# REWORK INSPECTION REQUEST MODEL
# ---------------------------------------------

class ReworkInspectionRequest(BaseModel):

    rework_id: int = Field(gt=0)

    inspection_result: Literal[
        "PASS",
        "FAIL"
    ]

    inspection_notes: str = Field(
        min_length=10,
        max_length=5000
    )


# ---------------------------------------------
# GET PENDING REWORK INSPECTIONS API
# ---------------------------------------------

@router.get("/rework/pending-inspections")
def get_pending_rework_inspections(
    current_user: dict = Depends(
        require_roles(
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

        cursor = connection.cursor(
            buffered=True,
            dictionary=True
        )

        cursor.execute("SET time_zone = '+00:00'")

        cursor.execute(
            """
            SELECT
                re.rework_id,
                re.ncr_id,
                n.ncr_number,
                n.part_number,
                n.part_description,

                re.disposition_id,
                re.operator_id,
                u.full_name AS operator_name,

                re.labor_hours,
                re.rework_loop_count,
                re.execution_notes,
                re.executed_at

            FROM rework_executions re

            INNER JOIN ncrs n
                ON n.ncr_id = re.ncr_id

            INNER JOIN users u
                ON u.user_id = re.operator_id

            WHERE re.reinspection_result IS NULL
              AND n.status = 'REWORK_IN_PROGRESS'

            ORDER BY re.executed_at ASC
            """
        )

        records = cursor.fetchall()

        return {
            "message": (
                "Pending rework inspections "
                "retrieved successfully."
            ),

            "total": len(records),

            "inspections": records
        }

    except HTTPException:
        raise

    except Error:

        logger.exception(
            "Database error retrieving pending rework inspections."
        )

        raise HTTPException(
            status_code=500,
            detail="Unable to retrieve pending inspections."
        )

    except Exception:

        logger.exception(
            "Unexpected error retrieving pending inspections."
        )

        raise HTTPException(
            status_code=500,
            detail="Unexpected error retrieving pending inspections."
        )

    finally:

        if cursor:
            cursor.close()

        if connection and connection.is_connected():
            connection.close()


# ---------------------------------------------
# POST QUALITY ENGINEER REWORK INSPECTION API
# ---------------------------------------------

@router.post("/rework/inspect")
def inspect_rework(
    request: ReworkInspectionRequest,

    current_user: dict = Depends(
        require_roles("QUALITY_ENGINEER")
    )
):

    connection = None
    cursor = None

    try:

        user_id = current_user.get("user_id")

        if not user_id:
            raise HTTPException(
                status_code=401,
                detail="Invalid authenticated user."
            )

        connection = get_db_connection()

        if connection is None:
            raise HTTPException(
                status_code=503,
                detail="Database connection failed."
            )

        cursor = connection.cursor(
            buffered=True,
            dictionary=True
        )

        cursor.execute("SET time_zone = '+00:00'")

        connection.start_transaction()

        # -------------------------------------
        # 1. LOCK AND VERIFY REWORK RECORD
        # -------------------------------------

        cursor.execute(
            """
            SELECT
                re.rework_id,
                re.ncr_id,
                re.reinspection_result,
                re.rework_loop_count,

                n.ncr_number,
                n.status,
                n.version

            FROM rework_executions re

            INNER JOIN ncrs n
                ON n.ncr_id = re.ncr_id

            WHERE re.rework_id = %s

            FOR UPDATE
            """,
            (request.rework_id,)
        )

        rework = cursor.fetchone()

        if not rework:
            raise HTTPException(
                status_code=404,
                detail="Rework execution not found."
            )

        if rework["reinspection_result"] is not None:
            raise HTTPException(
                status_code=409,
                detail="This rework has already been inspected."
            )

        if rework["status"] != "REWORK_IN_PROGRESS":
            raise HTTPException(
                status_code=409,
                detail="NCR is not awaiting rework inspection."
            )

        # -------------------------------------
        # 2. SAVE QUALITY INSPECTION RESULT
        # -------------------------------------

        inspection_notes = request.inspection_notes.strip()

        if len(inspection_notes) < 10:
            raise HTTPException(
                status_code=422,
                detail="Inspection notes must contain at least 10 characters."
            )

        cursor.execute(
            """
            UPDATE rework_executions

            SET
                reinspection_result = %s,

                execution_notes = CONCAT(
                    COALESCE(execution_notes, ''),
                    '\\n\\nQuality Inspection: ',
                    %s
                )

            WHERE rework_id = %s
              AND reinspection_result IS NULL
            """,
            (
                request.inspection_result,
                inspection_notes,
                request.rework_id
            )
        )

        if cursor.rowcount != 1:
            raise HTTPException(
                status_code=409,
                detail="Inspection was already submitted."
            )

        # -------------------------------------
        # 3. DETERMINE NEXT NCR STATUS
        # -------------------------------------

        if request.inspection_result == "PASS":

            next_status = "CAPA_DECISION"

        else:

            next_status = "REWORK_IN_PROGRESS"

        # -------------------------------------
        # 4. UPDATE NCR WORKFLOW
        # -------------------------------------

        cursor.execute(
            """
            UPDATE ncrs

            SET
                status = %s,
                version = version + 1

            WHERE ncr_id = %s
              AND version = %s
            """,
            (
                next_status,
                rework["ncr_id"],
                rework["version"]
            )
        )

        if cursor.rowcount != 1:
            raise HTTPException(
                status_code=409,
                detail="NCR was modified by another process. Please retry."
            )

        # -------------------------------------
        # 5. COMMIT TRANSACTION
        # -------------------------------------

        connection.commit()

        return {
            "message": (
                "Rework inspection completed successfully."
            ),

            "rework_id": request.rework_id,

            "ncr_id": rework["ncr_id"],

            "ncr_number": rework["ncr_number"],

            "rework_loop_count": rework["rework_loop_count"],

            "inspection_result": request.inspection_result,

            "inspection_notes": inspection_notes,

            "inspected_by": user_id,

            "next_status": next_status
        }

    except HTTPException:

        if connection and connection.is_connected():
            connection.rollback()

        raise

    except Error:

        if connection and connection.is_connected():
            connection.rollback()

        logger.exception(
            "Database error during rework inspection."
        )

        raise HTTPException(
            status_code=500,
            detail="Database error during rework inspection."
        )

    except Exception:

        if connection and connection.is_connected():
            connection.rollback()

        logger.exception(
            "Unexpected error during rework inspection."
        )

        raise HTTPException(
            status_code=500,
            detail="Unable to complete rework inspection."
        )

    finally:

        if cursor:
            cursor.close()

        if connection and connection.is_connected():
            connection.close()
