"""Cleans what Hevo returns before the agent (and so the model) sees it.

Two things, applied to every tool result:

* Secrets: a value under a key that names a secret (`password`, `secret_key`, `private_key`, `*_token`, ...)
  is replaced with "[redacted]". The model never needs a stored credential, and anything it sees can end
  up in a chat log or another tool call.
* Request headers: a REST API Source keeps its HTTP headers (`Authorization: Bearer ...`, API tokens) under
  `headers`, often as free text that no key name marks as secret. Every header value under a `headers` (or
  `*_headers`) key is redacted, in whatever shape it comes (text, JSON text, an object, a list of name and
  value pairs); header names are kept so the agent can still say which headers a Source sends. A name and
  value pair anywhere else (`{"name": "Authorization", "value": ...}`) is redacted when its name names a
  secret.
* Credentials in URLs: in any string, a query parameter whose name names a secret (`?api_key=...`,
  `&access_token=...`, `&sig=...`) has its value redacted, and so does the password in a URL's user info
  (`scheme://user:password@host`). The rest of the URL is kept.
* Record values in error text: a database error that a job or object failure quotes can carry values from
  the customer's rows (`Key (email)=(jane@example.com) already exists`, `Duplicate entry 'x' for key`,
  `invalid input syntax for type integer: "x"`). Those values are pipeline data, which must not leave the
  customer's region, so in any string the value in a known database error phrase is replaced with
  "[redacted record value]". The rest of the message (column, table, error kind) is kept, so the agent can
  still say why the load failed.
* Hidden text: terminal escape sequences, control characters (other than newline, tab and carriage return)
  and invisible or direction-changing Unicode are removed from every string. They can hide instructions
  from the user, rewrite a terminal, or make text read differently from what it says.

Data is otherwise returned as Hevo sent it; the server instructions tell the agent it is untrusted.
"""

import json
import re
from typing import Any
from urllib.parse import quote, unquote

REDACTED = "[redacted]"

# Key names (lower case) whose values are secrets. Exact names, then suffixes.
SECRET_KEYS = frozenset({
    "password", "passwd", "pwd", "token", "key", "passphrase", "secret", "secret_key", "client_secret", "api_secret",
    "api_key", "apikey", "access_key", "access_key_secret", "secret_access_key", "private_key",
    "private_key_passphrase", "ssh_private_key", "access_token", "refresh_token", "auth_token", "bearer_token",
    "session_token", "service_account_key", "credentials_json", "connection_string",
    "passcode", "client_key", "ssl_key", "encryption_key", "integration_key", "freshdesk_key", "license_key",
    "pem_file_content", "key_file_content",
})
SECRET_SUFFIXES = ("_password", "_passwd", "_secret", "_private_key", "_api_key", "_access_key", "_token",
                   "_passphrase", "_secret_key", "_passcode", "_client_key", "_encryption_key", "_integration_key")
# Keys that end like a secret but aren't one.
NOT_SECRET = frozenset({"next_token", "page_token", "next_page_token", "pagination_token", "max_tokens"})
# Redacted in results, but not secret field names for secrets.py (a `$secret_file:` reference still resolves
# only under SECRET_KEYS): credential headers, the names a signed URL uses, and identifiers that are one half
# of a credential pair.
HEADER_SECRETS = frozenset({"authorization", "proxy_authorization", "cookie", "set_cookie"})
SIGNED_NAMES = frozenset({"sig", "signature", "x_amz_signature", "x_amz_credential", "x_goog_signature",
                          "x_goog_credential"})
REDACT_KEYS = frozenset({"consumer_key", "external_id", "sas_token"})
REDACT_SUFFIXES = ("_consumer_key", "_external_id")
# Redacted only when the value is text: as a number, the same name is a reference to a stored account.
TEXT_ONLY_KEYS = frozenset({"token_id", "netsuite_token_id"})
# Query parameter names that carry a credential although they don't end like a secret. They count only inside
# a URL or a query string: as a field name, `auth` is a block of settings and `code` an error code.
QUERY_SECRETS = SIGNED_NAMES | frozenset({
    "auth", "authorization", "code", "state", "jwt", "pwd", "pass", "sid", "session", "sessionid", "session_id",
    "policy", "assertion", "sas", "credential", "credentials",
})
# In a query string, a name that holds one of these is a credential too (`hapikey`, `subscription-key`).
QUERY_WORDS = ("token", "secret", "passw", "signature", "session", "credential")
# Field names (exact, then suffixes) that hold query parameters, in any shape: an object, a list of name and
# value pairs, a JSON string of either, or a query string. Every value under them is redacted.
QUERY_KEYS = frozenset({"query_params", "query_parameters", "query_string", "querystring", "url_params",
                        "url_parameters", "request_params"})
