"""Fail-closed, bounded ZIP inspection. Uploaded programs are never executed.

Only screened UTF-8 text enters the returned snapshot. This conservative screen
is not a guarantee that a source tree has no sensitive data; uploader consent and
removing credentials/production data before upload remain mandatory.
"""

from __future__ import annotations

import hashlib
import io
import re
import stat
import struct
import unicodedata
import zipfile
import zlib
from pathlib import PurePosixPath

from agentproof.domain.source_bundle import (
    ExcludedSourceFile,
    SourceChunk,
    SourceFile,
    SourceSnapshot,
)


MAX_ARCHIVE_BYTES = 50 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 100 * 1024 * 1024
MAX_MEMBER_BYTES = 8 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 256
MAX_TEXT_FILE_BYTES = 64 * 1024
MAX_READABLE_BYTES = 512 * 1024
MAX_COMPRESSION_RATIO = 100
MAX_CHUNK_CHARACTERS = 4000
MAX_PATH_DEPTH = 16
MAX_PATH_CHARACTERS = 240

_ERROR_CODES = frozenset({
    "SOURCE_ARCHIVE_INVALID", "SOURCE_ARCHIVE_TOO_LARGE", "SOURCE_ARCHIVE_TOO_MANY_MEMBERS",
    "SOURCE_ARCHIVE_EXPANSION_LIMIT", "SOURCE_ARCHIVE_RATIO_LIMIT", "SOURCE_ARCHIVE_PATH_INVALID",
    "SOURCE_ARCHIVE_PATH_CONFLICT", "SOURCE_ARCHIVE_LINK_OR_SPECIAL_FILE",
    "SOURCE_ARCHIVE_ENCRYPTED", "SOURCE_ARCHIVE_COMPRESSION_UNSUPPORTED",
    "SOURCE_ARCHIVE_METADATA_UNSUPPORTED", "SOURCE_ARCHIVE_NESTED", "SOURCE_SENSITIVE_CONTENT",
    "SOURCE_TEXT_TOO_LARGE", "SOURCE_READABLE_LIMIT", "SOURCE_NO_READABLE_FILES",
    "SOURCE_MEMBER_TOO_LARGE",
})


class SourceArchiveError(ValueError):
    """A safe constant code; never accepts source or parser exception text."""

    def __init__(self, code: str = "SOURCE_ARCHIVE_INVALID") -> None:
        self.code = code if code in _ERROR_CODES else "SOURCE_ARCHIVE_INVALID"
        super().__init__(self.code)


_KNOWN_CREDENTIAL = re.compile(
    r"(?:\bsk-(?:proj-)?[A-Za-z0-9_-]{8,}\b|\bAIza[0-9A-Za-z_-]{20,}\b|"
    r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{20,}\b|"
    r"\bgithub_pat_[A-Za-z0-9_]{20,}\b|\bxox[baprs]-[A-Za-z0-9-]{10,}\b|"
    r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b|"
    r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|"
    r"\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}|"
    r"\b[a-z][a-z0-9+.-]{0,31}://[^\s/@:]+:[^\s/@]+@)",
    re.IGNORECASE,
)
_CREDENTIAL_ASSIGNMENT = (
    r"(?<!\w)[\"']?(?:[a-z0-9]{1,32}[_-]){0,4}(?:api[_-]?key|access[_-]?token|"
    r"refresh[_-]?token|auth[_-]?token|session[_-]?token|client[_-]?secret|"
    r"secret|password|passwd|credential|private[_-]?key|token|authorization|cookie)[\"']?"
    r"\s*(?::\s*(?:str|bytes)(?:\s*\|\s*None)?\s*)?[:=]\s*"
)
_SENSITIVE_LITERAL = re.compile(
    _CREDENTIAL_ASSIGNMENT + r"([rubf]{0,2})([\"'])([^\r\n]{0,4096}?)\2", re.IGNORECASE
)
_SENSITIVE_MULTILINE = re.compile(
    _CREDENTIAL_ASSIGNMENT + r"[rubf]{0,2}(?:\"\"\"|''')", re.IGNORECASE
)
_PURE_REFERENCE_FSTRING = re.compile(r"\{\s*[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*\s*\}")
_SENSITIVE_BARE = re.compile(
    # MULTILINE already restarts at every LF. A prefix which also consumes LF
    # rescans every suffix of a blank-line run. Keep other supported whitespace
    # and cross-line key/= /value spacing, but never consume LF in this prefix.
    r"(?im)^[^\S\n]*(?:[a-z0-9]{1,32}[_-]){0,4}(?:api[_-]?key|access[_-]?token|client[_-]?secret|"
    r"password|passwd|private[_-]?key|secret|token|credential)\s*[:=]\s*([A-Za-z0-9_./+~=-]{8,})\s*$"
)
_EMAIL = re.compile(r"(?i)(?<![\w.%+-])[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}(?![\w.-])")
_PHONE = re.compile(r"(?<!\w)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\w)|(?<!\w)\+\d{1,3}(?:[-. ]?\d){7,14}(?!\w)")
_SSN = re.compile(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)")


