from __future__ import annotations

import hashlib
import ipaddress
import json
import mimetypes
import os
import re
import time
import uuid
from typing import Any
from urllib.error import HTTPError
from urllib.parse import quote, urljoin, urlparse

from flowsteward_extension_sdk import report_progress, runtime_context_from_payload
from flowsteward_extension_sdk.artifacts import (
    ArtifactAccessError,
    find_artifact_descriptor,
    read_artifact_bytes,
    write_artifact_bytes,
)
from flowsteward_extension_sdk.http import (
    Request,
    open_pinned_url,
    resolve_pinned_ips,
)

# A media type, not a secret.
_TOKEN_APPLICATION_JSON = "application/json"  # nosec B105

INPUT_MAX_BYTES = 20 * 1024 * 1024
RESPONSE_MAX_BYTES = 100 * 1024 * 1024
OUTPUT_MAX_BYTES = 50 * 1024 * 1024
REQUEST_TIMEOUT_DEFAULT_SECONDS = 30
REQUEST_TIMEOUT_MAX_SECONDS = 240
ARTIFACT_IO_TIMEOUT_SECONDS = 10
CONNECTION_TEST_TIMEOUT_SECONDS = 10
CONNECTION_TEST_MAX_RESPONSE_BYTES = 1024 * 1024
CONNECTION_TEST_TEXT = "Flow Steward Docling connection test"
SOURCE_FORMATS = frozenset(
    {
        "docx",
        "doc",
        "rtf",
        "pptx",
        "ppt",
        "html",
        "mhtml",
        "image",
        "pdf",
        "asciidoc",
        "md",
        "csv",
        "xlsx",
        "xls",
        "odt",
        "ods",
        "odp",
        "xml_uspto",
        "xml_jats",
        "xml_xbrl",
        "xml_doclang",
        "dclx",
        "mets_gbs",
        "json_docling",
        "audio",
        "video",
        "vtt",
        "latex",
        "email",
        "epub",
        "boxnote",
        "iwork_pages",
        "iwork_keynote",
        "iwork_numbers",
        "ebcdic",
        "afp",
    }
)
TABLE_MODES = frozenset({"fast", "accurate"})
#: Longest single wait for Docling to report a task finished. docling-serve
#: answers a status poll as soon as the task completes, so a short document is
#: back without the sync endpoint's fixed polling delay (2 s by default).
STATUS_POLL_WAIT_SECONDS = 10.0
#: Extra time for one status request on top of the wait it asks for.
STATUS_POLL_GRACE_SECONDS = 10.0
#: A server that ignores ``wait`` answers at once; poll it no faster than this.
STATUS_POLL_MIN_INTERVAL_SECONDS = 0.5
TASK_FINISHED_STATUSES = frozenset({"success", "partial_success", "failure", "skipped"})
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
MARKDOWN_PREVIEW_MAX_CHARS = 4000
# The whole document goes back inline as `markdown`. Core kills an extension
# whose stdout passes FS_EXTENSION_OUTPUT_MAX_BYTES (5 MiB by default), so the
# inline text stops at 3 MiB once JSON-encoded; `document.md` always has all of it.
MARKDOWN_INLINE_MAX_BYTES = 3 * 1024 * 1024
INLINE_STRING_MAX_CHARS = 1000
INLINE_KEY_MAX_CHARS = 128
INLINE_COLLECTION_MAX_ITEMS = 20
INLINE_TIMINGS_MAX_BYTES = 24 * 1024
INLINE_TIMINGS_MAX_NODES = 100


class DoclingError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        result: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.result = dict(result or {})


def handle_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    root = _as_dict(payload)
    # The host envelope is checked before anything is read or sent: another
    # contract, a missing execution-scope key or two owners is refused here.
    try:
        runtime_context_from_payload(root)
    except ValueError as exc:
        response = _error("invalid_host_envelope", str(exc))
        response["definitely_no_external_effect"] = True
        return response
    action = _as_dict(root.get("action"))
    action_id = _text(action.get("action_id"))
    if action_id not in {"", "convert_document", "test_connection"}:
        return _error("invalid_payload", f"Unsupported action_id '{action_id}'")
    try:
        if action_id == "test_connection":
            result = test_connection(root)
        else:
            result = convert_document(root)
        return {"ok": True, "result": result}
    except DoclingError as exc:
        response = _error(exc.code, exc.message)
        if exc.result:
            response["result"] = exc.result
        return response
    except ArtifactAccessError as exc:
        return _error("artifact_access_failed", str(exc))
    except Exception as exc:
        return _error("unexpected_error", str(exc))


