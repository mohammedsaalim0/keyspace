"""Malware scanning integration (clamd INSTREAM TCP + optional clamscan fallback)."""

from __future__ import annotations

import logging
import os
import shutil
import socket
import struct
import subprocess
import tempfile
from dataclasses import dataclass

from django.conf import settings

logger = logging.getLogger("keyspace.security")


class MalwareDetectedError(Exception):
    """Raised when an uploaded payload triggers a malware signature."""

    def __init__(self, signature: str):
        self.signature = signature
        super().__init__(f"Malware detected ({signature}). Upload rejected.")


class ScannerUnavailableError(Exception):
    """Raised when virus scanning is required (fail-closed) and scanner is unreachable."""


@dataclass(frozen=True)
class ScanResult:
    clean: bool
    status: str  # "clean" | "infected" | "skipped" | "unavailable_fail_open"
    detail: str = ""


def is_clamav_enabled() -> bool:
    return bool(getattr(settings, "CLAMAV_ENABLED", False))


def _scan_bytes_with_clamd(data: bytes, host: str, port: int, timeout: float) -> tuple[str, str]:
    """Stream bytes to clamd over the standard zINSTREAM protocol."""
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(b"zINSTREAM\x00")
        chunk_size = 65536
        for offset in range(0, len(data), chunk_size):
            chunk = data[offset : offset + chunk_size]
            sock.sendall(struct.pack("!I", len(chunk)) + chunk)
        sock.sendall(struct.pack("!I", 0))

        chunks: list[bytes] = []
        while True:
            buf = sock.recv(4096)
            if not buf:
                break
            chunks.append(buf)
            if b"\x00" in buf or b"\n" in buf:
                break

    reply = b"".join(chunks).decode("utf-8", errors="replace").strip("\x00\r\n ")
    # Expected responses: "stream: OK" or "stream: <Signature> FOUND" or "stream: ... ERROR"
    if reply.endswith("FOUND"):
        sig = reply.removeprefix("stream:").removesuffix("FOUND").strip(" :") or "Malware"
        return "infected", sig
    if reply.endswith("OK"):
        return "clean", "clamd"
    raise OSError(f"Unexpected clamd response: {reply!r}")


def _scan_file_with_clamscan(data: bytes, timeout: float) -> tuple[str, str]:
    exe = shutil.which("clamscan")
    if not exe:
        raise FileNotFoundError("clamscan binary not found")
    with tempfile.NamedTemporaryFile(delete=False) as tmp:
        tmp.write(data)
        tmp_path = tmp.name
    try:
        proc = subprocess.run(
            [exe, "--no-summary", tmp_path],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode == 0:
            return "clean", "clamscan"
        if proc.returncode == 1:
            line = (proc.stdout or "").strip()
            sig = line.split(":")[-1].replace("FOUND", "").strip() or "Malware"
            return "infected", sig
        raise OSError(proc.stderr or f"clamscan exited {proc.returncode}")
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _read_upload_bytes(file_obj) -> bytes:
    pos = None
    try:
        pos = file_obj.tell()
    except Exception:
        pos = None
    try:
        if hasattr(file_obj, "seek"):
            file_obj.seek(0)
        if hasattr(file_obj, "chunks"):
            data = b"".join(file_obj.chunks())
        else:
            data = file_obj.read()
    finally:
        if hasattr(file_obj, "seek"):
            try:
                file_obj.seek(pos if pos is not None else 0)
            except Exception:
                pass
    return data


def scan_uploaded_file(file_obj, filename: str = "") -> ScanResult:
    """Scan an uploaded Django file object when CLAMAV_ENABLED is True."""
    if not is_clamav_enabled():
        return ScanResult(clean=True, status="skipped", detail="disabled")

    host = str(getattr(settings, "CLAMAV_HOST", "clamav") or "clamav").strip()
    port = int(getattr(settings, "CLAMAV_PORT", 3310))
    timeout = float(getattr(settings, "CLAMAV_TIMEOUT_SECONDS", 10.0))
    fail_closed = bool(getattr(settings, "CLAMAV_FAIL_CLOSED", True))

    data = _read_upload_bytes(file_obj)

    try:
        verdict, detail = _scan_bytes_with_clamd(data, host, port, timeout)
    except OSError as clamd_exc:
        # Fallback to local clamscan binary if installed
        try:
            verdict, detail = _scan_file_with_clamscan(data, timeout)
        except (OSError, FileNotFoundError, subprocess.SubprocessError):
            logger.error(
                "clamav_unavailable filename=%s host=%s port=%s fail_closed=%s error=%s",
                filename,
                host,
                port,
                fail_closed,
                clamd_exc,
            )
            if fail_closed:
                raise ScannerUnavailableError(
                    "Malware scanner is temporarily unavailable. Upload blocked safely."
                ) from clamd_exc
            return ScanResult(clean=True, status="unavailable_fail_open", detail=str(clamd_exc))

    if verdict == "infected":
        logger.warning("malware_detected filename=%s signature=%s", filename, detail)
        raise MalwareDetectedError(detail)

    return ScanResult(clean=True, status="clean", detail=detail)


def check_clamav_health() -> tuple[bool, str]:
    """Ping clamd (PING -> PONG) when ClamAV is enabled."""
    if not is_clamav_enabled():
        return True, "disabled"
    host = str(getattr(settings, "CLAMAV_HOST", "clamav") or "clamav").strip()
    port = int(getattr(settings, "CLAMAV_PORT", 3310))
    timeout = float(getattr(settings, "CLAMAV_TIMEOUT_SECONDS", 5.0))
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(b"zPING\x00")
            reply = sock.recv(64).decode("utf-8", errors="replace").strip("\x00\r\n ")
            if reply == "PONG":
                return True, "ok"
            return False, f"unexpected_reply:{reply}"
    except OSError as exc:
        if shutil.which("clamscan"):
            return True, "clamscan_cli_only"
        return False, f"clamd_error: {exc}"
