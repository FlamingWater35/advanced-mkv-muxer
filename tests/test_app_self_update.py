import hashlib
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import tests  # noqa: F401  (must run before application imports)

from packages.ToolUpdates import AppSelfUpdate, AppUpdateChecker
from packages.ToolUpdates.AppUpdateChecker import (
    AppReleaseAsset,
    AppUpdateStatus,
)
from packages.ToolUpdates.AppUpdateService import AppUpdateService, app_update_service
from packages.ToolUpdates.AppUpdateWorker import AppUpdateWorker
from packages.ToolUpdates.MkvToolNixUpdater import UpdateError


def make_status(tmp_dir, **overrides):
    values = dict(
        current="2.6.3",
        latest="2.7.0",
        update_available=True,
        release_url="https://example.invalid/release",
        release_tag="v2.7.0",
        release_assets=(),
    )
    values.update(overrides)
    return AppUpdateStatus(**values)


class ReleaseAssetParsingTests(unittest.TestCase):
    def test_reads_attached_assets_and_checksum(self):
        payload = json.dumps({
            "tag_name": "v2.7.0",
            "name": "Advanced MKV Muxer 2.7.0",
            "html_url": "https://example.invalid/release",
            "body": "",
            "assets": [
                {
                    "name": "Advanced-MKV-Muxer-2.7.0-windows-x64-portable.zip",
                    "browser_download_url": "https://example.invalid/portable.zip",
                    "size": 12345,
                    "digest": "sha256:" + "A" * 64,
                },
                {"name": "ignored", "browser_download_url": ""},
            ],
        })
        release = AppUpdateChecker.release_from_github_api(payload)
        self.assertEqual(release.tag, "v2.7.0")
        self.assertEqual(len(release.assets), 1)
        asset = release.assets[0]
        self.assertEqual(asset.name, "Advanced-MKV-Muxer-2.7.0-windows-x64-portable.zip")
        self.assertEqual(asset.url, "https://example.invalid/portable.zip")
        self.assertEqual(asset.size, 12345)
        self.assertEqual(asset.sha256, "a" * 64)

    def test_atom_feed_provides_release_tag(self):
        feed = (
            '<feed><entry>'
            '<link rel="alternate" href="https://github.com/x/y/releases/tag/v3.1.4"/>'
            '<title>Advanced MKV Muxer 3.1.4</title>'
            '</entry></feed>'
        )
        release = AppUpdateChecker.release_from_releases_atom(feed)
        self.assertEqual(release.version, "3.1.4")
        self.assertEqual(release.tag, "v3.1.4")

    def test_check_result_carries_assets(self):
        asset = AppReleaseAsset(
            name="Advanced-MKV-Muxer-2.7.0-windows-x64-portable.zip",
            url="https://example.invalid/portable.zip",
        )
        payload = json.dumps({
            "tag_name": "v2.7.0",
            "html_url": "https://example.invalid/release",
            "assets": [{
                "name": asset.name,
                "browser_download_url": asset.url,
            }],
        })
        status = AppUpdateChecker.check_for_app_update(
            "2.6.3", fetch_text=lambda url: payload
        )
        self.assertEqual(status.release_assets, (asset,))
        self.assertEqual(status.release_tag, "v2.7.0")


class InstallationDetectionTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="app-self-update-test-"))

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_windows_portable_build_supports_self_update(self):
        executable = self.temp_dir / "Advanced-MKV-Muxer.exe"
        executable.write_bytes(b"MZ")
        (self.temp_dir / AppSelfUpdate.PORTABLE_MARKER_FILE_NAME).write_text("", encoding="utf-8")
        installation = AppSelfUpdate.detect_update_installation(
            platform="win32", executable=executable, environment={}
        )
        self.assertEqual(installation.kind, AppSelfUpdate.UPDATE_KIND_WINDOWS_PORTABLE)
        self.assertTrue(installation.self_update_supported)
        self.assertEqual(installation.target_dir, self.temp_dir.resolve())

    def test_windows_installer_copy_does_not_support_self_update(self):
        executable = self.temp_dir / "Advanced-MKV-Muxer.exe"
        executable.write_bytes(b"MZ")
        installation = AppSelfUpdate.detect_update_installation(
            platform="win32", executable=executable, environment={}
        )
        self.assertEqual(installation.kind, AppSelfUpdate.UPDATE_KIND_UNSUPPORTED)
        self.assertFalse(installation.self_update_supported)

    def test_linux_appimage_supports_self_update(self):
        appimage = self.temp_dir / "Advanced-MKV-Muxer-2.6.3-linux-x64.AppImage"
        appimage.write_bytes(b"appimage")
        installation = AppSelfUpdate.detect_update_installation(
            platform="linux",
            environment={"APPIMAGE": str(appimage)},
        )
        self.assertEqual(installation.kind, AppSelfUpdate.UPDATE_KIND_LINUX_APPIMAGE)
        self.assertTrue(installation.self_update_supported)
        self.assertEqual(installation.appimage_path, appimage)

    def test_linux_tarball_does_not_support_self_update(self):
        installation = AppSelfUpdate.detect_update_installation(
            platform="linux", environment={}
        )
        self.assertFalse(installation.self_update_supported)

    def test_asset_is_selected_from_release_assets(self):
        installation = AppSelfUpdate.UpdateInstallation(
            kind=AppSelfUpdate.UPDATE_KIND_WINDOWS_PORTABLE,
            executable=self.temp_dir / "Advanced-MKV-Muxer.exe",
            target_dir=self.temp_dir,
        )
        portable = AppReleaseAsset(
            name="Advanced-MKV-Muxer-2.7.0-windows-x64-portable.zip",
            url="https://example.invalid/portable.zip",
        )
        status = make_status(self.temp_dir, release_assets=(
            AppReleaseAsset(name="other.zip", url="https://example.invalid/other.zip"),
            portable,
        ))
        self.assertEqual(AppSelfUpdate.asset_for_installation(status, installation), portable)

    def test_asset_url_falls_back_to_deterministic_release_url(self):
        installation = AppSelfUpdate.UpdateInstallation(
            kind=AppSelfUpdate.UPDATE_KIND_LINUX_APPIMAGE,
            appimage_path=self.temp_dir / "app.AppImage",
        )
        asset = AppSelfUpdate.asset_for_installation(make_status(self.temp_dir), installation)
        self.assertEqual(asset.name, "Advanced-MKV-Muxer-2.7.0-linux-x64.AppImage")
        self.assertIn("/releases/download/v2.7.0/", asset.url)

    def test_unsupported_installation_has_no_asset(self):
        self.assertIsNone(AppSelfUpdate.asset_for_installation(
            make_status(self.temp_dir),
            AppSelfUpdate.UpdateInstallation(kind=AppSelfUpdate.UPDATE_KIND_UNSUPPORTED),
        ))

    def test_build_script_uses_the_same_portable_marker(self):
        source = (tests.ROOT / "scripts" / "build_windows.py").read_text(encoding="utf-8")
        self.assertIn(
            f'PORTABLE_MARKER_FILE_NAME = "{AppSelfUpdate.PORTABLE_MARKER_FILE_NAME}"',
            source,
        )


class PrepareUpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="app-update-prepare-"))
        self.work_parent = self.temp_dir / "work"

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def make_portable_installation(self):
        target = self.temp_dir / "portable"
        target.mkdir(parents=True, exist_ok=True)
        executable = target / "Advanced-MKV-Muxer.exe"
        executable.write_bytes(b"old exe")
        (target / AppSelfUpdate.PORTABLE_MARKER_FILE_NAME).write_text("", encoding="utf-8")
        return AppSelfUpdate.UpdateInstallation(
            kind=AppSelfUpdate.UPDATE_KIND_WINDOWS_PORTABLE,
            executable=executable,
            target_dir=target,
        )

    def make_portable_archive(self):
        archive_path = self.temp_dir / "update.zip"
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.writestr("Advanced-MKV-Muxer-2.7.0-windows-x64/Advanced-MKV-Muxer.exe", b"new exe")
            archive.writestr(
                "Advanced-MKV-Muxer-2.7.0-windows-x64/Resources/Icons/App.ico", b"icon"
            )
            archive.writestr(
                "Advanced-MKV-Muxer-2.7.0-windows-x64/portable.flag", b""
            )
        return archive_path

    def test_prepares_portable_archive_with_progress_and_checksum(self):
        archive_path = self.make_portable_archive()
        digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
        installation = self.make_portable_installation()
        status = make_status(self.temp_dir, release_assets=(AppReleaseAsset(
            name="Advanced-MKV-Muxer-2.7.0-windows-x64-portable.zip",
            url="https://example.invalid/portable.zip",
            size=archive_path.stat().st_size,
            sha256=digest,
        ),))
        progress = []

        def fake_download(url, destination, progress=None):
            shutil.copy2(archive_path, destination)
            if progress is not None:
                progress(archive_path.stat().st_size, archive_path.stat().st_size)

        prepared = AppSelfUpdate.prepare_update(
            status,
            installation,
            progress=lambda message, percent: progress.append((message, percent)),
            download=fake_download,
            work_parent=self.work_parent,
        )
        self.assertEqual(prepared.version, "2.7.0")
        self.assertEqual(prepared.kind, AppSelfUpdate.UPDATE_KIND_WINDOWS_PORTABLE)
        self.assertEqual(prepared.payload_path.name, "Advanced-MKV-Muxer-2.7.0-windows-x64")
        self.assertEqual((prepared.payload_path / "Advanced-MKV-Muxer.exe").read_bytes(), b"new exe")
        self.assertTrue(any("Downloading" in message for message, _ in progress))
        self.assertTrue(any(percent == 100 for _, percent in progress))

    def test_checksum_mismatch_is_rejected_and_workspace_removed(self):
        archive_path = self.make_portable_archive()
        installation = self.make_portable_installation()
        status = make_status(self.temp_dir, release_assets=(AppReleaseAsset(
            name="Advanced-MKV-Muxer-2.7.0-windows-x64-portable.zip",
            url="https://example.invalid/portable.zip",
            sha256="0" * 64,
        ),))
        with self.assertRaises(UpdateError) as context:
            AppSelfUpdate.prepare_update(
                status,
                installation,
                download=lambda url, destination, progress=None: shutil.copy2(
                    archive_path, destination
                ),
                work_parent=self.work_parent,
            )
        self.assertIn("Checksum mismatch", str(context.exception))
        self.assertEqual(list(self.work_parent.iterdir()), [])

    def test_unsafe_archive_path_is_rejected(self):
        archive_path = self.temp_dir / "evil.zip"
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.writestr("../outside.txt", b"bad")
        installation = self.make_portable_installation()
        status = make_status(self.temp_dir, release_assets=(AppReleaseAsset(
            name="Advanced-MKV-Muxer-2.7.0-windows-x64-portable.zip",
            url="https://example.invalid/portable.zip",
        ),))
        with self.assertRaises(UpdateError) as context:
            AppSelfUpdate.prepare_update(
                status,
                installation,
                download=lambda url, destination, progress=None: shutil.copy2(
                    archive_path, destination
                ),
                work_parent=self.work_parent,
            )
        self.assertIn("unsafe path", str(context.exception))

    def test_prepares_appimage_file(self):
        appimage = self.temp_dir / "Advanced-MKV-Muxer-2.6.3-linux-x64.AppImage"
        appimage.write_bytes(b"old appimage")
        installation = AppSelfUpdate.UpdateInstallation(
            kind=AppSelfUpdate.UPDATE_KIND_LINUX_APPIMAGE,
            appimage_path=appimage,
        )
        status = make_status(self.temp_dir, release_assets=(AppReleaseAsset(
            name="Advanced-MKV-Muxer-2.7.0-linux-x64.AppImage",
            url="https://example.invalid/update.AppImage",
        ),))

        def fake_download(url, destination, progress=None):
            Path(destination).write_bytes(b"new appimage")

        prepared = AppSelfUpdate.prepare_update(
            status,
            installation,
            download=fake_download,
            work_parent=self.work_parent,
        )
        self.assertEqual(prepared.payload_path.read_bytes(), b"new appimage")
        self.assertEqual(appimage.read_bytes(), b"old appimage")

    def test_unsupported_build_cannot_prepare_update(self):
        status = make_status(self.temp_dir)
        with self.assertRaises(UpdateError):
            AppSelfUpdate.prepare_update(
                status,
                AppSelfUpdate.UpdateInstallation(kind=AppSelfUpdate.UPDATE_KIND_UNSUPPORTED),
                work_parent=self.work_parent,
            )


class ApplyUpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="app-update-apply-"))

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_windows_portable_starts_hidden_helper(self):
        installation = AppSelfUpdate.UpdateInstallation(
            kind=AppSelfUpdate.UPDATE_KIND_WINDOWS_PORTABLE,
            executable=self.temp_dir / "Advanced-MKV-Muxer.exe",
            target_dir=self.temp_dir,
        )
        staged = self.temp_dir / "staged"
        staged.mkdir()
        (staged / "Advanced-MKV-Muxer.exe").write_bytes(b"MZ")
        prepared = AppSelfUpdate.PreparedUpdate(
            version="2.7.0",
            kind=installation.kind,
            installation=installation,
            payload_path=staged,
            work_dir=self.temp_dir / "work",
            asset=AppReleaseAsset(name="update.zip", url="https://example.invalid/update.zip"),
        )
        popen = mock.MagicMock()
        AppSelfUpdate.apply_prepared_update(prepared, popen=popen, pid=1234)

        args, kwargs = popen.call_args
        command = args[0]
        self.assertEqual(command[1], AppSelfUpdate.APPLY_UPDATE_ARGUMENT)
        self.assertEqual(command[2], str(self.temp_dir))
        self.assertEqual(command[3], "1234")
        self.assertEqual(command[4], str(installation.executable))
        self.assertEqual(kwargs["cwd"], str(staged))
        self.assertEqual(kwargs["stdin"], AppSelfUpdate.subprocess.DEVNULL)
        self.assertEqual(kwargs["stdout"], AppSelfUpdate.subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], AppSelfUpdate.subprocess.DEVNULL)
        self.assertTrue(kwargs["close_fds"])
        if os.name == "nt":
            self.assertTrue(
                kwargs["creationflags"] & AppSelfUpdate.subprocess.CREATE_NO_WINDOW
            )

    def test_appimage_is_replaced_and_relaunched_without_console(self):
        appimage = self.temp_dir / "Advanced-MKV-Muxer-2.6.3-linux-x64.AppImage"
        appimage.write_bytes(b"old")
        installation = AppSelfUpdate.UpdateInstallation(
            kind=AppSelfUpdate.UPDATE_KIND_LINUX_APPIMAGE,
            appimage_path=appimage,
        )
        payload = self.temp_dir / "payload.AppImage"
        payload.write_bytes(b"new")
        prepared = AppSelfUpdate.PreparedUpdate(
            version="2.7.0",
            kind=installation.kind,
            installation=installation,
            payload_path=payload,
            work_dir=self.temp_dir / "work",
            asset=AppReleaseAsset(name="update.AppImage", url="https://example.invalid/update"),
        )
        popen = mock.MagicMock()
        AppSelfUpdate.apply_prepared_update(prepared, popen=popen)
        self.assertEqual(appimage.read_bytes(), b"new")
        args, kwargs = popen.call_args
        self.assertEqual(args[0], [str(appimage)])
        self.assertEqual(kwargs["stdin"], AppSelfUpdate.subprocess.DEVNULL)
        self.assertEqual(kwargs["stdout"], AppSelfUpdate.subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], AppSelfUpdate.subprocess.DEVNULL)
        self.assertTrue(kwargs["start_new_session"])

    def test_helper_copies_files_keeps_data_and_relaunches(self):
        staged = self.temp_dir / "staged"
        target = self.temp_dir / "target"
        (staged / "Resources").mkdir(parents=True)
        (staged / "Advanced-MKV-Muxer.exe").write_bytes(b"new exe")
        (staged / "Resources" / "Icons").mkdir()
        (staged / "Resources" / "Icons" / "App.ico").write_bytes(b"new icon")
        (staged / "Data").mkdir()
        (staged / "Data" / "setting.json").write_text("new data", encoding="utf-8")
        target.mkdir()
        (target / "Advanced-MKV-Muxer.exe").write_bytes(b"old exe")
        (target / "Data").mkdir()
        (target / "Data" / "setting.json").write_text("keep me", encoding="utf-8")
        waited_pids = []
        popen = mock.MagicMock()

        AppSelfUpdate.apply_pending_update(
            staged,
            target,
            4321,
            target / "Advanced-MKV-Muxer.exe",
            wait_for_exit=lambda pid: waited_pids.append(pid),
            popen=popen,
        )
        self.assertEqual(waited_pids, [4321])
        self.assertEqual((target / "Advanced-MKV-Muxer.exe").read_bytes(), b"new exe")
        self.assertEqual((target / "Resources" / "Icons" / "App.ico").read_bytes(), b"new icon")
        self.assertEqual((target / "Data" / "setting.json").read_text(encoding="utf-8"), "keep me")
        args, kwargs = popen.call_args
        self.assertEqual(args[0], [str(target / "Advanced-MKV-Muxer.exe")])
        self.assertEqual(kwargs["cwd"], str(target))
        self.assertEqual(kwargs["stdin"], AppSelfUpdate.subprocess.DEVNULL)
        self.assertEqual(kwargs["stdout"], AppSelfUpdate.subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], AppSelfUpdate.subprocess.DEVNULL)
        if os.name == "nt":
            self.assertTrue(kwargs["creationflags"] & AppSelfUpdate.subprocess.CREATE_NO_WINDOW)

    def test_helper_command_line_is_recognised(self):
        self.assertFalse(AppSelfUpdate.is_update_helper_command(["app.exe"]))
        self.assertTrue(AppSelfUpdate.is_update_helper_command([
            "app.exe",
            AppSelfUpdate.APPLY_UPDATE_ARGUMENT,
            "target",
            "123",
            "target/app.exe",
        ]))

    def test_spawned_update_process_is_protected_from_child_cleanup(self):
        from packages.Startup.ChildProcesses import is_update_related_process

        class FakeProcess:
            pid = 987654

        AppSelfUpdate._UPDATE_CHILD_PIDS.discard(FakeProcess.pid)
        AppSelfUpdate.remember_update_process(FakeProcess())
        try:
            self.assertTrue(AppSelfUpdate.is_update_process(FakeProcess.pid))
            self.assertTrue(is_update_related_process(FakeProcess()))
        finally:
            AppSelfUpdate._UPDATE_CHILD_PIDS.discard(FakeProcess.pid)


