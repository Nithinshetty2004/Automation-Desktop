import io
import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from dotenv.parser import parse_stream

from .access import AccessSession, Level
from .applog import AppLogger
from .files import DEFAULT_BACKUP_LIMIT, atomic_write_text, create_verified_backup, file_signature

CHROME_RESTART_KEYS = frozenset({"DEBUG_PORT", "CHROME_PROFILE_DIR", "CHROME_PATH"})
_CORRUPTED_SYS_DEED_RE = re.compile(r"^(?:SYS[-_]?\d+)+DEED_NO$", re.IGNORECASE)


class FieldType(str, Enum):
    BOOL = "bool"
    INT = "int"
    FLOAT = "float"
    ENUM = "enum"
    LIST = "list"
    STR = "str"


class EnvError(RuntimeError):
    """Base error for EnvService operations."""


class EnvValidationError(EnvError):
    """Raised when one or more .env fields fail validation."""

    def __init__(self, errors: dict[str, str]):
        self.errors = dict(errors)
        summary = "; ".join(f"{k}: {v}" for k, v in errors.items())
        super().__init__(f"Environment validation failed: {summary}")


class ExternalModificationError(EnvError):
    """Raised when .env changed on disk after it was loaded."""


class AuthorizationError(EnvError):
    """Raised when editing a protected field without required access."""


@dataclass(frozen=True)
class FieldSpec:
    key: str
    field_type: FieldType = FieldType.STR
    choices: tuple[str, ...] = ()
    default: str = ""
    is_secret: bool = False
    protected_level: Level | None = None
    min_value: float | None = None
    max_value: float | None = None
    allow_empty: bool = True
    digits_only: bool = False
    list_choices: tuple[str, ...] = ()
    uppercase_items: bool = False
    chrome_setting: bool = False
    description: str = ""
    from_example: bool = False


@dataclass
class EnvBinding:
    raw: str
    key: str | None
    value: str | None
    error: bool = False


@dataclass
class EnvDocument:
    path: Path
    bindings: list[EnvBinding]
    values: dict[str, str]
    signature: tuple[bool, int, int, str]
    newline: str = "\n"

    @property
    def ordered_keys(self) -> list[str]:
        seen = []
        for b in self.bindings:
            if b.key is not None and b.key not in seen:
                seen.append(b.key)
        return seen


@dataclass
class EnvChange:
    key: str
    old_value: str | None
    new_value: str | None
    is_secret: bool = False

    def display_line(self) -> str:
        if self.is_secret:
            old_txt = "(empty)" if not self.old_value else "********"
            new_txt = "(empty)" if not self.new_value else "********"
            return f"{self.key}: {old_txt} -> {new_txt}"
        old_txt = "(unset)" if self.old_value is None else repr(self.old_value)
        new_txt = "(removed)" if self.new_value is None else repr(self.new_value)
        return f"{self.key}: {old_txt} -> {new_txt}"