def test_connection(payload: dict[str, Any]) -> dict[str, Any]:
    action = _as_dict(payload.get("action"))
    connection = _as_dict(_as_dict(action.get("target")).get("connection"))
    config = _as_dict(connection.get("config"))
    secrets = _as_dict(connection.get("secrets"))
    base_url, pinned_ips = _preflight_docling_url(_text(config.get("base_url")))
    timeout = _clamp_int(
        config.get("request_timeout_seconds") or config.get("timeout_seconds"),
        default=CONNECTION_TEST_TIMEOUT_SECONDS,
        maximum=CONNECTION_TEST_TIMEOUT_SECONDS,
    )

    # The unauthenticated health route cannot verify the saved key. A small HTML
    # input exercises the conversion API without loading OCR or workflow artifacts.
    boundary = f"flowsteward-{uuid.uuid4().hex}"
    body = _multipart_body(
        boundary=boundary,
        fields={"from_formats": "html", "to_formats": "md", "do_ocr": "false"},
        file_field="files",
        filename="connection-test.html",
        content_type="text/html",
        file_body=f"<!doctype html><html><body><p>{CONNECTION_TEST_TEXT}</p></body></html>".encode(),
    )
    try:
        response = _docling_call(
            urljoin(f"{base_url}/", "v1/convert/file"),
            method="POST",
            api_key=_text(secrets.get("api_key")),
            pinned_ips=pinned_ips,
            timeout_seconds=timeout,
            purpose="Docling connection test",
            body=body,
            content_type=f"multipart/form-data; boundary={boundary}",
            max_response_bytes=CONNECTION_TEST_MAX_RESPONSE_BYTES,
        )
    except DoclingError as exc:
        if isinstance(exc.__cause__, HTTPError) and exc.__cause__.code in {401, 403}:
            raise DoclingError(
                "authentication_failed", "Docling denied access. Check the saved API key."
            ) from exc
        # Provider error bodies can include sensitive request details.
        if exc.code == "provider_request_failed":
            raise DoclingError(
                exc.code, "Could not reach Docling. Check the saved Base URL."
            ) from exc
        raise DoclingError(exc.code, exc.message) from exc

    markdown = _text(_as_dict(response.get("document")).get("md_content"))
    if response.get("status") != "success" or CONNECTION_TEST_TEXT not in markdown:
        raise DoclingError(
            "provider_failed", "Docling could not convert the connection test document."
        )
    return {"status": "ok"}


def convert_document(payload: dict[str, Any]) -> dict[str, Any]:
    action = _as_dict(payload.get("action"))
    input_payload = _as_dict(action.get("input"))
    options = _docling_options(input_payload)
    artifact_handle = _artifact_handle(input_payload)
    connection = _as_dict(_as_dict(action.get("target")).get("connection"))
    config = _as_dict(connection.get("config"))
    secrets = _as_dict(connection.get("secrets"))
    base_url, pinned_ips = _preflight_docling_url(_text(config.get("base_url")))
    _validate_input_artifact_size(payload, artifact_handle=artifact_handle)

    request_timeout = _clamp_int(
        config.get("request_timeout_seconds") or config.get("timeout_seconds"),
        default=REQUEST_TIMEOUT_DEFAULT_SECONDS,
        maximum=REQUEST_TIMEOUT_MAX_SECONDS,
    )
    report_progress("Reading the document")
    document_body = read_artifact_bytes(
        payload,
        artifact_id=artifact_handle,
        binding_key="source_document",
        timeout_seconds=ARTIFACT_IO_TIMEOUT_SECONDS,
    )
    if len(document_body) > INPUT_MAX_BYTES:
        raise DoclingError("input_too_large", "Input artifact exceeds 20 MiB")
    # The conversion is the long part: Docling answers once, when the whole document is done.
    report_progress(
        f"Converting the document ({_size_text(len(document_body))}) with Docling; "
        "this can take a few minutes"
    )
    response_payload = _post_docling_convert(
        base_url=base_url,
        document_body=document_body,
        input_descriptor=find_artifact_descriptor(
            payload,
            artifact_id=artifact_handle,
            binding_key="source_document",
            role="input",
        ),
        api_key=_text(secrets.get("api_key")),
        options=options,
        pinned_ips=pinned_ips,
        timeout_seconds=request_timeout,
    )
    return _write_outputs(payload, response_payload)


