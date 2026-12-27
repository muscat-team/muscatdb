"""Display-only derivatives and private validation for authorized image files.

Callers must resolve and authorize the source before entering this module. Cache
files are never mounted publicly; original pipeline products are never modified.
"""
from __future__ import annotations

from functools import lru_cache
import hashlib
import io
import os
from pathlib import Path
import tempfile
import threading

from fastapi import HTTPException, Request
from PIL import Image, UnidentifiedImageError, features
from starlette.responses import FileResponse, Response

WIDTHS = (480, 960, 1560)
_IMAGE_TYPES = {'.png': 'image/png', '.gif': 'image/gif'}
_PREVIEW_VERSIONS = {'png': 'png-v2', 'webp': 'webp-v1'}
_WEBP_AVAILABLE = features.check('webp')
_WEBP_MAX_DIMENSION = 16_383
_CACHE_LIMIT = 256 * 1024 * 1024
_ENCODE_LOCK = threading.Lock()


def _stamp(path: Path) -> tuple[int, int, int]:
    st = path.stat()
    return st.st_mtime_ns, st.st_ctime_ns, st.st_size


@lru_cache(maxsize=1024)
def _image_header(path: Path, stamp: tuple[int, int, int]) -> tuple[int, int, str]:
    with Image.open(path) as im:
        return im.width, im.height, im.mode


def metadata(path: Path) -> dict:
    """Read headers only; a partially written product must not break the page."""
    try:
        stamp = _stamp(path)
        width, height, _ = _image_header(path, stamp)
        return {'width': width, 'height': height, 'version': str(stamp[0]),
                'variants': [(w, min(w, width)) for i, w in enumerate(WIDTHS)
                             if i == 0 or width > WIDTHS[i - 1]]}
    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
        return {}


def _read_cached(dest: Path) -> bytes | None:
    try:
        return dest.read_bytes()
    except FileNotFoundError:
        return None


def _preview_format(path: Path, width: int, stamp: tuple[int, int, int], request: Request) -> str:
    # Require an explicit browser advertisement. A wildcard alone keeps PNG
    # for API clients, and a WebP entry with quality zero does not opt in.
    accepted = {media.strip() for media in request.headers.get('accept', '').lower().split(',')}
    if not _WEBP_AVAILABLE or 'image/webp' not in accepted:
        return 'png'
    source_width, source_height, mode = _image_header(path, stamp)
    height = round(source_height * min(1, width / source_width))
    if mode.startswith('I') or mode == 'F' or height > _WEBP_MAX_DIMENSION:
        return 'png'
    return 'webp'


def _preview(path: Path, width: int, stamp: tuple[int, int, int], format_: str) -> bytes:
    root = Path(os.environ.get('MUSCAT_TMPDIR', str(Path.home() / 'temp'))).expanduser() / 'image-previews'
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    version = _PREVIEW_VERSIONS[format_]
    key = hashlib.sha256(f'{version}:{path.resolve()}:{stamp}:{width}'.encode()).hexdigest()
    dest = root / f'{key}.{format_}'
    cached_bytes = _read_cached(dest)
    if cached_bytes is not None:
        return cached_bytes
    # Bound decoding to one image per web process. The file lock also coalesces
    # generation across workers sharing this host-local cache.
    import fcntl
    with _ENCODE_LOCK, (root / '.encode.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            cached_bytes = _read_cached(dest)
            if cached_bytes is not None:
                return cached_bytes
            with Image.open(path) as im:
                im.seek(0)  # GIF previews are static posters.
                # Palette images are resampled with nearest-neighbour by Pillow,
                # so expand them first. Preserve alpha; never quantize plots.
                if im.mode in ('P', 'PA', 'LA', 'La', 'RGBa') or 'transparency' in im.info:
                    im = im.convert('RGBA')
                elif im.mode not in ('RGB', 'RGBA', 'L', 'I;16', 'I', 'F'):
                    im = im.convert('RGB')
                im.thumbnail((width, max(1, round(im.height * min(1, width / im.width)))), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                if format_ == 'webp':
                    im.save(buf, format='WEBP', lossless=True, method=0, exact=True,
                            icc_profile=im.info.get('icc_profile') or b'')
                else:
                    im.save(buf, format='PNG', compress_level=3)
                data = buf.getvalue()
            if _stamp(path) != stamp:
                raise HTTPException(409, 'Image changed while generating preview; retry')
            # Atomic publication, with bounded on-disk storage. Responses hold
            # their own bytes, so pruning cannot break an in-flight download.
            cached = sorted(
                (p for p in root.iterdir() if p.suffix in ('.png', '.webp')),
                key=lambda p: p.stat().st_mtime_ns,
            )
            total = sum(p.stat().st_size for p in cached)
            for old in cached:
                if total + len(data) <= _CACHE_LIMIT:
                    break
                total -= old.stat().st_size
                old.unlink(missing_ok=True)
            if len(data) <= _CACHE_LIMIT:
                with tempfile.NamedTemporaryFile(dir=root, suffix='.part', delete=False) as tmp:
                    temp = Path(tmp.name)
                    try:
                        tmp.write(data)
                        tmp.flush()
                        os.replace(temp, dest)
                    finally:
                        temp.unlink(missing_ok=True)
            return data
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def image_response(path: Path, request: Request, preview_width: int | None = None) -> Response:
    """Revalidate on every visit, including old ?v= URLs and changed permissions."""
    if preview_width is not None and preview_width not in WIDTHS:
        raise HTTPException(422, 'Unsupported preview width')
    media_type = _IMAGE_TYPES.get(path.suffix.lower())
    if media_type is None:
        if preview_width is not None:
            raise HTTPException(415, 'Previews require a PNG or GIF')
        return FileResponse(path, headers={'Cache-Control': 'no-store'})
    try:
        stamp = _stamp(path)
        format_ = _preview_format(path, preview_width, stamp, request) if preview_width is not None else 'png'
        version = _PREVIEW_VERSIONS[format_]
        digest = hashlib.sha256(f'{path.resolve()}:{stamp}:{preview_width}:{version}'.encode()).hexdigest()
        etag = '"' + digest + '"'
        headers = {'Cache-Control': 'private, no-cache', 'ETag': etag,
                   # Avoid recompressing images in the global gzip middleware.
                   'Content-Encoding': 'identity'}
        if preview_width is not None:
            headers['Vary'] = 'Accept'
        validators = request.headers.get('if-none-match', '').split(',')
        if any(v.strip().removeprefix('W/') in (etag, '*') for v in validators):
            return Response(status_code=304, headers=headers)
        if preview_width is None:
            return FileResponse(path, media_type=media_type, headers=headers)
        data = _preview(path, preview_width, stamp, format_)
        return Response(data, media_type=f'image/{format_}', headers=headers)
    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError) as exc:
        raise HTTPException(404, 'Image unavailable') from exc
