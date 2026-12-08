# backend/analytics/debtors_engine.py
# FULLY PostgreSQL-BACKED (no CSV duplication)
# All debtors reads/writes route through backend.core.db_adapter
# so POS credit sales and the Debtors page share the same source of truth.

import pandas as pd
import streamlit as st
from datetime import datetime, timedelta

from backend.core.db_adapter import (
    load_debtors as _pg_load_debtors,
    save_debtors as _pg_save_debtors,
    load_debtor_payments as _pg_load_debtor_payments,
    save_debtor_payments as _pg_save_debtor_payments,
)


# ==============================
# SESSION BRANCH HELPERS
# ==============================
def _get_session_branch():
    try:
        return (
            st.session_state.get("current_branch_code")
            or st.session_state.get("user_branch")
            or "HO"
        )
    except Exception:
        return "HO"


def _scoped(df, branch_id):
    if df is None:
        return pd.DataFrame()
    if df.empty:
        return df
    if "branch_id" not in df.columns:
        df = df.copy()
        df["branch_id"] = str(branch_id)
        return df
    return df[
        df["branch_id"].astype(str).str.upper() == str(branch_id).upper()
    ].copy()


# ==============================
# SAFE CONVERSIONS
# ==============================
def safe_str(value):
    if value is None:
        return ""
    return str(value)


def to_float(value):
    if value is None:
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


# ==============================
# LOAD / SAVE (PostgreSQL)
# ==============================
def load_debtors(branch_id=None):
    """Load debtors from PostgreSQL, branch-scoped."""
    if branch_id is None:
        branch_id = _get_session_branch()

    try:
        df = _pg_load_debtors(branch_id=branch_id)
    except Exception as e:
        print(f"[debtors_engine] load_debtors (pg) failed: {e}")
        df = pd.DataFrame()

    if df is None or df.empty:
        return pd.DataFrame(columns=[
            "debt_id", "branch_id", "date_borrowed", "customer_name", "phone",
            "total_amount", "amount_paid", "balance", "expected_repayment_date",
            "repayment_date", "status", "risk_level", "provision_bad_debt",
            "bad_debt", "notes", "credit_limit", "payment_plan",
            "installment_amount", "installment_frequency", "next_payment_date",
            "payment_history",
        ])

    df = df.copy()

    numeric_cols = [
        "total_amount", "amount_paid", "balance",
        "provision_bad_debt", "bad_debt",
        "credit_limit", "installment_amount",
    ]
    for col in numeric_cols:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0)
        else:
            df[col] = 0

    for col in [
        "credit_limit", "payment_plan", "installment_amount",
        "installment_frequency", "next_payment_date", "payment_history",
        "repayment_date", "notes", "risk_level", "status", "phone",
        "customer_name",
    ]:
        if col not in df.columns:
            df[col] = 0 if col in ("credit_limit", "installment_amount") else ""

    if "branch_id" not in df.columns:
        df["branch_id"] = str(branch_id)

    return df


def save_debtors(df, branch_id=None):
    """Save debtors to PostgreSQL, branch-scoped."""
    if branch_id is None:
        branch_id = _get_session_branch()

    try:
        return _pg_save_debtors(df, branch_id=branch_id)
    except Exception as e:
        print(f"[debtors_engine] save_debtors (pg) failed: {e}")
        return False


def load_payments(branch_id=None):
    """Load debtor payments from PostgreSQL, branch-scoped."""
    if branch_id is None:
        branch_id = _get_session_branch()

    try:
        df = _pg_load_debtor_payments(branch_id=branch_id)
    except Exception as e:
        print(f"[debtors_engine] load_payments (pg) failed: {e}")
        df = pd.DataFrame()

    if df is None or df.empty:
        return pd.DataFrame(columns=[
            "date", "debt_id", "branch_id", "customer_name",
            "amount_paid", "balance_after", "note",
            "receipt_no", "payment_method",
        ])

    df = df.copy()
    if "branch_id" not in df.columns:
        df["branch_id"] = str(branch_id)
    return _scoped(df, branch_id)


def load_debtor_items(branch_id=None):
    """
    Debtor items are stored only in debt description/notes now.
    Return an empty placeholder so callers don't crash.
    """
    return pd.DataFrame(columns=[
        "debt_id", "branch_id", "customer_name",
        "barcode", "product_name", "quantity",
        "unit_price", "total_price", "type",
    ])


