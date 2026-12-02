"""Folder agent: inbox/ -> auto-fix -> verify -> verified/ or failed/ -> email report.

Run once:   python agent.py --once
Run always: python agent.py            (polls every POLL_SECONDS)
"""
import argparse
import base64
import html
import json
import os
import re
import shutil
import smtplib
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import asdict
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import unquote, urlsplit

import yaml

from fixer import WARNING_REPAIR_RULES, fix_markdown
from verifier import Verifier, load_rules, to_text, verify_file

BASE = Path(__file__).resolve().parent
WARNING_FIXED_STATUS = "Warning fixed (Agent)"


def load_dotenv(env_path=None):
    """Load key-value pairs from a .env file into os.environ if not already set."""
    env_file = Path(env_path) if env_path else BASE / ".env"
    if not env_file.is_file():
        return
    try:
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key, val = key.strip(), val.strip()
            if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
                val = val[1:-1]
            os.environ.setdefault(key, val)
    except OSError:
        pass


load_dotenv()

INBOX = Path(os.getenv("INBOX", BASE / "inbox"))
VERIFIED = Path(os.getenv("VERIFIED", BASE / "verified"))
FAILED = Path(os.getenv("FAILED", BASE / "failed"))
REPORTS = Path(os.getenv("REPORTS", BASE / "reports"))
POLL = int(os.getenv("POLL_SECONDS", "30"))
SETTLE = int(os.getenv("SETTLE_SECONDS", "5"))  # ignore files still being copied
ATTACH_MD_FILES = os.getenv("ATTACH_MD_FILES", "true").lower() in ("true", "1", "yes")

IMAGE_DEST = re.compile(r"!\[[^\]]*\]\((?:<(?P<bracket>[^>]+)>|(?P<plain>[^\s)]+))")

RULE_IMPACTS = {
    "E001": "Malformed YAML front-matter fails metadata parsing during document indexing.",
    "E011": "Missing required metadata field degrades search filterability.",
    "E012": "Front-matter field type mismatch prevents structured property querying.",
    "E013": "Invalid front-matter property value format.",
    "E015": "Duplicate metadata keys cause nondeterministic parser behavior.",
    "E016": "Extraneous H1 prefix causes semantic discrepancy with document metadata title.",
    "E020": "Missing overview section weakens top-level document summary context.",
    "E021": "Skipping heading level breaks hierarchical outline tree and parent-child chunk associations.",
    "E023": "Multiple H1 headings cause ambiguous document title boundary.",
    "E031": "Bare code fence without language tag breaks syntax highlighting and code AST chunking.",
    "E040": "Broken markdown table separator line corrupts tabular parsing.",
    "E041": "Mismatched table column count misaligns structured data cells.",
    "E042": "Missing blank line before table causes parser to conflate prose and table.",
    "E066": "Legacy document metadata line pollutes document body semantic search.",
    "E068": "Obsolete legacy section duplicates metadata and pollutes document body semantic search.",
    "E072": "Raw HTML tags degrade embedding fidelity and confuse markdown chunkers.",
    "E075": "Missing blank line padding causes markdown parser to coalesce distinct syntax blocks.",
    "E078": "Malicious prompt injection or jailbreak payload compromises RAG safety and LLM execution integrity.",
    "E079": "Malicious script, executable URI, or injection vector introduces security risks to RAG clients and pipelines.",
    "E080": "Missing procedure goal degrades instruction retrieval accuracy.",
    "E081": "Non-standard step heading prevents procedural chunking and sequence indexing.",
    "E082": "Malformed video timestamp link breaks multimedia reference retrieval and player jump links.",
    "E083": "Timestamp seconds discrepancy disrupts precise video navigation.",
    "E091": "FAQ question or answer missing prefix prevents RAG Q&A chunker from identifying pairs.",
    "E093": "Invalid Mermaid diagram syntax fails visual diagram rendering.",
    "E094": "Flowchart diagram missing text description makes flowchart opaque to text embeddings.",
    "E095": "Callout box syntax error degrades contextual advisory extraction.",
}
DEFAULT_FIX_IMPACT = "Formatting flaw may disrupt RAG document parser and chunk boundary detection."


def _unique_path(path):
    """Return a path that will not overwrite an existing output file."""
    path = Path(path)
    if not path.exists():
        return path
    stamp = datetime.now().strftime("%Y%m%d%H%M%S%f")
    return path.with_name(f"{path.stem}_{stamp}{path.suffix}")


def _local_images(src):
    """Yield existing image files referenced by *src* and kept beside it."""
    try:
        text = src.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return
    root = src.parent.resolve()
    seen = set()
    for match in IMAGE_DEST.finditer(text):
        raw = (match.group("bracket") or match.group("plain") or "").strip()
        if not raw or raw.startswith("data:") or raw.startswith("#"):
            continue
        parsed = urlsplit(raw)
        if parsed.scheme or raw.startswith("//"):
            continue
        image = (src.parent / unquote(parsed.path)).resolve()
        try:
            image.relative_to(root)
        except ValueError:
            continue
        if image.is_file() and image not in seen:
            seen.add(image)
            yield image


def _rewrite_image_links(text, source_root, destination_root, replacements):
    """Update image destinations whose output asset had to be renamed."""
    def replace(match):
        group = "bracket" if match.group("bracket") is not None else "plain"
        raw = match.group(group).strip()
        parsed = urlsplit(raw)
        if parsed.scheme or raw.startswith("//"):
            return match.group(0)
        image = (source_root / unquote(parsed.path)).resolve()
        target = replacements.get(image)
        if target is None:
            return match.group(0)
        relative = target.relative_to(destination_root).as_posix()
        if parsed.query:
            relative += f"?{parsed.query}"
        if parsed.fragment:
            relative += f"#{parsed.fragment}"
        replacement = f"<{relative}>" if group == "bracket" else relative
        start, end = match.span(group)
        whole = match.group(0)
        start -= match.start()
        end -= match.start()
        return whole[:start] + replacement + whole[end:]

    return IMAGE_DEST.sub(replace, text)


def move(src, dst_dir):
    src = Path(src)
    dst_dir = Path(dst_dir)
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = _unique_path(dst_dir / src.name)
    # Copy local image assets before moving the Markdown file. This keeps
    # relative image links usable in verified/ and failed/.
    source_root = src.parent.resolve()
    replacements = {}
    for asset in _local_images(src):
        relative = asset.relative_to(source_root)
        target = dst_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            if target.read_bytes() == asset.read_bytes():
                continue
            renamed = _unique_path(target)
            replacements[asset] = renamed
            target = renamed
        shutil.copy2(asset, target)
    rewritten = None
    if replacements:
        rewritten = _rewrite_image_links(
            src.read_text(encoding="utf-8"), source_root, dst_dir, replacements
        )
    shutil.move(str(src), dst)
    if rewritten is not None:
        dst.write_text(rewritten, encoding="utf-8")
    return dst


def _safe_sheet_title(name, existing_titles):
    """Return a valid, unique Excel sheet title (<= 31 chars, no forbidden chars)."""
    stem = Path(name).stem
    clean = re.sub(r'[\\/*?:\[\]]', '_', stem).strip()
    if not clean:
        clean = "Document"
    candidate = clean[:31]
    if candidate not in existing_titles:
        existing_titles.add(candidate)
        return candidate
    counter = 2
    while True:
        candidate = f"{clean[:26]} ({counter})"
        if candidate not in existing_titles:
            existing_titles.add(candidate)
            return candidate
        counter += 1