KNOWN_SPECS: dict[str, FieldSpec] = {
    "PORTAL_USERNAME": FieldSpec(
        "PORTAL_USERNAME", FieldType.STR,
        description="Portal login username",
    ),
    "PORTAL_PASSWORD": FieldSpec(
        "PORTAL_PASSWORD", FieldType.STR, is_secret=True,
        description="Portal login password",
    ),
    "AUTO_SUBMIT": FieldSpec(
        "AUTO_SUBMIT", FieldType.BOOL, default="false",
        description="Automatically submit deeds when filled cleanly",
    ),
    "MAX_DEEDS": FieldSpec(
        "MAX_DEEDS", FieldType.INT, default="1", min_value=0, allow_empty=False,
        description="Maximum deeds per run (0 = unlimited)",
    ),
    "AUTO_CAPTCHA": FieldSpec(
        "AUTO_CAPTCHA", FieldType.BOOL, default="false",
        description="Use OCR to autofill login CAPTCHA",
    ),
    "ALLOW_REVIEW_SUBMIT": FieldSpec(
        "ALLOW_REVIEW_SUBMIT", FieldType.BOOL, default="false",
        description="Allow auto-submit even when review notes are present",
    ),
    "LIST_ORDER": FieldSpec(
        "LIST_ORDER", FieldType.LIST, default="P,I", allow_empty=False,
        list_choices=("P", "I"), uppercase_items=True,
        description="Comma-separated deed lists to process (P, I)",
    ),
    "RETRY_NEEDS_REVIEW": FieldSpec(
        "RETRY_NEEDS_REVIEW", FieldType.BOOL, default="false",
        description="Retry volumes previously parked as needs_review",
    ),
    "MAX_VOLUMES": FieldSpec(
        "MAX_VOLUMES", FieldType.INT, default="0", min_value=0, allow_empty=False,
        description="Maximum volumes per run (0 = unlimited)",
    ),
    "ONLY_VOLUMES": FieldSpec(
        "ONLY_VOLUMES", FieldType.LIST, default="", allow_empty=True, digits_only=True,
        description="Comma-separated volume numbers (digits only, empty = all)",
    ),
    "ONLY_YEAR": FieldSpec(
        "ONLY_YEAR", FieldType.LIST, default="", allow_empty=True, digits_only=True,
        description="Comma-separated volume year(s) to filter worklist (digits only, empty = latest/all)",
    ),
    "DEED_NO": FieldSpec(
        "DEED_NO", FieldType.INT, default="", min_value=1, allow_empty=True,
        description="Optional single deed number to process instead of full worklist (empty = normal)",
    ),
    "CONTINUE_AFTER_DEED": FieldSpec(
        "CONTINUE_AFTER_DEED", FieldType.BOOL, default="false",
        description="Continue normal worklist processing after specific DEED_NO is submitted",
    ),
    "THANA_FUZZY_MIN": FieldSpec(
        "THANA_FUZZY_MIN", FieldType.FLOAT, default="0.82", min_value=0.0, max_value=1.0, allow_empty=False,
        description="Minimum fuzzy match confidence (0.0 - 1.0)",
    ),
    "THANA_FUZZY_MARGIN": FieldSpec(
        "THANA_FUZZY_MARGIN", FieldType.FLOAT, default="0.05", min_value=0.0, max_value=1.0, allow_empty=False,
        description="Minimum margin over runner-up village match (0.0 - 1.0)",
    ),
    "SEARCH_INDEX_TIMEOUT_MS": FieldSpec(
        "SEARCH_INDEX_TIMEOUT_MS", FieldType.INT, default="45000", min_value=1, allow_empty=False,
        description="Timeout in ms waiting for Search Index page",
    ),
    "LOGIN_BUTTON_SELECTOR": FieldSpec(
        "LOGIN_BUTTON_SELECTOR", FieldType.STR, default="#btn",
        description="CSS selector for portal login button",
    ),
    "SYSTEM_ID": FieldSpec(
        "SYSTEM_ID", FieldType.STR, default="", protected_level=Level.ADMIN,
        description="System identifier (Admin/Master access required to change)",
    ),
    "ON_VOLUME_FAILURE": FieldSpec(
        "ON_VOLUME_FAILURE", FieldType.ENUM, choices=("stop", "continue"), default="stop",
        description="Behavior when a volume fails all retry attempts",
    ),
    "DEBUG_PORT": FieldSpec(
        "DEBUG_PORT", FieldType.INT, default="9222", min_value=1, max_value=65535, allow_empty=False,
        chrome_setting=True, description="Chrome remote debugging port (restarts Chrome on change)",
    ),
    "CHROME_PROFILE_DIR": FieldSpec(
        "CHROME_PROFILE_DIR", FieldType.STR, default="chrome_profile",
        chrome_setting=True, description="Chrome user data directory (restarts Chrome on change)",
    ),
    "CHROME_PATH": FieldSpec(
        "CHROME_PATH", FieldType.STR, default="",
        chrome_setting=True, description="Path to chrome.exe (restarts Chrome on change)",
    ),
    "PORTAL_URL": FieldSpec("PORTAL_URL", FieldType.STR, default="https://enibandhan.bihar.gov.in"),
    "OUT_DIR": FieldSpec("OUT_DIR", FieldType.STR, default="downloads"),
    "RETURNED_DIR": FieldSpec("RETURNED_DIR", FieldType.STR, default="returned_data"),
    "WORKLIST_FILE": FieldSpec("WORKLIST_FILE", FieldType.STR, default="worklist.xlsx"),
    "THANA_FILE": FieldSpec("THANA_FILE", FieldType.STR, default="THANA_NO.xlsx"),
    "THANA_SHEET": FieldSpec("THANA_SHEET", FieldType.STR, default=""),
    "TIMEOUT_MS": FieldSpec("TIMEOUT_MS", FieldType.INT, default="30000", min_value=1, allow_empty=False),
    "LOGIN_WAIT_SECONDS": FieldSpec("LOGIN_WAIT_SECONDS", FieldType.INT, default="300", min_value=1, allow_empty=False),
    "LOGIN_ATTEMPTS": FieldSpec("LOGIN_ATTEMPTS", FieldType.INT, default="3", min_value=1, allow_empty=False),
    "MAX_FAILURES": FieldSpec("MAX_FAILURES", FieldType.INT, default="3", min_value=1, allow_empty=False),
    "MAX_RELOGINS": FieldSpec("MAX_RELOGINS", FieldType.INT, default="5", min_value=0, allow_empty=False),
    "VOLUME_ATTEMPTS": FieldSpec("VOLUME_ATTEMPTS", FieldType.INT, default="3", min_value=1, allow_empty=False),
    "NOT_FOUND_ATTEMPTS": FieldSpec("NOT_FOUND_ATTEMPTS", FieldType.INT, default="2", min_value=1, allow_empty=False),
    "MAX_DEED_ATTEMPTS": FieldSpec("MAX_DEED_ATTEMPTS", FieldType.INT, default="3", min_value=1, allow_empty=False),
    "LEGACY_JSON_FALLBACK": FieldSpec("LEGACY_JSON_FALLBACK", FieldType.BOOL, default="true"),
    "PROCESSOR_DIR": FieldSpec("PROCESSOR_DIR", FieldType.STR, default="data_process"),
    "PROCESSOR_TIMEOUT_SECONDS": FieldSpec("PROCESSOR_TIMEOUT_SECONDS", FieldType.INT, default="300", min_value=1, allow_empty=False),
    "PROCESSOR_ATTEMPTS": FieldSpec("PROCESSOR_ATTEMPTS", FieldType.INT, default="2", min_value=1, allow_empty=False),
    "PROCESSOR_PYTHON": FieldSpec("PROCESSOR_PYTHON", FieldType.STR, default=""),
    "GEMINI_API_KEY": FieldSpec(
        "GEMINI_API_KEY", FieldType.STR, is_secret=True, protected_level=Level.SYSTEM,
        description="Gemini API key (System or Master access key required to reveal, copy, modify, or clear an existing key)",
    ),
    "GEMINI_MODEL": FieldSpec("GEMINI_MODEL", FieldType.STR, default="gemini-3.8-flash"),
    "CACHE_PROMPT": FieldSpec("CACHE_PROMPT", FieldType.BOOL, default="true"),
    "CACHE_HOURS": FieldSpec("CACHE_HOURS", FieldType.FLOAT, default="1", min_value=0.001, allow_empty=False),
    "BATCH_CHUNK_SIZE": FieldSpec("BATCH_CHUNK_SIZE", FieldType.INT, default="50", min_value=1, allow_empty=False),
}

