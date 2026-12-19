import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import tests  # noqa: F401

from scripts import release_changelog
from tests import ROOT


class ChangelogFormattingTests(unittest.TestCase):
    def test_commits_are_rendered_with_short_hashes_and_housekeeping_is_skipped(self):
        commits = release_changelog.parse_commits(
            "aaa111\tfeat(updater): add self update\n"
            "bbb222\tchore(release): prepare v2.6.5\n"
            "ccc333\tfix: keep settings\n"
        )
        self.assertEqual(
            release_changelog.format_changes(commits),
            "- feat(updater): add self update (aaa111)\n"
            "- fix: keep settings (ccc333)",
        )

    def test_changelog_section_is_added_and_replaced_idempotently(self):
        temp_dir = Path(tempfile.mkdtemp(prefix="release-changelog-"))
        try:
            path = temp_dir / "CHANGELOG.md"
            path.write_text("# Changelog\n\n## [2.6.4] - 2026-01-01\n\n### Changes\n\n- old\n", encoding="utf-8")
            commits = [release_changelog.CommitEntry("abc123", "feat: new")]
            changed = release_changelog.update_changelog_file(path, "2.6.5", "2026-12-19", commits)
            self.assertTrue(changed)
            text = path.read_text(encoding="utf-8")
            self.assertTrue(text.startswith("# Changelog\n\n## [2.6.5] - 2026-12-19\n"))
            self.assertIn("- feat: new (abc123)", text)
            self.assertIn("## [2.6.4] - 2026-01-01", text)
            self.assertEqual(
                release_changelog.extract_changelog_changes(text, "2.6.5"),
                ["- feat: new (abc123)"],
            )
            self.assertFalse(
                release_changelog.update_changelog_file(path, "2.6.5", "2026-12-19", commits)
            )
            self.assertEqual(path.read_text(encoding="utf-8"), text)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_release_notes_have_download_tables_and_changes(self):
        notes = release_changelog.render_release_notes(
            "2.6.5",
            "v2.6.5",
            "FlamingWater35/advanced-mkv-muxer",
            ["- feat(updater): add self update (abc123)"],
        )
        self.assertTrue(notes.startswith("## Downloads\n\n### Windows\n\n| Build | File |\n| --- | --- |\n"))
        self.assertIn(
            "| Installer (Inno Setup) | [`Advanced-MKV-Muxer-2.6.5-windows-x64-setup.exe`]"
            "(https://github.com/FlamingWater35/advanced-mkv-muxer/releases/download/v2.6.5/"
            "Advanced-MKV-Muxer-2.6.5-windows-x64-setup.exe) |",
            notes,
        )
        self.assertIn(
            "| Portable (unzip and run) | [`Advanced-MKV-Muxer-2.6.5-windows-x64-portable.zip`]",
            notes,
        )
        self.assertIn("### Linux", notes)
        self.assertIn("| AppImage (single file) | [`Advanced-MKV-Muxer-2.6.5-linux-x64.AppImage`]", notes)
        self.assertIn("| Portable (untar and run) | [`Advanced-MKV-Muxer-2.6.5-linux-x64.tar.gz`]", notes)
        self.assertIn(
            "Verify downloads with [`SHA256SUMS.txt`]"
            "(https://github.com/FlamingWater35/advanced-mkv-muxer/releases/download/v2.6.5/SHA256SUMS.txt).",
            notes,
        )
        self.assertTrue(notes.endswith("## Changes\n\n- feat(updater): add self update (abc123)\n"))

    def test_release_documents_use_git_history_since_previous_tag(self):
        temp_dir = Path(tempfile.mkdtemp(prefix="release-git-"))
        try:
            def git(*args):
                return subprocess.run(
                    ["git", *args],
                    cwd=temp_dir,
                    check=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )

            git("init")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            (temp_dir / "a.txt").write_text("a", encoding="utf-8")
            git("add", "a.txt")
            git("commit", "-m", "feat: first")
            git("tag", "v1.0.0")
            (temp_dir / "b.txt").write_text("b", encoding="utf-8")
            git("add", "b.txt")
            git("commit", "-m", "feat: second")
            (temp_dir / "c.txt").write_text("c", encoding="utf-8")
            git("add", "c.txt")
            git("commit", "-m", "fix: third")
            git("tag", "v1.1.0")

            notes, changed = release_changelog.build_release_documents(
                temp_dir,
                tag="v1.1.0",
                version="1.1.0",
                repository="FlamingWater35/advanced-mkv-muxer",
                changelog_path=temp_dir / "CHANGELOG.md",
                date="2026-12-19",
            )
            self.assertTrue(changed)
            changelog = (temp_dir / "CHANGELOG.md").read_text(encoding="utf-8")
            self.assertIn("## [1.1.0] - 2026-12-19", changelog)
            self.assertIn("- feat: second", changelog)
            self.assertIn("- fix: third", changelog)
            self.assertNotIn("feat: first", changelog)
            self.assertIn("- feat: second", notes)
            self.assertIn("v1.1.0/Advanced-MKV-Muxer-1.1.0-windows-x64-setup.exe", notes)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)


class ReleaseWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")

    def test_workflow_updates_changelog_and_uses_rendered_notes(self):
        self.assertIn("scripts/release_changelog.py", self.workflow)
        self.assertIn("--changelog CHANGELOG.md", self.workflow)
        self.assertIn("--notes-output release-notes.md", self.workflow)
        self.assertIn("--notes-file release-notes.md", self.workflow)
        self.assertNotIn("--generate-notes", self.workflow)

    def test_workflow_publishes_checksummed_assets_without_draft_release(self):
        self.assertIn("publish-release:", self.workflow)
        self.assertIn("SHA256SUMS.txt", self.workflow)
        self.assertIn('"CHANGELOG.md"', self.workflow)
        self.assertIn("gh release create", self.workflow)
        self.assertNotIn("gh release create \"$TAG\" \"${args[@]}\" --generate-notes", self.workflow)
        create_lines = [line for line in self.workflow.splitlines() if "gh release create" in line]
        self.assertTrue(create_lines)
        self.assertNotIn("--draft", create_lines[0])

    def test_workflow_checks_the_published_state(self):
        self.assertIn('"$(gh release view "$TAG" --json isDraft --jq .isDraft)" != "false"', self.workflow)
        self.assertNotIn("left unchanged", self.workflow)


if __name__ == "__main__":
    unittest.main()
