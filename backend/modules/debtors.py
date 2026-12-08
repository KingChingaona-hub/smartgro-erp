# backend/modules/debtors.py
# Debtors page — sourced entirely from the PostgreSQL `debtors` table
# (the same table POS credit sales write to).
#
# After migration of floating_credits → debtors, this is the ONLY source.
# All UI, tabs, receipts, thermal print preserved.

import streamlit as st
import pandas as pd
from datetime import datetime, timedelta
import base64

from backend.core.db_adapter import (
    load_products,
    load_customers,
    load_branches,
    get_db_cursor,
)
from backend.analytics.debtors_engine import (
    load_debtors,
    save_debtors,
    create_debt_with_items,
    update_credit_limit,
)
from backend.utils.utils import generate_whatsapp_payment_reminder, get_whatsapp_link

# Reuse POS thermal printing helpers
from backend.modules.pos import (
    render_thermal_print_button,
    _format_phone,
    _friendly_date,
)


# ==============================
# CONSTANTS
# ==============================
CREDIT_TYPES = ["Loan", "Goods on Credit", "Cash Advance", "Other"]
CREDIT_STATUSES = ["NOT PAID", "PARTIAL", "PAID", "WRITTEN_OFF", "BAD_DEBT"]


# ==============================
# SESSION BRANCH HELPERS
# ==============================
def _get_session_branch():
    return (
        st.session_state.get("current_branch_code")
        or st.session_state.get("user_branch")
        or "HO"
    )


def _branch_display_name(branch_id):
    try:
        df = load_branches()
        if df is not None and not df.empty and "branch_id" in df.columns:
            match = df[df["branch_id"].astype(str).str.upper() == str(branch_id).upper()]
            if not match.empty:
                name = match.iloc[0].get("branch_name", "")
                if name:
                    return f"{name} ({branch_id})"
    except Exception:
        pass
    return str(branch_id)


def _to_float(value, default=0.0):
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _short_debt_receipt_number():
    return datetime.now().strftime("D-%y%m%d-%H%M")


def _fmt_date_value(value):
    try:
        if value is None or pd.isna(value):
            return ""
        return pd.to_datetime(value).strftime("%Y %b %d")
    except Exception:
        return ""


# ==============================
# DATA ADAPTER — bridges `debtors` table to page column names
# ==============================
def get_credit_records(branch_id=None):
    df = load_debtors(branch_id=branch_id)
    if df is None or df.empty:
        return pd.DataFrame(columns=[
            "credit_id", "customer_name", "phone", "description",
            "amount", "amount_paid", "balance", "credit_type",
            "expected_repayment_date", "status", "risk_level",
            "written_off_reason", "created_at", "branch_id",
        ])

    df = df.copy()

    # Normalize column names
    rename_map = {
        "debt_id": "credit_id",
        "total_amount": "amount",
        "notes": "written_off_reason",
    }
    for old, new in rename_map.items():
        if old in df.columns and new not in df.columns:
            df = df.rename(columns={old: new})

    # Ensure all expected columns exist
    if "credit_type" not in df.columns:
        df["credit_type"] = "Loan"
    if "description" not in df.columns:
        df["description"] = ""
    if "written_off_reason" not in df.columns:
        df["written_off_reason"] = ""
    if "expected_repayment_date" not in df.columns:
        df["expected_repayment_date"] = ""
    if "created_at" not in df.columns and "date_borrowed" in df.columns:
        df["created_at"] = df["date_borrowed"]

    for c in ["amount", "amount_paid", "balance", "credit_limit"]:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0)

    return df


def get_credit_summary(branch_id=None):
    df = get_credit_records(branch_id=branch_id)
    if df is None or df.empty:
        return {
            "total_credit": 0, "total_paid": 0, "total_balance": 0,
            "active_count": 0, "overdue_count": 0,
            "paid_count": 0, "bad_debt_count": 0,
        }

    now = pd.Timestamp.now()
    df["expected_dt"] = pd.to_datetime(df["expected_repayment_date"], errors="coerce")
    overdue_mask = (
        df["status"].isin(["NOT PAID", "PARTIAL"])
        & (df["expected_dt"] < now)
        & (df["balance"] > 0)
    )

    return {
        "total_credit": float(df["amount"].sum()),
        "total_paid": float(df["amount_paid"].sum()),
        "total_balance": float(df["balance"].sum()),
        "active_count": len(df[df["status"].isin(["NOT PAID", "PARTIAL"])]),
        "overdue_count": int(overdue_mask.sum()),
        "paid_count": len(df[df["status"] == "PAID"]),
        "bad_debt_count": len(df[df["status"].isin(["WRITTEN_OFF", "BAD_DEBT"])]),
    }


def get_overdue_credits(branch_id=None):
    df = get_credit_records(branch_id=branch_id)
    if df is None or df.empty:
        return pd.DataFrame()

    df = df.copy()
    df["expected_dt"] = pd.to_datetime(df["expected_repayment_date"], errors="coerce")
    now = pd.Timestamp.now()

    overdue = df[
        (df["status"].isin(["NOT PAID", "PARTIAL"]))
        & (df["expected_dt"] < now)
        & (df["balance"] > 0)
    ].copy()

    if not overdue.empty:
        overdue["days_overdue"] = (now - overdue["expected_dt"]).dt.days

    return overdue


def get_bad_debt_credits(branch_id=None):
    df = get_credit_records(branch_id=branch_id)
    if df is None or df.empty:
        return pd.DataFrame()
    return df[df["status"].isin(["WRITTEN_OFF", "BAD_DEBT"])]


