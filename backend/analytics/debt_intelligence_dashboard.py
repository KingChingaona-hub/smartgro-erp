# backend/analytics/debt_intelligence_dashboard.py
# Credit Intelligence Dashboard — branch-aware, on top of Floating Financials.
#
# Data source: backend.core.floating_financials
#   - floating_credits   (customer owes us)
#   - floating_changes   (we owe customer change)
#
# Branch scope:
#   branch_id = None            -> session branch
#   branch_id = "HO"/"NAT"/..   -> single branch
#   branch_id = "__ALL__"       -> aggregate across all branches (owner only)
#
# This replaces the legacy CSV-backed debtors_engine / debt_notifications stack.
#
# CHANGES IN THIS REVISION
# 1. FIXED crash: removed the import of get_written_off_credits (it does not
#    exist in backend.core.floating_financials, so the whole page failed to
#    load). get_bad_debt_credits already returns BOTH BAD_DEBT and WRITTEN_OFF
#    credits; they are now split by status here.
# 2. FIXED "All Branches": the core getters only read ONE branch (None means
#    the session branch), so the owner view was not aggregating. We now loop
#    over every branch and combine the results.
# 3. FIXED branch priority: current_branch_code first, then user_branch, same
#    as POS / Debtors / core.
# 4. FIXED double counting: "Outstanding Credit" now counts only live credits
#    (ACTIVE / PARTIAL_PAID). Bad-debt and written-off balances are reported
#    separately, so they are no longer counted twice in the totals.
# 5. FIXED "Total At-Risk": no longer adds change owed TO customers (a
#    liability) to money owed BY customers (a receivable). At-risk is now
#    overdue credit + bad debt + written-off credit. Change is shown on its
#    own line as "Change Owed to Customers".
# 6. Written-off changes are now shown (they were loaded but never used).
# 7. Overdue messages carry the real credit_id / change_id as record_id.
# 8. Removed the redundant get_change_summary() fallback (it only re-read the
#    same table and ignored the selected branch).

import streamlit as st
import pandas as pd
from datetime import datetime
import re

from backend.core.db_adapter import load_branches

from backend.core.floating_financials import (
    get_credit_records,
    get_overdue_credits,
    get_bad_debt_credits,
    get_change_records,
    get_overdue_changes,
    get_written_off_changes,
)


# ==============================
# BRANCH RESOLUTION
# ==============================
ALL_BRANCHES = "__ALL__"
LIVE_CREDIT_STATUSES = ["ACTIVE", "PARTIAL_PAID"]
LIVE_CHANGE_STATUSES = ["UNCOLLECTED", "PARTIAL_COLLECTED"]


def _resolve_branch(branch_id=None):
    """Session branch, same priority as POS / Debtors / core."""
    if branch_id is not None:
        return branch_id
    try:
        return (
            st.session_state.get("current_branch_code")
            or st.session_state.get("user_branch")
            or "HO"
        )
    except Exception:
        return "HO"


def _is_all_branches(branch_id):
    return isinstance(branch_id, str) and branch_id.upper() == ALL_BRANCHES


def _branch_label(branch_id):
    if _is_all_branches(branch_id):
        return "All Branches"
    try:
        bdf = load_branches()
        if bdf is not None and not bdf.empty and "branch_id" in bdf.columns:
            match = bdf[bdf["branch_id"].astype(str).str.upper() == str(branch_id).upper()]
            if not match.empty:
                row = match.iloc[0]
                return f"{row.get('branch_name', '')} ({row.get('branch_id', '')})".strip()
    except Exception:
        pass
    return str(branch_id)


def _all_branch_ids():
    """Every branch id, for the owner's company-wide view."""
    try:
        bdf = load_branches()
        if bdf is not None and not bdf.empty and "branch_id" in bdf.columns:
            ids = [str(b).strip() for b in bdf["branch_id"].dropna().unique().tolist() if str(b).strip()]
            if ids:
                return ids
    except Exception:
        pass
    return [str(_resolve_branch(None))]


def _safe_records(getter, branch_id, **kwargs):
    """
    Call a floating_financials getter for one branch, or for every branch when
    branch_id is ALL_BRANCHES (results are combined and tagged with branch_id).
    Never raises.
    """
    try:
        if _is_all_branches(branch_id):
            frames = []
            for b in _all_branch_ids():
                try:
                    df = getter(branch_id=b, **kwargs)
                except Exception as e:
                    print(f"[debt_intelligence] {getter.__name__}({b}) failed: {e}")
                    continue
                if df is None or df.empty:
                    continue
                df = df.copy()
                if "branch_id" not in df.columns:
                    df["branch_id"] = b
                frames.append(df)
            return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

        df = getter(branch_id=branch_id, **kwargs)
        return df if df is not None else pd.DataFrame()
    except Exception as e:
        print(f"[debt_intelligence] getter {getattr(getter, '__name__', '?')} failed: {e}")
        return pd.DataFrame()


