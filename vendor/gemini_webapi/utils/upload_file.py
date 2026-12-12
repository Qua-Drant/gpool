# Modified 2026-12-09 by Qua-Drant for gpool (derived from HanaokaYuzu/Gemini-API by UZQueen, GNU AGPL-3.0).
# AGPL-3.0 §5(a) summary: Replaced path-based file upload helper with a fail-closed PermissionError stub.
# Modified 2026-12-11: removed unused _generate_random_name and parse_file_name helpers; added zero-disk
# pure-bytes upload_file_bytes using curl_cffi.CurlMime over restricted SessionTransport without cookies.
# Modified 2026-12-12: replaced generic check_response with cookieless upload response validation allowing
# plain-text handles under text/html while rejecting HTML/verification bodies; catch curl_cffi Timeout.
import io
from pathlib import Path

from curl_cffi import CurlMime
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException, Timeout

from gemini_webapi.constants import DEFAULT_PUSH_ID, Endpoint, Headers
from gemini_webapi.exceptions import APIError, TemporarilyBlockedError, TimeoutError

from .local_transport import SessionTransport, _HTML_START, _VERIFICATION

_ALLOWED_UPLOAD_MIMES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif"})


async def upload_file(
    file: str | Path | bytes | io.BytesIO,
    client: AsyncSession,
    push_id: str,
    filename: str | None = None,
    verbose: bool = False,
) -> str:
    raise PermissionError("File reading for upload and file uploads are disabled.")


async def upload_file_bytes(
    data: bytes,
    mime_type: str,
    filename: str,
    *,
    transport: SessionTransport,
    push_id: str,
    proxy: str | None = None,
) -> str:
    """Upload validated in-memory image bytes via CurlMime without touching the filesystem."""
    if not isinstance(transport, SessionTransport):
        raise PermissionError("Image upload requires the restricted session transport.")
    if proxy is not None and proxy != transport.local_proxy:
        raise PermissionError("Proxy overrides are forbidden.")
    if not isinstance(data, bytes):
        raise TypeError("upload_file_bytes requires raw in-memory bytes, never a file path.")
    if not data:
        raise ValueError("Upload image data must not be empty.")
    if not isinstance(mime_type, str) or mime_type not in _ALLOWED_UPLOAD_MIMES:
        raise ValueError(f"Unsupported upload MIME type: {mime_type!r}.")
    if (
        not isinstance(filename, str)
        or not filename
        or any(ch in filename for ch in ("/", "\\", "\x00", "\r", "\n"))
    ):
        raise ValueError("Invalid upload filename.")

    effective_push_id = (push_id or "").strip() if isinstance(push_id, str) else ""
    if any(ch in effective_push_id for ch in ("\r", "\n", "\x00")):
        raise ValueError("Invalid Push-ID header value.")
    if not effective_push_id:
        effective_push_id = DEFAULT_PUSH_ID

    mime = CurlMime()
    try:
        mime.addpart(
            name="file",
            content_type=mime_type,
            filename=filename,
            data=data,
        )
        try:
            response = await transport.post(
                Endpoint.UPLOAD,
                headers={
                    **Headers.UPLOAD.value,
                    "Push-ID": effective_push_id,
                },
                multipart=mime,
            )
        except Timeout:
            raise TimeoutError("The request timed out while uploading image data.") from None
        except RequestException:
            raise APIError("Image upload request failed.") from None
    finally:
        mime.close()

    status = response.status_code
    if status == 429:
        raise TemporarilyBlockedError("Google rate-limited the image upload request.")
    if status != 200:
        raise APIError(
            f"Image upload failed with HTTP {status}.",
            status_code=status,
        )
    raw_text = response.text or ""
    if _HTML_START.match(raw_text) or _VERIFICATION.search(raw_text):
        raise APIError(
            "Image upload returned an HTML or verification page instead of a handle.",
            status_code=status,
        )
    handle = raw_text.strip()
    if not handle or any(ch in handle for ch in ("\r", "\n", "\x00", "<")):
        raise APIError(
            "Image upload returned an invalid or empty handle.",
            status_code=status,
        )
    return handle
