# Modified 2026-12-09 by Qua-Drant for gpool (derived from HanaokaYuzu/Gemini-API by UZQueen, GNU AGPL-3.0).
# AGPL-3.0 §5(a) summary: Replaced file upload helper with a fail-closed PermissionError stub.
# Modified 2026-12-11: removed unused _generate_random_name and parse_file_name helpers.
import io
from pathlib import Path

from curl_cffi.requests import AsyncSession


async def upload_file(
    file: str | Path | bytes | io.BytesIO,
    client: AsyncSession,
    push_id: str,
    filename: str | None = None,
    verbose: bool = False,
) -> str:
    raise PermissionError("File reading for upload and file uploads are disabled.")
