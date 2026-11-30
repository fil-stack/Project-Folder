import pandas as pd
import requests

URL = "https://api.usaspending.gov/api/v2/search/spending_by_award/"

payload = {
    "filters": {
        "time_period": [{"start_date": "2026-08-25", "end_date": "2026-11-24"}],
        "award_type_codes": ["A", "B", "C", "D"],  # Contracts only
        "naics_codes": ["541511", "518210"],
        "award_amounts": [{"lower_bound": 1000000}],  # >= $1M (subcontracting plan territory)
        # Optional: filter by Place of Performance state
        # "place_of_performance_locations": [{"country": "USA", "state": "CA"}],
    },
    "fields": [
        "Award ID",
        "Recipient Name",
        "Award Amount",
        "Awarding Agency",
        "Start Date",
        "End Date",
        "Description",
    ],
    "limit": 50,
    "page": 1,
    "sort": "Start Date",
    "order": "desc",
}

resp = requests.post(URL, json=payload, timeout=30)
resp.raise_for_status()
rows = resp.json().get("results", [])

df = pd.DataFrame(rows)

# Optional quick screen: drop obvious clearance/classified keywords in descriptions
blocklist = ["top secret", "ts/sci", "sap", "dd254", "dd 254", "classified"]
if not df.empty and "Description" in df.columns:
    mask = ~df["Description"].fillna("").str.lower().apply(
        lambda text: any(term in text for term in blocklist)
    )
    df = df[mask]

pd.set_option("display.max_columns", None)
pd.set_option("display.width", 160)
pd.set_option("display.max_colwidth", 70)

print(df.head(15).to_string(index=False))
df.to_csv("prime_contract_leads.csv", index=False)