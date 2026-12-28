
import logging
from typing import Optional, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from mysql.connector import Error

from db import get_db_connection
from auth import require_roles


logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/audit-logs",
    tags=["Audit Logs"]
)


AuditRecordType = Literal[
    "NCR",
    "CAPA",
    "SCAR",
    "ACTION",
    "DISPOSITION",
    "MRB_REVIEW",
    "SIGNATURE"
]


@router.get("/")
def get_audit_logs(
    record_type: Optional[AuditRecordType] = Query(default=None),
    record_id: Optional[int] = Query(default=None, gt=0),
    performed_by_id: Optional[int] = Query(default=None, gt=0),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    current_user: dict = Depends(
        require_roles("QUALITY_MANAGER")
    )
):
    """
    Retrieve audit logs with filters and pagination.
    Quality Manager access only.
    """

    conn = None
    cursor = None

    try:
        conn = get_db_connection()

        if conn is None:
            raise HTTPException(
                status_code=500,
                detail="Database connection failed."
            )

        cursor = conn.cursor(dictionary=True)

        conditions = []
        params = []

        if record_type is not None:
            conditions.append("record_type = %s")
            params.append(record_type)

        if record_id is not None:
            conditions.append("record_id = %s")
            params.append(record_id)

        if performed_by_id is not None:
            conditions.append("performed_by_id = %s")
            params.append(performed_by_id)

        where_clause = ""

        if conditions:
            where_clause = "WHERE " + " AND ".join(conditions)

        count_query = f"""
            SELECT COUNT(*) AS total_records
            FROM audit_logs
            {where_clause}
        """

        cursor.execute(count_query, tuple(params))
        total_records = cursor.fetchone()["total_records"]

        offset = (page - 1) * page_size

        data_query = f"""
            SELECT
                audit_id,
                record_type,
                record_id,
                action_type,
                performed_by_id,
                old_state_json,
                new_state_json,
                audit_notes,
                timestamp
            FROM audit_logs
            {where_clause}
            ORDER BY timestamp DESC, audit_id DESC
            LIMIT %s OFFSET %s
        """

        cursor.execute(
            data_query,
            tuple(params + [page_size, offset])
        )

        records = cursor.fetchall()

        return {
            "total_records": total_records,
            "page": page,
            "page_size": page_size,
            "total_pages": (
                (total_records + page_size - 1) // page_size
                if total_records else 0
            ),
            "audit_logs": records
        }

    except HTTPException:
        raise

    except Error as e:
        logger.exception("Failed to retrieve audit logs")

        raise HTTPException(
            status_code=500,
            detail="Unable to retrieve audit logs."
        )

    finally:
        if cursor:
            cursor.close()

        if conn and conn.is_connected():
            conn.close()