QUERY_SUFFIXES = ("_query_params", "_query_parameters", "_query_string", "_url_params")
# Field names that hold a request body: an object, a JSON string or form text. Keys in it are matched loosely.
BODY_KEYS = frozenset({"post_body", "request_body", "body"})
BODY_WORDS = ("key", "token", "secret", "pass", "pwd", "auth", "credential", "sig")
# Field names that hold a URL whose path is the credential.
PATH_SECRET_URLS = frozenset({"webhook_url", "web_hook_url", "old_webhook_url"})
# Field names that hold code or SQL: returned as written (the agent edits and sends them back), apart from
# credentials in URLs.
CODE_KEYS = frozenset({"script", "source_query", "query", "sql", "code", "transformation"})
# `name=value` after `?`, `&`, `;` or `#`; the value runs to the next separator, quote or space, leaving out
# punctuation that ends a sentence (`...?key=abc: 401 Unauthorized`).
QUERY_PARAM = re.compile(r"([?&;#])([A-Za-z0-9_.\-]+)=([^&;#\s\"'<>]*?)(?=[.,:)]*(?:[&;#\s\"'<>]|$))")
# The password in `scheme://user:password@host`, and user info with no password that is long enough to be a
# token (`scheme://token@host`); a short one is a user name and is kept.
URL_PASSWORD = re.compile(r"(\b[A-Za-z][A-Za-z0-9+.\-]*://[^\s/:@\"']*:)([^\s/@\"']+)(@)")
URL_USERINFO = re.compile(r"(\b[A-Za-z][A-Za-z0-9+.\-]*://)([^\s/:@\"'?#\[]{16,})(@)")
# A URL's address and its path, up to the query or fragment. A path segment that reads as a random token
# (a webhook's key, a bot token) is redacted; words, file names, short ids and version numbers are kept.
URL_PATH = re.compile(r"(\b[A-Za-z][A-Za-z0-9+.\-]*://[^\s/?#\"'<>]+)(/[^\s?#\"'<>]*)")
PATH_TOKEN = re.compile(r"[A-Za-z0-9_\-:~]{20,}")
URL_ORIGIN = re.compile(r"^([A-Za-z][A-Za-z0-9+.\-]*://[^/\s?#]+)")
# The field names that hold a pair's name and value in a list of pairs (`[{"key": "Authorization", "value": ...}]`).
PAIR_NAMES = ("name", "key", "header", "header_name")
PAIR_VALUES = ("value", "header_value")
# One header per line, `Name: value` (RFC 9110 token characters in the name).
HEADER_LINE = re.compile(r"^(\s*[!#$%&'*+.^_`|~0-9A-Za-z-]+\s*:)(.*)$")
# Credentials recognised by their own shape, in any text.
PEM_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.DOTALL)
JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}")
AUTH_SCHEME = re.compile(r"\b(Bearer|Basic)(\s+)([A-Za-z0-9._~+/=-]{16,})", re.IGNORECASE)
CLI_USER = re.compile(r"(?:(?<=\s)|^)(-u|--user)(\s+)([^\s:'\"]+:)([^\s'\"]+)")
TEXT_HEADER = re.compile(r"\b(x-api-key|api-key|x-auth-token|x-access-token|x-amz-security-token|cookie|set-cookie)"
                         r"(\s*:\s*)([^'\"\r\n]+)", re.IGNORECASE)
# `name=value` with no space around `=` (connection strings, logged requests), and `"name": "value"` (JSON
# quoted in text).
TEXT_PAIR = re.compile(r"(?<![A-Za-z0-9_])(password|passwd|pwd|client_secret|api_secret|api_key|apikey|access_token"
                       r"|refresh_token|secret_key|secret|token|AccountKey|SharedAccessKey|SharedAccessSignature)"
                       r"(=)([^\s\"',;&)}\]]+)", re.IGNORECASE)
# `password: value` in a sentence or a settings listing, with or without quotes around the value.
TEXT_PROSE_PAIR = re.compile(r"(?<![A-Za-z0-9_])(password|passwd|pwd|passphrase)(\s*:\s*)(['\"]?)([^\s,;)'\"]+)",
                             re.IGNORECASE)