def contains_sensitive_source(text: str) -> bool:
    """Check common sensitive patterns without echoing or rewriting the input.

    A variable reference or type annotation (``token: str``) is not a credential.
    Nonempty quoted literals assigned to credential names are rejected even if
    the uploader intended them as synthetic examples.
    """

    if any(pattern.search(text) for pattern in (_KNOWN_CREDENTIAL, _EMAIL, _PHONE, _SSN)):
        return True
    if _SENSITIVE_MULTILINE.search(text):
        return True
    for match in _SENSITIVE_LITERAL.finditer(text):
        prefix, raw_value = match.group(1).lower(), match.group(3)
        # Braces alone do not make a credential dynamic: a hardcoded secret can
        # precede an interpolation. Only one plain variable/attribute reference
        # is exempt; no literal prefixes, format syntax or expressions execute.
        pure_reference = "f" in prefix and _PURE_REFERENCE_FSTRING.fullmatch(raw_value)
        if raw_value.strip() and not pure_reference:
            return True
    return bool(_SENSITIVE_BARE.search(text))


_LANGUAGES = {
    ".py": "python", ".pyi": "python-stub", ".js": "javascript", ".mjs": "javascript",
    ".cjs": "javascript", ".jsx": "javascript", ".ts": "typescript", ".tsx": "typescript",
    ".go": "go", ".rs": "rust", ".java": "java", ".kt": "kotlin", ".kts": "kotlin",
    ".c": "c", ".h": "c", ".cc": "cpp", ".cpp": "cpp", ".hpp": "cpp",
    ".cs": "csharp", ".rb": "ruby", ".php": "php", ".swift": "swift",
    ".sh": "shell", ".ps1": "powershell", ".sql": "sql", ".html": "html",
    ".css": "css", ".scss": "scss", ".vue": "vue", ".svelte": "svelte",
    ".md": "markdown", ".rst": "text", ".txt": "text", ".toml": "toml",
    ".yaml": "yaml", ".yml": "yaml", ".json": "json", ".xml": "xml",
    ".ini": "ini", ".cfg": "ini", ".graphql": "graphql", ".gql": "graphql",
}
_NAMED_TEXT_FILES = {
    "dockerfile": "dockerfile", "makefile": "makefile", "license": "text",
    "readme": "text", ".gitignore": "text", ".dockerignore": "text",
}
_ARCHIVE_SUFFIXES = frozenset({
    ".zip", ".tar", ".gz", ".tgz", ".bz2", ".tbz", ".tbz2", ".xz", ".txz",
    ".7z", ".rar", ".whl", ".jar", ".war", ".ear", ".egg", ".zst", ".zstd",
    ".lz", ".lzma", ".lz4", ".cab", ".iso", ".a", ".ar", ".deb", ".rpm",
})
_ARCHIVE_MAGIC = (
    b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08", b"\x1f\x8b", b"BZh",
    b"\xfd7zXZ\x00", b"7z\xbc\xaf\x27\x1c", b"Rar!\x1a\x07", b"MSCF",
    b"\x28\xb5\x2f\xfd", b"\x04\x22\x4d\x18", b"!<arch>\n",
)
_SENSITIVE_COMPONENT = re.compile(
    r"(?i)^(?:\.env(?:\..*)?|\.aws|\.ssh|\.gnupg|\.npmrc|\.pypirc|\.netrc|"
    r"\.git-credentials|(?:credentials?|secrets?|private[_-]?keys?)(?:\..*)?|"
    r"id_(?:rsa|dsa|ecdsa|ed25519)(?:\..*)?)$"
)
_SECRET_SUFFIXES = frozenset({".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".kdbx"})
_EXCLUDED_DIRECTORIES = frozenset({
    ".git", ".hg", ".svn", "__pycache__", ".venv", "venv", "node_modules",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", "dist", "build", "vendor",
})
_DEVICE = re.compile(r"(?i)^(?:con|prn|aux|nul|clock\$|conin\$|conout\$|com[1-9]|lpt[1-9])(?:\.|$)")


def _checked_path(info: zipfile.ZipInfo) -> tuple[str, bool]:
    original = info.orig_filename
    if (not original or len(original) > MAX_PATH_CHARACTERS or "\\" in original
            or original.startswith("/") or any(char in original for char in '<>:"|?*')
            or any(unicodedata.category(char).startswith("C") for char in original)):
        raise SourceArchiveError("SOURCE_ARCHIVE_PATH_INVALID")
    directory = original.endswith("/")
    path = unicodedata.normalize("NFC", original[:-1] if directory else original)
    parts = path.split("/")
    compatibility_parts = [unicodedata.normalize("NFKC", part) for part in parts]
    if len(parts) > MAX_PATH_DEPTH or any(
        not part or part in {".", ".."} or part[-1] in {" ", "."}
        or any(char in part for char in '/\\<>:"|?*') or _DEVICE.match(part)
        for part in compatibility_parts
    ):
        raise SourceArchiveError("SOURCE_ARCHIVE_PATH_INVALID")
    if contains_sensitive_source(path) or any(
        _SENSITIVE_COMPONENT.match(part) or PurePosixPath(part).suffix.lower() in _SECRET_SUFFIXES
        for part in compatibility_parts
    ):
        raise SourceArchiveError("SOURCE_SENSITIVE_CONTENT")
    return path, directory


def _check_metadata(info: zipfile.ZipInfo, directory: bool) -> None:
    if info.flag_bits & (0x01 | 0x40):
        raise SourceArchiveError("SOURCE_ARCHIVE_ENCRYPTED")
    if info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}:
        raise SourceArchiveError("SOURCE_ARCHIVE_COMPRESSION_UNSUPPORTED")
    kind = stat.S_IFMT(info.external_attr >> 16)
    if (kind not in {0, stat.S_IFREG, stat.S_IFDIR}
            or (kind == stat.S_IFDIR and not directory)
            or (kind == stat.S_IFREG and directory)
            or info.external_attr & (0x40 | 0x400)):
        raise SourceArchiveError("SOURCE_ARCHIVE_LINK_OR_SPECIAL_FILE")
    if directory and info.file_size:
        raise SourceArchiveError("SOURCE_ARCHIVE_INVALID")
    _check_extra(info.extra)


def _check_extra(extra: bytes) -> None:
    offset = 0
    while offset < len(extra):
        if offset + 4 > len(extra):
            raise SourceArchiveError("SOURCE_ARCHIVE_METADATA_UNSUPPORTED")
        tag, length = struct.unpack_from("<HH", extra, offset)
        offset += 4 + length
        # Timestamps and numeric uid/gid only. In particular, no Unix link or
        # alternate Unicode filename records and no ZIP64 (unneeded at 50 MiB).
        if tag not in {0x5455, 0x7875, 0x000A} or offset > len(extra):
            raise SourceArchiveError("SOURCE_ARCHIVE_METADATA_UNSUPPORTED")


def _check_local_header(data: bytes, info: zipfile.ZipInfo) -> None:
    start = info.header_offset
    if start < 0 or start + 30 > len(data):
        raise SourceArchiveError("SOURCE_ARCHIVE_INVALID")
    header = struct.unpack_from("<4s5H3I2H", data, start)
    if header[0] != b"PK\x03\x04":
        raise SourceArchiveError("SOURCE_ARCHIVE_INVALID")
    flags, method = header[2:4]
    if flags & (0x01 | 0x40):
        raise SourceArchiveError("SOURCE_ARCHIVE_ENCRYPTED")
    if flags != info.flag_bits or method != info.compress_type:
        raise SourceArchiveError("SOURCE_ARCHIVE_INVALID")
    if not flags & 0x08 and header[6:9] != (info.CRC, info.compress_size, info.file_size):
        raise SourceArchiveError("SOURCE_ARCHIVE_INVALID")
    name_length, extra_length = header[9:11]
    extra_start = start + 30 + name_length
    if extra_start + extra_length > len(data):
        raise SourceArchiveError("SOURCE_ARCHIVE_INVALID")
    raw_name = data[start + 30:extra_start]
    if raw_name.decode("utf-8" if flags & 0x800 else "cp437") != info.orig_filename:
        raise SourceArchiveError("SOURCE_ARCHIVE_INVALID")
    _check_extra(data[extra_start:extra_start + extra_length])


def _check_namespace(entries: list[tuple[zipfile.ZipInfo, str, bool]]) -> None:
    declared: set[str] = set()
    namespace: dict[str, tuple[str, bool]] = {}
    for _, path, directory in entries:
        key = unicodedata.normalize("NFKC", path).casefold()
        if key in declared:
            raise SourceArchiveError("SOURCE_ARCHIVE_PATH_CONFLICT")
        declared.add(key)
        parts = path.split("/")
        for index in range(1, len(parts) + 1):
            prefix = "/".join(parts[:index])
            prefix_key = unicodedata.normalize("NFKC", prefix).casefold()
            is_directory = index < len(parts) or directory
            previous = namespace.get(prefix_key)
            if previous is not None and previous != (prefix, is_directory):
                raise SourceArchiveError("SOURCE_ARCHIVE_PATH_CONFLICT")
            namespace[prefix_key] = (prefix, is_directory)


def _make_chunks(file: SourceFile) -> list[SourceChunk]:
    result: list[SourceChunk] = []
    lines = file.content.splitlines(keepends=True)
    start = 1
    buffered = ""
    for line_number, line in enumerate(lines, start=1):
        if buffered and len(buffered) + len(line) > MAX_CHUNK_CHARACTERS:
            result.append(_chunk(file, start, line_number - 1, buffered))
            start, buffered = line_number, ""
        buffered += line
    if buffered:
        result.append(_chunk(file, start, len(lines), buffered))
    return result


def _chunk(file: SourceFile, start: int, end: int, content: str) -> SourceChunk:
    identity = f"{file.path}\0{file.sha256}\0{start}\0{end}".encode("utf-8")
    return SourceChunk(
        evidence_id="SRC-" + hashlib.sha256(identity).hexdigest(),
        path=file.path, start_line=start, end_line=end, content=content,
    )


def inspect_source_archive(data: bytes) -> SourceSnapshot:
    """Validate an in-memory ZIP and freeze only eligible, screened text.

    Limits are constants, never values supplied by the archive or upload form.
    No filesystem, import, shell, package-manager, or network action occurs.
    """

    if len(data) > MAX_ARCHIVE_BYTES:
        raise SourceArchiveError("SOURCE_ARCHIVE_TOO_LARGE")
    if not data.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        raise SourceArchiveError("SOURCE_ARCHIVE_INVALID")
    try:
        return _inspect(data)
    except SourceArchiveError:
        raise
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError, ValueError,
            struct.error, EOFError, zlib.error):
        raise SourceArchiveError("SOURCE_ARCHIVE_INVALID") from None


