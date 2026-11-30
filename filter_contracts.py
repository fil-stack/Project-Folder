import pandas as pd

EXCLUDED_KEYWORDS = [
    "top secret", "secret clearance", "facility clearance", 
    "sci", "sap", "cmmc", "idiq", "idg", "50m", "75m", 
    "enterprise", "kessel run", "improve", "safety-integrated risk"
]

def is_viable_lead(row):
    # Combine all text across every column in the row so column names never cause a miss
    text_to_check = " ".join(str(val) for val in row.values if pd.notna(val)).lower()
    
    for keyword in EXCLUDED_KEYWORDS:
        if keyword in text_to_check:
            return False, f"Contains restricted term: {keyword}"
            
    return True, "Viable Software Lead"

def process_contracts(input_csv="refined_tech_contracts.csv"):
    df = pd.read_csv(input_csv)
    results = []
    
    for _, row in df.iterrows():
        viable, reason = is_viable_lead(row)
        row_dict = row.to_dict()
        row_dict['Viable_Fit'] = viable
        row_dict['Filter_Reason'] = reason
        results.append(row_dict)
        
    filtered_df = pd.DataFrame(results)
    viable_df = filtered_df[filtered_df['Viable_Fit'] == True]
    viable_df.to_excel("Viable_Software_Leads.xlsx", index=False)
    print(f"Filtered down to {len(viable_df)} high-fit software leads (saved locally).")

if __name__ == "__main__":
    process_contracts()