_SECRET_PATTERN = re.compile(r"(PASSWORD|API_KEY|SECRET|TOKEN|PRIVATE_KEY|ACCESS_KEY)", re.IGNORECASE)
_BOOL_TRUE = {"1", "true", "yes"}
_BOOL_FALSE = {"0", "false", "no"}


def is_secret_key(key: str, spec: FieldSpec | None = None) -> bool:
    if spec is not None and spec.is_secret:
        return True
    return bool(_SECRET_PATTERN.search(key))


def parse_env_text(raw_text: str, path: Path | None = None, signature: tuple | None = None) -> EnvDocument:
    bindings: list[EnvBinding] = []
    values: dict[str, str] = {}
    for b in parse_stream(io.StringIO(raw_text)):
        bindings.append(EnvBinding(raw=b.original.string, key=b.key, value=b.value, error=b.error))
        if b.key is not None and not b.error:
            values[b.key] = "" if b.value is None else b.value
    newline = "\r\n" if "\r\n" in raw_text else "\n"
    return EnvDocument(
        path=Path(path) if path else Path(".env"),
        bindings=bindings,
        values=values,
        signature=signature or (False, 0, 0, ""),
        newline=newline,
    )


def infer_spec_from_example(key: str, example_val: str) -> FieldSpec:
    if key in KNOWN_SPECS:
        spec = KNOWN_SPECS[key]
        return FieldSpec(
            key=spec.key,
            field_type=spec.field_type,
            choices=spec.choices,
            default=example_val if example_val != "" else spec.default,
            is_secret=spec.is_secret or is_secret_key(key),
            protected_level=spec.protected_level,
            min_value=spec.min_value,
            max_value=spec.max_value,
            allow_empty=spec.allow_empty,
            digits_only=spec.digits_only,
            list_choices=spec.list_choices,
            uppercase_items=spec.uppercase_items,
            chrome_setting=spec.chrome_setting,
            description=spec.description,
            from_example=True,
        )
    low = example_val.strip().lower()
    if low in ("true", "false"):
        ftype = FieldType.BOOL
    elif re.fullmatch(r"\d+", example_val.strip()):
        ftype = FieldType.INT
    elif re.fullmatch(r"\d+\.\d+", example_val.strip()):
        ftype = FieldType.FLOAT
    elif "," in example_val:
        ftype = FieldType.LIST
    else:
        ftype = FieldType.STR
    return FieldSpec(
        key=key,
        field_type=ftype,
        default=example_val,
        is_secret=is_secret_key(key),
        allow_empty=True,
        from_example=True,
    )


