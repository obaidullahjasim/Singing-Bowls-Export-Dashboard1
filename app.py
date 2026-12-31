import os
import re
import time
import sqlite3
import smtplib
from email.message import EmailMessage
from urllib.parse import urlparse

import streamlit as st
import pandas as pd
import requests
from bs4 import BeautifulSoup
import dns.resolver
from google import genai

# -----------------------------------------------------------------------------
# CONFIGURATION & DATABASE
# -----------------------------------------------------------------------------
DB_PATH = "singing_bowl_buyers.db"
EMAIL_REGEX = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
PHONE_REGEX = re.compile(r"(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}")


def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS buyers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_name TEXT,
                contact_name TEXT,
                email TEXT UNIQUE,
                phone TEXT,
                website TEXT,
                domain TEXT,
                city TEXT,
                state TEXT,
                source TEXT,
                email_valid INTEGER DEFAULT 0,
                validation_reason TEXT,
                buyer_type TEXT DEFAULT 'Unclassified',
                relevance_score INTEGER DEFAULT 0,
                ai_notes TEXT,
                email_sent INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS email_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                buyer_id INTEGER,
                email TEXT,
                subject TEXT,
                status TEXT,
                error_msg TEXT,
                sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (buyer_id) REFERENCES buyers(id)
            )
            """
        )


def extract_domain(url: str) -> str:
    if not url:
        return ""
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    try:
        netloc = urlparse(url).netloc.lower()
        return netloc.replace("www.", "")
    except Exception:
        return ""


def insert_buyer(record: dict) -> tuple[bool, str]:
    email = (record.get("email") or "").strip().lower()
    domain = extract_domain(record.get("website", ""))
    if not email and not domain and not record.get("phone"):
        return False, "Skipped: no email, website, or phone."

    with get_conn() as conn:
        # Duplicate prevention by email or domain
        if email:
            exists = conn.execute(
                "SELECT id FROM buyers WHERE lower(email) = ?", (email,)
            ).fetchone()
            if exists:
                return False, f"Duplicate email skipped: {email}"
        if domain:
            exists = conn.execute(
                "SELECT id FROM buyers WHERE lower(domain) = ? AND domain != ''",
                (domain,),
            ).fetchone()
            if exists:
                return False, f"Duplicate domain skipped: {domain}"

        conn.execute(
            """
            INSERT INTO buyers
            (company_name, contact_name, email, phone, website, domain, city, state, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.get("company_name", "").strip(),
                record.get("contact_name", "").strip(),
                email if email else None,
                record.get("phone", "").strip(),
                record.get("website", "").strip(),
                domain,
                record.get("city", "").strip(),
                record.get("state", "").strip(),
                record.get("source", "Manual"),
            ),
        )
        return True, f"Saved: {record.get('company_name') or email}"


 
# MODULE: DATA EXTRACTION (SCRAPE WEBSITE FOR EMAIL & PHONE)
# -----------------------------------------------------------------------------
def scrape_contact_info(url: str) -> tuple[list[str], list[str], str]:
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        resp = requests.get(url, headers=headers, timeout=10)
        soup = BeautifulSoup(resp.text, "html.parser")
        text = soup.get_text(" ", strip=True)
        emails = sorted(
            {
                e.lower()
                for e in EMAIL_REGEX.findall(resp.text)
                if not e.lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp"))
            }
        )
        phones = sorted(set(PHONE_REGEX.findall(text)))
        title = soup.title.string.strip() if soup.title and soup.title.string else ""
        return emails, phones, title
    except Exception as exc:
        return [], [], f"Error: {exc}"


 
# MODULE: EMAIL VALIDATION (FORMAT + DNS MX RECORD)
# -----------------------------------------------------------------------------
def validate_email_address(email: str) -> tuple[bool, str]:
    if not email:
        return False, "Empty email"
    email = email.strip().lower()
    if not re.fullmatch(EMAIL_REGEX, email):
        return False, "Invalid syntax"

    domain = email.split("@")[-1]
    blocked_domains = {"example.com", "test.com", "domain.com", "email.com"}
    if domain in blocked_domains:
        return False, "Placeholder domain"

    try:
        records = dns.resolver.resolve(domain, "MX", lifetime=4)
        if records:
            return True, "Valid (MX verified)"
        return False, "No MX record found"
    except Exception:
        return False, "DNS/MX lookup failed"


