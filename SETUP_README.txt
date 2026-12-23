JINDAL STEEL — PLATE MILL YARD MANAGEMENT
Interactive Yard Heatmap PDF WhatsApp Reporting
=================================================

FILES IN THIS PACKAGE
---------------------
1. app.py
   Complete existing application file with only the minimum additive import,
   one scheduler-start flag, and one guarded startup call.
2. yard_heatmap_whatsapp_report.py
   New isolated report generator/scheduler/Gateway client.
3. requirements_yard_heatmap.txt
   One new dependency used for structural PDF link validation.

FILES THAT MUST REMAIN UNCHANGED
--------------------------------
dashboard_routes.py, dashboard.html, dashboard.js, dashboard.css, dispatch.py,
all existing Yard business-rule modules, existing report files, PostgreSQL
configuration, Waitress settings and production port 8026.

INSTALLATION
------------
1. Back up the currently deployed app.py.
2. Copy app.py and yard_heatmap_whatsapp_report.py into the same existing Yard
   Management application folder (the folder containing the live app.py).
3. Install the one added dependency once in the same Python environment:

       pip install -r requirements_yard_heatmap.txt

   The production application already uses SQLAlchemy/psycopg, ReportLab and
   requests. Do not install packages automatically from app startup.
4. Keep the supplied dashboard_routes.py, dashboard.html, dashboard.js,
   dashboard.css and dispatch.py exactly as they are.
5. Start the application normally. The production port remains 8026.

REQUIRED ENVIRONMENT CONFIGURATION
----------------------------------
DATABASE_URL
    Existing required PostgreSQL URL. The reporter reads the same engine and
    never creates a second inventory database.

WHATSAPP_GATEWAY_URL
    Existing Gateway website URL, for example http://GATEWAY-SERVER:8090.
    This must be the Gateway website/API service, never the WhatsApp engine on
    port 8091. It must have no redirect on /api/v1/messages/media.

YARD_HEATMAP_GATEWAY_API_KEY
    Recommended dedicated authorized Gateway API key. If omitted, the reporter
    falls back to the already configured WHATSAPP_GATEWAY_API_KEY.

YARD_HEATMAP_GROUP_ALIAS
    Optional. Default: YARD_MANAGEMENT. This is the approved Plate Mill Yard
    Management group alias; no raw WhatsApp group ID is used.

YARD_HEATMAP_WHATSAPP_ENABLED
    Optional. Default: 1. Set to 0 to disable only this new automatic scheduler.
    The existing report schedulers are unaffected.

YARD_HEATMAP_MAX_SOURCE_AGE_SECONDS
    Optional. Default: 900. The report waits only for a Dashboard V2 snapshot
    whose source version equals the latest synchronized Google Sheet version and
    whose source fetch age is within this limit.

YARD_HEATMAP_SNAPSHOT_WAIT_SECONDS
    Optional. Default: 90. Bounded wait for a valid Dashboard V2 snapshot. The
    reporter never triggers a Google Sheet import or Dashboard rebuild itself.

YARD_HEATMAP_REPORT_DIR
    Optional. Default: reports/yard_heatmap_whatsapp below the application root.
    PDFs are named Yard_Heatmap_YYYYMMDD_HHMMSS_IST.pdf.

YARD_HEATMAP_STATE_DB_PATH
    Optional. Default: reports/yard_heatmap_whatsapp/yard_heatmap_schedule.sqlite3.
    This persistent ledger prevents duplicate scheduled sends. If more than one
    Yard application process/service is intentionally used, configure the same
    shared durable path for every instance. Gateway idempotency is a second
    protection layer using YARD_HEATMAP_YYYYMMDD_SHIFT_A/B/C keys.

YARD_HEATMAP_MAX_PDF_MB
    Optional. Default: 0 (unlimited). When configured, an oversized PDF is kept
    locally and marked failed; material rows are never silently removed.

YARD_HEATMAP_RETENTION_DAYS
    Optional. Default: 0 (no deletion). When enabled, only old untracked/manual
    PDFs can be removed. Every scheduled, queued, failed or review-required PDF
    remains protected for investigation.

YARD_HEATMAP_LOGO_PATH
    Optional. Use only if the approved Jindal logo is not already at
    static/jindal-logo.png. No external logo is downloaded.

