"""Office document (Word, PowerPoint, Excel, OpenDocument) to PDF via headless LibreOffice."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

OFFICE_TYPES = {"doc", "docx", "odt", "rtf", "ppt", "pptx", "odp", "xls", "xlsx", "ods"}


def _soffice() -> str | None:
    return shutil.which("soffice") or shutil.which("libreoffice")


def office_available() -> bool:
    return _soffice() is not None


def office_to_pdf(data: bytes, ext: str, timeout: int = 180) -> bytes:
    """Convert an Office document to PDF, keeping text as real (searchable) text."""
    ext = ext.lower().lstrip(".")
    if ext not in OFFICE_TYPES:
        raise ValueError(f"Unsupported Office format: .{ext}")
    soffice = _soffice()
    if not soffice:
        raise RuntimeError("LibreOffice is not installed, so Office documents can't be converted here")
    with tempfile.TemporaryDirectory(prefix="rmc-office-") as tmp:
        work = Path(tmp)
        src = work / f"input.{ext}"
        src.write_bytes(data)
        # A private profile per call lets conversions run concurrently (LibreOffice locks its profile).
        cmd = [
            soffice,
            f"-env:UserInstallation={(work / 'profile').as_uri()}",
            "--headless",
            "--norestore",
            "--convert-to",
            "pdf",
            "--outdir",
            str(work),
            str(src),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired as e:
            raise RuntimeError(f"LibreOffice took longer than {timeout}s converting this file") from e
        out = work / "input.pdf"
        if proc.returncode != 0 or not out.exists() or out.stat().st_size == 0:
            detail = (proc.stderr or proc.stdout).decode(errors="replace").strip()[-300:]
            raise RuntimeError(f"LibreOffice couldn't convert this .{ext} file{': ' + detail if detail else ''}")
        return out.read_bytes()
