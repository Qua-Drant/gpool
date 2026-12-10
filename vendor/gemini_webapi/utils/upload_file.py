import io
import mimetypes
import random
from pathlib import Path

from curl_cffi import CurlMime
from curl_cffi.requests import AsyncSession
from pydantic import ConfigDict, validate_call

from gemini_webapi.constants import Endpoint, Headers, format_http_version

from .logger import logger


def _generate_random_name(extension: str = ".txt") -> str:
    """Generate a random filename using a large integer for better performance."""
    return f"input_{random.randint(1000000, 9999999)}{extension}"


async def upload_file(
    file: str | Path | bytes | io.BytesIO,
    client: AsyncSession,
    push_id: str,
    filename: str | None = None,
    verbose: bool = False,
) -> str:
    raise PermissionError("File reading for upload and file uploads are disabled.")

def parse_file_name(file: str | Path | bytes | io.BytesIO) -> str:
    """Parse the file name from the given path or generate a random one for in-memory data.

    Parameters
    ----------
    file : `str` | `Path` | `bytes` | `io.BytesIO`
        Path to the file or file content.

    Returns
    -------
    `str`
        File name with extension.

    """
    if isinstance(file, (str, Path)):
        file = Path(file)
        if not file.is_file():
            raise ValueError(f"{file} is not a valid file.")
        return file.name

    return _generate_random_name()
