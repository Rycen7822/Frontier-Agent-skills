#!/usr/bin/env python3
"""Build, refresh, or verify the native Google Antigravity (agy) plugin directory."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import Any

import yaml

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from _bundle_hash import (  # noqa: E402
    FORBIDDEN_PARTS,
    FORBIDDEN_SUFFIXES,
    MANUAL_SKILL_IDS,
    inventory,
    skill_source_path,
    tree_hash,
)
from _deterministic_zip import (  # noqa: E402
    ZipMember,
    verify_deterministic_zip,
    write_deterministic_zip,
)


ROOT = Path(__file__).resolve().parents[1]
PLUGIN_NAME = "frontier-engineering"
DEFAULT_OUTPUT = ROOT / "plugins" / PLUGIN_NAME
AGY_MAX_SKILL_BODY_BYTES = 24000
KEBAB = re.compile(r"\A[a-z0-9]+(?:-[a-z0-9]+)*\Z")
FRONTMATTER = re.compile(r"\A---\n(.*?)\n---\n(.*)\Z", re.DOTALL)
DOCUMENTED_FIELDS = frozenset({
    "$schema",
    "name",
    "displayName",
    "version",
    "description",
    "author",
    "homepage",
    "repository",
    "logo",
    "suggestedPrompts",
    "disabled",
})
LOCAL_PATH_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        r"/home/[A-Za-z0-9._-]+",
        r"/mnt/data(?:/|$)",
        r"/mnt/[A-Za-z]/Users/[^/\s]+",
        r"[A-Za-z]:[\\/]+Users[\\/]+[^\\/\s]+",
    )
)


def _load_json(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"required regular JSON file is missing or symlinked: {path}")

    def no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key in {path}: {key}")
            result[key] = value
        return result

    def reject_constant(token: str) -> None:
        raise ValueError(f"non-finite JSON number in {path}: {token}")

    value = json.loads(
        path.read_text(encoding="utf-8"),
        object_pairs_hook=no_duplicates,
        parse_constant=reject_constant,
    )
    if not isinstance(value, dict):
        raise ValueError(f"JSON root must be an object: {path}")
    return value


def _rendered_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def _file_mode(path: Path) -> int:
    return 0o755 if path.stat().st_mode & stat.S_IXUSR else 0o644


def _validate_skill(source_root: Path, skill_id: str, relative_path: str) -> Path:
    skill_root = source_root / relative_path
    if any(p.is_symlink() for p in (source_root / "skills", skill_root.parent, skill_root)) or not skill_root.is_dir():
        raise ValueError(f"declared skill root is missing or symlinked: {skill_id}")
    entry = skill_root / "SKILL.md"
    if entry.is_symlink() or not entry.is_file():
        raise ValueError(f"declared skill has no regular SKILL.md: {skill_id}")
    match = FRONTMATTER.fullmatch(entry.read_text(encoding="utf-8"))
    if match is None:
        raise ValueError(f"declared skill frontmatter is invalid: {skill_id}")
    frontmatter = yaml.safe_load(match.group(1))
    if not isinstance(frontmatter, dict) or frontmatter.get("name") != skill_id:
        raise ValueError(f"declared skill frontmatter name differs from its directory: {skill_id}")
    if not isinstance(frontmatter.get("description"), str) or not frontmatter["description"].strip():
        raise ValueError(f"declared skill frontmatter needs a description: {skill_id}")
    body_bytes = len(match.group(2).encode("utf-8"))
    if body_bytes > AGY_MAX_SKILL_BODY_BYTES:
        raise ValueError(f"skill {skill_id} SKILL.md body is {body_bytes} bytes, exceeding {AGY_MAX_SKILL_BODY_BYTES}")
    if (frontmatter.get("disable-model-invocation") is True) != (skill_id in MANUAL_SKILL_IDS):
        raise ValueError(f"skill {skill_id} disable-model-invocation does not match manual skill set")
    return skill_root


def _load_source_skills(source_root: Path) -> tuple[str, list[tuple[str, Path]]]:
    source = _load_json(source_root / "bundle-manifest.json")
    if source.get("bundle_schema_version") != "3.0":
        raise ValueError("source bundle must bind schema 3.0")
    version = source.get("bundle_version")
    if not isinstance(version, str) or re.fullmatch(r"\d+\.\d+\.\d+", version) is None:
        raise ValueError("source bundle version is not a release version")
    skills = source.get("skills")
    if not isinstance(skills, list) or not skills:
        raise ValueError("source bundle must declare its skills")
    validated: list[tuple[str, Path]] = []
    for item in skills:
        if not isinstance(item, dict) or set(item) != {"id", "path", "version"}:
            raise ValueError(f"source bundle skill record is invalid: {item!r}")
        skill_id = item["id"]
        if not isinstance(skill_id, str) or not KEBAB.fullmatch(skill_id) or item["path"] != skill_source_path(skill_id):
            raise ValueError(f"source bundle skill must use its canonical path: {item!r}")
        validated.append((skill_id, _validate_skill(source_root, skill_id, item["path"])))
    ids = [skill_id for skill_id, _ in validated]
    if ids != sorted(set(ids)):
        raise ValueError("source bundle skills must be unique and sorted by id")
    return version, validated


def _render_manifest_for_version(source_root: Path, version: str) -> dict[str, Any]:
    template = _load_json(source_root / "packaging" / "agy-plugin" / "plugin.json.template")
    unknown = sorted(set(template) - DOCUMENTED_FIELDS)
    if unknown:
        raise ValueError(f"agy plugin template declares unknown fields: {unknown}")
    if "version" in template:
        raise ValueError("agy plugin template must leave version to bundle-manifest.json")
    if template.get("name") != PLUGIN_NAME:
        raise ValueError(f"agy plugin template name must be {PLUGIN_NAME}")
    for field in ("displayName", "description"):
        if not isinstance(template.get(field), str) or not template[field].strip():
            raise ValueError(f"agy plugin template requires non-empty {field}")
    author = template.get("author")
    if not isinstance(author, dict) or not isinstance(author.get("name"), str) or not author["name"].strip():
        raise ValueError("agy plugin template requires author.name")
    for field in ("homepage", "repository", "$schema"):
        value = template.get(field)
        if value is not None and (not isinstance(value, str) or not value.startswith("https://")):
            raise ValueError(f"agy plugin template {field} must be an https URL")
    prompts = template.get("suggestedPrompts")
    if prompts is not None and (
        not isinstance(prompts, list)
        or not (1 <= len(prompts) <= 3)
        or not all(isinstance(item, str) and item.strip() for item in prompts)
    ):
        raise ValueError("agy plugin template suggestedPrompts must contain 1 to 3 non-empty strings")

    rendered: dict[str, Any] = {}
    for key, value in template.items():
        rendered[key] = value
        if key == "displayName":
            rendered["version"] = version
    rendered.setdefault("version", version)
    text = _rendered_bytes(rendered).decode("utf-8")
    if any(pattern.search(text) for pattern in LOCAL_PATH_PATTERNS):
        raise ValueError("agy plugin manifest contains a developer absolute path")
    return rendered


def render_manifest(source_root: Path = ROOT) -> dict[str, Any]:
    version, _ = _load_source_skills(source_root)
    return _render_manifest_for_version(source_root, version)


def _copy_skill_tree(src: Path, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=False)
    for path in sorted(src.rglob("*")):
        rel = path.relative_to(src)
        if any(part in FORBIDDEN_PARTS for part in rel.parts) or path.suffix in FORBIDDEN_SUFFIXES:
            continue
        if path.is_symlink():
            raise ValueError(f"symlink is forbidden in agy plugin skill tree: {path}")
        target = dst / rel
        if path.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        elif path.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
            target.chmod(_file_mode(path))
        else:
            raise ValueError(f"non-regular file is forbidden in agy plugin skill tree: {path}")


def _directory_inventory(directory: Path) -> list[dict[str, Any]]:
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError(f"agy plugin directory is missing or symlinked: {directory}")
    files: list[Path] = []
    for path in directory.rglob("*"):
        if path.is_symlink():
            raise ValueError(f"symlink is forbidden in agy plugin directory: {path}")
        if path.is_file():
            files.append(path)
        elif not path.is_dir():
            raise ValueError(f"non-regular file in agy plugin directory: {path}")
    return inventory(directory, files)


def _replace_directory(staging: Path, target: Path) -> None:
    if not target.exists():
        staging.rename(target)
        return
    if target.is_symlink() or not target.is_dir():
        raise ValueError(f"target agy plugin path is not a regular directory: {target}")
    backup = Path(tempfile.mkdtemp(prefix=".agy-plugin-old-", dir=target.parent))
    backup.rmdir()
    target.rename(backup)
    try:
        staging.rename(target)
    except Exception:
        backup.rename(target)
        raise
    shutil.rmtree(backup)


def _validate_with_agy_cli(target: Path) -> dict[str, Any]:
    completed = subprocess.run(
        ["agy", "plugin", "validate", "--strict", "--json", str(target)],
        text=True,
        capture_output=True,
        check=False,
        timeout=60,
    )
    if completed.returncode != 0:
        raise ValueError(f"agy plugin validate --strict failed for {target}: {completed.stdout}{completed.stderr}")
    return json.loads(completed.stdout)


def build(
    source_root: Path,
    output: Path,
    archive_output: Path | None = None,
    *,
    replace: bool = False,
    check: bool = False,
    validate_cli: bool = False,
) -> dict[str, Any]:
    source_root = source_root.resolve(strict=True)
    if check and archive_output is not None:
        raise ValueError("--check cannot be combined with --archive-output")
    if not check and not replace and (output.exists() or output.is_symlink()):
        raise ValueError(f"output path already exists: {output}")
    if archive_output is not None and (archive_output.exists() or archive_output.is_symlink()):
        raise ValueError(f"archive output path already exists: {archive_output}")

    version, skills = _load_source_skills(source_root)
    manifest_bytes = _rendered_bytes(_render_manifest_for_version(source_root, version))

    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".agy-plugin-stage-", dir=output.parent))
    try:
        manifest_path = staging / "plugin.json"
        manifest_path.write_bytes(manifest_bytes)
        manifest_path.chmod(0o644)
        skills_dir = staging / "skills"
        skills_dir.mkdir()
        for skill_id, skill_root in skills:
            _copy_skill_tree(skill_root, skills_dir / skill_id)

        expected_files = _directory_inventory(staging)
        if check:
            if _directory_inventory(output) != expected_files:
                raise ValueError(f"{output} is out of date; run python3 scripts/build_agy_plugin.py to refresh it")
            shutil.rmtree(staging)
        elif replace:
            if output.is_dir() and not output.is_symlink() and _directory_inventory(output) == expected_files:
                shutil.rmtree(staging)
            else:
                _replace_directory(staging, output)
        else:
            staging.rename(output)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    summary: dict[str, Any] = {
        "ok": True,
        "name": PLUGIN_NAME,
        "version": version,
        "output": str(output),
        "skill_count": len(skills),
        "manual_skills": sorted(MANUAL_SKILL_IDS),
        "plugin_tree_hash": tree_hash(expected_files),
        "file_count": len(expected_files),
    }

    if archive_output is not None:
        members: list[ZipMember] = [
            (f"{PLUGIN_NAME}/{path.relative_to(output).as_posix()}", path, _file_mode(path))
            for path in sorted(output.rglob("*"))
            if path.is_file()
        ]
        write_deterministic_zip(archive_output, members)
        verify_deterministic_zip(archive_output, members)
        summary["archive_output"] = str(archive_output)

    if validate_cli:
        summary["cli_validation"] = _validate_with_agy_cli(output)
        if archive_output is not None:
            summary["archive_cli_validation"] = _validate_with_agy_cli(archive_output)

    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=ROOT, help="FAS repository root")
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Output directory (default: plugins/frontier-engineering in the repository)",
    )
    parser.add_argument("--archive-output", type=Path, help="Optional deterministic .zip archive output path")
    parser.add_argument("--check", action="store_true", help="Verify checked-in directory without writing")
    parser.add_argument(
        "--validate-cli",
        action="store_true",
        help="Validate the plugin (and archive, if requested) with agy plugin validate --strict",
    )
    args = parser.parse_args(argv)
    source_root = args.source_root.resolve()
    output = args.output if args.output is not None else source_root / "plugins" / PLUGIN_NAME
    try:
        summary = build(
            source_root,
            output,
            args.archive_output,
            replace=args.output is None and not args.check,
            check=args.check,
            validate_cli=args.validate_cli,
        )
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError, yaml.YAMLError, subprocess.SubprocessError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
