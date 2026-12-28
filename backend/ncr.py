
import json
import logging
import re

from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status, Query, Path
from pydantic import BaseModel, Field
from mysql.connector import Error
from mysql.connector.errors import IntegrityError

from db import get_db_connection
from auth import require_roles


logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/ncrs",
    tags=["NCR Management"]
)


# ---------------------------------------------
# NCR REQUEST MODEL
# ---------------------------------------------

class NCRCreateRequest(BaseModel):

    part_number: str = Field(
        min_length=1,
        max_length=100
    )

    affected_quantity: int = Field(
        gt=0
    )

    station_routing: str = Field(
        min_length=1,
        max_length=100
    )

    defect_category_id: int = Field(
        gt=0
    )

    description: str = Field(
        min_length=10,
        max_length=10000
    )

    photos: list[str] | None = Field(
        default=None,
        max_length=3
    )

    client_request_id: UUID


# ---------------------------------------------
# DEFECT CLASSIFICATION - RULES V1
# ---------------------------------------------

def calculate_defect_classification(
    base_weight: int,
    criticality: str,
    affected_quantity: int,
    lot_quantity: int,
    description: str
):

    score = int(base_weight)

    # Part criticality points
    if criticality == "SAFETY_CRITICAL":
        score += 25

    elif criticality == "IMPORTANT":
        score += 10

    # Affected lot proportion
    affected_percentage = (
        affected_quantity / lot_quantity
    )

    if affected_percentage > 0.25:
        score += 25

    elif affected_percentage > 0.10:
        score += 15

    # Safety-related keywords
    safety_keywords = (
        "crack",
        "leak",
        "fire",
        "failure"
    )

    description_lower = description.lower()

    if any(
        re.search(
            rf"\b{re.escape(keyword)}\b",
            description_lower
        )
        for keyword in safety_keywords
    ):
        score += 30

    # Maximum score is 100
    score = min(score, 100)

    # Severity classification
    if score >= 70:
        severity = "CRITICAL"

    elif score >= 40:
        severity = "MAJOR"

    else:
        severity = "MINOR"

    return score, severity


# ---------------------------------------------
# REPEAT NCR DETECTION - 90 DAY WINDOW
# ---------------------------------------------

REPEAT_LOOKBACK_DAYS = 90

# The project notes define the four similarity weights but do not specify
# the score at which one historical NCR counts as a match. This provisional
# cutoff of 70 requires both the same part (40) and defect category (30).
# Confirm this business threshold with Quality before production use.
REPEAT_MATCH_THRESHOLD = 70


def calculate_repeat_similarity(
    new_part_number: str,
    new_defect_category_id: int,
    new_supplier_id: int | None,
    new_active_lot: str,
    prior_ncr: dict
):
    """Return the weighted similarity score and the matched factors."""

    score = 0
    matched_factors = []

    if prior_ncr["part_number"] == new_part_number:
        score += 40
        matched_factors.append("part_number")

    if prior_ncr["defect_category_id"] == new_defect_category_id:
        score += 30
        matched_factors.append("defect_category")

    # NULL supplier IDs mean that supplier information is unknown,
    # so two NULL values are not treated as a positive supplier match.
    if (
        new_supplier_id is not None
        and prior_ncr["supplier_id"] is not None
        and prior_ncr["supplier_id"] == new_supplier_id
    ):
        score += 15
        matched_factors.append("supplier")

    if (
        new_active_lot
        and prior_ncr["active_lot"]
        and prior_ncr["active_lot"] == new_active_lot
    ):
        score += 15
        matched_factors.append("active_lot")

    return score, matched_factors


# ---------------------------------------------
# CREATE NCR API
# ---------------------------------------------

