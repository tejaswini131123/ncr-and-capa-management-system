
import mysql.connector
from mysql.connector import Error
from dotenv import load_dotenv
import os

# Load environment variables from .env
load_dotenv()

def get_db_connection():
    try:
        connection = mysql.connector.connect(
            host=os.getenv("DB_HOST"),
            user=os.getenv("DB_USER"),
            password=os.getenv("DB_PASSWORD"),
            database=os.getenv("DB_NAME"),
            port=int(os.getenv("DB_PORT", 3306))
        )

        if connection.is_connected():
            print("Database connected successfully!")
            return connection

    except Error as error:
        print("Database connection failed:", error)

    return None


if __name__ == "__main__":
    db = get_db_connection()

    if db:
        print("Connected Database: ncr_capa_db")
        db.close()
        print("Database connection closed.")
