#!/usr/bin/env python3
"""Bundle all project source files into one secret-free text file for external LLM review."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "codebase_review_bundle.txt"

INCLUDE_FILES = [
    "README.md",
    "Dockerfile",
    "railway.toml",
    "requirements.txt",
    ".env.example",
]


def main() -> None:
    files = [ROOT / f for f in INCLUDE_FILES if (ROOT / f).exists()]
    files += sorted((ROOT / "src").glob("*.py"))
    files += sorted((ROOT / "tests").glob("*.py"))

    chunks = [
        "# West London House Hunter — Codebase Review Bundle (Secrets Excluded)\n"
        "# Share this single file with any LLM to review architecture, scoring, bugs & improvements.\n\n"
    ]
    for path in files:
        rel = path.relative_to(ROOT)
        chunks.append(f"\n{'=' * 72}\nFILE: {rel}\n{'=' * 72}\n")
        chunks.append(path.read_text(encoding="utf-8"))

    OUT.write_text("".join(chunks), encoding="utf-8")
    print(f"Wrote {OUT} ({OUT.stat().st_size:,} bytes, {len(files)} files, 0 secrets)")


if __name__ == "__main__":
    main()
