PLATE MILL YARD MANAGEMENT - MAIN LAUNCHER AND SEPARATE CMD FIX

WHY THE ERROR HAPPENED
Windows SET statements configure only that CMD and the processes it starts.
A separately opened CMD does not inherit variables from the server's BAT.
The old standalone report therefore stopped before opening PostgreSQL because
DATABASE_URL was missing.

INSTALL THESE COMPLETE FILES
1. Put yard_runtime.env beside app.py in your existing project directory:
   D:\Private\Swetabh\plateyard_ef_rebuild (2)\plateyard_ef_rebuild
2. Replace yard_loading_point_stock_report.py with the complete file supplied.
3. Use start_plateyard.bat instead of your old server launcher. You may rename
   it to your existing BAT filename. If your real BAT includes a GEMINI_API_KEY
   SET line, retain that exact line in the marked Gemini section; the BAT you
   supplied contained only the placeholder comments, so no Gemini key is added.
4. Keep your already-integrated app.py and all other application files.

The configuration file contains the exact database URL, Gateway URL, group
aliases and both API keys supplied in your BAT. No placeholders need replacing.
Edit those shared settings in yard_runtime.env going forward. It contains
credentials, so keep it with your private application configuration.

RUN THE MAIN PROGRAM
Start start_plateyard.bat normally. It loads the shared settings, activates
your existing venv, preserves your dependency-installation steps, ensures
openpyxl is available, then runs python app.py. Failed setup stops with the
error visible. The application's existing port default remains 8026.
The integrated Loading Point scheduler stays at 05:45, 13:45 and 21:45 IST,
matching the existing Dashboard PDF schedule. No startup test message is added.

TEST FROM A SEPARATE CMD WHILE THE MAIN PROGRAM REMAINS RUNNING
Open a new Command Prompt and run:

cd /d "D:\Private\Swetabh\plateyard_ef_rebuild (2)\plateyard_ef_rebuild"
call "venv\Scripts\activate.bat"
python yard_loading_point_stock_report.py --send-test

The report reads yard_runtime.env automatically. There is no need to paste
DATABASE_URL or either API key into the new CMD. This command sends one real
summary and Excel to YARD_MANAGEMENT using the existing dedicated report key.
Every invocation is a new test submission; allow it to finish before repeating.
It does not start app.py, another Waitress server or another scheduler.

To generate the Excel without sending WhatsApp:
python yard_loading_point_stock_report.py --excel-only

To view the report's submission history:
python yard_loading_point_stock_report.py --history

To use an arbitrary CMD working directory, call the interpreter and reporter
by their full paths (one command, on one line):
"D:\Private\Swetabh\plateyard_ef_rebuild (2)\plateyard_ef_rebuild\venv\Scripts\python.exe" "D:\Private\Swetabh\plateyard_ef_rebuild (2)\plateyard_ef_rebuild\yard_loading_point_stock_report.py" --send-test

The report locates yard_runtime.env beside itself, independently of CMD's
working directory. Run under the same Windows account that already uses
pgpass.conf for the main application. No database password is changed.

CONFIGURATION BEHAVIOR
- Main BAT: applies the shared values exactly as your original SET statements did.
- Standalone CLI: fills missing or empty variables from the shared file;
  explicitly supplied nonempty CMD variables still take precedence.
- Importing the reporter from app.py does not load files or change environment.
- No machine-wide SETX or registry change is made.
- yard_runtime.env uses unquoted KEY=value lines. Keep it UTF-8 without BOM,
  with no spaces around '=', no inline comments, and the same seven setting
  names. Lines beginning with # are comments. Leave Gemini configuration in
  its existing place. The standalone reader also tolerates UTF-8 BOM and CRLF.

SCOPE
Only standalone configuration loading and the launcher setup are changed.
The complete reporter retains its existing queries, eligibility, FG/WIP
classification, all eligible rows/columns, bin colours, workbook sheets,
schedule, submission ledger and WhatsApp request logic. Dispatch remains
DO_TEST; the Dashboard PDF and Loading Point report remain YARD_MANAGEMENT.
app.py, the PDF reporter, pgpass.conf, port configuration, Google sync cadence,
inventory calculations and the other application modules are not edited.

VERIFICATION
35 offline checks passed: 11 new configuration/CLI checks, 13 existing
scheduler/Gateway checks, and 11 existing snapshot-reader checks. AST comparison
confirms only the standalone loader and its CLI call changed. Database/Gateway
operations were mocked; no real test message was sent. A Windows CMD executable,
your PostgreSQL instance and your WhatsApp Gateway are not accessible here,
so live execution and delivery must be checked on your PC with the command above.
