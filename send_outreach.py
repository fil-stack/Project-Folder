import os
import smtplib
from datetime import datetime
from email.message import EmailMessage
import pandas as pd

LEADS_FILE = "leads.csv"
HISTORY_FILE = "outreach_history.csv"
CAPABILITY_PDF = "capability_statement.pdf"

SMTP_SERVER = "smtp.gmail.com"
SMTP_PORT = 587
SENDER_EMAIL = "fil@clearlinedigitalsolutions.com"
SMTP_PASSWORD = os.environ.get("OUTREACH_APP_PASSWORD", "")

HISTORY_COLUMNS = ["sent_at", "company", "email", "award_id", "subject", "status"]


def load_history(path: str) -> pd.DataFrame:
    if os.path.exists(path):
        return pd.read_csv(path, dtype=str, encoding="cp1252").fillna("")
    return pd.DataFrame(columns=HISTORY_COLUMNS)


def append_history(path: str, row: dict) -> None:
    df = load_history(path)
    updated = pd.concat([df, pd.DataFrame([row])], ignore_index=True)
    updated.to_csv(path, index=False)


def build_email(lead: dict) -> tuple[str, str]:
    company = lead["company"].strip()
    contact = lead.get("contact_name", "").strip() or "Business Development Team"
    award_id = lead.get("award_id", "").strip()
    agency = lead.get("agency", "").strip()
    summary = lead.get("summary", "").strip()

    subject = f"Small Business Teaming (NAICS 541511) – Python & Data Support ({award_id})"
    body = f"""Hi {contact},

Congratulations on {company}’s recent {agency} award ({award_id}) for {summary}.

I run Clearline Digital Solutions LLC (UEI: DEWLJ1MGJ495 | CAGE: 24QQ4 | NAICS 541511, Garden Grove, CA), a small business specializing in custom Python/pandas data pipelines, data cleanup/validation, and workflow automation. I can provide overflow subcontracting support for file parsing, ETL scripting, and reporting automation so your core team stays focused on primary delivery.

If your team has a non-sensitive sample file or target schema you’d like benchmarked, I’d be glad to run a quick test conversion to show turnaround speed and output structure.

I’ve attached our one-page capability statement—would you be open to adding Clearline Digital Solutions to your small business vendor bench or connecting with your delivery lead?

Best regards,

Filiberto Prado
Principal, Clearline Digital Solutions LLC
Garden Grove, CA
fil@clearlinedigitalsolutions.com | www.clearlinedigitalsolutions.com
"""
    return subject.strip(), body.strip()


def send_message(to_email: str, subject: str, body: str, attachment_path: str) -> None:
    if not SMTP_PASSWORD:
        raise RuntimeError("Missing OUTREACH_APP_PASSWORD environment variable.")

    msg = EmailMessage()
    msg["From"] = SENDER_EMAIL
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(body)

    if attachment_path and os.path.exists(attachment_path):
        with open(attachment_path, "rb") as f:
            msg.add_attachment(
                f.read(),
                maintype="application",
                subtype="pdf",
                filename=os.path.basename(attachment_path),
            )

    with smtplib.SMTP(SMTP_SERVER, SMTP_PORT) as server:
        server.starttls()
        server.login(SENDER_EMAIL, SMTP_PASSWORD)
        server.send_message(msg)


def main() -> None:
    if not os.path.exists(LEADS_FILE):
        print(f"Missing {LEADS_FILE}.")
        return

    leads = pd.read_csv(LEADS_FILE, dtype=str).fillna("")
    history = load_history(HISTORY_FILE)

    sent_emails = set(history["email"].str.strip().str.lower())
    sent_companies = set(history["company"].str.strip().str.lower())

    for _, row in leads.iterrows():
        lead = row.to_dict()
        company = lead.get("company", "").strip()
        email = lead.get("email", "").strip()
        award_id = lead.get("award_id", "").strip()

        if not email or "@" not in email:
            print(f"Skipping {company or 'unknown'}: invalid or missing email.")
            continue

        if email.lower() in sent_emails or company.lower() in sent_companies:
            print(f"Skipping {company} ({email}) — already in {HISTORY_FILE}.")
            continue

        subject, body = build_email(lead)
        print("\n" + "=" * 60)
        print(f"To:      {email}")
        print(f"Subject: {subject}")
        print(f"Attach:  {CAPABILITY_PDF}")
        print("-" * 60)
        print(body)
        print("=" * 60)

        choice = input("Approve and send? [y/n/q]: ").strip().lower()
        if choice == "q":
            print("Stopped batch.")
            break
        if choice != "y":
            print("Skipped.")
            continue

        send_message(email, subject, body, CAPABILITY_PDF)
        append_history(
            HISTORY_FILE,
            {
                "sent_at": datetime.now().isoformat(timespec="seconds"),
                "company": company,
                "email": email,
                "award_id": award_id,
                "subject": subject,
                "status": "sent",
            },
        )
        sent_emails.add(email.lower())
        sent_companies.add(company.lower())
        print(f"Sent and logged {company} ({email}).")


if __name__ == "__main__":
    main()