def load_schema(example_path: Path | None) -> dict[str, FieldSpec]:
    """Build ordered schema dict using .env.example first, plus known project fields."""
    schema: dict[str, FieldSpec] = {}
    if example_path and Path(example_path).is_file():
        raw = Path(example_path).read_bytes().decode("utf-8-sig", errors="replace")
        doc = parse_env_text(raw, Path(example_path))
        for key in doc.ordered_keys:
            schema[key] = infer_spec_from_example(key, doc.values.get(key, ""))
    for key, spec in KNOWN_SPECS.items():
        if key not in schema:
            schema[key] = spec
    return schema


def normalize_bool(value: str) -> str:
    low = str(value).strip().lower()
    if low in _BOOL_TRUE:
        return "true"
    if low in _BOOL_FALSE:
        return "false"
    raise ValueError("Must be true or false")


def validate_field(spec: FieldSpec, value: str) -> str | None:
    """Validate `value` against `spec`. Returns an error string or None if valid."""
    text = "" if value is None else str(value).strip()
    ft = spec.field_type

    if ft == FieldType.BOOL:
        if text.lower() not in (_BOOL_TRUE | _BOOL_FALSE):
            return "Must be a boolean (true or false)."
        return None

    if ft == FieldType.INT:
        if not text:
            return None if spec.allow_empty else "Must be an integer."
        if not re.fullmatch(r"[+-]?\d+", text):
            return "Must be a whole number (integer)."
        num = int(text)
        if spec.min_value is not None and num < spec.min_value:
            return f"Must be >= {int(spec.min_value)}."
        if spec.max_value is not None and num > spec.max_value:
            return f"Must be <= {int(spec.max_value)}."
        return None

    if ft == FieldType.FLOAT:
        if not text:
            return None if spec.allow_empty else "Must be a decimal number."
        try:
            num = float(text)
        except ValueError:
            return "Must be a valid number."
        if num != num or num in (float("inf"), float("-inf")):
            return "Must be a finite number."
        if spec.min_value is not None and num < spec.min_value:
            return f"Must be >= {spec.min_value}."
        if spec.max_value is not None and num > spec.max_value:
            return f"Must be <= {spec.max_value}."
        return None

    if ft == FieldType.ENUM:
        if not text and spec.allow_empty:
            return None
        if text not in spec.choices:
            choices_str = ", ".join(spec.choices)
            return f"Must be one of: {choices_str}."
        return None

    if ft == FieldType.LIST:
        if not text:
            return None if spec.allow_empty else "List cannot be empty."
        raw_parts = text.split(",")
        items = [p.strip() for p in raw_parts]
        if any(not p for p in items):
            return "Remove empty items or extra commas."
        if spec.digits_only:
            bad = [p for p in items if not p.isdigit()]
            if bad:
                return f"Must contain digits only (invalid: {', '.join(bad)})."
        if spec.list_choices:
            normalized = [p.upper() if spec.uppercase_items else p for p in items]
            bad = [p for p in normalized if p not in spec.list_choices]
            if bad:
                allowed = ", ".join(spec.list_choices)
                return f"Only {allowed} allowed (invalid: {', '.join(bad)})."
            if len(set(normalized)) != len(normalized):
                return "Duplicate entries are not allowed."
        return None

    # STR
    if "\n" in str(value) or "\r" in str(value):
        return "Multi-line values are not supported."
    if not text and not spec.allow_empty:
        return "Value cannot be empty."
    return None


