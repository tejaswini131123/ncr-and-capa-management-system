
import logging
import hashlib
import json

from typing import Literal, Optional

from datetime import datetime, timezone

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    status
)

from pydantic import BaseModel, Field, model_validator

from mysql.connector import Error

from db import get_db_connection

from auth import (
    require_roles,
    verify_password
)


logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/electronic-signatures",
    tags=["Electronic Signatures"]
)

SigningMeaning = Literal[
    "Approved & Closed",
    "Critical Use As Is Approved",
    "Record Reopened"
]


RecordType = Literal[
    "NCR",
    "CAPA",
    "CRITICAL_USE_AS_IS"
]


class ElectronicSignatureRequest(BaseModel):

    record_type: RecordType

    record_id: int = Field(gt=0)

    signing_meaning: SigningMeaning

    password: str = Field(
        min_length=1,
        max_length=128
    )

    justification: Optional[str] = Field(
        default=None,
        min_length=10,
        max_length=5000
    )

    @model_validator(mode="after")
    def validate_justification(self):

        if (
            self.signing_meaning == "Record Reopened"
            and not self.justification
        ):

            raise ValueError(
                "Justification is required when reopening a record."
            )

        if (
            self.signing_meaning == "Critical Use As Is Approved"
            and self.record_type != "CRITICAL_USE_AS_IS"
        ):

            raise ValueError(
                "Critical Use As Is Approved requires CRITICAL_USE_AS_IS record type."
            )

        if (
            self.signing_meaning == "Approved & Closed"
            and self.record_type not in ["NCR", "CAPA"]
        ):

            raise ValueError(
                "Approved & Closed requires NCR or CAPA record type."
            )

        return self

def generate_canonical_hash(record_data: dict) -> str:

    canonical_json = json.dumps(
        record_data,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str
    )

    return hashlib.sha256(
        canonical_json.encode("utf-8")
    ).hexdigest()

def get_signable_record(cursor, record_type: str, record_id: int):

    if record_type == "NCR":

        cursor.execute(
            """
            SELECT *
            FROM ncrs
            WHERE ncr_id = %s
            FOR UPDATE
            """,
            (record_id,)
        )

    elif record_type == "CAPA":

        cursor.execute(
            """
            SELECT *
            FROM capas
            WHERE capa_id = %s
            FOR UPDATE
            """,
            (record_id,)
        )

    elif record_type == "CRITICAL_USE_AS_IS":

        cursor.execute(
            """
            SELECT *
            FROM mrb_dispositions
            WHERE disposition_id = %s
            FOR UPDATE
            """,
            (record_id,)
        )

    else:

        raise HTTPException(
            status_code=400,
            detail="Unsupported record type."
        )

    record = cursor.fetchone()

    if not record:

        raise HTTPException(
            status_code=404,
            detail="Record not found."
        )

    return record


def validate_signing_permission(
    record_type: str,
    signing_meaning: str,
    record: dict,
    current_user: dict
):

    role = current_user["role_enum"]

    # 1. Approved and Closed
    if signing_meaning == "Approved & Closed":

        if role != "QUALITY_MANAGER":
            raise HTTPException(
                status_code=403,
                detail="Only Quality Manager can approve record closure."
            )

        if record_type == "NCR":
            if record["status"] != "AWAITING_CLOSURE_APPROVAL":
                raise HTTPException(
                    status_code=409,
                    detail="NCR is not awaiting closure approval."
                )

        elif record_type == "CAPA":
            if record["status"] != "PENDING_CLOSURE":
                raise HTTPException(
                    status_code=409,
                    detail="CAPA is not pending closure."
                )

    # 2. Critical Use As Is Approval
    elif signing_meaning == "Critical Use As Is Approved":

        if role != "QUALITY_MANAGER":
            raise HTTPException(
                status_code=403,
                detail="Only Quality Manager can approve Critical Use As Is."
            )

        if record_type != "CRITICAL_USE_AS_IS":
            raise HTTPException(
                status_code=400,
                detail="Invalid record type for this signing meaning."
            )

        if not record["requires_qm_approval"]:
            raise HTTPException(
                status_code=409,
                detail="This disposition does not require QM approval."
            )

        if record["qm_decision"] is not None:
            raise HTTPException(
                status_code=409,
                detail="Quality Manager decision has already been recorded."
            )

        if record["disposition_decision"] != "USE_AS_IS":
            raise HTTPException(
                status_code=409,
                detail="Only USE_AS_IS dispositions can receive this approval."
            )

    # 3. Record Reopened
    elif signing_meaning == "Record Reopened":

        if role != "QUALITY_MANAGER":
            raise HTTPException(
                status_code=403,
                detail="Only Quality Manager can reopen records."
            )

        if record_type not in ["NCR", "CAPA"]:
            raise HTTPException(
                status_code=400,
                detail="Only NCR and CAPA records can be reopened."
            )

        if not record.get("closed_at"):
            raise HTTPException(
                status_code=409,
                detail="Only closed records can be reopened."
            )

from datetime import date
from decimal import Decimal


def serialize_record(record: dict) -> dict:

    serialized = {}

    for key, value in record.items():

        if isinstance(value, (datetime, date)):

            serialized[key] = value.isoformat()

        elif isinstance(value, Decimal):

            serialized[key] = str(value)

        elif isinstance(value, bytes):

            serialized[key] = value.decode("utf-8")

        else:

            serialized[key] = value

    return serialized

