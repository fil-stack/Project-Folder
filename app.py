import base64
import csv
from datetime import datetime, timezone
from email.mime.text import MIMEText
import io
import json
import os
import smtplib
import threading
import urllib.error
import urllib.request
import fitz  # PyMuPDF
from flask import Flask, jsonify, render_template, request, send_file
from openpyxl import load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
import pandas as pd
from PIL import Image
from werkzeug.utils import secure_filename
from cleanup import purge_old_files

try:
    from pillow_heif import register_heif_opener

    register_heif_opener()
except Exception:
    pass

app = Flask(__name__)

# Configuration
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_FOLDER = os.path.join(BASE_DIR, "generated_outputs")
INQUIRIES_FILE = os.path.join(BASE_DIR, "contact_inquiries.csv")
REFINED_CSV = os.path.join(BASE_DIR, "refined_tech_contracts.csv")

app.config["UPLOAD_FOLDER"] = os.path.join(BASE_DIR, "uploads")
app.config["PROCESSED_FOLDER"] = os.path.join(BASE_DIR, "processed")
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024  # 50MB max upload limit

CAPABILITY_CANDIDATES = [
    os.path.join(BASE_DIR, "static", "capability_statement.pdf"),
    os.path.join(BASE_DIR, "static", "Clearline_Capabilities_Statement.pdf"),
    os.path.join(BASE_DIR, "capability_statement.pdf"),
    os.path.join(BASE_DIR, "Clearline_Capabilities_Statement.pdf"),
]

# Ensure directories exist
os.makedirs(OUTPUT_FOLDER, exist_ok=True)
os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
os.makedirs(app.config["PROCESSED_FOLDER"], exist_ok=True)
os.makedirs(os.path.join(BASE_DIR, "static"), exist_ok=True)

# Run automatic cleanup on startup to purge old files older than 24 hours
purge_old_files()

IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "heic", "heif", "webp"}
ALLOWED_EXTENSIONS = {"csv", "xlsx", "docx", "pdf"} | IMAGE_EXTENSIONS


def allowed_file(filename: str) -> bool:
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def image_to_jpeg_bytes(image_path: str) -> bytes:
    with Image.open(image_path) as img:
        rgb = img.convert("RGB")
        rgb.thumbnail((1600, 1600))
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=85)
        return buf.getvalue()


def _prompt_for_intent(intent: str) -> str:
    normalized = (intent or "").strip().lower()
    if normalized in {"work_orders", "ops_tracker", "field_work_orders"}:
        return (
            "Extract field work order / dispatch data as a JSON array of objects with keys: "
            "Vendor, Date, Item_Description, Category, Subtotal, Tax_Rate, Tax, Total. "
            "Rules: Put labor/parts pre-tax cost in Subtotal, tax rate in Tax_Rate (e.g. '7.75%' or '0.0%'), "
            "tax in Tax, and line total in Total. Do NOT add summary rows. Return ONLY valid JSON."
        )
    if normalized in {"compliance_matrix", "sam_gov_parsing", "rfp_compliance"}:
        return (
            "Extract solicitation/compliance requirements as a JSON array of objects with keys: "
            "Section, Requirement, CDRL_or_Ref, Owner, Due_Date, Status. "
            "Return ONLY valid JSON."
        )
    return (
        "Extract receipt or invoice line items as a JSON array of objects with keys: "
        "Vendor, Date, Item_Description, Category, Subtotal, Tax_Rate, Tax, Total. "
        "Rules: "
        "1) Put each item's pre-tax price in Subtotal. "
        "2) Put the receipt's sales tax rate in Tax_Rate (e.g. '8.9%' or '0.0%' if tax-exempt). "
        "3) Put the tax dollar amount for that item in Tax (0.00 if tax-exempt). "
        "4) Put that item's final price (Subtotal + Tax) in Total — do NOT repeat the receipt grand total on every item row. "
        "5) Do NOT include 'Receipt Total' or summary rows; Python computes per-store subtotals. "
        "Return ONLY valid JSON."
    )


