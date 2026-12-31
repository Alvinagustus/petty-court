"""Tests for Box append-only client multipart ordering, SHA-256 verification, and zero removals."""

import hashlib
import json
from pathlib import Path

import httpx
import pytest

from bailiff.box_client import BoxClient, build_upload_multipart


def test_multipart_places_attributes_before_file():
    parts = build_upload_multipart("verdict.json", "12345", b'{"ok":true}', "application/json")
    assert [name for name, _ in parts] == ["attributes", "file"]
    attrs_raw = parts[0][1][1]
    assert json.loads(attrs_raw) == {"name": "verdict.json", "parent": {"id": "12345"}}


def test_box_client_contains_zero_delete_operations():
    source = Path(__file__).resolve().parent.parent / "bailiff" / "box_client.py"
    text = source.read_text(encoding="utf-8").lower()
    assert "delete" not in text


@pytest.mark.asyncio
async def test_commit_and_verify_recomputes_sha256_and_handles_409():
    payload = b'{"verdict":"GUILTY","penalty":"Buy 2 spicy ramens"}'
    expected_sha256 = hashlib.sha256(payload).hexdigest()
    seen_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(f"{request.method} {request.url.path}")
        assert "authorization" not in {k.lower() for k in request.headers.keys()}

        if request.method == "POST" and request.url.path.endswith("/2.0/folders"):
            body = json.loads(request.content.decode("utf-8"))
            if body["name"] == "PettyCourt":
                return httpx.Response(
                    409,
                    json={"context_info": {"conflicts": [{"id": "100"}]}},
                )
            return httpx.Response(201, json={"id": "200"})

        if request.method == "POST" and request.url.path.endswith("/upload/files/content"):
            raw = request.content
            assert raw.find(b'name="attributes"') < raw.find(b'name="file"')
            return httpx.Response(
                201,
                json={"entries": [{"id": "999", "etag": "1", "sha1": "abc123"}]},
            )

        if request.method == "GET" and request.url.path.endswith("/2.0/files/999"):
            return httpx.Response(
                200,
                json={"id": "999", "name": "verdict.json", "etag": "1", "sha1": "abc123", "size": len(payload)},
            )

        if request.method == "GET" and request.url.path.endswith("/2.0/files/999/content"):
            return httpx.Response(200, content=payload)

        return httpx.Response(404, json={"error": "unexpected"})

    client = BoxClient(
        base_url="https://box.gateway.test",
        transport=httpx.MockTransport(handler),
    )
    commit = await client.commit_case_files(
        "PC-TEST-1",
        [{"name": "verdict.json", "content_bytes": payload, "mime": "application/json"}],
    )
    assert commit["status"] == "COMMITTED"
    assert commit["files"][0]["file_id"] == "999"
    assert commit["files"][0]["sha256"] == expected_sha256

    verified = await client.verify_file("999")
    assert verified["box_sha256"] == expected_sha256
    assert verified["etag"] == "1"
    assert verified["sha1"] == "abc123"
    assert any("/upload/files/content" in p for p in seen_paths)


@pytest.mark.asyncio
async def test_409_file_conflict_checks_sha1_and_validates_folder_id():
    from bailiff.box_client import BoxPermanentError

    payload = b'{"case":"same"}'
    matching_sha1 = hashlib.sha1(payload).hexdigest()

    def make_handler(remote_sha1: str):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path.endswith("/upload/files/content"):
                return httpx.Response(409, json={"context_info": {"conflicts": [{"id": "555"}]}})
            if request.method == "GET" and request.url.path.endswith("/2.0/files/555"):
                return httpx.Response(
                    200,
                    json={"id": "555", "name": "verdict.json", "etag": "0", "sha1": remote_sha1, "size": len(payload)},
                )
            return httpx.Response(404)
        return handler

    ok_client = BoxClient(base_url="https://box.test", transport=httpx.MockTransport(make_handler(matching_sha1)))
    res = await ok_client.commit_case_files(
        "PC-409-OK",
        [{"name": "verdict.json", "content_bytes": payload, "mime": "application/json"}],
        box_folder_id="123",
    )
    assert res["status"] == "COMMITTED"

    bad_client = BoxClient(base_url="https://box.test", transport=httpx.MockTransport(make_handler("0" * 40)))
    with pytest.raises(BoxPermanentError, match="mismatched content"):
        await bad_client.commit_case_files(
            "PC-409-BAD",
            [{"name": "verdict.json", "content_bytes": payload, "mime": "application/json"}],
            box_folder_id="123",
        )

    with pytest.raises(BoxPermanentError, match="box_folder_id"):
        await ok_client.commit_case_files(
            "PC-BAD-FOLDER",
            [{"name": "verdict.json", "content_bytes": payload, "mime": "application/json"}],
            box_folder_id="../evil",
        )
