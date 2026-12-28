
import os
import re
import logging

from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

import jwt

from dotenv import load_dotenv
from pwdlib import PasswordHash

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    status
)

from fastapi.security import (
    HTTPBearer,
    HTTPAuthorizationCredentials
)

from pydantic import BaseModel, Field
from mysql.connector.errors import IntegrityError

from db import get_db_connection


# ==========================================
# CONFIGURATION
# ==========================================

load_dotenv(Path(__file__).resolve().parent / ".env")

JWT_SECRET_KEY = os.getenv("JWT_SECRET_KEY")
JWT_ALGORITHM = os.getenv("JWT_ALGORITHM", "HS256")

ACCESS_TOKEN_EXPIRE_MINUTES = int(
    os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "30")
)

if not JWT_SECRET_KEY:
    raise RuntimeError("JWT_SECRET_KEY is missing from .env")


logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/auth",
    tags=["Authentication"]
)

password_hash = PasswordHash.recommended()

bearer_scheme = HTTPBearer(auto_error=False)


# ==========================================
# USER ROLES
# ==========================================

UserRole = Literal[
    "OPERATOR",
    "MRB_MEMBER",
    "QUALITY_ENGINEER",
    "ACTION_OWNER",
    "EXTERNAL_SUPPLIER",
    "QUALITY_MANAGER"
]


# ==========================================
# REQUEST MODELS
# ==========================================

class LoginRequest(BaseModel):

    email: str = Field(
        min_length=3,
        max_length=255
    )

    password: str = Field(
        min_length=1
    )


class RegisterRequest(BaseModel):

    full_name: str = Field(
        min_length=1,
        max_length=150
    )

    email: str = Field(
        min_length=3,
        max_length=255
    )

    password: str = Field(
        min_length=12
    )

    role_enum: UserRole

    supplier_id: Optional[int] = Field(
        default=None,
        ge=1
    )

    manager_id: Optional[int] = Field(
        default=None,
        ge=1
    )

    shift: Optional[str] = Field(
        default=None,
        max_length=30
    )

    is_mrb_chair: bool = False


# ==========================================
# PASSWORD FUNCTIONS
# ==========================================

def hash_password(password: str) -> str:

    return password_hash.hash(password)


def verify_password(
    password: str,
    hashed_password: str
) -> bool:

    try:

        return password_hash.verify(
            password,
            hashed_password
        )

    except Exception:

        return False


# ==========================================
# JWT TOKEN GENERATION
# ==========================================

def create_access_token(user: dict) -> str:

    now = datetime.now(timezone.utc)

    payload = {
        "sub": str(user["user_id"]),
        "role": user["role_enum"],
        "iat": now,
        "exp": now + timedelta(
            minutes=ACCESS_TOKEN_EXPIRE_MINUTES
        )
    }

    token = jwt.encode(
        payload,
        JWT_SECRET_KEY,
        algorithm=JWT_ALGORITHM
    )

    return token


# ==========================================
# GET AUTHENTICATED USER
# ==========================================

def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] =
    Depends(bearer_scheme)
):

    if credentials is None:

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication token is required"
        )

    try:

        payload = jwt.decode(
            credentials.credentials,
            JWT_SECRET_KEY,
            algorithms=[JWT_ALGORITHM]
        )

        user_id = int(payload["sub"])

    except (
        jwt.InvalidTokenError,
        KeyError,
        TypeError,
        ValueError
    ):

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token"
        )

    connection = None
    cursor = None

    try:

        connection = get_db_connection()

        if connection is None:

            raise HTTPException(
                status_code=503,
                detail="Database unavailable"
            )

        cursor = connection.cursor(
            dictionary=True,
            buffered=True
        )

        cursor.execute("""
            SELECT
                user_id,
                full_name,
                email,
                role_enum,
                supplier_id,
                is_mrb_chair,
                manager_id,
                shift,
                is_active
            FROM users
            WHERE user_id = %s
        """, (user_id,))

        user = cursor.fetchone()

        if not user or not user["is_active"]:

            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="User account is inactive or unavailable"
            )

        return user

    finally:

        if cursor:
            cursor.close()

        if connection and connection.is_connected():
            connection.close()


# ==========================================
# ROLE-BASED ACCESS CONTROL
# ==========================================

def require_roles(*allowed_roles: str):

    def role_checker(
        current_user: dict = Depends(get_current_user)
    ):

        user_role = current_user["role_enum"]

        if user_role not in allowed_roles:

            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to access this resource"
            )

        return current_user

    return role_checker