# -----------------------------------------------------------------------------
# MODULE: GEMINI AI CLASSIFICATION (google-genai SDK)
# -----------------------------------------------------------------------------
def classify_buyer_with_gemini(api_key: str, row: dict) -> tuple[str, int, str]:
    client = genai.Client(api_key=api_key)
    prompt = f"""
    Classify this potential US buyer for an Indian exporter of singing bowls and home decor.
    Company: {row.get('company_name')}
    Contact: {row.get('contact_name')}
    Email: {row.get('email')}
    Website: {row.get('website')}
    City/State: {row.get('city')}, {row.get('state')}
    Source: {row.get('source')}

    Respond in EXACTLY this 3-line format:
    TYPE: <B2B Business | Individual | Irrelevant>
    SCORE: <0-100 integer>
    NOTES: <1 short sentence explaining why>
    """
    try:
        response = client.models.generate_content(
            model="gemini-3.8-flash",
            contents=prompt,
        )
        text = response.text or ""
        buyer_type = "Unclassified"
        score = 50
        notes = text.strip().replace("\n", " ")

        for line in text.splitlines():
            if line.upper().startswith("TYPE:"):
                buyer_type = line.split(":", 1)[1].strip()
            elif line.upper().startswith("SCORE:"):
                digits = re.findall(r"\d+", line)
                if digits:
                    score = min(100, max(0, int(digits[0])))
            elif line.upper().startswith("NOTES:"):
                notes = line.split(":", 1)[1].strip()
        return buyer_type, score, notes
    except Exception as exc:
        return "Error", 0, str(exc)



# MODULE: GMAIL SENDER WITH PDF ATTACHMENT
# -----------------------------------------------------------------------------
def send_gmail(
    sender_email: str,
    app_password: str,
    to_email: str,
    subject: str,
    body: str,
    pdf_bytes: bytes | None = None,
    pdf_name: str = "Product_Presentation.pdf",
) -> tuple[bool, str]:
    msg = EmailMessage()
    msg["From"] = sender_email
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(body)

    if pdf_bytes:
        msg.add_attachment(
            pdf_bytes,
            maintype="application",
            subtype="pdf",
            filename=pdf_name,
        )

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15) as smtp:
            smtp.login(sender_email, app_password)
            smtp.send_message(msg)
        return True, "Sent"
    except Exception as exc:
        return False, str(exc)


 
# STREAMLIT UI
# -----------------------------------------------------------------------------
st.set_page_config(page_title="Singing Bowls Export Dashboard", layout="wide")
init_db()

st.title("Singing Bowls Export — Buyer Discovery & Outreach Dashboard")
st.caption("India → USA Export Automation | Discovery, Validation, Gemini AI Classification & Gmail Outreach")

# Sidebar Configuration
with st.sidebar:
    st.header("API & Gmail Settings")
    gemini_key = st.text_input("Gemini API Key", value=os.getenv("GEMINI_API_KEY", ""), type="password")
    gmail_user = st.text_input("Gmail Address", value=os.getenv("GMAIL_USER", ""))
    gmail_pass = st.text_input("Gmail App Password", value=os.getenv("GMAIL_APP_PASSWORD", ""), type="password")
    st.divider()
    st.markdown(
        "**Note:** Use a 16-character Gmail **App Password** (not your normal Gmail password). "
        "Keep daily send volume low with delays to avoid spam flags."
    )

tabs = st.tabs([
    "1. Buyer Discovery",
    "2. Database & Validation",
    "3. Gemini AI Classification",
    "4. Gmail Outreach",
    "5. Email History & Report",
])