def save_debtor_items(df, branch_id=None):
    """Placeholder — items are captured in the debt description."""
    return True


def load_reminders(branch_id=None):
    """Placeholder — reminders not persisted separately."""
    return pd.DataFrame(columns=[
        "date", "debt_id", "branch_id", "customer_name",
        "reminder_type", "message", "sent", "response",
    ])


# ==============================
# CREATE DEBT WITH ITEMS (PostgreSQL)
# ==============================
def create_debt_with_items(
    customer_name,
    phone,
    items_list,
    total_amount,
    expected_date,
    notes="",
    credit_limit=0,
    payment_plan="",
    installment_amount=0,
    installment_frequency="",
    next_payment_date="",
    branch_id=None,
):
    """
    Create a debt directly in PostgreSQL.
    If the customer already has unpaid debt, MERGE into their existing row.
    """
    if branch_id is None:
        branch_id = _get_session_branch()

    branch_id = str(branch_id).strip().upper()

    if not customer_name or not str(customer_name).strip():
        return False, "Customer name is required"

    total_amount = float(total_amount or 0)
    if total_amount <= 0:
        return False, "Total amount must be greater than 0"

    try:
        from backend.core.db_adapter import get_db_cursor
        with get_db_cursor() as (cur, conn):
            if cur is None or conn is None:
                return False, "No database connection"

            now_dt = datetime.now()
            now_iso = now_dt.strftime("%Y-%m-%d")

            items_str = ", ".join([
                f"{float(it.get('quantity', 0) or 0):g}x {str(it.get('name', ''))[:20]}"
                for it in items_list
            ])[:200]
            new_desc = f"{notes or 'Manual debt'}: {items_str}"[:500]

            # Merge into existing unpaid debt
            cur.execute(
                """
                SELECT debt_id, total_amount, balance, description, notes
                FROM debtors
                WHERE branch_id = %s
                  AND LOWER(TRIM(customer_name)) = LOWER(TRIM(%s))
                  AND balance > 0
                LIMIT 1
                """,
                (branch_id, customer_name),
            )
            existing = cur.fetchone()

            if existing:
                debt_id = existing["debt_id"]
                old_amount = float(existing["total_amount"] or 0)
                old_balance = float(existing["balance"] or 0)
                old_desc = existing["description"] or ""
                old_notes = existing["notes"] or ""

                merged_desc = (
                    f"{old_desc} | +${total_amount:.2f} ({new_desc})"
                    if old_desc else new_desc
                )[:500]

                merged_notes = (
                    f"{old_notes} | {now_iso}: +${total_amount:.2f}"
                    if old_notes else f"{now_iso}: +${total_amount:.2f}"
                )[:500]

                cur.execute(
                    """
                    UPDATE debtors
                    SET total_amount = %s,
                        balance = %s,
                        description = %s,
                        notes = %s
                    WHERE debt_id = %s
                    """,
                    (
                        old_amount + total_amount,
                        old_balance + total_amount,
                        merged_desc,
                        merged_notes,
                        debt_id,
                    ),
                )
            else:
                debt_id = f"DEBT-{now_dt.strftime('%Y%m%d%H%M%S')}"
                expected = (
                    pd.to_datetime(expected_date).date()
                    if expected_date else
                    (now_dt + timedelta(days=30)).date()
                )

                cur.execute(
                    """
                    INSERT INTO debtors (
                        branch_id, debt_id, date_borrowed, customer_name,
                        phone, total_amount, amount_paid, balance,
                        credit_limit, expected_repayment_date,
                        status, risk_level, description, notes
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        branch_id, debt_id, now_dt, str(customer_name).strip(),
                        str(phone or "").strip(), total_amount, 0, total_amount,
                        float(credit_limit or 0), expected,
                        "NOT PAID", "LOW", new_desc,
                        f"{now_iso}: Manual debt created",
                    ),
                )

            conn.commit()
            try:
                st.cache_data.clear()
            except Exception:
                pass

            return True, debt_id

    except Exception as e:
        print(f"[debtors_engine] create_debt_with_items failed: {e}")
        import traceback
        traceback.print_exc()
        return False, str(e)


# ==============================
# LEGACY CREATE DEBT
# ==============================
def create_debt(customer_name, phone, items, total_amount, expected_date, branch_id=None):
    items_list = [{
        "barcode": "MANUAL",
        "name": str(items),
        "quantity": 1,
        "price": float(total_amount),
        "type": "non_inventory",
    }]
    success, debt_id = create_debt_with_items(
        customer_name, phone, items_list, total_amount,
        expected_date, "", 0, "", 0, "", "", branch_id=branch_id,
    )
    return debt_id if success else None


# ==============================
# GET DEBT ITEMS
# ==============================
def get_debt_items(debt_id, branch_id=None):
    return pd.DataFrame(columns=[
        "debt_id", "branch_id", "customer_name",
        "barcode", "product_name", "quantity",
        "unit_price", "total_price", "type",
    ])


# ==============================
# RECORD DEBT PAYMENT (PostgreSQL, supports part payments)
# ==============================
def record_debt_payment(
    customer_name,
    amount,
    shift_id="",
    receipt_no=None,
    payment_method="CASH",
    branch_id=None,
):
    """Record a debt payment — updates Postgres debtors and debtor_payments."""
    if branch_id is None:
        branch_id = _get_session_branch()

    branch_id = str(branch_id).strip().upper()

    try:
        amount = float(amount or 0)
        if amount <= 0:
            return False

        from backend.core.db_adapter import get_db_cursor
        with get_db_cursor() as (cur, conn):
            if cur is None or conn is None:
                return False

            now_dt = datetime.now()
            now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")

            cur.execute(
                """
                SELECT debt_id, balance, status
                FROM debtors
                WHERE branch_id = %s
                  AND LOWER(TRIM(customer_name)) = LOWER(TRIM(%s))
                  AND balance > 0
                ORDER BY date_borrowed ASC
                """,
                (branch_id, customer_name),
            )
            rows = cur.fetchall() or []

            if not rows:
                return False

            remaining = amount

            for row in rows:
                if remaining <= 0:
                    break

                debt_id = row["debt_id"]
                balance = float(row["balance"] or 0)

                if balance <= 0:
                    continue

                pay_amount = min(remaining, balance)
                new_balance = balance - pay_amount

                new_status = "PAID" if new_balance <= 0 else "PARTIAL"

                cur.execute(
                    """
                    UPDATE debtors
                    SET amount_paid = amount_paid + %s,
                        balance = %s,
                        status = %s
                    WHERE debt_id = %s
                    """,
                    (pay_amount, new_balance, new_status, debt_id),
                )

                # Ledger entry
                try:
                    cur.execute(
                        """
                        INSERT INTO debtor_payments (
                            date, debt_id, customer_name, amount_paid,
                            balance_after, receipt_no, note
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            now_str, debt_id, customer_name, pay_amount,
                            new_balance,
                            receipt_no or f"PAY-{debt_id}-{now_dt.strftime('%Y%m%d%H%M%S')}",
                            f"Part payment - {payment_method}",
                        ),
                    )
                except Exception as e:
                    print(f"[debtors_engine] payment ledger skip: {e}")

                remaining -= pay_amount

            conn.commit()
            try:
                st.cache_data.clear()
            except Exception:
                pass

            # Cash movement
            if payment_method == "CASH":
                try:
                    record_cash_movement(
                        amount=amount,
                        receipt_no=receipt_no or f"DEBT-PAY-{now_dt.strftime('%Y%m%d%H%M%S')}",
                        payment_method="CASH",
                        shift_id=shift_id,
                        branch_id=branch_id,
                    )
                except Exception as e:
                    print(f"[debtors_engine] cash movement skip: {e}")

            return True

    except Exception as e:
        print(f"[debtors_engine] record_debt_payment failed: {e}")
        import traceback
        traceback.print_exc()
        return False


