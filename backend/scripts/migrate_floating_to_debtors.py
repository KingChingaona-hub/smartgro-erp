# backend/scripts/migrate_floating_to_debtors.py
"""
One-time migration: copy all floating_credits rows into the debtors table.

Safe to run multiple times — the script skips any credit_id that already
exists in `debtors` (matched by debt_id), so re-running won't create
duplicates.
"""

import pandas as pd
from datetime import datetime, timedelta

from backend.core.db_adapter import get_db_cursor


def _to_float(v, default=0.0):
    try:
        return float(v if v is not None else default)
    except Exception:
        return default


def migrate_floating_to_debtors():
    """
    Read every row from `floating_credits` and insert into `debtors`.
    Returns (migrated_count, skipped_count, error_list).
    """
    migrated = 0
    skipped = 0
    errors = []

    try:
        with get_db_cursor() as (cur, conn):
            if cur is None or conn is None:
                return 0, 0, ["No database connection"]

            # ---------- 1. Read all floating credits ----------
            cur.execute("SELECT * FROM floating_credits ORDER BY id ASC")
            rows = cur.fetchall() or []

            if not rows:
                print("[migration] No rows in floating_credits — nothing to migrate.")
                return 0, 0, []

            print(f"[migration] Found {len(rows)} floating_credits rows.")

            # ---------- 2. Loop and insert into debtors ----------
            for r in rows:
                try:
                    row = dict(r)

                    credit_id = row.get("credit_id") or row.get("id")
                    if not credit_id:
                        skipped += 1
                        continue

                    # Skip if this debt_id already exists in debtors
                    cur.execute(
                        "SELECT 1 FROM debtors WHERE debt_id = %s LIMIT 1",
                        (str(credit_id),),
                    )
                    if cur.fetchone():
                        skipped += 1
                        continue

                    branch_id = str(row.get("branch_id") or "HO").strip().upper()
                    customer_name = str(row.get("customer_name") or "Unknown").strip()
                    phone = str(row.get("phone") or "").strip()
                    description = str(row.get("description") or "").strip()
                    credit_type = str(row.get("credit_type") or "Loan").strip()

                    amount = _to_float(row.get("amount") or row.get("total_amount"))
                    amount_paid = _to_float(row.get("amount_paid"))
                    balance = _to_float(row.get("balance") or (amount - amount_paid))
                    credit_limit = _to_float(row.get("credit_limit"))

                    status = str(row.get("status") or "NOT PAID").upper()
                    if status == "ACTIVE":
                        status = "NOT PAID"
                    elif status == "PARTIAL_PAID":
                        status = "PARTIAL"
                    elif status in ("WRITTEN_OFF", "BAD_DEBT"):
                        status = "WRITTEN_OFF"

                    risk_level = str(row.get("risk_level") or "LOW").upper()
                    notes = str(row.get("notes") or row.get("written_off_reason") or "")

                    date_borrowed = row.get("created_at") or row.get("date_borrowed") or datetime.now()
                    if isinstance(date_borrowed, str):
                        try:
                            date_borrowed = pd.to_datetime(date_borrowed).to_pydatetime()
                        except Exception:
                            date_borrowed = datetime.now()

                    expected = row.get("expected_repayment_date")
                    if expected:
                        try:
                            expected = pd.to_datetime(expected).date()
                        except Exception:
                            expected = (datetime.now() + timedelta(days=30)).date()
                    else:
                        expected = (datetime.now() + timedelta(days=30)).date()

                    # Merge description + credit_type so no data is lost
                    combined_desc = f"[{credit_type}] {description}".strip()[:500]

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
                            branch_id,
                            str(credit_id),
                            date_borrowed,
                            customer_name,
                            phone,
                            amount,
                            amount_paid,
                            balance,
                            credit_limit,
                            expected,
                            status,
                            risk_level,
                            combined_desc,
                            notes,
                        ),
                    )
                    migrated += 1

                except Exception as e:
                    errors.append(f"Row {r.get('id')}: {e}")
                    continue

            # ---------- 3. Also migrate floating_credit_payments (if exists) ----------
            try:
                cur.execute("SELECT * FROM floating_credit_payments ORDER BY id ASC")
                pay_rows = cur.fetchall() or []
                for p in pay_rows:
                    try:
                        pr = dict(p)
                        credit_id = pr.get("credit_id")
                        if not credit_id:
                            continue
                        # Skip if this exact receipt already exists
                        cur.execute(
                            "SELECT 1 FROM debtor_payments WHERE receipt_no = %s LIMIT 1",
                            (str(pr.get("receipt_no") or ""),),
                        )
                        if cur.fetchone():
                            continue

                        cur.execute(
                            """
                            INSERT INTO debtor_payments (
                                date, debt_id, customer_name, amount_paid,
                                balance_after, receipt_no, note
                            )
                            VALUES (%s, %s, %s, %s, %s, %s, %s)
                            """,
                            (
                                pr.get("date") or datetime.now(),
                                str(credit_id),
                                str(pr.get("customer_name") or ""),
                                _to_float(pr.get("amount_paid")),
                                _to_float(pr.get("balance_after")),
                                str(pr.get("receipt_no") or ""),
                                f"[Migrated] {pr.get('note') or ''}"[:200],
                            ),
                        )
                    except Exception as e:
                        errors.append(f"Payment row {p.get('id')}: {e}")
            except Exception:
                # floating_credit_payments table may not exist — that's fine
                pass

            conn.commit()
            print(f"[migration] DONE. Migrated: {migrated}, Skipped: {skipped}, Errors: {len(errors)}")
            return migrated, skipped, errors

    except Exception as e:
        print(f"[migration] FATAL: {e}")
        import traceback
        traceback.print_exc()
        return 0, 0, [str(e)]


if __name__ == "__main__":
    m, s, errs = migrate_floating_to_debtors()
    print(f"\nMigrated: {m}")
    print(f"Skipped (already exists): {s}")
    if errs:
        print(f"Errors ({len(errs)}):")
        for e in errs:
            print(f"  {e}")