# backend/core/floating_financials.py
# COMPLETE VERSION - With Change, Credit, and Gas Sales (Recording Only)
# ADDED: Description column in all table displays
# ADDED: Robust auto-merge credits and changes by customer name
# ADDED: Write-Off for Changes, Bad Debt for Credits
# ADDED: Auto-flag records overdue by 60+ days
# ADDED: Recovery collection/payment for WRITTEN_OFF changes & BAD_DEBT credits
#        - Full recovery DELETES the row so it disappears from all views
#        - Partial recovery keeps it in WRITTEN_OFF / BAD_DEBT with updated reason
# ADDED: DENY new credit to customers who currently have an unresolved
#        BAD_DEBT / WRITTEN_OFF credit (is_customer_in_bad_debt check)
# FIXED: Foreign key constraint on floating_credit_payments changed to ON DELETE CASCADE
#        so that full recovery does not throw a foreign key violation error.
#
# CHANGES IN THIS REVISION
# 1. Gas sales now store an optional customer phone (new `phone` column,
#    added automatically to existing tables). create_gas_sale(..., phone="").
# 2. get_current_branch() prefers current_branch_code (same as the POS), then
#    user_branch, then "HO", so floating records and POS sales use one branch.
# 3. Summary "Balance" no longer counts written-off / bad-debt rows (their
#    balance after a partial recovery is unrecovered money, not live balance).
# 4. Connections are always closed (try/finally), including on errors.
# 5. Logging inserts and schema tweaks use SAVEPOINTs, so a failed log insert
#    can no longer roll back the real update that came before it.
# 6. Gas sale customer name is stored stripped, like the other creators.

import pandas as pd
from datetime import datetime, timedelta
import uuid
import logging
import psycopg2
from urllib.parse import urlparse
import os

logger = logging.getLogger(__name__)

# ==============================
# DATABASE CONNECTION
# ==============================

def get_db_url():
    """Get database URL from environment"""
    return os.environ.get('POSTGRESQL_URL') or os.environ.get('DATABASE_URL')


def get_db_connection():
    """Get direct database connection"""
    database_url = get_db_url()
    if database_url:
        parsed = urlparse(database_url)
        return psycopg2.connect(
            host=parsed.hostname,
            port=parsed.port or 5432,
            database=parsed.path.lstrip('/'),
            user=parsed.username,
            password=parsed.password,
            sslmode='require'
        )
    return None


def _safe_close(cur=None, conn=None):
    """Close cursor/connection without ever raising."""
    try:
        if cur is not None:
            cur.close()
    except Exception:
        pass
    try:
        if conn is not None:
            conn.close()
    except Exception:
        pass


def _safe_rollback(conn):
    try:
        if conn is not None:
            conn.rollback()
    except Exception:
        pass


def _try_sql(cur, sql, params=None, label=""):
    """
    Run a statement inside a SAVEPOINT. If it fails, roll back ONLY this
    statement (earlier work in the same transaction is kept). Returns True/False.
    """
    try:
        cur.execute("SAVEPOINT try_sql_sp")
        cur.execute(sql, params)
        cur.execute("RELEASE SAVEPOINT try_sql_sp")
        return True
    except Exception as e:
        logger.warning(f"{label or 'SQL'} skipped: {e}")
        try:
            cur.execute("ROLLBACK TO SAVEPOINT try_sql_sp")
            cur.execute("RELEASE SAVEPOINT try_sql_sp")
        except Exception:
            pass
        return False


def get_current_branch():
    """Get current branch from session state (same priority as the POS)."""
    try:
        import streamlit as st
        return (
            st.session_state.get("current_branch_code")
            or st.session_state.get("user_branch")
            or "HO"
        )
    except Exception:
        return "HO"


def _clear_floating_cache():
    """Clear streamlit cache for floating financials after a mutation"""
    try:
        import streamlit as st
        st.cache_data.clear()
    except Exception:
        pass


# ==============================
# TABLE INITIALIZATION
# ==============================

def _table_exists(cur, table_name):
    cur.execute("""
        SELECT EXISTS (
            SELECT FROM information_schema.tables
            WHERE table_name = %s
        )
    """, (table_name,))
    return cur.fetchone()[0]


def _column_exists(cur, table_name, column_name):
    cur.execute("""
        SELECT EXISTS (
            SELECT FROM information_schema.columns
            WHERE table_name = %s AND column_name = %s
        )
    """, (table_name, column_name))
    return cur.fetchone()[0]