TEXT_JSON_PAIR = re.compile(r"(\"([A-Za-z0-9_.\- ]+)\"\s*:\s*\")((?:[^\"\\]|\\.)+)(\")")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_SEPARATORS = re.compile(r"[\s\-.]+")
_VERSION = re.compile(r"_v\d+$")
# A secret reference (secrets.py) names a secret instead of holding it, so it is never redacted: the user must
# see which secret a request would send, and to where.
REFERENCE_PREFIXES = ("$secret_file:",)

REDACTED_RECORD = "[redacted record value]"
# Database error phrases that quote a row's values. Each pattern has three groups: the text before the value,
# the value, and the text after it; only the value is replaced. Values may hold spaces, quotes and brackets, so
# each value ends where the error phrase resumes, not at the first delimiter.
_SQL_TYPES = ("(?:timestamp|date|datetime|time|numeric|bignumeric|decimal|int64|integer|int|float64|float|double"
              "|bool|boolean|json|number|bytes)")
_RECORD_PHRASES = (
    # PostgreSQL, Redshift: Key (email)=(x) already exists / is not present in table / is still referenced
    (r"(\bKey \((?:[^()]|\([^()]*\))*\)=\()(.+?)(\)(?=\s+(?:already exists|is not present|is still referenced"
    r"|conflicts with)|[.;,'\"]?(?:\s|$)))"),
    # PostgreSQL: Failing row contains (1, x, ...).
    r"(\bFailing row contains \()(.*)(\))",
    # PostgreSQL: invalid input syntax for type integer: "x" / invalid input value for enum mood: "x"
    r"(\binvalid input (?:syntax for(?: type)?|value for enum) [\w .\"]+?: \")(.*?)(\"(?:\s|$|[.,;)]))",
    # MySQL, MariaDB: Duplicate entry 'x' for key 'idx'
    r"(\bDuplicate entry ')(.*?)('\s+for key\b)",
    # MySQL: Incorrect integer value: 'x' for column / Truncated incorrect DOUBLE value: 'x'
    r"(\b(?:Truncated )?[Ii]ncorrect \w+ value: ')(.*?)('(?:\s+for (?:column|function)\b|\s|$|[.,;)]))",
    # SQL Server: The duplicate key value is (x).
    r"(\bduplicate key value is \()(.*?)(\)(?:[.,;]?(?:\s|$)))",
    # SQL Server: Conversion failed when converting the varchar value 'x' to data type int.
    r"(\bconverting the (?:\w+ )?value ')(.*?)('\s+to data type\b)",
    # Snowflake: Numeric value 'x' is not recognized / Timestamp 'x' is not recognized / String 'x' is too long
    (r"(\b(?:[Vv]alue|Timestamp|Date|Time|String|Boolean)\s+')(.*?)('\s+(?:is not recognized|is too long"
    r"|is out of range|is not a valid|cannot be (?:cast|converted|parsed)))"),
    # BigQuery: Could not parse 'x' as INT64 / Invalid timestamp: 'x' / Invalid NUMERIC value: x
    r"(\bCould not parse ')(.*?)('\s+as\s)",
    rf"(\b(?i:Invalid {_SQL_TYPES})(?: value)?: ')(.*?)(')",
    rf"(\b(?i:(?:Invalid|Bad) {_SQL_TYPES}) value: )([^\s'\";,\[][^\s'\";,]*)()",
    # A row or record quoted as JSON: Record: {...} / row={...}
    r"(\b(?:[Rr]ecord|[Rr]ow|[Ee]vent|[Dd]ocument|[Pp]ayload)\s*[:=]\s*)(\{.*\})()",
)
RECORD_VALUES = tuple(re.compile(p) for p in _RECORD_PHRASES)
# Cheap pre-check: every phrase above quotes its value with one of these characters, or ends in `value: `.
_RECORD_MARKS = re.compile(r"['\"({]|value: ")


def record_values(text: str) -> str:
    """`text` with row values quoted by a known database error phrase replaced; the rest of the text is kept."""
    if not _RECORD_MARKS.search(text):
        return text
    for pattern in RECORD_VALUES:
        text = pattern.sub(lambda m: m[1] + REDACTED_RECORD + m[3] if m[2] and m[2] != REDACTED_RECORD else m[0],
                           text)
    return text


ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
# C0 controls except \t \n \r, DEL and C1 controls; zero-width and joiner characters; bidirectional
# embeddings, overrides and isolates; word joiner and invisible operators; byte-order mark; tag characters.
HIDDEN = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069"
                    "\ufeff\U000e0000-\U000e007f]")


