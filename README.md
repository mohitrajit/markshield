# MarkShield: Markdown Quality Gate & RAG Verification Agent

An autonomous, deterministic quality gate for technical Markdown files destined for enterprise Retrieval-Augmented Generation (RAG) knowledge bases (e.g., RAGFlow, LangChain, LlamaIndex).

It validates structure, optional YAML front matter, heading outlines, code fences, Mermaid diagrams and flowcharts, tables, multimedia links, YouTube timestamps, and secret hygiene before documents are uploaded to vector indices.

> **Full Use Case Catalog:** For the complete register of all 65 implemented validation rules and chunking patterns, see [`docs/RAG_VALIDATION_USE_CASES.md`](docs/RAG_VALIDATION_USE_CASES.md).

---

## 1. System Architecture & Ingestion Flow

```text
+-------------------------------------------------------------------------+
|                             INBOX DIRECTORY                             |
|          (Incoming .md files and local referenced images/diagrams)      |
+------------------------------------+------------------------------------+
                                     |
                                     v
+------------------------------------+------------------------------------+
|                    AUTONOMOUS DAEMON (agent.py)                         |
|  1. Settle Buffer Check (Wait 5s post-write to prevent race conditions) |
|  2. Dynamic Template Learning & Rules Ingestion (rules.yaml)            |
+------------------------------------+------------------------------------+
                                     |
                                     v
+------------------------------------+------------------------------------+
|               AUTONOMOUS AUTO-FIXER (fixer.py)                          |
|  - 12 Mechanical Format Healers (HTML <u> tags, FAQ prefixes, step      |
|    headings, video timestamp links, bare code fences, YAML lists)       |
|  - Auto-repairs syntax flaws prior to verification                      |
+------------------------------------+------------------------------------+
                                     |
                                     v
+------------------------------------+------------------------------------+
|                  VERIFIER CORE ENGINE (verifier.py)                     |
|  - 10-Pass Structural, Syntactic & Security Inspection                 |
|  - Front-matter schema, heading trees, tables, code, links, YouTube     |
+------------------------------------+------------------------------------+
                                     |
                  +------------------+------------------+
                  |                                     |
         [ALL CHECKS PASSED]                   [ERRORS DETECTED]
                  |                                     |
                  v                                     v
+-----------------+---------------+   +-----------------+-----------------+
|        VERIFIED/ STORAGE        |   |         FAILED/ STORAGE         |
|  - Auto-repaired file moved     |   |  - Repaired file quarantined      |
|  - Local image assets copied    |   |  - Local assets copied            |
|  - Ready for RAGFlow Ingestion  |   |  - Standalone .report.txt emitted |
+-----------------+---------------+   +-----------------+-----------------+
                  |                                     |
                  +------------------+------------------+
                                     |
                                     v
+------------------------------------+------------------------------------+
|                       REPORTING & NOTIFICATION                          |
|  - OpenPyXL Multi-Tab Excel (.xlsx): Master Summary (Fixed / User Action)|
|    + Dedicated Document Tabs (AGENT FIXED vs USER FIX REQUIRED)          |
|  - Clean HTML Executive Dashboard with 4 Metric Badges                  |
|  - SMTP Enterprise Email Dispatch (Sends Excel + Optional .md Attachments|
+-------------------------------------------------------------------------+
```

### Directory Topology
- **`inbox/`**: Staging directory for incoming Markdown documents and their local image assets.
- **`verified/`**: Production storage. Contains only documents that passed validation with **0 errors**.
- **`failed/`**: Quarantine folder. Holds failed documents alongside a companion `<filename>.report.txt` error log.
- **`reports/`**: Audit archive containing JSON batch reports, HTML dashboards, and multi-tab `.xlsx` spreadsheets.

---

## 2. Quick Start

### Installation
Requires Python 3.10+ (tested on Python 3.13 Windows 64-bit).

```powershell
python -m pip install -r requirements.txt
```

*Required packages: `PyYAML>=6.0`, `openpyxl>=3.0.0`.*