def is_customer_in_bad_debt(customer_name, branch_id=None):
    if not customer_name:
        return False, ""
    bd = get_bad_debt_credits(branch_id=branch_id)
    if bd is None or bd.empty:
        return False, ""
    match = bd[bd["customer_name"].astype(str).str.lower() == str(customer_name).lower()]
    if match.empty:
        return False, ""
    return True, f"Customer {customer_name} has unresolved bad debt"


def get_bad_debt_customers(branch_id=None):
    bd = get_bad_debt_credits(branch_id=branch_id)
    if bd is None or bd.empty:
        return pd.DataFrame(columns=["customer_name"])
    return bd[["customer_name"]].drop_duplicates()


# ==============================
# CREATE / PAYMENT ADAPTERS
# ==============================
def create_credit_record(
    customer_name,
    amount,
    credit_type,
    description,
    phone="",
    expected_repayment=None,
    branch_id=None,
):
    items = [{
        "barcode": "MANUAL",
        "name": description,
        "quantity": 1,
        "price": float(amount),
        "type": "non_inventory",
    }]
    ok, result = create_debt_with_items(
        customer_name=customer_name,
        phone=phone,
        items_list=items,
        total_amount=amount,
        expected_date=expected_repayment,
        notes=description,
        branch_id=branch_id,
    )
    if ok:
        return True, f"Credit created: {result}", result
    return False, str(result), None