# --- TAB 1: BUYER DISCOVERY ---
with tabs[0]:
    st.subheader("Narrowed Search Builder (State → City)")
    col1, col2, col3 = st.columns(3)
    product_kw = col1.text_input("Product / Buyer Keyword", "singing bowls wholesale")
    state_kw = col2.text_input("US State", "Texas")
    city_kw = col3.text_input("US City", "Houston")

    st.info(
        f"**Suggested Google Search:** `{product_kw} showrooms in {city_kw}, {state_kw}`  \n"
        f"**Suggested LinkedIn Search:** `Buyer OR \"Purchasing Manager\" AND \"{product_kw}\"`"
    )

    st.divider()
    st.subheader("Option A: Extract Contacts from a Website URL")
    url_input = st.text_input("Website URL (e.g., https://example-showroom.com)")
    if st.button("Extract & Save Lead"):
        if url_input:
            emails, phones, title = scrape_contact_info(url_input)
            st.write("Extracted emails:", emails)
            st.write("Extracted phones:", phones)
            saved_count = 0
            if emails:
                for em in emails:
                    ok, msg = insert_buyer({
                        "company_name": title[:80] if not title.startswith("Error:") else "",
                        "email": em,
                        "phone": phones[0] if phones else "",
                        "website": url_input,
                        "city": city_kw,
                        "state": state_kw,
                        "source": "Website Scraper",
                    })
                    if ok:
                        saved_count += 1
                    st.caption(msg)
            elif phones:
                ok, msg = insert_buyer({
                    "company_name": title[:80] if not title.startswith("Error:") else "",
                    "phone": phones[0],
                    "website": url_input,
                    "city": city_kw,
                    "state": state_kw,
                    "source": "Website Scraper (Phone Only)",
                })
                st.caption(msg)
            else:
                st.warning("No email or phone found on the homepage.")

    st.divider()
    st.subheader("Option B: Upload Lead File (CSV or Excel)")
    uploaded = st.file_uploader("Upload CSV / XLSX with columns: company_name, contact_name, email, phone, website, city, state", type=["csv", "xlsx"])
    if uploaded and st.button("Import Leads"):
        df_up = pd.read_csv(uploaded) if uploaded.name.endswith(".csv") else pd.read_excel(uploaded)
        df_up = df_up.fillna("")
        added, dupes = 0, 0
        for _, r in df_up.iterrows():
            ok, _ = insert_buyer({
                "company_name": str(r.get("company_name", "")),
                "contact_name": str(r.get("contact_name", "")),
                "email": str(r.get("email", "")),
                "phone": str(r.get("phone", "")),
                "website": str(r.get("website", "")),
                "city": str(r.get("city", city_kw)),
                "state": str(r.get("state", state_kw)),
                "source": f"Upload: {uploaded.name}",
            })
            if ok:
                added += 1
            else:
                dupes += 1
        st.success(f"Imported **{added}** new leads. Skipped **{dupes}** duplicates/empty rows.")

    st.divider()
    st.subheader("Option C: Quick Manual Add")
    with st.form("manual_add"):
        c1, c2, c3 = st.columns(3)
        m_company = c1.text_input("Company Name")
        m_contact = c2.text_input("Contact Name")
        m_email = c3.text_input("Email")
        c4, c5, c6 = st.columns(3)
        m_phone = c4.text_input("Phone")
        m_web = c5.text_input("Website")
        m_source = c6.text_input("Source", "Google Maps / LinkedIn")
        if st.form_submit_button("Add Buyer"):
            ok, msg = insert_buyer({
                "company_name": m_company,
                "contact_name": m_contact,
                "email": m_email,
                "phone": m_phone,
                "website": m_web,
                "city": city_kw,
                "state": state_kw,
                "source": m_source,
            })
            if ok:
                st.success(msg)
            else:
                st.warning(msg)

# --- TAB 2: DATABASE & EMAIL VALIDATION ---
with tabs[1]:
    st.subheader("Stored Buyers & Email Validation")
    if st.button("Run Email Validation (Format + MX Check) on All Leads"):
        with get_conn() as conn:
            rows = conn.execute("SELECT id, email FROM buyers").fetchall()
            valid_count = 0
            for r in rows:
                is_valid, reason = validate_email_address(r["email"] or "")
                conn.execute(
                    "UPDATE buyers SET email_valid = ?, validation_reason = ? WHERE id = ?",
                    (1 if is_valid else 0, reason, r["id"]),
                )
                if is_valid:
                    valid_count += 1
        st.success(f"Validation complete: **{valid_count}** / {len(rows)} emails passed.")

    with get_conn() as conn:
        df_buyers = pd.read_sql_query("SELECT * FROM buyers ORDER BY id DESC", conn)
    st.dataframe(df_buyers, use_container_width=True)

# --- TAB 3: GEMINI AI CLASSIFICATION ---
with tabs[2]:
    st.subheader("Gemini AI Lead Classification (B2B vs. Individual)")
    if st.button("Classify Unclassified Leads with Gemini"):
        if not gemini_key:
            st.error("Enter your Gemini API Key in the sidebar first.")
        else:
            with get_conn() as conn:
                rows = conn.execute(
                    "SELECT * FROM buyers WHERE buyer_type = 'Unclassified' OR buyer_type = 'Error'"
                ).fetchall()
                if not rows:
                    st.info("No unclassified leads left.")
                else:
                    prog = st.progress(0.0)
                    for i, r in enumerate(rows):
                        b_type, score, notes = classify_buyer_with_gemini(gemini_key, dict(r))
                        conn.execute(
                            "UPDATE buyers SET buyer_type = ?, relevance_score = ?, ai_notes = ? WHERE id = ?",
                            (b_type, score, notes, r["id"]),
                        )
                        prog.progress((i + 1) / len(rows))
                    st.success(f"Classified **{len(rows)}** leads.")

    with get_conn() as conn:
        df_cls = pd.read_sql_query(
            "SELECT id, company_name, email, buyer_type, relevance_score, ai_notes FROM buyers ORDER BY relevance_score DESC",
            conn,
        )
    st.dataframe(df_cls, use_container_width=True)

