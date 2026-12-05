"""HTTPS capability download transport. MCP JSON never carries the file itself."""

from __future__ import annotations

import base64
import logging
import re
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from typing import Any
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from data_collector.domain.exceptions import DomainError
from data_collector.services.record_attachments import RecordAttachments

_RANGE = re.compile(r"bytes=([0-9]{0,20})-([0-9]{0,20})\Z")
_PRIVATE = {
    "Cache-Control": "private, no-store, no-transform",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Robots-Tag": "noindex, nofollow",
    "Content-Security-Policy": "default-src 'none'; sandbox",
}


class DownloadAccessLogFilter(logging.Filter):
    """Keep the request in Uvicorn access logs without its bearer capability."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if (
            isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str)
            and args[2].startswith("/mcp/download/")
        ):
            record.args = (*args[:2], "/mcp/download/[redacted]", *args[3:])
        return True


def _range(value: str, length: int) -> tuple[int, int] | None:
    match = _RANGE.fullmatch(value)
    if not match or length == 0:
        return None
    first, last = match.groups()
    if not first:
        suffix = int(last or "0")
        return (max(length - suffix, 0), length - 1) if suffix > 0 else None
    start = int(first)
    end = min(int(last), length - 1) if last else length - 1
    return (start, end) if start <= end else None


class DownloadResponse(StreamingResponse):
    def __init__(
        self,
        chunks: Iterator[bytes],
        stack: ExitStack,
        **kwargs: Any,
    ) -> None:
        super().__init__(chunks, **kwargs)
        self._stack = stack
        self._chunks = chunks

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                close = getattr(self._chunks, "close", None)
                if close:
                    close()
            finally:
                self._stack.close()


def download_endpoint(service: RecordAttachments) -> Callable[[Request], Response]:
    def endpoint(request: Request) -> Response:
        stack = ExitStack()
        with stack:
            try:
                stack.enter_context(service.slot())
                actor, scope, attachment, info = service.redeem(request.path_params["secret"])
                size = info["size"]
                etag = '"' + info["sha256"] + '"'
                headers = {
                    **_PRIVATE,
                    "Accept-Ranges": "bytes",
                    "ETag": etag,
                    "Repr-Digest": "sha-256=:"
                    + base64.b64encode(bytes.fromhex(info["sha256"])).decode("ascii")
                    + ":",
                    "Content-Disposition": "attachment; filename*=UTF-8''"
                    + quote(info["filename"], safe=""),
                }
                byte_range = request.headers.get("Range")
                if_range = request.headers.get("If-Range")
                start, end = 0, size - 1
                status = 200
                if byte_range and (not if_range or if_range == etag):
                    selected = _range(byte_range, size)
                    if selected is None:
                        return Response(
                            status_code=416,
                            headers={**headers, "Content-Range": f"bytes */{size}"},
                        )
                    start, end = selected
                    status = 206
                    headers["Content-Range"] = f"bytes {start}-{end}/{size}"
                count = end - start + 1
                headers["Content-Length"] = str(count)
                if request.method == "HEAD":
                    return Response(
                        status_code=status,
                        headers=headers,
                        media_type=info["mime_type"],
                    )
                chunks = service.stream(actor, scope, attachment, start, count)
                return DownloadResponse(
                    chunks,
                    stack.pop_all(),
                    status_code=status,
                    headers=headers,
                    media_type=info["mime_type"],
                )
            except DomainError as exc:
                headers = dict(_PRIVATE)
                if exc.retry_after:
                    headers["Retry-After"] = str(exc.retry_after)
                return JSONResponse(
                    {"error": {"code": exc.code, "message": exc.message}},
                    status_code=exc.http_status,
                    headers=headers,
                )

    return endpoint