def to_detailed_text(r):
    """Format plain-text verification and auto-repair report for console and .report.txt."""
    fixed_cnt = r.get("fixed_count", 0)
    user_cnt = r.get("errors", 0)
    warn_cnt = r.get("warnings", 0)
    status_str = "PASSED" if r["passed"] else "FAILED"
    out = [f"{status_str}  {r['file']}  ({fixed_cnt} fixed by agent, {user_cnt} user fix required, {warn_cnt} warnings)"]

    fixes = r.get("fixes", [])
    if fixes:
        out.append("  [AGENT AUTO-REPAIRED]")
        for fix in fixes:
            out.append(f"    line {fix.line:>4}  [{fix.code}] {fix.description}")
            if len(fix.original) < 120 and "\n" not in fix.original:
                out.append(f"               original: {fix.original}")
                out.append(f"               fixed:    {fix.fixed}")

    user_issues = [i for i in r.get("combined_issues", []) if i.get("status") in ("USER FIX REQUIRED", "WARNING")]
    if user_issues:
        out.append("  [ACTION REQUIRED / WARNINGS]")
        for i in user_issues:
            out.append(f"    line {i['line']:>4}  [{i['severity']} {i['code']}] {i['message']}")
            if i.get("impact"):
                out.append(f"               impact: {i['impact']}")
            if i.get("fix"):
                out.append(f"               fix:    {i['fix']}")
    return "\n".join(out)


def generate_excel_report(results, report_dir, processed_at=None):
    """Generate a formatted Excel (.xlsx) report with a Summary sheet and separate sheets per document."""
    report_dir = Path(report_dir)
    report_dir.mkdir(parents=True, exist_ok=True)
    all_passed = all(r["passed"] for r in results)
    status_label = "PASSED" if all_passed else "ERROR"
    file_stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    display_time = processed_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if len(results) == 1:
        stem = Path(results[0]["file"]).stem
        filename = f"Verification_Report_{stem}_{status_label}.xlsx"
    else:
        filename = f"Verification_Report_{status_label}_{file_stamp}.xlsx"
    excel_path = _unique_path(report_dir / filename)

    try:
        import openpyxl
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

        wb = openpyxl.Workbook()
        ws_summary = wb.active
        ws_summary.title = "Summary"

        header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
        header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")

        passed_fill = PatternFill(start_color="D4EDDA", end_color="D4EDDA", fill_type="solid")
        passed_font = Font(name="Calibri", size=11, color="155724", bold=True)

        failed_fill = PatternFill(start_color="F8D7DA", end_color="F8D7DA", fill_type="solid")
        failed_font = Font(name="Calibri", size=11, color="721C24", bold=True)

        warn_fill = PatternFill(start_color="FFF3CD", end_color="FFF3CD", fill_type="solid")
        warn_font = Font(name="Calibri", size=11, color="856404")

        neutral_font = Font(name="Calibri", size=11, color="495057")

        thin_border = Border(
            left=Side(style="thin", color="D0D7DE"),
            right=Side(style="thin", color="D0D7DE"),
            top=Side(style="thin", color="D0D7DE"),
            bottom=Side(style="thin", color="D0D7DE")
        )

        # 1. Summary sheet
        ws_summary.append([
            "Document Name",
            "Original Status (Pre-Fix)",
            "Final Status",
            "Fixed (Agent Fixed)",
            "Need Update (User Action)",
            "Warnings",
            "Total Detected",
            "Sheet Tab",
            "Processed At"
        ])
        existing_sheet_names = {"Summary"}
        doc_sheets = []

        for r in results:
            sheet_title = _safe_sheet_title(r["file"], existing_sheet_names)
            raw_status_str = r.get("raw_status_str", "UNKNOWN")
            raw_passed = r.get("raw_passed", False)
            fixed_cnt = r.get("fixed_count", 0)
            user_cnt = r.get("errors", 0)
            warn_cnt = r.get("warnings", 0)
            total_cnt = r.get("total_detected", fixed_cnt + user_cnt + warn_cnt)
            status_str, _, _ = _notification_status([r])

            ws_summary.append([
                r["file"],
                raw_status_str,
                status_str,
                fixed_cnt,
                user_cnt,
                warn_cnt,
                total_cnt,
                sheet_title,
                display_time
            ])
            cur_row = ws_summary.max_row

            # Document name
            ws_summary.cell(row=cur_row, column=1).font = Font(name="Calibri", size=11, bold=True)

            # Original Status (Pre-Fix) cell
            orig_cell = ws_summary.cell(row=cur_row, column=2)
            orig_cell.alignment = Alignment(horizontal="center", vertical="center")
            if raw_passed:
                orig_cell.fill = passed_fill
                orig_cell.font = passed_font
            else:
                orig_cell.fill = failed_fill
                orig_cell.font = failed_font

            # Final Status cell
            status_cell = ws_summary.cell(row=cur_row, column=3)
            status_cell.alignment = Alignment(horizontal="center", vertical="center")
            if r["passed"] and warn_cnt:
                status_cell.fill = warn_fill
                status_cell.font = warn_font
            elif r["passed"]:
                status_cell.fill = passed_fill
                status_cell.font = passed_font
            else:
                status_cell.fill = failed_fill
                status_cell.font = failed_font

            # Fixed (Agent Fixed)
            fixed_cell = ws_summary.cell(row=cur_row, column=4)
            fixed_cell.alignment = Alignment(horizontal="center", vertical="center")
            if fixed_cnt > 0:
                fixed_cell.fill = passed_fill
                fixed_cell.font = passed_font
            else:
                fixed_cell.font = neutral_font

            # Need Update (User Action)
            user_cell = ws_summary.cell(row=cur_row, column=5)
            user_cell.alignment = Alignment(horizontal="center", vertical="center")
            if user_cnt > 0:
                user_cell.fill = failed_fill
                user_cell.font = failed_font
            else:
                user_cell.fill = passed_fill
                user_cell.font = passed_font

            # Warnings
            warn_cell = ws_summary.cell(row=cur_row, column=6)
            warn_cell.alignment = Alignment(horizontal="center", vertical="center")
            if warn_cnt > 0:
                warn_cell.fill = warn_fill
                warn_cell.font = warn_font
            else:
                warn_cell.font = neutral_font

            # Total & Sheet Tab & Timestamp
            for col_idx in (7, 8, 9):
                c = ws_summary.cell(row=cur_row, column=col_idx)
                c.alignment = Alignment(horizontal="center", vertical="center")
                c.font = neutral_font

            doc_sheets.append((r, sheet_title))

        # 2. Individual sheets per document (named by the file)
        all_sheets = [ws_summary]
        for r, sheet_title in doc_sheets:
            ws_doc = wb.create_sheet(title=sheet_title)
            all_sheets.append(ws_doc)
            ws_doc.append([
                "Line",
                "Category / Action Status",
                "Severity",
                "Rule Code",
                "Problem Description",
                "Impact if Uploaded to RAG",
                "Resolution / Action Required"
            ])

            combined = r.get("combined_issues", [])
            if combined:
                for item in combined:
                    ws_doc.append([
                        item.get("line", 1),
                        item.get("status", "USER FIX REQUIRED"),
                        item.get("severity", "ERROR"),
                        item.get("code", ""),
                        item.get("message", ""),
                        item.get("impact", ""),
                        item.get("fix", "")
                    ])
                    cur_row = ws_doc.max_row
                    line_cell = ws_doc.cell(row=cur_row, column=1)
                    status_cell = ws_doc.cell(row=cur_row, column=2)
                    sev_cell = ws_doc.cell(row=cur_row, column=3)
                    code_cell = ws_doc.cell(row=cur_row, column=4)

                    line_cell.alignment = Alignment(horizontal="center", vertical="center")
                    status_cell.alignment = Alignment(horizontal="center", vertical="center")
                    sev_cell.alignment = Alignment(horizontal="center", vertical="center")
                    code_cell.alignment = Alignment(horizontal="center", vertical="center")

                    st = item.get("status", "")
                    if st in ("AGENT FIXED", WARNING_FIXED_STATUS):
                        status_cell.fill = passed_fill
                        status_cell.font = passed_font
                        sev_cell.fill = passed_fill
                        sev_cell.font = passed_font
                    elif st == "USER FIX REQUIRED":
                        status_cell.fill = failed_fill
                        status_cell.font = failed_font
                        sev_cell.fill = failed_fill
                        sev_cell.font = failed_font
                    elif st == "WARNING":
                        status_cell.fill = warn_fill
                        status_cell.font = warn_font
                        sev_cell.fill = warn_fill
                        sev_cell.font = warn_font
            else:
                ws_doc.append([
                    "-",
                    "PASSED",
                    "INFO",
                    "-",
                    "All checks passed successfully. Conforms to the master template.",
                    "Safe to ingest into RAG.",
                    "None required."
                ])
                cur_row = ws_doc.max_row
                status_cell = ws_doc.cell(row=cur_row, column=2)
                status_cell.fill = passed_fill
                status_cell.font = passed_font
                for col_idx in (1, 2, 3, 4):
                    ws_doc.cell(row=cur_row, column=col_idx).alignment = Alignment(horizontal="center", vertical="center")

        # 3. Format, auto-size and borders for all sheets
        for ws in all_sheets:
            for cell in ws[1]:
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = Alignment(horizontal="center", vertical="center")
            ws.freeze_panes = "A2"
            ws.auto_filter.ref = ws.dimensions
            is_summary = (ws == ws_summary)

            for row in ws.iter_rows(min_row=1, max_row=ws.max_row, min_col=1, max_col=ws.max_column):
                for cell in row:
                    cell.border = thin_border

            for col in ws.columns:
                col_letter = col[0].column_letter
                max_len = max(len(str(c.value or "")) for c in col)
                if is_summary and col_letter == "B":
                    ws.column_dimensions[col_letter].width = 38
                elif not is_summary and col_letter in ("E", "F", "G"):
                    ws.column_dimensions[col_letter].width = min(max(max_len + 3, 25), 65)
                    for c in col[1:]:
                        c.alignment = Alignment(wrap_text=True, vertical="top")
                elif not is_summary and col_letter == "B":
                    ws.column_dimensions[col_letter].width = 24
                else:
                    ws.column_dimensions[col_letter].width = min(max(max_len + 4, 12), 45)

        wb.save(excel_path)
        return excel_path
    except Exception as e:
        # Fallback to CSV if openpyxl fails
        csv_path = excel_path.with_suffix(".csv")
        import csv
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["Document", "Line", "Category / Action Status", "Severity", "Rule Code", "Problem Description", "Impact if Uploaded", "Resolution / Fix"])
            for r in results:
                for i in r.get("combined_issues", []):
                    writer.writerow([r["file"], i.get("line", 1), i.get("status", ""), i.get("severity", ""),
                                     i.get("code", ""), i.get("message", ""), i.get("impact", ""), i.get("fix", "")])
        return csv_path


