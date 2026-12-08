# backend/modules/settings_page.py

import streamlit as st
import pandas as pd
from datetime import datetime, timedelta
import os
import json
import zipfile
import shutil
from pathlib import Path
import platform
import sys

# ==============================
# EMAIL REPORTS IMPORT
# ==============================
from backend.integrations.email_reports import (
    get_email_config, 
    save_email_config, 
    send_daily_report, 
    send_weekly_report, 
    send_low_stock_alert,
    test_email_connection,
    send_test_email
)

# ==============================
# DATABASE IMPORTS
# ==============================
from backend.core.db_adapter import (
    load_products, 
    load_sales, 
    load_customers, 
    load_branches,
    load_debtors,
    load_expenses,
    load_purchases,
    save_sales,
    init_data_folder,
    load_users
)

# ==============================
# SYSTEM CONSTANTS
# ==============================
SYSTEM_NAME = "SmartGro ERP System"
SYSTEM_VERSION = "3.0 (Zimbabwe Edition)"
FOUNDER = "King T Chingaona"
CO_DEVELOPER = "Walker Takaendesa"
RELEASE_DATE = "June 2026"
TARGET_MARKET = "Zimbabwe Retail Businesses"
COMPANY_NAME = "Aziel Investments"
COMPANY_ADDRESS = "Retreat Park, Harare, Zimbabwe"
COMPANY_PHONE = "+263 78 290 5853"
COMPANY_EMAIL = "info@azielinvestments.co.zw"


# ==============================
# SESSION STATE INIT
# ==============================
def init_settings_session():
    if "settings_initialized" not in st.session_state:
        st.session_state.settings_initialized = True
        st.session_state.settings_message = ""
        st.session_state.settings_message_type = ""
        st.session_state.settings_force_refresh = False
        st.session_state.settings_backup_created = False
        st.session_state.settings_export_done = False


# ==============================
# LOAD SETTINGS
# ==============================
def load_settings():
    """Load settings from file"""
    settings_file = Path("data/system_settings.json")
    if settings_file.exists():
        try:
            with open(settings_file, "r") as f:
                return json.load(f)
        except:
            return get_default_settings()
    return get_default_settings()


def get_default_settings():
    """Get default settings"""
    return {
        "store_name": "Aziel Investments",
        "store_phone": "+263 78 290 5853/ 0776067967",
        "store_email": "info@azielinvestments.co.zw",
        "store_address": "Retreat Park, Harare, Zimbabwe",
        "tax_rate": 15,
        "currency": "ZWL",
        "receipt_footer": "Thank you for shopping with us!",
        "system_name": SYSTEM_NAME,
        "system_version": SYSTEM_VERSION,
        "auto_backup": False,
        "backup_frequency": "daily",
        "data_retention_days": 90,
        "enable_ai_advisor": True,
        "enable_whatsapp_integration": True,
        "whatsapp_number": "+263 78 290 5853",
        "enable_sms": False,
        "sms_provider": "africastalking",
        "date_format": "YYYY-MM-DD",
        "time_format": "24h"
    }


def save_settings(settings):
    """Save settings to file"""
    settings_file = Path("data/system_settings.json")
    settings_file.parent.mkdir(exist_ok=True)
    with open(settings_file, "w") as f:
        json.dump(settings, f, indent=2)
    return True


def show_toast(message, type="info"):
    if type == "success":
        st.success(f"{message}")
    elif type == "error":
        st.error(f"{message}")
    elif type == "warning":
        st.warning(f"{message}")
    else:
        st.info(f"{message}")


