# backend/modules/pos.py
# UPDATED:
#   1. Compact thermal receipt layout (Line items in one row).
#   2. Total Items Sold and Total Quantity Sold lines.
#   3. Checkout Complete screen (checkout_complete = True).
#   4. Date printed as "2026 Nov 29 18:34" (month name = no 2/3 confusion).
#   5. Short receipt number format: R-YYMMDD-HHMM (e.g. R-261129-1834).
#   6. Date and receipt printed at size "normal" (larger, clearer).
#   7. Phone numbers grouped with hyphens (078-290-5853) so 2 vs 3 reads cleanly.
#   8. Line items and numeric rows now printed at size "normal" so the printer
#      cannot confuse 2 with 3; totals sit flush against the right edge.
#   9. FIXED: Changed all "row" types to "text" so subtotal, totals, and change
#      sit on the same line as the label, exactly like the products.
#  10. FIXED: Removed name-matching for decimal products. System now accepts
#      any decimal typed by the user. Amount mode calculates exact fractional
#      quantities and deducts them from stock.
#  11. FIXED: Credit sale now ALLOWS checkout without a phone number.
#      Debtor is recorded by name even if phone is empty.
#  12. No emojis.
#
# LAYOUT WRAP (previous revision):
#   - Wrapped in bordered card containers matching the Cash Dashboard summary
#     style: one outer card, checkout-complete inside a card, the two-column
#     sale area inside a card, cart/totals compacted for less scrolling.
#   - No logic changes.
#
# ADDED (this revision):
#   - "Find / Reprint Receipt" card: search sales by receipt number (partial
#     match, e.g. "202612" or "R-2612"), list matching receipts, click one to
#     view the receipt and print it (Thermal / PDF / WhatsApp).
#   - "Last Receipt (Reprint)" now has a Print to Thermal button (it previously
#     only showed text + PDF).
#   - Layout wrappers kept intact.

import streamlit as st
import streamlit.components.v1 as components
import pandas as pd
from datetime import datetime
import json

from backend.core.db_adapter import (
    load_products,
    save_products,
    load_sales,
    save_sales,
    record_customer_purchase,
    process_checkout_batch
)

from backend.modules.receipt import (
    generate_receipt,
    generate_receipt_pdf,
    generate_premium_receipt,
    generate_thermal_receipt,
    generate_html_receipt
)
from backend.modules.cash_register import record_cash_sale, record_credit_sale

from backend.analytics.debtors_engine import (
    get_credit_score,
    get_blocked_customers,
    create_debt,
    load_debtors
)

from backend.modules.loyalty import add_loyalty_points, redeem_points, get_customer_loyalty_info
from backend.modules.shift_manager import update_shift_stats, get_active_shift_for_branch
from backend.utils.utils import generate_whatsapp_receipt, get_whatsapp_link


# ==============================
# CLEANTER (BLUETOOTH THERMAL PRINTER) INTEGRATION
# ==============================
CLEANTER_PRINT_URL = "http://localhost:9100/print"
CLEANTER_HEALTH_URL = "http://localhost:9100/health"


# ---------- HELPERS FOR DATE, RECEIPT NUMBER, PHONE ----------

def _friendly_date():
    """Date with month name to prevent digit confusion."""
    return datetime.now().strftime("%Y %b %d %H:%M")


def _short_receipt_number():
    """Short receipt number: R-YYMMDD-HHMM (e.g. R-261129-1834)."""
    return datetime.now().strftime("R-%y%m%d-%H%M")


def _format_phone(raw):
    """
    Group a Zimbabwe phone number with hyphens so digits don't blur.
    """
    if not raw:
        return ""
    digits = "".join(ch for ch in str(raw) if ch.isdigit())
    if len(digits) == 10:
        return f"{digits[0:3]}-{digits[3:6]}-{digits[6:10]}"
    return str(raw)


def _cleanter_payload_from_state():
    """
    Build a Cleanter-compatible receipt payload from stored session data.
    """
    cart = st.session_state.get("last_cart", [])
    receipt_no = st.session_state.get("last_receipt_no", "N/A")
    payment_method = st.session_state.get("last_payment_method", "CASH")
    customer_name = st.session_state.get("last_customer_display", "Walk-in")
    customer_phone = st.session_state.get("last_customer_phone", "")
    subtotal = float(st.session_state.get("last_subtotal", 0) or 0)
    discount = float(st.session_state.get("last_discount_amount", 0) or 0)
    tax = float(st.session_state.get("last_tax_amount", 0) or 0)
    final_total = float(st.session_state.get("last_final_total", 0) or 0)
    cash_received = float(st.session_state.get("last_cash_received", 0) or 0)
    change = float(st.session_state.get("last_change", 0) or 0)

    return _build_cleanter_payload(
        cart=cart,
        receipt_no=receipt_no,
        payment_method=payment_method,
        customer_name=customer_name,
        customer_phone=customer_phone,
        subtotal=subtotal,
        discount=discount,
        tax=tax,
        final_total=final_total,
        cash_received=cash_received,
        change=change,
    )