# ==============================
# CASH MOVEMENT HELPER (routes to db_adapter)
# ==============================
def record_cash_movement(amount, receipt_no, payment_method="CASH", shift_id="", branch_id=None):
    if branch_id is None:
        branch_id = _get_session_branch()

    try:
        from backend.core.db_adapter import record_debt_payment_entry as _pg_record_dp
        return _pg_record_dp(
            amount=amount,
            receipt_no=receipt_no,
            customer_name="",
            shift_id=shift_id,
            note=f"Debt payment - {payment_method}",
            branch_id=branch_id,
        )
    except Exception as e:
        print(f"[debtors_engine] record_cash_movement failed: {e}")
        return False


# ==============================
# UPDATE CREDIT LIMIT
# ==============================
def update_credit_limit(customer_name, new_limit, branch_id=None):
    if branch_id is None:
        branch_id = _get_session_branch()

    try:
        from backend.core.db_adapter import get_db_cursor
        with get_db_cursor() as (cur, conn):
            if cur is None or conn is None:
                return False
            cur.execute(
                "UPDATE debtors SET credit_limit = %s "
                "WHERE branch_id = %s AND LOWER(TRIM(customer_name)) = LOWER(TRIM(%s))",
                (float(new_limit), branch_id, customer_name),
            )
            conn.commit()
            try:
                st.cache_data.clear()
            except Exception:
                pass
            return cur.rowcount > 0
    except Exception as e:
        print(f"[debtors_engine] update_credit_limit failed: {e}")
        return False


