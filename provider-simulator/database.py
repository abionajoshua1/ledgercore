import os

import psycopg
from dotenv import load_dotenv


load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL")


def get_connection():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not configured.")

    return psycopg.connect(DATABASE_URL)

def create_payout(provider_reference, amount, currency, status):
    currency = currency.upper()

    query = """
        INSERT INTO payouts (
            provider_reference,
            amount,
            currency,
            status
        )
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (provider_reference) DO NOTHING
        RETURNING id, provider_reference, amount, currency, status,
                  created_at, updated_at;
    """

    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                query,
                (provider_reference, amount, currency, status),
            )

            payout = cursor.fetchone()

            if payout is None:
                cursor.execute(
                    """
                    SELECT id, provider_reference, amount, currency,
                           status, created_at, updated_at
                    FROM payouts
                    WHERE provider_reference = %s;
                    """,
                    (provider_reference,),
                )
                payout = cursor.fetchone()

                if payout[2] != amount or payout[3] != currency:
                    raise ValueError(
                        "Provider reference already exists with "
                        "different payout details."
                    )

            return payout
        
def get_payout(provider_reference):
    query = """
        SELECT id, provider_reference, amount, currency, status,
               created_at, updated_at
        FROM payouts
        WHERE provider_reference = %s;
    """

    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(query, (provider_reference,))
            return cursor.fetchone()
        
def increment_attempt_count(provider_reference):
    query = """
        UPDATE payouts
        SET attempt_count = attempt_count + 1,
            updated_at = NOW()
        WHERE provider_reference = %s
        RETURNING id, provider_reference, amount, currency,
                  status, attempt_count, created_at, updated_at;
    """

    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(query, (provider_reference,))
            return cursor.fetchone()
        
def update_payout_status(provider_reference, status):
    query = """
        UPDATE payouts
        SET status = %s,
            updated_at = NOW()
        WHERE provider_reference = %s
        RETURNING id, provider_reference, amount, currency,
                  status, attempt_count, created_at, updated_at;
    """

    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(query, (status, provider_reference))
            return cursor.fetchone()