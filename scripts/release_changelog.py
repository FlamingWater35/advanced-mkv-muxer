#!/usr/bin/env python3
"""Maintain CHANGELOG.md and render the GitHub release notes.

The release notes contain the download tables for the built artifacts and the
new commits since the previous release tag.  The same commits are prepended to
``CHANGELOG.md`` so the repository keeps a complete history.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

APP_NAME = "Advanced MKV Muxer"
APP_SLUG = "Advanced-MKV-Muxer"
DEFAULT_REPOSITORY = "FlamingWater35/advanced-mkv-muxer"

IGNORED_COMMIT_PATTERNS = (
    re.compile(r"^chore\(release\)", re.IGNORECASE),
    re.compile(r"^Update CHANGELOG\.md$", re.IGNORECASE),
    re.compile(r"^Update version$", re.IGNORECASE),
)


@dataclass(frozen=True)
class CommitEntry:
    short_hash: str
    subject: str


def _run_git(repository_root: Path, *arguments: str, check: bool = True):
    return subprocess.run(
        ["git", *arguments],
        cwd=str(repository_root),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def is_ignored_commit(subject: str) -> bool:
    subject = subject.strip()
    return any(pattern.search(subject) for pattern in IGNORED_COMMIT_PATTERNS)


def parse_commits(output: str) -> list[CommitEntry]:
    commits = []
    for line in output.splitlines():
        if not line.strip():
            continue
        short_hash, _, subject = line.partition("\t")
        subject = " ".join(subject.split())
        if not short_hash or not subject or is_ignored_commit(subject):
            continue
        commits.append(CommitEntry(short_hash=short_hash.strip(), subject=subject))
    return commits


def tag_exists(repository_root: Path, tag: str) -> bool:
    result = _run_git(
        repository_root, "rev-parse", "--verify", "--quiet", f"{tag}^{{commit}}",
        check=False,
    )
    return result.returncode == 0


def previous_tag(repository_root: Path, ref: str) -> str | None:
    result = _run_git(
        repository_root,
        "describe",
        "--tags",
        "--abbrev=0",
        "--match",
        "v*",
        f"{ref}^",
        check=False,
    )
    tag = result.stdout.strip()
    return tag or None


def commits_for_range(
    repository_root: Path,
    current_ref: str,
    previous: str | None,
) -> list[CommitEntry]:
    revision_range = f"{previous}..{current_ref}" if previous else current_ref
    result = _run_git(
        repository_root,
        "log",
        "--no-merges",
        "--pretty=format:%h%x09%s",
        revision_range,
    )
    return parse_commits(result.stdout)


def format_changes(commits: list[CommitEntry]) -> str:
    if not commits:
        return "- No changes recorded."
    return "\n".join(f"- {commit.subject} ({commit.short_hash})" for commit in commits)


def render_changelog_section(version: str, date: str, commits: list[CommitEntry]) -> str:
    return (
        f"## [{version}] - {date}\n"
        "\n"
        "### Changes\n"
        "\n"
        f"{format_changes(commits)}\n"
    )


def update_changelog_file(
    changelog_path: Path,
    version: str,
    date: str,
    commits: list[CommitEntry],
) -> bool:
    """Insert or replace the section for ``version``; return whether it changed."""
    changelog_path = Path(changelog_path)
    if changelog_path.is_file():
        text = changelog_path.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\r", "\n")
    else:
        text = "# Changelog\n"
    section = render_changelog_section(version, date, commits).rstrip()
    marker = f"## [{version}]"

    if marker in text:
        start = text.index(marker)
        next_section = text.find("\n## [", start + len(marker))
        if next_section == -1:
            new_text = text[:start].rstrip() + "\n\n" + section + "\n"
        else:
            new_text = (
                text[:start].rstrip()
                + "\n\n"
                + section
                + "\n\n"
                + text[next_section:].lstrip("\n")
            )
    else:
        next_section = text.find("\n## [")
        if next_section == -1:
            new_text = text.rstrip() + "\n\n" + section + "\n"
        else:
            new_text = (
                text[:next_section].rstrip()
                + "\n\n"
                + section
                + "\n\n"
                + text[next_section:].lstrip("\n")
            )
    if not new_text.endswith("\n"):
        new_text += "\n"
    if new_text == text:
        return False
    changelog_path.write_text(new_text, encoding="utf-8")
    return True


def extract_changelog_changes(changelog_text: str, version: str) -> list[str]:
    pattern = re.compile(
        rf"^## \[{re.escape(version)}\][^\n]*\n(.*?)(?=^## \[|\Z)",
        re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(changelog_text)
    if match is None:
        return []
    section = match.group(1)
    changes_match = re.search(r"^### Changes\s*\n(.*)", section, re.MULTILINE | re.DOTALL)
    if changes_match is None:
        return []
    return [
        line.strip()
        for line in changes_match.group(1).splitlines()
        if line.strip().startswith("- ")
    ]


def release_asset_names(version: str) -> dict[str, str]:
    return {
        "windows-installer": f"{APP_SLUG}-{version}-windows-x64-setup.exe",
        "windows-portable": f"{APP_SLUG}-{version}-windows-x64-portable.zip",
        "linux-appimage": f"{APP_SLUG}-{version}-linux-x64.AppImage",
        "linux-tarball": f"{APP_SLUG}-{version}-linux-x64.tar.gz",
    }


def _download_url(repository: str, tag: str, filename: str) -> str:
    quoted_tag = urllib.parse.quote(tag, safe="")
    quoted_name = urllib.parse.quote(filename, safe="")
    return f"https://github.com/{repository}/releases/download/{quoted_tag}/{quoted_name}"


def render_release_notes(
    version: str,
    tag: str,
    repository: str,
    changes: list[str],
) -> str:
    names = release_asset_names(version)
    windows_rows = (
        ("Installer (Inno Setup)", names["windows-installer"]),
        ("Portable (unzip and run)", names["windows-portable"]),
    )
    linux_rows = (
        ("AppImage (single file)", names["linux-appimage"]),
        ("Portable (untar and run)", names["linux-tarball"]),
    )
    lines = [
        "## Downloads",
        "",
        "### Windows",
        "",
        "| Build | File |",
        "| --- | --- |",
    ]
    for label, filename in windows_rows:
        lines.append(
            f"| {label} | [`{filename}`]({_download_url(repository, tag, filename)}) |"
        )
    lines.extend([
        "",
        "### Linux",
        "",
        "| Build | File |",
        "| --- | --- |",
    ])
    for label, filename in linux_rows:
        lines.append(
            f"| {label} | [`{filename}`]({_download_url(repository, tag, filename)}) |"
        )
    lines.extend([
        "",
        f"Verify downloads with [`SHA256SUMS.txt`]"
        f"({_download_url(repository, tag, 'SHA256SUMS.txt')}).",
        "",
        "## Changes",
        "",
    ])
    lines.extend(changes or ["- No changes recorded."])
    return "\n".join(lines).rstrip() + "\n"


def build_release_documents(
    repository_root: Path,
    tag: str,
    version: str,
    repository: str,
    changelog_path: Path,
    ref: str | None = None,
    previous: str | None = None,
    date: str | None = None,
) -> tuple[str, bool]:
    repository_root = Path(repository_root)
    current_ref = ref or tag
    if not tag_exists(repository_root, current_ref):
        current_ref = "HEAD"
    if previous is None:
        previous = previous_tag(repository_root, current_ref)
    commits = commits_for_range(repository_root, current_ref, previous)
    release_date = date or datetime.now(timezone.utc).date().isoformat()
    changed = update_changelog_file(changelog_path, version, release_date, commits)
    changelog_text = Path(changelog_path).read_text(encoding="utf-8")
    changes = extract_changelog_changes(changelog_text, version)
    notes = render_release_notes(version, tag, repository, changes)
    return notes, changed


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True, help="Release tag, e.g. v2.6.5.")
    parser.add_argument("--version", help="Version shown in file names (defaults to the tag without v).")
    parser.add_argument("--repository", default=DEFAULT_REPOSITORY, help="GitHub owner/repository.")
    parser.add_argument("--changelog", default="CHANGELOG.md", help="Path to CHANGELOG.md.")
    parser.add_argument("--notes-output", help="Write the rendered release notes to this file.")
    parser.add_argument("--repo-root", default=str(Path(__file__).resolve().parents[1]),
                        help="Git repository root (defaults to the repository containing this script).")
    parser.add_argument("--ref", help="Git ref to collect commits from (defaults to the tag).")
    parser.add_argument("--previous-tag", help="Previous release tag (detected automatically by default).")
    parser.add_argument("--date", help="Release date in YYYY-MM-DD form (defaults to today, UTC).")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    version = (args.version or args.tag.lstrip("v")).strip()
    changelog_path = Path(args.changelog)
    if not changelog_path.is_absolute():
        changelog_path = Path(args.repo_root) / changelog_path
    notes, changed = build_release_documents(
        Path(args.repo_root),
        tag=args.tag,
        version=version,
        repository=args.repository,
        changelog_path=changelog_path,
        ref=args.ref,
        previous=args.previous_tag,
        date=args.date,
    )
    if args.notes_output:
        Path(args.notes_output).write_text(notes, encoding="utf-8")
    else:
        print(notes, end="")
    print(
        f"CHANGELOG.md {'updated' if changed else 'already up to date'} for {args.tag}.",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
