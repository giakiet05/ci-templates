#!/usr/bin/env python3
"""Update container image tags in Kubernetes YAML manifests for GitOps deploys.

Scans a target file or directory inside a checked-out GitOps repository and replaces the tag
or digest on every `image:` line whose repository matches one of the promoted images, plus the
value of every `APP_VERSION:` entry (the version the apps display). Uses line-based replacement so comments, key order, and multi-document YAML formatting stay intact.
Standard library only.
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

# Matches a YAML `image:` mapping entry (optionally preceded by `- ` for sequence items),
# capturing prefix, optional quote, image reference, closing quote, and trailing suffix/comment.
# Commented-out lines (starting with `#`) never match.
IMAGE_LINE_RE = re.compile(
    r"^(?P<prefix>\s*(?:-\s+)?image:\s*)"
    r"(?P<quote>['\"]?)"
    r"(?P<ref>[^\s#'\"]+)"
    r"(?P=quote)"
    r"(?P<suffix>\s*(?:#.*)?)$"
)

# Matches an `APP_VERSION: value` mapping entry, as found in a ConfigMap's `data`. References to the
# key (`key: APP_VERSION`, `name: APP_VERSION`) and commented-out lines never match.
VERSION_LINE_RE = re.compile(
    r"^(?P<prefix>\s*APP_VERSION:[ \t]+)"
    r"(?P<quote>['\"]?)"
    r"(?P<value>[^\s#'\"]+)"
    r"(?P=quote)"
    r"(?P<suffix>\s*(?:#.*)?)$"
)


class UpdateError(Exception):
    """Raised when inputs are invalid or no manifest images match."""


@dataclass(frozen=True)
class UpdateResult:
    """Summary of manifest updates performed across the target path.

    Attributes:
        files_changed: Relative paths of files whose contents were modified.
        matched_images: Set of target image repositories found in manifests.
        unmatched_images: Set of target image repositories not found anywhere in the target path.
        replacements: Total number of `image:` lines whose tag/digest actually changed.
        occurrences: Total number of `image:` lines matching the target repositories.
        version_replacements: Total number of `APP_VERSION:` values that actually changed.
    """

    files_changed: list[str]
    matched_images: set[str]
    unmatched_images: set[str]
    replacements: int
    occurrences: int
    version_replacements: int


def parse_images_json(raw: str) -> set[str]:
    """Parse target image repositories from JSON produced by the plan action.

    Accepts either a JSON list of objects containing an `"image"` key (as emitted by
    `actions/plan`'s `all` output) or a JSON list of image repository strings.

    Args:
        raw: JSON string describing the promoted images.

    Returns:
        Set of normalized image repository strings (without tags or digests).

    Raises:
        UpdateError: If the JSON is invalid, empty, or contains invalid entries.
    """
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise UpdateError(f"images input is not valid JSON: {exc}") from exc

    if not isinstance(data, list) or not data:
        raise UpdateError("images input must be a non-empty JSON array")

    repos: set[str] = set()
    for entry in data:
        if isinstance(entry, str):
            repo = entry.strip()
        elif isinstance(entry, dict) and isinstance(entry.get("image"), str):
            repo = entry["image"].strip()
        else:
            raise UpdateError(f"unsupported image entry in images JSON: {entry!r}")

        if not repo:
            raise UpdateError("image repository cannot be empty")
        repos.add(strip_tag_and_digest(repo))

    return repos


def strip_tag_and_digest(image_ref: str) -> str:
    """Extract the repository portion of a container image reference.

    Preserves registry port numbers (e.g. `localhost:5000/app:1` -> `localhost:5000/app`)
    while stripping any `:tag` and/or `@digest` suffix.

    Args:
        image_ref: Full container image reference.

    Returns:
        Repository portion without tag or digest.
    """
    without_digest = image_ref.split("@", 1)[0]
    last_slash = without_digest.rfind("/")
    last_colon = without_digest.rfind(":")
    if last_colon > last_slash:
        return without_digest[:last_colon]
    return without_digest


def collect_manifest_files(root: Path, target_rel: str) -> list[Path]:
    """Resolve and list YAML manifest files under the given path within root.

    Args:
        root: Root directory of the checked-out GitOps repository.
        target_rel: Repo-relative file or directory path to scan.

    Returns:
        Sorted list of YAML file paths to inspect.

    Raises:
        UpdateError: If target_rel escapes root, does not exist, or contains no YAML files.
    """
    resolved_root = root.resolve()
    target = (resolved_root / target_rel).resolve()

    try:
        target.relative_to(resolved_root)
    except ValueError as exc:
        raise UpdateError(f"gitops-path {target_rel!r} escapes repository root") from exc

    if not target.exists():
        raise UpdateError(f"gitops-path {target_rel!r} does not exist in GitOps repository")

    if target.is_file():
        return [target]

    files = sorted(
        p for p in target.rglob("*") if p.is_file() and p.suffix.lower() in {".yaml", ".yml"}
    )
    if not files:
        raise UpdateError(f"no .yaml/.yml files found under {target_rel!r}")
    return files


def update_content(
    content: str, target_repos: set[str], version: str
) -> tuple[str, set[str], int, int]:
    """Update matching `image:` lines in a single YAML document string.

    Args:
        content: Raw YAML file contents.
        target_repos: Set of image repositories eligible for tag updates.
        version: New image tag to write (e.g. `v1.2.0`).

    Returns:
        Tuple of (updated_content, matched_repos, replacements_count, occurrences_count).
    """
    matched: set[str] = set()
    replacements = 0
    occurrences = 0
    output_lines: list[str] = []

    for line in content.splitlines(keepends=True):
        line_ending = ""
        body = line
        if line.endswith("\r\n"):
            body, line_ending = line[:-2], "\r\n"
        elif line.endswith("\n"):
            body, line_ending = line[:-1], "\n"

        match = IMAGE_LINE_RE.match(body)
        if not match:
            output_lines.append(line)
            continue

        repo = strip_tag_and_digest(match.group("ref"))
        if repo not in target_repos:
            output_lines.append(line)
            continue

        matched.add(repo)
        occurrences += 1
        new_ref = f"{repo}:{version}"
        if match.group("ref") != new_ref:
            replacements += 1
            body = (
                f"{match.group('prefix')}"
                f"{match.group('quote')}{new_ref}{match.group('quote')}"
                f"{match.group('suffix')}"
            )
        output_lines.append(body + line_ending)

    return "".join(output_lines), matched, replacements, occurrences


def update_app_version(content: str, version: str) -> tuple[str, int]:
    """Set every `APP_VERSION:` entry of a YAML document string to the deployed version.

    Args:
        content: Raw YAML file contents.
        version: Release version to write (e.g. `v1.2.0`).

    Returns:
        Tuple of (updated_content, replacements_count).
    """
    replacements = 0
    output_lines: list[str] = []
    for line in content.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        match = VERSION_LINE_RE.match(body)
        if match and match.group("value") != version:
            replacements += 1
            quote = match.group("quote")
            line = (
                f"{match.group('prefix')}{quote}{version}{quote}{match.group('suffix')}"
                f"{line[len(body):]}"
            )
        output_lines.append(line)
    return "".join(output_lines), replacements


def update_manifests(
    root: Path, target_rel: str, target_repos: set[str], version: str
) -> UpdateResult:
    """Update all matching image tags and `APP_VERSION` entries under target_rel.

    Args:
        root: Root directory of the checked-out GitOps repository.
        target_rel: Repo-relative file or directory path containing manifests.
        target_repos: Set of promoted image repositories to update.
        version: New image tag to apply.

    Returns:
        UpdateResult summarizing changed files and matched/unmatched images.

    Raises:
        UpdateError: If version is invalid or zero manifest images match target_repos.
    """
    if not version or any(ch.isspace() for ch in version):
        raise UpdateError(f"invalid version tag: {version!r}")

    resolved_root = root.resolve()
    files = collect_manifest_files(resolved_root, target_rel)

    files_changed: list[str] = []
    all_matched: set[str] = set()
    total_replacements = 0
    total_occurrences = 0
    total_version_replacements = 0

    for file_path in files:
        original = file_path.read_text(encoding="utf-8")
        updated, matched, replacements, occurrences = update_content(original, target_repos, version)
        updated, version_replacements = update_app_version(updated, version)
        total_version_replacements += version_replacements
        all_matched.update(matched)
        total_replacements += replacements
        total_occurrences += occurrences
        if updated != original:
            file_path.write_text(updated, encoding="utf-8")
            files_changed.append(file_path.relative_to(resolved_root).as_posix())

    if total_occurrences == 0:
        expected = ", ".join(sorted(target_repos))
        raise UpdateError(
            f"no matching image references found under {target_rel!r} for: {expected}"
        )

    return UpdateResult(
        files_changed=files_changed,
        matched_images=all_matched,
        unmatched_images=target_repos - all_matched,
        replacements=total_replacements,
        occurrences=total_occurrences,
        version_replacements=total_version_replacements,
    )


def main() -> int:
    """CLI entry point driven by environment variables set in action.yml.

    Returns:
        Process exit code (0 on success, 1 on error).
    """
    try:
        checkout_dir = Path(os.environ.get("GITOPS_CHECKOUT_DIR", ".")).resolve()
        target_path = os.environ["GITOPS_PATH"].strip()
        version = os.environ["VERSION"].strip()
        images_raw = os.environ["IMAGES_JSON"]
    except KeyError as exc:
        print(f"::error title=deploy-gitops::missing required environment variable {exc}", file=sys.stderr)
        return 1

    try:
        target_repos = parse_images_json(images_raw)
        result = update_manifests(checkout_dir, target_path, target_repos, version)
    except UpdateError as exc:
        print(f"::error title=deploy-gitops::{exc}", file=sys.stderr)
        return 1

    for missing in sorted(result.unmatched_images):
        print(
            f"::warning title=deploy-gitops::image {missing} was not found under {target_path}",
            file=sys.stderr,
        )

    print(
        f"level=info path={target_path} version={version} "
        f"occurrences={result.occurrences} replacements={result.replacements} "
        f"version_replacements={result.version_replacements} "
        f"files_changed={len(result.files_changed)}"
    )
    for rel in result.files_changed:
        print(f"updated {rel}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