### Core Execution Commands

```powershell
# 1. Validate a single document via CLI (exit code 0 = pass, 1 = fail)
python verifier.py path/to/document.md

# 2. Validate with JSON machine output
python verifier.py path/to/document.md --json

# 3. Process all settled inbox files once and exit
python agent.py --once --settle 0

# 4. Start 24/7 background folder watcher (polls every 30s)
python agent.py

# 5. Diagnostic SMTP test: verify credentials, send email, and attach test Excel
python agent.py --test-email

# 6. Execute mutation regression test suite (verifies 51 rule breakages)
python test_mutations.py
```

---

## 3. Dynamic Template Learning & Rules Architecture

The verifier does not hardcode document structures. Instead, it **dynamically learns** the expected schema from the golden master template (`RAG-SAMPLE-MASTER-TEMPLATE.md`):

1. **Front-Matter Introspection**: Discovers required keys and classifies their types:
   - `str`, `int`, `date`, `list`, or `records` (list of dictionaries with consistent keys).
2. **Canonical Section Sequencing**: Records the exact sequence of Level 2 (`##`) headings.
3. **YAML Configuration Overlay (`rules.yaml`)**:
   - `field_overrides`: Adds regex patterns, enumerations, min/max item limits.
   - `optional_keys`: Declares permitted extra keys (e.g. `ekg_config_version`) to prevent false alarms.
   - `section_types`: Maps titles to section roles via case-insensitive regexes (`procedure`, `troubleshooting`, `faq`, `diagrams`).
   - `legacy`: Flags deprecated structures for cleanup (`E066`, `E067`, `E068`, `E014`).

---

## 4. Master Error Codes Catalog (E001 - E099)

Every reported issue includes the exact source line number, severity (`ERROR` or `WARNING`), description, RAG pipeline impact, and actionable fix:

