import getpass

from pwdlib import PasswordHash
from mysql.connector import Error

from db import get_db_connection


password_hash = PasswordHash.recommended()


def reset_password():
    connection = None
    cursor = None

    try:
        print("\n===================================")
        print("       OPERATOR PASSWORD RESET")
        print("===================================\n")

        email = input("Enter Operator email: ").strip().lower()

        if not email:
            print("Email cannot be empty.")
            return

        new_password = getpass.getpass("Enter your new password: ")
        confirm_password = getpass.getpass("Confirm your new password: ")

        if len(new_password) < 12:
            print("Password must contain at least 12 characters.")
            return

        if new_password != confirm_password:
            print("Passwords do not match.")
            return

        confirmation = input(
            f"\nReset Operator password for {email}? Type YES to confirm: "
        ).strip()

        if confirmation != "YES":
            print("Password reset cancelled.")
            return

        hashed_password = password_hash.hash(new_password)

        connection = get_db_connection()

        if connection is None:
            print("Database connection failed.")
            return

        cursor = connection.cursor(buffered=True)

        cursor.execute(
            """
            UPDATE users
            SET password_hash = %s
            WHERE email = %s
              AND role_enum = 'OPERATOR'
              AND is_active = 1
            """,
            (hashed_password, email)
        )

        if cursor.rowcount == 1:
            connection.commit()
            print("\nOPERATOR PASSWORD RESET SUCCESSFUL!")
            print("Your Operator password has been updated.")
        else:
            connection.rollback()
            print("\nPASSWORD RESET FAILED.")
            print("No active Operator account was updated.")

    except Error as error:
        if connection and connection.is_connected():
            connection.rollback()
        print("Database error:", error)

    except Exception as error:
        if connection and connection.is_connected():
            connection.rollback()
        print("Error:", error)

    finally:
        if cursor:
            cursor.close()

        if connection and connection.is_connected():
            connection.close()


if __name__ == "__main__":
    reset_password()