def extract_receipt_with_gemini(jpeg_bytes: bytes, api_key: str, intent: str = "receipt_extraction") -> list[dict]:
    b64_img = base64.b64encode(jpeg_bytes).decode("utf-8")
    model = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": _prompt_for_intent(intent)},
                    {
                        "inline_data": {
                            "mime_type": "image/jpeg",
                            "data": b64_img,
                        }
                    },
                ]
            }
        ],
        "generationConfig": {
            "responseMimeType": "application/json",
        },
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            res_data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Gemini HTTPError {exc.code} ({model}): {err_body}") from exc
    content = res_data["candidates"][0]["content"]["parts"][0]["text"].strip()
    if content.startswith("```"):
        content = content.strip("`").replace("json", "", 1).strip()
    rows = json.loads(content)
    return rows if isinstance(rows, list) else [rows]


def safe_resolve_path(base_dir: str, filename: str) -> str | None:
    clean_name = os.path.basename(filename)
    if not clean_name or clean_name in {".", ".."}:
        return None
    full_path = os.path.abspath(os.path.join(base_dir, clean_name))
    base_abs = os.path.abspath(base_dir)
    if os.path.commonpath([base_abs, full_path]) != base_abs:
        return None
    return full_path


def _parse_money(value) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if value is None:
        return None
    cleaned = str(value).replace("$", "").replace(",", "").strip()
    if not cleaned or cleaned.upper() in {"N/A", "NONE", "NAN"}:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def build_grouped_receipt_dataframe(df_in: pd.DataFrame) -> tuple[pd.DataFrame, set[int]]:
    """Remove any LLM-inserted summary rows, group by receipt/store, and append subtotal rows."""
    required_cols = {"Vendor", "Item_Description", "Subtotal", "Tax", "Total"}
    if not required_cols.issubset(set(df_in.columns)):
        return df_in.copy(), set()

    df_items = df_in[
        ~df_in["Item_Description"].astype(str).str.strip().str.lower().isin(
            {"receipt total", "store total", "grand total", "total"}
        )
    ].copy()
    if df_items.empty:
        return df_in.copy(), set()

    has_date = "Date" in df_items.columns

    def _group_key(row) -> tuple[str, str]:
        vendor = str(row.get("Vendor") or "Unknown").strip()
        date_val = str(row.get("Date") or "").strip() if has_date else ""
        if date_val.lower() in {"", "n/a", "none", "nan", "various"}:
            return (vendor, "")
        return (vendor, date_val)

    output_rows: list[dict] = []
    subtotal_indices: set[int] = set()
    ordered_keys: list[tuple[str, str]] = []
    grouped_rows: dict[tuple[str, str], list[dict]] = {}

    for _, row in df_items.iterrows():
        key = _group_key(row)
        if key not in grouped_rows:
            ordered_keys.append(key)
            grouped_rows[key] = []
        grouped_rows[key].append(row.to_dict())

    for key in ordered_keys:
        items = grouped_rows[key]
        output_rows.extend(items)

        sub_sum = sum(v for v in (_parse_money(r.get("Subtotal")) for r in items) if v is not None)
        tax_sum = sum(v for v in (_parse_money(r.get("Tax")) for r in items) if v is not None)
        tot_vals = [_parse_money(r.get("Total")) for r in items]
        tot_sum = sum(v for v in tot_vals if v is not None) if any(v is not None for v in tot_vals) else (sub_sum + tax_sum)

        tax_rates = {
            str(r.get("Tax_Rate") or "").strip()
            for r in items
            if str(r.get("Tax_Rate") or "").strip() not in {"", "N/A", "None", "nan"}
        }
        tax_rate_label = next(iter(tax_rates)) if len(tax_rates) == 1 else ("Mixed" if tax_rates else "N/A")

        subtotal_row = {col: "" for col in df_in.columns}
        subtotal_row["Vendor"] = key[0]
        if has_date:
            subtotal_row["Date"] = key[1] or "N/A"
        subtotal_row["Item_Description"] = "Receipt Total"
        if "Tax_Rate" in subtotal_row:
            subtotal_row["Tax_Rate"] = tax_rate_label
        subtotal_row["Subtotal"] = round(sub_sum, 2)
        subtotal_row["Tax"] = round(tax_sum, 2)
        subtotal_row["Total"] = round(tot_sum, 2)

        output_rows.append(subtotal_row)
        subtotal_indices.add(len(output_rows) - 1)

    return pd.DataFrame(output_rows), subtotal_indices