# --- TAB 4: GMAIL OUTREACH ---
with tabs[3]:
    st.subheader("Personalized Gmail Outreach (with PDF Attachment)")
    with get_conn() as conn:
        eligible = conn.execute(
            "SELECT * FROM buyers WHERE email_valid = 1 AND email_sent = 0 ORDER BY relevance_score DESC"
        ).fetchall()

    st.write(f"Eligible leads (valid email & not yet contacted): **{len(eligible)}**")
    subject_tpl = st.text_input("Email Subject", "Handcrafted Singing Bowls Supplier from India — Wholesale Catalog")
    body_tpl = st.text_area(
        "Email Body (use {company} and {contact} placeholders)",
        value=(
            "Hi {contact},\n\n"
            "I came across {company} and wanted to share our handcrafted singing bowls "
            "exported directly from India for wellness stores and home decor showrooms.\n\n"
            "Please find our product presentation PDF attached for details and wholesale pricing.\n\n"
            "Best regards,\nObaidullah Jasim"
        ),
        height=180,
    )
    pdf_file = st.file_uploader("Attach Product Presentation PDF", type=["pdf"])
    delay_sec = st.slider("Delay between emails (seconds, anti-spam)", 2, 15, 5)
    max_send = st.number_input("Max emails to send in this batch", min_value=1, max_value=50, value=min(5, max(1, len(eligible))))

    if st.button("Send Outreach Batch"):
        if not gmail_user or not gmail_pass:
            st.error("Enter your Gmail address and App Password in the sidebar.")
        elif not eligible:
            st.warning("No eligible leads found. Run Email Validation first.")
        else:
            pdf_bytes = pdf_file.read() if pdf_file else None
            pdf_name = pdf_file.name if pdf_file else "Product_Presentation.pdf"
            sent_ok = 0
            for idx, r in enumerate(eligible[: int(max_send)]):
                contact_label = r["contact_name"] or "Team"
                company_label = r["company_name"] or "your store"
                body = body_tpl.format(company=company_label, contact=contact_label)
                ok, err = send_gmail(gmail_user, gmail_pass, r["email"], subject_tpl, body, pdf_bytes, pdf_name)
                with get_conn() as conn:
                    if ok:
                        sent_ok += 1
                        conn.execute("UPDATE buyers SET email_sent = 1 WHERE id = ?", (r["id"],))
                        conn.execute(
                            "INSERT INTO email_history (buyer_id, email, subject, status, error_msg) VALUES (?, ?, ?, ?, ?)",
                            (r["id"], r["email"], subject_tpl, "Sent", ""),
                        )
                    else:
                        conn.execute(
                            "INSERT INTO email_history (buyer_id, email, subject, status, error_msg) VALUES (?, ?, ?, ?, ?)",
                            (r["id"], r["email"], subject_tpl, "Failed", err),
                        )
                if idx < int(max_send) - 1:
                    time.sleep(delay_sec)
            st.success(f"Batch complete: **{sent_ok}** sent.")

# --- TAB 5: EMAIL HISTORY & REPORT ---
with tabs[4]:
    st.subheader("Outreach Metrics & History")
    with get_conn() as conn:
        total = conn.execute("SELECT COUNT(*) FROM buyers").fetchone()[0]
        valid = conn.execute("SELECT COUNT(*) FROM buyers WHERE email_valid = 1").fetchone()[0]
        b2b = conn.execute("SELECT COUNT(*) FROM buyers WHERE buyer_type LIKE '%B2B%'").fetchone()[0]
        sent = conn.execute("SELECT COUNT(*) FROM buyers WHERE email_sent = 1").fetchone()[0]
        df_hist = pd.read_sql_query("SELECT * FROM email_history ORDER BY id DESC", conn)

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Total Leads", total)
    m2.metric("Valid Emails", valid)
    m3.metric("B2B Classified", b2b)
    m4.metric("Emails Sent", sent)

    st.dataframe(df_hist, use_container_width=True)