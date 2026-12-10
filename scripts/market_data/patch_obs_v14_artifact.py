from __future__ import annotations

import shutil
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TARGET = ROOT / ".github" / "workflows" / "crawler.yml"

MARKER = """      - name: Upload HTML report
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: trendradar-html
          path: output/html/**
          if-no-files-found: warn"""

STEP = """      - name: Upload MarketRadar JSON report
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: market-radar-report-${{ github.run_id }}-${{ github.run_attempt }}
          path: |
            output/market/latest_scheduled_radar_report.json
            output/market/reports/*.json
          if-no-files-found: warn
          retention-days: 14"""

def main() -> int:
    if not TARGET.is_file():
        print(f"ERROR: target file not found: {TARGET}")
        return 1

    text = TARGET.read_text(encoding="utf-8")
    label = "      - name: Upload MarketRadar JSON report"

    if label in text:
        print("ERROR: OBS V1.4 upload step already exists; no changes made.")
        return 1

    count = text.count(MARKER)
    if count != 1:
        print(
            "ERROR: expected exactly one existing HTML artifact block, "
            f"found {count}; no changes made."
        )
        return 1

    updated = text.replace(MARKER, MARKER + "\n\n" + STEP, 1)
    if updated == text:
        print("ERROR: patch produced no changes.")
        return 1

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = TARGET.with_name(
        f"{TARGET.name}.obs_v14_{timestamp}.bak"
    )
    if backup.exists():
        print(f"ERROR: backup already exists: {backup}")
        return 1

    shutil.copy2(TARGET, backup)
    try:
        TARGET.write_text(updated, encoding="utf-8", newline="")
    except Exception:
        shutil.copy2(backup, TARGET)
        raise

    print("OBS V1.4 patch applied.")
    print(f"Modified: {TARGET.relative_to(ROOT)}")
    print(f"Backup:   {backup.relative_to(ROOT)}")
    print("Added one always() JSON artifact upload step.")
    print("No Python source, database, remote storage, or Git operations were performed.")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