def _inspect(data: bytes) -> SourceSnapshot:
    files: list[SourceFile] = []
    excluded: list[ExcludedSourceFile] = []
    readable_bytes = 0
    # ZipFile accepts ignored trailing bytes. Reject them so validation has one
    # unambiguous archive boundary rather than an unchecked appended payload.
    end_record = data.rfind(b"PK\x05\x06", max(0, len(data) - 65557))
    if end_record < 0 or end_record + 22 > len(data):
        raise SourceArchiveError("SOURCE_ARCHIVE_INVALID")
    comment_length = struct.unpack_from("<H", data, end_record + 20)[0]
    if end_record + 22 + comment_length != len(data):
        raise SourceArchiveError("SOURCE_ARCHIVE_INVALID")
    _preflight_central_directory(data, end_record)
    with zipfile.ZipFile(io.BytesIO(data), "r") as archive:
        members = archive.infolist()
        if len(members) > MAX_ARCHIVE_MEMBERS:
            raise SourceArchiveError("SOURCE_ARCHIVE_TOO_MANY_MEMBERS")
        if sum(info.file_size for info in members) > MAX_UNCOMPRESSED_BYTES:
            raise SourceArchiveError("SOURCE_ARCHIVE_EXPANSION_LIMIT")
        entries: list[tuple[zipfile.ZipInfo, str, bool]] = []
        for info in members:
            path, directory = _checked_path(info)
            _check_metadata(info, directory)
            _check_local_header(data, info)
            if info.file_size > MAX_MEMBER_BYTES:
                raise SourceArchiveError("SOURCE_MEMBER_TOO_LARGE")
            if info.file_size > max(1, info.compress_size) * MAX_COMPRESSION_RATIO:
                raise SourceArchiveError("SOURCE_ARCHIVE_RATIO_LIMIT")
            if PurePosixPath(path).suffix.lower() in _ARCHIVE_SUFFIXES:
                raise SourceArchiveError("SOURCE_ARCHIVE_NESTED")
            entries.append((info, path, directory))
        _check_namespace(entries)
        for info, path, directory in sorted(entries, key=lambda entry: entry[1]):
            if directory:
                continue
            with archive.open(info, "r") as member:
                content_bytes = member.read(MAX_MEMBER_BYTES + 1)
            if len(content_bytes) != info.file_size or len(content_bytes) > MAX_MEMBER_BYTES:
                raise SourceArchiveError("SOURCE_ARCHIVE_EXPANSION_LIMIT")
            if (content_bytes.startswith(_ARCHIVE_MAGIC)
                    or content_bytes[257:262] == b"ustar"):
                raise SourceArchiveError("SOURCE_ARCHIVE_NESTED")
            # Scan even unsupported files; no unchecked text/path is retained.
            # An all-NUL binary has no characters matching any sensitive pattern.
            # Keep complete-member screening for every other value; never use
            # finite regex overlap which could miss a long email/URL candidate.
            if content_bytes.strip(b"\0") and contains_sensitive_source(content_bytes.decode("utf-8", errors="replace")):
                raise SourceArchiveError("SOURCE_SENSITIVE_CONTENT")
            parts = path.split("/")
            if any(part.casefold() in _EXCLUDED_DIRECTORIES for part in parts[:-1]):
                excluded.append(ExcludedSourceFile(path=path, reason="GENERATED_OR_VENDOR_DIRECTORY"))
                continue
            language = _LANGUAGES.get(PurePosixPath(path).suffix.lower())
            language = language or _NAMED_TEXT_FILES.get(parts[-1].casefold())
            if language is None:
                excluded.append(ExcludedSourceFile(path=path, reason="UNSUPPORTED_FORMAT"))
                continue
            if len(content_bytes) > MAX_TEXT_FILE_BYTES:
                raise SourceArchiveError("SOURCE_TEXT_TOO_LARGE")
            try:
                content = content_bytes.decode("utf-8")
            except UnicodeDecodeError:
                excluded.append(ExcludedSourceFile(path=path, reason="NOT_UTF8_TEXT"))
                continue
            if any((unicodedata.category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"}
                    and char not in "\r\n\t\ufeff") for char in content):
                excluded.append(ExcludedSourceFile(path=path, reason="BINARY_OR_CONTROL_CHARACTERS"))
                continue
            if any(len(line) > MAX_CHUNK_CHARACTERS for line in content.splitlines(keepends=True)):
                excluded.append(ExcludedSourceFile(path=path, reason="LINE_EXCEEDS_CHUNK_LIMIT"))
                continue
            readable_bytes += len(content_bytes)
            if readable_bytes > MAX_READABLE_BYTES:
                raise SourceArchiveError("SOURCE_READABLE_LIMIT")
            files.append(SourceFile(
                path=path, sha256=hashlib.sha256(content_bytes).hexdigest(),
                language=language, content=content, line_count=len(content.splitlines()),
            ))
    if not files or not any(file.content for file in files):
        raise SourceArchiveError("SOURCE_NO_READABLE_FILES")
    return SourceSnapshot(
        archive_sha256=hashlib.sha256(data).hexdigest(), files=files,
        chunks=[chunk for file in files for chunk in _make_chunks(file)], excluded=excluded,
    )


