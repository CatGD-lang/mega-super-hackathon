"""File extensions for downloads, independent of the browser MIME allowlist."""

import re

_MIME_EXTENSIONS = {
    "application/gzip": "gz",
    "application/json": "json",
    "application/msword": "doc",
    "application/pdf": "pdf",
    "application/vnd.ms-excel": "xls",
    "application/vnd.ms-powerpoint": "ppt",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.rar": "rar",
    "application/x-7z-compressed": "7z",
    "application/x-rar-compressed": "rar",
    "application/x-tar": "tar",
    "application/zip": "zip",
    "audio/mp4": "m4a",
    "audio/mpeg": "mp3",
    "audio/ogg": "ogg",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "image/gif": "gif",
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "text/csv": "csv",
    "text/plain": "txt",
    "video/mp4": "mp4",
    "video/webm": "webm",
}
_EXTENSION = re.compile(r"[a-zA-Z0-9]{1,16}")


def safe_extension(value: str | None) -> str | None:
    return value.lower() if value and _EXTENSION.fullmatch(value) else None


def media_extension(mime_type: str | None, file_name: str | None = None) -> str | None:
    if file_name:
        # Telegram names are user controlled. Keep just the final ASCII suffix.
        basename = file_name.replace("\\", "/").rsplit("/", 1)[-1]
        stem, _, suffix = basename.rpartition(".")
        if stem and (extension := safe_extension(suffix)):
            return extension
    return _MIME_EXTENSIONS.get((mime_type or "").split(";", 1)[0].strip().lower())
