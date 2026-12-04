import json
import mimetypes
import os
import re
import struct
import unicodedata
from werkzeug.utils import secure_filename

PACKAGE_MAGIC = b"CPKG"
MAX_FILENAME_LENGTH = 120

SAFE_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
SAFE_TEXT_EXTS = {".txt", ".csv", ".json"}
SAFE_PDF_EXTS = {".pdf"}
SAFE_TABLE_EXTS = {".xlsx"}

INLINE_IMAGE_MIMES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


def sanitize_filename(raw_name: str) -> str:
    """
    Sanitizes an uploaded filename against path traversal, control chars, and
    excessive length while preserving extension and handling unicode safely.
    """
    if not raw_name:
        return "uploaded_file"

    # Strip Windows/POSIX directory components and null bytes
    name = raw_name.replace("\x00", "").replace("\\", "/").split("/")[-1].strip()
    name = unicodedata.normalize("NFKC", name)

    # Extract extension first cleanly before secure_filename potentially alters it
    base, ext = os.path.splitext(name)
    safe_ext = secure_filename(ext.lstrip("."))
    ext_suffix = f".{safe_ext[:20]}" if safe_ext else ""

    safe_full = secure_filename(name)
    # secure_filename can collapse purely-unicode filenames + ext to just 'pdf'
    if safe_ext and (not safe_full or safe_full == safe_ext):
        safe_base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._-") or "file"
        safe_full = f"{safe_base}{ext_suffix}"
    elif not safe_full:
        safe_full = "uploaded_file"

    if len(safe_full) > MAX_FILENAME_LENGTH:
        stem, final_ext = os.path.splitext(safe_full)
        max_stem = max(8, MAX_FILENAME_LENGTH - len(final_ext))
        safe_full = f"{stem[:max_stem]}{final_ext}"

    return safe_full


def guess_safe_mime_type(filename: str, declared_mime: str = None) -> str:
    guessed, _ = mimetypes.guess_type(filename)
    if guessed:
        return guessed
    if declared_mime and "/" in declared_mime and len(declared_mime) <= 100:
        # Strip parameters if any
        return declared_mime.split(";")[0].strip().lower()
    return "application/octet-stream"


def pack_file_payload(raw_bytes: bytes, filename: str, mime_type: str) -> bytes:
    """
    Packs authenticated metadata (filename, mime_type, size) + raw file bytes
    into a single byte payload for symmetric encryption + HMAC-SHA256 signing.
    Format: CPKG (4B) + header_len (4B uint32 BE) + header_json + raw_bytes
    """
    header = json.dumps(
        {
            "filename": filename,
            "mime_type": mime_type,
            "size": len(raw_bytes),
        },
        separators=(",", ":"),
    ).encode("utf-8")
    return PACKAGE_MAGIC + struct.pack(">I", len(header)) + header + raw_bytes


def unpack_file_payload(packaged_bytes: bytes) -> tuple[str, str, int, bytes]:
    """
    Unpacks authenticated metadata and raw bytes after HMAC verification & decryption.
    """
    if len(packaged_bytes) < 8 or packaged_bytes[:4] != PACKAGE_MAGIC:
        raise ValueError("Invalid encrypted package header")

    header_len = struct.unpack(">I", packaged_bytes[4:8])[0]
    if header_len <= 0 or 8 + header_len > len(packaged_bytes):
        raise ValueError("Corrupted encrypted package metadata length")

    header_json = packaged_bytes[8 : 8 + header_len].decode("utf-8")
    meta = json.loads(header_json)
    raw_bytes = packaged_bytes[8 + header_len :]

    filename = sanitize_filename(str(meta.get("filename", "decrypted_file")))
    mime_type = str(meta.get("mime_type", "application/octet-stream"))
    size = int(meta.get("size", len(raw_bytes)))
    if size != len(raw_bytes):
        raise ValueError("Encrypted package size mismatch")

    return filename, mime_type, size, raw_bytes


def get_preview_mode(filename: str, mime_type: str = "") -> str:
    """
    Determines safe preview mode. HTML and SVG are strictly download-only to prevent XSS.
    Returns one of: 'image', 'pdf', 'table', 'text', 'download_only'.
    """
    ext = os.path.splitext(filename.lower())[1]
    mime_lower = (mime_type or "").lower()

    if ext in {".html", ".htm", ".svg", ".xhtml", ".xml"} or "html" in mime_lower or "svg" in mime_lower:
        return "download_only"
    if ext in SAFE_IMAGE_EXTS:
        return "image"
    if ext in SAFE_PDF_EXTS or mime_lower == "application/pdf":
        return "pdf"
    if ext in SAFE_TABLE_EXTS:
        return "table"
    if ext in SAFE_TEXT_EXTS:
        return "text"
    return "download_only"