def _to_float(series_or_value, default=0.0):
    try:
        if isinstance(series_or_value, pd.Series):
            return pd.to_numeric(series_or_value, errors="coerce").fillna(0).astype(float)
        return float(series_or_value) if series_or_value is not None else default
    except (TypeError, ValueError):
        return default


def _severity(days_overdue):
    if days_overdue <= 7:
        return "Gentle Reminder", "🔔"
    if days_overdue <= 30:
        return "Follow Up", "⚠️"
    if days_overdue <= 60:
        return "URGENT", "🚨"
    return "FINAL NOTICE", "⛔"


# ==============================
# OVERDUE MESSAGE GENERATOR (replaces debt_notifications.py)
# ==============================
def get_overdue_messages(branch_id=None):
    """
    Generate overdue notification messages for credits and changes.
    Sourced from Floating Financials, scoped to a branch (or all branches).
    """
    branch_id = _resolve_branch(branch_id)
    messages = []
    now = pd.Timestamp.now()

    # ---- Overdue credits ----
    try:
        credits = _safe_records(get_overdue_credits, branch_id)
        if not credits.empty:
            date_col = next(
                (c for c in ["expected_repayment_date", "due_date", "due_on", "date_due"]
                 if c in credits.columns),
                None,
            )
            if date_col:
                credits = credits.copy()
                credits[date_col] = pd.to_datetime(credits[date_col], errors="coerce")
                for _, row in credits.iterrows():
                    due = row[date_col]
                    if pd.isna(due):
                        continue
                    days_overdue = int((now - due).days)
                    if days_overdue <= 0:
                        continue

                    balance = _to_float(row.get("balance", 0))
                    if balance <= 0:
                        continue

                    severity, emoji = _severity(days_overdue)
                    customer = str(row.get("customer_name", "Unknown"))
                    messages.append({
                        "type": "credit",
                        "branch": str(row.get("branch_id", "")),
                        "customer": customer,
                        "phone": str(row.get("phone", "") or ""),
                        "balance": f"${balance:.2f}",
                        "balance_raw": balance,
                        "days_overdue": days_overdue,
                        "severity": severity,
                        "record_id": str(row.get("credit_id", "")),
                        "message": (
                            f"{emoji} {severity}: Dear {customer}, "
                            f"your outstanding balance of ${balance:.2f} "
                            f"is overdue by {days_overdue} days. "
                            f"Please make payment immediately."
                        ),
                    })
    except Exception as e:
        print(f"[debt_intelligence] overdue credits error: {e}")

    # ---- Overdue changes ----
    try:
        changes = _safe_records(get_overdue_changes, branch_id)
        if not changes.empty:
            date_col = next(
                (c for c in ["expected_collection_date", "due_date", "due_on", "date_due"]
                 if c in changes.columns),
                None,
            )
            if date_col:
                changes = changes.copy()
                changes[date_col] = pd.to_datetime(changes[date_col], errors="coerce")
                for _, row in changes.iterrows():
                    due = row[date_col]
                    if pd.isna(due):
                        continue
                    days_overdue = int((now - due).days)
                    if days_overdue <= 0:
                        continue

                    balance = _to_float(row.get("balance", 0))
                    if balance <= 0:
                        continue

                    severity, emoji = _severity(days_overdue)
                    customer = str(row.get("customer_name", "Unknown"))
                    messages.append({
                        "type": "change",
                        "branch": str(row.get("branch_id", "")),
                        "customer": customer,
                        "phone": str(row.get("phone", "") or ""),
                        "balance": f"${balance:.2f}",
                        "balance_raw": balance,
                        "days_overdue": days_overdue,
                        "severity": severity,
                        "record_id": str(row.get("change_id", "")),
                        "message": (
                            f"{emoji} {severity}: Dear {customer}, "
                            f"you have an uncollected change of ${balance:.2f} "
                            f"that is overdue by {days_overdue} days. "
                            f"Please collect it at your earliest convenience."
                        ),
                    })
    except Exception as e:
        print(f"[debt_intelligence] overdue changes error: {e}")

    if not messages:
        return pd.DataFrame()
    return pd.DataFrame(messages).sort_values("days_overdue", ascending=False)