# ==============================
# OVERDUE / AGING / SCORING
# ==============================
def get_overdue_debtors(branch_id=None):
    df = load_debtors(branch_id=branch_id)
    if df.empty:
        return df

    df["expected_repayment_date"] = pd.to_datetime(
        df["expected_repayment_date"], errors="coerce"
    )
    now = pd.Timestamp.now()

    overdue = df[
        (df["status"].isin(["NOT PAID", "PARTIAL"]))
        & (df["expected_repayment_date"] < now)
        & (df["balance"] > 0)
    ]

    if not overdue.empty:
        overdue["days_overdue"] = (
            now - overdue["expected_repayment_date"]
        ).dt.days

    return overdue


def update_risk_levels(branch_id=None):
    df = load_debtors(branch_id=branch_id)
    if df.empty:
        return df

    now = pd.Timestamp.now()
    for i in df.index:
        balance = float(df.at[i, "balance"])
        expected = pd.to_datetime(df.at[i, "expected_repayment_date"], errors="coerce")
        days_overdue = (now - expected).days if not pd.isna(expected) else 0
        credit_limit = float(df.at[i, "credit_limit"]) if not pd.isna(df.at[i, "credit_limit"]) else 0
        credit_usage = (balance / credit_limit * 100) if credit_limit > 0 else 0

        if balance <= 0:
            risk = "NONE"
        elif days_overdue <= 0:
            risk = "MEDIUM" if credit_usage > 80 else "LOW"
        elif days_overdue <= 15:
            risk = "MEDIUM"
        elif days_overdue <= 45:
            risk = "HIGH"
        else:
            risk = "CRITICAL"

        df.at[i, "risk_level"] = risk

    save_debtors(df, branch_id=branch_id)
    return df


def get_credit_score(branch_id=None):
    df = load_debtors(branch_id=branch_id)
    update_risk_levels(branch_id=branch_id)

    if df.empty:
        return df

    now = pd.Timestamp.now()

    def calculate_score(row):
        if row["balance"] <= 0:
            return 100
        expected = pd.to_datetime(row["expected_repayment_date"], errors="coerce")
        if pd.isna(expected):
            return 50
        days_overdue = (now - expected).days
        if days_overdue <= 0:
            score = 80
        elif days_overdue <= 15:
            score = 60
        elif days_overdue <= 45:
            score = 30
        else:
            score = 10
        cl = row["credit_limit"] if not pd.isna(row["credit_limit"]) else 0
        if cl > 0:
            usage = (row["balance"] / cl) * 100
            if usage > 90:
                score -= 20
            elif usage > 70:
                score -= 10
        return max(0, min(100, score))

    df["credit_score"] = df.apply(calculate_score, axis=1)
    return df.sort_values("credit_score", ascending=True)


def get_blocked_customers(threshold=30, branch_id=None):
    df = get_credit_score(branch_id=branch_id)
    if df.empty:
        return df
    return df[df["credit_score"] <= threshold]


def get_debt_aging(branch_id=None):
    df = load_debtors(branch_id=branch_id)
    update_risk_levels(branch_id=branch_id)
    if df.empty:
        return df

    df["expected_repayment_date"] = pd.to_datetime(
        df["expected_repayment_date"], errors="coerce"
    )
    now = pd.Timestamp.now()

    def bucket(row):
        if row["balance"] <= 0:
            return "Paid"
        if pd.isna(row["expected_repayment_date"]):
            return "Unscheduled"
        days = (now - row["expected_repayment_date"]).days
        if days <= 0:
            return "Current"
        elif days <= 30:
            return "1-30 Days Overdue"
        elif days <= 60:
            return "31-60 Days Overdue"
        elif days <= 90:
            return "61-90 Days Overdue"
        return "90+ Days (Critical)"

    df["aging_bucket"] = df.apply(bucket, axis=1)
    return df


