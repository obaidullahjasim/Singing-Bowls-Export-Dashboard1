# Singing Bowls Export — Buyer Discovery & Outreach Dashboard

An automated **Buyer Discovery & Email Marketing Dashboard** built with Python, **Streamlit**, and **SQLite** for exporting singing bowls from India to buyers in the United States.

## Key Modules
1. **Buyer Discovery & Extraction:** Narrowed US city-level search builder, website scraper for email/phone extraction, CSV/Excel upload, and manual entry.
2. **Database & Duplicate Prevention:** SQLite storage (`singing_bowl_buyers.db`) with unique constraints on email/domain to prevent duplicate leads or repeat emails.
3. **Email Validation:** Syntax verification and DNS MX record lookup.
4. **Gemini AI Classification:** Uses the `google-genai` SDK to classify leads as `B2B Business` vs. `Individual` with a relevance score and notes.
5. **Gmail Outreach:** Sends personalized emails with a Product Presentation PDF attachment via Gmail SMTP (App Password) with anti-spam delays.
6. **Reporting & History:** Real-time metrics and full `email_history` logging.

## How to Run Locally
1. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
2. Run the dashboard:
   ```bash
   python -m streamlit run app.py
   ```
3. Open the left sidebar (`API & Gmail Settings`) and enter your:
   - Gemini API Key
   - Gmail Address
   - 16-character Gmail App Password