class UpdateWorkerTests(unittest.TestCase):
    def test_worker_emits_progress_and_result(self):
        progress = []
        results = []
        worker = AppUpdateWorker(
            lambda emit: (emit("Downloading…", 42), "prepared")[1]
        )
        worker.progress_signal.connect(lambda message, percent: progress.append((message, percent)))
        worker.downloaded_signal.connect(results.append)
        worker.run()
        self.assertEqual(progress, [("Downloading…", 42)])
        self.assertEqual(results, ["prepared"])

    def test_worker_reports_errors(self):
        errors = []

        def failing_task(progress):
            raise UpdateError("network down")

        worker = AppUpdateWorker(failing_task)
        worker.error_signal.connect(errors.append)
        worker.run()
        self.assertEqual(errors, ["network down"])


class FakeSignal:
    def __init__(self):
        self.callbacks = []

    def connect(self, callback):
        self.callbacks.append(callback)

    def emit(self, *args):
        for callback in list(self.callbacks):
            callback(*args)


class FakeDownloadWorker:
    def __init__(self, status, installation):
        self.status = status
        self.installation = installation
        self.progress_signal = FakeSignal()
        self.downloaded_signal = FakeSignal()
        self.error_signal = FakeSignal()
        self.finished = FakeSignal()
        self.started = False

    def start(self):
        self.started = True