def _size_text(size_bytes: int) -> str:
    if size_bytes >= 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
    return f"{max(1, round(size_bytes / 1024))} KB"


def preflight_docling_url(url: str) -> str:
    return _preflight_docling_url(url)[0]


def _preflight_docling_url(url: str) -> tuple[str, tuple[str, ...]]:
    normalized = _normalize_base_url(url)
    parsed = urlparse(normalized)
    scheme = str(parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise DoclingError("invalid_connection", "Docling base_url must use http(s)")
    if parsed.username or parsed.password:
        raise DoclingError("invalid_connection", "Docling base_url must not include credentials")
    host = str(parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise DoclingError("invalid_connection", "Docling base_url must include host")
    if _is_local_hostname(host) and not _allow_private_remote_urls():
        raise DoclingError("network_blocked", f"Docling base_url host '{host}' is not allowed")
    try:
        port = int(parsed.port or (443 if scheme == "https" else 80))
        ips = resolve_pinned_ips(host, port=port, purpose="Docling base_url")
    except ValueError as exc:
        raise DoclingError("network_blocked", str(exc)) from exc

    if not _allow_private_remote_urls() and not _all_global(ips):
        raise DoclingError(
            "network_blocked",
            f"Docling base_url host '{host}' resolves to disallowed address",
        )
    if scheme == "http" and not _all_private_or_local(ips):
        raise DoclingError(
            "insecure_public_http",
            "Public Docling endpoints must use HTTPS",
        )
    return normalized, tuple(ips)


class _AsyncUnsupported(Exception):
    """The Docling service has no asynchronous conversion endpoint."""


def _post_docling_convert(
    *,
    base_url: str,
    document_body: bytes,
    input_descriptor: dict[str, Any],
    api_key: str,
    options: dict[str, str | list[str]],
    pinned_ips: tuple[str, ...],
    timeout_seconds: int,
) -> dict[str, Any]:
    """Convert one document; the request timeout bounds the whole conversion.

    The asynchronous API answers as soon as Docling finishes. A service without
    it (404 or 405 on the async endpoint) gets the single synchronous request.
    """
    endpoint = f"{base_url.rstrip('/')}/"
    boundary = f"flowsteward-{uuid.uuid4().hex}"
    body = _multipart_body(
        boundary=boundary,
        fields=options,
        file_field="files",
        filename=_safe_filename(_text(input_descriptor.get("filename")) or "document.bin"),
        content_type=_text(input_descriptor.get("content_type"))
        or mimetypes.guess_type(_text(input_descriptor.get("filename")))[0]
        or "application/octet-stream",
        file_body=document_body,
    )
    content_type = f"multipart/form-data; boundary={boundary}"
    call = {"api_key": api_key, "pinned_ips": pinned_ips}
    try:
        return _convert_async(endpoint, body, content_type, timeout_seconds=timeout_seconds, **call)
    except _AsyncUnsupported:
        return _docling_call(
            urljoin(endpoint, "v1/convert/file"),
            method="POST",
            body=body,
            content_type=content_type,
            timeout_seconds=float(timeout_seconds),
            purpose="Docling convert endpoint",
            **call,
        )


def _convert_async(
    endpoint: str,
    body: bytes,
    content_type: str,
    *,
    timeout_seconds: int,
    api_key: str,
    pinned_ips: tuple[str, ...],
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_seconds
    call = {"api_key": api_key, "pinned_ips": pinned_ips}
    submitted = _docling_call(
        urljoin(endpoint, "v1/convert/file/async"),
        method="POST",
        body=body,
        content_type=content_type,
        timeout_seconds=float(timeout_seconds),
        purpose="Docling convert endpoint",
        unsupported_statuses=frozenset({404, 405}),
        **call,
    )
    task_id = _text(submitted.get("task_id"))
    if not _TASK_ID_RE.match(task_id):
        raise DoclingError("invalid_provider_response", "Docling did not return a task id")
    task = quote(task_id, safe="")
    status = _text(submitted.get("task_status")).lower()
    while status not in TASK_FINISHED_STATUSES:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise DoclingError(
                "provider_request_failed",
                f"Docling did not finish the conversion within {timeout_seconds} seconds",
            )
        wait = min(STATUS_POLL_WAIT_SECONDS, remaining)
        asked_at = time.monotonic()
        polled = _docling_call(
            urljoin(endpoint, f"v1/status/poll/{task}?wait={wait:.1f}"),
            method="GET",
            timeout_seconds=wait + STATUS_POLL_GRACE_SECONDS,
            purpose="Docling status endpoint",
            **call,
        )
        status = _text(polled.get("task_status")).lower()
        answered_in = time.monotonic() - asked_at
        if status not in TASK_FINISHED_STATUSES and answered_in < STATUS_POLL_MIN_INTERVAL_SECONDS:
            time.sleep(STATUS_POLL_MIN_INTERVAL_SECONDS - answered_in)
    return _docling_call(
        urljoin(endpoint, f"v1/result/{task}"),
        method="GET",
        timeout_seconds=float(max(1.0, deadline - time.monotonic())),
        purpose="Docling result endpoint",
        **call,
    )


def _docling_call(
    url: str,
    *,
    method: str,
    api_key: str,
    pinned_ips: tuple[str, ...],
    timeout_seconds: float,
    purpose: str,
    body: bytes | None = None,
    content_type: str = "",
    unsupported_statuses: frozenset[int] = frozenset(),
    max_response_bytes: int = RESPONSE_MAX_BYTES,
) -> dict[str, Any]:
    headers = {"Accept": _TOKEN_APPLICATION_JSON}
    if body is not None:
        headers["Content-Type"] = content_type
        headers["Content-Length"] = str(len(body))
    if api_key:
        headers["X-Api-Key"] = api_key
    request = Request(url, data=body, method=method, headers=headers)
    try:
        with open_pinned_url(
            request,
            timeout_seconds=float(timeout_seconds),
            purpose=purpose,
            pinned_ips=pinned_ips,
        ) as response:
            status = int(getattr(response, "status", 200) or 200)
            response_body = _read_limited_response(response, max_bytes=max_response_bytes)
    except HTTPError as exc:
        if exc.code in unsupported_statuses:
            raise _AsyncUnsupported from exc
        detail = _bounded_text(exc.read(4096).decode("utf-8", errors="replace"), limit=1000)
        raise DoclingError(
            "provider_http_error",
            f"Docling returned HTTP {exc.code}",
            result={
                "provider_status": "failure",
                "errors": [_error_item("provider_http_error", detail)],
            },
        ) from exc
    except (OSError, ValueError) as exc:
        raise DoclingError("provider_request_failed", str(exc)) from exc
    if status >= 400:
        raise DoclingError("provider_http_error", f"Docling returned HTTP {status}")
    try:
        parsed = json.loads(response_body.decode("utf-8"))
    except Exception as exc:
        raise DoclingError("invalid_provider_response", "Docling response was not JSON") from exc
    if not isinstance(parsed, dict):
        raise DoclingError("invalid_provider_response", "Docling response must be a JSON object")
    return parsed


def _write_outputs(payload: dict[str, Any], response: dict[str, Any]) -> dict[str, Any]:
    document = _as_dict(response.get("document"))
    markdown, markdown_present = _provider_string_field(
        (document, "md_content"),
        (document, "markdown"),
        (response, "markdown"),
    )
    docling_json, docling_json_present = _provider_json_field(
        (document, "json_content"),
        (document, "json"),
        (response, "json"),
    )
    status = _bounded_text(_text(response.get("status")) or "unknown", limit=INLINE_KEY_MAX_CHARS)
    errors = _normalized_errors(response.get("errors"))
    base_result = {
        "provider_status": status,
        "processing_time": _number(response.get("processing_time")),
        "timings": _bounded_json_object(response.get("timings")),
        "errors": errors,
        "markdown_preview": _bounded_text(markdown, limit=MARKDOWN_PREVIEW_MAX_CHARS),
    }
    if status not in {"success", "partial_success"}:
        raise DoclingError(
            "provider_failed",
            f"Docling conversion status was '{status}'",
            result=base_result,
        )
    if not markdown_present:
        raise DoclingError(
            "missing_markdown",
            "Docling did not return Markdown content",
            result=base_result,
        )
    if not docling_json_present:
        raise DoclingError(
            "missing_docling_json",
            "Docling did not return Docling JSON content",
            result=base_result,
        )
    json_body = json.dumps(docling_json, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    markdown_body = markdown.encode("utf-8")
    if len(markdown_body) > OUTPUT_MAX_BYTES:
        raise DoclingError("output_too_large", "Markdown output exceeds 50 MiB")
    if len(json_body) > OUTPUT_MAX_BYTES:
        raise DoclingError("output_too_large", "Docling JSON output exceeds 50 MiB")
    report_progress("Saving the Markdown and Docling JSON files")
    markdown_write = write_artifact_bytes(
        payload,
        markdown_body,
        binding_key="markdown_artifact_handle",
        content_type="text/markdown",
        timeout_seconds=ARTIFACT_IO_TIMEOUT_SECONDS,
    )
    json_write = write_artifact_bytes(
        payload,
        json_body,
        binding_key="docling_json_artifact_handle",
        content_type=_TOKEN_APPLICATION_JSON,
        timeout_seconds=ARTIFACT_IO_TIMEOUT_SECONDS,
    )
    inline_markdown = _inline_markdown(markdown)
    return {
        **base_result,
        "markdown": inline_markdown,
        "markdown_chars": len(markdown),
        "markdown_truncated": len(inline_markdown) < len(markdown),
        "markdown_artifact_handle": _text(markdown_write.get("artifact_handle")),
        "docling_json_artifact_handle": _text(json_write.get("artifact_handle")),
        "artifacts": {
            "document.md": {
                "artifact_handle": _text(markdown_write.get("artifact_handle")),
                "mime_type": "text/markdown",
                "size_bytes": int(markdown_write.get("size_bytes") or 0),
                "sha256": _text(markdown_write.get("sha256")),
            },
            "document.docling.json": {
                "artifact_handle": _text(json_write.get("artifact_handle")),
                "mime_type": _TOKEN_APPLICATION_JSON,
                "size_bytes": int(json_write.get("size_bytes") or 0),
                "sha256": _text(json_write.get("sha256")),
            },
        },
    }


def _inline_markdown(markdown: str) -> str:
    """Return the Markdown whole, or the longest prefix that fits the inline limit."""

    def encoded_size(text: str) -> int:
        return len(json.dumps(text, ensure_ascii=False).encode("utf-8"))

    if encoded_size(markdown) <= MARKDOWN_INLINE_MAX_BYTES:
        return markdown
    low, high = 0, len(markdown)
    while low < high:
        middle = (low + high + 1) // 2
        if encoded_size(markdown[:middle]) <= MARKDOWN_INLINE_MAX_BYTES:
            low = middle
        else:
            high = middle - 1
    return markdown[:low]


def _docling_options(input_payload: dict[str, Any]) -> dict[str, str | list[str]]:
    for field, allowed in (("from_format", SOURCE_FORMATS), ("table_mode", TABLE_MODES)):
        value = input_payload.get(field)
        if isinstance(value, str):
            value = value.strip()
        if (
            value is not None
            and value != ""
            and (not isinstance(value, str) or value not in allowed)
        ):
            raise DoclingError(
                "invalid_payload", f"{field}: choose a supported option or leave it empty"
            )
    options = {
        "to_formats": ["md", "json"],
        "image_export_mode": "placeholder",
    }
    optional_keys = {
        "from_format": "from_formats",
        "do_ocr": "do_ocr",
        "force_ocr": "force_ocr",
        "ocr_lang": "ocr_lang",
        "do_table_structure": "do_table_structure",
        "table_mode": "table_mode",
    }
    for source, target in optional_keys.items():
        value = input_payload.get(source)
        if source in {"from_format", "table_mode"} and isinstance(value, str):
            value = value.strip()
        if value is None or value == "":
            continue
        options[target] = value
    fields: dict[str, str | list[str]] = {}
    for key, value in options.items():
        if isinstance(value, list):
            fields[key] = [_text(item) for item in value]
        elif isinstance(value, bool):
            fields[key] = "true" if value else "false"
        else:
            fields[key] = _text(value)
    return fields


def _multipart_body(
    *,
    boundary: str,
    fields: dict[str, Any],
    file_field: str,
    filename: str,
    content_type: str,
    file_body: bytes,
) -> bytes:
    chunks: list[bytes] = []

    def add_field(name: str, value: str) -> None:
        chunks.extend(
            [
                f"--{boundary}\r\n".encode("ascii"),
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(),
                str(value).encode("utf-8"),
                b"\r\n",
            ]
        )

    for key, raw_value in fields.items():
        values = raw_value if isinstance(raw_value, list) else [raw_value]
        for value in values:
            add_field(str(key), str(value))
    chunks.extend(
        [
            f"--{boundary}\r\n".encode("ascii"),
            (
                f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
            ).encode(),
            f"Content-Type: {content_type}\r\n\r\n".encode(),
            bytes(file_body),
            b"\r\n",
            f"--{boundary}--\r\n".encode("ascii"),
        ]
    )
    return b"".join(chunks)


def _read_limited_response(response: Any, *, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = response.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise DoclingError(
                "response_too_large", f"Docling response exceeds {max_bytes // (1024 * 1024)} MiB"
            )
        chunks.append(bytes(chunk))
    return b"".join(chunks)


def _validate_input_artifact_size(payload: dict[str, Any], *, artifact_handle: str) -> None:
    descriptor = find_artifact_descriptor(
        payload,
        artifact_id=artifact_handle,
        binding_key="source_document",
        role="input",
    )
    for value in (
        _as_dict(descriptor.get("access")).get("max_size_bytes"),
        descriptor.get("size_bytes"),
    ):
        size = _positive_int(value)
        if size is not None and size > INPUT_MAX_BYTES:
            raise DoclingError("input_too_large", "Input artifact exceeds 20 MiB")


def _artifact_handle(input_payload: dict[str, Any]) -> str:
    raw = input_payload.get("artifact_handle")
    if isinstance(raw, dict):
        raw = raw.get("artifact_handle") or raw.get("artifact_id")
    handle = _text(raw)
    if not handle:
        raise DoclingError("invalid_payload", "artifact_handle is required")
    return handle.removeprefix("artifact:")


def _normalize_base_url(url: str) -> str:
    normalized = _text(url).rstrip("/")
    if not normalized:
        raise DoclingError("invalid_connection", "Docling base_url is required")
    return normalized


def _all_private_or_local(ips: list[str]) -> bool:
    if not ips:
        return False
    for raw in ips:
        address = ipaddress.ip_address(str(raw).split("%", 1)[0].strip())
        if address.is_global:
            return False
    return True


def _all_global(ips: list[str]) -> bool:
    if not ips:
        return False
    return all(ipaddress.ip_address(str(raw).split("%", 1)[0].strip()).is_global for raw in ips)


def _allow_private_remote_urls() -> bool:
    return str(os.getenv("FS_ALLOW_PRIVATE_REMOTE_URLS") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _is_local_hostname(host: str) -> bool:
    return host in {"localhost", "localhost.localdomain"} or host.endswith((".localhost", ".local"))


def _normalized_errors(value: Any) -> list[dict[str, str]]:
    rows = value if isinstance(value, list) else []
    result: list[dict[str, str]] = []
    for row in rows[:10]:
        payload = _as_dict(row)
        code = (
            _text(payload.get("code") or payload.get("category") or payload.get("type"))
            or "provider_error"
        )
        message = _bounded_text(
            _text(
                payload.get("message")
                or payload.get("error_message")
                or payload.get("detail")
                or row
            ),
            limit=INLINE_STRING_MAX_CHARS,
        )
        result.append(_error_item(code, message))
    return result


def _error_item(code: str, message: str) -> dict[str, str]:
    return {
        "code": _bounded_text(_text(code) or "provider_error", limit=INLINE_KEY_MAX_CHARS),
        "message": _bounded_text(message, limit=INLINE_STRING_MAX_CHARS),
    }


def _provider_string_field(*candidates: tuple[dict[str, Any], str]) -> tuple[str, bool]:
    for source, key in candidates:
        if key not in source:
            continue
        value = source.get(key)
        if isinstance(value, str):
            return value, True
        return "", False
    return "", False


def _provider_json_field(*candidates: tuple[dict[str, Any], str]) -> tuple[Any, bool]:
    for source, key in candidates:
        if key in source:
            return source.get(key), source.get(key) is not None
    return None, False


def _bounded_json_object(value: Any) -> dict[str, Any]:
    budget = _InlineJsonBudget(
        max_bytes=INLINE_TIMINGS_MAX_BYTES,
        max_nodes=INLINE_TIMINGS_MAX_NODES,
    )
    bounded = _bounded_json_value(value, budget=budget)
    return bounded if isinstance(bounded, dict) else {}


class _InlineJsonBudget:
    def __init__(self, *, max_bytes: int, max_nodes: int) -> None:
        self.bytes_remaining = max_bytes
        self.nodes_remaining = max_nodes

    def consume(self, size: int) -> bool:
        if self.nodes_remaining <= 0 or self.bytes_remaining < size:
            return False
        self.nodes_remaining -= 1
        self.bytes_remaining -= size
        return True


_JSON_OMITTED = object()


def _bounded_json_value(value: Any, *, budget: _InlineJsonBudget, depth: int = 0) -> Any:
    if not budget.consume(2):
        return _JSON_OMITTED
    if depth >= 4:
        return _bounded_json_text(value, budget=budget)
    if isinstance(value, dict):
        bounded: dict[str, Any] = {}
        for raw_key, raw_value in list(value.items())[:INLINE_COLLECTION_MAX_ITEMS]:
            key = _bounded_text(raw_key, limit=INLINE_KEY_MAX_CHARS) or "field"
            if not budget.consume(len(key.encode("utf-8")) + 4):
                break
            item = _bounded_json_value(raw_value, budget=budget, depth=depth + 1)
            if item is _JSON_OMITTED:
                break
            bounded[key] = item
        return bounded
    if isinstance(value, list):
        bounded_items: list[Any] = []
        for item in value[:INLINE_COLLECTION_MAX_ITEMS]:
            bounded_item = _bounded_json_value(item, budget=budget, depth=depth + 1)
            if bounded_item is _JSON_OMITTED:
                break
            bounded_items.append(bounded_item)
        return bounded_items
    if isinstance(value, str):
        return _bounded_json_text(value, budget=budget)
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return value
    return _bounded_json_text(value, budget=budget)


def _bounded_json_text(value: Any, *, budget: _InlineJsonBudget) -> str:
    text = _bounded_text(value, limit=INLINE_STRING_MAX_CHARS)
    maximum = max(0, budget.bytes_remaining - 4)
    encoded = text.encode("utf-8")[:maximum]
    bounded = encoded.decode("utf-8", errors="ignore")
    budget.consume(len(bounded.encode("utf-8")) + 2)
    return bounded


def _safe_filename(value: str) -> str:
    safe = _text(value) or "document.bin"
    return safe.replace("\\", "_").replace("/", "_").replace("\r", "_").replace("\n", "_")


def _bounded_text(value: str, *, limit: int) -> str:
    text = _text(value)
    return text[: max(0, int(limit))]


def _clamp_int(value: Any, *, default: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(1, min(number, maximum))


def _positive_int(value: Any) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _number(value: Any) -> float | int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _text(value: Any) -> str:
    return str(value or "").strip()


def _error(code: str, message: str) -> dict[str, Any]:
    return {
        "ok": False,
        "error_code": code,
        "error": message,
        "errors": [{"code": code, "message": message}],
    }


def response_fingerprint(payload: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