def normalize_for_save(spec: FieldSpec | None, value: str) -> str:
    text = "" if value is None else str(value)
    if spec is None:
        return text
    if spec.field_type == FieldType.BOOL:
        return normalize_bool(text)
    if spec.field_type == FieldType.INT:
        return str(int(text.strip())) if text.strip() else ""
    if spec.field_type == FieldType.LIST:
        parts = [p.strip() for p in text.split(",") if p.strip()]
        if spec.digits_only:
            parts = [str(int(p)) for p in parts]
        elif spec.uppercase_items:
            parts = [p.upper() for p in parts]
        return ",".join(parts)
    if spec.field_type == FieldType.ENUM:
        return text.strip()
    return text


_ASSIGN_RE = re.compile(
    r"^([^\S\r\n]*(?:export[^\S\r\n]+)?(?:'[^']+'|[^=\#\s]+)[^\S\r\n]*=[^\S\r\n]*)(.*?)(\r\n|\n|\r)?$",
    re.DOTALL,
)
_INLINE_COMMENT_RE = re.compile(r"([^\S\r\n]+#[^\r\n]*)$")


def _format_env_value(value: str, preferred_quote: str = '"') -> str:
    if preferred_quote == "'" and "'" not in value and "\n" not in value and "\r" not in value:
        return f"'{value}'"
    if preferred_quote == "" and value != "" and not re.search(r"[\s#'\"\\]", value):
        return value
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _replace_binding_line(raw: str, new_value: str) -> str:
    match = _ASSIGN_RE.match(raw)
    if not match:
        key_part = raw.split("=", 1)[0]
        eol = "\r\n" if raw.endswith("\r\n") else ("\n" if raw.endswith("\n") else "")
        return f"{key_part}={_format_env_value(new_value)}{eol}"

    prefix, rhs, eol = match.group(1), match.group(2), match.group(3) or ""
    rhs_stripped = rhs.strip()
    preferred_quote = '"'
    inline_comment = ""

    if rhs_stripped.startswith("'"):
        preferred_quote = "'"
        end_idx = re.search(r"(?<!\\)'", rhs_stripped[1:])
        if end_idx:
            tail = rhs_stripped[1 + end_idx.end():]
            m_com = _INLINE_COMMENT_RE.match(tail)
            if m_com:
                inline_comment = m_com.group(1)
    elif rhs_stripped.startswith('"'):
        preferred_quote = '"'
        end_idx = re.search(r'(?<!\\)"', rhs_stripped[1:])
        if end_idx:
            tail = rhs_stripped[1 + end_idx.end():]
            m_com = _INLINE_COMMENT_RE.match(tail)
            if m_com:
                inline_comment = m_com.group(1)
    else:
        preferred_quote = ""
        m_com = re.search(r"([^\S\r\n]+#[^\r\n]*)$", rhs)
        if m_com:
            inline_comment = m_com.group(1)

    formatted = _format_env_value(new_value, preferred_quote=preferred_quote)
    return f"{prefix}{formatted}{inline_comment}{eol}"


