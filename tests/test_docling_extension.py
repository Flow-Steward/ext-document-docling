from __future__ import annotations

import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar

import pytest

BUNDLE_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BUNDLE_ROOT.parents[1]
if str(BUNDLE_ROOT) not in sys.path:
    sys.path.insert(0, str(BUNDLE_ROOT))

# The final extension_host_v2 execution scope: all four keys, at most one owner.
ROOT_STEP_SCOPE = {
    "group_id": None,
    "for_each_id": None,
    "step_id": "convert",
    "step_execution_id": "2b0f6c1e-8d3a-4c55-9a51-0d6b1f1f0001",
}


@pytest.mark.parametrize(
    "field,value",
    [
        ("from_format", "not-a-format"),
        ("table_mode", "turbo"),
        ("from_format", 42),
        ("table_mode", []),
    ],
)
def test_invalid_conversion_option_fails_before_io(field, value, monkeypatch):
    import docling_extension as ext

    def unexpected(*args, **kwargs):
        raise AssertionError("invalid options must not access the network or artifacts")

    monkeypatch.setattr(ext, "_preflight_docling_url", unexpected)
    monkeypatch.setattr(ext, "read_artifact_bytes", unexpected)
    payload = {"action": {"input": {"artifact_handle": "artifact:input", field: value}}}
    with pytest.raises(ext.DoclingError) as exc:
        ext.convert_document(payload)
    assert exc.value.code == "invalid_payload"
    assert field in exc.value.message