class AppUpdateSupportTests(unittest.TestCase):
    def setUp(self):
        from tests.support import reset_options

        reset_options(dark_mode=False)
        app_update_service.status = None
        app_update_service.error_message = None
        app_update_service.startup_status = None
        app_update_service.startup_error = None
        self.temp_dir = Path(tempfile.mkdtemp(prefix="app-update-ui-"))
        self.installation = AppSelfUpdate.UpdateInstallation(
            kind=AppSelfUpdate.UPDATE_KIND_WINDOWS_PORTABLE,
            executable=self.temp_dir / "Advanced-MKV-Muxer.exe",
            target_dir=self.temp_dir,
        )
        self.detector = mock.patch.object(
            AppSelfUpdate,
            "detect_update_installation",
            return_value=self.installation,
        )
        self.detector.start()
        from packages.Tabs.SettingTab.Widgets.AppUpdateGroupBox import AppUpdateGroupBox

        self.section = AppUpdateGroupBox()

    def tearDown(self):
        self.section.close()
        self.detector.stop()
        app_update_service.status = None
        app_update_service.error_message = None
        app_update_service.startup_status = None
        app_update_service.startup_error = None
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def make_prepared(self):
        return AppSelfUpdate.PreparedUpdate(
            version="2.7.0",
            kind=self.installation.kind,
            installation=self.installation,
            payload_path=self.temp_dir / "staged",
            work_dir=self.temp_dir / "work",
            asset=AppReleaseAsset(
                name="Advanced-MKV-Muxer-2.7.0-windows-x64-portable.zip",
                url="https://example.invalid/portable.zip",
            ),
        )

    def test_supported_build_shows_update_button_instead_of_release_button(self):
        self.assertTrue(self.section.self_update_supported)
        self.section.apply_check_result(make_status(self.temp_dir))
        self.assertFalse(self.section.update_button.isHidden())
        self.assertTrue(self.section.update_button.isEnabled())
        self.assertTrue(self.section.release_button.isHidden())

    def test_unsupported_build_shows_release_button_instead_of_update_button(self):
        self.section.installation = AppSelfUpdate.UpdateInstallation(
            kind=AppSelfUpdate.UPDATE_KIND_UNSUPPORTED
        )
        self.section.apply_check_result(make_status(self.temp_dir))
        self.assertTrue(self.section.update_button.isHidden())
        self.assertFalse(self.section.release_button.isHidden())
        self.assertTrue(self.section.release_button.isEnabled())

    def test_update_downloads_with_progress_and_asks_to_restart(self):
        self.section.apply_check_result(make_status(self.temp_dir))
        self.section.update_worker_factory = FakeDownloadWorker
        self.section.start_update()
        self.assertIsInstance(self.section.worker, FakeDownloadWorker)
        self.assertTrue(self.section.worker.started)
        self.assertFalse(self.section.progress_bar.isHidden())
        self.section.worker.progress_signal.emit("Downloading…", 55)
        self.assertEqual(self.section.progress_bar.value(), 55)
        self.assertIn("Downloading", self.section.status_label.text())

        prepared = self.make_prepared()
        self.section.worker.downloaded_signal.emit(prepared)
        self.section.confirm_restart = lambda version: False
        self.section.worker.finished.emit()
        self.assertEqual(self.section.prepared_update, prepared)
        self.assertEqual(self.section.update_button.text(), "Restart to Update")
        self.assertTrue(self.section.update_button.isEnabled())
        self.assertIn("Update downloaded", self.section.status_label.text())

    def test_confirming_restart_applies_update_and_requests_restart(self):
        self.section.apply_check_result(make_status(self.temp_dir))
        self.section.update_worker_factory = FakeDownloadWorker
        self.section.start_update()
        self.section.worker.downloaded_signal.emit(self.make_prepared())
        confirmations = []
        self.section.confirm_restart = lambda version: (confirmations.append(version), True)[1]
        restarts = []
        self.section.restart_requested_signal.connect(lambda: restarts.append(True))
        fake_app = mock.MagicMock()
        with mock.patch.object(
            AppSelfUpdate, "apply_prepared_update"
        ) as apply_update, mock.patch(
            "packages.Tabs.SettingTab.Widgets.AppUpdateGroupBox.QApplication.instance",
            return_value=fake_app,
        ):
            self.section.worker.finished.emit()
        apply_update.assert_called_once()
        self.assertEqual(confirmations, ["2.7.0"])
        self.assertEqual(restarts, [True])
        fake_app.quit.assert_called_once()

    def test_failed_download_shows_error_and_reenables_update(self):
        self.section.apply_check_result(make_status(self.temp_dir))
        self.section.update_worker_factory = FakeDownloadWorker
        self.section.start_update()
        self.section.worker.error_signal.emit("network down")
        self.section.worker.finished.emit()
        self.assertIn("Update failed", self.section.status_label.text())
        self.assertIn("network down", self.section.status_label.text())
        self.assertTrue(self.section.update_button.isEnabled())
        self.assertIsNone(self.section.prepared_update)

    def test_unsupported_build_ignores_start_update(self):
        self.section.installation = AppSelfUpdate.UpdateInstallation(
            kind=AppSelfUpdate.UPDATE_KIND_UNSUPPORTED
        )
        self.section.apply_check_result(make_status(self.temp_dir))
        self.section.start_update()
        self.assertIsNone(self.section.worker)