def init_floating_tables():
    """Initialize floating financial tables if they don't exist - PRESERVES EXISTING DATA"""
    conn = None
    cur = None
    try:
        conn = get_db_connection()
        if conn is None:
            logger.error("Database connection failed")
            return False

        cur = conn.cursor()

        # ---------- floating_changes ----------
        if not _table_exists(cur, "floating_changes"):
            cur.execute("""
                CREATE TABLE IF NOT EXISTS floating_changes (
                    id SERIAL PRIMARY KEY,
                    change_id VARCHAR(50) UNIQUE NOT NULL,
                    branch_id VARCHAR(20) DEFAULT 'HO',
                    customer_name VARCHAR(200) NOT NULL,
                    phone VARCHAR(50),
                    amount DECIMAL(15,2) NOT NULL DEFAULT 0,
                    amount_collected DECIMAL(15,2) DEFAULT 0,
                    balance DECIMAL(15,2) DEFAULT 0,
                    status VARCHAR(50) DEFAULT 'UNCOLLECTED',
                    description TEXT,
                    expected_collection_date DATE,
                    written_off_at TIMESTAMP,
                    written_off_reason TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            logger.info("Created floating_changes table")
        else:
            for col_name, col_type in [
                ("expected_collection_date", "DATE"),
                ("written_off_at", "TIMESTAMP"),
                ("written_off_reason", "TEXT"),
            ]:
                if not _column_exists(cur, "floating_changes", col_name):
                    _try_sql(
                        cur,
                        f"ALTER TABLE floating_changes ADD COLUMN {col_name} {col_type}",
                        label=f"add column {col_name} to floating_changes",
                    )

        # ---------- floating_credits ----------
        if not _table_exists(cur, "floating_credits"):
            cur.execute("""
                CREATE TABLE IF NOT EXISTS floating_credits (
                    id SERIAL PRIMARY KEY,
                    credit_id VARCHAR(50) UNIQUE NOT NULL,
                    branch_id VARCHAR(20) DEFAULT 'HO',
                    customer_name VARCHAR(200) NOT NULL,
                    phone VARCHAR(50),
                    amount DECIMAL(15,2) NOT NULL DEFAULT 0,
                    amount_paid DECIMAL(15,2) DEFAULT 0,
                    balance DECIMAL(15,2) DEFAULT 0,
                    status VARCHAR(50) DEFAULT 'ACTIVE',
                    credit_type VARCHAR(50) DEFAULT 'OTHER',
                    description TEXT,
                    expected_repayment_date DATE,
                    written_off_at TIMESTAMP,
                    written_off_reason TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            logger.info("Created floating_credits table")
        else:
            for col_name, col_type in [
                ("written_off_at", "TIMESTAMP"),
                ("written_off_reason", "TEXT"),
            ]:
                if not _column_exists(cur, "floating_credits", col_name):
                    _try_sql(
                        cur,
                        f"ALTER TABLE floating_credits ADD COLUMN {col_name} {col_type}",
                        label=f"add column {col_name} to floating_credits",
                    )

        # ---------- floating_gas_sales ----------
        if not _table_exists(cur, "floating_gas_sales"):
            cur.execute("""
                CREATE TABLE IF NOT EXISTS floating_gas_sales (
                    id SERIAL PRIMARY KEY,
                    gas_sale_id VARCHAR(50) UNIQUE NOT NULL,
                    branch_id VARCHAR(20) DEFAULT 'HO',
                    customer_name VARCHAR(200),
                    phone VARCHAR(50),
                    kgs DECIMAL(15,2) NOT NULL DEFAULT 0,
                    price_per_kg DECIMAL(15,2) NOT NULL DEFAULT 0,
                    total_amount DECIMAL(15,2) NOT NULL DEFAULT 0,
                    description TEXT,
                    sale_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            logger.info("Created floating_gas_sales table")
        else:
            # NEW: phone column for gas sales
            if not _column_exists(cur, "floating_gas_sales", "phone"):
                _try_sql(
                    cur,
                    "ALTER TABLE floating_gas_sales ADD COLUMN phone VARCHAR(50)",
                    label="add column phone to floating_gas_sales",
                )

        # ---------- floating_change_collections ----------
        if not _table_exists(cur, "floating_change_collections"):
            cur.execute("""
                CREATE TABLE IF NOT EXISTS floating_change_collections (
                    id SERIAL PRIMARY KEY,
                    collection_id VARCHAR(50) UNIQUE NOT NULL,
                    change_id VARCHAR(50) REFERENCES floating_changes(change_id) ON DELETE CASCADE,
                    amount DECIMAL(15,2) NOT NULL,
                    balance_before DECIMAL(15,2),
                    balance_after DECIMAL(15,2),
                    note TEXT,
                    collected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            logger.info("Created floating_change_collections table")

        # ---------- floating_credit_payments ----------
        if not _table_exists(cur, "floating_credit_payments"):
            cur.execute("""
                CREATE TABLE IF NOT EXISTS floating_credit_payments (
                    id SERIAL PRIMARY KEY,
                    payment_id VARCHAR(50) UNIQUE NOT NULL,
                    credit_id VARCHAR(50) REFERENCES floating_credits(credit_id) ON DELETE CASCADE,
                    amount DECIMAL(15,2) NOT NULL,
                    balance_before DECIMAL(15,2),
                    balance_after DECIMAL(15,2),
                    total_paid_after DECIMAL(15,2),
                    original_amount DECIMAL(15,2),
                    payment_method VARCHAR(50),
                    note TEXT,
                    paid_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            logger.info("Created floating_credit_payments table")
        else:
            # Persist receipt snapshots so later credit edits do not alter old receipts.
            for col_name, col_type in [
                ("total_paid_after", "DECIMAL(15,2)"),
                ("original_amount", "DECIMAL(15,2)"),
            ]:
                if not _column_exists(cur, "floating_credit_payments", col_name):
                    _try_sql(
                        cur,
                        f"ALTER TABLE floating_credit_payments ADD COLUMN {col_name} {col_type}",
                        label=f"add column {col_name} to floating_credit_payments",
                    )
            # Ensure existing foreign key uses ON DELETE CASCADE
            _try_sql(cur, """
                ALTER TABLE floating_credit_payments
                DROP CONSTRAINT IF EXISTS floating_credit_payments_credit_id_fkey
            """, label="drop credit payments FK")
            _try_sql(cur, """
                ALTER TABLE floating_credit_payments
                ADD CONSTRAINT floating_credit_payments_credit_id_fkey
                FOREIGN KEY (credit_id) REFERENCES floating_credits(credit_id) ON DELETE CASCADE
            """, label="add credit payments FK cascade")

        # Same safety for change collections
        _try_sql(cur, """
            ALTER TABLE floating_change_collections
            DROP CONSTRAINT IF EXISTS floating_change_collections_change_id_fkey
        """, label="drop change collections FK")
        _try_sql(cur, """
            ALTER TABLE floating_change_collections
            ADD CONSTRAINT floating_change_collections_change_id_fkey
            FOREIGN KEY (change_id) REFERENCES floating_changes(change_id) ON DELETE CASCADE
        """, label="add change collections FK cascade")

        conn.commit()
        return True

    except Exception as e:
        logger.error(f"Error initializing tables: {e}")
        _safe_rollback(conn)
        return False
    finally:
        _safe_close(cur, conn)


# Call init once on module load
try:
    init_floating_tables()
except Exception as _init_err:
    logger.error(f"Floating tables init failed on import: {_init_err}")

# ==============================
# CONSTANTS
# ==============================

CHANGE_STATUSES = ["UNCOLLECTED", "PARTIAL_COLLECTED", "COLLECTED", "WRITTEN_OFF"]
CREDIT_STATUSES = ["ACTIVE", "PARTIAL_PAID", "PAID", "WRITTEN_OFF", "BAD_DEBT"]
CREDIT_TYPES = ["WORKMATE_LOAN", "CUSTOMER_CREDIT", "SUPPLIER_CREDIT", "OTHER"]

# Auto write-off / bad debt threshold
BAD_DEBT_DAYS_THRESHOLD = 60  # 2 months

# ==============================
# VALIDATION HELPERS
# ==============================

def validate_customer_name(name):
    if not name or len(str(name).strip()) < 2:
        return False, "Name must be at least 2 characters"
    return True, str(name).strip()


def validate_amount(amount):
    try:
        amt = float(amount)
        if amt < 0:
            return False, None, "Amount cannot be negative"
        return True, amt, "Valid"
    except Exception:
        return False, None, "Invalid amount"


def validate_phone(phone):
    if not phone:
        return True, "", "No phone"
    phone = str(phone).strip()
    if len(phone) < 4:
        return False, None, "Phone too short"
    return True, phone, "Valid"


def validate_description(text, max_length=500, min_length=0):
    if text is None:
        return True, ""
    text = str(text).strip()
    if len(text) < min_length:
        return False, f"Description must be at least {min_length} character(s)"
    if len(text) > max_length:
        return False, f"Description cannot exceed {max_length} characters"
    return True, text

# ==============================
# CUSTOMER HELPERS
# ==============================

def get_customer_suggestions():
    try:
        from backend.core.db_adapter import load_sales
        sales_df = load_sales()
        if sales_df.empty:
            return []

        customer_col = None
        for col in ["customer_name", "customer", "Customer"]:
            if col in sales_df.columns:
                customer_col = col
                break

        if not customer_col:
            return []

        customers = sales_df[customer_col].dropna().unique().tolist()
        customers = [
            str(c).strip() for c in customers
            if str(c).strip() and str(c).strip().lower() != "walk-in"
        ]
        return sorted(set(customers))
    except Exception as e:
        print(f"Error getting customer suggestions: {e}")
        return []


def get_customer_phone_mapping():
    try:
        from backend.core.db_adapter import load_sales
        sales_df = load_sales()
        if sales_df.empty:
            return {}

        name_col = None
        phone_col = None

        for col in ["customer_name", "customer", "Customer"]:
            if col in sales_df.columns:
                name_col = col
                break

        for col in ["customer_phone", "phone", "Phone"]:
            if col in sales_df.columns:
                phone_col = col
                break

        if name_col and phone_col:
            mapping = {}
            for _, row in sales_df.iterrows():
                name = str(row.get(name_col, "")).strip()
                phone = str(row.get(phone_col, "")).strip()
                if name and name.lower() != "walk-in" and phone:
                    mapping[name] = phone
            return mapping

        return {}
    except Exception as e:
        print(f"Error getting customer phone mapping: {e}")
        return {}


# ==============================
# BAD-DEBT CUSTOMER CHECKS
# ==============================

def is_customer_in_bad_debt(customer_name, branch_id=None):
    """
    Check whether the given customer currently has any unresolved
    BAD_DEBT / WRITTEN_OFF credit record (i.e. original amount has not
    been fully recovered yet).

    Returns:
        (True, reason_string)  if the customer is blocked
        (False, "")            if the customer is free to receive new credit
    """
    if branch_id is None:
        branch_id = get_current_branch()

    if not customer_name or not str(customer_name).strip():
        return False, ""

    customer_key = str(customer_name).strip()

    conn = None
    cur = None
    try:
        conn = get_db_connection()
        if conn is None:
            return False, ""

        cur = conn.cursor()
        cur.execute("""
            SELECT credit_id, amount, amount_paid, status
            FROM floating_credits
            WHERE branch_id = %s
              AND LOWER(TRIM(customer_name)) = LOWER(TRIM(%s))
              AND status IN ('BAD_DEBT', 'WRITTEN_OFF')
              AND COALESCE(amount, 0) > COALESCE(amount_paid, 0)
            ORDER BY updated_at DESC
            LIMIT 1
        """, (branch_id, customer_key))
        row = cur.fetchone()

        if row:
            credit_id, amount, amount_paid, status = row
            try:
                amount = float(amount or 0)
                amount_paid = float(amount_paid or 0)
            except Exception:
                amount = 0.0
                amount_paid = 0.0
            outstanding = max(amount - amount_paid, 0.0)
            reason = (
                f"Customer {customer_key} currently has an unresolved "
                f"{status} record (ID: {credit_id}) with an outstanding "
                f"amount of ${outstanding:.2f}. "
                f"New credit cannot be issued until this is fully recovered."
            )
            return True, reason

        return False, ""

    except Exception as e:
        logger.error(f"Error checking bad debt for {customer_name}: {e}")
        return False, ""
    finally:
        _safe_close(cur, conn)


def get_bad_debt_customers(branch_id=None):
    """
    Return a DataFrame of every customer that currently has an unresolved
    BAD_DEBT / WRITTEN_OFF credit on this branch.
    Columns: customer_name, credit_id, amount, amount_paid, outstanding, status
    """
    if branch_id is None:
        branch_id = get_current_branch()

    conn = None
    cur = None
    try:
        conn = get_db_connection()
        if conn is None:
            return pd.DataFrame()

        cur = conn.cursor()
        cur.execute("""
            SELECT customer_name, credit_id, amount, amount_paid,
                   status, written_off_reason, updated_at
            FROM floating_credits
            WHERE branch_id = %s
              AND status IN ('BAD_DEBT', 'WRITTEN_OFF')
              AND COALESCE(amount, 0) > COALESCE(amount_paid, 0)
            ORDER BY updated_at DESC
        """, (branch_id,))
        rows = cur.fetchall()

        if not rows:
            return pd.DataFrame()

        col_names = [
            "customer_name", "credit_id", "amount",
            "amount_paid", "status", "written_off_reason", "updated_at"
        ]
        df = pd.DataFrame(rows, columns=col_names)
        df["amount"] = pd.to_numeric(df["amount"], errors="coerce").fillna(0)
        df["amount_paid"] = pd.to_numeric(df["amount_paid"], errors="coerce").fillna(0)
        df["outstanding"] = (df["amount"] - df["amount_paid"]).clip(lower=0)
        return df

    except Exception as e:
        logger.error(f"Error getting bad debt customers: {e}")
        return pd.DataFrame()
    finally:
        _safe_close(cur, conn)


# ==============================
# CHANGE MANAGEMENT
# ==============================

def create_change_record(customer_name, amount, description="", phone="", branch_id=None, expected_collection_date=None):
    """
    Create a change record. If an existing UNCOLLECTED or PARTIAL_COLLECTED
    change exists for the same customer, auto-merge by adding the amount,
    recalculating balance, and appending the description.
    """
    if branch_id is None:
        branch_id = get_current_branch()

    valid, msg = validate_customer_name(customer_name)
    if not valid:
        return False, f"Invalid customer name: {msg}", None

    valid, amount_clean, msg = validate_amount(amount)
    if not valid:
        return False, f"Invalid amount: {msg}", None
    if amount_clean <= 0:
        return False, "Amount must be greater than 0", None

    if phone:
        valid, phone_clean, msg = validate_phone(phone)
        if not valid:
            return False, f"Invalid phone: {msg}", None
        phone = phone_clean

    if description:
        valid, desc_clean = validate_description(description, 500, 0)
        if not valid:
            return False, f"Invalid description: {desc_clean}", None
        description = desc_clean

    customer_key = str(customer_name).strip()

    conn = None
    cur = None
    try:
        conn = get_db_connection()
        if conn is None:
            return False, "Database connection failed", None

        cur = conn.cursor()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        cur.execute("""
            SELECT change_id, amount, amount_collected, balance, description, phone,
                   expected_collection_date
            FROM floating_changes
            WHERE branch_id = %s
              AND LOWER(TRIM(customer_name)) = LOWER(TRIM(%s))
              AND status IN ('UNCOLLECTED', 'PARTIAL_COLLECTED')
              AND COALESCE(balance, 0) > 0
            ORDER BY created_at DESC
            LIMIT 1
        """, (branch_id, customer_key))

        existing = cur.fetchone()

        if existing:
            (existing_change_id, old_amount, old_collected, old_balance, old_desc,
             old_phone, old_expected) = existing
            old_amount = float(old_amount)
            old_collected = float(old_collected)
            old_balance = float(old_balance)

            if old_desc and description:
                combined_desc = f"{old_desc} | {description}"
            elif old_desc:
                combined_desc = old_desc
            else:
                combined_desc = description

            merged_phone = phone if phone else (old_phone or "")

            merged_expected = old_expected
            if expected_collection_date:
                if old_expected:
                    try:
                        d_old = pd.to_datetime(old_expected).date()
                        d_new = pd.to_datetime(expected_collection_date).date()
                        merged_expected = min(d_old, d_new)
                    except Exception:
                        merged_expected = expected_collection_date
                else:
                    merged_expected = expected_collection_date

            new_amount = old_amount + amount_clean
            new_balance = old_balance + amount_clean

            cur.execute("""
                UPDATE floating_changes
                SET amount = %s,
                    balance = %s,
                    description = %s,
                    phone = %s,
                    expected_collection_date = %s,
                    updated_at = %s
                WHERE change_id = %s
            """, (
                new_amount, new_balance, combined_desc, merged_phone,
                merged_expected, now, existing_change_id
            ))

            conn.commit()
            _clear_floating_cache()
            return (
                True,
                f"Change MERGED for {customer_key}. New total: ${new_amount:.2f}, "
                f"Collected: ${old_collected:.2f}, Balance: ${new_balance:.2f}",
                existing_change_id
            )

        change_id = f"CHG-{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6].upper()}"

        cur.execute("""
            INSERT INTO floating_changes (
                change_id, branch_id, customer_name, phone, amount,
                amount_collected, balance, status, description,
                expected_collection_date, created_at, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """, (
            change_id, branch_id, customer_key, phone,
            amount_clean, 0.0, amount_clean, "UNCOLLECTED",
            description, expected_collection_date, now, now
        ))

        conn.commit()
        _clear_floating_cache()
        return True, f"Change recorded successfully. ID: {change_id}", change_id

    except Exception as e:
        logger.error(f"Error creating change record: {e}")
        _safe_rollback(conn)
        return False, f"Error: {str(e)}", None
    finally:
        _safe_close(cur, conn)


def collect_change(change_id, amount, collection_note=""):
    valid, amount_clean, msg = validate_amount(amount)
    if not valid:
        return False, f"Invalid amount: {msg}"
    if amount_clean <= 0:
        return False, "Amount must be greater than 0"

    conn = None
    cur = None
    try:
        conn = get_db_connection()
        if conn is None:
            return False, "Database connection failed"

        cur = conn.cursor()

        cur.execute("""
            SELECT status, balance, amount_collected FROM floating_changes WHERE change_id = %s
        """, (change_id,))
        record = cur.fetchone()

        if not record:
            return False, "Change record not found"

        status, current_balance, current_collected = record

        if status == "COLLECTED":
            return False, "This change has already been fully collected"

        if status == "WRITTEN_OFF":
            return False, "This change has been written off. Use Recovery Collection instead."

        current_balance = float(current_balance)
        current_collected = float(current_collected)

        if amount_clean > current_balance:
            amount_clean = current_balance

        new_balance = current_balance - amount_clean
        new_collected = current_collected + amount_clean

        if new_balance <= 0:
            status = "COLLECTED"
            new_balance = 0
        else:
            status = "PARTIAL_COLLECTED"

        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        cur.execute("""
            UPDATE floating_changes
            SET amount_collected = %s, balance = %s, status = %s, updated_at = %s
            WHERE change_id = %s
        """, (new_collected, new_balance, status, now, change_id))

        collection_id = f"COL-{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6].upper()}"
        cur.execute("""
            INSERT INTO floating_change_collections (
                collection_id, change_id, amount, balance_before,
                balance_after, note, collected_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (
            collection_id, change_id, amount_clean,
            current_balance, new_balance,
            collection_note or "Change collection", now
        ))

        conn.commit()
        _clear_floating_cache()
        return True, f"Collected {amount_clean:.2f}. Remaining: {new_balance:.2f}"

    except Exception as e:
        logger.error(f"Error collecting change: {e}")
        _safe_rollback(conn)
        return False, f"Error: {str(e)}"
    finally:
        _safe_close(cur, conn)


def write_off_change(change_id, reason="Written off - overdue > 2 months"):
    """
    Write off a change: zero its balance, mark as WRITTEN_OFF and record reason.
    """
    conn = None
    cur = None
    try:
        conn = get_db_connection()
        if conn is None:
            return False, "Database connection failed"

        cur = conn.cursor()
        cur.execute("""
            SELECT status, balance FROM floating_changes WHERE change_id = %s
        """, (change_id,))
        record = cur.fetchone()

        if not record:
            return False, "Change record not found"

        status, balance = record

        if status == "WRITTEN_OFF":
            return False, "This change is already written off"

        if float(balance) <= 0:
            return False, "This change has no balance to write off"

        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cur.execute("""
            UPDATE floating_changes
            SET balance = 0,
                status = 'WRITTEN_OFF',
                written_off_at = %s,
                written_off_reason = %s,
                updated_at = %s
            WHERE change_id = %s
        """, (now, reason, now, change_id))

        conn.commit()
        _clear_floating_cache()
        return True, f"Change {change_id} written off. Reason: {reason}"

    except Exception as e:
        logger.error(f"Error writing off change: {e}")
        _safe_rollback(conn)
        return False, f"Error: {str(e)}"
    finally:
        _safe_close(cur, conn)


def recover_written_off_change(change_id, amount, note="Recovery collection"):
    """
    Record a recovery collection against a WRITTEN_OFF change.
    - If the recovered amount covers the original balance, the row is DELETED.
    - Otherwise, the amount is recorded and a note is appended to written_off_reason.
    Returns (success, message).
    """
    valid, amount_clean, msg = validate_amount(amount)
    if not valid:
        return False, f"Invalid amount: {msg}"
    if amount_clean <= 0:
        return False, "Amount must be greater than 0"

    conn = None
    cur = None
    try:
        conn = get_db_connection()
        if conn is None:
            return False, "Database connection failed"

        cur = conn.cursor()
        cur.execute("""
            SELECT status, amount, amount_collected, written_off_reason, change_id
            FROM floating_changes
            WHERE change_id = %s
        """, (change_id,))
        record = cur.fetchone()

        if not record:
            return False, "Change record not found"

        status, original_amount, amount_collected, wo_reason, _ = record

        if status != "WRITTEN_OFF":
            return False, "This change is not in WRITTEN_OFF state"

        original_amount = float(original_amount or 0)
        amount_collected = float(amount_collected or 0)
        remaining = max(original_amount - amount_collected, 0.0)

        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        # ---------- FULL RECOVERY: delete the row ----------
        if amount_clean >= remaining:
            collection_id = f"REC-{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6].upper()}"

            # Log first (cascade will remove it with the parent; kept for parity)
            _try_sql(cur, """
                INSERT INTO floating_change_collections (
                    collection_id, change_id, amount, balance_before,
                    balance_after, note, collected_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
            """, (
                collection_id, change_id, amount_clean,
                remaining, 0.0,
                note or "Recovery collection (full)", now
            ), label="log full change recovery")

            cur.execute("DELETE FROM floating_changes WHERE change_id = %s", (change_id,))

            conn.commit()
            _clear_floating_cache()
            return True, (
                f"Recovery of ${amount_clean:.2f} recorded. "
                f"Full amount recovered — record {change_id} has been removed."
            )

        # ---------- PARTIAL RECOVERY: keep the row ----------
        new_collected = amount_collected + amount_clean
        new_remaining = original_amount - new_collected

        appended_reason = (wo_reason or "").strip()
        recovery_note = (
            f"Recovered ${amount_clean:.2f} on "
            f"{datetime.now().strftime('%Y-%m-%d')}"
            + (f" ({note})" if note else "")
        )
        if appended_reason:
            appended_reason = f"{appended_reason} | {recovery_note}"
        else:
            appended_reason = recovery_note

        cur.execute("""
            UPDATE floating_changes
            SET amount_collected = %s,
                balance = %s,
                written_off_reason = %s,
                updated_at = %s
            WHERE change_id = %s
        """, (new_collected, new_remaining, appended_reason, now, change_id))

        collection_id = f"REC-{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6].upper()}"
        # Savepoint: a failed log insert must NOT undo the UPDATE above
        _try_sql(cur, """
            INSERT INTO floating_change_collections (
                collection_id, change_id, amount, balance_before,
                balance_after, note, collected_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (
            collection_id, change_id, amount_clean,
            new_remaining + amount_clean, new_remaining,
            note or "Recovery collection (partial)", now
        ), label="log partial change recovery")

        conn.commit()
        _clear_floating_cache()
        return True, (
            f"Recovery of ${amount_clean:.2f} recorded. "
            f"Remaining unrecovered: ${new_remaining:.2f}."
        )

    except Exception as e:
        logger.error(f"Error recovering written off change: {e}")
        _safe_rollback(conn)
        return False, f"Error: {str(e)}"
    finally:
        _safe_close(cur, conn)


def write_off_credit(credit_id, reason="Bad debt - overdue > 2 months"):
    """
    Write off a credit as a bad debt: zero its balance, mark as BAD_DEBT.
    """
    conn = None
    cur = None
    try:
        conn = get_db_connection()
        if conn is None:
            return False, "Database connection failed"

        cur = conn.cursor()
        cur.execute("""
            SELECT status, balance FROM floating_credits WHERE credit_id = %s
        """, (credit_id,))
        record = cur.fetchone()

        if not record:
            return False, "Credit record not found"

        status, balance = record

        if status in ("WRITTEN_OFF", "BAD_DEBT"):
            return False, "This credit is already written off / bad debt"

        if float(balance) <= 0:
            return False, "This credit has no balance to write off"

        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cur.execute("""
            UPDATE floating_credits
            SET balance = 0,
                status = 'BAD_DEBT',
                written_off_at = %s,
                written_off_reason = %s,
                updated_at = %s
            WHERE credit_id = %s
        """, (now, reason, now, credit_id))

        conn.commit()
        _clear_floating_cache()
        return True, f"Credit {credit_id} marked as BAD DEBT. Reason: {reason}"

    except Exception as e:
        logger.error(f"Error writing off credit: {e}")
        _safe_rollback(conn)
        return False, f"Error: {str(e)}"
    finally:
        _safe_close(cur, conn)


def recover_bad_debt_credit(credit_id, amount, payment_method="CASH", note="Recovery payment"):
    """
    Record a recovery payment against a BAD_DEBT / WRITTEN_OFF credit.
    - If the recovered amount covers the original amount, the row is DELETED.
    - Otherwise, the amount is recorded and a note is appended to written_off_reason.
    Returns (success, message).
    """
    valid, amount_clean, msg = validate_amount(amount)
    if not valid:
        return False, f"Invalid amount: {msg}"
    if amount_clean <= 0:
        return False, "Amount must be greater than 0"

    conn = None
    cur = None
    try:
        conn = get_db_connection()
        if conn is None:
            return False, "Database connection failed"

        cur = conn.cursor()
        cur.execute("""
            SELECT status, amount, amount_paid, written_off_reason
            FROM floating_credits
            WHERE credit_id = %s
        """, (credit_id,))
        record = cur.fetchone()

        if not record:
            return False, "Credit record not found"

        status, original_amount, amount_paid, wo_reason = record

        if status not in ("BAD_DEBT", "WRITTEN_OFF"):
            return False, "This credit is not in BAD_DEBT / WRITTEN_OFF state"

        original_amount = float(original_amount or 0)
        amount_paid = float(amount_paid or 0)
        remaining = max(original_amount - amount_paid, 0.0)

        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        # ---------- FULL RECOVERY: delete the row ----------
        if amount_clean >= remaining:
            payment_id = f"REC-{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6].upper()}"

            _try_sql(cur, """
                INSERT INTO floating_credit_payments (
                    payment_id, credit_id, amount, balance_before,
                    balance_after, payment_method, note, paid_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """, (
                payment_id, credit_id, amount_clean,
                remaining, 0.0,
                payment_method, note or "Recovery payment (full)", now
            ), label="log full credit recovery")

            cur.execute("DELETE FROM floating_credits WHERE credit_id = %s", (credit_id,))

            conn.commit()
            _clear_floating_cache()
            return True, (
                f"Recovery payment of ${amount_clean:.2f} recorded. "
                f"Full amount recovered — credit {credit_id} has been removed."
            )

        # ---------- PARTIAL RECOVERY: keep the row ----------
        new_paid = amount_paid + amount_clean
        new_remaining = original_amount - new_paid

        appended_reason = (wo_reason or "").strip()
        recovery_note = (
            f"Recovered ${amount_clean:.2f} on "
            f"{datetime.now().strftime('%Y-%m-%d')}"
            + (f" ({note})" if note else "")
        )
        if appended_reason:
            appended_reason = f"{appended_reason} | {recovery_note}"
        else:
            appended_reason = recovery_note

        cur.execute("""
            UPDATE floating_credits
            SET amount_paid = %s,
                balance = %s,
                written_off_reason = %s,
                updated_at = %s
            WHERE credit_id = %s
        """, (new_paid, new_remaining, appended_reason, now, credit_id))

        payment_id = f"REC-{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6].upper()}"
        # Savepoint: a failed log insert must NOT undo the UPDATE above
        _try_sql(cur, """
            INSERT INTO floating_credit_payments (
                payment_id, credit_id, amount, balance_before,
                balance_after, payment_method, note, paid_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """, (
            payment_id, credit_id, amount_clean,
            new_remaining + amount_clean, new_remaining,
            payment_method, note or "Recovery payment (partial)", now
        ), label="log partial credit recovery")

        conn.commit()
        _clear_floating_cache()
        return True, (
            f"Recovery payment of ${amount_clean:.2f} recorded. "
            f"Remaining unrecovered: ${new_remaining:.2f}."
        )

    except Exception as e:
        logger.error(f"Error recovering bad debt credit: {e}")
        _safe_rollback(conn)
        return False, f"Error: {str(e)}"
    finally:
        _safe_close(cur, conn)


def auto_flag_overdue_records(branch_id=None):
    """
    Automatically flag any change or credit that has been overdue for
    BAD_DEBT_DAYS_THRESHOLD days (60 days = ~2 months) as WRITTEN_OFF / BAD_DEBT.
    """
    if branch_id is None:
        branch_id = get_current_branch()

    result = {"changes_flagged": 0, "credits_flagged": 0}

    conn = None
    cur = None
    try:
        conn = get_db_connection()
        if conn is None:
            return result

        cur = conn.cursor()
        cutoff_date = (datetime.now() - timedelta(days=BAD_DEBT_DAYS_THRESHOLD)).strftime("%Y-%m-%d")
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        # Each UPDATE runs in its own savepoint so one failing does not
        # undo the other.
        if _try_sql(cur, """
            UPDATE floating_changes
            SET status = 'WRITTEN_OFF',
                balance = 0,
                written_off_at = %s,
                written_off_reason = 'Auto write-off: overdue > 2 months',
                updated_at = %s
            WHERE branch_id = %s
              AND status IN ('UNCOLLECTED', 'PARTIAL_COLLECTED')
              AND COALESCE(balance, 0) > 0
              AND expected_collection_date IS NOT NULL
              AND expected_collection_date::date <= %s
        """, (now, now, branch_id, cutoff_date), label="auto write-off changes"):
            result["changes_flagged"] = cur.rowcount or 0

        if _try_sql(cur, """
            UPDATE floating_credits
            SET status = 'BAD_DEBT',
                balance = 0,
                written_off_at = %s,
                written_off_reason = 'Auto bad debt: overdue > 2 months',
                updated_at = %s
            WHERE branch_id = %s
              AND status IN ('ACTIVE', 'PARTIAL_PAID')
              AND COALESCE(balance, 0) > 0
              AND expected_repayment_date IS NOT NULL
              AND expected_repayment_date::date <= %s
        """, (now, now, branch_id, cutoff_date), label="auto bad debt credits"):
            result["credits_flagged"] = cur.rowcount or 0

        conn.commit()

        if result["changes_flagged"] or result["credits_flagged"]:
            _clear_floating_cache()

        return result

    except Exception as e:
        logger.error(f"Error auto-flagging overdue records: {e}")
        _safe_rollback(conn)
        return {"changes_flagged": 0, "credits_flagged": 0}
    finally:
        _safe_close(cur, conn)


def get_change_records(branch_id=None, status=None, date_from=None, date_to=None, customer_name=None):
    if branch_id is None:
        branch_id = get_current_branch()

    conn = None
    cur = None
    try:
        conn = get_db_connection()
        if conn is None:
            return pd.DataFrame()

        cur = conn.cursor()

        query = """
            SELECT
                c.*,
                (SELECT COUNT(*) FROM floating_change_collections WHERE change_id = c.change_id) as collection_count,
                (SELECT COALESCE(SUM(amount), 0) FROM floating_change_collections WHERE change_id = c.change_id) as total_collected_sum
            FROM floating_changes c
            WHERE c.branch_id = %s
        """
        params = [branch_id]

        if status and status != "ALL":
            query += " AND c.status = %s"
            params.append(status)

        if customer_name:
            query += " AND c.customer_name ILIKE %s"
            params.append(f"%{customer_name}%")

        if date_from:
            query += " AND c.created_at::date >= %s"
            params.append(date_from)

        if date_to:
            query += " AND c.created_at::date <= %s"
            params.append(date_to)

        query += " ORDER BY c.created_at DESC"

        cur.execute(query, params)
        rows = cur.fetchall()

        if rows:
            col_names = [desc[0] for desc in cur.description]
            df = pd.DataFrame(rows, columns=col_names)
            for col in ["amount", "amount_collected", "balance"]:
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0)
            return df

        return pd.DataFrame()

    except Exception as e:
        logger.error(f"Error getting change records: {e}")
        return pd.DataFrame()
    finally:
        _safe_close(cur, conn)


def get_change_summary(branch_id=None):
    if branch_id is None:
        branch_id = get_current_branch()

    df = get_change_records(branch_id=branch_id)

    if df.empty:
        return {
            "total_change": 0, "total_collected": 0, "total_balance": 0,
            "uncollected_count": 0, "partial_count": 0, "collected_count": 0,
            "written_off_count": 0, "total_count": 0
        }

    if 'status' in df.columns:
        uncollected_count = len(df[df["status"] == "UNCOLLECTED"])
        partial_count = len(df[df["status"] == "PARTIAL_COLLECTED"])
        collected_count = len(df[df["status"] == "COLLECTED"])
        written_off_count = len(df[df["status"] == "WRITTEN_OFF"])
        live_df = df[df["status"] != "WRITTEN_OFF"]
    else:
        uncollected_count = partial_count = collected_count = written_off_count = 0
        live_df = df

    # Balance counts only live (not written-off) rows: a written-off row's
    # balance after partial recovery is unrecovered loss, not live balance.
    live_balance = (
        float(live_df["balance"].sum()) if "balance" in live_df.columns else 0
    )

    return {
        "total_change": float(df["amount"].sum()) if "amount" in df.columns else 0,
        "total_collected": float(df["amount_collected"].sum()) if "amount_collected" in df.columns else 0,
        "total_balance": live_balance,
        "uncollected_count": uncollected_count,
        "partial_count": partial_count,
        "collected_count": collected_count,
        "written_off_count": written_off_count,
        "total_count": len(df)
    }


def get_change_records_for_table(branch_id=None, status=None, date_from=None, date_to=None, customer_name=None):
    df = get_change_records(branch_id, status, date_from, date_to, customer_name)

    if df.empty:
        return pd.DataFrame()

    display_df = df.copy()

    if 'created_at' in display_df.columns:
        display_df['Date'] = pd.to_datetime(display_df['created_at']).dt.strftime('%Y-%m-%d %H:%M')
    else:
        display_df['Date'] = 'N/A'

    def get_status_display(status):
        if status == 'COLLECTED':
            return 'Collected'
        elif status == 'PARTIAL_COLLECTED':
            return 'Partial'
        elif status == 'WRITTEN_OFF':
            return 'Written Off'
        else:
            return 'Uncollected'

    display_df['Status'] = display_df['status'].apply(get_status_display)

    display_df = display_df.rename(columns={
        'customer_name': 'Customer',
        'amount': 'Amount',
        'amount_collected': 'Collected',
        'balance': 'Balance',
        'change_id': 'ID',
        'description': 'Description'
    })

    cols = ['Date', 'Customer', 'Description', 'Amount', 'Collected', 'Balance', 'Status', 'ID']
    display_df = display_df[[c for c in cols if c in display_df.columns]]

    return display_df


# ==============================
# CREDIT MANAGEMENT
# ==============================

def create_credit_record(customer_name, amount, credit_type="WORKMATE_LOAN", description="", phone="", expected_repayment=None, branch_id=None):
    """
    Create a credit record. If an existing ACTIVE or PARTIAL_PAID credit
    exists for the same customer, auto-merge by adding the amount,
    recalculating balance, and appending the description.

    DENIES the credit if the customer already has an unresolved
    BAD_DEBT / WRITTEN_OFF credit on this branch.
    """
    if branch_id is None:
        branch_id = get_current_branch()

    valid, msg = validate_customer_name(customer_name)
    if not valid:
        return False, f"Invalid customer name: {msg}", None

    valid, amount_clean, msg = validate_amount(amount)
    if not valid:
        return False, f"Invalid amount: {msg}", None
    if amount_clean <= 0:
        return False, "Amount must be greater than 0", None

    if phone:
        valid, phone_clean, msg = validate_phone(phone)
        if not valid:
            return False, f"Invalid phone: {msg}", None
        phone = phone_clean

    if description:
        valid, desc_clean = validate_description(description, 500, 0)
        if not valid:
            return False, f"Invalid description: {desc_clean}", None
        description = desc_clean

    if credit_type not in CREDIT_TYPES:
        credit_type = "OTHER"

    customer_key = str(customer_name).strip()

    # ---------------- BAD-DEBT BLOCK ----------------
    blocked, block_reason = is_customer_in_bad_debt(customer_key, branch_id=branch_id)
    if blocked:
        logger.info(f"Credit DENIED for {customer_key}: {block_reason}")
        return False, f"Credit DENIED: {block_reason}", None
    # ------------------------------------------------

    conn = None
    cur = None
    try:
        conn = get_db_connection()
        if conn is None:
            return False, "Database connection failed", None

        cur = conn.cursor()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        cur.execute("""
            SELECT credit_id, amount, amount_paid, balance, description, phone,
                   credit_type, expected_repayment_date
            FROM floating_credits
            WHERE branch_id = %s
              AND LOWER(TRIM(customer_name)) = LOWER(TRIM(%s))
              AND status IN ('ACTIVE', 'PARTIAL_PAID')
              AND COALESCE(balance, 0) > 0
            ORDER BY created_at DESC
            LIMIT 1
        """, (branch_id, customer_key))

        existing = cur.fetchone()

        if existing:
            (existing_credit_id, old_amount, old_paid, old_balance, old_desc,
             old_phone, old_credit_type, old_expected) = existing

            old_amount = float(old_amount)
            old_paid = float(old_paid)
            old_balance = float(old_balance)

            if old_desc and description:
                combined_desc = f"{old_desc} | {description}"
            elif old_desc:
                combined_desc = old_desc
            else:
                combined_desc = description

            merged_phone = phone if phone else (old_phone or "")
            merged_type = credit_type if credit_type and credit_type != "OTHER" else (old_credit_type or "OTHER")

            merged_expected = old_expected
            if expected_repayment:
                if old_expected:
                    try:
                        d_old = pd.to_datetime(old_expected).date()
                        d_new = pd.to_datetime(expected_repayment).date()
                        merged_expected = min(d_old, d_new)
                    except Exception:
                        merged_expected = expected_repayment
                else:
                    merged_expected = expected_repayment

            new_amount = old_amount + amount_clean
            new_balance = old_balance + amount_clean

            cur.execute("""
                UPDATE floating_credits
                SET amount = %s,
                    balance = %s,
                    description = %s,
                    phone = %s,
                    credit_type = %s,
                    expected_repayment_date = %s,
                    updated_at = %s
                WHERE credit_id = %s
            """, (
                new_amount, new_balance, combined_desc, merged_phone,
                merged_type, merged_expected, now, existing_credit_id
            ))

            conn.commit()
            _clear_floating_cache()
            return (
                True,
                f"Credit MERGED for {customer_key}. New total: ${new_amount:.2f}, "
                f"Paid: ${old_paid:.2f}, Balance: ${new_balance:.2f}",
                existing_credit_id
            )

        credit_id = f"CRD-{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6].upper()}"

        cur.execute("""
            INSERT INTO floating_credits (
                credit_id, branch_id, customer_name, phone, amount,
                amount_paid, balance, status, credit_type, description,
                expected_repayment_date, created_at, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """, (
            credit_id, branch_id, customer_key, phone,
            amount_clean, 0.0, amount_clean, "ACTIVE",
            credit_type, description, expected_repayment, now, now
        ))

        conn.commit()
        _clear_floating_cache()
        return True, f"Credit recorded successfully. ID: {credit_id}", credit_id

    except Exception as e:
        logger.error(f"Error creating credit record: {e}")
        _safe_rollback(conn)
        return False, f"Error: {str(e)}", None
    finally:
        _safe_close(cur, conn)


def record_credit_payment(
    credit_id,
    amount,
    payment_note="",
    payment_method="CASH",
    return_details=False,
):
    """Record a normal credit repayment.

    Backward compatibility:
        The default return remains (success, message), exactly as before.

    Receipt support:
        Pass return_details=True to receive (success, message, details), where
        details contains the actual persisted payment ID and database values.
    """
    valid, amount_clean, msg = validate_amount(amount)
    if not valid:
        return False, f"Invalid amount: {msg}"
    if amount_clean <= 0:
        return False, "Amount must be greater than 0"

    conn = None
    cur = None
    try:
        conn = get_db_connection()
        if conn is None:
            return False, "Database connection failed"

        cur = conn.cursor()

        cur.execute("""
            SELECT
                status, balance, amount_paid, amount, customer_name,
                phone, description, credit_type
            FROM floating_credits
            WHERE credit_id = %s
            FOR UPDATE
        """, (credit_id,))
        record = cur.fetchone()

        if not record:
            return False, "Credit record not found"

        (
            status, current_balance, current_paid, original_amount,
            customer_name, customer_phone, credit_description, credit_type
        ) = record

        if status == "PAID":
            return False, "This credit has already been fully paid"

        if status in ("WRITTEN_OFF", "BAD_DEBT"):
            return False, "This credit has been written off / bad debt. Use Recovery Payment instead."

        current_balance = float(current_balance)
        current_paid = float(current_paid)

        if amount_clean > current_balance:
            amount_clean = current_balance

        new_balance = current_balance - amount_clean
        new_paid = current_paid + amount_clean

        if new_balance <= 0:
            status = "PAID"
            new_balance = 0
        else:
            status = "PARTIAL_PAID"

        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        cur.execute("""
            UPDATE floating_credits
            SET amount_paid = %s, balance = %s, status = %s, updated_at = %s
            WHERE credit_id = %s
        """, (new_paid, new_balance, status, now, credit_id))

        payment_id = f"PAY-{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6].upper()}"
        saved_note = payment_note or "Credit payment"
        cur.execute("""
            INSERT INTO floating_credit_payments (
                payment_id, credit_id, amount, balance_before,
                balance_after, total_paid_after, original_amount,
                payment_method, note, paid_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """, (
            payment_id, credit_id, amount_clean,
            current_balance, new_balance, new_paid, original_amount,
            payment_method, saved_note, now
        ))

        conn.commit()
        _clear_floating_cache()

        message = f"Payment of {amount_clean:.2f} recorded. Remaining: {new_balance:.2f}"
        if return_details:
            details = {
                "payment_id": payment_id,
                "credit_id": credit_id,
                "customer_name": customer_name or "",
                "phone": customer_phone or "",
                "description": credit_description or "",
                "credit_type": credit_type or "",
                "original_amount": float(original_amount or 0),
                "payment_amount": float(amount_clean),
                "total_paid": float(new_paid),
                "balance_before": float(current_balance),
                "balance_after": float(new_balance),
                "payment_method": payment_method or "CASH",
                "note": saved_note,
                "paid_at": now,
                "status": status,
            }
            return True, message, details

        return True, message

    except Exception as e:
        logger.error(f"Error recording credit payment: {e}")
        _safe_rollback(conn)
        return False, f"Error: {str(e)}"
    finally:
        _safe_close(cur, conn)



def get_credit_payment_receipt_data(payment_id):
    """Retrieve the persisted details for a credit payment receipt.

    Returns a dictionary for the supplied payment ID, or None when it cannot
    be found. This reads the payment ledger rather than reconstructing values
    from the current credit balance, which may have changed since payment.
    """
    if not payment_id:
        return None

    conn = None
    cur = None
    try:
        conn = get_db_connection()
        if conn is None:
            logger.error("Database connection failed while retrieving payment receipt")
            return None

        cur = conn.cursor()
        cur.execute("""
            SELECT
                p.payment_id,
                p.credit_id,
                c.customer_name,
                c.phone,
                c.description,
                c.credit_type,
                p.original_amount,
                p.amount AS payment_amount,
                p.total_paid_after,
                p.balance_before,
                p.balance_after,
                p.payment_method,
                p.note,
                p.paid_at,
                c.status
            FROM floating_credit_payments p
            LEFT JOIN floating_credits c ON c.credit_id = p.credit_id
            WHERE p.payment_id = %s
            LIMIT 1
        """, (payment_id,))
        row = cur.fetchone()
        if not row:
            return None

        columns = [
            "payment_id", "credit_id", "customer_name", "phone",
            "description", "credit_type", "original_amount",
            "payment_amount", "total_paid", "balance_before",
            "balance_after", "payment_method", "note", "paid_at", "status"
        ]
        result = dict(zip(columns, row))
        for key in (
            "original_amount", "payment_amount", "total_paid",
            "balance_before", "balance_after"
        ):
            result[key] = float(result[key] or 0)
        result["customer_name"] = result.get("customer_name") or ""
        result["phone"] = result.get("phone") or ""
        result["description"] = result.get("description") or ""
        result["credit_type"] = result.get("credit_type") or ""
        result["payment_method"] = result.get("payment_method") or "CASH"
        result["note"] = result.get("note") or ""
        return result

    except Exception as e:
        logger.error(f"Error retrieving credit payment receipt {payment_id}: {e}")
        return None
    finally:
        _safe_close(cur, conn)

def get_credit_records(branch_id=None, status=None, credit_type=None, date_from=None, date_to=None, customer_name=None):
    if branch_id is None:
        branch_id = get_current_branch()

    conn = None
    cur = None
    try:
        conn = get_db_connection()
        if conn is None:
            return pd.DataFrame()

        cur = conn.cursor()

        query = """
            SELECT
                c.*,
                (SELECT COUNT(*) FROM floating_credit_payments WHERE credit_id = c.credit_id) as payment_count,
                (SELECT COALESCE(SUM(amount), 0) FROM floating_credit_payments WHERE credit_id = c.credit_id) as total_paid_sum
            FROM floating_credits c
            WHERE c.branch_id = %s
        """
        params = [branch_id]

        if status and status != "ALL":
            query += " AND c.status = %s"
            params.append(status)

        if credit_type and credit_type != "ALL":
            query += " AND c.credit_type = %s"
            params.append(credit_type)

        if customer_name:
            query += " AND c.customer_name ILIKE %s"
            params.append(f"%{customer_name}%")

        if date_from:
            query += " AND c.created_at::date >= %s"
            params.append(date_from)

        if date_to:
            query += " AND c.created_at::date <= %s"
            params.append(date_to)

        query += " ORDER BY c.created_at DESC"

        cur.execute(query, params)
        rows = cur.fetchall()

        if rows:
            col_names = [desc[0] for desc in cur.description]
            df = pd.DataFrame(rows, columns=col_names)
            for col in ["amount", "amount_paid", "balance"]:
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0)
            return df

        return pd.DataFrame()

    except Exception as e:
        logger.error(f"Error getting credit records: {e}")
        return pd.DataFrame()
    finally:
        _safe_close(cur, conn)


def get_credit_records_for_table(branch_id=None, status=None, credit_type=None, date_from=None, date_to=None, customer_name=None):
    df = get_credit_records(branch_id, status, credit_type, date_from, date_to, customer_name)

    if df.empty:
        return pd.DataFrame()

    display_df = df.copy()

    if 'created_at' in display_df.columns:
        display_df['Date'] = pd.to_datetime(display_df['created_at']).dt.strftime('%Y-%m-%d %H:%M')
    else:
        display_df['Date'] = 'N/A'

    today = datetime.now().date()

    def get_status_display(row):
        status = row.get('status', 'ACTIVE')
        expected = row.get('expected_repayment_date')

        if status in ['PAID', 'WRITTEN_OFF', 'BAD_DEBT']:
            return status
        elif expected and pd.notna(expected):
            try:
                due_date = pd.to_datetime(expected).date()
                if due_date < today:
                    days = (today - due_date).days
                    return f'OVERDUE ({days}d)'
            except Exception:
                pass
        return status

    display_df['Status_Display'] = display_df.apply(get_status_display, axis=1)

    display_df = display_df.rename(columns={
        'customer_name': 'Customer',
        'amount': 'Amount',
        'amount_paid': 'Paid',
        'balance': 'Balance',
        'credit_type': 'Type',
        'expected_repayment_date': 'Due Date',
        'credit_id': 'ID',
        'description': 'Description'
    })

    cols = ['Date', 'Customer', 'Description', 'Amount', 'Paid', 'Balance', 'Type', 'Due Date', 'Status_Display', 'ID']
    display_df = display_df[[c for c in cols if c in display_df.columns]]

    return display_df


def get_credit_summary(branch_id=None):
    if branch_id is None:
        branch_id = get_current_branch()

    df = get_credit_records(branch_id=branch_id)

    if df.empty:
        return {
            "total_credit": 0, "total_paid": 0, "total_balance": 0,
            "active_count": 0, "partial_count": 0, "paid_count": 0,
            "overdue_count": 0, "written_off_count": 0, "bad_debt_count": 0, "total_count": 0
        }

    today = datetime.now().date()

    if 'status' in df.columns:
        active_count = len(df[df["status"] == "ACTIVE"])
        partial_count = len(df[df["status"] == "PARTIAL_PAID"])
        paid_count = len(df[df["status"] == "PAID"])
        written_off_count = len(df[df["status"] == "WRITTEN_OFF"])
        bad_debt_count = len(df[df["status"] == "BAD_DEBT"])
        live_df = df[~df["status"].isin(["WRITTEN_OFF", "BAD_DEBT"])]
    else:
        active_count = partial_count = paid_count = written_off_count = bad_debt_count = 0
        live_df = df

    overdue_count = 0
    if 'expected_repayment_date' in df.columns and 'status' in df.columns:
        for _, row in df.iterrows():
            status = row.get('status', '')
            expected_date = row.get('expected_repayment_date')

            if status in ['PAID', 'WRITTEN_OFF', 'BAD_DEBT']:
                continue

            if expected_date and pd.notna(expected_date):
                try:
                    due_date = pd.to_datetime(expected_date).date()
                    if due_date < today:
                        overdue_count += 1
                except Exception:
                    pass

    # Balance counts only live rows (not written-off / bad debt)
    live_balance = (
        float(live_df["balance"].sum()) if "balance" in live_df.columns else 0
    )

    return {
        "total_credit": float(df["amount"].sum()) if "amount" in df.columns else 0,
        "total_paid": float(df["amount_paid"].sum()) if "amount_paid" in df.columns else 0,
        "total_balance": live_balance,
        "active_count": active_count,
        "partial_count": partial_count,
        "paid_count": paid_count,
        "overdue_count": overdue_count,
        "written_off_count": written_off_count,
        "bad_debt_count": bad_debt_count,
        "total_count": len(df)
    }


def get_overdue_credits(branch_id=None, days=30):
    """
    Credits whose due date is in the past (ACTIVE / PARTIAL_PAID only).
    NOTE: `days` is kept for backward compatibility but is not used as a
    minimum - every past-due credit is returned, with `days_overdue` added.
    """
    if branch_id is None:
        branch_id = get_current_branch()

    today = datetime.now().strftime("%Y-%m-%d")

    conn = None
    cur = None
    try:
        conn = get_db_connection()
        if conn is None:
            return pd.DataFrame()

        cur = conn.cursor()

        cur.execute("""
            SELECT * FROM floating_credits
            WHERE branch_id = %s
            AND status IN ('ACTIVE', 'PARTIAL_PAID')
            AND expected_repayment_date IS NOT NULL
            AND expected_repayment_date::date < %s
            ORDER BY expected_repayment_date ASC
        """, (branch_id, today))
        rows = cur.fetchall()

        if rows:
            col_names = [desc[0] for desc in cur.description]
            df = pd.DataFrame(rows, columns=col_names)
            for col in ["amount", "amount_paid", "balance"]:
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0)

            df['days_overdue'] = (datetime.now() - pd.to_datetime(df['expected_repayment_date'])).dt.days
            return df

        return pd.DataFrame()

    except Exception as e:
        logger.error(f"Error getting overdue credits: {e}")
        return pd.DataFrame()
    finally:
        _safe_close(cur, conn)


def get_overdue_changes(branch_id=None):
    """Return changes whose expected_collection_date is in the past and balance > 0."""
    if branch_id is None:
        branch_id = get_current_branch()

    today = datetime.now().strftime("%Y-%m-%d")

    conn = None
    cur = None
    try:
        conn = get_db_connection()
        if conn is None:
            return pd.DataFrame()

        cur = conn.cursor()
        cur.execute("""
            SELECT * FROM floating_changes
            WHERE branch_id = %s
              AND status IN ('UNCOLLECTED', 'PARTIAL_COLLECTED')
              AND COALESCE(balance, 0) > 0
              AND expected_collection_date IS NOT NULL
              AND expected_collection_date::date < %s
            ORDER BY expected_collection_date ASC
        """, (branch_id, today))
        rows = cur.fetchall()

        if rows:
            col_names = [desc[0] for desc in cur.description]
            df = pd.DataFrame(rows, columns=col_names)
            for col in ["amount", "amount_collected", "balance"]:
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0)
            df['days_overdue'] = (datetime.now() - pd.to_datetime(df['expected_collection_date'])).dt.days
            return df

        return pd.DataFrame()

    except Exception as e:
        logger.error(f"Error getting overdue changes: {e}")
        return pd.DataFrame()
    finally:
        _safe_close(cur, conn)


def get_written_off_changes(branch_id=None):
    """Return all changes that have been written off (manual or auto)."""
    if branch_id is None:
        branch_id = get_current_branch()

    conn = None
    cur = None
    try:
        conn = get_db_connection()
        if conn is None:
            return pd.DataFrame()

        cur = conn.cursor()
        cur.execute("""
            SELECT change_id, customer_name, phone, amount, amount_collected,
                   balance, status, description, expected_collection_date,
                   written_off_at, written_off_reason, created_at, updated_at
            FROM floating_changes
            WHERE branch_id = %s
              AND status = 'WRITTEN_OFF'
            ORDER BY written_off_at DESC NULLS LAST, updated_at DESC
        """, (branch_id,))
        rows = cur.fetchall()

        if rows:
            col_names = [desc[0] for desc in cur.description]
            df = pd.DataFrame(rows, columns=col_names)
            for col in ["amount", "amount_collected", "balance"]:
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0)
            return df

        return pd.DataFrame()

    except Exception as e:
        logger.error(f"Error getting written off changes: {e}")
        return pd.DataFrame()
    finally:
        _safe_close(cur, conn)


def get_bad_debt_credits(branch_id=None):
    """Return all credits marked as BAD_DEBT or WRITTEN_OFF."""
    if branch_id is None:
        branch_id = get_current_branch()

    conn = None
    cur = None
    try:
        conn = get_db_connection()
        if conn is None:
            return pd.DataFrame()

        cur = conn.cursor()
        cur.execute("""
            SELECT credit_id, customer_name, phone, amount, amount_paid,
                   balance, status, credit_type, description,
                   expected_repayment_date, written_off_at, written_off_reason,
                   created_at, updated_at
            FROM floating_credits
            WHERE branch_id = %s
              AND status IN ('BAD_DEBT', 'WRITTEN_OFF')
            ORDER BY written_off_at DESC NULLS LAST, updated_at DESC
        """, (branch_id,))
        rows = cur.fetchall()

        if rows:
            col_names = [desc[0] for desc in cur.description]
            df = pd.DataFrame(rows, columns=col_names)
            for col in ["amount", "amount_paid", "balance"]:
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0)
            return df

        return pd.DataFrame()

    except Exception as e:
        logger.error(f"Error getting bad debt credits: {e}")
        return pd.DataFrame()
    finally:
        _safe_close(cur, conn)


# ==============================
# GAS SALES
# ==============================

def create_gas_sale(customer_name, amount_paid, price_per_kg, description="", phone="", branch_id=None):
    """
    Record a gas sale. KGs are calculated as amount_paid / price_per_kg.
    Returns (success, message, gas_sale_id).
    `phone` is optional and is stored with the sale.
    """
    if branch_id is None:
        branch_id = get_current_branch()

    valid, name_or_msg = validate_customer_name(customer_name)
    if not valid:
        return False, f"Invalid customer name: {name_or_msg}", None
    customer_key = name_or_msg  # stripped name

    valid, amount_clean, msg = validate_amount(amount_paid)
    if not valid:
        return False, f"Invalid amount: {msg}", None
    if amount_clean <= 0:
        return False, "Amount must be greater than 0", None

    valid, price, msg = validate_amount(price_per_kg)
    if not valid:
        return False, f"Invalid price: {msg}", None
    if price <= 0:
        return False, "Price must be greater than 0", None

    kgs_calculated = amount_clean / price

    if phone:
        valid, phone_clean, msg = validate_phone(phone)
        if not valid:
            return False, f"Invalid phone: {msg}", None
        phone = phone_clean
    else:
        phone = ""

    if description:
        valid, desc_clean = validate_description(description, 500, 0)
        if not valid:
            return False, f"Invalid description: {desc_clean}", None
        description = desc_clean

    conn = None
    cur = None
    try:
        conn = get_db_connection()
        if conn is None:
            return False, "Database connection failed", None

        cur = conn.cursor()

        gas_sale_id = f"GAS-{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6].upper()}"
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        cur.execute("""
            INSERT INTO floating_gas_sales (
                gas_sale_id, branch_id, customer_name, phone, kgs,
                price_per_kg, total_amount, description,
                sale_date, created_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """, (
            gas_sale_id, branch_id, customer_key, phone,
            kgs_calculated, price, amount_clean, description,
            now, now
        ))

        conn.commit()
        _clear_floating_cache()
        return True, f"Gas sale recorded. KGs: {kgs_calculated:.2f} at ${price:.2f}/KG", gas_sale_id

    except Exception as e:
        logger.error(f"Error recording gas sale: {e}")
        _safe_rollback(conn)
        return False, f"Error: {str(e)}", None
    finally:
        _safe_close(cur, conn)


def get_gas_sales(branch_id=None, date_from=None, date_to=None, customer_name=None):
    if branch_id is None:
        branch_id = get_current_branch()

    conn = None
    cur = None
    try:
        conn = get_db_connection()
        if conn is None:
            return pd.DataFrame()

        cur = conn.cursor()

        query = "SELECT * FROM floating_gas_sales WHERE branch_id = %s"
        params = [branch_id]

        if customer_name:
            query += " AND customer_name ILIKE %s"
            params.append(f"%{customer_name}%")

        if date_from:
            query += " AND sale_date::date >= %s"
            params.append(date_from)

        if date_to:
            query += " AND sale_date::date <= %s"
            params.append(date_to)

        query += " ORDER BY sale_date DESC"

        cur.execute(query, params)
        rows = cur.fetchall()

        if rows:
            col_names = [desc[0] for desc in cur.description]
            df = pd.DataFrame(rows, columns=col_names)
            for col in ["kgs", "price_per_kg", "total_amount"]:
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0)
            return df

        return pd.DataFrame()

    except Exception as e:
        logger.error(f"Error getting gas sales: {e}")
        return pd.DataFrame()
    finally:
        _safe_close(cur, conn)


def get_gas_sales_summary(branch_id=None):
    if branch_id is None:
        branch_id = get_current_branch()

    df = get_gas_sales(branch_id=branch_id)

    if df.empty:
        return {"total_kgs": 0, "total_amount": 0, "total_count": 0}

    return {
        "total_kgs": float(df["kgs"].sum()) if "kgs" in df.columns else 0,
        "total_amount": float(df["total_amount"].sum()) if "total_amount" in df.columns else 0,
        "total_count": len(df)
    }


# Export all functions
__all__ = [
    'create_change_record', 'collect_change', 'write_off_change', 'recover_written_off_change',
    'get_change_records', 'get_change_summary', 'get_overdue_changes', 'get_written_off_changes',
    'CHANGE_STATUSES',
    'get_change_records_for_table',
    'create_credit_record', 'record_credit_payment', 'get_credit_payment_receipt_data', 'write_off_credit', 'recover_bad_debt_credit',
    'get_credit_records', 'get_credit_summary', 'get_overdue_credits', 'get_bad_debt_credits',
    'get_credit_records_for_table',
    'CREDIT_TYPES', 'CREDIT_STATUSES',
    'auto_flag_overdue_records', 'BAD_DEBT_DAYS_THRESHOLD',
    'is_customer_in_bad_debt', 'get_bad_debt_customers',
    'create_gas_sale', 'get_gas_sales', 'get_gas_sales_summary',
    'get_customer_suggestions',
    'get_customer_phone_mapping'
]