# ==========================================
# LOGIN API
# ==========================================

@router.post("/login")
def login(request: LoginRequest):

    email = request.email.strip().lower()

    connection = None
    cursor = None

    try:

        connection = get_db_connection()

        if connection is None:

            raise HTTPException(
                status_code=503,
                detail="Database unavailable"
            )

        cursor = connection.cursor(
            dictionary=True,
            buffered=True
        )

        cursor.execute("""
            SELECT
                user_id,
                full_name,
                email,
                password_hash,
                role_enum,
                is_active
            FROM users
            WHERE email = %s
        """, (email,))

        user = cursor.fetchone()

        if (
            not user
            or not user["is_active"]
            or not verify_password(
                request.password,
                user["password_hash"]
            )
        ):

            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid email or password"
            )

        token = create_access_token(user)

        return {
            "message": "Login successful",
            "access_token": token,
            "token_type": "bearer",
            "expires_in_minutes": ACCESS_TOKEN_EXPIRE_MINUTES,
            "user": {
                "user_id": user["user_id"],
                "full_name": user["full_name"],
                "email": user["email"],
                "role": user["role_enum"]
            }
        }

    finally:

        if cursor:
            cursor.close()

        if connection and connection.is_connected():
            connection.close()


# ==========================================
# CONTROLLED USER REGISTRATION
# ==========================================

@router.post(
    "/register",
    status_code=status.HTTP_201_CREATED
)
def register_user(
    request: RegisterRequest,
    current_user: dict = Depends(
        require_roles("QUALITY_MANAGER")
    )
):

    full_name = request.full_name.strip()
    email = request.email.strip().lower()

    if not full_name:

        raise HTTPException(
            status_code=400,
            detail="Full name cannot be empty"
        )

    if not re.fullmatch(
        r"[^@\s]+@[^@\s]+\.[^@\s]+",
        email
    ):

        raise HTTPException(
            status_code=400,
            detail="Enter a valid email address"
        )

    if request.is_mrb_chair and request.role_enum != "MRB_MEMBER":

        raise HTTPException(
            status_code=400,
            detail="Only MRB members can be assigned as MRB chair"
        )

    hashed_password = hash_password(request.password)

    connection = None
    cursor = None

    try:

        connection = get_db_connection()

        if connection is None:

            raise HTTPException(
                status_code=503,
                detail="Database unavailable"
            )

        cursor = connection.cursor(buffered=True)

        cursor.execute("""
            INSERT INTO users (
                full_name,
                email,
                password_hash,
                role_enum,
                supplier_id,
                is_mrb_chair,
                manager_id,
                shift,
                is_active
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 1)
        """, (
            full_name,
            email,
            hashed_password,
            request.role_enum,
            request.supplier_id,
            request.is_mrb_chair,
            request.manager_id,
            request.shift
        ))

        new_user_id = cursor.lastrowid

        connection.commit()

        return {
            "message": "User registered successfully",
            "user": {
                "user_id": new_user_id,
                "full_name": full_name,
                "email": email,
                "role": request.role_enum,
                "is_active": True
            }
        }

    except IntegrityError:

        if connection:
            connection.rollback()

        raise HTTPException(
            status_code=409,
            detail="Email already exists or a related database record is invalid"
        )

    except HTTPException:

        if connection:
            connection.rollback()

        raise

    except Exception:

        if connection:
            connection.rollback()

        logger.exception("User registration failed")

        raise HTTPException(
            status_code=500,
            detail="Unable to register user"
        )

    finally:

        if cursor:
            cursor.close()

        if connection and connection.is_connected():
            connection.close()


# ==========================================
# GET CURRENT USER DETAILS
# ==========================================

@router.get("/me")
def get_my_profile(
    current_user: dict = Depends(get_current_user)
):

    return {
        "message": "Authenticated user details",
        "user": current_user
    }


# ==========================================
# TEMPORARY RBAC TEST APIs
# ==========================================

@router.get("/rbac-test/quality-manager")
def quality_manager_test(
    current_user: dict = Depends(
        require_roles("QUALITY_MANAGER")
    )
):

    return {
        "message": "Quality Manager access granted",
        "user": current_user["full_name"],
        "role": current_user["role_enum"]
    }


@router.get("/rbac-test/operator")
def operator_test(
    current_user: dict = Depends(
        require_roles("OPERATOR")
    )
):

    return {
        "message": "Operator access granted",
        "user": current_user["full_name"],
        "role": current_user["role_enum"]
    }
