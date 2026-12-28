import auth
import ncr
import mrb
import capa
import audit
from fastapi import FastAPI, HTTPException


from db import get_db_connection
from auth import router as auth_router
from ncr import router as ncr_router
from mrb import router as mrb_router
from capa import router as capa_router
import esign

app = FastAPI(
    title="NCR & CAPA Management System",
    description="Backend API for Non-Conformance and Corrective and Preventive Actions",
    version="1.0.0"
)


# Register API routes
app.include_router(auth_router)
app.include_router(ncr_router)
app.include_router(mrb_router)
app.include_router(capa_router)
app.include_router(audit.router)
app.include_router(esign.router)

# -------------------------------
# HOME API
# -------------------------------

@app.get("/")
def home():
    return {
        "message": "NCR & CAPA Management System API is running",
        "status": "success"
    }


# -------------------------------
# DATABASE HEALTH CHECK
# -------------------------------

@app.get("/api/health")
def health_check():

    connection = None
    cursor = None

    try:
        connection = get_db_connection()

        if connection is None:
            raise HTTPException(
                status_code=503,
                detail="Database connection failed"
            )

        cursor = connection.cursor(buffered=True)

        cursor.execute("""
            SELECT COUNT(*)
            FROM information_schema.tables
            WHERE table_schema = 'ncr_capa_db'
        """)

        table_count = cursor.fetchone()[0]

        return {
            "api_status": "running",
            "database_status": "connected",
            "database": "ncr_capa_db",
            "total_tables": table_count
        }

    except HTTPException:
        raise

    except Exception as error:
        raise HTTPException(
            status_code=500,
            detail=str(error)
        )

    finally:
        if cursor:
            cursor.close()

        if connection and connection.is_connected():
            connection.close()