def _build_cleanter_payload(cart, receipt_no, payment_method, customer_name,
                            customer_phone, subtotal, discount, tax,
                            final_total, cash_received, change):
    """Build a Cleanter-compatible receipt payload from explicit values."""
    content = []

    content.append({
        "type": "text", "text": "AZIEL INVESTMENTS",
        "align": "center", "bold": True, "size": "normal",
    })
    content.append({
        "type": "text", "text": "Your Business, Our Priority",
        "align": "center", "size": "small",
    })
    content.append({"type": "divider"})

    content.append({
        "type": "text", "text": f"Receipt: {receipt_no}",
        "size": "normal", "bold": True,
    })
    content.append({
        "type": "text", "text": f"Date: {_friendly_date()}", "size": "normal",
    })
    content.append({
        "type": "text", "text": f"Customer: {customer_name}", "size": "small",
    })
    if customer_phone:
        content.append({
            "type": "text", "text": f"Phone: {_format_phone(customer_phone)}",
            "size": "small",
        })
    content.append({"type": "divider"})

    total_lines = 0
    total_qty_sold = 0.0

    for item in cart:
        name = str(item.get("name", "Item"))[:14]
        qty = float(item.get("qty", 1))
        line_total = float(item.get("total", 0))
        price = float(item.get("price", 0))

        total_lines += 1
        total_qty_sold += qty

        if qty.is_integer():
            qty_str = f"{int(qty)}"
        else:
            qty_str = f"{qty:.2f}"

        line_text = (
            f"{name:<14}"
            f"{qty_str:>3}"
            f" x "
            f"{price:<5.2f}"
            f"{line_total:>7.2f}"
        )

        content.append({
            "type": "text", "text": line_text, "size": "normal",
        })

    content.append({"type": "divider"})

    content.append({
        "type": "text", "text": f"{'Subtotal':<22}{f'${subtotal:.2f}':>10}",
        "size": "normal",
    })
    content.append({
        "type": "text", "text": f"{'Items Sold':<22}{f'{int(total_lines)}':>10}",
        "size": "normal",
    })
    content.append({
        "type": "text", "text": f"{'Total Qty':<22}{f'{total_qty_sold:.2f}':>10}",
        "size": "normal",
    })

    if discount > 0:
        content.append({
            "type": "text", "text": f"{'Discount':<22}{f'-${discount:.2f}':>10}",
            "size": "normal",
        })
    if tax > 0:
        content.append({
            "type": "text", "text": f"{'Tax':<22}{f'${tax:.2f}':>10}",
            "size": "normal",
        })

    content.append({
        "type": "text", "text": f"{'TOTAL':<22}{f'${final_total:.2f}':>10}",
        "bold": True, "size": "normal",
    })

    content.append({
        "type": "text", "text": f"Payment: {payment_method}", "size": "normal",
    })
    if payment_method == "CASH" and cash_received > 0:
        content.append({
            "type": "text", "text": f"{'Cash':<22}{f'${cash_received:.2f}':>10}",
            "size": "normal",
        })
        content.append({
            "type": "text", "text": f"{'Change':<22}{f'${change:.2f}':>10}",
            "size": "normal",
        })

    content.append({"type": "divider"})
    content.append({
        "type": "text", "text": "Thank you for shopping!",
        "align": "center", "size": "small",
    })
    content.append({
        "type": "text", "text": "Phone: 071-395-5305",
        "align": "center", "size": "small",
    })
    content.append({
        "type": "text", "text": "Phone: 077-606-7967",
        "align": "center", "size": "small",
    })
    content.append({"type": "feed", "lines": 1})

    return {"content": content}


def render_thermal_print_button(payload_dict, show_success_return=False):
    """Render a button that sends the receipt payload to Cleanter via browser fetch."""
    payload_json = json.dumps(payload_dict)

    success_js = ""
    if show_success_return:
        success_js = """
            const container = document.getElementById('printActionContainer');
            if (container) {
              container.innerHTML = `
                <button onclick="window.location.reload();" style="
                  background:#0b5d1e;color:#ffffff;border:none;border-radius:8px;
                  padding:12px 20px;font-size:16px;font-weight:600;cursor:pointer;
                  width:100%;">
                  Receipt Printed Successfully - Return to Add to Cart
                </button>
              `;
            }
        """

    html = f"""
    <div id="printActionContainer" style="font-family: sans-serif;">
      <button id="cleanterPrintBtn" style="
        background:#0b5d1e;color:#ffffff;border:none;border-radius:8px;
        padding:12px 20px;font-size:16px;font-weight:600;cursor:pointer;
        width:100%;">
        Print to Thermal
      </button>
      <div id="cleanterStatus" style="
        margin-top:8px;font-size:14px;min-height:20px;color:#333;">
      </div>
    </div>
    <script>
    (function() {{
      const btn = document.getElementById('cleanterPrintBtn');
      const statusEl = document.getElementById('cleanterStatus');
      const printUrl = "{CLEANTER_PRINT_URL}";
      const payload = {payload_json};

      btn.addEventListener('click', async function() {{
        statusEl.style.color = '#333';
        statusEl.textContent = 'Sending to printer...';
        btn.disabled = true;
        try {{
          const res = await fetch(printUrl, {{
            method: 'POST',
            headers: {{ 'Content-Type': 'application/json' }},
            body: JSON.stringify(payload),
            targetAddressSpace: 'loopback'
          }});
          if (res.ok) {{
            statusEl.style.color = '#0b5d1e';
            statusEl.textContent = 'Receipt sent to printer.';
            {success_js}
          }} else {{
            statusEl.style.color = '#a30000';
            statusEl.textContent = 'Printer returned error code: ' + res.status;
            btn.disabled = false;
          }}
        }} catch (err) {{
          statusEl.style.color = '#a30000';
          statusEl.textContent =
            'Cannot reach Cleanter. Open the Cleanter app on this device, ' +
            'tap Start, and make sure the printer is paired. (' + err.message + ')';
          btn.disabled = false;
        }}
      }});
    }})();
    </script>
    """
    components.html(html, height=160)


def render_cleanter_health_check():
    html = f"""
    <div style="font-family: sans-serif;">
      <button id="cleanterHealthBtn" style="
        background:#444;color:#fff;border:none;border-radius:6px;
        padding:8px 14px;font-size:13px;cursor:pointer;">
        Check Cleanter
      </button>
      <span id="cleanterHealthStatus" style="margin-left:10px;font-size:13px;"></span>
    </div>
    <script>
    (function() {{
      const btn = document.getElementById('cleanterHealthBtn');
      const out = document.getElementById('cleanterHealthStatus');
      btn.addEventListener('click', async function() {{
        out.style.color = '#333';
        out.textContent = 'Checking...';
        try {{
          const res = await fetch("{CLEANTER_HEALTH_URL}", {{
            method: 'GET',
            targetAddressSpace: 'loopback'
          }});
          if (res.ok) {{
            out.style.color = '#0b5d1e';
            out.textContent = 'Cleanter is running.';
          }} else {{
            out.style.color = '#a30000';
            out.textContent = 'Cleanter responded with ' + res.status;
          }}
        }} catch (err) {{
          out.style.color = '#a30000';
          out.textContent = 'Cleanter not reachable: ' + err.message;
        }}
      }});
    }})();
    </script>
    """
    components.html(html, height=60)