| Code Range | Category | Key Inspection Areas |
|:---|:---|:---|
| **E001 - E002** | Encoding & I/O | UTF-8 Byte Order Mark (BOM) detection; file read/route permissions. |
| **E010 - E019** | Metadata | YAML syntax, missing/duplicate keys, data types, date formatting, title mismatch (`title` vs `# H1`), and unreplaced template placeholders (`VIDEO_ID`). |
| **E020 - E029** | Structure | Missing mandatory sections (Overview), heading hierarchy (H1-H5), strict numbering (`## N. Title`), subheadings (`2.1`, `11.1.1`), and canonical section ordering. |
| **E030 - E033** | Code Fences | Unclosed fences, mandatory language tags (` ```sql `), empty blocks, and blank line padding. |
| **E040 - E043** | Tables | Malformed separator rows (`|---|`), mismatched column counts across rows, and missing blank line margins. |
| **E050 - E058** | Links & Images | Missing local images, base64 bloat, missing alt text, empty URLs, unencoded spaces, vague text (`click here`), and broken internal anchors. |
| **E060 - E068** | Source & Context | Source file consistency, legacy context lines (`**Doc ID:**`), and obsolete H1 header blocks. |
| **E070 - E079** | Quality & Security | Hardcoded secrets/API keys (`E074`), prompt injection / jailbreak detection (`E078`), malicious scripts / dangerous URIs / event handlers (`E079`), raw HTML tags, escaped markdown backslashes, tabs, oversized chunks (>2500 chars), and final newline. |
| **E080 - E086** | Procedures & Video | Missing procedure goals/results, step sequences (`Step N - Title`), YouTube timestamp syntax, MM:SS to seconds arithmetic (`E083`), and video ID consistency. |
| **E090 - E098** | Semantic Features | Troubleshooting triads (`Symptom`/`Cause`/`Fix`), FAQ syntax (`Q: ...?` / `A:`), Mermaid diagram syntax, diagram text descriptions (`E094`), callout labels (`E095`), and chapter index tables (`E098`). |
| **E099** | Engine | Unhandled verifier parser exceptions. |

*The batch agent routes documents with advisory warnings to `verified/` and marks them **Needs Review** in orange. Documents without remaining issues show **Completed** in green. The standalone verifier can enforce warnings with `fail_on_warnings: true` in `rules.yaml`.*

---

## 5. Enterprise Reporting & Email Configuration

### Autonomous Self-Healing Engine (`fixer.py`)
Before routing, MarkShield applies an autonomous, deterministic repair pass across 16 distinct error patterns (`UC-FIX-01` through `UC-FIX-16`):
- **YAML Front-Matter Healing**: Auto-inserts missing opening `---` on line 1 (`E010`), fixes missing colon spacing (`audience:[...]`), converts string values to YAML lists, strips tabs, and deduplicates repeated keys.
- **FAQ & Troubleshooting Auto-Healing**: Injects missing `## N. Frequently Asked Questions` headings before stray `### Q:` blocks (`E091`), normalizes `### Q1:` $\to$ `### Q:`, re-formats imperative code query headings, injects `**A:**` lead-in lines for tables/code, and auto-prepends `- ` bullets to `**Symptom:**`, `**Cause:**`, and `**Fix:**` (`E090`).
- **Legacy Section Pruning**: Removes deprecated sections (`## Key takeaways`) per `rules.yaml` (`E068`). Note: `## Version History` is preserved for historical reference per user requirement.
- **Step Heading & Video Link Healing**: Auto-normalizes step headings (`Step N — Title` / `Step 2  Title` $\to$ `Step N - Title`) and video timestamp links missing hyphens or `&t=` tags.
- **Formatting Normalization**: Injects missing blank lines around headings, code fences, and tables; adds language tags (`text`) to untagged fences; strips UTF-8 BOMs; and auto-quotes special YAML strings.

### Flexible Procedure, Sub-Numbering & URL Rules
- **Procedures (`E080` / `E081`)**: Accepts both `### Step N - Title` and numbered `### N. Title` headings; missing `**Goal:**` / `**Expected result:**` emit non-blocking `WARNING`s; excludes SQL `Stored Procedure` reference sections via negative lookbehind in `rules.yaml`.
- **Sub-Numbering (`E026`)**: Supports `#### 1.1` / `#### 1.2` sub-headings directly under `### 1. Title` or `### Step 1 - Title`.
- **Multi-Line FAQ Answers (`E091`)**: Supports both inline `**A:** text` and `**A:**` followed by bullet lists/paragraphs.
- **References & Actionable Reports**: Supports both `http://` and `https://` URLs in `references.url` (`rules.yaml`), and provides plain-English, value-specific fix instructions in Excel/HTML/text reports (`E013`, `E016`, `E023`).

### Security Threat Detection & Isolated Alerts (E078 & E079)
- **Prompt Injection & Jailbreak Defense (`E078`)**: Detects and halts instruction overrides, DAN personas, system prompt leakage attacks, and special LLM delimiter tokens (`<|im_start|>`, `[INST]`, `<<SYS>>`).
- **Malicious Script & Executable Vector Defense (`E079`)**: Prohibits raw `<script>` tags, dangerous URI schemes (`javascript:`, `vbscript:`, `data:text/html`), active HTML event handlers (`onerror=`, `onload=`, `onclick=`), and unauthorized embedding tags (`<iframe>`, `<object>`, `<embed>`).
- **Isolated Email Security Alerts**: Whenever security violations occur, notification emails prominently feature a dedicated **Security Alert** callout box, plain-text alert block, and `[MarkShield 🚨 SECURITY ALERT]` subject tagging, isolating the detected vectors. Security violations are strictly marked `USER FIX REQUIRED` (never auto-fixed).

### Multi-Tab Excel Workbook (`openpyxl`)
Every batch run generates a formatted `.xlsx` workbook in `reports/` and attaches it to the notification email:
- **`Summary` Tab**: Executive dashboard with document names, color-coded post-fix status badges, pre-fix audit status (`Original Status (Pre-Fix)` formatted concisely as `FAILED (N errors)`), error/warning/fixed tallies, action category (`ALL CLEAR` vs `USER ACTION REQUIRED`), pointers to document sheet tabs, and human-readable timestamps (`YYYY-MM-DD HH:MM:SS`).
- **Dedicated Document Tabs**: Each processed document receives an isolated worksheet tab named safely via `_safe_sheet_title()` (clamped to 31 chars, illegal characters sanitized, duplicate stems resolved). Features an **Issue Resolution** classification column clearly distinguishing `AGENT FIXED` (resolved automatically) from `USER FIX REQUIRED` (needs author intervention), with line numbers, error codes, and descriptions.

### Clean HTML Email Dashboard & Selective Zip Archive
- **Lightweight Email Body**: Displays executive metrics cards, summary tables, isolated security alert callouts, and clear status callouts without cluttering email clients.
- **Selective Zip Archive Packaging**: When `ATTACH_MD_FILES=true`, archives are generated selectively: clean batches with 0 errors attach only the `.xlsx` report. Only documents requiring author updates or containing auto-repairs are packaged into `Markdown_Files_<timestamp>.zip`.
- **Agent Fix Lifecycle & Author Review**: Documents with only safe warning repairs can go to `verified/` after revalidation. These repairs cover final newlines, heading and top-level code-fence spacing, leading tabs in Markdown, and standalone unordered list markers. Errors and other repairs go to `failed/` for review. Remaining warnings appear in the report for the author.

### Enterprise Email Architecture: Modern Microsoft Graph API & Legacy SMTP

#### Architectural Evolution: From SMTP Relay to Microsoft Graph API
- **Earlier Architecture (Legacy SMTP Relay)**: In initial releases, MarkShield relied exclusively on standard SMTP relay via `smtplib` (e.g. Gmail App Passwords, local relays, or Microsoft 365 SMTP AUTH on port 587). However, modern enterprise Microsoft 365 tenancies increasingly enforce strict Security Defaults that disable basic authentication and block SMTP client submissions (`535 5.7.139 Authentication unsuccessful, SmtpClientAuthentication disabled for Tenant`).
- **Upgraded Architecture (Microsoft Graph REST API)**: MarkShield has been upgraded with a dual-engine email dispatcher. It natively supports **Microsoft Graph REST API (v1.0)** via OAuth 2.0 Client Credentials Grant (`POST /v1.0/users/{sender}/sendMail`), allowing automated 24/7 background email delivery directly through Microsoft Entra ID (Azure AD).
- **Zero New Dependencies**: The Graph API engine utilizes Python's built-in `urllib.request` and `base64` modules, eliminating the need for bulky external Azure SDKs or MSAL packages.
- **Backward Compatibility**: The legacy SMTP relay engine remains fully supported and preserved. The agent automatically detects which provider is configured via `MAIL_PROVIDER` in `.env`.

#### Microsoft Entra ID (Azure Portal) Setup Guide
To enable Microsoft Graph email dispatch for your corporate Microsoft 365 tenant, have your Microsoft 365 / Azure administrator perform the following steps:

1. **Register Application**:
   - Go to [Microsoft Entra admin center](https://entra.microsoft.com/) $\to$ **Identity** $\to$ **Applications** $\to$ **App registrations** $\to$ **New registration**.
   - Name: `MarkShield-Quality-Gate-Agent`.
   - Supported account types: *Accounts in this organizational directory only (Single tenant)*.
   - Click **Register**. Note down the **Application (client) ID** and **Directory (tenant) ID**.
2. **Configure API Permissions**:
   - In the registered app, select **API permissions** $\to$ **Add a permission** $\to$ **Microsoft Graph** $\to$ **Application permissions**.
   - Search for and check `Mail.Send`.
   - Click **Add permissions**.
   - Select **Grant admin consent for [Organization]** and confirm.
3. **Generate Client Secret**:
   - Navigate to **Certificates & secrets** $\to$ **Client secrets** $\to$ **New client secret**.
   - Description: `MarkShield-Daemon-Secret` (set desired expiration, e.g. 180 or 365 days).
   - Copy the secret **Value** immediately (this value will only be displayed once).
4. *(Optional Best Practice)* **Restrict Mailbox Access**:
   - By default, `Mail.Send` application permission allows sending from tenant mailboxes. To scope the application so it can only send from a designated notification address (e.g., `mohit.raj@radiantglobaltech.com`), the Exchange administrator can run:
     ```powershell
     New-ApplicationAccessPolicy -AppId "<AZURE_CLIENT_ID>" -PolicyScopeGroupId "MarkShieldSenders@radiantglobaltech.com" -AccessRight RestrictAccess -Description "Limit MarkShield agent to designated sender mailbox."
     ```

#### Environment Configuration (`.env`)

##### Option 1: Microsoft Graph API (Modern Enterprise Auth — Recommended)
```ini
MAIL_PROVIDER=graph
AZURE_TENANT_ID=00000000-0000-0000-0000-000000000000
AZURE_CLIENT_ID=00000000-0000-0000-0000-000000000000
AZURE_CLIENT_SECRET=your_azure_client_secret_value
MAIL_FROM=mohit.raj@radiantglobaltech.com
MAIL_TO=mohit.raj@radiantglobaltech.com
MAIL_CC=engineering-leads@radiantglobaltech.com
MAIL_BCC=rag-audit-archive@radiantglobaltech.com
ATTACH_MD_FILES=true
```

##### Option 2: Legacy SMTP Relay (Preserved for Gmail / On-Premises Relays)
```ini
MAIL_PROVIDER=smtp
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_SECURITY=starttls
SMTP_USER=mohitrajsingh2601@gmail.com
SMTP_PASS=xxxx xxxx xxxx xxxx          # 16-character Google App Password
MAIL_FROM=mohitrajsingh2601@gmail.com
MAIL_TO=mohit.raj@radiantglobaltech.com
ATTACH_MD_FILES=true
```

##### Operational Parameters (Common to Both Providers)
```ini
POLL_SECONDS=30
SETTLE_SECONDS=5
INBOX=inbox
VERIFIED=verified
FAILED=failed
REPORTS=reports
```

*Diagnostic Verification: Execute `python agent.py --test-email` anytime to test connectivity, authentication, and attachment delivery across your configured provider (Graph or SMTP).*

---

## 6. Testing & Quality Assurance

### Mutation Testing (`test_mutations.py`)
Rather than relying on basic happy-path assertions, the verification suite uses **Mutation Testing**:
- It loads `RAG-SAMPLE-MASTER-TEMPLATE.md` and programmatically introduces 51 deliberate syntactic, structural, metadata, and security defects (including prompt injections, DAN mode, raw script tags, javascript URIs, and event handlers).
- It verifies that the verifier catches **every single defect** with the exact expected error code and line number.

Run the test suite anytime code or rules are modified:
```powershell
python test_mutations.py
# Expected output: 51 mutations, 0 problems [VERDICT: PASS]
```

---

## 7. Operational Maintenance Guide

### How to Update Rules or Template
1. **To change the document contract**: Edit `RAG-SAMPLE-MASTER-TEMPLATE.md`. The verifier automatically updates its learned expectations on the next run.
2. **To adjust strictness or patterns**: Edit `rules.yaml` (e.g. adjust `doc_id` regex, add `optional_keys`, or modify allowed HTML tags).
3. **To verify changes**: Run `python test_mutations.py`. If you altered golden template structures, update `test_mutations.py` to match the new baseline strings.
4. **To update documentation**: Run `python build_full_suite.py` to regenerate `RAG_Markdown_Document_Verification_Agent_Booklet.docx` and `python build_onenote_docs.py` to regenerate the OneNote exports.

---

## 8. Strategic Roadmap

- **Phase 2 (Ingestion Hook)**: Direct API hook to upload verified documents into RAGFlow datasets immediately upon passing.
- **Phase 3 (Self-Healing Auto-Fixer)**: **[COMPLETED]** Autonomous repair engine (`fixer.py`) with 14 deterministic recovery routines (`UC-FIX-01` through `UC-FIX-14`), including FAQ question/code/table normalization and legacy section pruning.
- **Phase 4 (Semantic Quality Reviewer)**: Optional LLM evaluation stage to verify title-content coherence, procedure expected results, and QA answerability.
- **Phase 5 (Centralized Telemetry)**: Web dashboard displaying batch trends, common failure codes, and ingestion health metrics.

---

## 9. Source-of-Truth Architecture

The following matrix defines which files serve as the authoritative source of truth for each subsystem, and which documentation chapters depend on them:

| Authoritative File | Subsystem / Responsibility | Dependent Documentation Chapters |
|:---|:---|:---|
| **`verifier.py`** | 10-Pass Deterministic Verification Engine, Error Catalog (E001-E099), Regex Scanners | Chapter 1, Chapter 3, Chapter 5, Chapter 12 (Appendix) |
| **`fixer.py`** | Autonomous Self-Healing Engine (14 Repair Passes, FAQ Transformers, Legacy Section Pruner) | Chapter 2, Chapter 4, Chapter 5 |
| **`agent.py`** | Autonomous Daemon, File Routing (`verified/`/`failed/`), Multi-Tab Excel Generator, Zip Bundler, Dual Email Engine (Microsoft Graph REST API & SMTP Relay) | Chapter 2, Chapter 4, Chapter 5, Chapter 8 |
| **`rules.yaml`** | Declarative Schema Constraints (`field_overrides`, `optional_keys`, `section_types`, `legacy`) | Chapter 3, Chapter 5, Chapter 12 (Appendix) |
| **`RAG-SAMPLE-MASTER-TEMPLATE.md`** | Golden Master Contract; Authoritative Markdown Patterns Learned at Runtime | Chapter 1, Chapter 3, Chapter 5 |
| **`test_mutations.py`** | 46-Mutation Regression Test Suite; Proof of Validator Sensitivity | Chapter 6, Chapter 7, Chapter 9 |
| **`.env` / `.env.example`** | Environment Variables & Secrets Configuration (SMTP Relay, Polling Frequencies) | Chapter 8, Chapter 12 (Appendix) |
| **`docs/`** | Generated Technical Documentation Record (Word Booklet, OneNote, Open Questions) | Complete Project Documentation Package |

---

## 10. Maintenance Guide: How to Update Documentation

When changes occur in the project, follow this exact procedure to update the codebase and synchronize the documentation records:

| Change Type | Primary Files to Edit | Documentation Sections to Refresh | Verification Step |
|:---|:---|:---|:---|
| **Dependency Added or Upgraded** | `requirements.txt` | README.md Section 2, Chapter 8 Section 8.1 | Run `python -m pip install -r requirements.txt` and verify imports. |
| **New Verification Rule or Code Added** | `verifier.py`, `rules.yaml` | README.md Section 4, Chapter 4 & Chapter 12 | Add corresponding mutation in `test_mutations.py` and run test suite. |
| **Master Template Structure Changed** | `RAG-SAMPLE-MASTER-TEMPLATE.md` | README.md Section 3, Chapter 3 & Chapter 5 | Re-align baseline strings in `test_mutations.py` and run `python test_mutations.py`. |
| **Config or Environment Variable Added** | `rules.yaml`, `.env.example`, `agent.py` | README.md Section 5, Chapter 8 & Chapter 12 | Test with `python agent.py --once --settle 0`. |
| **Deployment Mode or CLI Flags Changed** | `agent.py` | README.md Section 2, Chapter 8 Section 8.4 | Execute CLI commands with new flags and inspect output. |
| **Problem Solved / Bug Fixed** | `verifier.py` or `agent.py` | README.md CHANGELOG, Chapter 7 Problem-Solution Matrix | Record root cause, fix, and outcome in Chapter 7 and CHANGELOG. |
| **Production Metrics Measured** | `docs/OPEN_QUESTIONS.md` | Chapter 9 Section 9.3, `docs/OPEN_QUESTIONS.md` | Replace `[ADD METRIC]` with measured values in Word and OneNote docs. |

To regenerate all Word and OneNote documentation records after making changes:
```powershell
python docs/generate_all.py
```

---

## 11. Project Changelog

### [2.3.0] - 2026-11-23
- **Prompt Injection & Jailbreak Defense (`E078`):** Added deterministic regex detection across all lines (including within code fences) to catch instruction overrides, DAN personas, system prompt leakage attacks, and special tokens (`<|im_start|>`, `[INST]`, `<<SYS>>`).
- **Malicious Executable Script Defense (`E079`):** Added detection for raw `<script>` tags, dangerous URI schemes (`javascript:`, `vbscript:`, `data:text/html`), active HTML event handlers (`onerror=`, `onload=`, `onclick=`), and unauthorized embedding tags (`<iframe>`, `<object>`, `<embed>`).
- **Isolated Email Security Alerts:** Integrated prominent security alert callout boxes in HTML/plain-text emails and `[MarkShield 🚨 SECURITY ALERT]` subject tags when security violations occur.
- **Selective Zip Archiving:** Only files requiring author updates or containing auto-repairs are packaged into the zip archive; 100% clean passes send only the `.xlsx` audit workbook.
- **Excel Summary Status Simplification:** Simplified the pre-fix status string in the Summary sheet to clean `FAILED (N errors)` format.
- **Version History Preservation:** Preserved `## Version History` sections per author requirement, exempting them from legacy section deletion rules (`E068`).
- **Trailing Newline Bug Fix (`E077`):** Fixed bug where trailing newlines were repeatedly detected and re-added by tracking the original file ending.
- **Auto-Fixer Enhancements:** Extended `_fix_step_headings` to handle double-space separators (`Step 2  Title`) and `_fix_video_links` to handle missing hyphens and auto-calculate `&t=SECONDSs`.
- **Exempted 00:00 Video Timestamps:** Allowed `00:00` video timestamp links without mandatory `&t=` parameter in `verifier.py`.
- **Expanded Mutation Regression Suite:** Expanded `test_mutations.py` to 51 mutations (100% passing).

### [2.2.0] - 2026-11-18
- **Autonomous Auto-Fixer Module (`fixer.py`):**
  - Built self-healing engine implementing 14 mechanical repair rules:
    - Raw HTML `<u>` tags to Markdown bold.
    - FAQ Q&A normalization: Prepends `Q: `, appends `?`, and transforms imperative code tasks (`### Retrieve Total Salaries...`) into questions (`### Q: How do I retrieve total salaries...?`).
    - FAQ Table & Code Answer lead-in injection: Injects `**A:** The comparison is summarized below:` before tables and `**A:** Use the following query:` before code blocks.
    - Legacy section cleanup: Automatically removes eliminated sections (`## Version history`, `## Key takeaways`) and their tables.
    - Step heading delimiters (`Step N - Title`), video timestamp link normalization, bare code fence language tagging, YAML string-to-list conversions, and blank line padding.
  - Automatically heals 100% of formatting errors in clean documents (`Glossary.md`, `RAIN-O9-INT-3-0002.md`, `RAIN-09-INT-SQLSERVER-AV-0003.md`) and slashes errors in complex documents.
- **Categorized Multi-Tab Excel Workbook:**
  - **Sheet 1 (Summary):** Added `Original Status (Pre-Fix)` (showing pre-repair failure state, error count, and rule codes), `Final Status`, `Fixed (Agent Fixed)`, and `Need Update (User Action)` columns with color-coded fills.
  - **Per-Document Sheets:** Categorized rows into `AGENT FIXED` (green), `USER FIX REQUIRED` (red), and `WARNING` (yellow), showing line numbers, rule codes, RAG impacts, and auto-repair resolutions.
- **Master Template Reference (`RAG-SAMPLE-MASTER-TEMPLATE.md`):**
  - Updated `## 12. Frequently Asked Questions` with canonical examples for all FAQ types: Text answers, Table answers with lead-in lines, and Code query answers with lead-in lines.
  - Added RAG FAQ authoring rules callout box and updated the checklist.
- **Email Notification & Markdown Attachments:**
  - Sent notification emails automatically **after** all batch processing, auto-repair, and file routing completes.
  - Added toggleable `ATTACH_MD_FILES` setting (`.env` and `--attach-md`/`--no-attach-md` CLI flags) to attach all processed `.md` files alongside the `.xlsx` report.

### [2.1.0] - 2026-11-17
- **Branding & Repository Creation:** Established GitHub repository as **MarkShield** (`mohitrajit/markshield`).
- **Shift to RAG Syntax & Pattern Quality Gate:**
  - Front matter (page properties) is now optional by default (`front_matter_required: false`), while retaining strict syntax, enum, and typing checks whenever present.
  - Documents are no longer restricted to rigid master-template section names or fixed section sequences, enabling general technical Markdown documentation to be verified for RAG ingestion.
- **Enhanced Flowchart & Diagram Checks:**
  - Strict Mermaid syntax validation (type declaration, direction requirement for flowcharts/graphs, bracket balancing, and valid arrow connectors).
  - Enforced `**Text description:**` below Mermaid and ASCII diagram blocks so vector retrieval engines can index visual architectures.
- **Added Comprehensive Use Case Catalog:**
  - Created [`docs/RAG_VALIDATION_USE_CASES.md`](docs/RAG_VALIDATION_USE_CASES.md) cataloging all 65 implemented structural, syntactic, and security rules across 11 functional categories.
- **Cleaned Runtime Memory:**
  - Emptied `verified/`, `failed/`, and `reports/` directories for a clean operational state.

### [2.0.0] - 2026-11-13
- **Added:** Full technical documentation suite under `docs/`:
  - `docs/Md_Validator_Documentation.docx` (12 chapters, Arial 11pt, real TOC field, styled tables).
  - `docs/onenote/` (Chapters 01 through 12 in standalone HTML format + `HOW_TO_IMPORT.md`).
  - `docs/OPEN_QUESTIONS.md` (Register of all `[VERIFY]` and `[ADD METRIC]` items).
- **Added:** Merged Source-of-Truth architecture table and Maintenance Update Guide into `README.md`.
- **Verified:** 46/46 mutation regression tests passing (`test_mutations.py`).
- **Cleaned:** Removed loose temporary document files from repository root.

### [1.2.0] - 2026-11-05
- **Added:** Multi-tab Excel workbook generation (`openpyxl`) with Master Summary tab + dedicated per-document tabs.
- **Added:** Safe 31-character worksheet title sanitizer (`_safe_sheet_title`) with duplicate collision handling.
- **Added:** `MAIL_CC` and `MAIL_BCC` support in `agent.py`.
- **Fixed:** Decoupled `stamp_file` from human-readable `display_time` (`YYYY-MM-DD HH:MM:SS`).

### [1.1.0] - 2026-11-04
- **Added:** Personal Gmail SMTP relay configuration with Google App Passwords to bypass M365 tenant auth block (`535 5.7.139`).
- **Added:** Dual STARTTLS (port 587) and SSL (port 465) security modes in `agent.py`.
- **Fixed:** UnicodeEncodeError on Windows terminals by replacing raw paperclip emojis with `&#128206;`.
- **Fixed:** Removed cluttered top-10 inline issue table from HTML email bodies.

### [1.0.0] - 2026-11-04
- **Added:** Initial deterministic verification engine (`verifier.py`) with 10 inspection passes.
- **Added:** Autonomous folder watcher daemon (`agent.py`) with 5-second write settlement buffer.
- **Added:** Relative image asset tracking and link rewriting (`_local_images`, `_rewrite_image_links`).
- **Added:** Golden master contract (`RAG-SAMPLE-MASTER-TEMPLATE.md`) and YAML rules overlay (`rules.yaml`).