def is_reference(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(REFERENCE_PREFIXES)


def _secret_name(k: str) -> bool:
    return k not in NOT_SECRET and (k in SECRET_KEYS or k.endswith(SECRET_SUFFIXES))


def is_secret_key(key: str) -> bool:
    return _secret_name(key.strip().lower().replace("-", "_"))


def _normal(key: str) -> str:
    """`key` in one spelling: `apiKey`, `Api-Key`, `API Key` and `api_key_v2` all read `api_key`."""
    k = _SEPARATORS.sub("_", _CAMEL.sub("_", key.strip())).lower()
    return _VERSION.sub("", k)


def _redacts(key: str) -> bool:
    """Whether a result value under this key is a credential."""
    k = _normal(key)
    if k in NOT_SECRET:
        return False
    return (_secret_name(k) or k in HEADER_SECRETS or k in SIGNED_NAMES or k in REDACT_KEYS
            or k.endswith(REDACT_SUFFIXES))


def _text_only(key: str, item: Any) -> bool:
    return _normal(key) in TEXT_ONLY_KEYS and isinstance(item, str) and not item.strip().isdigit()


def _is_headers(key: str) -> bool:
    k = _normal(key)
    return k == "headers" or k.endswith("_headers")


def _pair(value: dict) -> tuple[str, str] | None:
    """The (name field, value field) of a name and value pair, if `value` is one."""
    name = next((k for k in PAIR_NAMES if isinstance(value.get(k), str)), None)
    val = next((k for k in PAIR_VALUES if k in value), None)
    return (name, val) if name and val else None


def _empty(value: Any) -> bool:
    return value in (None, "", [], {}) or is_reference(value)


def _scalar(value: Any) -> bool:
    return not isinstance(value, (dict, list, bool)) and value is not None


def _headers(value: Any) -> Any:
    """`value` from under a headers key, with every header value redacted and the names kept."""
    if isinstance(value, str):
        if _empty(value):
            return value
        lines = [line for line in value.splitlines() if line.strip()]
        if lines and all(HEADER_LINE.match(line) for line in lines):
            return "\n".join(HEADER_LINE.sub(r"\1 " + REDACTED, line) for line in lines)
        try:
            parsed = json.loads(value)
        except ValueError:
            return REDACTED
        return json.dumps(_headers(parsed)) if isinstance(parsed, (dict, list)) else REDACTED
    if isinstance(value, dict):
        if pair := _pair(value):
            name, val = pair
            return {**clean(value), val: value[val] if _empty(value[val]) else REDACTED, name: clean_text(value[name])}
        return {clean_text(k) if isinstance(k, str) else k: item if _empty(item) else _headers(item)
                for k, item in value.items()}
    if isinstance(value, list):
        return [_headers(item) for item in value]
    return value if value is None or isinstance(value, bool) else REDACTED


def _query_secret(name: str) -> bool:
    k = _normal(name)
    if k in NOT_SECRET:
        return False
    return _redacts(name) or k in QUERY_SECRETS or k.endswith("key") or any(word in k for word in QUERY_WORDS)


def _is_query(key: str) -> bool:
    k = _normal(key)
    return k in QUERY_KEYS or k.endswith(QUERY_SUFFIXES)


def _dumps_like(original: str, value: Any) -> str:
    """`value` as JSON, compact when `original` was."""
    compact = '": ' not in original and '", ' not in original
    return json.dumps(value, ensure_ascii=False, separators=(",", ":") if compact else None)


def _json_container(text: str) -> Any:
    """The object or list `text` holds as JSON, or None when it is anything else."""
    stripped = text.strip()
    if not (stripped[:1] in "{[" and stripped[-1:] in "}]"):
        return None
    try:
        parsed = json.loads(stripped)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, (dict, list)) else None


def _query_string(text: str, every: bool) -> str:
    """A query string that may start at its first parameter, with the values of its credential parameters
    (or of `every` parameter) redacted."""
    def one(part: str) -> str:
        name, eq, val = part.partition("=")
        if not eq or not val or val.startswith(REDACTED):
            return part
        return f"{name}={REDACTED}" if every or _query_secret(name.lstrip("?")) else part
    return "&".join(one(part) for part in text.split("&"))


