"""Place referenced bytes in a private staging tree, never in the live home."""
from __future__ import annotations

import base64
import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path

from .reader import Media

_EXT = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp",
        "image/gif": ".gif", "application/pdf": ".pdf"}


@dataclass(frozen=True)
class Attachment:
    path: Path
    name: str
    mime: str
    data: bytes
    sha256: str

    @property
    def base64(self) -> str:
        return base64.b64encode(self.data).decode("ascii")

    @property
    def data_url(self) -> str:
        return f"data:{self.mime};base64,{self.base64}"


class AssetStore:
    """Use stable target paths. Caller checks target collisions before publication."""

    def __init__(self, stage: Path, target_home: Path, agy_home: Path | None = None):
        self.stage = Path(stage).resolve()
        self.target_home = Path(target_home).resolve()
        self.agy_home = Path(agy_home or Path.home() / ".gemini").resolve()
        if any(self.stage.is_relative_to(home) for home in (self.target_home, self.agy_home)):
            raise ValueError("Asset staging must be outside both live homes")
        self.files: dict[str, Path] = {}
        self.hashes: dict[str, str] = {}
        self.mtimes: dict[str, int] = {}
        self.outputs: dict[Path, str] = {}

    def check_output(self, source: Path, text: str) -> None:
        """External tool output lives verbatim in the rollout, including CRLF."""
        data = source.read_bytes()
        if source.is_symlink() or data != text.encode("utf-8"):
            raise ValueError(f"Tool output changed or lost bytes: {source}")
        self.outputs[source] = hashlib.sha256(data).hexdigest()

    def put(self, media: Media, *, thread_id: str, idx: int, position: int,
            mtime_ns: int, generated: bool = False) -> Attachment:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", thread_id):
            raise ValueError("Unsafe attachment thread ID")
        source = media.path
        if source is not None:
            if source.is_symlink() or not source.is_file() or not source.resolve().is_relative_to(self.agy_home):
                raise ValueError(f"Unexpected media source: {source}")
            stat = source.stat()
            data = source.read_bytes()
            mtime_ns = stat.st_mtime_ns
            if media.data and media.data != data:
                raise ValueError(f"File and inline media disagree: {source}")
        else:
            data = media.data
        if not data:
            raise ValueError(f"Empty attachment: {thread_id} step {idx}")
        digest = hashlib.sha256(data).hexdigest()
        mime = media.mime_type or "application/octet-stream"
        # Some AGY uploads carry image/png metadata around unchanged JPEG bytes.
        if data.startswith(b"\xff\xd8\xff"):
            mime = "image/jpeg"
        elif data.startswith(b"\x89PNG\r\n\x1a\n"):
            mime = "image/png"
        name = media.display_name or (source.name if source else "media" + _EXT.get(mime, ".bin"))
        filename = re.sub(r'[/\\:\x00-\x1f]', "_", name).strip(" .") or "media"
        if len(filename.encode()) > 180:
            filename = digest + _EXT.get(mime, ".bin")
        if not Path(filename).suffix:
            filename += _EXT.get(mime, "")
        group = "generated_images" if generated else "attachments"
        rel = f"{group}/{thread_id}/{idx:06d}-{position:02d}-{filename}"
        staged = self.stage / rel
        if staged.resolve() != staged:
            raise ValueError(f"Unsafe attachment staging path: {rel}")
        if rel in self.files:
            if self.hashes[rel] != digest or self.mtimes[rel] != mtime_ns:
                raise ValueError(f"Conflicting staged attachment: {rel}")
        else:
            staged.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with staged.open("xb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(data)
            os.utime(staged, ns=(mtime_ns, mtime_ns))
            if (staged.stat().st_mtime_ns != mtime_ns
                    or hashlib.sha256(staged.read_bytes()).hexdigest() != digest):
                raise ValueError(f"Staged attachment verification failed: {rel}")
            self.files[rel] = staged
            self.hashes[rel] = digest
            self.mtimes[rel] = mtime_ns
        return Attachment(self.target_home / rel, name, mime, data, digest)