def get_aging_summary(branch_id=None):
    df = get_debt_aging(branch_id=branch_id)
    if df.empty:
        return {
            "current": 0, "days_1_30": 0, "days_31_60": 0,
            "days_61_90": 0, "days_90_plus": 0, "total_outstanding": 0,
        }
    return {
        "current": df[df["aging_bucket"] == "Current"]["balance"].sum(),
        "days_1_30": df[df["aging_bucket"] == "1-30 Days Overdue"]["balance"].sum(),
        "days_31_60": df[df["aging_bucket"] == "31-60 Days Overdue"]["balance"].sum(),
        "days_61_90": df[df["aging_bucket"] == "61-90 Days Overdue"]["balance"].sum(),
        "days_90_plus": df[df["aging_bucket"] == "90+ Days (Critical)"]["balance"].sum(),
        "total_outstanding": df["balance"].sum(),
    }


def generate_reminders(branch_id=None):
    overdue = get_overdue_debtors(branch_id=branch_id)
    reminders = []
    if overdue.empty:
        return reminders

    for _, row in overdue.iterrows():
        days = row.get("days_overdue", 0)
        balance = row["balance"]
        if days <= 7:
            message = f"Gentle Reminder: Your payment of ${balance:.2f} is due."
        elif days <= 30:
            message = f"Payment Reminder: ${balance:.2f} is {days} days overdue."
        elif days <= 60:
            message = f"URGENT: ${balance:.2f} is {days} days overdue."
        else:
            message = f"FINAL NOTICE: ${balance:.2f} is {days} days overdue."

        reminders.append({
            "customer_name": row["customer_name"],
            "phone": row["phone"],
            "balance": balance,
            "days_overdue": days,
            "message": message,
            "debt_id": str(row["debt_id"]),
            "expected_repayment_date": row["expected_repayment_date"],
        })
    return reminders


def get_customer_debt_summary(customer_name, branch_id=None):
    if branch_id is None:
        branch_id = _get_session_branch()

    debts = load_debtors(branch_id=branch_id)
    if debts.empty:
        return None

    customer_debts = debts[debts["customer_name"] == customer_name]
    if customer_debts.empty:
        return None

    credit_limit = 0
    if "credit_limit" in customer_debts.columns:
        cl_val = customer_debts["credit_limit"].iloc[0]
        credit_limit = cl_val if not pd.isna(cl_val) else 0

    payments = load_payments(branch_id=branch_id)

    return {
        "customer_name": customer_name,
        "total_borrowed": customer_debts["total_amount"].sum(),
        "total_paid": customer_debts["amount_paid"].sum(),
        "outstanding": customer_debts["balance"].sum(),
        "active_debts": len(
            customer_debts[customer_debts["status"].isin(["NOT PAID", "PARTIAL"])]
        ),
        "credit_limit": credit_limit,
        "credit_available": max(
            0, credit_limit - customer_debts["balance"].sum()
        ),
        "items": [],
        "payment_history": (
            payments[payments["customer_name"] == customer_name].to_dict("records")
            if not payments.empty else []
        ),
    }


def get_recoverable_debt(branch_id=None):
    aging = get_aging_summary(branch_id=branch_id)
    rates = {
        "current": 0.95, "days_1_30": 0.85,
        "days_31_60": 0.70, "days_61_90": 0.50, "days_90_plus": 0.20,
    }
    recovery = (
        aging["current"] * rates["current"]
        + aging["days_1_30"] * rates["days_1_30"]
        + aging["days_31_60"] * rates["days_31_60"]
        + aging["days_61_90"] * rates["days_61_90"]
        + aging["days_90_plus"] * rates["days_90_plus"]
    )
    loss = aging["total_outstanding"] - recovery
    return {
        "total_outstanding": aging["total_outstanding"],
        "expected_recovery": recovery,
        "expected_loss": loss,
        "recovery_rate": (
            (recovery / aging["total_outstanding"] * 100)
            if aging["total_outstanding"] > 0 else 0
        ),
    }