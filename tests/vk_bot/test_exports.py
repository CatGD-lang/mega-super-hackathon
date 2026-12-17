from __future__ import annotations

import aiohttp
import pytest

from app.vk.domain.exports import MAX_CSV_BYTES, CsvUpload, attachment
from app.vk.transport.errors import VkError


class Response:
    def __init__(self, *, status=200, content_type="application/json", raw=b'{"file":"opaque"}'):
        self.content = self
        self.content_type = content_type
        self.status = status
        self.raw = raw

    async def iter_chunked(self, size):
        for offset in range(0, len(self.raw), size):
            yield self.raw[offset:offset + size]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None


class Http:
    def __init__(self, response):
        self.calls = []
        self.response = response

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response


async def test_csv_multipart_uses_only_exact_verified_host_without_redirects():
    http = Http(Response())
    upload = CsvUpload(http, "cs17.userapi.com")
    assert await upload("https://cs17.userapi.com/post?opaque=1", b"csv") == "opaque"
    [(url, options)] = http.calls
    assert str(url) == "https://cs17.userapi.com/post?opaque=1"
    assert set(options) == {"data", "allow_redirects", "auto_decompress", "timeout"}
    assert isinstance(options["data"], aiohttp.FormData) and options["data"].is_multipart
    assert options["allow_redirects"] is options["auto_decompress"] is False


@pytest.mark.parametrize("endpoint", [None, "http://cs17.userapi.com/upload",
                                     "https://cs17.userapi.com.evil.test/post",
                                     "https://cs18.userapi.com/post",
                                     "https://cs17.userapi.com:8080/post",
                                     "https://user:pass@cs17.userapi.com/post",
                                     "https://cs17.userapi.com/post#fragment"])
async def test_csv_upload_rejects_unverified_endpoints_before_post(endpoint):
    http = Http(Response())
    with pytest.raises(VkError):
        await CsvUpload(http, "cs17.userapi.com")(endpoint, b"csv")
    assert not http.calls


@pytest.mark.parametrize("response", [Response(status=302), Response(raw=b"x" * 8193),
                                      Response(content_type="text/html"),
                                      Response(raw=b'{"file":"key","error":1}'),
                                      Response(raw=b'{"file":17}')])
async def test_csv_upload_rejects_failed_or_unbounded_responses(response):
    http = Http(response)
    with pytest.raises(VkError):
        await CsvUpload(http, "cs17.userapi.com")("https://cs17.userapi.com/upload", b"csv")
    assert len(http.calls) == 1


async def test_csv_upload_rejects_large_input_before_request():
    http = Http(Response())
    with pytest.raises(VkError):
        await CsvUpload(http, "cs17.userapi.com")(
            "https://cs17.userapi.com/upload", b"x" * (MAX_CSV_BYTES + 1),
        )
    assert not http.calls


@pytest.mark.parametrize("doc", [{"owner_id": True, "id": 4}, {"owner_id": 4, "id": 0},
                                 {"owner_id": 4, "id": 5, "access_key": "k,wall-7_1"}])
def test_document_requires_exact_single_doc(doc):
    assert attachment({"type": "doc", "doc": doc}) is None