def test_conversion_option_defaults_and_supported_values():
    import docling_extension as ext

    expected_formats = {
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
    assert "from_formats" not in ext._docling_options({})
    assert "table_mode" not in ext._docling_options({})
    assert "do_table_structure" not in ext._docling_options({})
    assert ext._docling_options({"do_table_structure": False})["do_table_structure"] == "false"
    assert ext._docling_options({"do_table_structure": True})["do_table_structure"] == "true"
    assert "from_formats" not in ext._docling_options({"from_format": ""})
    for mode in ("fast", "accurate"):
        assert ext._docling_options({"table_mode": mode})["table_mode"] == mode
    for source in expected_formats:
        assert ext._docling_options({"from_format": source})["from_formats"] == source


@pytest.mark.parametrize(
    "field,value,output",
    [
        ("from_format", "  pdf  ", "from_formats"),
        ("table_mode", "\tfast\n", "table_mode"),
        ("from_format", "\x1c\x85pdf\u3000", "from_formats"),
    ],
)
def test_conversion_options_preserve_legacy_whitespace(field, value, output):
    import docling_extension as ext

    assert ext._docling_options({field: value})[output] == value.strip()


@pytest.mark.parametrize(
    "field,output", [("from_format", "from_formats"), ("table_mode", "table_mode")]
)
@pytest.mark.parametrize("value", ["  ", "\t", "\x1c\x85\u3000"])
def test_whitespace_only_conversion_option_is_omitted(field, output, value):
    import docling_extension as ext

    original = {field: value, "ocr_lang": " en "}
    result = ext._docling_options(original)
    assert output not in result
    assert result["ocr_lang"] == "en"
    assert original == {field: value, "ocr_lang": " en "}


def test_conversion_option_contracts_match_runtime():
    import re

    import docling_extension as ext
    import yaml

    operation = yaml.safe_load((BUNDLE_ROOT / "contracts/operation_manifest.yaml").read_text())[
        "operations"
    ][0]
    form = yaml.safe_load((BUNDLE_ROOT / "contracts/step_ui_manifest.yaml").read_text())["forms"][0]
    for field, allowed in (("from_format", ext.SOURCE_FORMATS), ("table_mode", ext.TABLE_MODES)):
        schema = next(row for row in operation["inputs"] if row["name"] == field)["schema"]
        widget = next(row for row in form["fields"] if row["name"] == field)
        assert widget["widget_type"] == "select"
        assert {item["value"] for item in widget["options"]} == set(allowed)
        for value in allowed:
            assert re.search(schema["pattern"], value)
            assert re.search(schema["pattern"], f"  {value}\t")
            assert re.search(schema["pattern"], f"\x1c\x85{value}\u3000")
        for value in ("not-supported", "pdfx", "xpdf", "pdf\nother", "\ufeffpdf"):
            assert not re.search(schema["pattern"], value)


def test_release_descriptor_matches_manifest():
    import yaml

    manifest = yaml.safe_load((BUNDLE_ROOT / "extension.yaml").read_text())
    descriptor = yaml.safe_load((BUNDLE_ROOT / "extension-descriptor.yaml").read_text())
    assert manifest["extension_id"] == descriptor["extension_id"] == "flowsteward.docling"
    assert manifest["version"] == descriptor["release_version"] == "0.3.8"
    assert (
        manifest["runtime"]["compatibility"]
        == descriptor["runtime"]["compatibility"]
        == {"platform_min": "1.4.0"}
    )
    assert (
        manifest["runtime"]["extension_contract_v2"]
        == descriptor["runtime"]["extension_contract_v2"]
    )
    assert descriptor["artifacts"]["extensions"][0]["ref"] == "extension.yaml"


GROUP_STEP_SCOPE = {**ROOT_STEP_SCOPE, "group_id": "prepare_documents"}
FOR_EACH_STEP_SCOPE = {
    **ROOT_STEP_SCOPE,
    "for_each_id": "each_document",
    "step_execution_id": "2b0f6c1e-8d3a-4c55-9a51-0d6b1f1f0002",
}


def _payload(
    *,
    base_url: str,
    artifact_handle: str = "artifact:input_doc",
    api_key: str = "",
    request_timeout_seconds: int = 30,
    input_size_bytes: int = 12,
    outputs: list[dict[str, Any]] | None = None,
    input_body_path: Path | None = None,
    scope: dict[str, Any] | None = None,
) -> dict[str, Any]:
    input_path = input_body_path or Path("/dev/null")
    return {
        "contract_version": "extension_host_v2",
        "runtime_context": dict(FOR_EACH_STEP_SCOPE if scope is None else scope),
        "action": {
            "action_id": "convert_document",
            "target": {
                "connection": {
                    "connection_type_id": "docling",
                    "config": {
                        "base_url": base_url,
                        "request_timeout_seconds": request_timeout_seconds,
                    },
                    "secrets": {"api_key": api_key} if api_key else {},
                }
            },
            "input": {
                "artifact_handle": artifact_handle,
                "from_format": "pdf",
                "do_ocr": True,
                "force_ocr": False,
                "ocr_lang": "en",
                "do_table_structure": False,
                "table_mode": "fast",
            },
        },
        "artifacts": {
            "inputs": [
                {
                    "kind": "artifact",
                    "artifact_id": artifact_handle.removeprefix("artifact:"),
                    "artifact_handle": artifact_handle,
                    "binding_key": "source_document",
                    "filename": "source.pdf",
                    "size_bytes": input_size_bytes,
                    "access": {
                        "transport": "presigned_url",
                        "mode": "read",
                        "download_url": input_path.as_uri(),
                        "max_size_bytes": input_size_bytes,
                    },
                }
            ],
            "outputs": outputs
            or [
                _output_descriptor(
                    artifact_id="md_out",
                    handle="artifact:md_out",
                    binding_key="markdown_artifact_handle",
                    filename="document.md",
                    content_type="text/markdown",
                ),
                _output_descriptor(
                    artifact_id="json_out",
                    handle="artifact:json_out",
                    binding_key="docling_json_artifact_handle",
                    filename="document.docling.json",
                    content_type="application/json",
                ),
            ],
        },
    }


def _output_descriptor(
    *,
    artifact_id: str,
    handle: str,
    binding_key: str,
    filename: str,
    content_type: str,
) -> dict[str, Any]:
    path = BUNDLE_ROOT / ".test-artifacts" / f"{artifact_id}-{filename}"
    path.parent.mkdir(exist_ok=True)
    if path.exists():
        path.unlink()
    return {
        "kind": "artifact",
        "artifact_id": artifact_id,
        "artifact_handle": handle,
        "binding_key": binding_key,
        "filename": filename,
        "content_type": content_type,
        "access": {
            "transport": "presigned_url",
            "mode": "write",
            "upload_url": path.as_uri(),
            "max_size_bytes": 50 * 1024 * 1024,
        },
        "_path": str(path),
    }


class _DoclingHandler(BaseHTTPRequestHandler):
    response_payload: ClassVar[dict[str, Any]] = {
        "document": {
            "md_content": "# Extracted\n\nHello Docling",
            "json_content": {
                "schema_name": "DoclingDocument",
                "body": {"children": []},
            },
        },
        "status": "success",
        "processing_time": 1.25,
        "timings": {"convert": 1.2},
        "errors": [],
    }
    requests: ClassVar[list[dict[str, Any]]] = []
    #: False plays a docling-serve without the asynchronous API.
    async_supported: ClassVar[bool] = True
    expected_api_key: ClassVar[str] = ""

    def _answer(self, status: int, payload: Any) -> None:
        encoded = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or "0")
        body = self.rfile.read(length)
        self.__class__.requests.append(
            {
                "method": "POST",
                "path": self.path,
                "headers": dict(self.headers),
                "body": body,
            }
        )
        expected_key = self.__class__.expected_api_key
        if expected_key and self.headers.get("X-Api-Key") != expected_key:
            self._answer(401, {"detail": self.headers.get("X-Api-Key")})
            return
        if self.path == "/v1/convert/file/async":
            if not self.__class__.async_supported:
                self._answer(404, {"detail": "Not Found"})
                return
            self._answer(200, {"task_id": "task-1", "task_status": "pending"})
            return
        self._answer(200, self.__class__.response_payload)

    def do_GET(self) -> None:
        self.__class__.requests.append(
            {"method": "GET", "path": self.path, "headers": dict(self.headers), "body": b""}
        )
        if self.path.startswith("/v1/status/poll/task-1"):
            self._answer(200, {"task_id": "task-1", "task_status": "success"})
            return
        if self.path == "/v1/result/task-1":
            self._answer(200, self.__class__.response_payload)
            return
        self._answer(404, {"detail": "Not Found"})

    def log_message(self, *_args: Any) -> None:
        return None


