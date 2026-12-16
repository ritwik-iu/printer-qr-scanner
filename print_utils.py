"""Local OS printer discovery and direct printing helpers."""
import json
import os
import platform
import shutil
import subprocess
import tempfile
import time


def _find_sumatra_pdf() -> str | None:
    env_path = os.environ.get("SUMATRA_PDF_PATH", "").strip()
    if env_path and os.path.exists(env_path):
        return env_path
    for candidate in (
        shutil.which("SumatraPDF.exe"),
        r"C:\Program Files\SumatraPDF\SumatraPDF.exe",
        r"C:\Program Files (x86)\SumatraPDF\SumatraPDF.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\SumatraPDF\SumatraPDF.exe"),
    ):
        if candidate and os.path.exists(candidate):
            return candidate
    return None


def list_os_printers() -> list[dict]:
    """Return local OS printers as a list of {'name': ..., 'kind': ...}."""
    system = platform.system()
    if system == "Windows":
        try:
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "Get-Printer | Select-Object Name,DriverName | ConvertTo-Json -Compress",
                ],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            raw = proc.stdout.strip()
            if proc.returncode != 0 or not raw:
                return []
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                parsed = [parsed]
            out = []
            for item in parsed:
                name = str(item.get("Name", "")).strip()[:60]
                driver = str(item.get("DriverName", "")).lower()
                if not name:
                    continue
                kind = "Colour" if "color" in driver or "colour" in driver else "B/W laser"
                if "photo" in name.lower():
                    kind = "Photo"
                out.append({"name": name, "kind": kind})
            return out
        except Exception:
            return []

    # Linux / macOS CUPS
    if shutil.which("lpstat"):
        try:
            proc = subprocess.run(["lpstat", "-p"], capture_output=True, text=True, timeout=6, check=False)
            printers = []
            for line in proc.stdout.splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[0] == "printer":
                    printers.append({"name": parts[1][:60], "kind": "Printer"})
            return printers
        except Exception:
            return []
    return []


def direct_print_file(
    file_bytes: bytes,
    filename: str,
    printer_name: str = "",
    copies: int = 1,
    double: bool = False,
) -> tuple[bool, str]:
    """Send file bytes directly to a local OS printer. Returns (ok, message)."""
    copies = max(1, min(int(copies or 1), 500))
    printer_name = (printer_name or "").strip()[:60]

    if os.environ.get("PRINT_MODE", "").lower() in ("mock", "dry-run"):
        target = printer_name or "default printer"
        return True, f"Simulated print queued on {target} ({copies} copies)"

    ext = os.path.splitext(filename)[1].lower() or ".pdf"
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = os.path.join(tmpdir, f"job{ext}")
        with open(tmp_path, "wb") as f:
            f.write(file_bytes)

        system = platform.system()
        if system == "Windows":
            sumatra = _find_sumatra_pdf()
            if ext == ".pdf" and sumatra:
                settings = f"{copies}x" + (",duplex" if double else ",simplex")
                cmd = [sumatra, "-silent"]
                if printer_name:
                    cmd += ["-print-to", printer_name]
                else:
                    cmd += ["-print-to-default"]
                cmd += ["-print-settings", settings, tmp_path]
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
                if proc.returncode == 0:
                    return True, f"Printed via SumatraPDF to {printer_name or 'default printer'}"
                return False, proc.stderr.strip() or "SumatraPDF print failed"

            # Fallback using Windows Shell Print / PrintTo verb safely via env vars
            env = os.environ.copy()
            env["PRINT_FILE"] = tmp_path
            env["PRINT_TARGET"] = printer_name
            ps_script = (
                "if ($env:PRINT_TARGET) { "
                "Start-Process -FilePath $env:PRINT_FILE -Verb PrintTo -ArgumentList $env:PRINT_TARGET -Wait "
                "} else { "
                "Start-Process -FilePath $env:PRINT_FILE -Verb Print -Wait "
                "}"
            )
            for _ in range(copies):
                proc = subprocess.run(
                    ["powershell", "-NoProfile", "-Command", ps_script],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                if proc.returncode != 0:
                    err = (proc.stderr or proc.stdout or "").strip()
                    return False, f"Windows print error: {err or 'No print handler for ' + ext}"
            time.sleep(1.0)
            return True, f"Sent {copies} copy/copies to {printer_name or 'default printer'}"

        # Linux / macOS CUPS
        lp = shutil.which("lp")
        if not lp:
            return False, "CUPS 'lp' command not available on this server"
        cmd = [lp, "-n", str(copies)]
        if printer_name:
            cmd += ["-d", printer_name]
        if double:
            cmd += ["-o", "sides=two-sided-long-edge"]
        cmd.append(tmp_path)
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20, check=False)
        if proc.returncode == 0:
            return True, proc.stdout.strip() or f"Queued on {printer_name or 'default printer'}"
        return False, proc.stderr.strip() or "lp command failed"