def record_credit_payment(
    credit_id,
    amount,
    payment_note="",
    payment_method="CASH",
    branch_id=None,
):
    """Record a payment against a specific credit_id (debt_id)."""
    branch_id = branch_id or _get_session_branch()
    branch_id = str(branch_id).strip().upper()

    try:
        amount = float(amount or 0)
        if amount <= 0:
            return False, "Amount must be greater than 0"

        with get_db_cursor() as (cur, conn):
            if cur is None or conn is None:
                return False, "No database connection"

            cur.execute(
                """
                SELECT debt_id, customer_name, balance, amount_paid
                FROM debtors
                WHERE debt_id = %s AND branch_id = %s
                LIMIT 1
                """,
                (credit_id, branch_id),
            )
            row = cur.fetchone()
            if not row:
                return False, "Credit not found"

            current_balance = float(row["balance"] or 0)
            customer_name = row["customer_name"]

            if amount > current_balance + 0.001:
                return False, "Payment exceeds balance"

            pay_amount = min(amount, current_balance)
            new_balance = current_balance - pay_amount
            new_status = "PAID" if new_balance <= 0.001 else "PARTIAL"

            cur.execute(
                """
                UPDATE debtors
                SET amount_paid = amount_paid + %s,
                    balance = %s,
                    status = %s
                WHERE debt_id = %s
                """,
                (pay_amount, new_balance, new_status, credit_id),
            )

            try:
                now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                cur.execute(
                    """
                    INSERT INTO debtor_payments (
                        payment_date, debt_id, customer_name, amount_paid,
                        balance_after, receipt_no, note
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        now_str, credit_id, customer_name, pay_amount,
                        new_balance,
                        f"PAY-{credit_id}-{datetime.now().strftime('%Y%m%d%H%M%S')}",
                        payment_note or f"Part payment - {payment_method}",
                    ),
                )
            except Exception as e:
                print(f"[debtors] payment ledger skip: {e}")

            conn.commit()

            try:
                st.cache_data.clear()
            except Exception:
                pass

            return True, f"Payment recorded. New balance: ${new_balance:.2f}"

    except Exception as e:
        print(f"[debtors] record_credit_payment failed: {e}")
        return False, str(e)


def write_off_credit(credit_id, reason):
    try:
        branch_id = _get_session_branch()
        with get_db_cursor() as (cur, conn):
            if cur is None or conn is None:
                return False, "No DB"
            cur.execute(
                "UPDATE debtors SET status = 'WRITTEN_OFF', notes = %s "
                "WHERE debt_id = %s AND branch_id = %s",
                (reason, credit_id, branch_id),
            )
            conn.commit()
            try:
                st.cache_data.clear()
            except Exception:
                pass
        return True, "Written off"
    except Exception as e:
        return False, str(e)


def recover_bad_debt_credit(credit_id, amount, payment_method="CASH", note=""):
    return record_credit_payment(
        credit_id=credit_id,
        amount=amount,
        payment_note=note or "Recovery payment",
        payment_method=payment_method,
    )


# ==============================
# CUSTOMER SUGGESTIONS
# ==============================
def _get_customer_suggestions(branch_id):
    customers = set()
    try:
        customers_df = load_customers(branch_id=branch_id)
        if customers_df is not None and not customers_df.empty:
            col = None
            for c in ["customer_name", "name", "customer"]:
                if c in customers_df.columns:
                    col = c
                    break
            if col:
                for n in customers_df[col].dropna().astype(str).tolist():
                    n = n.strip()
                    if n and n.lower() != "walk-in":
                        customers.add(n)
    except Exception:
        pass
    try:
        credits_df = get_credit_records(branch_id=branch_id)
        if credits_df is not None and not credits_df.empty and "customer_name" in credits_df.columns:
            for n in credits_df["customer_name"].dropna().astype(str).tolist():
                n = n.strip()
                if n and n.lower() != "walk-in":
                    customers.add(n)
    except Exception:
        pass
    return sorted(customers)


def _get_customer_phone_mapping(branch_id):
    mapping = {}
    try:
        customers_df = load_customers(branch_id=branch_id)
        if customers_df is not None and not customers_df.empty:
            name_col = None
            phone_col = None
            for c in ["customer_name", "name", "customer"]:
                if c in customers_df.columns:
                    name_col = c
                    break
            for c in ["phone", "customer_phone"]:
                if c in customers_df.columns:
                    phone_col = c
                    break
            if name_col and phone_col:
                for _, row in customers_df.iterrows():
                    n = str(row.get(name_col, "")).strip()
                    p = str(row.get(phone_col, "")).strip()
                    if n and n.lower() != "walk-in" and p:
                        mapping[n] = p
    except Exception:
        pass
    return mapping


# ==============================
# RECEIPT: THERMAL PAYLOAD
# ==============================
def _build_debt_receipt_payload(rd):
    if not rd:
        return {"content": []}

    kind = rd.get("kind", "DEBT REPAYMENT")
    is_paid = bool(rd.get("is_paid", False))

    c = []

    c.append({"type": "text", "text": "AZIEL INVESTMENTS", "align": "center", "bold": True, "size": "normal"})
    c.append({"type": "text", "text": "Your Business, Our Priority", "align": "center", "size": "small"})
    if rd.get("branch_name"):
        c.append({"type": "text", "text": str(rd["branch_name"]), "align": "center", "size": "small"})
    c.append({"type": "divider"})
    c.append({"type": "text", "text": f"{kind} RECEIPT", "align": "center", "bold": True, "size": "small"})
    c.append({"type": "divider"})

    c.append({"type": "text", "text": f"Receipt: {rd.get('receipt_no', 'N/A')}", "size": "normal", "bold": True})
    c.append({"type": "text", "text": f"Date: {rd.get('date_print', _friendly_date())}", "size": "normal"})
    c.append({"type": "text", "text": f"Customer: {rd.get('customer_name', 'N/A')}", "size": "small"})
    if rd.get("phone"):
        c.append({"type": "text", "text": f"Phone: {_format_phone(rd['phone'])}", "size": "small"})
    c.append({"type": "text", "text": f"Debt ID: {rd.get('credit_id', 'N/A')}", "size": "small"})
    if rd.get("cashier"):
        c.append({"type": "text", "text": f"Cashier: {rd['cashier']}", "size": "small"})
    c.append({"type": "divider"})

    if rd.get("description"):
        c.append({"type": "text", "text": f"Debt for: {str(rd['description'])[:80]}", "size": "small"})
    if rd.get("issued_date"):
        c.append({"type": "text", "text": f"Debt issued: {rd['issued_date']}", "size": "small"})
    c.append({"type": "row", "left": "Original Debt", "right": f"${_to_float(rd.get('original_amount')):.2f}", "size": "small"})
    c.append({"type": "row", "left": "Paid Before", "right": f"${_to_float(rd.get('paid_before')):.2f}", "size": "small"})
    c.append({"type": "row", "left": "Balance Before", "right": f"${_to_float(rd.get('previous_balance')):.2f}", "size": "small"})
    c.append({"type": "divider"})

    c.append({"type": "row", "left": "AMOUNT PAID", "right": f"${_to_float(rd.get('amount_paid')):.2f}", "bold": True, "size": "normal"})
    c.append({"type": "text", "text": f"Payment: {rd.get('payment_method', 'CASH')}", "size": "small"})
    if rd.get("payment_note"):
        c.append({"type": "text", "text": f"Ref: {str(rd['payment_note'])[:40]}", "size": "small"})
    if _to_float(rd.get("cash_tendered")) > 0:
        c.append({"type": "row", "left": "Cash", "right": f"${_to_float(rd.get('cash_tendered')):.2f}", "size": "small"})
        c.append({"type": "row", "left": "Change", "right": f"${_to_float(rd.get('change')):.2f}", "size": "small"})
    c.append({"type": "divider"})

    c.append({"type": "row", "left": "Total Paid To Date", "right": f"${_to_float(rd.get('paid_total')):.2f}", "size": "small"})
    c.append({"type": "row", "left": "NEW BALANCE", "right": f"${_to_float(rd.get('new_balance')):.2f}", "bold": True, "size": "normal"})

    if is_paid:
        c.append({"type": "divider"})
        c.append({"type": "text", "text": "*** FULLY PAID ***", "align": "center", "bold": True, "size": "normal"})
    else:
        c.append({"type": "divider"})
        c.append({
            "type": "text",
            "text": f"PARTIAL PAYMENT - Balance ${_to_float(rd.get('new_balance')):.2f}",
            "align": "center", "size": "small",
        })

    c.append({"type": "divider"})
    c.append({"type": "text", "text": "Thank you for your payment!", "align": "center", "size": "small"})
    c.append({"type": "text", "text": "Phone: 071-395-5305", "align": "center", "size": "small"})
    c.append({"type": "text", "text": "Phone: 077-606-7967", "align": "center", "size": "small"})
    c.append({"type": "feed", "lines": 1})

    return {"content": c}


# ==============================
# RECEIPT: HTML COPY
# ==============================
def generate_receipt_pdf_html(receipt_data):
    branch_line = receipt_data.get("branch_name", "Head Office")
    kind = receipt_data.get("kind", "DEBT REPAYMENT")

    extra_rows = ""
    if receipt_data.get("issued_date"):
        extra_rows += f'<tr><td class="label">Debt Issued:</td><td class="value">{receipt_data["issued_date"]}</td></tr>'
    if receipt_data.get("cashier"):
        extra_rows += f'<tr><td class="label">Cashier:</td><td class="value">{receipt_data["cashier"]}</td></tr>'
    if receipt_data.get("payment_note"):
        extra_rows += f'<tr><td class="label">Reference:</td><td class="value">{receipt_data["payment_note"]}</td></tr>'

    receipt_html = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="UTF-8">
        <title>Payment Receipt</title>
        <style>
            @page {{ size: 80mm auto; margin: 0; }}
            body {{ font-family: 'Courier New', monospace; background: #f0f0f0;
                   display: flex; justify-content: center; padding: 10px; margin: 0; }}
            .receipt-container {{ background: white; width: 80mm; padding: 12px;
                border-radius: 4px; box-shadow: 0 2px 10px rgba(0,0,0,0.1); font-size: 10pt; }}
            .receipt-header {{ text-align: center; border-bottom: 2px solid #333; padding-bottom: 8px; margin-bottom: 8px; }}
            .receipt-header h2 {{ margin: 0; font-size: 16pt; color: #1a237e; }}
            .receipt-header p {{ margin: 2px 0; font-size: 8pt; color: #666; }}
            .receipt-details {{ border-bottom: 1px dashed #ccc; padding-bottom: 8px; margin-bottom: 8px; }}
            .receipt-details table {{ width: 100%; font-size: 9pt; }}
            .receipt-details td {{ padding: 2px 0; }}
            .receipt-details .label {{ color: #666; width: 45%; }}
            .receipt-details .value {{ font-weight: bold; text-align: right; width: 55%; }}
            .receipt-total {{ border-bottom: 2px solid #333; padding-bottom: 8px; margin-bottom: 8px; }}
            .receipt-total table {{ width: 100%; font-size: 10pt; }}
            .receipt-total .total-label {{ font-weight: bold; }}
            .receipt-total .total-amount {{ font-weight: bold; font-size: 14pt; text-align: right; color: #1a237e; }}
            .receipt-footer {{ text-align: center; font-size: 8pt; color: #999; padding-top: 8px; border-top: 1px dashed #ccc; margin-top: 8px; }}
            .receipt-footer .thank-you {{ font-size: 12pt; font-weight: bold; color: #1a237e; margin: 5px 0; }}
            .status-paid {{ color: #2e7d32; font-weight: bold; font-size: 14pt; text-align: center; padding: 5px; background: #e8f5e9; border-radius: 4px; margin: 8px 0; }}
            .status-partial {{ color: #f57f17; font-weight: bold; font-size: 12pt; text-align: center; padding: 5px; background: #fff3e0; border-radius: 4px; margin: 8px 0; }}
        </style>
    </head>
    <body>
        <div class="receipt-container">
            <div class="receipt-header">
                <h2>AZIEL INVESTMENTS</h2>
                <p>Your Business, Our Priority</p>
                <p>{branch_line}</p>
                <p>071-395-5305 / 077-606-7967</p>
                <p style="font-size: 8pt; color: #333; margin-top: 4px; font-weight: bold;">{kind} RECEIPT</p>
            </div>
            <div class="receipt-details">
                <table>
                    <tr><td class="label">Receipt No:</td><td class="value">{receipt_data.get('receipt_no', 'N/A')}</td></tr>
                    <tr><td class="label">Date:</td><td class="value">{receipt_data.get('date_print', receipt_data.get('date', ''))}</td></tr>
                    <tr><td class="label">Customer:</td><td class="value">{receipt_data.get('customer_name', 'N/A')}</td></tr>
                    <tr><td class="label">Phone:</td><td class="value">{_format_phone(receipt_data.get('phone', '')) or 'N/A'}</td></tr>
                    <tr><td class="label">Payment Method:</td><td class="value">{receipt_data.get('payment_method', 'CASH')}</td></tr>
                    <tr><td class="label">Debt ID:</td><td class="value">{receipt_data.get('credit_id', 'N/A')}</td></tr>
                    {extra_rows}
                </table>
            </div>
            <div class="receipt-total">
                <table>
                    <tr><td class="total-label">Original Debt:</td><td style="text-align: right;">${_to_float(receipt_data.get('original_amount')):.2f}</td></tr>
                    <tr><td class="total-label">Paid Before:</td><td style="text-align: right;">${_to_float(receipt_data.get('paid_before')):.2f}</td></tr>
                    <tr><td class="total-label">Balance Before:</td><td style="text-align: right;">${_to_float(receipt_data.get('previous_balance')):.2f}</td></tr>
                    <tr><td class="total-label">Amount Paid:</td><td style="text-align: right; color: #2e7d32; font-weight: bold;">${_to_float(receipt_data.get('amount_paid')):.2f}</td></tr>
                    <tr><td class="total-label">Total Paid:</td><td style="text-align: right;">${_to_float(receipt_data.get('paid_total')):.2f}</td></tr>
                    <tr style="border-top: 2px solid #333;"><td class="total-label">New Balance:</td><td class="total-amount">${_to_float(receipt_data.get('new_balance')):.2f}</td></tr>
                </table>
            </div>
            <div class="{receipt_data.get('status_class', 'status-paid')}">
                {receipt_data.get('status_text', 'FULLY PAID')}
            </div>
            <div class="receipt-footer">
                <p class="thank-you">Thank you for your payment!</p>
                <p>This is a computer-generated receipt</p>
                <p>{branch_line}</p>
            </div>
        </div>
    </body>
    </html>
    """
    return receipt_html


def _store_receipt(receipt_data):
    if receipt_data.get("is_paid"):
        receipt_data["status_text"] = "FULLY PAID - THANK YOU!"
        receipt_data["status_class"] = "status-paid"
    else:
        receipt_data["status_text"] = f"PARTIAL PAYMENT - Remaining: ${_to_float(receipt_data.get('new_balance')):.2f}"
        receipt_data["status_class"] = "status-partial"

    st.session_state.receipt_data = receipt_data
    st.session_state.payment_receipt = generate_receipt_pdf_html(receipt_data)


# ==============================
# DEBTORS PAGE
# ==============================
def debtors_page():
    branch_id = _get_session_branch()
    branch_label = _branch_display_name(branch_id)

    st.title(f"Debtors Management - {branch_label}")
    st.caption("Customer credit and loans")

    if "payment_receipt" not in st.session_state:
        st.session_state.payment_receipt = None
    if "receipt_data" not in st.session_state:
        st.session_state.receipt_data = None
    if "debt_updated" not in st.session_state:
        st.session_state.debt_updated = False

    if st.session_state.get("debt_updated", False):
        st.cache_data.clear()
        st.session_state.debt_updated = False

    _render_receipt_section(branch_id, branch_label)

    credits_df = get_credit_records(branch_id=branch_id)
    products_df = load_products(branch_id=branch_id)

    if credits_df is None or credits_df.empty:
        st.info(
            f"No credit records found for branch **{branch_label}**. "
            f"Use the 'Create Debt' tab below to record the first one."
        )

    _render_tabs(credits_df, products_df, branch_id, branch_label)


def _render_tabs(credits_df, products_df, branch_id, branch_label):
    tab1, tab2, tab3, tab4, tab5 = st.tabs([
        "Create Debt",
        "Record Payment",
        "Overdue & Bad Debt",
        "Analytics",
        "All Credits",
    ])

    with tab1:
        _create_debt_tab(products_df, branch_id, branch_label)
    with tab2:
        _record_payment_tab(credits_df, branch_id, branch_label)
    with tab3:
        _overdue_bad_debt_tab(branch_id, branch_label)
    with tab4:
        _analytics_tab(credits_df, branch_id, branch_label)
    with tab5:
        _all_credits_tab(credits_df, branch_id, branch_label)


# ============================================================
# TAB 1: CREATE DEBT
# ============================================================
def _create_debt_tab(products_df, branch_id, branch_label):
    st.markdown(f"## Create New Debt — {branch_label}")
    st.caption("Record a new credit / loan against this branch.")

    customer_suggestions = _get_customer_suggestions(branch_id)
    customer_phones = _get_customer_phone_mapping(branch_id)

    with st.form("create_debt_form"):
        col1, col2 = st.columns(2)
        with col1:
            all_options = ["Walk-in"] + customer_suggestions if customer_suggestions else ["Walk-in"]
            selected_customer = st.selectbox("Customer Name *", all_options, key="debt_customer_select")
            new_customer_name = st.text_input(
                "Or type new customer name",
                placeholder="Leave blank to use dropdown above",
                key="debt_customer_typed",
            )
            customer_name = new_customer_name.strip() if new_customer_name and new_customer_name.strip() else selected_customer

            customer_phone = st.text_input(
                "Phone Number",
                value=customer_phones.get(customer_name, ""),
                key="debt_customer_phone",
                placeholder="0777123456",
            )

        with col2:
            amount = st.number_input("Amount ($) *", min_value=0.01, step=10.0, value=10.0, key="debt_amount")
            credit_type = st.selectbox("Credit Type", CREDIT_TYPES, key="debt_credit_type")
            expected_repayment = st.date_input(
                "Expected Repayment Date",
                value=datetime.now().date() + timedelta(days=30),
                key="debt_expected_date",
            )

        description = st.text_area(
            "Description *",
            placeholder="e.g., Loan for goods, Cash advance, etc.",
            key="debt_description",
        )

        live_blocked, live_reason = (False, "")
        if customer_name and customer_name.strip() and customer_name != "Walk-in":
            try:
                live_blocked, live_reason = is_customer_in_bad_debt(customer_name, branch_id=branch_id)
            except Exception:
                pass

        if live_blocked:
            st.error(f"🚫 {live_reason}")

        submitted = st.form_submit_button("Create Debt", type="primary", use_container_width=True)

        if submitted:
            if not customer_name or customer_name == "Walk-in":
                st.error("Customer name is required")
            elif amount <= 0:
                st.error("Amount must be greater than 0")
            elif not description or not description.strip():
                st.error("Description is required")
            else:
                success, message, credit_id = create_credit_record(
                    customer_name=customer_name,
                    amount=amount,
                    credit_type=credit_type,
                    description=description,
                    phone=customer_phone,
                    expected_repayment=expected_repayment.strftime("%Y-%m-%d") if expected_repayment else None,
                    branch_id=branch_id,
                )
                if success:
                    st.success(message)
                    st.session_state.debt_updated = True
                    st.rerun()
                else:
                    st.error(message)


# ============================================================
# TAB 2: RECORD PAYMENT
# ============================================================
def _record_payment_tab(credits_df, branch_id, branch_label):
    st.markdown(f"## Record Debt Payment — {branch_label}")
    st.caption("Record a partial or full payment. A receipt is issued for every payment.")

    if credits_df is None or credits_df.empty:
        st.info("No credit records found in this branch. Create one first.")
        return

    active = credits_df[
        (credits_df["balance"] > 0)
        & (credits_df["status"].isin(["NOT PAID", "PARTIAL", "ACTIVE", "PARTIAL_PAID"]))
    ]

    if active.empty:
        st.success("All credits are fully paid in this branch.")
        return

    customers_with_debt = sorted(active["customer_name"].dropna().astype(str).unique().tolist())
    selected_customer = st.selectbox("Select Customer", customers_with_debt, key="pay_customer_select")

    if not selected_customer:
        return

    customer_credits = active[active["customer_name"] == selected_customer]

    total_borrowed = _to_float(customer_credits["amount"].sum())
    total_paid = _to_float(customer_credits["amount_paid"].sum())
    total_balance = _to_float(customer_credits["balance"].sum())

    col1, col2, col3 = st.columns(3)
    with col1:
        st.metric("Total Borrowed", f"${total_borrowed:,.2f}")
    with col2:
        st.metric("Total Paid", f"${total_paid:,.2f}")
    with col3:
        st.metric("Outstanding", f"${total_balance:,.2f}")

    st.markdown("### Credits for this Customer")

    credit_options = []
    for _, row in customer_credits.iterrows():
        cid = row.get("credit_id", "N/A")
        bal = _to_float(row.get("balance", 0))
        desc = str(row.get("description", "") or "")
        desc_short = desc[:40] + "..." if len(desc) > 40 else desc
        credit_options.append(f"{cid} - Balance: ${bal:.2f} - {desc_short}")

    selected_credit_label = st.selectbox("Select Credit to Pay", credit_options, key="pay_credit_select")
    selected_idx = credit_options.index(selected_credit_label)
    selected_row = customer_credits.iloc[selected_idx]

    credit_id = selected_row.get("credit_id")
    credit_balance = _to_float(selected_row.get("balance", 0))
    credit_original = _to_float(selected_row.get("amount", 0))
    credit_paid_before = _to_float(selected_row.get("amount_paid", 0))
    credit_description = str(selected_row.get("description", "") or "")
    credit_phone = str(selected_row.get("phone", "") or "")
    credit_issued = _fmt_date_value(selected_row.get("created_at"))

    st.info(f"**Description:** {credit_description or '(no description)'}")
    st.info(f"**Credit ID:** {credit_id}")

    col1, col2 = st.columns(2)
    with col1:
        pay_amount = st.number_input(
            "Payment Amount ($)",
            min_value=0.01,
            max_value=float(credit_balance),
            value=float(credit_balance),
            step=10.0,
            key="debt_pay_amount",
        )
        cash_tendered = st.number_input(
            "Cash Tendered ($)",
            min_value=0.0,
            step=10.0,
            key="debt_cash_tendered",
        )
    with col2:
        payment_method = st.selectbox(
            "Payment Method",
            ["CASH", "ECOCASH", "CARD", "BANK TRANSFER"],
            key="debt_payment_method",
        )
        payment_note = st.text_input(
            "Payment Reference / Note",
            placeholder="Reference, notes...",
            key="debt_payment_note",
        )

    will_clear = pay_amount >= credit_balance - 0.001
    if will_clear:
        st.success("This payment clears the debt in full. A FULLY PAID receipt will be issued.")

    change_debt = 0.0
    cash_short = False
    if cash_tendered > 0 and pay_amount > 0:
        if cash_tendered >= pay_amount:
            change_debt = cash_tendered - pay_amount
            st.success(f"Change to return: ${change_debt:.2f}")
        else:
            cash_short = True
            st.warning("Cash tendered is less than payment amount")

    if st.button("Record Payment", type="primary", key="record_debt_payment"):
        if pay_amount <= 0:
            st.error("Enter a valid payment amount")
        elif pay_amount > credit_balance + 0.001:
            st.error("Payment exceeds the outstanding balance on this credit")
        elif payment_method == "CASH" and cash_short:
            st.error("Cash tendered is less than the payment amount.")
        else:
            success, message = record_credit_payment(
                credit_id=credit_id,
                amount=pay_amount,
                payment_note=payment_note or "Debt payment",
                payment_method=payment_method,
                branch_id=branch_id,
            )

            if success:
                new_balance = max(credit_balance - pay_amount, 0.0)
                is_paid = new_balance <= 0.001

                st.session_state.debt_updated = True

                _store_receipt({
                    "kind": "DEBT REPAYMENT",
                    "receipt_no": _short_debt_receipt_number(),
                    "date": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "date_print": _friendly_date(),
                    "customer_name": selected_customer,
                    "phone": credit_phone,
                    "credit_id": credit_id,
                    "description": credit_description,
                    "issued_date": credit_issued,
                    "original_amount": credit_original,
                    "paid_before": credit_paid_before,
                    "amount_paid": pay_amount,
                    "paid_total": credit_paid_before + pay_amount,
                    "previous_balance": credit_balance,
                    "new_balance": new_balance,
                    "payment_method": payment_method,
                    "payment_note": payment_note,
                    "cash_tendered": cash_tendered if cash_tendered > 0 else 0,
                    "change": change_debt if cash_tendered > 0 else 0,
                    "is_paid": is_paid,
                    "cashier": st.session_state.get("username", "system"),
                    "branch_name": branch_label,
                    "branch_id": branch_id,
                })
                st.rerun()
            else:
                st.error(message)


# ============================================================
# TAB 3: OVERDUE & BAD DEBT
# ============================================================
def _overdue_bad_debt_tab(branch_id, branch_label):
    st.markdown(f"## Overdue & Bad Debt — {branch_label}")

    overdue = get_overdue_credits(branch_id=branch_id)
    bad_debt = get_bad_debt_credits(branch_id=branch_id)
    blocked_customers = get_bad_debt_customers(branch_id=branch_id)

    if blocked_customers is not None and not blocked_customers.empty:
        names = sorted(set(blocked_customers["customer_name"].astype(str).tolist()))
        st.error(
            "🚫 Credit BLOCKED for these customers (unresolved bad debt): "
            + ", ".join(f"**{n}**" for n in names)
        )

    st.markdown("### Overdue Credits")
    if overdue is None or overdue.empty:
        st.success("No overdue credits in this branch.")
    else:
        st.warning(f"{len(overdue)} overdue credit(s) need attention.")
        od = overdue.copy()
        for c in ["amount", "amount_paid", "balance"]:
            if c in od.columns:
                od[c] = pd.to_numeric(od[c], errors="coerce").fillna(0)
        display = od.rename(columns={
            "customer_name": "Customer",
            "phone": "Phone",
            "balance": "Balance",
            "amount": "Amount",
            "amount_paid": "Paid",
            "expected_repayment_date": "Due Date",
            "days_overdue": "Days Overdue",
            "risk_level": "Risk",
            "credit_id": "ID",
        })
        cols = [c for c in ["Customer", "Phone", "Balance", "Days Overdue", "Due Date", "Risk", "ID"] if c in display.columns]
        st.dataframe(display[cols], use_container_width=True, hide_index=True)

    st.markdown("---")
    st.markdown("### Bad Debt / Written Off Credits")

    if bad_debt is None or bad_debt.empty:
        st.info("No bad-debt or written-off credits in this branch.")
        return

    bd = bad_debt.copy()
    for c in ["amount", "amount_paid", "balance"]:
        if c in bd.columns:
            bd[c] = pd.to_numeric(bd[c], errors="coerce").fillna(0)

    bd["Outstanding"] = (bd["amount"] - bd["amount_paid"]).clip(lower=0)

    display_bd = bd.rename(columns={
        "customer_name": "Customer",
        "phone": "Phone",
        "amount": "Original Amount",
        "amount_paid": "Paid",
        "status": "Status",
        "written_off_reason": "Reason",
        "credit_id": "ID",
    })
    cols = [c for c in ["Customer", "Phone", "Original Amount", "Paid", "Outstanding", "Status", "Reason", "ID"] if c in display_bd.columns]
    st.dataframe(
        display_bd[cols],
        use_container_width=True,
        hide_index=True,
        column_config={
            "Original Amount": st.column_config.NumberColumn("Original Amount", format="$%.2f"),
            "Paid": st.column_config.NumberColumn("Paid", format="$%.2f"),
            "Outstanding": st.column_config.NumberColumn("Outstanding", format="$%.2f"),
        },
    )

    st.markdown("### Recovery Payment")
    st.caption("A receipt is issued for every recovery payment.")

    rec_options = []
    for _, r in bad_debt.iterrows():
        outstanding = max(_to_float(r.get("amount", 0)) - _to_float(r.get("amount_paid", 0)), 0.0)
        rec_options.append(
            f"{r.get('customer_name', '?')} - Outstanding: ${outstanding:.2f} - {r.get('credit_id', '')}"
        )

    col1, col2, col3 = st.columns([2, 1, 1])
    with col1:
        selected_rec = st.selectbox("Select bad debt to recover", rec_options, key="debtors_rec_select")
    idx = rec_options.index(selected_rec)
    row = bad_debt.iloc[idx]
    rec_original = _to_float(row.get("amount", 0))
    rec_paid_before = _to_float(row.get("amount_paid", 0))
    rec_outstanding = max(rec_original - rec_paid_before, 0.0)

    with col2:
        rec_amount = st.number_input(
            "Amount ($)",
            min_value=0.01,
            max_value=float(max(rec_outstanding, 0.01)),
            value=float(max(rec_outstanding, 0.01)),
            step=10.0,
            key="debtors_rec_amount",
        )
    with col3:
        rec_method = st.selectbox("Method", ["CASH", "BANK", "MOBILE_MONEY", "ECOCASH"], key="debtors_rec_method")

    if rec_amount >= rec_outstanding - 0.001:
        st.success("This payment recovers the debt in full. A FULLY PAID receipt will be issued.")

    if st.button("Record Recovery Payment", key="debtors_rec_btn"):
        credit_id = row.get("credit_id")

        snapshot = {
            "customer_name": str(row.get("customer_name", "") or ""),
            "phone": str(row.get("phone", "") or ""),
            "description": str(row.get("description", "") or ""),
            "issued_date": _fmt_date_value(row.get("created_at")),
        }

        ok, msg = recover_bad_debt_credit(
            credit_id,
            rec_amount,
            payment_method=rec_method or "CASH",
            note="Recovery payment",
        )
        if ok:
            new_outstanding = max(rec_outstanding - rec_amount, 0.0)
            st.session_state.debt_updated = True

            _store_receipt({
                "kind": "DEBT RECOVERY",
                "receipt_no": _short_debt_receipt_number(),
                "date": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "date_print": _friendly_date(),
                "customer_name": snapshot["customer_name"],
                "phone": snapshot["phone"],
                "credit_id": credit_id,
                "description": snapshot["description"],
                "issued_date": snapshot["issued_date"],
                "original_amount": rec_original,
                "paid_before": rec_paid_before,
                "amount_paid": rec_amount,
                "paid_total": rec_paid_before + rec_amount,
                "previous_balance": rec_outstanding,
                "new_balance": new_outstanding,
                "payment_method": rec_method,
                "payment_note": "Recovery payment",
                "cash_tendered": 0,
                "change": 0,
                "is_paid": new_outstanding <= 0.001,
                "cashier": st.session_state.get("username", "system"),
                "branch_name": branch_label,
                "branch_id": branch_id,
            })
            st.rerun()
        else:
            st.error(msg)


# ============================================================
# TAB 4: ANALYTICS
# ============================================================
def _analytics_tab(credits_df, branch_id, branch_label):
    st.markdown(f"## Debtors Analytics — {branch_label}")

    if credits_df is None or credits_df.empty:
        st.info("No credit data available for this branch.")
        return

    summary = get_credit_summary(branch_id=branch_id)

    col1, col2, col3, col4 = st.columns(4)
    with col1:
        st.metric("Total Credit", f"${summary.get('total_credit', 0):,.2f}")
    with col2:
        st.metric("Total Paid", f"${summary.get('total_paid', 0):,.2f}")
    with col3:
        st.metric("Outstanding", f"${summary.get('total_balance', 0):,.2f}")
    with col4:
        st.metric("Active Credits", summary.get("active_count", 0))

    col1, col2, col3 = st.columns(3)
    with col1:
        st.metric("Overdue", summary.get("overdue_count", 0))
    with col2:
        st.metric("Paid", summary.get("paid_count", 0))
    with col3:
        st.metric("Bad Debt", summary.get("bad_debt_count", 0))

    st.markdown("### Top Debtors by Outstanding Balance")
    active = credits_df[credits_df["balance"] > 0] if "balance" in credits_df.columns else pd.DataFrame()

    if active.empty:
        st.info("No outstanding balances.")
    else:
        top = active.copy()
        top["balance"] = pd.to_numeric(top["balance"], errors="coerce").fillna(0)
        top = top.nlargest(10, "balance")[["customer_name", "phone", "balance", "status"]]
        top = top.rename(columns={
            "customer_name": "Customer",
            "phone": "Phone",
            "balance": "Outstanding",
            "status": "Status",
        })
        st.dataframe(
            top,
            use_container_width=True,
            hide_index=True,
            column_config={"Outstanding": st.column_config.NumberColumn("Outstanding", format="$%.2f")},
        )


# ============================================================
# TAB 5: ALL CREDITS
# ============================================================
def _all_credits_tab(credits_df, branch_id, branch_label):
    st.markdown(f"## All Credit Records — {branch_label}")

    if credits_df is None or credits_df.empty:
        st.info("No credit records found in this branch.")
        return

    col1, col2 = st.columns(2)
    with col1:
        status_filter = st.selectbox("Status", ["All"] + CREDIT_STATUSES, key="debtors_all_status")
    with col2:
        type_filter = st.selectbox("Credit Type", ["All"] + CREDIT_TYPES, key="debtors_all_type")

    filtered = credits_df.copy()
    if status_filter != "All":
        filtered = filtered[filtered["status"] == status_filter]
    if type_filter != "All":
        filtered = filtered[filtered["credit_type"] == type_filter]

    if filtered.empty:
        st.info("No credits match the filters.")
        return

    display = filtered.rename(columns={
        "credit_id": "ID",
        "customer_name": "Customer",
        "phone": "Phone",
        "description": "Description",
        "amount": "Amount",
        "amount_paid": "Paid",
        "balance": "Balance",
        "credit_type": "Type",
        "expected_repayment_date": "Due Date",
        "status": "Status",
    })

    cols = [c for c in ["ID", "Customer", "Phone", "Description", "Amount", "Paid", "Balance", "Type", "Due Date", "Status"] if c in display.columns]

    st.dataframe(
        display[cols],
        use_container_width=True,
        hide_index=True,
        column_config={
            "Amount": st.column_config.NumberColumn("Amount", format="$%.2f"),
            "Paid": st.column_config.NumberColumn("Paid", format="$%.2f"),
            "Balance": st.column_config.NumberColumn("Balance", format="$%.2f"),
            "Description": st.column_config.TextColumn("Description", width="medium"),
        },
    )

    csv = filtered.to_csv(index=False).encode("utf-8")
    st.download_button(
        label=f"Download Credit Records (CSV) — {branch_id}",
        data=csv,
        file_name=f"credits_{branch_id}_{datetime.now().strftime('%Y%m%d')}.csv",
        mime="text/csv",
    )


# ============================================================
# RECEIPT DISPLAY (shown at the top of the page)
# ============================================================
def _render_receipt_section(branch_id, branch_label):
    receipt_html = st.session_state.get("payment_receipt")
    receipt_data = st.session_state.get("receipt_data")

    if not receipt_html or not receipt_data:
        return

    is_paid = bool(receipt_data.get("is_paid"))

    st.markdown("---")
    if is_paid:
        st.success(
            f"Debt FULLY PAID for {receipt_data.get('customer_name', '')}. "
            f"Print the receipt for the customer below."
        )
    else:
        st.success(
            f"Payment recorded for {receipt_data.get('customer_name', '')}. "
            f"Remaining balance: ${_to_float(receipt_data.get('new_balance')):.2f}"
        )

    st.subheader("PAYMENT RECEIPT")

    col1, col2 = st.columns(2)

    with col1:
        st.markdown("**Print Receipt**")
        render_thermal_print_button(
            _build_debt_receipt_payload(receipt_data), show_success_return=False
        )

    with col2:
        st.markdown("**Done**")
        if st.button(
            "Done / Close Receipt",
            key="debtors_close_receipt",
            use_container_width=True,
            type="primary",
        ):
            st.session_state.payment_receipt = None
            st.session_state.receipt_data = None
            st.rerun()

    with st.expander("View / Download Receipt Copy (HTML)", expanded=False):
        st.components.v1.html(receipt_html, height=700, scrolling=True)
        b64 = base64.b64encode(receipt_html.encode()).decode()
        href = (
            f'<a href="data:text/html;base64,{b64}" '
            f'download="receipt_{receipt_data.get("receipt_no", "debt")}.html" '
            f'style="display:block;text-align:center;background:#2e7d32;color:white;'
            f'padding:12px 24px;border-radius:5px;text-decoration:none;font-size:14px;margin:5px 0;">'
            f'Download Receipt (HTML)</a>'
        )
        st.markdown(href, unsafe_allow_html=True)

    st.markdown("---")


# ==============================
# MAIN GUARD
# ==============================
if __name__ == "__main__":
    debtors_page()