def render_updated_env(
    document: EnvDocument,
    updated_values: dict[str, str],
    removed_keys: set[str] | None = None,
) -> str:
    """Render updated .env text preserving comments, blank lines, order, and formatting."""
    removed = set(removed_keys or ())
    last_index: dict[str, int] = {}
    for idx, b in enumerate(document.bindings):
        if b.key is not None:
            last_index[b.key] = idx

    out_parts: list[str] = []
    seen_keys: set[str] = set()

    for idx, b in enumerate(document.bindings):
        if b.key is None or b.error:
            out_parts.append(b.raw)
            continue

        key = b.key
        if key in removed:
            continue

        if idx == last_index[key] and key in updated_values:
            seen_keys.add(key)
            old_val = document.values.get(key)
            new_val = updated_values[key]
            if old_val == new_val:
                out_parts.append(b.raw)
            else:
                out_parts.append(_replace_binding_line(b.raw, new_val))
        else:
            out_parts.append(b.raw)

    # Ensure every non-final segment ends with a newline so keys can never concatenate onto one line
    for i in range(len(out_parts) - 1):
        if out_parts[i] and not out_parts[i].endswith(("\n", "\r")):
            out_parts[i] += document.newline

    # Append newly added keys cleanly before trailing blank lines if present
    added_lines = []
    for key, val in updated_values.items():
        if key not in seen_keys and key not in removed:
            formatted = _format_env_value(val, preferred_quote='"')
            added_lines.append(f"{key}={formatted}{document.newline}")

    if added_lines:
        trailing_blank = ""
        if out_parts and document.bindings and document.bindings[-1].key is None and not out_parts[-1].strip():
            trailing_blank = out_parts.pop()
        rendered_prefix = "".join(out_parts)
        if rendered_prefix and not rendered_prefix.endswith(("\n", "\r")):
            rendered_prefix += document.newline
        return rendered_prefix + "".join(added_lines) + trailing_blank

    return "".join(out_parts)


def _find_corrupted_deed_keys(doc: EnvDocument) -> list[str]:
    """Return legacy corrupted DEED_NO keys such as 'SYS-01SYS-01...DEED_NO'."""
    sid = (doc.values.get("SYSTEM_ID") or "").strip()
    bad: list[str] = []
    for key in doc.values:
        if key == "DEED_NO":
            continue
        if _CORRUPTED_SYS_DEED_RE.match(key):
            bad.append(key)
            continue
        if sid and len(sid) >= 2 and key.endswith("DEED_NO"):
            prefix = key[:-len("DEED_NO")]
            if prefix and len(prefix) % len(sid) == 0:
                reps = len(prefix) // len(sid)
                if prefix.casefold() == (sid * reps).casefold():
                    bad.append(key)
    return bad


def chrome_restart_required(old_values: dict[str, str], new_values: dict[str, str], home: Path) -> bool:
    """Return True only if DEBUG_PORT, CHROME_PROFILE_DIR, or CHROME_PATH effectively changed."""
    def _effective(values: dict[str, str]) -> tuple[str, str, str]:
        port = (values.get("DEBUG_PORT") or "9222").strip()
        prof_raw = (values.get("CHROME_PROFILE_DIR") or "chrome_profile").strip()
        prof = str((Path(home) / prof_raw).resolve()) if prof_raw else str((Path(home) / "chrome_profile").resolve())
        chrome_path = (values.get("CHROME_PATH") or "").strip()
        return (port, prof.casefold(), chrome_path.casefold())

    return _effective(old_values) != _effective(new_values)


