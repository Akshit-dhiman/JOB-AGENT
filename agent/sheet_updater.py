"""
agent/sheet_updater.py — Updates local Excel, CSV export, and Google Sheets.
"""

import csv
import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

import openpyxl
import structlog
from openpyxl.styles import PatternFill

from agent.config import Config

logger = structlog.get_logger()


class SheetUpdater:
    """Synchronises the SQLite agent state back to companies.xlsx, CSV exports, and Google Sheets."""

    def __init__(self, config: Config, run_id: str, conn: sqlite3.Connection) -> None:
        self._cfg = config
        self._run_id = run_id
        self._conn = conn
        self._log = logger.bind(run_id=run_id)

    # -- Public API ------------------------------------------------------------

    def sync(self) -> None:
        """
        Execute synchronisation to all active outputs.
        Does not raise on Sheets API errors — logs warning and falls back to local.
        """
        self._log.info("sync.start")
        
        # 1. Gather updates from SQLite
        updates = self._gather_run_updates()
        if not updates:
            self._log.info("sync.no_records")
            return

        # 2. Update local Excel companies.xlsx
        self._sync_local_xlsx(updates)

        # 3. Export to CSV
        self._export_csv(updates)

        # 4. Update Google Sheets (if configured)
        if self._cfg.output.google_sheet_id:
            try:
                self._sync_google_sheets(updates)
            except Exception as exc:
                self._log.warn("sync.google_sheets_failed", error=str(exc))
                print(f"\n[yellow]Google Sheets sync failed: {exc}. Local Excel/CSV are updated.[/yellow]")
        else:
            self._log.info("sync.google_sheets_skipped")

        self._log.info("sync.complete")

    # -- Private Local Sync ----------------------------------------------------

    def _gather_run_updates(self) -> List[Dict[str, Any]]:
        """Query all processed company data for the current run/state."""
        # Find all companies that have been processed or skipped
        query = """
            SELECT 
                c.id as company_id, c.name, c.website, c.careers_page, c.industry, 
                c.company_summary, c.quality_score, c.status, c.skip_reason,
                j.id as job_id, j.title as job_title,
                m.match_score, m.opportunity_score, m.reasoning as match_reasoning
            FROM companies c
            LEFT JOIN jobs j ON c.id = j.company_id
            LEFT JOIN match_scores m ON j.id = m.job_id
            ORDER BY c.name
        """
        rows = self._conn.execute(query).fetchall()
        
        # Deduplicate to get the primary/best role per company
        companies_map = {}
        for r in rows:
            cname = r["name"]
            # If multiple roles exist, pick the one with the highest match score
            if cname in companies_map:
                existing = companies_map[cname]
                curr_score = r["match_score"] or 0
                prev_score = existing["match_score"] or 0
                if curr_score > prev_score:
                    companies_map[cname] = dict(r)
            else:
                companies_map[cname] = dict(r)

        return list(companies_map.values())

    def _sync_local_xlsx(self, updates: List[Dict[str, Any]]) -> None:
        """Update companies.xlsx, creating header columns if missing."""
        xlsx_path = Path("companies.xlsx")
        if not xlsx_path.exists():
            self._log.warn("sync.xlsx_missing", path=str(xlsx_path))
            return

        try:
            wb = openpyxl.load_workbook(xlsx_path)
            ws = wb.active
        except Exception as exc:
            self._log.error("sync.xlsx_open_error", error=str(exc))
            return

        # Find header columns
        header_row = next(ws.iter_rows(min_row=1, max_row=1, values_only=True), None)
        if not header_row:
            self._log.error("sync.xlsx_empty")
            return

        headers = [str(h).strip().lower() if h else "" for h in header_row]

        # Expected output headers
        out_headers = [
            "Industry", "Company Summary", "Quality Score", "Careers Page",
            "Roles Found", "Best Role", "Match Score", "Match Reasoning",
            "Cover Letter", "Outreach Draft", "Output Folder", "Status", "Last Run"
        ]

        # Map header name to column index (1-indexed)
        col_indices = {}
        for col_name in out_headers:
            found = False
            for idx, h in enumerate(headers, 1):
                if h == col_name.lower():
                    col_indices[col_name] = idx
                    found = True
                    break
            if not found:
                # Append missing header
                new_col = len(headers) + 1
                ws.cell(row=1, column=new_col, value=col_name)
                col_indices[col_name] = new_col
                headers.append(col_name.lower())

        # Match column indices for inputs
        company_col = next((i for i, h in enumerate(headers, 1) if "company" in h), 2)

        # Fills for scoring color format
        green_fill = PatternFill(start_color="D4EDDA", end_color="D4EDDA", fill_type="solid")
        yellow_fill = PatternFill(start_color="FFF3CD", end_color="FFF3CD", fill_type="solid")
        red_fill = PatternFill(start_color="F8D7DA", end_color="F8D7DA", fill_type="solid")

        # Map updates list by company name
        updates_by_name = {u["name"].lower().strip(): u for u in updates}

        # Update rows
        for row in range(2, ws.max_row + 1):
            cell_val = ws.cell(row=row, column=company_col).value
            if not cell_val:
                continue

            cname_key = str(cell_val).lower().strip()
            if cname_key not in updates_by_name:
                continue

            u = updates_by_name[cname_key]
            
            # Fetch roles count
            roles_found = 0
            if u["company_id"]:
                cnt_row = self._conn.execute(
                    "SELECT COUNT(*) as cnt FROM jobs WHERE company_id = ?", (u["company_id"],)
                ).fetchone()
                roles_found = cnt_row["cnt"] if cnt_row else 0

            # Last Run time
            from datetime import datetime, timezone
            last_run = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

            # Output values mapping
            vals = {
                "Industry": u["industry"],
                "Company Summary": u["company_summary"],
                "Quality Score": u["quality_score"],
                "Careers Page": u["careers_page"],
                "Roles Found": roles_found,
                "Best Role": u["job_title"],
                "Match Score": u["match_score"],
                "Match Reasoning": u["match_reasoning"],
                "Cover Letter": "Generated" if u["status"] == "generated" else "Skipped",
                "Outreach Draft": "Generated" if u["status"] == "generated" else "Skipped",
                "Output Folder": f"output/{self._run_id}/{_slugify(u['name'])}" if u["status"] == "generated" else "",
                "Status": u["status"].title() if u["status"] else "Pending",
                "Last Run": last_run,
            }

            # Write values to cells
            for field, val in vals.items():
                col = col_indices[field]
                ws.cell(row=row, column=col, value=val)

                # Color formatting for Match Score
                if field == "Match Score" and val is not None:
                    score = float(val)
                    cell = ws.cell(row=row, column=col)
                    if score >= 80:
                        cell.fill = green_fill
                    elif score >= 60:
                        cell.fill = yellow_fill
                    else:
                        cell.fill = red_fill

        try:
            wb.save(xlsx_path)
            self._log.info("sync.xlsx_saved", path=str(xlsx_path))
        except Exception as exc:
            self._log.error("sync.xlsx_save_failed", error=str(exc))

    def _export_csv(self, updates: List[Dict[str, Any]]) -> None:
        """Export CSV report to output/{run_id}/sheet_export.csv."""
        csv_dir = Path(self._cfg.output.base_dir) / self._run_id
        csv_dir.mkdir(parents=True, exist_ok=True)
        csv_path = csv_dir / "sheet_export.csv"

        headers = [
            "Company", "Website", "Careers Page", "Industry", "Quality Score",
            "Best Role", "Match Score", "Opportunity Score", "Match Reasoning", "Status"
        ]

        try:
            with csv_path.open("w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(headers)
                for u in updates:
                    writer.writerow([
                        u["name"],
                        u["website"],
                        u["careers_page"],
                        u["industry"],
                        u["quality_score"],
                        u["job_title"],
                        u["match_score"],
                        u["opportunity_score"],
                        u["match_reasoning"],
                        u["status"]
                    ])
            self._log.info("sync.csv_exported", path=str(csv_path))
        except Exception as exc:
            self._log.error("sync.csv_export_failed", error=str(exc))

    # -- Private Google Sheets Sync --------------------------------------------

    def _sync_google_sheets(self, updates: List[Dict[str, Any]]) -> None:
        """Connect to Google Sheets API and batch write the updates."""
        from google.oauth2 import service_account
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from google.auth.transport.requests import Request
        from googleapiclient.discovery import build

        creds_path = self._cfg.output.google_credentials_path
        sheet_id = self._cfg.output.google_sheet_id

        if not creds_path or not os.path.exists(creds_path):
            raise FileNotFoundError(f"Google credentials file not found at {creds_path}")

        creds = None
        # Try Service Account first
        try:
            with open(creds_path) as f:
                creds_data = json.load(f)
            if creds_data.get("type") == "service_account":
                creds = service_account.Credentials.from_service_account_info(
                    creds_data, scopes=["https://www.googleapis.com/auth/spreadsheets"]
                )
                self._log.info("sync.google_sheets_auth", type="service_account")
        except Exception:
            pass

        # Fallback to OAuth if not service account
        if not creds:
            token_path = Path("token.json")
            if token_path.exists():
                creds = Credentials.from_authorized_user_file(
                    str(token_path), ["https://www.googleapis.com/auth/spreadsheets"]
                )
            if not creds or not creds.valid:
                if creds and creds.expired and creds.refresh_token:
                    creds.refresh(Request())
                else:
                    flow = InstalledAppFlow.from_client_secrets_file(
                        creds_path, ["https://www.googleapis.com/auth/spreadsheets"]
                    )
                    # Non-interactive fallback: if in headless environment, fail fast instead of hanging
                    creds = flow.run_local_server(port=0, open_browser=False)
                with open(token_path, "w") as token:
                    token.write(creds.to_json())
            self._log.info("sync.google_sheets_auth", type="oauth")

        service = build("sheets", "v4", credentials=creds)
        sheet = service.spreadsheets()

        # Get sheet metadata to find values
        result = sheet.values().get(spreadsheetId=sheet_id, range="A1:Z1").execute()
        header_row = result.get("values", [[]])[0]
        if not header_row:
            raise ValueError("Target Google Sheet is empty or unreachable.")

        headers = [str(h).strip().lower() for h in header_row]

        # Prepare payload rows
        company_col = next((i for i, h in enumerate(headers) if "company" in h), 1)

        # Get all sheet rows to match company names
        all_rows_res = sheet.values().get(spreadsheetId=sheet_id, range="A:Z").execute()
        all_rows = all_rows_res.get("values", [])

        updates_by_name = {u["name"].lower().strip(): u for u in updates}
        batch_data = []

        # Map header keys to cell ranges
        for idx, row_vals in enumerate(all_rows[1:], 2):
            if len(row_vals) <= company_col:
                continue
            cname_val = row_vals[company_col]
            if not cname_val:
                continue

            cname_key = str(cname_val).lower().strip()
            if cname_key not in updates_by_name:
                continue

            u = updates_by_name[cname_key]
            
            # Form updates
            from datetime import datetime, timezone
            last_run = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

            # Fetch roles count
            roles_found = 0
            if u["company_id"]:
                cnt_row = self._conn.execute(
                    "SELECT COUNT(*) as cnt FROM jobs WHERE company_id = ?", (u["company_id"],)
                ).fetchone()
                roles_found = cnt_row["cnt"] if cnt_row else 0

            vals = {
                "industry": u["industry"] or "",
                "company summary": u["company_summary"] or "",
                "quality score": str(u["quality_score"]) if u["quality_score"] is not None else "",
                "careers page": u["careers_page"] or "",
                "roles found": str(roles_found),
                "best role": u["job_title"] or "",
                "match score": str(u["match_score"]) if u["match_score"] is not None else "",
                "match reasoning": u["match_reasoning"] or "",
                "cover letter": "Generated" if u["status"] == "generated" else "Skipped",
                "outreach draft": "Generated" if u["status"] == "generated" else "Skipped",
                "output folder": f"output/{self._run_id}/{_slugify(u['name'])}" if u["status"] == "generated" else "",
                "status": u["status"].title() if u["status"] else "Pending",
                "last run": last_run,
            }

            for field, val in vals.items():
                if field in headers:
                    col_idx = headers.index(field)
                    col_letter = _get_column_letter(col_idx + 1)
                    batch_data.append({
                        "range": f"{col_letter}{idx}",
                        "values": [[val]]
                    })

        if batch_data:
            body = {
                "valueInputOption": "USER_ENTERED",
                "data": batch_data
            }
            sheet.values().batchUpdate(spreadsheetId=sheet_id, body=body).execute()
            self._log.info("sync.google_sheets_batch_completed", updates_count=len(batch_data))


# -- Helpers -------------------------------------------------------------------

def _slugify(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "_", text.strip()).strip("_").lower()


def _get_column_letter(col_idx: int) -> str:
    """Convert a 1-based column index to an Excel column letter (e.g. 1 -> A, 27 -> AA)."""
    result = []
    while col_idx > 0:
        col_idx, remainder = divmod(col_idx - 1, 26)
        result.append(chr(65 + remainder))
    return "".join(reversed(result))