def _preflight_central_directory(data: bytes, end_record: int) -> None:
    """Bound metadata before ZipFile allocates a ZipInfo for every entry.

    The claimed EOCD member count alone is not trustworthy: ZipFile consumes
    the actual central directory. Walking its fixed headers without creating
    member objects rejects a 50 MiB metadata bomb before that allocation.
    """
    _, disk, central_disk, disk_members, declared_members, central_size, offset, _ = (
        struct.unpack_from("<4s4H2IH", data, end_record)
    )
    if disk or central_disk or disk_members != declared_members:
        raise SourceArchiveError("SOURCE_ARCHIVE_INVALID")
    if declared_members > MAX_ARCHIVE_MEMBERS:
        raise SourceArchiveError("SOURCE_ARCHIVE_TOO_MANY_MEMBERS")
    central_end = offset + central_size
    if central_end != end_record or offset < 0:
        raise SourceArchiveError("SOURCE_ARCHIVE_INVALID")
    cursor = offset
    count = 0
    expanded = 0
    oversized_member = False
    while cursor < central_end:
        if cursor + 46 > central_end or data[cursor:cursor + 4] != b"PK\x01\x02":
            raise SourceArchiveError("SOURCE_ARCHIVE_INVALID")
        count += 1
        if count > MAX_ARCHIVE_MEMBERS:
            raise SourceArchiveError("SOURCE_ARCHIVE_TOO_MANY_MEMBERS")
        name_size, extra_size, comment_size = struct.unpack_from("<3H", data, cursor + 28)
        if name_size > MAX_PATH_CHARACTERS * 4:
            raise SourceArchiveError("SOURCE_ARCHIVE_PATH_INVALID")
        file_size = struct.unpack_from("<I", data, cursor + 24)[0]
        expanded += file_size
        oversized_member = oversized_member or file_size > MAX_MEMBER_BYTES
        cursor += 46 + name_size + extra_size + comment_size
        if cursor > central_end:
            raise SourceArchiveError("SOURCE_ARCHIVE_INVALID")
    if count != declared_members:
        raise SourceArchiveError("SOURCE_ARCHIVE_INVALID")
    if expanded > MAX_UNCOMPRESSED_BYTES:
        raise SourceArchiveError("SOURCE_ARCHIVE_EXPANSION_LIMIT")
    if oversized_member:
        raise SourceArchiveError("SOURCE_MEMBER_TOO_LARGE")