def _query(value: Any) -> Any:
    """`value` from under a query-parameters key, with every parameter value redacted and the names kept."""
    if isinstance(value, str):
        if _empty(value):
            return value
        parsed = _json_container(value)
        if parsed is not None:
            cleaned = _query(parsed)
            return clean_text(value) if cleaned == parsed else _dumps_like(value, cleaned)
        return _query_string(clean_text(value), every=True) if "=" in value else REDACTED
    if isinstance(value, dict):
        if pair := _pair(value):
            name, val = pair
            return {**clean(value), val: value[val] if _empty(value[val]) else REDACTED, name: clean_text(value[name])}
        return {clean_text(k) if isinstance(k, str) else k:
                (item if _empty(item) or isinstance(item, bool) else REDACTED) if not isinstance(item, (dict, list))
                else _query(item)
                for k, item in value.items()}
    if isinstance(value, list):
        return [_query(item) for item in value]
    return value if value is None or isinstance(value, bool) else REDACTED


def _body_secret(key: str) -> bool:
    k = _normal(key)
    return k not in NOT_SECRET and (_redacts(key) or any(word in k for word in BODY_WORDS))


def _body(value: Any) -> Any:
    """`value` from under a request-body key: credentials redacted under any key that looks like one."""
    if isinstance(value, str):
        if _empty(value):
            return value
        parsed = _json_container(value)
        if parsed is not None:
            cleaned = _body(parsed)
            return clean(value) if cleaned == parsed else _dumps_like(value, cleaned)
        text = clean(value)
        # Form text: `grant_type=password&username=a&password=...`
        return _query_string(text, every=False) if "=" in text and not any(c in text for c in " \n{<") else text
    if isinstance(value, dict):
        if pair := _pair(value):
            name, val = pair
            secret = _body_secret(value[name]) and not _empty(value[val])
            return {**clean(value), val: REDACTED if secret else _body(value[val]), name: clean_text(value[name])}
        out = {}
        for key, item in value.items():
            name = clean_text(key) if isinstance(key, str) else key
            secret = isinstance(key, str) and _body_secret(key) and not _empty(item) and _scalar(item)
            out[name] = REDACTED if secret else _body(item)
        return out
    if isinstance(value, list):
        return [_body(item) for item in value]
    return value


def _url_path(value: Any) -> Any:
    """A URL whose path is the credential: the address it points at is kept, the rest is redacted."""
    if not isinstance(value, str) or _empty(value):
        return value if _empty(value) or isinstance(value, bool) else clean(value)
    origin = URL_ORIGIN.match(value.strip())
    return f"{origin[1]}/{REDACTED}" if origin else REDACTED


def _path_token(segment: str) -> bool:
    """Whether a URL path segment reads as a random token: long, with letters and several digits or with
    mixed case, and not a run of lower-case words (`creating-a-pipeline-with-hevo-api-2`)."""
    if not PATH_TOKEN.fullmatch(segment):
        return False
    digits = sum(c.isdigit() for c in segment)
    letters = any(c.isalpha() for c in segment)
    mixed = any(c.isupper() for c in segment) and any(c.islower() for c in segment)
    words = [w for w in re.split(r"[-_:~]", segment) if w]
    wordy = len(words) >= 3 and all(w.isalpha() or w.isdigit() for w in words) and not mixed
    return letters and not wordy and (digits >= 4 or (mixed and digits >= 1) or (mixed and len(segment) >= 32))


def _url_paths(text: str) -> str:
    def path(m: re.Match) -> str:
        parts = m[2].split("/")
        cleaned = [REDACTED if _path_token(part) else part for part in parts]
        return m[0] if cleaned == parts else m[1] + "/".join(cleaned)
    return URL_PATH.sub(path, text)


def url_secrets(text: str, depth: int = 0, paths: bool = True) -> str:
    """`text` with credentials in any URL it holds redacted: secret query parameters (also after `#`, and in a
    URL passed as another URL's parameter) and user info."""
    def param(m: re.Match) -> str:
        if not m[3] or m[3].startswith(REDACTED):
            return m[0]
        if _query_secret(m[2]):
            return f"{m[1]}{m[2]}={REDACTED}"
        if "%" in m[3] and depth < 3:
            decoded = unquote(m[3])
            cleaned = url_secrets(decoded, depth + 1)
            if cleaned != decoded:
                return f"{m[1]}{m[2]}={quote(cleaned, safe='[]')}"
        return m[0]

    if "=" in text:
        text = QUERY_PARAM.sub(param, text)
    if paths and "://" in text:
        text = _url_paths(text)
    if "@" in text and "://" in text:
        text = URL_PASSWORD.sub(lambda m: f"{m[1]}{REDACTED}{m[3]}", text)
        text = URL_USERINFO.sub(lambda m: f"{m[1]}{REDACTED}{m[3]}", text)
    return text


