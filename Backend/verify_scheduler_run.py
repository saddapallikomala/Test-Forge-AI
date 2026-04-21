import traceback
from pathlib import Path

OUT = Path(__file__).resolve().parent / "scheduler_run_report.txt"

lines = []
try:
    from scheduler import scheduled_job
    lines.append("import:scheduler:ok")
    scheduled_job()
    lines.append("scheduled_job:completed")
except Exception as exc:
    lines.append(f"scheduled_job:error:{exc}")
    lines.append(traceback.format_exc())

uploaded = Path(__file__).resolve().parent / "data" / "uploaded_docs" / "Code_Generation_Support"
success = Path(__file__).resolve().parent / "data" / "success" / "Code_Generation_Support"
failure = Path(__file__).resolve().parent / "data" / "failure" / "Code_Generation_Support"

for name, folder in [("uploaded", uploaded), ("success", success), ("failure", failure)]:
    if folder.exists():
        entries = sorted([p.name for p in folder.iterdir() if p.is_file()])
        lines.append(f"{name}:{len(entries)}:{'|'.join(entries)}")
    else:
        lines.append(f"{name}:missing")

OUT.write_text("\n".join(lines), encoding="utf-8")