# ==============================
# SYSTEM MANUAL
# ==============================
def get_system_manual():
    """Return the complete system manual"""
    now = datetime.now()
    current_date = now.strftime('%B %d, %Y')
    
    manual = f"""
{'='*70}
                    AZIEL INVESTMENTS - SMARTGRO ERP SYSTEM
                    COMPLETE USER MANUAL
{'='*70}

                        SYSTEM OVERVIEW
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

SmartGro is a comprehensive Enterprise Resource Planning (ERP) system designed 
specifically for retail businesses in Zimbabwe.

Developer Information:
- Founder & Lead Developer:  King T Chingaona
- Co-Developer:              Walker Takaendesa
- System Name:               SmartGro ERP System
- Version:                   3.0 (Zimbabwe Edition)
- Release Date:              June 2026
- Target Market:             Zimbabwe Retail Businesses

Key Features:
- Multi-branch support
- Role-based access control
- Point of Sale (POS)
- Inventory management
- Customer database and loyalty
- Debtors management
- Expense and income tracking
- Profit & Loss reporting
- Multi-currency support
- WhatsApp integration
- Email reporting system

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

                    SUPPORT & CONTACT
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Developer:          King T Chingaona, Walker Takaendesa
Email Support:      aziel@investments.co.zw
Phone Support:      +263 78 290 5853
Website:            www.azielinvestments.co.zw

Office Address:
Aziel Investments
Retreat Park, Harare
Zimbabwe

This manual was last updated on: {current_date}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
    return manual


# ==============================
# BACKUP FUNCTIONS
# ==============================
def create_backup():
    """Create a backup zip file of all data"""
    backup_dir = Path("backups")
    backup_dir.mkdir(exist_ok=True)
    
    backup_file = backup_dir / f"backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip"
    
    with zipfile.ZipFile(backup_file, 'w') as zipf:
        data_dir = Path("data")
        branch_dir = Path("branch_data")
        
        if data_dir.exists():
            for file in data_dir.glob("*.csv"):
                zipf.write(file, f"data/{file.name}")
            for file in data_dir.glob("*.json"):
                zipf.write(file, f"data/{file.name}")
        
        if branch_dir.exists():
            for branch in branch_dir.iterdir():
                if branch.is_dir():
                    for file in branch.glob("*.csv"):
                        zipf.write(file, f"branch_data/{branch.name}/{file.name}")
    
    return backup_file


def restore_backup(zip_file):
    """Restore data from backup zip file"""
    extract_path = Path("temp_restore")
    
    with zipfile.ZipFile(zip_file, 'r') as zipf:
        zipf.extractall(extract_path)
    
    if (extract_path / "data").exists():
        shutil.copytree(extract_path / "data", "data", dirs_exist_ok=True)
    
    if (extract_path / "branch_data").exists():
        shutil.copytree(extract_path / "branch_data", "branch_data", dirs_exist_ok=True)
    
    shutil.rmtree(extract_path)
    return True


# ==============================
# MAIN SETTINGS PAGE
# ==============================
def settings_page():
    """Settings Page with complete configuration"""
    
    init_settings_session()
    
    st.title("System Settings")
    st.caption(f"Configure {SYSTEM_NAME} - Version {SYSTEM_VERSION}")
    
    # Security check - only owner can access
    if st.session_state.get("role") != "owner":
        st.error("Access Denied. Only system owner can access settings.")
        return
    
    # Load current settings
    settings = load_settings()
    
    # ==============================
    # TABS
    # ==============================
    tab1, tab2, tab3, tab4, tab5, tab6, tab7, tab8 = st.tabs([
        "User Manual",
        "Store Settings",
        "Email Reports",
        "Backup & Restore",
        "System Info",
        "Data Management",
        "Advanced",
        "Migration (One-Time)"
    ])
    
    # ==============================
    # TAB 1: USER MANUAL
    # ==============================
    with tab1:
        st.markdown("## System User Manual")
        st.caption(f"Complete documentation for {SYSTEM_NAME}")
        
        col1, col2 = st.columns(2)
        
        with col1:
            st.markdown("""
            ### Manual Contents
            - System Overview
            - Installation Guide
            - Email Reporting Setup
            - Login & Access
            - Module Guide
            - Quick Start Guide
            - Troubleshooting
            - Support & Contact
            
            **Founder:** King T Chingaona
            **Co-Developer:** Walker Takaendesa
            **Version:** 3.0 (Zimbabwe Edition)
            """)
        
        with col2:
            manual_text = get_system_manual()
            current_date = datetime.now().strftime('%Y%m%d')
            
            st.download_button(
                label="Download TXT Manual",
                data=manual_text,
                file_name=f"SmartGro_Manual_{current_date}.txt",
                mime="text/plain",
                use_container_width=True
            )
        
        with st.expander("Preview Manual"):
            st.text_area("Manual Preview", manual_text[:3000], height=400)
    
    # ==============================
    # TAB 2: STORE SETTINGS
    # ==============================
    with tab2:
        st.markdown("## Store Information")
        st.caption("Configure your store details for receipts, invoices, and reports")
        
        col1, col2 = st.columns(2)
        
        with col1:
            store_name = st.text_input("Store Name *", value=settings.get("store_name", "Aziel Investments"))
            store_phone = st.text_input("Store Phone *", value=settings.get("store_phone", "+263 78 290 5853/ 0776067967"))
            store_email = st.text_input("Store Email *", value=settings.get("store_email", "info@azielinvestments.co.zw"))
        
        with col2:
            currency = st.selectbox("Default Currency", ["ZWL", "USD", "ZiG", "RAND"], 
                                   index=["ZWL", "USD", "ZiG", "RAND"].index(settings.get("currency", "ZWL")))
            tax_rate = st.number_input("Default Tax Rate (%)", min_value=0.0, max_value=100.0, 
                                      value=float(settings.get("tax_rate", 15)))
            date_format = st.selectbox("Date Format", ["YYYY-MM-DD", "DD/MM/YYYY", "MM/DD/YYYY"], 
                                      index=["YYYY-MM-DD", "DD/MM/YYYY", "MM/DD/YYYY"].index(settings.get("date_format", "YYYY-MM-DD")))
        
        store_address = st.text_area("Store Address", value=settings.get("store_address", "Retreat Park, Harare, Zimbabwe"))
        receipt_footer = st.text_input("Receipt Footer Message", value=settings.get("receipt_footer", "Thank you for shopping with us!"))
        
        if st.button("Save Store Settings", type="primary", use_container_width=True):
            settings["store_name"] = store_name
            settings["store_phone"] = store_phone
            settings["store_email"] = store_email
            settings["store_address"] = store_address
            settings["currency"] = currency
            settings["tax_rate"] = tax_rate
            settings["receipt_footer"] = receipt_footer
            settings["date_format"] = date_format
            
            if save_settings(settings):
                st.success("Store settings saved successfully!")
                st.rerun()
    
    # ==============================
    # TAB 3: EMAIL REPORTS
    # ==============================
    with tab3:
        st.markdown("## Email Reports Configuration")
        st.caption("Configure email settings for automated reports")
        
        email_config = get_email_config()
        
        col1, col2 = st.columns(2)
        with col1:
            if st.button("🔌 Test Email Connection", use_container_width=True):
                with st.spinner("Testing connection..."):
                    success, message = test_email_connection()
                    if success:
                        st.success(f"{message}")
                    else:
                        st.error(f"{message}")
        
        with col2:
            if st.button("Send Test Email", use_container_width=True):
                with st.spinner("Sending test email..."):
                    success, message = send_test_email()
                    if success:
                        st.success(f"{message}")
                    else:
                        st.error(f"{message}")
        
        st.markdown("---")
        st.markdown("### SMTP Settings")
        
        col1, col2 = st.columns(2)
        with col1:
            smtp_server = st.text_input("SMTP Server", value=email_config.get("smtp_server", "smtp.gmail.com"), key="email_smtp_server")
            smtp_port = st.number_input("SMTP Port", value=email_config.get("smtp_port", 587), step=1, key="email_smtp_port")
            sender_email = st.text_input("Sender Email", value=email_config.get("sender_email", ""), placeholder="your-email@gmail.com", key="email_sender")
        
        with col2:
            sender_password = st.text_input("App Password", type="password", value=email_config.get("sender_password", ""), 
                                            placeholder="16-character app password", key="email_password")
            st.caption("**Gmail users:** Generate an App Password at myaccount.google.com/apppasswords")
        
        st.markdown("### Recipients")
        recipients_text = st.text_area("Recipient Emails (one per line)", 
                                       value="\n".join(email_config.get("recipient_emails", [])),
                                       height=100,
                                       key="email_recipients")
        
        st.markdown("### Report Schedule")
        col1, col2 = st.columns(2)
        with col1:
            enable_daily = st.checkbox("Enable Daily Sales Report", value=email_config.get("enable_daily_report", False), key="email_enable_daily")
        with col2:
            enable_weekly = st.checkbox("Enable Weekly Sales Report", value=email_config.get("enable_weekly_report", False), key="email_enable_weekly")
        
        enable_low_stock = st.checkbox("Enable Low Stock Alerts", value=email_config.get("enable_low_stock_alert", False), key="email_enable_low_stock")
        
        if st.button("Save Email Settings", type="primary", use_container_width=True):
            recipients = [r.strip() for r in recipients_text.split("\n") if r.strip()]
            new_config = {
                "smtp_server": smtp_server,
                "smtp_port": smtp_port,
                "sender_email": sender_email,
                "sender_password": sender_password,
                "recipient_emails": recipients,
                "enable_daily_report": enable_daily,
                "enable_weekly_report": enable_weekly,
                "enable_low_stock_alert": enable_low_stock
            }
            if save_email_config(new_config):
                st.success("Email settings saved successfully!")
            else:
                st.error("Failed to save email settings")
    
    # ==============================
    # TAB 4: BACKUP & RESTORE
    # ==============================
    with tab4:
        st.markdown("## Backup & Restore")
        st.warning("Regular backups are recommended to prevent data loss")
        
        col1, col2 = st.columns(2)
        with col1:
            st.markdown("### Manual Backup")
            if st.button("Create Backup Now", use_container_width=True):
                with st.spinner("Creating backup..."):
                    backup_file = create_backup()
                    st.success(f"Backup created successfully!")
                    with open(backup_file, "rb") as f:
                        st.download_button(
                            label="Download Backup",
                            data=f,
                            file_name=backup_file.name,
                            mime="application/zip",
                            use_container_width=True
                        )
        
        with col2:
            st.markdown("### Restore Backup")
            uploaded_file = st.file_uploader("Restore from Backup", type=["zip"])
            if uploaded_file is not None:
                st.warning("Restoring will overwrite current data!")
                confirm = st.checkbox("I understand this will replace all current data")
                if confirm and st.button("Restore Backup", use_container_width=True):
                    with st.spinner("Restoring backup..."):
                        temp_zip = Path("temp_restore.zip")
                        with open(temp_zip, "wb") as f:
                            f.write(uploaded_file.getbuffer())
                        restore_backup(temp_zip)
                        temp_zip.unlink()
                        st.success("Backup restored successfully! Please restart the application.")
        
        st.markdown("---")
        st.markdown("### Existing Backups")
        backup_dir = Path("backups")
        if backup_dir.exists():
            backups = sorted(backup_dir.glob("backup_*.zip"), reverse=True)
            if backups:
                backup_data = []
                for backup in backups[:10]:
                    size = backup.stat().st_size / (1024 * 1024)
                    backup_data.append({
                        "File": backup.name,
                        "Date": datetime.fromtimestamp(backup.stat().st_mtime).strftime('%Y-%m-%d %H:%M:%S'),
                        "Size": f"{size:.2f} MB"
                    })
                st.dataframe(pd.DataFrame(backup_data), use_container_width=True, hide_index=True)
            else:
                st.info("No backups found")
    
    # ==============================
    # TAB 5: SYSTEM INFO
    # ==============================
    with tab5:
        st.markdown("## System Information")
        
        col1, col2 = st.columns(2)
        
        with col1:
            st.markdown("### System Details")
            st.write(f"**System Name:** {SYSTEM_NAME}")
            st.write(f"**Version:** {SYSTEM_VERSION}")
            st.write(f"**Founder:** {FOUNDER}")
            st.write(f"**Co-Developer:** {CO_DEVELOPER}")
            st.write(f"**Python Version:** {sys.version[:10]}")
            st.write(f"**OS:** {platform.system()} {platform.release()}")
        
        with col2:
            st.markdown("### Database Stats")
            try:
                products = load_products()
                sales = load_sales()
                customers = load_customers()
                branches = load_branches()
                debtors = load_debtors()
                expenses = load_expenses()
                users = load_users()
                
                total_sales_value = sales["total"].sum() if not sales.empty and "total" in sales.columns else 0
                total_profit = sales["profit"].sum() if not sales.empty and "profit" in sales.columns else 0
                total_debt = debtors["balance"].sum() if not debtors.empty and "balance" in debtors.columns else 0
                total_expenses = expenses["amount"].sum() if not expenses.empty and "amount" in expenses.columns else 0
                
                st.write(f"**Total Products:** {len(products)}")
                st.write(f"**Total Sales:** {len(sales)}")
                st.write(f"**Total Revenue:** ${total_sales_value:,.2f}")
                st.write(f"**Total Profit:** ${total_profit:,.2f}")
                st.write(f"**Total Customers:** {len(customers)}")
                st.write(f"**Total Branches:** {len(branches)}")
                st.write(f"**Total Users:** {len(users)}")
                st.write(f"**Total Debt:** ${total_debt:,.2f}")
                st.write(f"**Total Expenses:** ${total_expenses:,.2f}")
            except Exception as e:
                st.warning(f"Could not load statistics: {str(e)}")
        
        st.markdown("---")
        st.markdown("### Developer Information")
        st.markdown(f"""
        | Detail | Information |
        |--------|-------------|
        | **Founder & Lead Developer** | {FOUNDER} |
        | **Co-Developer** | {CO_DEVELOPER} |
        | **Company** | {COMPANY_NAME} |
        | **Location** | {COMPANY_ADDRESS} |
        | **Contact** | {COMPANY_PHONE} |
        | **Email** | {COMPANY_EMAIL} |
        """)
        
        st.markdown("---")
        if st.button("Clear System Cache", use_container_width=True):
            st.cache_data.clear()
            st.success("Cache cleared! Refresh the page.")
    
    # ==============================
    # TAB 6: DATA MANAGEMENT
    # ==============================
    with tab6:
        st.markdown("## Data Management")
        st.warning("These actions can permanently delete data. Use with caution.")
        
        col1, col2 = st.columns(2)
        
        with col1:
            st.markdown("### Clear Old Sales Data")
            days_to_keep = st.number_input("Keep data from last (days)", min_value=30, max_value=365, value=settings.get("data_retention_days", 90))
            
            if st.button("Clear Old Sales", use_container_width=True):
                confirm = st.checkbox("I understand this will delete old sales records permanently")
                if confirm:
                    sales_df = load_sales()
                    if not sales_df.empty and "date" in sales_df.columns:
                        sales_df["date"] = pd.to_datetime(sales_df["date"])
                        cutoff = datetime.now() - timedelta(days=days_to_keep)
                        filtered_df = sales_df[sales_df["date"] >= cutoff]
                        save_sales(filtered_df)
                        st.success(f"Removed records older than {days_to_keep} days.")
        
        with col2:
            st.markdown("### Export All Data")
            
            if st.button("Export All Data (CSV)", use_container_width=True):
                from io import BytesIO
                
                zip_buffer = BytesIO()
                with zipfile.ZipFile(zip_buffer, 'w') as zipf:
                    products_df = load_products()
                    sales_df = load_sales()
                    customers_df = load_customers()
                    debtors_df = load_debtors()
                    expenses_df = load_expenses()
                    purchases_df = load_purchases()
                    
                    for name, df in [("products", products_df), ("sales", sales_df), 
                                    ("customers", customers_df), ("debtors", debtors_df),
                                    ("expenses", expenses_df), ("purchases", purchases_df)]:
                        if not df.empty:
                            csv_data = df.to_csv(index=False).encode('utf-8')
                            zipf.writestr(f"{name}_{datetime.now().strftime('%Y%m%d')}.csv", csv_data)
                
                zip_buffer.seek(0)
                st.download_button(
                    label="Download All Data (ZIP)",
                    data=zip_buffer,
                    file_name=f"all_data_export_{datetime.now().strftime('%Y%m%d')}.zip",
                    mime="application/zip",
                    use_container_width=True
                )
    
    # ==============================
    # TAB 7: ADVANCED
    # ==============================
    with tab7:
        st.markdown("## Advanced Settings")
        
        st.markdown("### AI & Intelligence")
        col1, col2 = st.columns(2)
        
        with col1:
            enable_ai_advisor = st.checkbox("Enable AI Business Advisor", value=settings.get("enable_ai_advisor", True))
        with col2:
            enable_voice = st.checkbox("Enable Voice Commands", value=settings.get("enable_voice", False))
        
        st.markdown("### Security")
        col1, col2 = st.columns(2)
        with col1:
            session_timeout = st.number_input("Session Timeout (minutes)", min_value=5, max_value=120, 
                                             value=settings.get("session_timeout", 30))
        with col2:
            max_login_attempts = st.number_input("Max Login Attempts", min_value=3, max_value=10, 
                                                value=settings.get("max_login_attempts", 5))
        
        if st.button("Save Advanced Settings", type="primary", use_container_width=True):
            settings.update({
                "enable_ai_advisor": enable_ai_advisor,
                "enable_voice": enable_voice,
                "session_timeout": session_timeout,
                "max_login_attempts": max_login_attempts,
            })
            save_settings(settings)
            st.success("Advanced settings saved successfully!")
            st.rerun()
    
    # ==============================
    # TAB 8: MIGRATION (ONE-TIME)
    # ==============================
    with tab8:
        st.markdown("## One-Time Migration: Floating Credits → Debtors")
        st.caption(
            "This copies all rows from `floating_credits` into the `debtors` table. "
            "Safe to re-run — rows already in `debtors` are skipped."
        )
        
        st.info(
            "**Why this migration?**\n\n"
            "The Debtors page is switching from the `floating_credits` table to the "
            "`debtors` table (which is what POS credit sales write to). Run this once "
            "to merge existing records. Then we can safely remove the floating module."
        )
        
        st.markdown("### Pre-Migration Check")
        col1, col2 = st.columns(2)
        with col1:
            if st.button("Count Floating Credits", use_container_width=True):
                try:
                    from backend.core.db_adapter import get_db_cursor
                    with get_db_cursor() as (cur, conn):
                        if cur:
                            cur.execute("SELECT COUNT(*) AS c FROM floating_credits")
                            r = cur.fetchone()
                            cnt = r.get("c", 0) if isinstance(r, dict) else r[0]
                            st.info(f"Rows in floating_credits: **{cnt}**")
                except Exception as e:
                    st.error(f"Could not count: {e}")
        
        with col2:
            if st.button("Count Debtors", use_container_width=True):
                try:
                    from backend.core.db_adapter import get_db_cursor
                    with get_db_cursor() as (cur, conn):
                        if cur:
                            cur.execute("SELECT COUNT(*) AS c FROM debtors")
                            r = cur.fetchone()
                            cnt = r.get("c", 0) if isinstance(r, dict) else r[0]
                            st.info(f"Rows in debtors: **{cnt}**")
                except Exception as e:
                    st.error(f"Could not count: {e}")
        
        st.markdown("---")
        st.markdown("### Run Migration")
        st.warning(
            "This will copy data from floating_credits into debtors. "
            "It will NOT delete anything from floating_credits. "
            "Existing debtors are preserved (duplicates are skipped by debt_id)."
        )
        
        if st.button("Run Migration Now", type="primary", use_container_width=True, key="run_migration_btn"):
            with st.spinner("Migrating..."):
                try:
                    from backend.scripts.migrate_floating_to_debtors import migrate_floating_to_debtors
                    m, s, errs = migrate_floating_to_debtors()
                    
                    if m > 0 or s > 0:
                        st.success(f"✅ Migration complete — Migrated: {m} | Skipped: {s}")
                    else:
                        st.info(f"No rows to migrate. Migrated: {m}, Skipped: {s}")
                    
                    if errs:
                        st.warning(f"{len(errs)} errors — see details below")
                        with st.expander("Show errors"):
                            st.code("\n".join(errs[:50]))
                    
                    st.cache_data.clear()
                except Exception as e:
                    st.error(f"Migration failed: {e}")
                    import traceback
                    with st.expander("Traceback"):
                        st.code(traceback.format_exc())


# ==============================
# MAIN
# ==============================
if __name__ == "__main__":
    settings_page()