def text_secrets(text: str) -> str:
    """`text` with credentials that are recognisable by their own shape redacted: private key blocks, signed
    tokens, `Bearer`/`Basic` values, and `name=value` or `"name": "value"` where the name is a credential."""
    if "-----BEGIN" in text:
        text = PEM_KEY.sub(REDACTED, text)
    if "eyJ" in text:
        text = JWT.sub(REDACTED, text)
    low = text.lower()
    if "bearer" in low or "basic" in low:
        text = AUTH_SCHEME.sub(lambda m: f"{m[1]}{m[2]}{REDACTED}" if re.search(r"[0-9A-Z+/=]", m[3]) else m[0], text)
    if " -u" in text or "--user" in text or text.startswith("-u"):
        text = CLI_USER.sub(lambda m: f"{m[1]}{m[2]}{m[3]}{REDACTED}", text)
    if ":" in text and ("key" in low or "token" in low or "cookie" in low):
        text = TEXT_HEADER.sub(lambda m: m[0] if m[3].startswith(REDACTED) else f"{m[1]}{m[2]}{REDACTED}", text)
    if "=" in text:
        text = TEXT_PAIR.sub(lambda m: m[0] if m[3].startswith(REDACTED[:-1]) else f"{m[1]}{m[2]}{REDACTED}", text)
    if ":" in text and ("pass" in low or "pwd" in low):
        text = TEXT_PROSE_PAIR.sub(
            lambda m: m[0] if m[4].startswith((REDACTED[:-1], *REFERENCE_PREFIXES)) else f"{m[1]}{m[2]}{m[3]}{REDACTED}",
            text)
    if '":' in text or '" :' in text:
        text = TEXT_JSON_PAIR.sub(
            lambda m: f"{m[1]}{REDACTED}{m[4]}" if _body_secret(m[2]) and not m[3].startswith(REDACTED)
            and not m[3].startswith(REFERENCE_PREFIXES) else m[0], text)
    return text


def clean_text(text: str) -> str:
    if text.isascii() and text.isprintable():
        return text  # the common case: nothing to remove
    return HIDDEN.sub("", ANSI.sub("", text))


def _clean_string(value: str, code: bool = False) -> str:
    text = clean_text(value)
    # A string can hold a JSON object or list (Hevo returns some settings that way): its fields are
    # redacted as they would be outside the string. Left as it was when nothing in it changes.
    parsed = _json_container(text)
    if parsed is not None:
        try:
            cleaned = clean(parsed)
        except RecursionError:
            return REDACTED  # nested too deeply to check: not returned
        if cleaned != parsed:
            text = _dumps_like(text, cleaned)
    text = url_secrets(text, paths=not code)  # code is sent back as read: a URL in it keeps its path
    return record_values(text if code else text_secrets(text))


def clean(value: Any) -> Any:
    """A copy of `value` with secrets redacted and hidden characters removed from every string."""
    if isinstance(value, str):
        return _clean_string(value)
    if isinstance(value, dict):
        pair = _pair(value)
        out = {}
        for key, item in value.items():
            name = clean_text(key) if isinstance(key, str) else key
            if pair and key == pair[0]:
                out[name] = clean_text(item)  # a pair's name (`"key": "Authorization"`) is a label, not a secret
                continue
            if pair and key == pair[1] and _redacts(value[pair[0]]) and not _empty(item):
                out[name] = REDACTED
                continue
            if not isinstance(key, str):
                out[name] = clean(item)
                continue
            k = _normal(key)
            if _is_headers(key):
                out[name] = _headers(item)
            elif (_redacts(key) or _text_only(key, item)) and not _empty(item) and _scalar(item):
                out[name] = REDACTED
            elif k in PATH_SECRET_URLS or k.endswith("_webhook_url"):
                out[name] = _url_path(item)
            elif _is_query(key):
                out[name] = _query(item)
            elif k in BODY_KEYS:
                out[name] = _body(item)
            elif k in CODE_KEYS and isinstance(item, str):
                out[name] = _clean_string(item, code=True)
            else:
                out[name] = clean(item)
        return out
    if isinstance(value, list):
        return [clean(item) for item in value]
    return value