# ==============================
# SESSION INIT
# ==============================
def init_session():
    if "cart" not in st.session_state:
        st.session_state.cart = []
    if "receipt" not in st.session_state:
        st.session_state.receipt = ""
    if "last_receipt" not in st.session_state:
        st.session_state.last_receipt = ""
    if "receipt_no" not in st.session_state:
        st.session_state.receipt_no = None
    if "show_receipt" not in st.session_state:
        st.session_state.show_receipt = False
    if "shift_id" not in st.session_state:
        st.session_state.shift_id = None
    if "saved_carts" not in st.session_state:
        st.session_state.saved_carts = {}
    if "recent_customers" not in st.session_state:
        st.session_state.recent_customers = []
    if "receipt_style" not in st.session_state:
        st.session_state.receipt_style = "Standard"
    if "checkout_processing" not in st.session_state:
        st.session_state.checkout_processing = False
    if "customer_name_input" not in st.session_state:
        st.session_state.customer_name_input = "Walk-in"
    if "customer_phone_input" not in st.session_state:
        st.session_state.customer_phone_input = ""
    if "checkout_complete" not in st.session_state:
        st.session_state.checkout_complete = False
    # ---- receipt search (ADDED) ----
    if "receipt_search_query" not in st.session_state:
        st.session_state.receipt_search_query = ""
    if "receipt_search_selected" not in st.session_state:
        st.session_state.receipt_search_selected = None


# ==============================
# BRANCH HELPERS
# ==============================
def _get_session_branch():
    return (
        st.session_state.get("current_branch_code")
        or st.session_state.get("user_branch")
        or "HO"
    )


def _ensure_branch_consistency():
    current = _get_session_branch()
    last = st.session_state.get("_pos_last_branch")
    if last != current:
        for k in list(st.session_state.keys()):
            if k.startswith("_products_cache_"):
                del st.session_state[k]
        st.session_state["_pos_last_branch"] = current


def _drop_product_cache():
    for k in list(st.session_state.keys()):
        if k.startswith("_products_cache_"):
            del st.session_state[k]


# ==============================
# CART HELPERS
# ==============================
def add_item_to_cart(cart, product, qty, is_decimal):
    barcode = product["barcode"]
    stock = float(product["stock"])
    price = float(product["price"])

    for item in cart:
        if item["barcode"] == barcode:
            new_qty = float(item["qty"]) + float(qty)
            if new_qty > stock + 0.001:
                return False, float(item["qty"]), True
            item["qty"] = new_qty
            item["total"] = new_qty * price
            return False, new_qty, False

    cart.append({
        "barcode": barcode,
        "name": product["name"],
        "price": price,
        "cost": float(product["cost"]),
        "qty": float(qty),
        "total": price * float(qty),
    })
    return True, float(qty), False


# ==============================
# CUSTOMER SUGGESTIONS
# ==============================
def get_customer_suggestions(branch_id: str):
    try:
        sales_df = load_sales(branch_id=branch_id)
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
            c for c in customers
            if str(c).strip() and str(c).strip().lower() != "walk-in"
        ]
        return sorted(set(customers))
    except Exception as e:
        print(f"Error getting customer suggestions: {e}")
        return []


def get_customer_phone_suggestions(branch_id: str):
    try:
        sales_df = load_sales(branch_id=branch_id)
        if sales_df.empty:
            return {}
        customer_col = None
        phone_col = None
        for col in ["customer_name", "customer", "Customer"]:
            if col in sales_df.columns:
                customer_col = col
                break
        for col in ["customer_phone", "phone", "Phone"]:
            if col in sales_df.columns:
                phone_col = col
                break
        if not customer_col or not phone_col:
            return {}
        phones = {}
        for _, row in sales_df.iterrows():
            name = row.get(customer_col)
            phone = row.get(phone_col)
            if name and str(name).strip() and str(name).strip().lower() != "walk-in":
                if phone and str(phone).strip():
                    phones[str(name).strip()] = str(phone).strip()
        return phones
    except Exception as e:
        print(f"Error getting customer phone suggestions: {e}")
        return {}


# ==============================
# RECEIPT SEARCH (ADDED)
# ==============================
def _search_receipts(branch_id, query):
    """
    Return a DataFrame of receipts matching the query (partial, case-insensitive)
    on receipt_no. One row per receipt_no, with the sales lines grouped.
    Returns columns: receipt_no, sale_date, customer_name, customer_phone,
    payment_method, final_total, lines (list of dicts), profit.
    """
    if not query or not str(query).strip():
        return pd.DataFrame()

    q = str(query).strip().lower()
    try:
        sales_df = load_sales(branch_id=branch_id)
    except Exception as e:
        print(f"[pos] receipt search load_sales failed: {e}")
        return pd.DataFrame()

    if sales_df is None or sales_df.empty:
        return pd.DataFrame()

    if "receipt_no" not in sales_df.columns:
        return pd.DataFrame()

    mask = sales_df["receipt_no"].astype(str).str.lower().str.contains(q, na=False)
    matched = sales_df[mask].copy()
    if matched.empty:
        return pd.DataFrame()

    # Group lines by receipt_no
    records = []
    for rno, grp in matched.groupby("receipt_no", dropna=False):
        first = grp.iloc[0]
        lines = []
        for _, r in grp.iterrows():
            lines.append({
                "barcode": str(r.get("barcode", "")),
                "name": str(r.get("product_name", r.get("name", "Item"))),
                "qty": float(r.get("items", r.get("qty", 1)) or 1),
                "price": float(r.get("total", 0) or 0) / max(float(r.get("items", 1) or 1), 1),
                "total": float(r.get("total", 0) or 0),
                "cost": 0.0,
            })
        records.append({
            "receipt_no": str(rno),
            "sale_date": first.get("sale_date"),
            "customer_name": str(first.get("customer_name", "Walk-in") or "Walk-in"),
            "customer_phone": str(first.get("customer_phone", "") or ""),
            "payment_method": str(first.get("payment_method", "CASH") or "CASH"),
            "final_total": float(first.get("final_total", first.get("total", 0)) or 0),
            "lines": lines,
            "profit": float(pd.to_numeric(grp.get("profit", 0), errors="coerce").fillna(0).sum()),
        })

    df = pd.DataFrame(records)
    if "sale_date" in df.columns:
        df["sale_date"] = pd.to_datetime(df["sale_date"], errors="coerce")
        df = df.sort_values("sale_date", ascending=False)
    return df.reset_index(drop=True)


