import argparse
import asyncio
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.infrastructure.db.audit_exporter import (  # noqa: E402
    AUDIT_CSV_COLUMNS,
    export_audit_report_csv,
    sanitize_csv_text,
)

__all__ = ["AUDIT_CSV_COLUMNS", "export_audit_report_csv", "sanitize_csv_text", "main"]


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Export BOLT Post-Mortem Audit Report to CSV"
    )
    parser.add_argument(
        "--db",
        type=str,
        default=None,
        help="Path to SQLite database (defaults to SQLITE_DB_PATH in settings)",
    )
    parser.add_argument(
        "--out",
        type=str,
        default="reports/bolt_audit_report.csv",
        help="Output CSV path (default: reports/bolt_audit_report.csv)",
    )
    args = parser.parse_args()
    out_path, count = asyncio.run(
        export_audit_report_csv(db_path=args.db, output_csv_path=args.out)
    )
    print(f"[INFO] Exported {count} audit rows to {out_path}")


if __name__ == "__main__":
    main()
