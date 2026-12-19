"""Downloading and applying an update of the application itself.

This module is free of Qt imports.  It is also imported very early by
``main.py`` because a staged copy of the new executable runs it in helper mode
to replace a running Windows portable installation without showing any window.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.parse
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from packages.ToolUpdates.AppUpdateChecker import (
    GITHUB_REPOSITORY,
    AppReleaseAsset,
    AppUpdateStatus,
)
from packages.ToolUpdates.MkvToolNixUpdater import (
    UpdateError,
    download_file,
    sha256_of,
)

APP_SLUG = "Advanced-MKV-Muxer"
PORTABLE_MARKER_FILE_NAME = "portable.flag"
APPLY_UPDATE_ARGUMENT = "--apply-update"

UPDATE_KIND_WINDOWS_PORTABLE = "windows-portable"
UPDATE_KIND_LINUX_APPIMAGE = "linux-appimage"
UPDATE_KIND_UNSUPPORTED = "unsupported"

WINDOWS_PORTABLE_SUFFIX = "-windows-x64-portable.zip"
LINUX_APPIMAGE_SUFFIX = "-linux-x64.AppImage"

UPDATE_WORKSPACE_PREFIX = "amkv-app-update-"
HELPER_ERROR_LOG_NAME = "amkv-update-helper-error.log"

# PIDs of update/relaunch processes started by this process.  The normal
# shutdown path terminates every child process (muxing tools); it must leave
# the update helper and the freshly relaunched application alive.
_UPDATE_CHILD_PIDS: set[int] = set()


def remember_update_process(process) -> None:
    pid = getattr(process, "pid", None)
    if isinstance(pid, int) and pid > 0:
        _UPDATE_CHILD_PIDS.add(pid)


def is_update_process(pid) -> bool:
    return pid in _UPDATE_CHILD_PIDS


@dataclass(frozen=True)
class UpdateInstallation:
    """Describes how the currently running copy of the application is installed."""

    kind: str = UPDATE_KIND_UNSUPPORTED
    executable: Path | None = None
    target_dir: Path | None = None
    appimage_path: Path | None = None

    @property
    def self_update_supported(self) -> bool:
        return self.kind in (UPDATE_KIND_WINDOWS_PORTABLE, UPDATE_KIND_LINUX_APPIMAGE)


@dataclass(frozen=True)
class PreparedUpdate:
    """A downloaded (and, for Windows, extracted) update waiting to be applied."""

    version: str
    kind: str
    installation: UpdateInstallation
    payload_path: Path
    work_dir: Path
    asset: AppReleaseAsset


def detect_update_installation(
    platform: str | None = None,
    executable: str | Path | None = None,
    environment: dict | None = None,
    bundle_folder: str | Path | None = None,
    portable_marker_name: str = PORTABLE_MARKER_FILE_NAME,
) -> UpdateInstallation:
    """Return the update strategy for the running build.

    Self-update is supported for the Windows portable ZIP and the Linux
    AppImage.  The Windows installer, the Linux tarball and a source checkout
    are updated by opening the release page instead.
    """
    platform = platform or sys.platform
    environment = os.environ if environment is None else environment
    executable_path = Path(executable) if executable is not None else Path(sys.argv[0])

    if platform == "win32":
        if bundle_folder is not None:
            base_dir = Path(bundle_folder)
            executable_path = base_dir / executable_path.name
        else:
            base_dir = executable_path.parent
        base_dir = base_dir.resolve()
        if (base_dir / portable_marker_name).is_file():
            return UpdateInstallation(
                kind=UPDATE_KIND_WINDOWS_PORTABLE,
                executable=base_dir / executable_path.name,
                target_dir=base_dir,
            )
        return UpdateInstallation(
            kind=UPDATE_KIND_UNSUPPORTED,
            executable=base_dir / executable_path.name,
            target_dir=base_dir,
        )

    if platform in ("linux", "linux2"):
        appimage = str(environment.get("APPIMAGE") or "").strip()
        if appimage:
            return UpdateInstallation(
                kind=UPDATE_KIND_LINUX_APPIMAGE,
                appimage_path=Path(appimage),
            )
        return UpdateInstallation(kind=UPDATE_KIND_UNSUPPORTED)

    return UpdateInstallation(kind=UPDATE_KIND_UNSUPPORTED)


def release_asset_suffix(installation: UpdateInstallation) -> str | None:
    if installation.kind == UPDATE_KIND_WINDOWS_PORTABLE:
        return WINDOWS_PORTABLE_SUFFIX
    if installation.kind == UPDATE_KIND_LINUX_APPIMAGE:
        return LINUX_APPIMAGE_SUFFIX
    return None


def asset_for_installation(
    status: AppUpdateStatus,
    installation: UpdateInstallation,
) -> AppReleaseAsset | None:
    """Choose the release download that matches this installation."""
    suffix = release_asset_suffix(installation)
    if suffix is None or not status.latest:
        return None
    for asset in status.release_assets or ():
        if asset.name.endswith(suffix):
            return asset

    # The Atom feed does not list assets, but release asset names and the
    # download URL layout are deterministic.
    filename = f"{APP_SLUG}-{status.latest}{suffix}"
    tag = status.release_tag or f"v{status.latest}"
    quoted_tag = urllib.parse.quote(tag, safe="")
    quoted_name = urllib.parse.quote(filename, safe="")
    return AppReleaseAsset(
        name=filename,
        url=(
            f"https://github.com/{GITHUB_REPOSITORY}/releases/download/"
            f"{quoted_tag}/{quoted_name}"
        ),
    )


def _report(progress, message: str, percent: int = -1) -> None:
    if progress is not None:
        progress(str(message), int(percent))


def _download_progress(progress, filename: str):
    def callback(done: int, total: int) -> None:
        percent = int(done * 100 / total) if total else -1
        _report(progress, f"Downloading {filename}…", percent)

    return callback


def _extract_zip_safely(archive_path: Path, destination: Path) -> None:
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    try:
        archive = zipfile.ZipFile(archive_path)
    except (OSError, zipfile.BadZipFile) as exception:
        raise UpdateError(f"The downloaded update archive is invalid: {exception}") from exception
    with archive:
        for info in archive.infolist():
            name = info.filename.replace("\\", "/")
            member = PurePosixPath(name)
            if (
                not member.parts
                or member.is_absolute()
                or ".." in member.parts
                or ":" in member.parts[0]
            ):
                raise UpdateError(f"The update archive contains an unsafe path: {info.filename}")
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                raise UpdateError(f"The update archive contains a symbolic link: {info.filename}")
            target = destination.joinpath(*member.parts)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, target.open("wb") as output:
                shutil.copyfileobj(source, output)


def find_staged_payload(extracted_dir: Path, executable_name: str) -> Path:
    """Find the folder in an extracted portable archive that holds the app."""
    extracted_dir = Path(extracted_dir)
    matches = [
        candidate for candidate in extracted_dir.rglob(executable_name)
        if candidate.is_file() and (candidate.parent / "Resources").is_dir()
    ]
    if not matches:
        raise UpdateError(
            "The downloaded update does not contain a runnable Advanced MKV Muxer "
            f"build ({executable_name} with Resources)."
        )
    matches.sort(key=lambda path: (len(path.parts), str(path)))
    return matches[0].parent


def prepare_update(
    status: AppUpdateStatus,
    installation: UpdateInstallation,
    *,
    progress=None,
    download=download_file,
    work_parent: str | Path | None = None,
) -> PreparedUpdate:
    """Download the release asset for ``installation`` and stage it for apply."""
    if not installation.self_update_supported:
        raise UpdateError("This build does not support automatic updates.")
    asset = asset_for_installation(status, installation)
    if asset is None:
        raise UpdateError("The latest release has no download for this build.")

    work_parent = Path(work_parent) if work_parent is not None else Path(tempfile.gettempdir())
    work_parent.mkdir(parents=True, exist_ok=True)
    work_dir = Path(tempfile.mkdtemp(prefix=UPDATE_WORKSPACE_PREFIX, dir=work_parent))
    archive_path = work_dir / asset.name
    try:
        _report(progress, f"Downloading {asset.name}…", 0)
        download(
            asset.url,
            archive_path,
            progress=_download_progress(progress, asset.name),
        )

        if asset.sha256:
            _report(progress, "Verifying the update…", -1)
            actual = sha256_of(archive_path)
            if actual.lower() != asset.sha256.lower():
                raise UpdateError(
                    f"Checksum mismatch for {asset.name} "
                    f"(expected {asset.sha256}, got {actual})."
                )

        if installation.kind == UPDATE_KIND_WINDOWS_PORTABLE:
            _report(progress, "Extracting the update…", -1)
            extracted_dir = work_dir / "extracted"
            _extract_zip_safely(archive_path, extracted_dir)
            executable_name = (
                installation.executable.name
                if installation.executable is not None
                else f"{APP_SLUG}.exe"
            )
            staged_dir = find_staged_payload(extracted_dir, executable_name)
            return PreparedUpdate(
                version=status.latest or "",
                kind=installation.kind,
                installation=installation,
                payload_path=staged_dir,
                work_dir=work_dir,
                asset=asset,
            )

        _report(progress, "Preparing the update…", 100)
        return PreparedUpdate(
            version=status.latest or "",
            kind=installation.kind,
            installation=installation,
            payload_path=archive_path,
            work_dir=work_dir,
            asset=asset,
        )
    except BaseException:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise


def _windowless_creation_flags() -> int:
    """Return Windows process creation flags that never open a console."""
    return (
        getattr(subprocess, "CREATE_NO_WINDOW", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | getattr(subprocess, "DETACHED_PROCESS", 0)
    )


def apply_prepared_update(
    prepared: PreparedUpdate,
    *,
    popen=subprocess.Popen,
    pid: int | None = None,
) -> None:
    """Start installing ``prepared``; the caller should quit right afterwards."""
    installation = prepared.installation
    if installation.kind == UPDATE_KIND_WINDOWS_PORTABLE:
        if installation.target_dir is None or installation.executable is None:
            raise UpdateError("The portable installation location is unknown.")
        executable_name = installation.executable.name
        helper = prepared.payload_path / executable_name
        if not helper.is_file():
            raise UpdateError(f"The staged update is missing {executable_name}.")
        command = [
            str(helper),
            APPLY_UPDATE_ARGUMENT,
            str(installation.target_dir),
            str(pid if pid is not None else os.getpid()),
            str(installation.executable),
        ]
        process = popen(
            command,
            cwd=str(prepared.payload_path),
            creationflags=_windowless_creation_flags(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        remember_update_process(process)
        return

    if installation.kind == UPDATE_KIND_LINUX_APPIMAGE:
        appimage_path = installation.appimage_path
        if appimage_path is None:
            raise UpdateError("The AppImage location is unknown.")
        temporary = appimage_path.with_name(f".{appimage_path.name}.updating")
        try:
            shutil.copy2(prepared.payload_path, temporary)
            temporary.chmod(0o755)
            os.replace(temporary, appimage_path)
        except OSError as exception:
            try:
                temporary.unlink()
            except OSError:
                pass
            raise UpdateError(
                f"Could not replace the AppImage at {appimage_path}: {exception}"
            ) from exception
        process = popen(
            [str(appimage_path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
        )
        remember_update_process(process)
        return

    raise UpdateError("This build does not support automatic updates.")


def wait_for_process_exit(pid: int, timeout: float = 120.0) -> None:
    """Wait until ``pid`` has exited, without showing anything."""
    if pid <= 0:
        return
    try:
        import psutil
    except ImportError:  # pragma: no cover - psutil is a runtime dependency
        psutil = None

    if psutil is not None:
        try:
            process = psutil.Process(pid)
        except psutil.NoSuchProcess:
            return
        try:
            process.wait(timeout=timeout)
        except psutil.NoSuchProcess:
            return
        except psutil.TimeoutExpired as exception:
            raise UpdateError(
                "Timed out waiting for the running application to close before updating."
            ) from exception
        return

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except OSError:
            return
        time.sleep(0.2)
    raise UpdateError(
        "Timed out waiting for the running application to close before updating."
    )


def _copy_payload(staged_dir: Path, target_dir: Path) -> None:
    staged_resolved = Path(staged_dir).resolve()

    def ignore(directory, names):
        if Path(directory).resolve() == staged_resolved and "Data" in names:
            return ["Data"]
        return []

    shutil.copytree(staged_dir, target_dir, dirs_exist_ok=True, ignore=ignore)


def apply_pending_update(
    staged_dir: Path,
    target_dir: Path,
    parent_pid: int,
    relaunch_executable: str | Path,
    *,
    wait_for_exit=wait_for_process_exit,
    copier=_copy_payload,
    popen=subprocess.Popen,
) -> None:
    """Wait for the old process, copy the staged build over it and relaunch."""
    staged_dir = Path(staged_dir)
    target_dir = Path(target_dir)
    relaunch_executable = Path(relaunch_executable)
    wait_for_exit(parent_pid)
    try:
        copier(staged_dir, target_dir)
    except OSError as exception:
        raise UpdateError(
            f"Could not install the update into {target_dir}: {exception}"
        ) from exception
    target_executable = (
        relaunch_executable
        if relaunch_executable.is_absolute()
        else target_dir / relaunch_executable
    )
    if not target_executable.is_file():
        raise UpdateError(f"The updated executable was not found: {target_executable}")
    process = popen(
        [str(target_executable)],
        cwd=str(target_dir),
        creationflags=_windowless_creation_flags(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    remember_update_process(process)


def is_update_helper_command(argv) -> bool:
    return len(argv) >= 5 and argv[1] == APPLY_UPDATE_ARGUMENT


def _write_helper_error(exception: BaseException) -> None:
    try:
        log_path = Path(tempfile.gettempdir()) / HELPER_ERROR_LOG_NAME
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(
                f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {exception}\n"
                + traceback.format_exc()
                + "\n"
            )
    except Exception:  # noqa: BLE001 - the helper must never show a window
        pass


def run_update_helper_if_requested(argv) -> bool:
    """Apply a staged update when the executable was launched in helper mode.

    Returns ``True`` when the command line was a helper invocation, so
    ``main.py`` can exit before any Qt import or window is created.
    """
    if not is_update_helper_command(argv):
        return False
    try:
        target_dir = Path(argv[2])
        parent_pid = int(argv[3])
        relaunch_executable = Path(argv[4])
        staged_dir = Path(sys.argv[0]).resolve().parent
        apply_pending_update(
            staged_dir,
            target_dir,
            parent_pid,
            relaunch_executable,
        )
    except BaseException as exception:  # noqa: BLE001 - reported to a log file only
        _write_helper_error(exception)
        try:
            target_dir = Path(argv[2])
            relaunch = Path(argv[4])
            executable = relaunch if relaunch.is_absolute() else target_dir / relaunch
            if executable.is_file():
                process = subprocess.Popen(
                    [str(executable)],
                    cwd=str(target_dir),
                    creationflags=_windowless_creation_flags(),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                )
                remember_update_process(process)
        except Exception:  # noqa: BLE001 - there is no window to report the failure to
            pass
    return True


def cleanup_stale_update_workspaces(max_age_seconds: float = 24 * 60 * 60) -> None:
    """Remove old staging folders, leaving recent ones alone."""
    try:
        now = time.time()
        for path in Path(tempfile.gettempdir()).glob(f"{UPDATE_WORKSPACE_PREFIX}*"):
            try:
                if path.is_dir() and now - path.stat().st_mtime >= max_age_seconds:
                    shutil.rmtree(path, ignore_errors=True)
            except OSError:
                continue
    except Exception:  # noqa: BLE001 - housekeeping must never break start-up
        pass
