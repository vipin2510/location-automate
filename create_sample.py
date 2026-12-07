"""Create a messages file with the column layout sms_tool.py expects.

Usage:  python create_sample.py            -> messages.csv
        python create_sample.py xlsx       -> messages.xlsx
"""

import csv
import sys
from pathlib import Path

HEADERS = [
    "mobile", "operator", "target_num", "message", "status", "sent_at",
    "reply", "reply_at", "lat", "long", "maps_link",
    "request_id", "requester_mobile", "assignment_code",
]
# Only `mobile` is user-supplied; the rest are filled in by sms_tool.py.
# Deliberately create a header-only file so starting the tool cannot send a
# message to a sample or placeholder phone number.

kind = sys.argv[1].lower() if len(sys.argv) > 1 else "csv"
if kind not in {"csv", "xlsx"}:
    raise SystemExit("Usage: python create_sample.py [csv|xlsx]")
path = Path(__file__).resolve().parent / f"messages.{kind}"
if path.exists():
    raise SystemExit(f"{path} already exists - delete it first if you want a fresh one.")

if kind == "csv":
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(HEADERS)
else:
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "messages"
    ws.append(HEADERS)
    for letter, width in {"A": 16, "B": 12, "C": 14, "D": 24, "E": 14,
                          "F": 20, "G": 50, "H": 22, "I": 12,
                          "J": 12, "K": 50, "L": 14, "M": 18, "N": 16}.items():
        ws.column_dimensions[letter].width = width
    wb.save(path)

print(f"Created {path}")