YARD_HEATMAP_FONT_PATH
    Optional path to an approved Unicode TTF if the server has non-Latin material
    names and no Windows Arial font. The module otherwise uses Windows Arial or
    DejaVu Sans when present, then PDF base fonts as a final fallback.

PDF-ONLY TEST — NEVER SENDS WHATSAPP
------------------------------------
Run from the application folder after DATABASE_URL is configured:

    python yard_heatmap_whatsapp_report.py --pdf-only

It reads one read-only, repeatable-read Dashboard V2 PostgreSQL snapshot,
checks freshness/reconciliation, generates the PDF, checks pages/bookmarks/
internal links using pypdf, prints the full output path, and never calls the
Gateway.

Optional fixed output path:

    python yard_heatmap_whatsapp_report.py --pdf-only --output D:\Reports\Yard_Heatmap_Test.pdf

OFFLINE RENDER/LINK SELF-TEST
-----------------------------
This needs neither PostgreSQL nor WhatsApp and is useful immediately after
installing ReportLab and pypdf:

    python yard_heatmap_whatsapp_report.py --self-test

MANUAL WHATSAPP TEST
--------------------
After the PDF-only test is accepted and the authorized Gateway configuration is
present, run exactly one intentional test:

    python yard_heatmap_whatsapp_report.py --send-test

The test key is separate from scheduled shift keys, so it never blocks a normal
shift report. The command prints the Gateway response/message ID. HTTP 202 means
QUEUED at the Gateway; it is not WhatsApp delivery confirmation.

AUTOMATIC SCHEDULE
------------------
When app.py starts successfully, its existing app_init_once() starts the new
daemon after the PostgreSQL engine and Dashboard V2 registration are ready.
The daemon sends only at the next future fixed IST shift:

    Shift A  05:45 IST
    Shift B  13:45 IST
    Shift C  21:45 IST

It does not send a report merely because the application/service restarts.
The schedule uses Asia/Kolkata explicitly and does not depend on Windows server
local time. Report generation/upload occurs outside Flask/Waitress request
threads.

DUPLICATE AND FAILURE BEHAVIOUR
-------------------------------
The local state database uses an immediate SQLite transaction to claim each
scheduled key. A previous queued, failed or uncertain job is never resent by
the scheduler. An interrupted GENERATING/GENERATED/SUBMITTING job becomes
REVIEW_REQUIRED, rather than being blindly retried. Gateway upload timeouts and
HTTP 409 idempotency conflicts also become REVIEW_REQUIRED.

The reporter uses the existing Gateway contract:

    POST /api/v1/messages/media
    Authorization: Bearer <API key>
    multipart: recipient_type=group, group_alias, message, files, idempotency_key

The Gateway can separately report real delivery through its own Message History.
Use the printed/stored Gateway message ID and the group alias YARD_MANAGEMENT to
check queue/processing/delivery status. No undocumented Gateway status endpoint
is assumed by this reporter.

CHECK SCHEDULED SUBMISSIONS
---------------------------
Run:

    python yard_heatmap_whatsapp_report.py --history

It prints recent jobs with PENDING/GENERATING/GENERATED/SUBMITTING/QUEUED/
FAILED/REVIEW_REQUIRED state information, source version, PDF path and Gateway
message ID. A QUEUED state is not displayed as Delivered.

SAFE ROLLBACK / DISABLE
-----------------------
1. Set YARD_HEATMAP_WHATSAPP_ENABLED=0 and restart the Yard application to stop
   only the new scheduler. Existing website functions and schedulers continue.
2. Restore the backed-up original app.py if a full rollback is required.
3. Remove yard_heatmap_whatsapp_report.py only after the scheduler is disabled
   and the process has been restarted/stopped.
4. Keep the reports/yard_heatmap_whatsapp folder and ledger while investigating
   any queued/failed/review-required report. It contains no inventory writes.

IMPORTANT OPERATING NOTES
-------------------------
• The reporter reads only prepared dashboard_v2_meta, dashboard_v2_items and
  google_sheet_sync_state data in a PostgreSQL read-only transaction.
• It does not alter Dashboard V2, Google Sheet sync state, inventory, business
  classification rules, dispatch records, Gateway session or Gateway server.js.
• Each bin is linked internally from all four heatmaps to its embedded record
  section. WhatsApp's inline preview may not follow PDF links; use a standard
  PDF reader after download when necessary.
• If a source is stale, has an error, is mid-rebuild, has a version mismatch, or
  fails bin count/weight reconciliation, the PDF is not sent.