class EnvService:
    """Loads, validates, previews, backs up, and atomically updates .env."""

    def __init__(
        self,
        env_path: Path,
        example_path: Path | None = None,
        backups_dir: Path | None = None,
        access_session: AccessSession | None = None,
        logger: AppLogger | None = None,
        backup_limit: int = DEFAULT_BACKUP_LIMIT,
    ):
        self.env_path = Path(env_path)
        self.example_path = Path(example_path) if example_path else None
        self.backups_dir = Path(backups_dir) if backups_dir else self.env_path.parent / "backups"
        self.access_session = access_session
        self.logger = logger
        self.backup_limit = backup_limit

    def schema(self) -> dict[str, FieldSpec]:
        return load_schema(self.example_path)

    def load(self) -> EnvDocument:
        sig = file_signature(self.env_path)
        if self.env_path.is_file():
            raw = self.env_path.read_bytes().decode("utf-8-sig", errors="replace")
            doc = parse_env_text(raw, path=self.env_path, signature=sig)
            corrupted = _find_corrupted_deed_keys(doc)
            if corrupted:
                doc = self._repair_corrupted_keys(doc, corrupted)
            return doc
        return EnvDocument(path=self.env_path, bindings=[], values={}, signature=sig, newline="\n")

    def _repair_corrupted_keys(self, doc: EnvDocument, corrupted_keys: list[str]) -> EnvDocument:
        """Remove legacy corrupted DEED_NO keys cleanly with a verified backup."""
        updated = dict(doc.values)
        current_deed = (updated.get("DEED_NO") or "").strip()
        if not current_deed:
            for key in corrupted_keys:
                candidate = (updated.get(key) or "").strip()
                if candidate and re.fullmatch(r"\d+", candidate):
                    updated["DEED_NO"] = candidate
                    break
        rendered = render_updated_env(doc, updated, removed_keys=set(corrupted_keys))
        try:
            backup_path = create_verified_backup(
                self.env_path,
                self.backups_dir,
                keep=self.backup_limit,
                tag="env_repair",
            )
            atomic_write_text(self.env_path, rendered, encoding="utf-8")
            new_sig = file_signature(self.env_path)
            if self.logger:
                self.logger.info(
                    f"Cleaned legacy corrupted .env key(s) ({', '.join(corrupted_keys)}); "
                    f"backup={backup_path.name if backup_path else 'none'}"
                )
            return parse_env_text(rendered, path=self.env_path, signature=new_sig)
        except Exception as exc:
            if self.logger:
                self.logger.warning(f"Could not auto-clean corrupted .env key(s): {exc}")
            return doc

    def check_external_modification(self, loaded_doc: EnvDocument) -> None:
        current_sig = file_signature(self.env_path)
        if current_sig != loaded_doc.signature:
            raise ExternalModificationError(
                ".env was modified externally since it was loaded. Reload the Env tab before saving."
            )

    def validate_all(
        self,
        candidate_values: dict[str, str],
        schema: dict[str, FieldSpec] | None = None,
    ) -> dict[str, str]:
        schema = schema or self.schema()
        errors: dict[str, str] = {}
        for key, value in candidate_values.items():
            if not key or re.search(r"[=\s#]", key):
                errors[key or "(empty)"] = "Invalid environment variable name."
                continue
            spec = schema.get(key)
            if spec is None:
                if "\n" in str(value) or "\r" in str(value):
                    errors[key] = "Multi-line values are not supported."
                continue
            err = validate_field(spec, value)
            if err:
                errors[key] = err
        return errors

    def compute_changes(
        self,
        loaded_doc: EnvDocument,
        candidate_values: dict[str, str],
        removed_keys: set[str] | None = None,
        schema: dict[str, FieldSpec] | None = None,
    ) -> tuple[dict[str, str], list[EnvChange]]:
        schema = schema or self.schema()
        removed = set(removed_keys or ())
        normalized: dict[str, str] = {}
        changes: list[EnvChange] = []

        for key, val in candidate_values.items():
            if key in removed:
                continue
            spec = schema.get(key)
            norm = normalize_for_save(spec, val) if key in loaded_doc.values or val != "" else ""
            if key not in loaded_doc.values and norm == "":
                continue
            normalized[key] = norm

        all_keys = list(dict.fromkeys([*loaded_doc.values.keys(), *normalized.keys()]))
        for key in all_keys:
            old_val = loaded_doc.values.get(key)
            new_val = None if key in removed else normalized.get(key)
            if key not in loaded_doc.values and new_val is None:
                continue
            if old_val != new_val:
                spec = schema.get(key)
                changes.append(EnvChange(
                    key=key,
                    old_value=old_val,
                    new_value=new_val,
                    is_secret=is_secret_key(key, spec),
                ))
        return normalized, changes

    def check_authorization(self, changes: list[EnvChange]) -> None:
        for ch in changes:
            if ch.key == "SYSTEM_ID":
                if self.access_session is None or not self.access_session.has(Level.ADMIN):
                    raise AuthorizationError(
                        "SYSTEM_ID is locked. Unlock with an Admin Access Code or Master Access Key to change it."
                    )
            elif ch.key == "GEMINI_API_KEY":
                old_nonempty = bool((ch.old_value or "").strip())
                new_nonempty = ch.new_value is not None and bool(str(ch.new_value).strip())
                # First-time adding (currently empty/unset -> non-empty) is permitted without unlock.
                if not old_nonempty and new_nonempty:
                    continue
                if self.access_session is None or not self.access_session.has(Level.SYSTEM):
                    raise AuthorizationError(
                        "GEMINI_API_KEY is protected. Unlock with the System Access Key or Master Access Key "
                        "to modify, replace, or clear it."
                    )

    def prepare_save(
        self,
        loaded_doc: EnvDocument,
        candidate_values: dict[str, str],
        removed_keys: set[str] | None = None,
    ) -> tuple[dict[str, str], list[EnvChange], str]:
        """Validate, check authorization & external modifications, and render preview/text without writing."""
        schema = self.schema()
        removed = set(removed_keys or ())
        to_validate = {k: v for k, v in candidate_values.items() if k not in removed}
        errors = self.validate_all(to_validate, schema=schema)
        if errors:
            raise EnvValidationError(errors)

        self.check_external_modification(loaded_doc)
        normalized, changes = self.compute_changes(
            loaded_doc, candidate_values, removed_keys=removed, schema=schema,
        )
        self.check_authorization(changes)
        rendered = render_updated_env(loaded_doc, normalized, removed_keys=removed)
        return normalized, changes, rendered

    def save_now(
        self,
        loaded_doc: EnvDocument,
        candidate_values: dict[str, str],
        removed_keys: set[str] | None = None,
    ) -> tuple[Path | None, list[EnvChange], str]:
        """Validate, back up, verify backup, and atomically write .env."""
        normalized, changes, rendered = self.prepare_save(
            loaded_doc, candidate_values, removed_keys=removed_keys,
        )
        backup_path = create_verified_backup(
            self.env_path, self.backups_dir, keep=self.backup_limit,
        )
        atomic_write_text(self.env_path, rendered, encoding="utf-8")
        if self.logger:
            keys_str = ", ".join(c.key for c in changes) or "none"
            self.logger.info(
                f"Saved .env ({keys_str}); backup={backup_path.name if backup_path else 'none'}"
            )
        return backup_path, changes, rendered

    def remove_key(self, key: str) -> Path | None:
        """Remove `key` from .env atomically with verified backup if present."""
        doc = self.load()
        if key not in doc.values:
            return None
        rendered = render_updated_env(doc, dict(doc.values), removed_keys={key})
        backup_path = create_verified_backup(
            self.env_path, self.backups_dir, keep=self.backup_limit,
        )
        atomic_write_text(self.env_path, rendered, encoding="utf-8")
        if self.logger:
            self.logger.info(
                f"Removed {key} from .env after completion; backup={backup_path.name if backup_path else 'none'}"
            )
        return backup_path