def _receipt_from_record(rec):
    """
    Build (cart, subtotal, final_total, discount, tax, cash_received, change)
    from a receipt record produced by _search_receipts.
    Values we don't have are defaulted sensibly.
    """
    cart = rec.get("lines", [])
    subtotal = sum(float(l.get("total", 0) or 0) for l in cart)
    final_total = float(rec.get("final_total", subtotal) or subtotal)
    discount = max(subtotal - final_total, 0.0)
    tax = 0.0
    cash_received = final_total if str(rec.get("payment_method", "")).upper() == "CASH" else 0.0
    change = 0.0
    return cart, subtotal, final_total, discount, tax, cash_received, change


# ==============================
# PRODUCTS (session-scoped)
# ==============================
def get_products():
    branch_id = _get_session_branch()
    cache_key = f"_products_cache_{branch_id}"
    if cache_key not in st.session_state:
        st.session_state[cache_key] = load_products(branch_id=branch_id)
    return st.session_state[cache_key]


# ==============================
# CREDIT CHECK
# ==============================
def get_credit_scores(branch_id: str):
    try:
        df = get_credit_score()
        if df is not None and not df.empty and "branch_id" in df.columns:
            df = df[df["branch_id"].astype(str).str.upper() == str(branch_id).upper()]
        return df
    except Exception:
        return pd.DataFrame()


def check_credit_allowed(customer_phone, amount):
    branch_id = _get_session_branch()
    if not customer_phone:
        # CHANGE: Allow credit without phone — debtor will be recorded by name
        return True, "No phone - credit will be recorded by name"
    scores_df = get_credit_scores(branch_id)
    if scores_df.empty:
        return True, "New customer"
    match = scores_df[scores_df["phone"] == customer_phone]
    if match.empty:
        return True, "New customer - limited credit allowed"
    score = int(match.iloc[0]["credit_score"])
    if score <= 30:
        return False, "Customer blocked due to poor credit history"
    if score <= 60 and amount > 100:
        return False, "Credit limit exceeded for medium risk customer"
    return True, "Credit approved"


# ==============================
# DEBTORS
# ==============================
def get_debtors_for_branch(branch_id: str):
    try:
        df = load_debtors(branch_id=branch_id)
        if df is not None and not df.empty and "branch_id" in df.columns:
            df = df[df["branch_id"].astype(str).str.upper() == str(branch_id).upper()]
        return df
    except Exception:
        return pd.DataFrame()


def has_active_credit(phone):
    branch_id = _get_session_branch()
    debts = get_debtors_for_branch(branch_id)
    if debts.empty:
        return False
    match = debts[(debts["phone"] == phone) & (debts["balance"] > 0)]
    return not match.empty


# ==============================
# STOCK VALIDATION
# ==============================
def check_stock_available(products_df, cart):
    for item in cart:
        product = products_df[products_df["barcode"] == item["barcode"]]
        if product.empty:
            return False, f"{item['name']} not found"
        stock = float(product.iloc[0]["stock"])
        qty = float(item["qty"])
        if qty > stock + 0.001:
            return False, f"{item['name']} only has {stock:.2f} units available"
    return True, "OK"


# ==============================
# SAVED CARTS
# ==============================
def save_current_cart(cart_name):
    if cart_name and st.session_state.cart:
        st.session_state.saved_carts[cart_name] = st.session_state.cart.copy()
        return True
    return False


def load_saved_cart(cart_name):
    if cart_name in st.session_state.saved_carts:
        st.session_state.cart = st.session_state.saved_carts[cart_name].copy()
        return True
    return False


# ==============================
# RECENT CUSTOMERS
# ==============================
def add_recent_customer(name, phone):
    customer = {"name": name, "phone": phone}
    st.session_state.recent_customers = [
        c for c in st.session_state.recent_customers if c["phone"] != phone
    ]
    st.session_state.recent_customers.insert(0, customer)
    st.session_state.recent_customers = st.session_state.recent_customers[:10]


# ==============================
# SHIFT STATUS
# ==============================
def get_branch_shift_status(branch_id):
    active_shift = get_active_shift_for_branch(branch_id)
    if active_shift:
        return {
            "active": True,
            "shift_id": active_shift.get("shift_id"),
            "started_by": active_shift.get("cashier_name", "Unknown"),
            "start_time": active_shift.get("start_time"),
            "opening_cash": active_shift.get("opening_cash", 0),
            "branch_name": active_shift.get("branch_name", ""),
        }
    return {
        "active": False, "shift_id": None, "started_by": None,
        "start_time": None, "opening_cash": 0, "branch_name": "",
    }


# ==============================
# CART OPS
# ==============================
def remove_from_cart(index):
    st.session_state.cart.pop(index)
    return True


def update_cart_quantity(index, new_qty):
    if index < len(st.session_state.cart):
        try:
            new_qty = float(new_qty)
            if new_qty <= 0:
                st.session_state.cart.pop(index)
            else:
                st.session_state.cart[index]["qty"] = new_qty
                st.session_state.cart[index]["total"] = (
                    new_qty * st.session_state.cart[index]["price"]
                )
            return True
        except ValueError:
            return False
    return False


def supports_decimal_quantity(product_name, category=""):
    """Always return True to allow decimals regardless of name."""
    return True


