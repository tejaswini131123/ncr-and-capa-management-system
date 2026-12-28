
from getpass import getpass

from db import get_db_connection
from pwdlib import PasswordHash


password_hash = PasswordHash.recommended()


def create_first_quality_manager():
    connection = None
    cursor = None
    lock_acquired = False

    try:
        connection = get_db_connection()

        if connection is None:
            print("Database connection failed.")
            return

        cursor = connection.cursor(buffered=True)

        # Acquire a MySQL lock to prevent simultaneous setup attempts.
        cursor.execute(
            "SELECT GET_LOCK('ncr_capa_initial_bootstrap', 10)"
        )

        lock_result = cursor.fetchone()

        if not lock_result or lock_result[0] != 1:
            print("Could not acquire setup lock. Please try again.")
            return

        lock_acquired = True

        # Check whether a human user already exists.
        cursor.execute("""
            SELECT COUNT(*)
            FROM users
            WHERE role_enum <> 'SYSTEM_AUTOMATION'
        """)

        human_users = cursor.fetchone()[0]

        if human_users > 0:
            print("\nSetup blocked!")
            print("A human user already exists.")
            print("Initial setup can only be performed once.")
            return

        print("\n====================================")
        print(" FIRST QUALITY MANAGER ACCOUNT")
        print("====================================")

        full_name = input("Enter Quality Manager full name: ").strip()
        email = input("Enter email address: ").strip().lower()

        if not full_name:
            print("Full name cannot be empty.")
            return

        if not email or "@" not in email:
            print("Please enter a valid email address.")
            return

        password = getpass(
            "Create password (minimum 12 characters): "
        )

        confirm_password = getpass(
            "Confirm password: "
        )

        if len(password) < 12:
            print("Password must contain at least 12 characters.")
            return

        if password != confirm_password:
            print("Passwords do not match.")
            return

        # Hash the password before storing it.
        hashed_password = password_hash.hash(password)

        # Create the first human Quality Manager.
        cursor.execute("""
            INSERT INTO users (
                full_name,
                email,
                password_hash,
                role_enum,
                is_active
            )
            VALUES (
                %s,
                %s,
                %s,
                'QUALITY_MANAGER',
                1
            )
        """, (
            full_name,
            email,
            hashed_password
        ))

        connection.commit()

        print("\n====================================")
        print(" ACCOUNT CREATED SUCCESSFULLY!")
        print("====================================")
        print("User ID:", cursor.lastrowid)
        print("Name:", full_name)
        print("Email:", email)
        print("Role: QUALITY_MANAGER")
        print("Status: Active")
        print("\nYou can now use this account to log in.")

    except Exception as error:

        if connection and connection.is_connected():
            connection.rollback()

        print("\nAccount setup failed.")
        print("Error:", error)

    finally:

        if cursor:
            try:
                cursor.close()
            except Exception:
                pass

        if connection and connection.is_connected():

            if lock_acquired:
                try:
                    lock_cursor = connection.cursor(buffered=True)

                    lock_cursor.execute(
                        "SELECT RELEASE_LOCK('ncr_capa_initial_bootstrap')"
                    )

                    lock_cursor.fetchone()
                    lock_cursor.close()

                except Exception:
                    pass

            connection.close()


if __name__ == "__main__":
    create_first_quality_manager()
