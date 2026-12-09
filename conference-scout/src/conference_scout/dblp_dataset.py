"""Download the official DBLP XML dump and DTD on demand.

Both files must be in the same directory because the XML references dblp.dtd.
Partial downloads are stored under .part and never treated as complete.
"""
import gzip
import logging
import os
from pathlib import Path

import requests

logger = logging.getLogger(__name__)

DBLP_FILES = {
    "dblp.dtd": "https://dblp.org/xml/dblp.dtd",
    "dblp.xml.gz": "https://dblp.org/xml/dblp.xml.gz",
}
CHUNK_SIZE = 1024 * 1024


def _looks_valid(path: Path) -> bool:
    """Perform a quick check before reusing an existing dataset file.

    Full gzip integrity validation is performed on newly downloaded files.
    Avoid decompressing the entire 1.1 GB dump just to decide whether to reuse
    an existing local copy.
    """
    if not path.is_file() or path.stat().st_size == 0:
        return False
    if path.name == "dblp.xml.gz":
        if path.stat().st_size < 1024 * 1024:
            return False
        with path.open("rb") as stream:
            return stream.read(2) == b"\x1f\x8b"
    if path.name == "dblp.dtd":
        return path.stat().st_size > 100
    return False


def _download(url: str, target: Path) -> None:
    partial = target.with_name(target.name + ".part")
    # A previous interrupted download must not be mistaken for a complete file.
    partial.unlink(missing_ok=True)
    logger.info("Downloading %s to %s", url, target)
    try:
        with requests.get(
            url,
            stream=True,
            timeout=(30, 120),
            headers={"User-Agent": "ConferenceScout/1.0 (academic dataset downloader)"},
        ) as response:
            response.raise_for_status()
            expected = response.headers.get("Content-Length")
            received = 0
            with partial.open("wb") as output:
                for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
                    if chunk:
                        output.write(chunk)
                        received += len(chunk)
            if expected is not None and received != int(expected):
                raise IOError(f"Incomplete download: {received} of {expected} bytes")
        # Validate the temporary file before replacing the existing good copy.
        if target.name == "dblp.xml.gz":
            if partial.stat().st_size < 1024 * 1024:
                raise IOError(f"Downloaded file is too small to be a valid {target.name}")
            with gzip.open(partial, "rb") as compressed:
                while compressed.read(CHUNK_SIZE):
                    pass
        elif partial.stat().st_size <= 100:
            raise IOError(f"Downloaded file is not a valid {target.name}")
        os.replace(partial, target)
        logger.info("Downloaded %s (%.1f MB)", target.name, received / 1048576)
    except Exception:
        partial.unlink(missing_ok=True)
        raise


def ensure_dblp_dataset(
    dataset_dir: str | Path,
    force_refresh: bool = False,
) -> Path:
    """Ensure the DBLP XML dump and DTD exist, optionally refreshing both.

    Args:
        dataset_dir: Directory in which ``dblp.xml.gz`` and ``dblp.dtd`` live.
        force_refresh: If True, download the latest official files even when
            valid local copies already exist. Existing files are replaced only
            after their corresponding downloads complete successfully.

    Returns:
        Path to the local ``dblp.xml.gz`` file.
    """
    directory = Path(dataset_dir)
    directory.mkdir(parents=True, exist_ok=True)

    for filename, url in DBLP_FILES.items():
        target = directory / filename
        if not force_refresh and _looks_valid(target):
            logger.info("Reusing existing DBLP file: %s", target)
            continue

        if force_refresh and target.exists():
            logger.info("Refreshing DBLP file: %s", target)
        elif target.exists():
            logger.warning("Replacing missing/invalid DBLP file: %s", target)

        try:
            _download(url, target)
        except (requests.RequestException, OSError, ValueError) as exc:
            raise RuntimeError(
                f"Could not download {filename} from {url}. "
                "Check connectivity or manually place the official DBLP files "
                f"in {directory}. Original error: {exc}"
            ) from exc

    return directory / "dblp.xml.gz"