# ==============================
# DASHBOARD
# ==============================
def debt_intelligence_dashboard():
    """Credit Intelligence Dashboard — branch-scoped, backed by Floating Financials."""
    st.title("Credit Intelligence System")
    st.caption("Credit risk analysis and debt management — branch-scoped")

    role = st.session_state.get("role", "cashier")

    # ---- Branch scope ----
    try:
        branches_df = load_branches()
    except Exception:
        branches_df = pd.DataFrame()

    is_owner = role in ("owner", "admin")

    if is_owner and branches_df is not None and not branches_df.empty:
        branch_options = ["All Branches"] + [
            f"{r['branch_name']} ({r['branch_id']})" for _, r in branches_df.iterrows()
        ]
        choice = st.selectbox(
            "Branch scope",
            branch_options,
            key="debt_intel_branch_scope",
            help="Owners may analyze company-wide or one branch at a time.",
        )
        if choice == "All Branches":
            branch_id = ALL_BRANCHES
            branch_label = "All Branches"
        else:
            m = re.search(r"\(([^)]+)\)\s*$", choice)
            branch_id = m.group(1).strip() if m else choice
            branch_label = choice
    else:
        branch_id = _resolve_branch(None)
        branch_label = _branch_label(branch_id)
        st.info(f"Credit Intelligence locked to your branch: **{branch_label}**")

    st.caption(f"Analysis scope: **{branch_label}**")
    st.markdown("---")

    # ---- Load scoped records ----
    credits_df = _safe_records(get_credit_records, branch_id)
    changes_df = _safe_records(get_change_records, branch_id)

    if credits_df.empty and changes_df.empty:
        st.warning(f"No credit or change records found for {branch_label}.")
        return

    credits_df = credits_df.copy()
    changes_df = changes_df.copy()

    # Normalise numeric columns
    for col in ["amount", "amount_paid", "balance"]:
        if col in credits_df.columns:
            credits_df[col] = _to_float(credits_df[col])
        elif not credits_df.empty:
            credits_df[col] = 0.0
    for col in ["amount", "amount_collected", "balance"]:
        if col in changes_df.columns:
            changes_df[col] = _to_float(changes_df[col])
        elif not changes_df.empty:
            changes_df[col] = 0.0

    # ---- Live (not written off) slices ----
    if not credits_df.empty and "status" in credits_df.columns:
        live_credits = credits_df[
            credits_df["status"].isin(LIVE_CREDIT_STATUSES) & (credits_df["balance"] > 0)
        ]
    else:
        live_credits = pd.DataFrame()

    if not changes_df.empty and "status" in changes_df.columns:
        live_changes = changes_df[
            changes_df["status"].isin(LIVE_CHANGE_STATUSES) & (changes_df["balance"] > 0)
        ]
    else:
        live_changes = pd.DataFrame()

    # ==============================
    # KEY METRICS
    # ==============================
    st.subheader("Credit Overview")
    st.caption(f"Branch: **{branch_label}**")

    total_outstanding = float(live_credits["balance"].sum()) if not live_credits.empty else 0.0
    total_debtors = len(live_credits)
    avg_debt = total_outstanding / total_debtors if total_debtors > 0 else 0.0

    # Change is money we owe TO customers (a liability), not a receivable.
    total_change_owed = float(live_changes["balance"].sum()) if not live_changes.empty else 0.0
    open_change_count = len(live_changes)

    col1, col2, col3, col4 = st.columns(4)
    with col1:
        st.metric("Outstanding Credit", f"${total_outstanding:,.2f}")
    with col2:
        st.metric("Active Debtors", total_debtors)
    with col3:
        st.metric("Avg Debt / Debtor", f"${avg_debt:.2f}")
    with col4:
        st.metric("Change Owed to Customers", f"${total_change_owed:,.2f}")
        if open_change_count:
            st.caption(f"{open_change_count} open change record(s)")

    st.markdown("---")

    # ==============================
    # OVERDUE
    # ==============================
    st.subheader("Overdue Notifications")
    st.caption(f"Branch: **{branch_label}**")

    overdue_credits = _safe_records(get_overdue_credits, branch_id)
    messages = get_overdue_messages(branch_id)

    if not messages.empty:
        st.warning(f"{len(messages)} overdue record(s) need attention in {branch_label}")

        severity_colors = {
            "Gentle Reminder": "🟢",
            "Follow Up": "🟡",
            "URGENT": "🟠",
            "FINAL NOTICE": "🔴",
        }
        for _, msg in messages.iterrows():
            emoji = severity_colors.get(msg["severity"], "📢")
            prefix = "Credit" if msg.get("type", "credit") == "credit" else "Change"
            branch_tag = f" [{msg['branch']}]" if _is_all_branches(branch_id) and msg.get("branch") else ""
            st.info(
                f"{emoji} **{msg['customer']}** — {msg['severity']} — "
                f"{msg['balance']} — {msg['days_overdue']} days overdue ({prefix}){branch_tag}"
            )

        csv = messages.to_csv(index=False).encode("utf-8")
        st.download_button(
            label="Download Overdue Messages (CSV)",
            data=csv,
            file_name=(
                f"overdue_messages_"
                f"{re.sub(r'[^A-Za-z0-9_-]+', '_', str(branch_id))}_"
                f"{datetime.now().strftime('%Y%m%d')}.csv"
            ),
            mime="text/csv",
        )
    else:
        st.success(f"No overdue records in {branch_label}")

    st.markdown("---")

    # ==============================
    # BAD DEBT + WRITTEN OFF
    # ==============================
    st.subheader("Recovery Analysis")
    st.caption(f"Branch: **{branch_label}**")

    # get_bad_debt_credits returns BOTH BAD_DEBT and WRITTEN_OFF credits.
    bad_or_written = _safe_records(get_bad_debt_credits, branch_id)
    written_off_changes = _safe_records(get_written_off_changes, branch_id)

    total_bad_debt = 0.0
    total_written_off_credits = 0.0
    total_written_off_changes = 0.0

    if not bad_or_written.empty and {"amount", "amount_paid", "status"}.issubset(bad_or_written.columns):
        bw = bad_or_written.copy()
        bw["amount"] = _to_float(bw["amount"])
        bw["amount_paid"] = _to_float(bw["amount_paid"])
        bw["outstanding"] = (bw["amount"] - bw["amount_paid"]).clip(lower=0)
        total_bad_debt = float(bw.loc[bw["status"] == "BAD_DEBT", "outstanding"].sum())
        total_written_off_credits = float(bw.loc[bw["status"] == "WRITTEN_OFF", "outstanding"].sum())

    if not written_off_changes.empty and {"amount", "amount_collected"}.issubset(written_off_changes.columns):
        wc = written_off_changes.copy()
        wc["amount"] = _to_float(wc["amount"])
        wc["amount_collected"] = _to_float(wc["amount_collected"])
        total_written_off_changes = float((wc["amount"] - wc["amount_collected"]).clip(lower=0).sum())

    # At-risk = money customers owe us that is overdue or already given up on.
    overdue_credit_balance = 0.0
    if not overdue_credits.empty and "balance" in overdue_credits.columns:
        overdue_credit_balance = float(_to_float(overdue_credits["balance"]).sum())

    total_at_risk = overdue_credit_balance + total_bad_debt + total_written_off_credits

    col1, col2, col3, col4 = st.columns(4)
    with col1:
        st.metric("Bad Debt Outstanding", f"${total_bad_debt:,.2f}")
    with col2:
        st.metric("Written-Off Credits", f"${total_written_off_credits:,.2f}")
    with col3:
        st.metric("Written-Off Changes", f"${total_written_off_changes:,.2f}")
    with col4:
        st.metric("Total At-Risk Credit", f"${total_at_risk:,.2f}")
    st.caption(
        "At-risk = overdue credit + bad debt + written-off credit. "
        "Change owed to customers is a separate liability and is not included."
    )

    st.markdown("---")

    # ==============================
    # TOP DEBTORS (live credits only)
    # ==============================
    if not live_credits.empty and "customer_name" in live_credits.columns:
        st.subheader("Top Debtors by Outstanding Balance")
        st.caption(f"Branch: **{branch_label}**")

        top = live_credits.nlargest(10, "balance")
        display_cols = ["customer_name"]
        if "phone" in top.columns:
            display_cols.append("phone")
        display_cols.append("balance")
        if _is_all_branches(branch_id) and "branch_id" in top.columns:
            display_cols.append("branch_id")

        st.dataframe(
            top[display_cols],
            use_container_width=True,
            hide_index=True,
            column_config={
                "customer_name": "Customer",
                "phone": "Phone",
                "branch_id": "Branch",
                "balance": st.column_config.NumberColumn("Balance", format="$%.2f"),
            },
        )

        st.markdown("---")

    # ==============================
    # EXPORT
    # ==============================
    st.subheader("Export Credit Report")
    st.caption(f"Branch: **{branch_label}**")

    branch_slug = re.sub(r"[^A-Za-z0-9_-]+", "_", str(branch_id)).strip("_") or "branch"

    if not credits_df.empty:
        csv = credits_df.to_csv(index=False).encode("utf-8")
        st.download_button(
            label="Download Credit Report (CSV)",
            data=csv,
            file_name=f"credit_report_{branch_slug}_{datetime.now().strftime('%Y%m%d')}.csv",
            mime="text/csv",
            use_container_width=True,
        )

    if not changes_df.empty:
        csv_changes = changes_df.to_csv(index=False).encode("utf-8")
        st.download_button(
            label="Download Changes Report (CSV)",
            data=csv_changes,
            file_name=f"changes_report_{branch_slug}_{datetime.now().strftime('%Y%m%d')}.csv",
            mime="text/csv",
            use_container_width=True,
        )


# ==============================
# MAIN GUARD
# ==============================
if __name__ == "__main__":
    debt_intelligence_dashboard()