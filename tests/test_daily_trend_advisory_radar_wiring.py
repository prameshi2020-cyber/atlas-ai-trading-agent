from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "run_daily_trend_advisory.ps1"


def test_radar_non_blocking_block_and_finally_cleanup() -> None:
    assert SCRIPT_PATH.is_file(), f"Missing script: {SCRIPT_PATH}"
    text = SCRIPT_PATH.read_text(encoding="utf-8")

    # 1. وجود برچسب و فراخوانی اسکریپت رادار
    assert "[RADAR_NON_BLOCKING]" in text
    assert "run_core3_correlation_radar.py" in text
    assert r"tmp\core3_radar_stage" in text

    # 2. محدود کردن بررسی به بلوک رادار و وجود finally برای پاک‌سازی موقت
    radar_header = "# --- Optional Non-Blocking Core-3 Correlation & Trigger Radar ---"
    radar_section_start = text.find(radar_header)
    assert radar_section_start != -1, "Missing radar section header"
    radar_section = text[radar_section_start:]

    finally_match = re.search(
        r"finally\s*\{(?P<body>.*?)\}",
        radar_section,
        flags=re.DOTALL,
    )
    assert finally_match is not None, "Missing finally block in radar section"
    finally_body = finally_match.group("body")
    assert "Remove-Item" in finally_body
    assert "radarStageDir" in finally_body or ".tmp_core3_radar_stage" in finally_body

    # 3. غیرمسدودکننده بودن: نبود دستور مستقل exit / throw داخل شاخه $LASTEXITCODE
    exit_code_branch = re.search(
        r"if\s*\(\$LASTEXITCODE\s*-ne\s*0\)\s*\{(?P<body>.*?)\}",
        radar_section,
        flags=re.DOTALL,
    )
    assert exit_code_branch is not None, "Missing non-blocking $LASTEXITCODE check"
    branch_body = exit_code_branch.group("body")
    assert "Write-Warning" in branch_body

    code_lines = [line.split("#", 1)[0] for line in branch_body.splitlines()]
    code_only = "\n".join(code_lines)
    assert not re.search(r"(?im)^\s*(?:exit|throw)(?:\s|$)", code_only)

    # 4. ترتیب زمانی: رادار پس از کنترل هش دیتابیس و پیش از چاپ گزارش‌های نهایی باشد
    db_check_pos = text.find("dbHashBefore")
    save_msg_pos = text.find("Saved advisory reports:")
    assert db_check_pos != -1 and save_msg_pos != -1
    assert db_check_pos < radar_section_start < save_msg_pos
