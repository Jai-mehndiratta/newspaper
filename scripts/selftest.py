"""Offline self-test: builds a tiny PDF, runs the real pipeline, prints the report.

    python scripts/selftest.py

No Telegram credentials needed. Writes to ./testdata (safe to delete).
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("DATA_DIR", str(ROOT / "testdata"))
os.environ.setdefault("SINCE_DATE", "2026-01-01")


def make_pdf(lines: list[str]) -> bytes:
    """Hand-rolled minimal PDF so the test has no extra dependency."""
    def esc(s: str) -> str:
        return s.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")

    stream_lines = ["BT", "/F1 20 Tf", "72 720 Td", "24 TL"]
    for line in lines:
        stream_lines.append(f"({esc(line)}) Tj T*")
    stream_lines.append("ET")
    stream = "\n".join(stream_lines).encode("latin-1", "replace")

    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]"
        b"/Resources<</Font<</F1 5 0 R>>>>/Contents 4 0 R>>",
        b"<</Length " + str(len(stream)).encode() + b">>\nstream\n" + stream + b"\nendstream",
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for i, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref_at = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for off in offsets[1:]:
        out += f"{off:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<</Size {len(objects) + 1}/Root 1 0 R>>\nstartxref\n{xref_at}\n%%EOF\n"
    ).encode()
    return bytes(out)


def main() -> None:
    from app import pipeline, store

    shutil.rmtree(os.environ["DATA_DIR"], ignore_errors=True)
    store.init_db()

    cases = [
        ("The Hindu 27 Nov 2026 Delhi.pdf",
         ["THE HINDU", "DELHI EDITION", "Friday, November 27, 2026", "Editorial: The long road"]),
        ("TOI_Mumbai_27112026.pdf",
         ["THE TIMES OF INDIA", "MUMBAI", "27/11/2026", "City news"]),
        ("random_scan.pdf", ["Some unrelated document", "invoice 12345"]),
    ]

    for i, (name, lines) in enumerate(cases, start=1):
        meta = {
            "channel_id": -1001234567890,
            "channel_title": "Test channel",
            "message_id": 100 + i,
            "message_date": "2026-11-27T06:00:00+00:00",
            "file_unique_id": f"test-{i}",
            "file_name": name,
            "file_size": 1234,
        }
        result = pipeline.process(meta, make_pdf(lines), source="selftest")
        print(f"{name}: status={result['status']} match={result['match']}")

    data, md = store.build_report()
    print("\n" + md)
    print("stats:", data["stats"])

    bad = [p for p, items in data["matched"].items() if not items]
    assert "The Hindu" in data["matched"], "The Hindu not detected"
    assert "Times of India" in data["matched"], "Times of India not detected"
    assert all(r["publication"] is None for r in data["unmatched"]), bad
    assert Path(os.environ["DATA_DIR"]).joinpath("pdfs").exists()
    print("\nself-test OK")
    shutil.rmtree(os.environ["DATA_DIR"], ignore_errors=True)


if __name__ == "__main__":
    main()