def format_xlsx_for_readability(xlsx_path: str, subtotal_row_indices: set[int] | None = None) -> None:
    wb = load_workbook(xlsx_path)
    ws = wb.active
    subtotal_row_indices = subtotal_row_indices or set()

    header_fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True, size=11)
    zebra_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
    subtotal_fill = PatternFill(start_color="EAECEF", end_color="EAECEF", fill_type="solid")

    if ws.max_row >= 1 and ws.max_column >= 1:
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions

    for col_idx in range(1, ws.max_column + 1):
        col_letter = get_column_letter(col_idx)
        max_len = 0

        for row_idx in range(1, ws.max_row + 1):
            cell = ws.cell(row=row_idx, column=col_idx)
            val = "" if cell.value is None else str(cell.value)

            longest_line = max((len(line) for line in val.splitlines()), default=0)
            if row_idx > 1:
                max_len = max(max_len, min(longest_line, 55))
            else:
                max_len = max(max_len, len(val))

            if row_idx == 1:
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
            else:
                is_subtotal = (row_idx - 2) in subtotal_row_indices
                if is_subtotal:
                    cell.fill = subtotal_fill
                    cell.font = Font(bold=True)
                elif row_idx % 2 == 1:
                    cell.fill = zebra_fill
                cell.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)

        ws.column_dimensions[col_letter].width = max(14, min(max_len + 4, 60))

    if ws.max_row >= 1:
        ws.row_dimensions[1].height = 26

    for row_idx in range(2, ws.max_row + 1):
        line_counts = []
        for col_idx in range(1, ws.max_column + 1):
            cell_val = ws.cell(row=row_idx, column=col_idx).value
            val = "" if cell_val is None else str(cell_val)
            col_width = ws.column_dimensions[get_column_letter(col_idx)].width or 18
            usable = max(10, col_width - 3)
            lines = 0
            for paragraph in val.splitlines() or [""]:
                lines += max(1, (len(paragraph) + usable - 1) // usable)
            line_counts.append(lines)
        ws.row_dimensions[row_idx].height = max(22, max(line_counts) * 15 + 6)

    ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE
    ws.page_setup.paperSize = ws.PAPERSIZE_LETTER
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    headers = [ws.cell(row=1, column=c).value for c in range(1, ws.max_column + 1)]
    currency_cols = {
        idx + 1
        for idx, h in enumerate(headers)
        if str(h).strip() in {"Subtotal", "Tax", "Total"}
    }
    for row_idx in range(2, ws.max_row + 1):
        for col_idx in currency_cols:
            cell = ws.cell(row=row_idx, column=col_idx)
            if isinstance(cell.value, (int, float)):
                cell.number_format = "$#,##0.00"

    wb.save(xlsx_path)


def add_store_breaks_and_grand_total(xlsx_path: str) -> None:
    wb = load_workbook(xlsx_path)
    ws = wb.active

    headers = {str(ws.cell(1, c).value).strip(): c for c in range(1, ws.max_column + 1)}
    desc_col = headers.get("Item_Description")
    sub_col = headers.get("Subtotal")
    tax_col = headers.get("Tax")
    tot_col = headers.get("Total")
    if not all([desc_col, sub_col, tax_col, tot_col]):
        return

    subtotal_rows = []
    r = 2
    while r <= ws.max_row:
        label = str(ws.cell(r, desc_col).value or "").strip()
        if label == "Receipt Total":
            subtotal_rows.append(r)
            fill = PatternFill("solid", fgColor="EAECEF")
            for c in range(1, ws.max_column + 1):
                cell = ws.cell(r, c)
                cell.font = Font(bold=True)
                cell.fill = fill
            if r < ws.max_row:
                ws.insert_rows(r + 1)
                r += 1
        r += 1

    if subtotal_rows:
        gt_row = ws.max_row + 1
        ws.cell(gt_row, 1, "ALL RECEIPTS").font = Font(bold=True)
        ws.cell(gt_row, desc_col, "Grand Total").font = Font(bold=True)

        for col_idx in (sub_col, tax_col, tot_col):
            col_letter = ws.cell(1, col_idx).column_letter
            refs = ",".join(f"{col_letter}{row_num}" for row_num in subtotal_rows)
            c = ws.cell(gt_row, col_idx, f"=SUM({refs})")
            c.font = Font(bold=True)
            c.number_format = "$#,##0.00"

        gt_fill = PatternFill("solid", fgColor="D9E1F2")
        for col_idx in range(1, ws.max_column + 1):
            ws.cell(gt_row, col_idx).fill = gt_fill

    wb.save(xlsx_path)


def log_inquiry(name: str, email: str, message: str) -> None:
    file_exists = os.path.isfile(INQUIRIES_FILE)
    with open(INQUIRIES_FILE, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if not file_exists:
            writer.writerow(["timestamp_utc", "name", "email", "message"])
        writer.writerow(
            [
                datetime.now(timezone.utc).isoformat(),
                name.strip(),
                email.strip(),
                message.strip(),
            ]
        )


def send_email_via_resend(
    api_key: str,
    sender_email_from_env: str,
    recipient: str,
    reply_to_email: str,
    subject: str,
    body: str,
) -> None:
    from_address = os.environ.get("RESEND_FROM", "").strip()
    if not from_address:
        from_address = (
            sender_email_from_env
            if sender_email_from_env.lower().endswith("@clearlinedigitalsolutions.com")
            else "onboarding@resend.dev"
        )

    payload = {
        "from": f"Clearline Digital Solutions <{from_address}>",
        "to": [recipient],
        "reply_to": reply_to_email,
        "subject": subject,
        "text": body,
    }

    req = urllib.request.Request(
        "[https://api.resend.com/emails](https://api.resend.com/emails)",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "ClearlinePortal/1.0",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            status_code = resp.getcode()
            resp_body = resp.read().decode("utf-8", errors="replace")
            if status_code not in (200, 201, 202):
                raise RuntimeError(f"Resend HTTP {status_code}: {resp_body}")
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Resend HTTPError {exc.code}: {err_body}") from exc


def deliver_email(subject: str, body: str, reply_to_email: str | None = None) -> tuple[bool, str]:
    recipient = os.environ.get("CONTACT_RECIPIENT", "fil@clearlinedigitalsolutions.com").strip()
    reply_to = (reply_to_email or recipient).strip()
    resend_api_key = os.environ.get("RESEND_API_KEY", "").strip()
    smtp_server = os.environ.get("SMTP_SERVER", "smtp.gmail.com").strip()
    smtp_port = int(os.environ.get("SMTP_PORT", "587"))
    smtp_user = os.environ.get("SMTP_USER", "").strip()
    smtp_pass = os.environ.get("SMTP_PASSWORD", "").strip()

    if resend_api_key:
        try:
            send_email_via_resend(
                api_key=resend_api_key,
                sender_email_from_env=smtp_user,
                recipient=recipient,
                reply_to_email=reply_to,
                subject=subject,
                body=body,
            )
            return True, "resend"
        except Exception as exc:
            print(f"Error sending email via Resend: {exc}")

    if smtp_user and smtp_pass:
        msg = MIMEText(body)
        msg["Subject"] = subject
        msg["From"] = smtp_user
        msg["To"] = recipient
        msg["Reply-To"] = reply_to

        try:
            with smtplib.SMTP(smtp_server, smtp_port, timeout=10) as server:
                server.starttls()
                server.login(smtp_user, smtp_pass)
                server.send_message(msg)
            return True, "smtp"
        except Exception as exc:
            print(f"Error sending email via SMTP: {exc}")

    return False, "none"


def notify_owner_async(event_tag: str, subject: str, body: str, reply_to_email: str | None = None) -> None:
    print(f"[{event_tag}] {subject} | {body.replace(chr(10), ' | ')}")

    def _worker() -> None:
        sent, channel = deliver_email(subject=subject, body=body, reply_to_email=reply_to_email)
        if sent:
            print(f"[{event_tag}] Email notification sent via {channel}.")
        else:
            print(f"[{event_tag}] WARNING: No email provider succeeded (check RESEND_API_KEY / SMTP env vars).")

    threading.Thread(target=_worker, daemon=True).start()


def get_client_ip() -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr or "unknown"


# --- Home & Contracts Routes ---
@app.route("/")
def home():
    return render_template("index.html")


@app.route("/contracts")
def contracts_dashboard():
    contracts = []
    if os.path.isfile(REFINED_CSV):
        df = pd.read_csv(REFINED_CSV, encoding="cp1252").fillna("")
        contracts = df.to_dict(orient="records")
    return render_template("contracts.html", contracts=contracts)


@app.route("/download-capabilities", methods=["GET"])
def download_capabilities():
    for candidate in CAPABILITY_CANDIDATES:
        if os.path.isfile(candidate):
            return send_file(
                candidate,
                as_attachment=True,
                download_name="Clearline_Digital_Solutions_Capability_Statement.pdf",
            )
    return jsonify(
        {
            "error": (
                "Capability statement PDF not found. Place capability_statement.pdf "
                "inside the static folder or project root."
            )
        }
    ), 404


# --- Demo File Processing & Download Generator Logic ---
@app.route("/api/process-demo", methods=["POST"])
def process_demo():
    if "file" not in request.files:
        return jsonify({"status": "error", "message": "No file uploaded."}), 400

    file = request.files["file"]
    intent = secure_filename(request.form.get("intent", "fleet_parsing")) or "fleet_parsing"
    raw_filename = secure_filename(file.filename or "")

    if not raw_filename:
        return jsonify({"status": "error", "message": "No file selected."}), 400

    ext = raw_filename.rsplit(".", 1)[-1].lower() if "." in raw_filename else ""

    if ext == "csv":
        df = pd.read_csv(file)
        total_rows = len(df)
        processed_df = df.head(50)
        output_filename = f"Cleaned_{intent}_{raw_filename}.xlsx"
        output_path = safe_resolve_path(OUTPUT_FOLDER, output_filename)
        if not output_path:
            return jsonify({"status": "error", "message": "Invalid output path."}), 400
        processed_df.to_excel(output_path, index=False)
        format_xlsx_for_readability(output_path)

        notify_owner_async(
            event_tag="DEMO_USED",
            subject=f"Demo Used (CSV): {raw_filename}",
            body=(
                f"Time (UTC): {datetime.now(timezone.utc).isoformat()}\n"
                f"IP: {get_client_ip()}\n"
                f"Intent: {intent}\n"
                f"File: {raw_filename}\n"
                f"Rows: {total_rows}\n"
                f"Output: {output_filename}"
            ),
        )

        return jsonify(
            {
                "status": "success",
                "intent_applied": intent,
                "filename": raw_filename,
                "total_rows": total_rows,
                "download_url": f"/api/download-sample/{output_filename}",
                "message": (
                    f"Success! Processed {total_rows} records under {intent} protocol. "
                    "Download your sample finished report below."
                ),
            }
        )

    if ext == "pdf":
        doc = fitz.open(stream=file.read(), filetype="pdf")
        total_pages = len(doc)
        output_filename = f"Extracted_Report_{raw_filename}.txt"
        output_path = safe_resolve_path(OUTPUT_FOLDER, output_filename)
        if not output_path:
            return jsonify({"status": "error", "message": "Invalid output path."}), 400

        extracted_text = ""
        for i in range(total_pages):
            extracted_text += f"--- PAGE {i + 1} ------\n" + doc[i].get_text()

        with open(output_path, "w", encoding="utf-8") as f:
            f.write(extracted_text)

        notify_owner_async(
            event_tag="DEMO_USED",
            subject=f"Demo Used (PDF): {raw_filename}",
            body=(
                f"Time (UTC): {datetime.now(timezone.utc).isoformat()}\n"
                f"IP: {get_client_ip()}\n"
                f"Intent: {intent}\n"
                f"File: {raw_filename}\n"
                f"Pages: {total_pages}\n"
                f"Output: {output_filename}"
            ),
        )

        return jsonify(
            {
                "status": "success",
                "intent_applied": intent,
                "filename": raw_filename,
                "total_pages": total_pages,
                "download_url": f"/api/download-sample/{output_filename}",
                "message": f"Success! Extracted {total_pages} pages into a structured text report.",
            }
        )

    return jsonify({"status": "error", "message": "Unsupported file format."}), 400


@app.route("/api/download-sample/<path:filename>", methods=["GET"])
def download_sample(filename: str):
    file_path = safe_resolve_path(OUTPUT_FOLDER, filename)
    if not file_path or not os.path.isfile(file_path):
        return jsonify({"error": "Sample file not found."}), 404
    return send_file(file_path, as_attachment=True)


# --- Live File Processing & Compliance Audit Route ---
CURRENCY_COLUMNS = {"Subtotal", "Tax", "Total"}


def format_currency_dataframe(df_in: pd.DataFrame) -> pd.DataFrame:
    df_out = df_in.copy()
    for col in CURRENCY_COLUMNS:
        if col not in df_out.columns:
            continue
        cleaned_vals = []
        for val in df_out[col]:
            if val is None or str(val).strip() in {"", "N/A", "None", "nan"}:
                cleaned_vals.append("N/A")
                continue
            num_str = str(val).replace("$", "").replace(",", "").strip()
            try:
                cleaned_vals.append(round(float(num_str), 2))
            except ValueError:
                cleaned_vals.append(val)
        df_out[col] = cleaned_vals
    return df_out


@app.route("/process", methods=["POST"])
def process_file():
    if "file" not in request.files:
        return jsonify({"error": "No file part"}), 400

    file = request.files["file"]
    intent = request.form.get("intent", "receipt_extraction")

    if not file.filename:
        return jsonify({"error": "No selected file"}), 400

    if allowed_file(file.filename):
        filename = secure_filename(file.filename)
        input_path = safe_resolve_path(app.config["UPLOAD_FOLDER"], filename)
        if not input_path:
            return jsonify({"error": "Invalid file name"}), 400
        file.save(input_path)

        ext = filename.rsplit(".", 1)[1].lower()
        is_preview = False
        extracted_pdf_pages = []

        try:
            if ext == "csv":
                try:
                    df = pd.read_csv(input_path, encoding="utf-8-sig")
                except Exception:
                    try:
                        df = pd.read_csv(input_path, encoding="utf-16")
                    except Exception:
                        df = pd.read_csv(input_path, encoding="latin1")

                if not df.empty and str(df.iloc[0, 0]) == str(df.columns[0]):
                    df = df.iloc[1:].reset_index(drop=True)

            elif ext == "xlsx":
                df = pd.read_excel(input_path)

            elif ext == "pdf":
                doc = fitz.open(input_path)
                pdf_rows = []
                for page_idx in range(len(doc)):
                    page_text = doc[page_idx].get_text("text").strip()
                    extracted_pdf_pages.append((page_idx + 1, page_text))
                    snippet = " ".join(page_text.split())[:240] or "(No selectable text detected)"
                    pdf_rows.append(
                        {
                            "Page": page_idx + 1,
                            "Characters": len(page_text),
                            "Extracted_Text_Preview": snippet,
                        }
                    )
                doc.close()
                df = pd.DataFrame(
                    pdf_rows
                    or [
                        {
                            "Page": 1,
                            "Characters": 0,
                            "Extracted_Text_Preview": "(Empty PDF)",
                        }
                    ]
                )

            elif ext in IMAGE_EXTENSIONS:
                jpeg_bytes = image_to_jpeg_bytes(input_path)
                api_key = os.environ.get("GEMINI_API_KEY", "").strip()

                if not api_key:
                    is_preview = True
                    df = pd.DataFrame(
                        [
                            {
                                "Vendor": "Pending Gemini API Key",
                                "Date": "N/A",
                                "Item_Description": "Image decoded successfully; set GEMINI_API_KEY on Render to extract receipt line items.",
                                "Category": "Receipt",
                                "Subtotal": "N/A",
                                "Tax": "N/A",
                                "Total": "N/A",
                            }
                        ]
                    )
                else:
                    rows = extract_receipt_with_gemini(jpeg_bytes, api_key, intent=intent)
                    df = pd.DataFrame(rows)

            else:
                is_preview = True
                df = pd.DataFrame(
                    {
                        "Requirement_ID": [f"PREVIEW-{i + 101}" for i in range(5)],
                        "Clause_Heading": [
                            "General Compliance",
                            "Security Mandate",
                            "Pricing Structure",
                            "Delivery Schedule",
                            "Subcontracting Plan",
                        ],
                        "Preview_Status": ["Sample Fallback"] * 5,
                        "Extracted_Detail": [
                            "Non-tabular fallback preview; supply CSV, XLSX, or PDF for live parsing.",
                            "Confirm security scope during benchmark review.",
                            "Confirm CLIN/rate structure prior to pilot.",
                            "Confirm delivery milestones in SOW.",
                            "Confirm teaming/subcontracting requirements.",
                        ],
                    }
                )
        except Exception as e:
            return jsonify({"error": f"Error parsing file: {str(e)}"}), 500

        total_records = len(df)
        df_cleaned = df.dropna(how="all").fillna("N/A")
        df_grouped, subtotal_indices = build_grouped_receipt_dataframe(df_cleaned)
        df_formatted = format_currency_dataframe(df_grouped)

        base_name = os.path.splitext(filename)[0]
        clean_base = base_name
        for prefix in ("Cleaned_SAM_Compliance_", "Executive_Summary_"):
            while clean_base.startswith(prefix):
                clean_base = clean_base.removeprefix(prefix)

        xlsx_filename = f"Cleaned_SAM_Compliance_{clean_base}.xlsx"
        txt_filename = f"Executive_Summary_{clean_base}.txt"

        xlsx_path = safe_resolve_path(app.config["PROCESSED_FOLDER"], xlsx_filename)
        txt_path = safe_resolve_path(app.config["PROCESSED_FOLDER"], txt_filename)
        if not xlsx_path or not txt_path:
            return jsonify({"error": "Invalid output path"}), 400

        df_formatted.to_excel(xlsx_path, index=False)
        format_xlsx_for_readability(xlsx_path, subtotal_row_indices=subtotal_indices)
        add_store_breaks_and_grand_total(xlsx_path)

        status_label = "Sample Preview (Fallback)" if is_preview else "Extracted & Structured"
        with open(txt_path, "w", encoding="utf-8") as f:
            f.write("==================================================\n")
            f.write("       DOCUMENT & COMPLIANCE AUDIT REPORT         \n")
            f.write("==================================================\n")
            f.write(f"Source File: {filename}\n")
            f.write(f"Total Records Extracted: {total_records}\n")
            f.write(f"Processing Status: {status_label}\n\n")
            if extracted_pdf_pages:
                for page_num, page_text in extracted_pdf_pages:
                    f.write(f"--- PAGE {page_num} ---\n{page_text}\n\n")
            else:
                f.write("KEY REQUIREMENTS BREAKDOWN:\n")
                f.write("--------------------------------------------------\n")
                for _, row in df_cleaned.head(10).iterrows():
                    second_col = row.iloc[1] if len(row) > 1 else ""
                    f.write(f"- {row.iloc[0]}: {second_col}\n")
            f.write("\n==================================================\n")

        preview_df = df_formatted.head(5).copy()
        for col in CURRENCY_COLUMNS:
            if col in preview_df.columns:
                preview_df[col] = preview_df[col].apply(
                    lambda v: f"${v:,.2f}" if isinstance(v, (int, float)) else v
                )
        preview_data = preview_df.to_dict(orient="records")
        columns = list(df_formatted.columns)

        notify_owner_async(
            event_tag="PROCESS_USED",
            subject=f"File Processed: {filename}",
            body=(
                f"Time (UTC): {datetime.now(timezone.utc).isoformat()}\n"
                f"IP: {get_client_ip()}\n"
                f"Intent: {intent}\n"
                f"File: {filename}\n"
                f"Records: {total_records}\n"
                f"PreviewFallback: {is_preview}\n"
                f"Outputs: {xlsx_filename}, {txt_filename}"
            ),
        )

        return jsonify(
            {
                "success": True,
                "is_preview": is_preview,
                "total_records": total_records,
                "filename": filename,
                "columns": columns,
                "preview": preview_data,
                "xlsx_file": xlsx_filename,
                "report_file": txt_filename,
                "docx_file": txt_filename,
                "message": (
                    f"Preview generated ({total_records} sample rows) for {filename} under {intent}."
                    if is_preview
                    else f"Extracted {total_records} records from {filename} under {intent}."
                ),
            }
        )

    return jsonify({"error": "Invalid file type"}), 400


@app.route("/download/<path:filename>", methods=["GET"])
def download_file(filename: str):
    file_path = safe_resolve_path(app.config["PROCESSED_FOLDER"], filename)
    if not file_path or not os.path.isfile(file_path):
        return jsonify({"error": "Processed file not found."}), 404
    return send_file(file_path, as_attachment=True)


# --- Contact Form Backend Endpoint ---
@app.route("/api/contact", methods=["POST"])
def handle_contact():
    data = request.get_json(silent=True) or request.form

    sender_name = (data.get("name") or "N/A").strip()
    sender_email = (data.get("email") or "").strip()
    message_text = (data.get("message") or "").strip()

    if not sender_email or not message_text:
        return jsonify({"status": "error", "message": "Email and message are required."}), 400

    log_inquiry(sender_name, sender_email, message_text)

    subject = f"New 30-Day Trial / Inquiry from {sender_name}"
    body = (
        f"Time (UTC): {datetime.now(timezone.utc).isoformat()}\n"
        f"IP: {get_client_ip()}\n"
        f"Name: {sender_name}\n"
        f"Email: {sender_email}\n\n"
        f"Message:\n{message_text}"
    )

    print(f"[CONTACT_INQUIRY] {subject} | from {sender_email}")
    sent, channel = deliver_email(subject=subject, body=body, reply_to_email=sender_email)

    if sent:
        return jsonify({"status": "success", "message": "Inquiry sent! We will follow up shortly."}), 200

    return jsonify(
        {
            "status": "success",
            "message": "Inquiry saved! We will follow up directly by email.",
            "delivery_warning": "Email notification failed on server; check Render logs and CSV.",
        }
    ), 200


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    debug_mode = os.environ.get("FLASK_DEBUG", "false").lower() == "true"
    app.run(host="0.0.0.0", port=port, debug=debug_mode)