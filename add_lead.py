import argparse
import os
import pandas as pd

LEADS_FILE = "leads.csv"
HISTORY_FILE = "outreach_history.csv"
COLUMNS = ["company", "contact_name", "email", "award_id", "agency", "summary"]


def main() -> None:
    parser = argparse.ArgumentParser(description="Append a lead to leads.csv")
    parser.add_argument("--company", required=True)
    parser.add_argument("--contact", default="Business Development Team")
    parser.add_argument("--email", required=True)
    parser.add_argument("--award", required=True)
    parser.add_argument("--agency", required=True)
    parser.add_argument("--summary", required=True)
    args = parser.parse_args()

    leads = (
        pd.read_csv(LEADS_FILE, dtype=str, encoding="cp1252").fillna("")
        if os.path.exists(LEADS_FILE)
        else pd.DataFrame(columns=COLUMNS)
    )
    history = (
        pd.read_csv(HISTORY_FILE, dtype=str, encoding="cp1252").fillna("")
        if os.path.exists(HISTORY_FILE)
        else pd.DataFrame(columns=["company", "email"])
    )

    known_companies = set(leads["company"].str.strip().str.lower()) | set(
        history["company"].str.strip().str.lower()
    )
    known_emails = set(leads["email"].str.strip().str.lower()) | set(
        history["email"].str.strip().str.lower()
    )

    if (
        args.company.strip().lower() in known_companies
        or args.email.strip().lower() in known_emails
    ):
        print(f"Skipped duplicate: {args.company} ({args.email})")
        return

    new_row = pd.DataFrame(
        [
            {
                "company": args.company.strip(),
                "contact_name": args.contact.strip(),
                "email": args.email.strip(),
                "award_id": args.award.strip(),
                "agency": args.agency.strip(),
                "summary": args.summary.strip(),
            }
        ]
    )

    updated = pd.concat([leads, new_row], ignore_index=True)
    updated.to_csv(LEADS_FILE, index=False, encoding="utf-8")
    print(f"Added {args.company} to {LEADS_FILE}.")


if __name__ == "__main__":
    main()