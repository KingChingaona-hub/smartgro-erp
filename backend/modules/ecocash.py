# backend/modules/ecocash.py
# EcoCash Cash-In / Cash-Out module.
# Two floats per branch: cash_in_float (EcoCash balance) and cash_out_float (physical cash).
# Cash In  -> cash_in_float -= amount ; cash_out_float += amount
# Cash Out -> cash_in_float += amount ; cash_out_float -= amount
# Total float is preserved per transaction.

import pandas as pd
import streamlit as st
from datetime import datetime, timedelta

from backend.core.db_adapter import (
    load_ecocash_floats,
    set_ecocash_floats,
    load_ecocash_transactions,
    record_ecocash_transaction,
    reverse_ecocash_transaction,
    get_ecocash_summary,
    get_current_branch,
)

# ==============================
# HELPERS
# ==============================
def _fmt(value):
    """Format a number as money."""
    try:
        return f"{float(value):,.2f}"
    except (TypeError, ValueError):
        return "0.00"


def _float_banner(summary):
    """Three metric cards: Cash-In float, Cash-Out float, Total float."""
    c1, c2, c3 = st.columns(3)
    with c1:
        st.metric("💳 Cash-In Float (EcoCash)", _fmt(summary["cash_in_float"]))
    with c2:
        st.metric("💵 Cash-Out Float (Physical Cash)", _fmt(summary["cash_out_float"]))
    with c3:
        st.metric("📊 Total Float", _fmt(summary["total_float"]))


# ==============================
# 1. DASHBOARD
# ==============================
def ecocash_dashboard_page():
    st.title("📱 EcoCash Dashboard")
    st.caption("Cash-In / Cash-Out float overview for this branch")

    branch = get_current_branch()
    summary = get_ecocash_summary(branch)

    _float_banner(summary)
    st.markdown("---")

    # Today's activity
    st.subheader("Today's Activity")
    t1, t2, t3 = st.columns(3)
    with t1:
        st.metric("Today's Cash In", _fmt(summary["today_cash_in"]))
    with t2:
        st.metric("Today's Cash Out", _fmt(summary["today_cash_out"]))
    with t3:
        st.metric("Today's Transactions", summary["today_count"])

    st.markdown("---")

    # All-time totals
    st.subheader("All-Time Totals")
    a1, a2, a3 = st.columns(3)
    with a1:
        st.metric("Total Cash In", _fmt(summary["total_cash_in"]))
    with a2:
        st.metric("Total Cash Out", _fmt(summary["total_cash_out"]))
    with a3:
        st.metric("Total Transactions", summary["tx_count"])

    st.markdown("---")

    # Set opening floats (owner/manager)
    role = str(st.session_state.get("role", "") or "").strip().lower()
    if role in ("owner", "manager"):
        with st.expander("⚙️ Set / Adjust Opening Floats", expanded=False):
            st.caption(
                "Use this to set the branch's starting floats. "
                "This overwrites the current float values."
            )
            col1, col2 = st.columns(2)
            with col1:
                new_in = st.number_input(
                    "Cash-In Float (EcoCash)",
                    min_value=0.0,
                    value=float(summary["cash_in_float"]),
                    step=100.0,
                    format="%.2f",
                )
            with col2:
                new_out = st.number_input(
                    "Cash-Out Float (Physical Cash)",
                    min_value=0.0,
                    value=float(summary["cash_out_float"]),
                    step=100.0,
                    format="%.2f",
                )
            if st.button("Save Opening Floats", type="primary"):
                if set_ecocash_floats(new_in, new_out, branch):
                    st.success("Floats updated.")
                    st.rerun()
                else:
                    st.error("Failed to update floats.")


# ==============================
# 2. TRANSACTION (Cash In / Cash Out)
# ==============================
def ecocash_transaction_page():
    st.title("📱 EcoCash Transaction")
    st.caption("Record a Cash-In or Cash-Out and update the branch floats")

    branch = get_current_branch()
    summary = get_ecocash_summary(branch)
    _float_banner(summary)
    st.markdown("---")

    with st.form("ecocash_tx_form", clear_on_submit=False):
        col1, col2 = st.columns(2)

        with col1:
            customer_name = st.text_input("Customer Name *", placeholder="Full name")
            id_number = st.text_input("ID Number *", placeholder="National ID / Passport")
            phone_number = st.text_input("Phone Number *", placeholder="e.g. 0771234567")

        with col2:
            amount = st.number_input(
                "Amount *",
                min_value=0.0,
                value=0.0,
                step=10.0,
                format="%.2f",
            )
            commission = st.number_input(
                "Commission (optional)",
                min_value=0.0,
                value=0.0,
                step=1.0,
                format="%.2f",
            )
            notes = st.text_input("Notes (optional)", placeholder="Reference / remarks")

        confirm = st.checkbox(
            "I confirm the customer details and amount are correct."
        )

        st.markdown("### Choose Transaction Type")
        b1, b2 = st.columns(2)
        with b1:
            cash_in_btn = st.form_submit_button(
                "💰 Cash In", use_container_width=True, type="primary"
            )
        with b2:
            cash_out_btn = st.form_submit_button(
                "💵 Cash Out", use_container_width=True
            )

    # ---- handle button clicks (outside the form block so we can react) ----
    clicked_type = None
    if cash_in_btn:
        clicked_type = "Cash In"
    elif cash_out_btn:
        clicked_type = "Cash Out"

    if clicked_type:
        # validate required fields
        missing = []
        if not str(customer_name or "").strip():
            missing.append("Customer Name")
        if not str(id_number or "").strip():
            missing.append("ID Number")
        if not str(phone_number or "").strip():
            missing.append("Phone Number")
        if not amount or float(amount) <= 0:
            missing.append("Amount")

        if missing:
            st.error("Required: " + ", ".join(missing))
        elif not confirm:
            st.error("Please tick the confirmation checkbox first.")
        else:
            ok, msg, result = record_ecocash_transaction(
                customer_name=customer_name,
                id_number=id_number,
                phone_number=phone_number,
                amount=float(amount),
                transaction_type=clicked_type,
                commission=float(commission or 0),
                notes=notes,
                processed_by=st.session_state.get("username", ""),
                branch_id=branch,
            )
            if ok:
                st.success(msg)
                try:
                    st.balloons()
                except Exception:
                    pass
                st.info(
                    f"New Cash-In Float: **{_fmt(result['cash_in_float'])}**  |  "
                    f"New Cash-Out Float: **{_fmt(result['cash_out_float'])}**  |  "
                    f"Total Float: **{_fmt(result['total_float'])}**"
                )
                st.rerun()
            else:
                st.error(msg)