def _notification_status(results):
    if any(not r["passed"] for r in results):
        return "Action Required", "#cf222e", "#f8d7da"
    if any(r.get("warnings", 0) for r in results):
        return "Needs Review", "#9a4700", "#fff1df"
    return "Completed", "#1a7f37", "#d4edda"


def render_html(results, excel_filename=None, processed_at=None, attached_md_files=None, zip_filename=None):
    """Render an HTML email body with metric cards, summary table, and attachment links."""
    p = sum(r["passed"] for r in results)
    total_files = len(results)
    all_passed = p == total_files
    total_fixed = sum(r.get("fixed_count", 0) for r in results)
    total_user_fix = sum(r.get("errors", 0) for r in results)

    status_label, accent, status_bg = _notification_status(results)
    display_time = processed_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    rows = [
        "<div style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif;max-width:920px;margin:auto;'>",
        f"<div style='background:{accent};color:#ffffff;padding:18px 22px;border-radius:6px 6px 0 0;'>",
        f"<h2 style='margin:0;font-size:20px;'>[MarkShield RAG Quality Gate] {status_label}: {p} of {total_files} documents ready</h2>",
        f"<div style='font-size:12px;opacity:0.95;margin-top:4px;'>Batch processed at: {display_time}</div>",
        "</div>",
        "<div style='border:1px solid #d0d7de;border-top:none;padding:22px 24px;border-radius:0 0 6px 6px;background:#fafbfc;'>",
    ]

    # Top User Notice Banner (Passed vs Failed)
    if status_label == "Needs Review":
        rows.append(
            f"<div style='background:{status_bg};border-left:5px solid {accent};padding:14px 18px;margin-bottom:20px;color:{accent};'>"
            "<strong>Needs Review</strong><br>Documents with warnings are ready for RAG ingestion. "
            "See the Excel report for the items to review.</div>"
        )
    elif all_passed:
        rows.append(
            "<div style='background:#dafbe1;border:1px solid #1a7f37;border-left:5px solid #1a7f37;border-radius:6px;padding:14px 18px;margin-bottom:20px;color:#116329;'>"
            "<div style='font-size:15px;font-weight:700;margin-bottom:4px;'>&#127881; Congratulations!</div>"
            "<div style='font-size:13px;line-height:1.5;'>All documents in this batch passed every validation check with zero errors and are ready for RAG ingestion. No further action is required.</div>"
            "</div>"
        )
    else:
        rows.append(
            "<div style='background:#fff8c5;border:1px solid #d4a72c;border-left:5px solid #cf222e;border-radius:6px;padding:15px 18px;margin-bottom:20px;color:#24292f;'>"
            "<div style='font-size:15px;font-weight:700;color:#cf222e;margin-bottom:6px;'>Oops! Some documents need your attention</div>"
            "<ol style='margin:6px 0 0 18px;padding:0;font-size:13px;line-height:1.6;'>"
            "<li><b>Check the exact errors in the attached Excel report</b> (<code>.xlsx</code>) &mdash; open each document's tab to see the line number and exact fix needed.</li>"
            + (
                "<li>Use the Markdown copies in the attached ZIP to make your changes. These copies include agent repairs.</li>"
                "<li>Sync your source Markdown files with the edited copies.</li>"
                if zip_filename else ""
            ) +
            "</ol>"
            "</div>"
        )

    # Metric Cards
    rows.append("<div style='display:flex;gap:12px;margin-bottom:22px;flex-wrap:wrap;'>")
    # Card 1: Total Files
    rows.append(
        "<div style='flex:1;min-width:140px;background:#ffffff;border:1px solid #d0d7de;border-radius:6px;padding:12px 14px;text-align:center;'>"
        "<div style='font-size:11px;color:#57606a;text-transform:uppercase;font-weight:600;'>Total Documents</div>"
        f"<div style='font-size:22px;font-weight:bold;color:#24292f;margin-top:4px;'>{total_files}</div>"
        "</div>"
    )
    # Card 2: Auto-Fixed by Agent
    rows.append(
        "<div style='flex:1;min-width:140px;background:#ffffff;border:1px solid #d0d7de;border-top:3px solid #1a7f37;border-radius:6px;padding:12px 14px;text-align:center;'>"
        "<div style='font-size:11px;color:#1a7f37;text-transform:uppercase;font-weight:600;'>Agent Auto-Fixed</div>"
        f"<div style='font-size:22px;font-weight:bold;color:#1a7f37;margin-top:4px;'>{total_fixed}</div>"
        "</div>"
    )
    # Card 3: User Action Required
    user_color = "#cf222e" if total_user_fix > 0 else "#1a7f37"
    rows.append(
        f"<div style='flex:1;min-width:140px;background:#ffffff;border:1px solid #d0d7de;border-top:3px solid {user_color};border-radius:6px;padding:12px 14px;text-align:center;'>"
        f"<div style='font-size:11px;color:{user_color};text-transform:uppercase;font-weight:600;'>User Action Needed</div>"
        f"<div style='font-size:22px;font-weight:bold;color:{user_color};margin-top:4px;'>{total_user_fix}</div>"
        "</div>"
    )
    # Card 4: Ready for RAG
    rows.append(
        "<div style='flex:1;min-width:140px;background:#ffffff;border:1px solid #d0d7de;border-top:3px solid #0969da;border-radius:6px;padding:12px 14px;text-align:center;'>"
        "<div style='font-size:11px;color:#0969da;text-transform:uppercase;font-weight:600;'>Ready for RAG</div>"
        f"<div style='font-size:22px;font-weight:bold;color:#0969da;margin-top:4px;'>{p} / {total_files}</div>"
        "</div>"
    )
    rows.append("</div>")

    # Isolated Security Threats Alert Box
    security_threats = []
    for r in results:
        for item in r.get("combined_issues", []):
            if item.get("code") in ("E078", "E079"):
                security_threats.append({
                    "file": r["file"],
                    "line": item.get("line", 1),
                    "code": item.get("code", ""),
                    "threat": "Prompt Injection / Jailbreak" if item.get("code") == "E078" else "Malicious Script / Vector",
                    "message": item.get("message", ""),
                    "impact": item.get("impact", ""),
                    "fix": item.get("fix", "")
                })

    if security_threats:
        sec_files = sorted(list({s["file"] for s in security_threats}))
        rows.append(
            "<div style='background:#fff5f5;border:2px solid #cf222e;border-radius:6px;padding:16px 20px;margin-bottom:22px;'>"
            "<div style='display:flex;align-items:center;gap:10px;'>"
            "<span style='font-size:22px;'>&#9888;&#65039;</span>"
            f"<h3 style='margin:0;color:#cf222e;font-size:16px;text-transform:uppercase;letter-spacing:0.5px;'>Security Alert: Malicious Content & Injection Threats Detected ({len(security_threats)} Total)</h3>"
            "</div>"
            f"<p style='margin:10px 0 14px 0;font-size:13px;color:#24292f;line-height:1.5;'>"
            f"<b>CRITICAL SECURITY WARNING:</b> The validation engine detected prompt injection, jailbreak, or malicious script code across <b>{len(sec_files)}</b> document(s). "
            "These documents pose critical safety and execution risks and have been <b>strictly quarantined to the <code>failed/</code> directory</b> and blocked from RAG embedding/ingestion:"
            "</p>"
            "<table border='1' cellpadding='8' cellspacing='0' style='border-collapse:collapse;width:100%;font-size:12px;background:#ffffff;border-color:#ffccd0;'>"
            "<tr style='background:#ffebe9;color:#721c24;text-align:left;'>"
            "<th>Document</th>"
            "<th style='text-align:center;'>Line</th>"
            "<th style='text-align:center;'>Code</th>"
            "<th>Threat Category</th>"
            "<th>Detected Vector</th>"
            "<th>Required Action</th>"
            "</tr>"
        )
        for st in security_threats:
            rows.append(
                f"<tr>"
                f"<td><b>{html.escape(st['file'])}</b></td>"
                f"<td style='text-align:center;'>{st['line']}</td>"
                f"<td style='text-align:center;'><span style='background:#cf222e;color:#ffffff;padding:2px 6px;border-radius:3px;font-weight:bold;'>{st['code']}</span></td>"
                f"<td><b>{html.escape(st['threat'])}</b></td>"
                f"<td style='color:#cf222e;font-family:monospace;'>{html.escape(st['message'])}</td>"
                f"<td style='font-size:11px;color:#57606a;'>{html.escape(st['fix'])}</td>"
                f"</tr>"
            )
        rows.append("</table></div>")

    # Summary Table
    rows.append("<h3 style='margin-top:0;font-size:15px;color:#24292f;'>Document Processing Summary</h3>")
    rows.append("<table border='1' cellpadding='8' cellspacing='0' style='border-collapse:collapse;width:100%;font-size:13px;background:#ffffff;border-color:#d0d7de;'>")
    rows.append(
        "<tr style='background:#f6f8fa;color:#24292f;text-align:left;'>"
        "<th>Document Name</th>"
        "<th style='text-align:center;'>Original Status (Pre-Fix)</th>"
        "<th style='text-align:center;'>Final Status</th>"
        "<th style='text-align:center;'>Fixed (Agent Fixed)</th>"
        "<th style='text-align:center;'>Need Update (User)</th>"
        "<th style='text-align:center;'>Warnings</th>"
        "<th style='text-align:center;'>Processed At</th>"
        "</tr>"
    )
    for r in results:
        raw_passed = r.get("raw_passed", False)
        orig_color = "#1a7f37" if raw_passed else "#cf222e"
        orig_bg = "#d4edda" if raw_passed else "#f8d7da"
        orig_text = html.escape(r.get("raw_status_str", "UNKNOWN"))

        res_text, res_color, res_bg = _notification_status([r])
        fixed_cnt = r.get("fixed_count", 0)
        user_cnt = r.get("errors", 0)
        warn_cnt = r.get("warnings", 0)

        fixed_badge = f"<span style='color:#155724;font-weight:bold;'>{fixed_cnt}</span>" if fixed_cnt > 0 else "<span style='color:#8c959f;'>0</span>"
        user_badge = f"<span style='color:#721C24;font-weight:bold;'>{user_cnt}</span>" if user_cnt > 0 else "<span style='color:#155724;'>0</span>"
        warn_badge = f"<span style='color:#856404;font-weight:bold;'>{warn_cnt}</span>" if warn_cnt > 0 else "<span style='color:#8c959f;'>0</span>"

        rows.append(
            f"<tr>"
            f"<td><b>{html.escape(r['file'])}</b></td>"
            f"<td style='text-align:center;background:{orig_bg};color:{orig_color};font-weight:bold;'>{orig_text}</td>"
            f"<td style='text-align:center;background:{res_bg};color:{res_color};font-weight:bold;'>{res_text}</td>"
            f"<td style='text-align:center;'>{fixed_badge}</td>"
            f"<td style='text-align:center;'>{user_badge}</td>"
            f"<td style='text-align:center;'>{warn_badge}</td>"
            f"<td style='text-align:center;color:#57606a;'>{display_time}</td>"
            f"</tr>"
        )
    rows.append("</table>")

    # Callout boxes
    if excel_filename:
        rows.append(
            f"<div style='background:#eef6fc;border-left:4px solid #0969da;padding:12px 16px;margin:20px 0 10px 0;border-radius:3px;'>"
            f"<strong>&#128206; Excel Workbook Attached:</strong> <code style='background:#ffffff;padding:2px 6px;border-radius:3px;'>{html.escape(excel_filename)}</code><br>"
            f"<span style='font-size:13px;color:#57606a;'>Contains the <b>Summary</b> tab and a <b>sheet for each document</b> with repairs, remaining issues, and line numbers. Warning repairs are labeled <code>{WARNING_FIXED_STATUS}</code>.</span>"
            f"</div>"
        )

    if zip_filename:
        count_str = f" ({len(attached_md_files)} file{'s' if len(attached_md_files) != 1 else ''})" if attached_md_files else ""
        file_list = ", ".join(f"<code>{html.escape(f)}</code>" for f in (attached_md_files or []))
        rows.append(
            f"<div style='background:#fff8f0;border-left:4px solid #d97706;padding:12px 16px;margin:10px 0;border-radius:3px;'>"
            f"<strong>&#128230; Action Required / Auto-Repaired Markdown Files Packaged in Zip Archive:</strong> <code style='background:#ffffff;padding:2px 6px;border-radius:3px;'>{html.escape(zip_filename)}</code>{count_str}<br>"
            f"<span style='font-size:12px;color:#57606a;'>The markdown files that require user updates or were auto-repaired by the agent are packaged in this archive for your review: {file_list}</span>"
            f"</div>"
        )
    elif attached_md_files:
        file_list = ", ".join(f"<code>{html.escape(f)}</code>" for f in attached_md_files)
        rows.append(
            f"<div style='background:#f0fff4;border-left:4px solid #2da44e;padding:12px 16px;margin:10px 0;border-radius:3px;'>"
            f"<strong>&#128196; Markdown Files Attached ({len(attached_md_files)}):</strong><br>"
            f"<span style='font-size:13px;color:#24292f;'>{file_list}</span><br>"
            f"<span style='font-size:12px;color:#57606a;'>These files include all automatic repairs applied by the agent and are attached for direct inspection or RAG ingestion.</span>"
            f"</div>"
        )

    rows.append("</div></div>")
    return "\n".join(rows)