@router.post(
    "",
    status_code=status.HTTP_201_CREATED
)
def create_ncr(
    request: NCRCreateRequest,
    current_user: dict = Depends(
        require_roles(
            "OPERATOR",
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

        part_number = request.part_number.strip()
        station_routing = request.station_routing.strip()
        description = request.description.strip()

        if not part_number:
            raise HTTPException(
                status_code=422,
                detail="Part number cannot be empty."
            )

        if not station_routing:
            raise HTTPException(
                status_code=422,
                detail="Station routing cannot be empty."
            )

        if len(description) < 10:
            raise HTTPException(
                status_code=422,
                detail="Description must contain at least 10 characters."
            )

        photos = request.photos

        if photos is not None:
            if any(
                not isinstance(photo, str)
                or not photo.strip()
                or len(photo) > 1000
                for photo in photos
            ):
                raise HTTPException(
                    status_code=422,
                    detail="Each photo reference must be a non-empty string of at most 1000 characters."
                )

        # Connect to database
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

        # The database schema stores timestamps in UTC
        cursor.execute(
            "SET time_zone = '+00:00'"
        )

        connection.start_transaction()

        # -------------------------------------
        # VERIFY CURRENT USER
        # -------------------------------------

        cursor.execute(
            """
            SELECT
                user_id,
                role_enum,
                shift,
                is_active
            FROM users
            WHERE user_id = %s
            """,
            (user_id,)
        )

        creator = cursor.fetchone()

        if not creator or not creator["is_active"]:
            raise HTTPException(
                status_code=401,
                detail="User account is inactive or unavailable."
            )

        if creator["role_enum"] not in (
            "OPERATOR",
            "QUALITY_ENGINEER"
        ):
            raise HTTPException(
                status_code=403,
                detail="You are not allowed to create NCR records."
            )

        # -------------------------------------
        # IDEMPOTENCY CHECK
        # Prevent duplicate submission retries
        # -------------------------------------

        client_request_id = (
            str(request.client_request_id)
            if request.client_request_id
            else None
        )

        if client_request_id:

            cursor.execute(
                """
                SELECT
                    ncr_id,
                    ncr_number,
                    status,
                    severity,
                    defect_score,
                    repeat_flag,
                    created_by_id
                FROM ncrs
                WHERE client_request_id = %s
                """,
                (client_request_id,)
            )

            existing = cursor.fetchone()

            if existing:

                if existing["created_by_id"] != user_id:
                    raise HTTPException(
                        status_code=409,
                        detail="This request ID is already associated with another user."
                    )

                connection.commit()

                return {
                    "message": "This NCR was already submitted.",
                    "ncr_id": existing["ncr_id"],
                    "ncr_number": existing["ncr_number"],
                    "status": existing["status"],
                    "severity": existing["severity"],
                    "defect_score": existing["defect_score"],
                    "repeat_flag": bool(existing["repeat_flag"]),
                    "already_created": True
                }

        # -------------------------------------
        # GET PART INFORMATION
        # -------------------------------------

        cursor.execute(
            """
            SELECT
                part_number,
                part_description,
                criticality,
                active_lot,
                active_lot_quantity,
                supplier_id
            FROM parts
            WHERE part_number = %s
              AND is_active = 1
            """,
            (part_number,)
        )

        part = cursor.fetchone()

        if not part:
            raise HTTPException(
                status_code=404,
                detail="Part not found or inactive."
            )

        if (
            not part["active_lot"]
            or not part["active_lot_quantity"]
            or part["active_lot_quantity"] <= 0
        ):
            raise HTTPException(
                status_code=422,
                detail="The selected part does not have a valid active lot."
            )

        lot_quantity = int(
            part["active_lot_quantity"]
        )

        if request.affected_quantity > lot_quantity:
            raise HTTPException(
                status_code=422,
                detail="Affected quantity cannot exceed lot quantity."
            )

        # -------------------------------------
        # GET DEFECT CATEGORY
        # -------------------------------------

        cursor.execute(
            """
            SELECT
                category_id,
                category_name,
                base_weight
            FROM defect_categories
            WHERE category_id = %s
              AND is_active = 1
            """,
            (request.defect_category_id,)
        )

        category = cursor.fetchone()

        if not category:
            raise HTTPException(
                status_code=404,
                detail="Defect category not found or inactive."
            )

        # -------------------------------------
        # AUTOMATIC DEFECT CLASSIFICATION
        # -------------------------------------

        defect_score, severity = (
            calculate_defect_classification(
                base_weight=category["base_weight"],
                criticality=part["criticality"],
                affected_quantity=request.affected_quantity,
                lot_quantity=lot_quantity,
                description=description
            )
        )

        # -------------------------------------
        # CHECK DUPLICATE WARNING
        # Same part + lot + defect category
        # within the last 24 hours
        # -------------------------------------

        cursor.execute(
            """
            SELECT ncr_number
            FROM ncrs
            WHERE part_number = %s
              AND active_lot = %s
              AND defect_category_id = %s
              AND created_at >=
                  UTC_TIMESTAMP(3) - INTERVAL 24 HOUR
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (
                part["part_number"],
                part["active_lot"],
                category["category_id"]
            )
        )

        duplicate_record = cursor.fetchone()

        # -------------------------------------
        # 90-DAY REPEAT DEFECT DETECTION
        # -------------------------------------
        # Compare this proposed NCR with historical NCRs from the last
        # 90 days using the project weights: part 40, category 30,
        # supplier 15, and active lot 15.

        cursor.execute(
            """
            SELECT
                ncr_id,
                ncr_number,
                part_number,
                defect_category_id,
                supplier_id,
                active_lot
            FROM ncrs
            WHERE created_at >=
                UTC_TIMESTAMP(3) - INTERVAL %s DAY
            ORDER BY created_at DESC
            """,
            (REPEAT_LOOKBACK_DAYS,)
        )

        prior_ncrs = cursor.fetchall()
        repeat_matches = []

        for prior_ncr in prior_ncrs:
            similarity_score, matched_factors = (
                calculate_repeat_similarity(
                    new_part_number=part["part_number"],
                    new_defect_category_id=category["category_id"],
                    new_supplier_id=part["supplier_id"],
                    new_active_lot=part["active_lot"],
                    prior_ncr=prior_ncr
                )
            )

            if similarity_score >= REPEAT_MATCH_THRESHOLD:
                repeat_matches.append({
                    "ncr_id": prior_ncr["ncr_id"],
                    "ncr_number": prior_ncr["ncr_number"],
                    "similarity_score": similarity_score,
                    "matched_factors": matched_factors
                })

        repeat_match_count = len(repeat_matches)
        repeat_flag = repeat_match_count >= 2

        # -------------------------------------
        # GENERATE DAILY NCR NUMBER
        # Format: NCR-YYYYMMDD-XXXX
        # -------------------------------------

        today = datetime.now(
            timezone.utc
        ).date()

        # Create the daily sequence row if needed
        cursor.execute(
            """
            INSERT IGNORE INTO ncr_number_sequences (
                seq_date,
                last_sequence_value
            )
            VALUES (%s, 0)
            """,
            (today,)
        )

        # Lock the sequence row to prevent
        # simultaneous requests generating
        # the same NCR number
        cursor.execute(
            """
            SELECT last_sequence_value
            FROM ncr_number_sequences
            WHERE seq_date = %s
            FOR UPDATE
            """,
            (today,)
        )

        sequence_row = cursor.fetchone()

        if not sequence_row:
            raise HTTPException(
                status_code=500,
                detail="Unable to generate NCR number."
            )

        sequence_number = (
            int(sequence_row["last_sequence_value"]) + 1
        )

        cursor.execute(
            """
            UPDATE ncr_number_sequences
            SET last_sequence_value = %s
            WHERE seq_date = %s
            """,
            (sequence_number, today)
        )

        ncr_number = (
            f"NCR-{today.strftime('%Y%m%d')}-"
            f"{sequence_number:04d}"
        )

        # -------------------------------------
        # INSERT NCR RECORD
        # -------------------------------------

        photos_json = (
            json.dumps(photos)
            if photos
            else None
        )

        cursor.execute(
            """
            INSERT INTO ncrs (
                ncr_number,
                client_request_id,
                part_number,
                part_description,
                part_criticality,
                active_lot,
                lot_quantity,
                affected_quantity,
                station_routing,
                shift,
                supplier_id,
                defect_category_id,
                description,
                photos_json,
                severity,
                defect_score,
                repeat_flag,
                created_by_id
            )
            VALUES (
                %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s
            )
            """,
            (
                ncr_number,
                client_request_id,
                part["part_number"],
                part["part_description"],
                part["criticality"],
                part["active_lot"],
                lot_quantity,
                request.affected_quantity,
                station_routing,
                creator["shift"],
                part["supplier_id"],
                category["category_id"],
                description,
                photos_json,
                severity,
                defect_score,
                repeat_flag,
                user_id
            )
        )

        ncr_id = cursor.lastrowid

        connection.commit()

        # -------------------------------------
        # SUCCESS RESPONSE
        # -------------------------------------

        return {
            "message": "NCR created successfully.",
            "ncr_id": ncr_id,
            "ncr_number": ncr_number,
            "part_number": part["part_number"],
            "part_description": part["part_description"],
            "defect_category": category["category_name"],
            "affected_quantity": request.affected_quantity,
            "lot_quantity": lot_quantity,
            "severity": severity,
            "defect_score": defect_score,
            "repeat_flag": repeat_flag,
            "repeat_match_count": repeat_match_count,
            "repeat_lookback_days": REPEAT_LOOKBACK_DAYS,
            "repeat_match_threshold": REPEAT_MATCH_THRESHOLD,
            "matching_prior_ncrs": repeat_matches,
            "status": "PENDING_MRB",
            "duplicate_warning": (
                duplicate_record is not None
            ),
            "possible_duplicate_ncr": (
                duplicate_record["ncr_number"]
                if duplicate_record
                else None
            )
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
            detail="A duplicate or conflicting NCR record was detected."
        )

    except Error:

        if connection and connection.is_connected():
            connection.rollback()

        logger.exception(
            "Database error while creating NCR."
        )

        raise HTTPException(
            status_code=500,
            detail="A database error occurred while creating the NCR."
        )

    except Exception:

        if connection and connection.is_connected():
            connection.rollback()

        logger.exception(
            "Unexpected error while creating NCR."
        )

        raise HTTPException(
            status_code=500,
            detail="An unexpected error occurred while creating the NCR."
        )

    finally:

        if cursor:
            cursor.close()

        if connection and connection.is_connected():
            connection.close()

# ---------------------------------------------
# GET NCR LIST API WITH SEARCH AND FILTERS
# ---------------------------------------------

@router.get("")
def get_ncr_list(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    ncr_number: str | None = Query(
        default=None,
        min_length=1,
        max_length=50
    ),
    part_number: str | None = Query(
        default=None,
        min_length=1,
        max_length=100
    ),
    severity: str | None = Query(
        default=None,
        pattern="^(CRITICAL|MAJOR|MINOR)$"
    ),
    status: str | None = Query(
        default=None,
        pattern=(
            "^(PENDING_MRB|REWORK_IN_PROGRESS|SCAR_ISSUED|"
            "PENDING_QM_APPROVAL|CAPA_DECISION|CAPA_IN_PROGRESS|"
            "AWAITING_CLOSURE_APPROVAL|CONTAINMENT_FAILED|CLOSED)$"
        )
    ),
    current_user: dict = Depends(
        require_roles(
            "OPERATOR",
            "QUALITY_ENGINEER",
            "MRB_MEMBER",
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

        # The database stores DATETIME values in UTC.
        cursor.execute("SET time_zone = '+00:00'")

        # -------------------------------------
        # VERIFY CURRENT USER
        # -------------------------------------

        cursor.execute(
            """
            SELECT
                user_id,
                role_enum,
                shift,
                is_active
            FROM users
            WHERE user_id = %s
            """,
            (user_id,)
        )

        user = cursor.fetchone()

        if not user or not user["is_active"]:
            raise HTTPException(
                status_code=401,
                detail="User account is inactive or unavailable."
            )

        role = user["role_enum"]
        operator_shift = None

        # -------------------------------------
        # BUILD FILTERS
        # -------------------------------------

        conditions = []
        parameters = []

        # Operators can view records from their own shift only.
        if role == "OPERATOR":
            operator_shift = user["shift"]

            if not operator_shift:
                raise HTTPException(
                    status_code=403,
                    detail="Your Operator shift is not configured."
                )

            conditions.append("n.shift = %s")
            parameters.append(operator_shift)

        # Search by partial or complete NCR number.
        if ncr_number is not None:
            search_ncr_number = ncr_number.strip()

            if not search_ncr_number:
                raise HTTPException(
                    status_code=422,
                    detail="NCR number search cannot be empty."
                )

            conditions.append("n.ncr_number LIKE %s")
            parameters.append(f"%{search_ncr_number}%")

        # Filter by exact part number.
        if part_number is not None:
            search_part_number = part_number.strip()

            if not search_part_number:
                raise HTTPException(
                    status_code=422,
                    detail="Part number filter cannot be empty."
                )

            conditions.append("n.part_number = %s")
            parameters.append(search_part_number)

        # Filter by severity.
        if severity is not None:
            conditions.append("n.severity = %s")
            parameters.append(severity)

        # Filter by workflow status.
        if status is not None:
            conditions.append("n.status = %s")
            parameters.append(status)

        where_clause = ""
        if conditions:
            where_clause = " WHERE " + " AND ".join(conditions)

        # -------------------------------------
        # COUNT MATCHING RECORDS
        # -------------------------------------

        count_query = (
            "SELECT COUNT(*) AS total "
            "FROM ncrs n" + where_clause
        )

        cursor.execute(
            count_query,
            tuple(parameters)
        )

        total = cursor.fetchone()["total"]

        # -------------------------------------
        # FETCH MATCHING NCR RECORDS
        # -------------------------------------

        list_query = """
            SELECT
                n.ncr_id,
                n.ncr_number,
                n.part_number,
                n.part_description,
                n.active_lot,
                n.lot_quantity,
                n.affected_quantity,
                n.station_routing,
                n.defect_category_id,
                dc.category_name AS defect_category,
                n.description,
                n.severity,
                n.defect_score,
                n.repeat_flag,
                n.status,
                n.shift,
                n.created_by_id,
                u.full_name AS created_by,
                n.created_at,
                n.updated_at
            FROM ncrs n
            LEFT JOIN defect_categories dc
                ON n.defect_category_id = dc.category_id
            LEFT JOIN users u
                ON n.created_by_id = u.user_id
        """ + where_clause + """
            ORDER BY n.created_at DESC, n.ncr_id DESC
            LIMIT %s OFFSET %s
        """

        query_parameters = parameters + [limit, offset]

        cursor.execute(
            list_query,
            tuple(query_parameters)
        )

        records = cursor.fetchall()

        # -------------------------------------
        # SUCCESS RESPONSE
        # -------------------------------------

        return {
            "message": "NCR records retrieved successfully.",
            "logged_in_user": user["user_id"],
            "role": role,
            "operator_shift": operator_shift,
            "total_records": total,
            "limit": limit,
            "offset": offset,
            "applied_filters": {
                "ncr_number": ncr_number,
                "part_number": part_number,
                "severity": severity,
                "status": status
            },
            "records": records
        }

    except HTTPException:
        raise

    except Error:
        logger.exception(
            "Database error while retrieving NCR records."
        )

        raise HTTPException(
            status_code=500,
            detail="Database error while retrieving NCR records."
        )

    finally:
        if cursor:
            cursor.close()

        if connection and connection.is_connected():
            connection.close()

# ---------------------------------------------
# GET SINGLE NCR DETAILS API
# ---------------------------------------------

@router.get("/{ncr_id}")
def get_ncr_details(
    ncr_id: int = Path(..., ge=1),
    current_user: dict = Depends(
        require_roles(
            "OPERATOR",
            "QUALITY_ENGINEER",
            "MRB_MEMBER",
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

        # Verify the logged-in user
        cursor.execute(
            """
            SELECT
                user_id,
                role_enum,
                shift,
                is_active
            FROM users
            WHERE user_id = %s
            """,
            (user_id,)
        )

        user = cursor.fetchone()

        if not user or not user["is_active"]:
            raise HTTPException(
                status_code=401,
                detail="User account is inactive or unavailable."
            )

        role = user["role_enum"]

        # -------------------------------------
        # FETCH NCR WITH RELATED INFORMATION
        # -------------------------------------

        query = """
            SELECT
                n.*,
                dc.category_name AS defect_category,
                s.supplier_code,
                s.supplier_name,
                u.full_name AS created_by
            FROM ncrs n

            LEFT JOIN defect_categories dc
                ON n.defect_category_id = dc.category_id

            LEFT JOIN suppliers s
                ON n.supplier_id = s.supplier_id

            LEFT JOIN users u
                ON n.created_by_id = u.user_id

            WHERE n.ncr_id = %s
        """

        parameters = [ncr_id]

        # Operators can view only their own shift
        if role == "OPERATOR":

            operator_shift = user["shift"]

            if not operator_shift:
                raise HTTPException(
                    status_code=403,
                    detail="Your Operator shift is not configured."
                )

            query += " AND n.shift = %s"
            parameters.append(operator_shift)

        cursor.execute(query, tuple(parameters))

        record = cursor.fetchone()

        if not record:
            raise HTTPException(
                status_code=404,
                detail="NCR record not found or you do not have permission to view it."
            )

        # Return complete NCR information
        return {
            "message": "NCR details retrieved successfully.",
            "logged_in_user": user_id,
            "role": role,
            "ncr": record
        }

    except HTTPException:
        raise

    except Error:
        logger.exception(
            "Database error while retrieving NCR details."
        )

        raise HTTPException(
            status_code=500,
            detail="Database error while retrieving NCR details."
        )

    finally:
        if cursor:
            cursor.close()

        if connection and connection.is_connected():
            connection.close()