@pytest.fixture
def docling_server(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("FS_ALLOW_PRIVATE_REMOTE_URLS", "1")
    _DoclingHandler.requests = []
    _DoclingHandler.async_supported = True
    _DoclingHandler.expected_api_key = ""
    _DoclingHandler.response_payload = {
        "document": {
            "md_content": "# Extracted\n\nHello Docling",
            "json_content": {
                "schema_name": "DoclingDocument",
                "body": {"children": []},
            },
        },
        "status": "success",
        "processing_time": 1.25,
        "timings": {"convert": 1.2},
        "errors": [],
    }
    server = ThreadingHTTPServer(("127.0.0.1", 0), _DoclingHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", _DoclingHandler
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize(
    "saved_key,expected_key,expected_error",
    [
        ("probe-token", "probe-token", None),
        ("", "", None),
        ("rejected-token", "probe-token", "authentication_failed"),
        ("", "probe-token", "authentication_failed"),
    ],
)
def test_connection_action_uses_saved_credentials_without_workflow_artifacts(
    docling_server, saved_key, expected_key, expected_error
):
    import docling_extension

    base_url, handler = docling_server
    handler.expected_api_key = expected_key
    handler.response_payload = {
        "status": "success",
        "document": {"md_content": "Flow Steward Docling connection test"},
    }
    payload = {
        "contract_version": "extension_host_v2",
        "runtime_context": {field: None for field in ROOT_STEP_SCOPE},
        "action": {
            "action_id": "test_connection",
            "target": {
                "connection": {
                    "config": {"base_url": base_url},
                    "secrets": {"api_key": saved_key} if saved_key else {},
                },
            },
            "input": {},
        },
    }

    response = docling_extension.handle_payload(payload)

    if expected_error:
        assert response["ok"] is False
        assert response["error_code"] == expected_error
        assert saved_key == "" or saved_key not in json.dumps(response)
    else:
        assert response == {"ok": True, "result": {"status": "ok"}}
    (request,) = handler.requests
    assert request["method"] == "POST"
    assert request["path"] == "/v1/convert/file"
    assert request["headers"].get("X-Api-Key") == (saved_key or None)
    assert b"Flow Steward Docling connection test" in request["body"]


def test_convert_document_posts_once_and_writes_markdown_and_json_artifacts(
    tmp_path: Path,
    docling_server,
):
    import docling_extension

    base_url, handler = docling_server
    source = tmp_path / "source.pdf"
    source.write_bytes(b"%PDF test")
    payload = _payload(base_url=base_url, api_key="secret-key", input_body_path=source)

    response = docling_extension.handle_payload(payload)

    assert response["ok"] is True
    result = response["result"]
    assert result["provider_status"] == "success"
    assert result["markdown"] == "# Extracted\n\nHello Docling"
    assert result["markdown_chars"] == len("# Extracted\n\nHello Docling")
    assert result["markdown_preview"] == "# Extracted\n\nHello Docling"
    assert result["markdown_truncated"] is False
    assert result["processing_time"] == 1.25
    assert result["timings"] == {"convert": 1.2}
    assert result["markdown_artifact_handle"] == "artifact:md_out"
    assert result["docling_json_artifact_handle"] == "artifact:json_out"
    assert (BUNDLE_ROOT / ".test-artifacts" / "md_out-document.md").read_text() == (
        "# Extracted\n\nHello Docling"
    )
    stored_json = json.loads(
        (BUNDLE_ROOT / ".test-artifacts" / "json_out-document.docling.json").read_text()
    )
    assert stored_json["schema_name"] == "DoclingDocument"

    # Submitted once, polled until done, then the result is fetched; every call
    # carries the API key.
    assert [(r["method"], r["path"].split("?")[0]) for r in handler.requests] == [
        ("POST", "/v1/convert/file/async"),
        ("GET", "/v1/status/poll/task-1"),
        ("GET", "/v1/result/task-1"),
    ]
    assert "wait=" in handler.requests[1]["path"]
    assert all(r["headers"]["X-Api-Key"] == "secret-key" for r in handler.requests)
    request = handler.requests[0]
    body = request["body"]
    assert b'name="to_formats"\r\n\r\nmd' in body
    assert b'name="to_formats"\r\n\r\njson' in body
    assert b'name="image_export_mode"\r\n\r\nplaceholder' in body
    assert b'name="from_formats"\r\n\r\npdf' in body
    assert b'name="do_ocr"\r\n\r\ntrue' in body
    assert b'name="do_table_structure"\r\n\r\nfalse' in body


def test_convert_document_reports_each_stage_before_it_runs(
    tmp_path: Path,
    docling_server,
    monkeypatch: pytest.MonkeyPatch,
):
    import docling_extension

    base_url, handler = docling_server
    source = tmp_path / "source.pdf"
    source.write_bytes(b"%PDF test")
    stages: list[tuple[str, int]] = []
    monkeypatch.setattr(
        docling_extension,
        "report_progress",
        lambda message="", **_kwargs: stages.append((message, len(handler.requests))),
    )

    response = docling_extension.handle_payload(
        _payload(base_url=base_url, api_key="secret-key", input_body_path=source)
    )

    assert response["ok"] is True
    assert stages == [
        ("Reading the document", 0),
        ("Converting the document (1 KB) with Docling; this can take a few minutes", 0),
        ("Saving the Markdown and Docling JSON files", 3),
    ]


def test_private_docling_url_is_rejected_before_artifact_read_or_api_key_send(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    import docling_extension

    monkeypatch.delenv("FS_ALLOW_PRIVATE_REMOTE_URLS", raising=False)
    source = tmp_path / "source.pdf"
    source.write_bytes(b"%PDF test")
    read_attempt = False

    def fail_read(*_args: Any, **_kwargs: Any) -> bytes:
        nonlocal read_attempt
        read_attempt = True
        raise AssertionError("artifact body must not be read before URL preflight")

    monkeypatch.setattr(docling_extension, "read_artifact_bytes", fail_read)

    response = docling_extension.handle_payload(
        _payload(
            base_url="http://127.0.0.1:5001",
            api_key="secret-key",
            input_body_path=source,
        )
    )

    assert response["ok"] is False
    assert response["error_code"] == "network_blocked"
    assert read_attempt is False


def test_convert_document_uses_preflight_pins_for_provider_request(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    import docling_extension

    source = tmp_path / "source.pdf"
    source.write_bytes(b"%PDF test")
    captured: dict[str, Any] = {}

    class _Response:
        status = 200

        def __init__(self) -> None:
            self._read = False
            self.url = ""

        def read(self, _size: int = -1) -> bytes:
            if self._read:
                return b""
            self._read = True
            if self.url.endswith("/v1/convert/file/async"):
                answer: dict[str, Any] = {"task_id": "t-1", "task_status": "started"}
            elif "/v1/status/poll/" in self.url:
                answer = {"task_id": "t-1", "task_status": "success"}
            else:
                answer = {
                    "document": {"md_content": "ok", "json_content": {}},
                    "status": "success",
                }
            return json.dumps(answer).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

    def _open(request: Any, **kwargs: Any) -> _Response:
        captured.setdefault("urls", []).append(request.full_url)
        captured.setdefault("pinned_ips", set()).add(kwargs.get("pinned_ips"))
        answer = _Response()
        answer.url = request.full_url
        return answer

    monkeypatch.setattr(
        docling_extension,
        "_preflight_docling_url",
        lambda _url: ("https://docling.example", ("203.0.113.10",)),
    )
    monkeypatch.setattr(docling_extension, "open_pinned_url", _open)

    response = docling_extension.handle_payload(
        _payload(base_url="https://docling.example", input_body_path=source)
    )

    assert response["ok"] is True
    assert [url.split("?")[0] for url in captured["urls"]] == [
        "https://docling.example/v1/convert/file/async",
        "https://docling.example/v1/status/poll/t-1",
        "https://docling.example/v1/result/t-1",
    ]
    assert captured["pinned_ips"] == {("203.0.113.10",)}


@pytest.mark.parametrize(
    ("url", "resolved_ips", "allowed"),
    [
        ("http://host.docker.internal:5001", ["192.168.65.2"], False),
        ("http://docling:5001", ["172.18.0.10"], False),
        ("http://host.docker.internal:5001", ["192.168.65.2"], True),
        ("http://docling:5001", ["172.18.0.10"], True),
    ],
)
def test_docling_url_policy_covers_docker_hosts(
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    resolved_ips: list[str],
    allowed: bool,
):
    import docling_extension

    if allowed:
        monkeypatch.setenv("FS_ALLOW_PRIVATE_REMOTE_URLS", "1")
    else:
        monkeypatch.delenv("FS_ALLOW_PRIVATE_REMOTE_URLS", raising=False)
    monkeypatch.setattr(
        docling_extension,
        "resolve_pinned_ips",
        lambda *_args, **_kwargs: list(resolved_ips),
    )

    if allowed:
        assert docling_extension.preflight_docling_url(url) == url
    else:
        with pytest.raises(docling_extension.DoclingError, match="network_blocked"):
            docling_extension.preflight_docling_url(url)


def test_partial_success_requires_both_outputs(tmp_path: Path, docling_server):
    import docling_extension

    base_url, handler = docling_server
    handler.response_payload = {
        "document": {"md_content": "# Extracted"},
        "status": "partial_success",
        "processing_time": 0.5,
        "timings": {},
        "errors": [{"message": "json export missing"}],
    }
    source = tmp_path / "source.pdf"
    source.write_bytes(b"%PDF test")

    response = docling_extension.handle_payload(_payload(base_url=base_url, input_body_path=source))

    assert response["ok"] is False
    assert response["error_code"] == "missing_docling_json"
    assert response["result"]["provider_status"] == "partial_success"
    assert response["result"]["errors"] == [
        {"code": "provider_error", "message": "json export missing"}
    ]


def test_success_with_empty_markdown_writes_zero_byte_artifact(tmp_path: Path, docling_server):
    import docling_extension

    base_url, handler = docling_server
    handler.response_payload = {
        "document": {
            "md_content": "",
            "json_content": {
                "schema_name": "DoclingDocument",
                "body": {"children": []},
            },
        },
        "status": "success",
        "processing_time": 0.2,
        "timings": {},
        "errors": [],
    }
    source = tmp_path / "source.pdf"
    source.write_bytes(b"%PDF test")

    response = docling_extension.handle_payload(_payload(base_url=base_url, input_body_path=source))

    assert response["ok"] is True
    assert response["result"]["markdown_preview"] == ""
    assert response["result"]["markdown_truncated"] is False
    assert (BUNDLE_ROOT / ".test-artifacts" / "md_out-document.md").read_bytes() == b""


def test_provider_failure_status_precedes_missing_outputs_and_normalizes_docling_errors(
    tmp_path: Path,
    docling_server,
):
    import docling_extension

    base_url, handler = docling_server
    handler.response_payload = {
        "document": {},
        "status": "failure",
        "processing_time": 0.1,
        "timings": {},
        "errors": [
            {
                "category": "input_format",
                "error_message": "unsupported image encoding",
            }
        ],
    }
    source = tmp_path / "source.pdf"
    source.write_bytes(b"%PDF test")

    response = docling_extension.handle_payload(_payload(base_url=base_url, input_body_path=source))

    assert response["ok"] is False
    assert response["error_code"] == "provider_failed"
    assert response["result"]["errors"] == [
        {"code": "input_format", "message": "unsupported image encoding"}
    ]


def test_inline_provider_metadata_is_bounded(tmp_path: Path, docling_server):
    import docling_extension

    base_url, handler = docling_server
    handler.response_payload = {
        "document": {
            "md_content": "ok",
            "json_content": {"schema_name": "DoclingDocument"},
        },
        "status": "success",
        "processing_time": 0.1,
        "timings": {
            "oversized": "x" * (6 * 1024 * 1024),
            "nested": {
                f"branch_{idx}": {f"leaf_{leaf}": "x" * 1000 for leaf in range(10)}
                for idx in range(10)
            },
            **{f"step_{idx}": idx for idx in range(40)},
        },
        "errors": [{"code": "c" * 400, "message": "m" * 2000}],
    }
    source = tmp_path / "source.pdf"
    source.write_bytes(b"%PDF test")

    response = docling_extension.handle_payload(_payload(base_url=base_url, input_body_path=source))

    encoded = json.dumps(response, ensure_ascii=False)
    assert len(encoded.encode("utf-8")) <= 64 * 1024
    assert len(response["result"]["timings"]) <= 20
    assert len(response["result"]["timings"]["oversized"]) <= 1000
    assert len(response["result"]["errors"][0]["code"]) <= 128
    assert len(response["result"]["errors"][0]["message"]) <= 1000


@pytest.mark.parametrize("scope", [ROOT_STEP_SCOPE, GROUP_STEP_SCOPE, FOR_EACH_STEP_SCOPE])
def test_every_final_scope_owner_converts_and_writes_artifacts(
    tmp_path: Path, docling_server, scope: dict[str, Any]
):
    import docling_extension

    base_url, handler = docling_server
    source = tmp_path / "source.pdf"
    source.write_bytes(b"%PDF test")

    response = docling_extension.handle_payload(
        _payload(base_url=base_url, input_body_path=source, scope=scope)
    )

    assert response["ok"] is True
    assert response["result"]["markdown_artifact_handle"] == "artifact:md_out"
    assert (BUNDLE_ROOT / ".test-artifacts" / "md_out-document.md").read_text() == (
        "# Extracted\n\nHello Docling"
    )
    assert len(handler.requests) == 3


@pytest.mark.parametrize(
    ("contract_version", "scope", "reason"),
    [
        ("extension_host_v1", FOR_EACH_STEP_SCOPE, "Unsupported host contract"),
        ("", FOR_EACH_STEP_SCOPE, "Unsupported host contract"),
        (
            "extension_host_v2",
            {k: v for k, v in FOR_EACH_STEP_SCOPE.items() if k != "for_each_id"},
            "misses execution scope",
        ),
        (
            "extension_host_v2",
            {**FOR_EACH_STEP_SCOPE, "group_id": "prepare_documents"},
            "both a Group and a For each",
        ),
        (
            "extension_host_v2",
            {**ROOT_STEP_SCOPE, "step_execution_id": None},
            "without its logical execution",
        ),
    ],
)
def test_foreign_or_incomplete_envelope_is_refused_before_any_effect(
    tmp_path: Path,
    docling_server,
    monkeypatch: pytest.MonkeyPatch,
    contract_version: str,
    scope: dict[str, Any],
    reason: str,
):
    import docling_extension

    base_url, handler = docling_server
    source = tmp_path / "source.pdf"
    source.write_bytes(b"%PDF test")

    def fail_read(*_args: Any, **_kwargs: Any) -> bytes:
        raise AssertionError("the input artifact must not be read for a refused envelope")

    monkeypatch.setattr(docling_extension, "read_artifact_bytes", fail_read)
    payload = _payload(base_url=base_url, input_body_path=source, scope=scope)
    payload["contract_version"] = contract_version

    response = docling_extension.handle_payload(payload)

    assert response["ok"] is False
    assert response["error_code"] == "invalid_host_envelope"
    assert reason in response["error"]
    assert response["definitely_no_external_effect"] is True
    assert handler.requests == []


def test_main_returns_nonzero_for_error_envelope(tmp_path: Path):
    payload = {
        "contract_version": "extension_host_v2",
        "runtime_context": dict(ROOT_STEP_SCOPE),
        "action": {
            "action_id": "convert_document",
            "input": {},
            "target": {"connection": {"config": {}}},
        },
    }

    proc = subprocess.run(
        [sys.executable, "main.py"],
        cwd=BUNDLE_ROOT,
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=False,
    )

    assert proc.returncode == 2
    response = json.loads(proc.stdout)
    assert response["ok"] is False
    assert response["error_code"] == "invalid_payload"


def test_main_handles_malformed_stdin_without_traceback():
    proc = subprocess.run(
        [sys.executable, "main.py"],
        cwd=BUNDLE_ROOT,
        input="{not-json",
        text=True,
        capture_output=True,
        check=False,
    )

    assert proc.returncode == 2
    assert proc.stderr == ""
    response = json.loads(proc.stdout)
    assert response["ok"] is False
    assert response["error_code"] == "invalid_json"


def test_input_artifact_size_is_capped_before_provider_call(tmp_path: Path, docling_server):
    import docling_extension

    base_url, handler = docling_server
    source = tmp_path / "source.pdf"
    source.write_bytes(b"not actually huge")

    response = docling_extension.handle_payload(
        _payload(
            base_url=base_url,
            input_body_path=source,
            input_size_bytes=20 * 1024 * 1024 + 1,
        )
    )

    assert response["ok"] is False
    assert response["error_code"] == "input_too_large"
    assert handler.requests == []


def test_inline_markdown_returns_the_whole_document_beyond_the_preview():
    import docling_extension

    document = 'Ünïcode line with "quotes"\n' * 2000
    assert len(document) > docling_extension.MARKDOWN_PREVIEW_MAX_CHARS
    assert docling_extension._inline_markdown(document) == document


def test_inline_markdown_cuts_only_at_the_output_limit(monkeypatch):
    import json

    import docling_extension

    monkeypatch.setattr(docling_extension, "MARKDOWN_INLINE_MAX_BYTES", 1000)
    document = "ж\n" * 2000
    inline = docling_extension._inline_markdown(document)
    assert document.startswith(inline)
    assert len(json.dumps(inline, ensure_ascii=False).encode("utf-8")) <= 1000
    assert len(json.dumps(document[: len(inline) + 1], ensure_ascii=False).encode("utf-8")) > 1000


def test_a_service_without_the_async_api_gets_the_single_sync_request(
    tmp_path: Path, docling_server
):
    import docling_extension

    base_url, handler = docling_server
    handler.async_supported = False
    source = tmp_path / "source.pdf"
    source.write_bytes(b"%PDF test")

    response = docling_extension.handle_payload(_payload(base_url=base_url, input_body_path=source))

    assert response["ok"] is True
    assert response["result"]["markdown"] == "# Extracted\n\nHello Docling"
    assert [(r["method"], r["path"]) for r in handler.requests] == [
        ("POST", "/v1/convert/file/async"),
        ("POST", "/v1/convert/file"),
    ]
    # The fallback sends the very same multipart body.
    assert handler.requests[0]["body"] == handler.requests[1]["body"]


def _scripted_calls(monkeypatch: pytest.MonkeyPatch, answers: list[dict[str, Any]]):
    import docling_extension

    calls: list[dict[str, Any]] = []

    def _call(url: str, **kwargs: Any) -> dict[str, Any]:
        calls.append({"url": url, **kwargs})
        return answers.pop(0) if len(answers) > 1 else answers[0]

    monkeypatch.setattr(docling_extension, "_docling_call", _call)
    return calls


def test_the_request_timeout_bounds_the_whole_conversion(monkeypatch: pytest.MonkeyPatch):
    import docling_extension

    clock = iter([0.0, 0.0, 1.0, 6.0, 6.0, 6.0, 7.0, 11.0])
    monkeypatch.setattr(docling_extension.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(docling_extension.time, "sleep", lambda _s: None)
    calls = _scripted_calls(
        monkeypatch,
        [
            {"task_id": "t-1", "task_status": "pending"},
            {"task_id": "t-1", "task_status": "started"},
        ],
    )

    with pytest.raises(docling_extension.DoclingError) as raised:
        docling_extension._convert_async(
            "http://docling/",
            b"x",
            "multipart/form-data",
            timeout_seconds=10,
            api_key="",
            pinned_ips=(),
        )

    assert raised.value.code == "provider_request_failed"
    assert "within 10 seconds" in str(raised.value)
    # Each poll asks for no longer than what is left of the timeout.
    assert [c["url"].split("wait=")[1] for c in calls[1:]] == ["10.0", "4.0"]


def test_a_task_id_that_is_not_an_id_is_refused(monkeypatch: pytest.MonkeyPatch):
    import docling_extension

    _scripted_calls(monkeypatch, [{"task_id": "../result/other", "task_status": "pending"}])

    with pytest.raises(docling_extension.DoclingError) as raised:
        docling_extension._convert_async(
            "http://docling/",
            b"x",
            "multipart/form-data",
            timeout_seconds=10,
            api_key="",
            pinned_ips=(),
        )

    assert raised.value.code == "invalid_provider_response"


def test_a_service_that_ignores_wait_is_not_polled_in_a_tight_loop(
    monkeypatch: pytest.MonkeyPatch,
):
    import docling_extension

    slept: list[float] = []
    monkeypatch.setattr(docling_extension.time, "sleep", slept.append)
    answers = [
        {"task_id": "t-1", "task_status": "pending"},
        {"task_id": "t-1", "task_status": "started"},
        {"task_id": "t-1", "task_status": "success"},
        {"status": "success", "document": {}},
    ]
    calls = _scripted_calls(monkeypatch, answers)

    result = docling_extension._convert_async(
        "http://docling/",
        b"x",
        "multipart/form-data",
        timeout_seconds=30,
        api_key="",
        pinned_ips=(),
    )

    assert result == {"status": "success", "document": {}}
    assert calls[-1]["url"] == "http://docling/v1/result/t-1"
    assert len(slept) == 1 and 0 < slept[0] <= docling_extension.STATUS_POLL_MIN_INTERVAL_SECONDS