def get_user_password_hash(cursor, user_id: int):

    cursor.execute(
        """
        SELECT password_hash
        FROM users
        WHERE user_id = %s
          AND is_active = 1
        """,
        (user_id,)
    )

    user = cursor.fetchone()

    if not user:
        raise HTTPException(
            status_code=404,
            detail="Active user account not found."
        )

    return user["password_hash"]

def verify_signature_password(
    cursor,
    user_id: int,
    password: str
) -> bool:

    stored_hash = get_user_password_hash(
        cursor,
        user_id
    )

    return verify_password(
        password,
        stored_hash
    )

def create_signature_snapshot(
    record_type: str,
    record: dict
) -> dict:

    return {
        "record_type": record_type,
        "record_data": serialize_record(record)
    }

def create_signature_audit(
    cursor,
    signature_id: int,
    user_id: int,
    record_type: str,
    record_id: int,
    signing_meaning: str,
    canonical_hash: str
):

    cursor.execute(
        """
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
        """,
        (
            "SIGNATURE",
            signature_id,
            "ELECTRONIC_SIGNATURE_CREATED",
            user_id,
            None,
            json.dumps({
                "record_type": record_type,
                "record_id": record_id
            }),
            f"Electronic signature created: {signing_meaning}. "
            f"SHA-256: {canonical_hash}"
        )
    )

def save_electronic_signature(
    cursor,
    request: ElectronicSignatureRequest,
    current_user: dict,
    canonical_hash: str
) -> int:

    cursor.execute(
        """
        INSERT INTO electronic_signatures (
            record_type,
            record_id,
            signer_id,
            signer_name,
            signing_meaning,
            justification,
            canonical_json_hash,
            password_verified
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            request.record_type,
            request.record_id,
            current_user["user_id"],
            current_user["full_name"],
            request.signing_meaning,
            request.justification,
            canonical_hash,
            1
        )
    )

    return cursor.lastrowid

@router.post(
    "/sign",
    status_code=status.HTTP_201_CREATED
)
def create_electronic_signature(
    request: ElectronicSignatureRequest,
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

        connection.start_transaction()

        if request.signing_meaning == "Record Reopened":
            raise HTTPException(
                status_code=409,
                detail="Record reopening workflow is not implemented yet."
            )

        record = get_signable_record(
            cursor,
            request.record_type,
            request.record_id
        )

        validate_signing_permission(
            request,
            current_user,
            record
        )

        if request.signing_meaning == "Critical Use As Is Approved":

            cursor.execute(
                """
                SELECT ncr_id
                FROM mrb_dispositions
                WHERE disposition_id = %s
                FOR UPDATE
                """,
                (request.record_id,)
            )

            disposition = cursor.fetchone()

            if not disposition:
                raise HTTPException(
                    status_code=404,
                    detail="Disposition not found."
                )

            cursor.execute(
                """
                SELECT status, version
                FROM ncrs
                WHERE ncr_id = %s
                FOR UPDATE
                """,
                (disposition["ncr_id"],)
            )

            ncr = cursor.fetchone()

            if not ncr or ncr["status"] != "PENDING_QM_APPROVAL":
                raise HTTPException(
                    status_code=409,
                    detail="NCR is not awaiting Quality Manager approval."
                )

        password_valid = verify_signature_password(
            cursor,
            current_user["user_id"],
            request.password
        )

        if not password_valid:
            raise HTTPException(
                status_code=401,
                detail="Electronic signature password verification failed."
            )

        snapshot = create_signature_snapshot(
            request.record_type,
            record
        )

        canonical_hash = generate_canonical_hash(snapshot)

        signature_id = save_electronic_signature(
            cursor,
            request,
            current_user,
            canonical_hash
        )

        if request.signing_meaning == "Critical Use As Is Approved":

            cursor.execute(
                """
                UPDATE mrb_dispositions
                SET qm_decision = 'APPROVED',
                    qm_decision_notes = %s,
                    qm_decided_by_id = %s,
                    qm_decided_at = UTC_TIMESTAMP(3)
                WHERE disposition_id = %s
                  AND qm_decision IS NULL
                """,
                (
                    request.justification,
                    current_user["user_id"],
                    request.record_id
                )
            )

            if cursor.rowcount != 1:
                raise HTTPException(
                    status_code=409,
                    detail="Disposition approval was already processed."
                )

            cursor.execute(
                """
                UPDATE ncrs
                SET status = 'CAPA_DECISION',
                    version = version + 1
                WHERE ncr_id = %s
                  AND status = 'PENDING_QM_APPROVAL'
                """,
                (disposition["ncr_id"],)
            )

            if cursor.rowcount != 1:
                raise HTTPException(
                    status_code=409,
                    detail="NCR status changed during approval."
                )

        create_signature_audit(
            cursor,
            signature_id,
            current_user["user_id"],
            request.record_type,
            request.record_id,
            request.signing_meaning,
            canonical_hash
        )

        connection.commit()

        return {
            "message": "Electronic signature created successfully.",
            "signature_id": signature_id,
            "record_type": request.record_type,
            "record_id": request.record_id,
            "signing_meaning": request.signing_meaning,
            "canonical_json_hash": canonical_hash,
            "password_verified": True
        }

    except HTTPException:

        if connection:
            connection.rollback()

        raise

    except Error:

        if connection:
            connection.rollback()

        logger.exception("Electronic signature database error.")

        raise HTTPException(
            status_code=500,
            detail="Database error during electronic signature."
        )

    finally:

        if cursor:
            cursor.close()

        if connection and connection.is_connected():
            connection.close()