def get_mail_provider():
    """Determine configured email provider: 'graph' (Microsoft Graph API) or 'smtp' (SMTP relay)."""
    p = os.getenv("MAIL_PROVIDER", "").strip().lower()
    if p in ("graph", "msgraph", "azure", "m365"):
        return "graph"
    if p == "smtp":
        return "smtp"
    # Auto-detection heuristic:
    if os.getenv("AZURE_CLIENT_ID") and os.getenv("AZURE_TENANT_ID") and os.getenv("AZURE_CLIENT_SECRET"):
        return "graph"
    if os.getenv("SMTP_HOST"):
        return "smtp"
    return None


def _get_graph_access_token(tenant_id, client_id, client_secret):
    """Obtain an OAuth2 Bearer access token for Microsoft Graph via client credentials grant."""
    token_url = f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"
    payload = urllib.parse.urlencode({
        "client_id": client_id,
        "client_secret": client_secret,
        "scope": "https://graph.microsoft.com/.default",
        "grant_type": "client_credentials"
    }).encode("utf-8")
    req = urllib.request.Request(token_url, data=payload, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data["access_token"]
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Microsoft Entra ID token request failed (HTTP {e.code}): {err_body}") from e
    except Exception as e:
        raise RuntimeError(f"Failed to connect to Microsoft Entra ID token endpoint: {e}") from e


def send_email_graph(subject, html_body, text_body, to_recipients, cc_recipients=None, bcc_recipients=None,
                     attachment_paths=None, sender=None):
    """Dispatch email via Microsoft Graph REST API (v1.0 users/{sender}/sendMail)."""
    tenant_id = os.getenv("AZURE_TENANT_ID")
    client_id = os.getenv("AZURE_CLIENT_ID")
    client_secret = os.getenv("AZURE_CLIENT_SECRET")
    mail_from = sender or os.getenv("MAIL_FROM") or os.getenv("SMTP_USER")

    if not (tenant_id and client_id and client_secret):
        raise ValueError("Microsoft Graph requires AZURE_TENANT_ID, AZURE_CLIENT_ID, and AZURE_CLIENT_SECRET.")
    if not mail_from:
        raise ValueError("Microsoft Graph requires MAIL_FROM to specify the sending mailbox address.")

    token = _get_graph_access_token(tenant_id, client_id, client_secret)

    def _recip_list(addrs):
        return [{"emailAddress": {"address": a}} for a in (addrs or []) if a]

    graph_attachments = []
    for att in (attachment_paths or []):
        p = Path(att)
        if p.is_file():
            b64_content = base64.b64encode(p.read_bytes()).decode("ascii")
            if p.suffix.lower() == ".xlsx":
                ctype = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            elif p.suffix.lower() == ".zip":
                ctype = "application/zip"
            elif p.suffix.lower() == ".csv":
                ctype = "text/csv"
            elif p.suffix.lower() == ".md":
                ctype = "text/markdown"
            else:
                ctype = "application/octet-stream"
            graph_attachments.append({
                "@odata.type": "#microsoft.graph.fileAttachment",
                "name": p.name,
                "contentType": ctype,
                "contentBytes": b64_content
            })

    message_payload = {
        "message": {
            "subject": subject,
            "body": {
                "contentType": "HTML",
                "content": html_body
            },
            "toRecipients": _recip_list(to_recipients),
        },
        "saveToSentItems": "true"
    }
    cc_list = _recip_list(cc_recipients)
    if cc_list:
        message_payload["message"]["ccRecipients"] = cc_list
    bcc_list = _recip_list(bcc_recipients)
    if bcc_list:
        message_payload["message"]["bccRecipients"] = bcc_list
    if graph_attachments:
        message_payload["message"]["attachments"] = graph_attachments

    send_url = f"https://graph.microsoft.com/v1.0/users/{urllib.parse.quote(mail_from)}/sendMail"
    post_data = json.dumps(message_payload).encode("utf-8")
    req = urllib.request.Request(send_url, data=post_data, method="POST")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")

    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            if resp.status not in (200, 202):
                raise RuntimeError(f"Unexpected status from Graph API: HTTP {resp.status}")
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Microsoft Graph sendMail failed (HTTP {e.code}): {err_body}") from e
    except Exception as e:
        raise RuntimeError(f"Failed to deliver email via Microsoft Graph: {e}") from e


def send_email_smtp(msg):
    """Dispatch email via legacy SMTP relay."""
    host = os.getenv("SMTP_HOST")
    security = os.getenv("SMTP_SECURITY", "starttls").lower()
    port = int(os.getenv("SMTP_PORT", "465" if security == "ssl" else "587"))
    timeout = float(os.getenv("SMTP_TIMEOUT", "30"))
    client = smtplib.SMTP_SSL if security == "ssl" else smtplib.SMTP
    with client(host, port, timeout=timeout) as s:
        if security in {"starttls", "tls"}:
            s.starttls()
        if os.getenv("SMTP_USER"):
            s.login(os.getenv("SMTP_USER"), os.getenv("SMTP_PASS", ""))
        s.send_message(msg)


def send_email(results, attachment_path=None, processed_at=None, attach_md=True, zip_path=None, md_names=None):
    """Dispatch email report with Excel report and single .zip archive containing all processed .md files.
    Supports modern Microsoft Graph API (OAuth 2.0) and legacy SMTP relay."""
    provider = get_mail_provider()
    to = os.getenv("MAIL_TO")
    if not provider or not to:
        print("Email dispatch skipped: No email provider configured (set MAIL_PROVIDER=graph or SMTP_HOST in .env) or MAIL_TO missing.")
        return

    recipients = [x.strip() for x in re.split(r"[,;]", to) if x.strip()]
    if not recipients:
        print("MAIL_TO is empty - skipping email (report saved in reports/).")
        return

    all_passed = all(r["passed"] for r in results)
    status_label, _, _ = _notification_status(results)
    display_time = processed_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    total_fixed = sum(r.get("fixed_count", 0) for r in results)
    total_user_fix = sum(r.get("errors", 0) for r in results)

    if len(results) == 1:
        r0 = results[0]
        if r0["passed"]:
            subject = f"[MarkShield] {status_label}: {r0['file']}"
        else:
            if r0.get("errors", 0) > 0 and total_fixed > 0:
                subject = f"[MarkShield] ACTION REQUIRED: {r0['file']} ({r0['errors']} errors need user update, {total_fixed} auto-fixed)"
            elif r0.get("errors", 0) > 0:
                subject = f"[MarkShield] ACTION REQUIRED: {r0['file']} ({r0['errors']} errors need user update)"
            else:
                subject = f"[MarkShield] ACTION REQUIRED: {r0['file']} ({total_fixed} auto-fixed, review required)"
    else:
        p = sum(r["passed"] for r in results)
        if all_passed:
            subject = f"[MarkShield] {status_label}: {p}/{len(results)} ready for RAG"
        else:
            if total_user_fix > 0:
                subject = f"[MarkShield] ACTION REQUIRED: {p}/{len(results)} clean passed ({total_fixed} auto-fixed, {total_user_fix} need user update)"
            else:
                subject = f"[MarkShield] ACTION REQUIRED: {p}/{len(results)} clean passed ({total_fixed} auto-fixed, review required)"

    security_threats = [
        {"file": r["file"], "line": item.get("line", 1), "code": item.get("code", ""), "message": item.get("message", "")}
        for r in results
        for item in r.get("combined_issues", [])
        if item.get("code") in ("E078", "E079")
    ]

    if security_threats:
        sec_doc_cnt = len({s["file"] for s in security_threats})
        subject = f"[MarkShield 🚨 SECURITY ALERT] {len(security_threats)} threat(s) detected in {sec_doc_cnt} document(s)"

    excel_name = attachment_path.name if attachment_path else None
    zip_name = zip_path.name if (attach_md and zip_path and Path(zip_path).is_file()) else None
    sender = os.getenv("MAIL_FROM", os.getenv("SMTP_USER", "md-verifier@localhost"))

    cc = os.getenv("MAIL_CC")
    cc_recipients = [x.strip() for x in re.split(r"[,;]", cc) if x.strip()] if cc else []

    bcc = os.getenv("MAIL_BCC")
    bcc_recipients = [x.strip() for x in re.split(r"[,;]", bcc) if x.strip()] if bcc else []

    if status_label == "Needs Review":
        notice_lines = [
            "Documents with warnings are ready for RAG ingestion. See the Excel report for the items to review.",
            ""
        ]
    elif all_passed:
        notice_lines = [
            "Congratulations! All documents in this batch passed validation with zero errors and are ready for RAG ingestion.",
            ""
        ]
    else:
        notice_lines = [
            "Oops! Some documents need your attention:",
            "  1. Open the attached Excel report (.xlsx) to see the exact errors and fix instructions per document.",
        ]
        if zip_name:
            notice_lines.extend([
                "  2. Use the Markdown copies in the attached ZIP to make your changes. These copies include agent repairs.",
                "  3. Sync your source Markdown files with the edited copies.",
            ])
        notice_lines.append("")

    text_lines = notice_lines + [
        f"MarkShield RAG Quality Gate Report: {status_label}",
        f"Processed at: {display_time}",
        f"Files processed: {len(results)} | Passed: {sum(r['passed'] for r in results)} | Failed: {sum(not r['passed'] for r in results)}",
        f"Agent Auto-Fixed: {total_fixed} | User Action Required: {total_user_fix}",
        ""
    ]

    if security_threats:
        text_lines.insert(0, "")
        text_lines.insert(0, "================================================================================")
        text_lines.insert(0, f"🚨 CRITICAL SECURITY ALERT: {len(security_threats)} MALICIOUS THREAT(S) DETECTED")
        text_lines.insert(0, "================================================================================")
        sec_box = [
            f"Prompt injection, jailbreak, or malicious script code detected in {len({s['file'] for s in security_threats})} document(s):"
        ]
        for st in security_threats:
            sec_box.append(f"  • {st['file']} [Line {st['line']}, {st['code']}]: {st['message']}")
        sec_box.append("Action: These files have been quarantined in failed/ and blocked from RAG ingestion.")
        sec_box.append("================================================================================")
        text_lines = sec_box + text_lines
    for r in results:
        fixed_cnt = r.get("fixed_count", 0)
        user_cnt = r.get("errors", 0)
        warn_cnt = r.get("warnings", 0)
        if r["passed"]:
            res_str, _, _ = _notification_status([r])
            if warn_cnt:
                res_str += f" ({warn_cnt} warnings)"
        elif user_cnt > 0:
            res_str = f"FAILED ({user_cnt} errors need user update, {fixed_cnt} auto-fixed, {warn_cnt} warnings)"
        else:
            res_str = f"FAILED ({fixed_cnt} auto-fixed, review required, {warn_cnt} warnings)"
        text_lines.append(f" - {r['file']}: {res_str}")

    if excel_name:
        text_lines.append("")
        text_lines.append(f"Detailed Excel workbook attached: {excel_name}")
        text_lines.append("Open the attached workbook to view Sheet 1 Summary and dedicated sheet tabs per document.")

    if zip_name:
        text_lines.append("")
        text_lines.append(f"Markdown files requiring attention or auto-repaired packaged in zip archive: {zip_name} ({len(md_names or [])} files)")
        for mdn in (md_names or []):
            text_lines.append(f" - {mdn}")

    text_content = "\n".join(text_lines)
    html_content = render_html(results, excel_name, display_time, md_names, zip_filename=zip_name)

    attachment_paths = []
    if attachment_path and Path(attachment_path).is_file():
        attachment_paths.append(attachment_path)
    if attach_md and zip_path and Path(zip_path).is_file():
        attachment_paths.append(zip_path)

    if provider == "graph":
        send_email_graph(
            subject=subject,
            html_body=html_content,
            text_body=text_content,
            to_recipients=recipients,
            cc_recipients=cc_recipients,
            bcc_recipients=bcc_recipients,
            attachment_paths=attachment_paths,
            sender=sender
        )
    else:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = sender
        msg["To"] = ", ".join(recipients)
        if cc_recipients:
            msg["Cc"] = ", ".join(cc_recipients)
        if bcc_recipients:
            msg["Bcc"] = ", ".join(bcc_recipients)

        msg.set_content(text_content)
        msg.add_alternative(html_content, subtype="html")

        if attachment_path and Path(attachment_path).is_file():
            path_obj = Path(attachment_path)
            content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if path_obj.suffix == ".xlsx" else "text/csv"
            maintype, subtype = content_type.split("/", 1)
            msg.add_attachment(
                path_obj.read_bytes(),
                maintype=maintype,
                subtype=subtype,
                filename=path_obj.name
            )

        if attach_md and zip_path and Path(zip_path).is_file():
            z_obj = Path(zip_path)
            msg.add_attachment(
                z_obj.read_bytes(),
                maintype="application",
                subtype="zip",
                filename=z_obj.name
            )

        send_email_smtp(msg)


def run_batch(cfg, inbox=None, verified=None, failed=None, reports=None, settle=None, attach_md=None):
    """Process a batch of incoming markdown files: auto-fix -> verify -> route -> report -> email."""
    inbox = Path(inbox or INBOX)
    verified = Path(verified or VERIFIED)
    failed = Path(failed or FAILED)
    reports = Path(reports or REPORTS)
    settle = SETTLE if settle is None else settle
    if attach_md is None:
        attach_md = os.getenv("ATTACH_MD_FILES", "true").lower() in ("true", "1", "yes")

    now = time.time()
    files = []
    for f in sorted(inbox.glob("*.md")):
        try:
            if f.is_file() and now - f.stat().st_mtime > settle:
                files.append(f)
        except OSError as e:
            print(f"Cannot inspect {f}: {e}")
    if not files:
        return 0

    results = []
    processed_md_files = []

    for f in files:
        # 1. Read raw text
        try:
            raw_text = f.read_text(encoding="utf-8")
        except Exception as e:
            r = {
                "file": f.name,
                "path": str(f.resolve()),
                "passed": False,
                "errors": 1,
                "warnings": 0,
                "fixed_count": 0,
                "total_detected": 1,
                "raw_passed": False,
                "raw_errors_count": 1,
                "raw_codes": ["E001"],
                "raw_status_str": "FAILED (1 error)",
                "fixes": [],
                "issues": [],
                "combined_issues": [{
                    "line": 1,
                    "status": "USER FIX REQUIRED",
                    "severity": "ERROR",
                    "code": "E001",
                    "message": f"Could not read file as UTF-8: {e}",
                    "impact": "Unreadable file cannot be parsed or indexed into RAG.",
                    "fix": "Ensure file is valid UTF-8 encoded text.",
                }],
            }
            dest = move(f, failed)
            r["destination"] = dest
            processed_md_files.append((dest, f.name))
            results.append(r)
            continue

        # 1b. Inspect raw pre-fix verification status
        try:
            v_raw = Verifier(cfg, f.parent)
            raw_issues = v_raw.run(raw_text)
            raw_errors = [i for i in raw_issues if i.severity == "error"]
            raw_codes = sorted(list({i.code for i in raw_errors}))
        except Exception:
            raw_errors = [1]
            raw_codes = ["E001"]

        # 2. Autonomous Auto-Fixer: Heal mechanical formatting flaws
        fixed_text, fixes = fix_markdown(raw_text, f.name)
        save_error = None
        if fixed_text != raw_text:
            try:
                f.write_text(fixed_text, encoding="utf-8", newline="\n")
            except OSError as e:
                save_error = e
                fixes = []

        # 3. Verify the fixed file with Verifier
        r = verify_file(f, cfg)
        if save_error is not None:
            r["errors"] += 1
            r["issues"].append({
                "line": 1, "severity": "error", "code": "E002",
                "message": f"Could not save auto-fixes: {save_error}",
                "impact": "The repaired document could not be saved.",
                "fix": "Resolve the file permissions and retry.",
            })

        # 4. Separate fixes, errors, and warnings for clear reporting
        fixed_issues = []
        for fix in fixes:
            impact_desc = RULE_IMPACTS.get(fix.code, DEFAULT_FIX_IMPACT)
            orig_repr = repr(fix.original) if len(fix.original) < 60 else repr(fix.original[:57] + "...")
            fixed_repr = repr(fix.fixed) if len(fix.fixed) < 60 else repr(fix.fixed[:57] + "...")
            fixed_issues.append({
                "line": fix.line,
                "status": WARNING_FIXED_STATUS if fix.rule in WARNING_REPAIR_RULES else "AGENT FIXED",
                "severity": "FIXED",
                "code": fix.code,
                "message": f"{fix.description} (Original: {orig_repr})",
                "impact": impact_desc,
                "fix": f"Auto-repaired by Agent. Changed to: {fixed_repr}",
                "original": fix.original,
                "fixed": fix.fixed,
            })

        user_issues = []
        for issue in r.get("issues", []):
            is_err = (issue.get("severity") == "error")
            user_issues.append({
                "line": issue.get("line", 1),
                "status": "USER FIX REQUIRED" if is_err else "WARNING",
                "severity": issue.get("severity", "error").upper(),
                "code": issue.get("code", ""),
                "message": issue.get("message", ""),
                "impact": issue.get("impact", ""),
                "fix": issue.get("fix", ""),
            })

        def _sort_key(item):
            line = item.get("line", 1)
            try:
                return (int(line), 0 if item.get("severity") == "FIXED" else 1)
            except (ValueError, TypeError):
                return (999999, 1)

        combined_issues = sorted(fixed_issues + user_issues, key=_sort_key)

        r["fixed_count"] = len(fixes)
        r["fixes"] = fixes
        r["total_detected"] = len(fixes) + r["errors"] + r["warnings"]
        r["combined_issues"] = combined_issues

        # Warning repairs can pass automatically when the original had no errors.
        repairs_need_review = bool(fixes) and (
            bool(raw_errors) or any(fix.rule not in WARNING_REPAIR_RULES for fix in fixes)
        )
        r["passed"] = r["errors"] == 0 and not repairs_need_review

        # Report the original issues independently of the routing decision.
        if len(raw_errors) > 0:
            raw_passed = False
            raw_status_str = f"FAILED ({len(raw_errors)} errors)"
        elif repairs_need_review:
            raw_passed = False
            raw_status_str = f"FAILED ({len(fixes)} auto-fixed)"
        elif any(issue.severity == "warning" for issue in raw_issues):
            raw_passed = True
            raw_status_str = "PASSED (Warnings)"
        else:
            raw_passed = True
            raw_status_str = "PASSED (Clean)"

        r["raw_passed"] = raw_passed
        r["raw_errors_count"] = len(raw_errors)
        r["raw_codes"] = raw_codes
        r["raw_status_str"] = raw_status_str

        # 5. Route file to verified/ or failed/
        try:
            dest = move(f, verified if r["passed"] else failed)
            r["destination"] = dest
            processed_md_files.append((dest, f.name))
        except OSError as e:
            r["passed"] = False
            r["errors"] += 1
            r["combined_issues"].append({
                "line": 1,
                "status": "USER FIX REQUIRED",
                "code": "E002",
                "severity": "ERROR",
                "message": f"Could not move document to output folder: {e}",
                "impact": "Verification result was not delivered to expected folder.",
                "fix": "Resolve folder or file permissions and run again.",
            })
            dest = f
            r["destination"] = dest
            processed_md_files.append((dest, f.name))

        # If document has remaining user errors, write .report.txt beside it in failed/
        if not r["passed"]:
            failed.mkdir(parents=True, exist_ok=True)
            report_path = _unique_path(failed / f"{dest.stem}.report.txt")
            report_path.write_text(to_detailed_text(r), encoding="utf-8")

        print(to_detailed_text(r))
        results.append(r)

    # 6. Reporting and Emailing at the end of the batch
    reports.mkdir(parents=True, exist_ok=True)
    stamp_file = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    display_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # Save JSON report
    json_results = []
    for r in results:
        jr = dict(r)
        jr["destination"] = str(jr.get("destination", ""))
        jr["fixes"] = [asdict(fx) for fx in jr.get("fixes", [])]
        json_results.append(jr)
    (reports / f"report_{stamp_file}.json").write_text(json.dumps(json_results, indent=2), encoding="utf-8")

    # Save Excel report
    excel_path = generate_excel_report(results, reports, display_time)

    # Determine which markdown files need to be zipped and sent:
    # - If all files passed cleanly without any agent fixes -> no zip file is created or sent.
    # - If any file failed verification OR had agent fixes applied ("consider agent fix in failed files list"),
    #   zip only those files and attach the archive.
    files_to_zip = []
    if attach_md:
        for r in results:
            is_failed = not r.get("passed", False)
            is_agent_fixed = r.get("fixed_count", 0) > 0
            if is_failed or is_agent_fixed:
                dest = r.get("destination")
                if dest:
                    files_to_zip.append((dest, r.get("file", Path(dest).name)))

    zip_path = None
    if files_to_zip:
        zip_name = f"Markdown_Files_{stamp_file}.zip"
        zip_path = _unique_path(reports / zip_name)
        seen_arcnames = set()
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for p, orig_name in files_to_zip:
                p_obj = Path(p)
                if p_obj.is_file():
                    arcname = orig_name or p_obj.name
                    if arcname in seen_arcnames:
                        arcname = p_obj.name
                    seen_arcnames.add(arcname)
                    zf.write(p_obj, arcname=arcname)

    # Save HTML report
    attached_md_names = [orig_name for _, orig_name in files_to_zip] if zip_path else []
    (reports / f"report_{stamp_file}.html").write_text(
        render_html(results, excel_path.name, display_time, attached_md_names, zip_filename=zip_path.name if zip_path else None),
        encoding="utf-8"
    )

    # Dispatch email notification
    try:
        send_email(
            results,
            attachment_path=excel_path,
            processed_at=display_time,
            attach_md=attach_md,
            zip_path=zip_path,
            md_names=attached_md_names
        )
        if attach_md and zip_path:
            zip_desc = f" and single zip archive ({zip_path.name} with {len(attached_md_names)} failed/agent-fixed MD files)."
        elif not attach_md:
            zip_desc = " (MD files attachment disabled)."
        else:
            zip_desc = " (No Markdown ZIP attachment required)."
        print(f"Email sent successfully with Excel report ({excel_path.name})" + zip_desc)
    except Exception as e:
        print(f"Email failed: {e}")

    return len(files)


def test_email():
    """Send a diagnostic test email to verify email configuration (Microsoft Graph API or SMTP relay)."""
    provider = get_mail_provider()
    to = os.getenv("MAIL_TO")
    cc = os.getenv("MAIL_CC")
    bcc = os.getenv("MAIL_BCC")

    if not provider:
        print("ERROR: No email provider configured in .env or environment.")
        print("\nTo configure Microsoft Graph API (Modern Enterprise M365 Auth, No SMTP Subscription Needed):")
        print("  MAIL_PROVIDER=graph")
        print("  AZURE_TENANT_ID=<your-directory-tenant-id-guid>")
        print("  AZURE_CLIENT_ID=<your-application-client-id-guid>")
        print("  AZURE_CLIENT_SECRET=<your-client-secret-value>")
        print("  MAIL_FROM=user@yourdomain.com")
        print("  MAIL_TO=recipient@yourdomain.com")
        print("\nOr to configure legacy SMTP relay:")
        print("  MAIL_PROVIDER=smtp")
        print("  SMTP_HOST=smtp.gmail.com (or your company relay)")
        print("  SMTP_PORT=587")
        print("  SMTP_USER=user@domain.com")
        print("  SMTP_PASS=password")
        print("  MAIL_TO=recipient@domain.com")
        return 1

    if not to:
        print("ERROR: MAIL_TO must be configured in .env or environment.")
        return 1

    if provider == "graph":
        tenant = os.getenv("AZURE_TENANT_ID")
        client_id = os.getenv("AZURE_CLIENT_ID")
        sender = os.getenv("MAIL_FROM") or os.getenv("SMTP_USER")
        print(f"Provider:      Microsoft Graph REST API (OAuth 2.0 Modern Auth)")
        print(f"Tenant ID:     {tenant}")
        print(f"Client ID:     {client_id}")
        print(f"Sender (From): {sender}")
    else:
        host = os.getenv("SMTP_HOST")
        user = os.getenv("SMTP_USER")
        security = os.getenv("SMTP_SECURITY", "starttls")
        port = os.getenv("SMTP_PORT", "465" if security == "ssl" else "587")
        print(f"Provider:      Legacy SMTP Relay")
        print(f"Host:          {host}:{port} (security={security}, user={user or 'none'})")
        print(f"Sender (From): {os.getenv('MAIL_FROM', user or 'md-verifier@localhost')}")

    print(f"To:            {to}")
    if cc:
        print(f"Cc:            {cc}")
    if bcc:
        print(f"Bcc:           {bcc}")

    mock_results = [{
        "file": "test_connection.md",
        "raw_passed": False,
        "raw_status_str": "FAILED (1 error)",
        "passed": True,
        "errors": 0,
        "warnings": 0,
        "fixed_count": 1,
        "total_detected": 1,
        "fixes": [],
        "issues": [],
        "combined_issues": [{
            "line": 1,
            "status": "AGENT FIXED",
            "severity": "FIXED",
            "code": "E072",
            "message": "Auto-converted raw <u> tag to markdown bold.",
            "impact": "Raw HTML tags degrade embedding fidelity and confuse markdown chunkers.",
            "fix": "Auto-repaired by Agent. Changed to: '**Text**'",
        }]
    }]
    try:
        display_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        test_excel = generate_excel_report(mock_results, REPORTS, display_time)
        send_email(mock_results, test_excel, display_time, attach_md=False, zip_path=None)
        print(f"SUCCESS: Test email with attachment ({test_excel.name}) sent successfully via {provider.upper()} to: {to}")
        return 0
    except Exception as e:
        print(f"ERROR: Email delivery failed via {provider.upper()}: {type(e).__name__}: {e}")
        return 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="MarkShield Folder Agent: Auto-fix, verify, route, and report.")
    ap.add_argument("--once", action="store_true", help="Process pending files in inbox once and exit")
    ap.add_argument("--test-email", action="store_true", help="Send a test report email to verify email credentials (Graph or SMTP) and exit")
    ap.add_argument("--attach-md", dest="attach_md", action="store_true", default=None,
                    help="Attach processed Markdown files to the notification email")
    ap.add_argument("--no-attach-md", dest="attach_md", action="store_false",
                    help="Do not attach Markdown files to the notification email")
    ap.add_argument("--env", default=None, help="Path to custom .env file")
    ap.add_argument("--rules", default=str(BASE / "rules.yaml"))
    ap.add_argument("--inbox", default=str(INBOX))
    ap.add_argument("--verified", default=str(VERIFIED))
    ap.add_argument("--failed", default=str(FAILED))
    ap.add_argument("--reports", default=str(REPORTS))
    ap.add_argument("--poll", type=int, default=POLL, help="Polling interval in seconds")
    ap.add_argument("--settle", type=int, default=SETTLE,
                    help="Ignore files modified within this many seconds")
    a = ap.parse_args(argv)

    if a.env:
        load_dotenv(a.env)

    if a.test_email:
        return test_email()
    try:
        cfg = load_rules(a.rules)
    except (OSError, KeyError, ValueError, yaml.YAMLError) as e:
        ap.error(str(e))

    inbox = Path(a.inbox)
    verified = Path(a.verified)
    failed = Path(a.failed)
    reports = Path(a.reports)
    inbox.mkdir(parents=True, exist_ok=True)

    if a.once:
        run_batch(cfg, inbox, verified, failed, reports, a.settle, attach_md=a.attach_md)
        return 0

    print(f"Watching {inbox} every {a.poll}s ...")
    try:
        while True:
            run_batch(cfg, inbox, verified, failed, reports, a.settle, attach_md=a.attach_md)
            time.sleep(a.poll)
    except KeyboardInterrupt:
        print("Stopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
