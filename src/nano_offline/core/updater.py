"""Secure in-app updater for the Windows build.

Flow (all in this module, free of ``flet`` so it is unit-testable):

1. :func:`check_for_update` reads the latest GitHub *Release* for the repo,
   downloads its small ``update.json`` manifest and compares versions.
2. :func:`download_update` streams the installer to the app-data dir with a
   progress callback (same UX as restore).
3. :func:`verify_update` checks the SHA-256 from the manifest and, when a
   signature is present and a public key is configured, an Ed25519 signature
   over a canonical ``v1|version|sha256|size|filename`` string.
4. :func:`install_update` launches the verified Inno Setup installer silently.

Nothing is installed unless verification passes. The manifest is fetched over
HTTPS from the official repository only.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

# The *code* repository. Releases may live here or in a separate public
# "releases-only" repo (recommended when the source repo is private, since
# release assets in a private repo are not publicly downloadable).
GITHUB_REPO = "bukamal/nanowin"
# Optional override resolved from (in order): an explicit call arg, the
# NANO_RELEASES_REPO env var, a build-baked module, else the default repo.
# Use a public "releases-only" repo here when the source repo is private.
def _load_releases_repo() -> str:
    env = os.environ.get("NANO_RELEASES_REPO", "").strip()
    if env:
        return env
    try:
        from nano_offline.core.releases_repo import RELEASES_REPO as baked

        return str(baked or "").strip()
    except Exception:
        return ""


_RELEASES_REPO_ENV = _load_releases_repo()
MANIFEST_ASSET = "update.json"


def releases_repo(repo: str | None = None) -> str:
    """Resolve which repository hosts releases (explicit > env > default)."""
    return (repo or _RELEASES_REPO_ENV or GITHUB_REPO).strip() or GITHUB_REPO


def _latest_release_api(repo: str) -> str:
    return f"https://api.github.com/repos/{repo}/releases/latest"
USER_AGENT = "NanoUpdater/1.0 (+https://github.com/bukamal/nanowin)"

# Base64 of a raw 32-byte Ed25519 public key, baked into the build (committed
# module or a CI-baked file). When empty, updates are still protected by the
# manifest SHA-256 (fetched over HTTPS from the official release), but
# signature checking is skipped.
def _load_public_key() -> str:
    env = os.environ.get("NANO_UPDATE_PUBLIC_KEY", "").strip()
    if env:
        return env
    try:
        from nano_offline.core.update_public_key import UPDATE_PUBLIC_KEY as file_key

        return str(file_key or "").strip()
    except Exception:  # noqa: BLE001
        return ""


UPDATE_PUBLIC_KEY = _load_public_key()

_CHUNK = 256 * 1024


class UpdaterError(Exception):
    """A user-facing updater failure (offline, bad manifest, etc.)."""


class UpdaterHTTPError(UpdaterError):
    """An HTTP failure with the status code attached (404 = no releases yet)."""

    def __init__(self, status: int, message: str | None = None):
        self.status = int(status)
        super().__init__(message or f"HTTP {status}")


@dataclass(frozen=True)
class UpdateInfo:
    version: str
    download_url: str
    sha256: str
    size: int = 0
    filename: str = ""
    notes: str = ""
    published_at: str = ""
    signature: str = ""
    page_url: str = ""
    mandatory: bool = False

    @property
    def signature_payload(self) -> bytes:
        return f"v1|{self.version}|{self.sha256}|{self.size}|{self.filename}".encode("utf-8")


def version_tuple(value: str) -> tuple[int, ...]:
    """Parse ``v0.17.65`` / ``0.17.65`` into a comparable integer tuple."""
    text = str(value or "").strip().lstrip("vV")
    parts: list[int] = []
    for chunk in text.split("."):
        digits = "".join(ch for ch in chunk if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts) or (0,)


def is_newer(latest: str, current: str) -> bool:
    a, b = version_tuple(latest), version_tuple(current)
    length = max(len(a), len(b))
    a = a + (0,) * (length - len(a))
    b = b + (0,) * (length - len(b))
    return a > b


def _request(url: str, *, timeout: float, accept: str | None = None) -> Request:
    headers = {"User-Agent": USER_AGENT}
    if accept:
        headers["Accept"] = accept
    return Request(url, headers=headers)


def _fetch_bytes(url: str, *, timeout: float = 20.0, accept: str | None = None, opener=None) -> bytes:
    open_fn = opener or urlopen
    try:
        with open_fn(_request(url, timeout=timeout, accept=accept), timeout=timeout) as response:
            return response.read()
    except HTTPError as exc:
        raise UpdaterHTTPError(exc.code, f"HTTP {exc.code}") from exc
    except Exception as exc:  # noqa: BLE001 - network errors are all user-facing
        raise UpdaterError(f"تعذّر الاتصال بخادم التحديثات: {exc}") from exc


def fetch_latest_release(*, repo: str | None = None, timeout: float = 20.0, opener=None) -> dict:
    url = _latest_release_api(releases_repo(repo))
    raw = _fetch_bytes(url, timeout=timeout, accept="application/vnd.github+json", opener=opener)
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise UpdaterError("استجابة GitHub غير صالحة") from exc


def android_release(current: str, *, opener=None) -> UpdateInfo | None:
    """Only offer stable, signed-channel APKs from the Android repository."""
    repo = "bukamal/nano"
    release = fetch_latest_release(repo=repo, opener=opener)
    tag = release.get("tag_name", "")
    if release.get("draft") or release.get("prerelease") or not re.fullmatch(r"v\d+\.\d+\.\d+", tag):
        raise UpdaterError("إصدار أندرويد غير صالح")
    if not is_newer(tag, current):
        return None
    # Keep both spellings compatible: 0.17.140 expects the lowercase URL,
    # while 0.17.141 expects the branded filename. Restrict either spelling
    # to this exact repository and release, as before.
    for filename in ("Cashir.apk", "cashir.apk"):
        url = f"https://github.com/{repo}/releases/download/{tag}/{filename}"
        for asset in release.get("assets", []):
            if asset.get("browser_download_url") == url and asset.get("state") == "uploaded":
                return UpdateInfo(tag[1:], url, str(asset.get("digest") or "").removeprefix("sha256:"),
                                  size=asset.get("size", 0), filename="Cashir.apk", notes=release.get("body") or "")
    raise UpdaterError("لم يُنشر ملف APK لهذا الإصدار بعد")


def parse_manifest(data: dict) -> UpdateInfo:
    try:
        version = str(data.get("version") or "").strip()
        download_url = str(data.get("url") or data.get("download_url") or "").strip()
        sha256 = str(data.get("sha256") or "").strip().lower()
    except Exception as exc:  # noqa: BLE001
        raise UpdaterError("بيانات التحديث غير صالحة") from exc
    if not version or not download_url or len(sha256) != 64:
        raise UpdaterError("بيانات التحديث ناقصة (الإصدار/الرابط/البصمة)")
    try:
        size = int(data.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    return UpdateInfo(
        version=version,
        download_url=download_url,
        sha256=sha256,
        size=size,
        filename=str(data.get("filename") or Path(download_url).name or f"Nano-Setup-{version}.exe"),
        notes=str(data.get("notes") or ""),
        published_at=str(data.get("published_at") or ""),
        signature=str(data.get("signature") or ""),
        page_url=str(data.get("page_url") or ""),
        mandatory=bool(data.get("mandatory") or False),
    )


def check_for_update(current_version: str, *, repo: str | None = None, timeout: float = 20.0, opener=None) -> UpdateInfo | None:
    """Return the newer release manifest, or ``None`` when up to date.

    ``repo`` chooses the release host (defaults to :func:`releases_repo`) so a
    private source repo can publish to a separate public releases repo. Raises
    :class:`UpdaterError` for network/format problems so the UI can show a
    clear message instead of a silent no-op.
    """
    try:
        release = fetch_latest_release(repo=repo, timeout=timeout, opener=opener)
    except UpdaterHTTPError as exc:
        # 404 simply means the repository has no published releases yet.
        if exc.status == 404:
            return None
        raise
    assets = release.get("assets") or []
    manifest_url = None
    fallback_url = None
    for asset in assets:
        name = str(asset.get("name") or "")
        url = str(asset.get("browser_download_url") or "")
        if name == MANIFEST_ASSET:
            manifest_url = url
            break
        if not fallback_url and name.lower().endswith(".exe"):
            fallback_url = url
    if not manifest_url:
        # A release without a manifest can't be verified; if it is older we're
        # simply up to date, otherwise tell the user the release is malformed.
        if is_newer(str(release.get("tag_name") or ""), current_version):
            raise UpdaterError("الإصدار الجديد لا يحتوي ملف التحقق update.json")
        return None
    manifest = json.loads(_fetch_bytes(manifest_url, timeout=timeout, opener=opener).decode("utf-8"))
    info = parse_manifest(manifest)
    if not info.page_url:
        info = UpdateInfo(**{**info.__dict__, "page_url": str(release.get("html_url") or "")})
    if not is_newer(info.version, current_version):
        return None
    return info


def sha256_file(path: Path, *, chunk_size: int = _CHUNK) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_signature(payload: bytes, signature_b64: str, public_key_b64: str) -> bool:
    if not signature_b64 or not public_key_b64:
        return False
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except Exception:  # noqa: BLE001
        return False
    try:
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key_b64))
        key.verify(base64.b64decode(signature_b64), payload)
        return True
    except Exception:  # noqa: BLE001
        return False


def verify_update(path: Path, info: UpdateInfo, *, public_key_b64: str | None = None) -> bool:
    path = Path(path)
    if not path.is_file():
        return False
    if info.size and path.stat().st_size != info.size:
        return False
    if sha256_file(path) != info.sha256.lower():
        return False
    key = public_key_b64 if public_key_b64 is not None else UPDATE_PUBLIC_KEY
    if key:
        # A configured trust key makes the signature mandatory: a missing or
        # invalid signature means we cannot prove the publisher, so refuse the
        # update even if the hash matches. Hash-only mode is the explicit
        # fallback used when NO key is configured (empty/None).
        if not info.signature:
            return False
        return verify_signature(info.signature_payload, info.signature, key)
    return True


def verify_android_update(path: Path, info: UpdateInfo) -> bool:
    """Check GitHub's APK digest; Android separately enforces APK signing.

    The Windows Ed25519 manifest key does not sign Android release assets.
    A missing GitHub digest must not silently bypass verification.
    """
    if not re.fullmatch(r"[0-9a-fA-F]{64}", info.sha256 or ""):
        return False
    return verify_update(path, info, public_key_b64="")


def download_update(
    info: UpdateInfo,
    dest_dir: Path | str,
    *,
    on_progress=None,
    cancel=None,
    timeout: float = 60.0,
    opener=None,
) -> Path:
    """Stream the installer into ``dest_dir``; return the finished path."""
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / (info.filename or "update.exe")
    partial = target.with_suffix(target.suffix + ".part")
    open_fn = opener or urlopen
    total = info.size or 0
    done = 0
    try:
        with open_fn(_request(info.download_url, timeout=timeout), timeout=timeout) as response, open(partial, "wb") as out:
            length = response.headers.get("Content-Length") if hasattr(response, "headers") else None
            if length and not total:
                try:
                    total = int(length)
                except (TypeError, ValueError):
                    total = 0
            if on_progress:
                on_progress(done, total)
            while True:
                if cancel is not None and cancel():
                    raise UpdaterError("أُلغي التنزيل")
                chunk = response.read(_CHUNK)
                if not chunk:
                    break
                out.write(chunk)
                done += len(chunk)
                if on_progress:
                    on_progress(done, total)
    except UpdaterError:
        partial.unlink(missing_ok=True)
        raise
    except Exception as exc:  # noqa: BLE001
        partial.unlink(missing_ok=True)
        raise UpdaterError(f"فشل التنزيل: {exc}") from exc
    if partial.stat().st_size == 0:
        partial.unlink(missing_ok=True)
        raise UpdaterError("الملف المُنزَّل فارغ")
    partial.replace(target)
    return target


def install_update(installer_path: Path | str) -> None:
    """Launch the verified Inno installer silently and let it replace the app.

    Inno's ``/CLOSEAPPLICATIONS`` closes this running instance; its post-install
    step (see windows/installer.iss) relaunches the app afterwards.
    """
    path = str(installer_path)
    if not Path(path).is_file():
        raise UpdaterError("ملف التحديث غير موجود")
    if not sys.platform.startswith("win"):
        raise UpdaterError("التثبيت الصامت مدعوم على Windows فقط")
    flags = 0
    if hasattr(subprocess, "DETACHED_PROCESS"):
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
    try:
        subprocess.Popen(
            [path, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CLOSEAPPLICATIONS"],
            close_fds=True,
            creationflags=flags,
        )
    except Exception as exc:  # noqa: BLE001
        raise UpdaterError(f"تعذّر تشغيل المثبّت: {exc}") from exc


__all__ = [
    "GITHUB_REPO",
    "releases_repo",
    "UPDATE_PUBLIC_KEY",
    "UpdateInfo",
    "UpdaterError",
    "UpdaterHTTPError",
    "version_tuple",
    "is_newer",
    "fetch_latest_release",
    "parse_manifest",
    "check_for_update",
    "sha256_file",
    "verify_signature",
    "verify_update",
    "verify_android_update",
    "download_update",
    "install_update",
]