# ==============================
# 3. HISTORY
# ==============================
def ecocash_history_page():
    st.title("📱 EcoCash History")
    st.caption("All Cash-In / Cash-Out transactions for this branch")

    branch = get_current_branch()

    # ---- filters ----
    col1, col2, col3 = st.columns([1, 1, 2])
    with col1:
        date_from = st.date_input("From", value=datetime.now().date() - timedelta(days=30))
    with col2:
        date_to = st.date_input("To", value=datetime.now().date())
    with col3:
        search = st.text_input("Search (name / phone / ID)", placeholder="Type to filter")

    type_filter = st.selectbox(
        "Transaction Type",
        ["All", "Cash In", "Cash Out"],
        index=0,
    )

    tx_type = None if type_filter == "All" else type_filter

    df = load_ecocash_transactions(
        branch_id=branch,
        date_from=datetime.combine(date_from, datetime.min.time()) if date_from else None,
        date_to=datetime.combine(date_to, datetime.max.time()) if date_to else None,
        transaction_type=tx_type,
        search=(search.strip() or None),
    )

    if df is None or df.empty:
        st.info("No transactions found for the selected filters.")
        return

    # ---- summary of the filtered set ----
    amount_series = pd.to_numeric(df.get("amount", 0), errors="coerce").fillna(0)
    type_series = df.get("transaction_type", pd.Series([""] * len(df)))
    total_in = amount_series[type_series == "Cash In"].sum()
    total_out = amount_series[type_series == "Cash Out"].sum()

    s1, s2, s3 = st.columns(3)
    with s1:
        st.metric("Filtered Cash In", _fmt(total_in))
    with s2:
        st.metric("Filtered Cash Out", _fmt(total_out))
    with s3:
        st.metric("Transactions", len(df))

    # ---- display table ----
    display_cols = [
        "transaction_date", "transaction_type", "customer_name",
        "id_number", "phone_number", "amount", "commission",
        "cash_in_float_after", "cash_out_float_after", "total_float_after",
        "processed_by", "notes", "status",
    ]
    cols = [c for c in display_cols if c in df.columns]
    show_df = df[cols].copy()
    if "transaction_date" in show_df.columns:
        show_df["transaction_date"] = pd.to_datetime(
            show_df["transaction_date"], errors="coerce"
        ).dt.strftime("%Y-%m-%d %H:%M:%S")

    st.dataframe(show_df, use_container_width=True, hide_index=True)

    # ---- CSV export ----
    csv = show_df.to_csv(index=False).encode("utf-8")
    st.download_button(
        "⬇️ Download CSV",
        data=csv,
        file_name=f"ecocash_history_{branch}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv",
        mime="text/csv",
    )

    # ---- reverse action ----
    st.markdown("---")
    st.subheader("Reverse a Transaction")
    role = str(st.session_state.get("role", "") or "").strip().lower()
    if role not in ("owner", "manager"):
        st.caption("Only a manager or owner can reverse transactions.")
        return

    reversible = df[df.get("status", "Completed") != "Reversed"] if "status" in df.columns else df
    if reversible.empty:
        st.info("No reversible transactions in this view.")
        return

    options = [
        f"{row['id']} — {row['transaction_type']} {_fmt(row['amount'])} "
        f"({row.get('customer_name', '')})"
        for _, row in reversible.iterrows()
    ]
    selected = st.selectbox("Select transaction to reverse", options)
    confirm_reverse = st.checkbox("I understand this will reverse the float effect.")
    if st.button("🔁 Reverse Transaction", type="primary"):
        if not confirm_reverse:
            st.error("Please tick the confirmation box.")
        else:
            tx_id = selected.split(" — ", 1)[0]
            ok, msg = reverse_ecocash_transaction(
                tx_id, branch_id=branch, processed_by=st.session_state.get("username", "")
            )
            if ok:
                st.success(msg)
                st.rerun()
            else:
                st.error(msg)


if __name__ == "__main__":
    # Standalone run for quick testing
    ecocash_dashboard_page()