class SettingButtonIndicatorTests(unittest.TestCase):
    def setUp(self):
        from tests.support import reset_options

        reset_options(dark_mode=False)
        app_update_service.status = None
        app_update_service.error_message = None
        app_update_service.startup_status = None
        app_update_service.startup_error = None
        from packages.Tabs.SettingTab.SettingButton import SettingButton

        self.button = SettingButton()

    def tearDown(self):
        self.button.close()
        app_update_service.status = None
        app_update_service.error_message = None
        app_update_service.startup_status = None
        app_update_service.startup_error = None

    def test_indicator_appears_and_clears_with_update_status(self):
        self.assertFalse(self.button.has_update_indicator)
        self.assertFalse(self.button.update_indicator_visible)
        status = AppUpdateStatus(
            current="2.6.3",
            latest="2.7.0",
            update_available=True,
            release_url="https://example.invalid/release",
        )
        app_update_service.status_changed_signal.emit(status)
        self.assertTrue(self.button.has_update_indicator)
        self.assertTrue(self.button.update_indicator_visible)
        self.assertEqual(self.button.toolTip(), "Update available")
        self.assertNotEqual(self.button.icon().cacheKey(), self.button._base_icon.cacheKey())

        app_update_service.status_changed_signal.emit(AppUpdateStatus(
            current="2.6.3",
            latest="2.6.3",
            update_available=False,
            release_url="https://example.invalid/release",
        ))
        self.assertFalse(self.button.has_update_indicator)
        self.assertFalse(self.button.update_indicator_visible)
        self.assertEqual(self.button.toolTip(), "")

    def test_indicator_can_be_set_directly(self):
        self.button.set_update_indicator(True)
        self.assertTrue(self.button.has_update_indicator)
        self.button.set_update_indicator(False)
        self.assertFalse(self.button.has_update_indicator)


class AppUpdateServiceTests(unittest.TestCase):
    def test_background_check_stores_the_result(self):
        service = AppUpdateService()
        status = AppUpdateStatus(
            current="2.6.3",
            latest="2.7.0",
            update_available=True,
            release_url="https://example.invalid/release",
        )
        done = threading.Event()
        service.status_changed_signal.connect(lambda _status: done.set())
        with mock.patch.object(
            AppUpdateChecker, "check_for_app_update", return_value=status
        ):
            service.check_async("2.6.3")
            deadline = time.monotonic() + 5
            while service.checking and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertEqual(service.status, status)
        self.assertEqual(service.startup_status, status)
        self.assertFalse(service.checking)

    def test_startup_check_only_runs_once(self):
        service = AppUpdateService()
        with mock.patch.object(service, "check_async") as check_async:
            service.check_on_startup("2.6.3")
            service.check_on_startup("2.6.3")
        check_async.assert_called_once_with(current_version="2.6.3", fetch_text=None)

    def test_report_status_updates_shared_status(self):
        service = AppUpdateService()
        seen = []
        service.status_changed_signal.connect(seen.append)
        status = AppUpdateStatus(
            current="2.6.3",
            latest="2.7.0",
            update_available=True,
            release_url="https://example.invalid/release",
        )
        service.report_status(status)
        self.assertEqual(service.status, status)
        self.assertEqual(seen, [status])