# ==============================
# POS PAGE - CARD-WRAPPED LAYOUT
# ==============================
def pos_page():
    init_session()
    _ensure_branch_consistency()

    st.title("AZIEL INVESTMENTS POS")
    st.caption("Point of Sale")

    try:
        st.image("aziellogo.png", width=90)
    except Exception:
        pass

    products_df = get_products()
    cart = st.session_state.cart

    # ---------- Shift status ----------
    user_branch = _get_session_branch()
    branch_shift = get_branch_shift_status(user_branch)
    active_shift_id = branch_shift.get("shift_id") if branch_shift.get("active") else None
    session_shift_id = st.session_state.get("active_shift_id")
    shift_to_use = active_shift_id if active_shift_id else session_shift_id
    st.session_state.branch_shift_id = shift_to_use
    st.session_state.branch_shift_active = branch_shift.get("active", False)

    if branch_shift.get("active"):
        st.success(f"Shift ACTIVE - {branch_shift.get('branch_name', user_branch)}")
    else:
        st.warning("No active shift. Start one in Cash Dashboard.")
        if st.session_state.get("role") in ["owner", "manager"]:
            if st.button("Go to Cash Dashboard", use_container_width=True):
                st.session_state.current_page = "Cash Dashboard"
                st.rerun()

    st.markdown("---")

    # ============================================================
    # CHECKOUT COMPLETE MODE (WRAPPED IN A BORDERED CARD)
    # ============================================================
    if st.session_state.get("checkout_complete", False) and st.session_state.get("receipt", ""):
        with st.container(border=True):
            st.subheader("Checkout Complete - Receipt")
            st.success("Transaction completed successfully.")
            st.caption("Option 1: Print to Thermal. Option 2: Skip printing and start a new sale.")

            action_col1, action_col2 = st.columns(2)

            with action_col1:
                st.markdown("**Print Receipt**")
                render_thermal_print_button(
                    _cleanter_payload_from_state(), show_success_return=True
                )

            with action_col2:
                st.markdown("**Return to Add to Cart**")
                if st.button(
                    "Return to Add to Cart",
                    key="return_to_cart_btn",
                    use_container_width=True,
                    type="primary",
                ):
                    st.session_state.show_receipt = False
                    st.session_state.checkout_complete = False
                    st.session_state.receipt = ""
                    st.session_state.cart = []
                    st.rerun()

            st.markdown("---")

            with st.expander("View Receipt Text / HTML", expanded=False):
                style = st.session_state.get("receipt_style", "Standard")
                if style == "HTML Print":
                    html_receipt = generate_html_receipt(
                        cart=st.session_state.get("last_cart", []),
                        total_amount=st.session_state.get("last_subtotal", 0),
                        receipt_no=st.session_state.get("last_receipt_no", "N/A"),
                        payment_method=st.session_state.get("last_payment_method", "CASH"),
                        customer_name=st.session_state.get("last_customer_display", "Walk-in"),
                        discount_amount=st.session_state.get("last_discount_amount", 0),
                        tax_amount=st.session_state.get("last_tax_amount", 0),
                        final_total=st.session_state.get("last_final_total", 0),
                        cash_received=st.session_state.get("last_cash_received", 0),
                        change=st.session_state.get("last_change", 0),
                    )
                    st.components.v1.html(html_receipt, height=400, scrolling=True)
                else:
                    st.text_area(
                        "Receipt preview", st.session_state.receipt,
                        height=200, key="receipt_preview_complete",
                    )

                pdf_file = generate_receipt_pdf(st.session_state.receipt)
                if pdf_file:
                    st.download_button(
                        "Download PDF", data=pdf_file,
                        file_name=(
                            f"receipt_{st.session_state.get('last_receipt_no', 'receipt')}.pdf"
                        ),
                        mime="application/pdf",
                        key="download_pdf_receipt_complete",
                        use_container_width=True,
                    )

                customer_phone_data = st.session_state.get("last_customer_phone", "")
                if customer_phone_data:
                    wa = generate_whatsapp_receipt(
                        st.session_state.get("last_cart", []),
                        st.session_state.get("last_subtotal", 0),
                        st.session_state.get("last_receipt_no", "N/A"),
                        st.session_state.get("last_payment_method", "CASH"),
                        st.session_state.get("last_customer_display", "Walk-in"),
                        st.session_state.get("last_final_total", 0),
                        st.session_state.get("last_discount_amount", 0),
                        st.session_state.get("last_tax_amount", 0),
                        st.session_state.get("last_cash_received", 0),
                        st.session_state.get("last_change", 0),
                    )
                    link = get_whatsapp_link(customer_phone_data, wa)
                    if link:
                        st.markdown(
                            f'<a href="{link}" target="_blank">'
                            f'<button style="background:#25D366;color:white;'
                            f'border:none;border-radius:30px;padding:10px 20px;'
                            f'width:100%;cursor:pointer;">Send via WhatsApp</button></a>',
                            unsafe_allow_html=True,
                        )
        return

    # ============================================================
    # FIND / REPRINT RECEIPT CARD (ADDED)
    # ============================================================
    with st.container(border=True):
        st.markdown("**Find / Reprint Receipt**")
        st.caption("Search by part of the receipt number (e.g. 202612 or R-2612). Click a receipt to view and print it.")

        fc1, fc2 = st.columns([4, 1])
        with fc1:
            search_query = st.text_input(
                "Search receipt number",
                value=st.session_state.get("receipt_search_query", ""),
                key="receipt_search_input",
                label_visibility="collapsed",
                placeholder="e.g. 202612 or R-2612",
            )
        with fc2:
            search_btn = st.button("Search", key="receipt_search_btn", use_container_width=True)

        if search_btn:
            st.session_state.receipt_search_query = search_query
            st.session_state.receipt_search_selected = None

        active_query = st.session_state.get("receipt_search_query", "").strip()
        if active_query:
            results = _search_receipts(user_branch, active_query)
            if results.empty:
                st.info(f"No receipts found matching '{active_query}'.")
            else:
                st.caption(f"{len(results)} receipt(s) found. Click one to load it.")
                # Render each result as a button-like row
                for idx, rec in results.iterrows():
                    label = (
                        f"{rec['receipt_no']} — {rec['payment_method']} "
                        f"${rec['final_total']:.2f} — {rec['customer_name']}"
                    )
                    if rec.get("sale_date") is not None:
                        try:
                            label += f" — {pd.Timestamp(rec['sale_date']).strftime('%Y-%m-%d %H:%M')}"
                        except Exception:
                            pass
                    if st.button(label, key=f"receipt_result_{idx}_{rec['receipt_no']}",
                                 use_container_width=True):
                        st.session_state.receipt_search_selected = rec.to_dict()

        selected = st.session_state.get("receipt_search_selected")
        if selected:
            st.markdown("---")
            st.markdown(f"**Selected Receipt: {selected.get('receipt_no', '')}**")

            cart_r, subtotal_r, final_r, disc_r, tax_r, cash_r, change_r = _receipt_from_record(selected)

            # Build Cleanter payload from the selected record
            payload_r = _build_cleanter_payload(
                cart=cart_r,
                receipt_no=selected.get("receipt_no", "N/A"),
                payment_method=selected.get("payment_method", "CASH"),
                customer_name=selected.get("customer_name", "Walk-in"),
                customer_phone=selected.get("customer_phone", ""),
                subtotal=subtotal_r,
                discount=disc_r,
                tax=tax_r,
                final_total=final_r,
                cash_received=cash_r,
                change=change_r,
            )

            rc1, rc2 = st.columns(2)
            with rc1:
                render_thermal_print_button(payload_r, show_success_return=False)
            with rc2:
                receipt_text_r = generate_receipt(
                    cart_r, subtotal_r, selected.get("receipt_no", "N/A"),
                    selected.get("payment_method", "CASH"),
                    selected.get("customer_name", "Walk-in"),
                    disc_r, tax_r, cash_r, change_r, final_r,
                )
                pdf_r = generate_receipt_pdf(receipt_text_r)
                if pdf_r:
                    st.download_button(
                        "Download PDF", data=pdf_r,
                        file_name=f"receipt_{selected.get('receipt_no', 'receipt')}.pdf",
                        mime="application/pdf",
                        key="download_pdf_selected_receipt",
                        use_container_width=True,
                    )

            with st.expander("View Receipt Text", expanded=False):
                st.text_area(
                    "Receipt text", receipt_text_r, height=200,
                    key="selected_receipt_text",
                )

    # ============================================================
    # TWO-COLUMN SALE CARD (WRAPPED IN ONE BORDERED CONTAINER)
    # ============================================================
    with st.container(border=True):
        left_col, right_col = st.columns([3, 2], gap="medium")

        with left_col:
            if products_df.empty:
                st.warning(f"No products found for branch {user_branch}.")
                if st.button("Go to Inventory"):
                    st.session_state.current_page = "Inventory"
                    st.rerun()
                return

            sales_df = load_sales(branch_id=user_branch)
            if not sales_df.empty and "name" in sales_df.columns:
                top_products = sales_df.groupby("name")["items"].sum().nlargest(6).index.tolist()
                quick_products = products_df[products_df["name"].isin(top_products)]
            else:
                quick_products = products_df.head(6)

            if not quick_products.empty:
                st.markdown("**Quick Products**")
                qcols = st.columns(3)
                for idx, (_, product) in enumerate(quick_products.iterrows()):
                    with qcols[idx % 3]:
                        if st.button(
                            f"{product['name'][:12]}\n${product['price']:.2f}",
                            key=f"quick_{product['barcode']}_{idx}",
                            use_container_width=True,
                        ):
                            if product["stock"] <= 0:
                                st.toast(f"{product['name']} out of stock")
                            else:
                                is_dec = supports_decimal_quantity(
                                    product["name"], product.get("category", "")
                                )
                                added_new, new_qty, exceeded = add_item_to_cart(
                                    cart, product, 1.0, is_dec
                                )
                                if exceeded:
                                    st.toast(f"Stock limit reached ({float(product['stock']):.2f})")
                                elif added_new:
                                    st.toast(f"Added {product['name']}")
                                else:
                                    qty_text = f"{new_qty:.2f}" if is_dec else f"{int(new_qty)}"
                                    st.toast(f"Updated {product['name']} to qty {qty_text}")

            st.markdown("**Search Product**")
            s1, s2, s3 = st.columns([3, 1, 1])
            with s1:
                search = st.text_input(
                    "Search", placeholder="Name or barcode",
                    key="search_input", label_visibility="collapsed",
                )
            with s2:
                quick_qty = st.number_input(
                    "Qty", min_value=0.0, value=1.0, step=0.5, format="%.2f",
                    key="quick_qty", label_visibility="collapsed",
                )
            with s3:
                quick_mode = st.selectbox(
                    "Mode", ["Qty", "Amt"], key="quick_mode",
                    label_visibility="collapsed",
                )

            filtered_df = products_df.copy()
            if search:
                filtered_df = products_df[
                    products_df["barcode"].astype(str).str.contains(search, case=False)
                    | products_df["name"].str.contains(search, case=False)
                ]

            if not filtered_df.empty:
                selected_product = st.selectbox(
                    "Product", filtered_df["name"].tolist(),
                    key="product_select", label_visibility="collapsed",
                )
                if selected_product:
                    product = filtered_df[filtered_df["name"] == selected_product].iloc[0]
                    is_decimal = supports_decimal_quantity(
                        product["name"], product.get("category", "")
                    )

                    p1, p2, p3 = st.columns(3)
                    with p1:
                        st.caption(f"Price: ${product['price']:.2f}")
                    with p2:
                        if product["stock"] <= 0:
                            st.caption("Stock: OUT")
                        elif product["stock"] <= product["reorder_level"]:
                            st.caption(f"Stock: {product['stock']:.2f} (LOW)")
                        else:
                            st.caption(f"Stock: {product['stock']:.2f}")
                    with p3:
                        st.caption(f"Category: {product['category']}")

                    final_qty = quick_qty
                    price_per_unit = float(product["price"])
                    if quick_mode == "Amt":
                        if quick_qty > 0 and price_per_unit > 0:
                            final_qty = quick_qty / price_per_unit
                        else:
                            final_qty = 0
                    if final_qty <= 0:
                        final_qty = 0

                    if st.button(
                        "Add to Cart", key="add_to_cart_btn",
                        use_container_width=True, type="primary",
                    ):
                        if product["stock"] <= 0:
                            st.toast(f"{product['name']} out of stock")
                        elif final_qty <= 0:
                            st.toast("Enter a valid quantity or amount")
                        elif final_qty > product["stock"]:
                            st.toast(f"Only {product['stock']:.2f} available for {product['name']}")
                        else:
                            added_new, new_qty, exceeded = add_item_to_cart(
                                cart, product, final_qty, is_decimal
                            )
                            if exceeded:
                                st.toast(f"Stock limit reached ({float(product['stock']):.2f})")
                            elif added_new:
                                qty_text = f"{final_qty:.2f}"
                                st.toast(f"Added {product['name']} x{qty_text}")
                            else:
                                qty_text = f"{new_qty:.2f}"
                                st.toast(f"Updated {product['name']} to qty {qty_text}")

            st.markdown("---")

            st.markdown(f"**Cart ({len(cart)} items)**")

            if not cart:
                st.info("Cart is empty.")
            else:
                for idx, item in enumerate(cart):
                    c1, c2, c3, c4 = st.columns([4, 1, 1, 1])
                    with c1:
                        qty_display = (
                            int(item["qty"])
                            if float(item["qty"]).is_integer()
                            else f"{item['qty']:.2f}"
                        )
                        st.markdown(
                            f"**{item['name'][:22]}**  \n"
                            f"<small>{qty_display} x ${item['price']:.2f}</small>",
                            unsafe_allow_html=True,
                        )
                    with c2:
                        st.markdown(f"**${item['total']:.2f}**")
                    with c3:
                        if st.button("Minus", key=f"minus_{idx}_{item['barcode']}"):
                            update_cart_quantity(idx, float(item["qty"]) - 1)
                            st.rerun()
                    with c4:
                        if st.button("Del", key=f"del_{idx}_{item['barcode']}"):
                            remove_from_cart(idx)
                            st.rerun()

        with right_col:
            if not cart:
                st.info("Add items to see totals and checkout.")
                return

            cart_df = pd.DataFrame(cart)
            subtotal = cart_df["total"].sum()

            st.markdown("**Totals**")
            t1, t2 = st.columns(2)
            with t1:
                discount_type = st.selectbox(
                    "Discount", ["NONE", "PERCENT", "FIXED"],
                    key="discount_type", label_visibility="collapsed",
                )
            with t2:
                discount_value = st.number_input(
                    "Value", min_value=0.0, value=0.0,
                    key="discount_value", label_visibility="collapsed",
                )

            tax_rate = st.number_input("Tax %", min_value=0.0, value=0.0, key="tax_rate")

            discount_amount = 0
            if discount_type == "PERCENT":
                discount_amount = subtotal * (discount_value / 100)
            elif discount_type == "FIXED":
                discount_amount = discount_value

            tax_amount = ((subtotal - discount_amount) * tax_rate) / 100
            final_total = (subtotal - discount_amount) + tax_amount

            m1, m2, m3 = st.columns(3)
            with m1:
                st.metric("Subtotal", f"${subtotal:.2f}")
            with m2:
                st.metric("Discount", f"-${discount_amount:.2f}")
            with m3:
                st.metric("TOTAL", f"${final_total:.2f}")

            st.markdown("---")

            st.markdown("**Customer**")
            customer_suggestions = get_customer_suggestions(user_branch)
            customer_phones = get_customer_phone_suggestions(user_branch)

            all_options = (
                ["Walk-in"] + customer_suggestions if customer_suggestions else ["Walk-in"]
            )
            current_name = st.session_state.get("customer_name_input", "Walk-in")
            if (
                current_name not in all_options
                and current_name != "Walk-in"
                and current_name.strip()
            ):
                all_options.append(current_name)

            selected_customer = st.selectbox(
                "Customer", options=all_options,
                index=all_options.index(current_name) if current_name in all_options else 0,
                key="customer_name_select", label_visibility="collapsed",
            )
            new_customer_name = st.text_input(
                "New customer name (optional)",
                placeholder="Or type a new name",
                key="new_customer_name_input", label_visibility="collapsed",
            )
            if new_customer_name.strip():
                selected_customer = new_customer_name.strip()

            st.session_state.customer_name_input = selected_customer

            auto_phone = (
                customer_phones.get(selected_customer, "")
                if selected_customer != "Walk-in" else ""
            )
            customer_phone = st.text_input(
                "Phone",
                value=st.session_state.get("customer_phone_input", auto_phone),
                key="customer_phone_field", label_visibility="collapsed",
                placeholder="Phone number",
            )
            st.session_state.customer_phone_input = customer_phone

            customer_display = (
                selected_customer.strip().title()
                if selected_customer and selected_customer.strip() else "Walk-in"
            )
            customer_phone_clean = customer_phone.strip() if customer_phone else ""

            if customer_display != "Walk-in" and customer_phone_clean:
                add_recent_customer(customer_display, customer_phone_clean)

            st.markdown("---")

            receipt_style = st.selectbox(
                "Receipt Format",
                ["Standard", "Premium (Boxed)", "Thermal (58mm)", "HTML Print"],
                key="receipt_style_selector", label_visibility="collapsed",
            )
            st.session_state.receipt_style = receipt_style

            st.markdown("**Payment**")
            p1, p2 = st.columns(2)
            with p1:
                payment_method = st.selectbox(
                    "Method", ["CASH", "ECOCASH", "CARD", "CREDIT"],
                    key="payment_method", label_visibility="collapsed",
                )
            with p2:
                cash_received = st.number_input(
                    "Cash received", min_value=0.0, value=0.0,
                    key="cash_received", label_visibility="collapsed",
                )

            change = cash_received - final_total
            can_checkout = True

            if payment_method == "CASH":
                if cash_received < final_total:
                    st.error(f"Insufficient. Need ${final_total - cash_received:.2f} more.")
                    can_checkout = False
                else:
                    st.success(f"Change: ${change:.2f}")
            elif payment_method == "CREDIT":
                # CHANGED: Phone is NO LONGER required for credit sales.
                # Debtor is recorded by name even if phone is empty.
                if customer_display == "Walk-in" or not customer_display.strip():
                    st.error("Credit sale requires a customer NAME (not Walk-in).")
                    can_checkout = False
                else:
                    allowed, msg = check_credit_allowed(customer_phone_clean, final_total)
                    if not allowed:
                        st.error(f"Credit denied: {msg}")
                        can_checkout = False
                    else:
                        if customer_phone_clean:
                            st.warning(f"Credit approved: {msg}")
                        else:
                            st.warning(
                                "Credit approved (no phone) — debtor will be "
                                "recorded by name only."
                            )

            # Loyalty
            points_earned = 0
            points_used = 0
            if customer_phone_clean and payment_method != "CREDIT":
                loyalty = get_customer_loyalty_info(customer_phone_clean)
                if loyalty and loyalty["points"] >= 100:
                    st.markdown("---")
                    st.caption(
                        f"{loyalty['points']} points available "
                        f"(worth ${loyalty['points']/100:.2f})"
                    )
                    redeem = st.checkbox("Redeem points", key="redeem_points_checkbox")
                    if redeem:
                        max_redeem = min(loyalty["points"], final_total * 100)
                        points_to_redeem = st.number_input(
                            "Points", min_value=100, max_value=int(max_redeem),
                            step=100, value=min(500, int(max_redeem)),
                            key="points_to_redeem",
                        )
                        if points_to_redeem >= 100:
                            ok, disc, _msg = redeem_points(
                                customer_phone_clean, points_to_redeem, None
                            )
                            if ok:
                                final_total -= disc
                                points_used = points_to_redeem
                                st.success(f"Redeemed {points_to_redeem} points for -${disc:.2f}")

            st.markdown("---")

            a1, a2 = st.columns(2)
            with a1:
                if st.button("Clear Cart", key="clear_cart_btn", use_container_width=True):
                    st.session_state.cart = []
                    st.rerun()
            with a2:
                if not st.session_state.branch_shift_active:
                    st.button(
                        "Checkout", key="checkout_btn", type="primary",
                        use_container_width=True, disabled=True,
                    )
                elif st.session_state.checkout_processing:
                    st.button(
                        "Processing...", key="checkout_btn", type="primary",
                        use_container_width=True, disabled=True,
                    )
                else:
                    if st.button(
                        "CHECKOUT", key="checkout_btn", type="primary",
                        use_container_width=True,
                    ):
                        if not can_checkout:
                            st.error("Fix payment before checkout.")
                            st.stop()

                        fresh = load_products(branch_id=_get_session_branch())
                        stock_ok, stock_msg = check_stock_available(fresh, cart)
                        if not stock_ok:
                            st.error(f"Stock error: {stock_msg}")
                            _drop_product_cache()
                            st.stop()

                        receipt_no = _short_receipt_number()
                        st.session_state.receipt_no = receipt_no

                        shift_id = (
                            st.session_state.branch_shift_id
                            or st.session_state.get("shift_id", "")
                        )

                        if customer_phone_clean and payment_method != "CREDIT":
                            try:
                                points_earned = add_loyalty_points(
                                    customer_name=customer_display,
                                    phone=customer_phone_clean,
                                    amount_spent=final_total,
                                    receipt_no=receipt_no,
                                )
                            except Exception:
                                points_earned = 0

                        st.session_state.checkout_processing = True

                        checkout_data = {
                            "cart": cart.copy(),
                            "receipt_no": receipt_no,
                            "payment_method": payment_method,
                            "customer_name": customer_display,
                            "customer_phone": customer_phone_clean,
                            "final_total": final_total,
                            "shift_id": shift_id,
                            "cashier": st.session_state.get("username", "system"),
                        }

                        success, message = process_checkout_batch(
                            branch_id=_get_session_branch(),
                            checkout_data=checkout_data,
                        )

                        if success:
                            style = st.session_state.get("receipt_style", "Standard")
                            if style == "Premium (Boxed)":
                                receipt_text = generate_premium_receipt(
                                    cart=cart.copy(), total_amount=subtotal,
                                    receipt_no=receipt_no,
                                    payment_method=payment_method,
                                    customer_name=customer_display,
                                    customer_phone=customer_phone_clean,
                                    discount_amount=discount_amount,
                                    discount_percent=(
                                        discount_value if discount_type == "PERCENT" else 0
                                    ),
                                    tax_amount=tax_amount, tax_percent=tax_rate,
                                    cash_received=cash_received, change=change,
                                    final_total=final_total,
                                    loyalty_points_earned=points_earned,
                                    loyalty_points_used=points_used,
                                )
                            elif style == "Thermal (58mm)":
                                receipt_text = generate_thermal_receipt(
                                    cart=cart.copy(), total_amount=subtotal,
                                    receipt_no=receipt_no,
                                    payment_method=payment_method,
                                    customer_name=customer_display,
                                    final_total=final_total,
                                )
                            else:
                                receipt_text = generate_receipt(
                                    cart.copy(), subtotal, receipt_no, payment_method,
                                    customer_display, discount_amount, tax_amount,
                                    cash_received, change, final_total,
                                )

                            st.session_state.last_cart = cart.copy()
                            st.session_state.last_subtotal = subtotal
                            st.session_state.last_receipt_no = receipt_no
                            st.session_state.last_payment_method = payment_method
                            st.session_state.last_customer_display = customer_display
                            st.session_state.last_customer_phone = customer_phone_clean
                            st.session_state.last_discount_amount = discount_amount
                            st.session_state.last_tax_amount = tax_amount
                            st.session_state.last_cash_received = cash_received
                            st.session_state.last_change = change
                            st.session_state.last_final_total = final_total
                            st.session_state.last_points_earned = points_earned
                            st.session_state.last_points_used = points_used
                            st.session_state.receipt = receipt_text
                            st.session_state.last_receipt = receipt_text
                            st.session_state.show_receipt = True
                            st.session_state.checkout_complete = True
                            st.session_state.cart = []
                            st.session_state.checkout_processing = False
                            _drop_product_cache()
                            st.success("Transaction completed.")
                            st.rerun()
                        else:
                            st.error(f"Checkout failed: {message}")
                            st.session_state.checkout_processing = False
                            _drop_product_cache()

            if st.session_state.saved_carts:
                with st.expander("Saved Carts", expanded=False):
                    for cname in list(st.session_state.saved_carts.keys()):
                        cc1, cc2 = st.columns([3, 1])
                        with cc1:
                            st.caption(cname)
                        with cc2:
                            if st.button("Load", key=f"load_{cname}"):
                                load_saved_cart(cname)
                                st.rerun()

    # ============================================================
    # LAST RECEIPT (REPRINT) — NOW WITH THERMAL PRINT (ADDED)
    # ============================================================
    if (
        st.session_state.last_receipt
        and not st.session_state.get("show_receipt", False)
        and not st.session_state.get("checkout_complete", False)
    ):
        with st.container(border=True):
            st.markdown("**Last Receipt (Reprint)**")
            st.text_area(
                "Last receipt", st.session_state.last_receipt,
                height=120, key="last_receipt_text",
            )
            lr1, lr2 = st.columns(2)
            with lr1:
                # NEW: Thermal print for the last receipt
                render_thermal_print_button(
                    _cleanter_payload_from_state(), show_success_return=False
                )
            with lr2:
                pdf = generate_receipt_pdf(st.session_state.last_receipt)
                if pdf:
                    st.download_button(
                        "Download PDF", data=pdf,
                        file_name="receipt_last.pdf",
                        mime="application/pdf",
                        key="download_last_pdf",
                        use_container_width=True,
                    )

    st.markdown("---")
    render_cleanter_health_check()

    if st.button("Refresh Page", key="refresh_page_btn", use_container_width=True):
        _drop_product_cache()
        st.rerun()


if __name__ == "__main__":
    pos_page()