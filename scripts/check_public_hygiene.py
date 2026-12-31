#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Public repository hygiene, JSON validity, and dashboard JS syntax checker.

Pure Python standard library only. Intended for both local pre-commit checks
and GitHub Actions CI before building/publishing container images.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path

DEFAULT_JSON_FILES = (
    "app/native_modalities.json",
    "docs/upstream-baseline.json",
)
DEFAULT_DASHBOARD_HTML = "app/dashboard.html"

SKIP_PREFIXES = (
    "app/bin/",
)

SKIP_EXTENSIONS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico",
    ".pdf", ".zip", ".gz", ".tar", ".tgz", ".7z", ".xz",
    ".exe", ".dll", ".so", ".dylib", ".bin", ".pyc", ".pyo",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".mp4", ".webm", ".mp3", ".wav", ".ogg",
    ".db", ".sqlite", ".sqlite3",
})

JS_SCRIPT_TYPES = frozenset({
    "",
    "text/javascript",
    "application/javascript",
    "application/ecmascript",
    "text/ecmascript",
    "module",
})

# Patterns are assembled dynamically where needed so this script can be scanned
# by itself without false positives or committing raw private strings.
_WIN_PLACEHOLDERS = "me|admin|user|username|example|placeholder|demo|test"
_UID_PREFIXES = (
    "0c9f" + "641f",
    "e718" + "a967",
    "fa7f" + "8364",
)

FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "local_windows_user_path",
        re.compile(
            r"(?i)[A-Z]:[/\\]{1,2}Users[/\\]{1,2}"
            r"(?!(?:" + _WIN_PLACEHOLDERS + r")(?:[/\\]|$|\b))"
            r"[A-Za-z0-9._-]+"
        ),
    ),
    (
        "local_posix_user_path",
        re.compile(r"(?i)/(?:Users|home)/" + "24" + r"126\b"),
    ),
    (
        "private_unraid_host",
        re.compile(r"(?i)\bunraid" + r"\.local\b"),
    ),
    (
        "private_ssh_config_alias",
        re.compile(r"(?i)ssh-" + r"config-" + r"unraid"),
    ),
    (
        "private_unraid_appdata_path",
        re.compile(r"(?i)/mnt/" + r"user/" + r"appdata"),
    ),
    (
        "real_uid_prefix",
        re.compile(r"(?i)\b(?:" + "|".join(_UID_PREFIXES) + r")"),
    ),
    (
        "personal_gmail_address",
        re.compile(r"(?i)\b[A-Za-z0-9._%+-]+@" + r"gmail\.com\b"),
    ),
    (
        "real_webui_api_key",
        re.compile(r"(?<![A-Za-z0-9_-])webui-[A-Za-z0-9_-]{18,}(?![A-Za-z0-9_-])"),
    ),
)


class _InlineScriptExtractor(HTMLParser):
    """Extract inline JavaScript <script> blocks with 1-based starting line numbers."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._in_script = False
        self._start_line = 0
        self._chunks: list[str] = []
        self.blocks: list[tuple[int, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "script":
            return
        attr_map = {k.lower(): (v or "").strip() for k, v in attrs}
        if "src" in attr_map:
            return
        script_type = attr_map.get("type", "").split(";", 1)[0].strip().lower()
        if script_type not in JS_SCRIPT_TYPES:
            return
        self._in_script = True
        self._start_line = self.getpos()[0]
        self._chunks = []

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self._chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._in_script:
            self.blocks.append((self._start_line, "".join(self._chunks)))
            self._in_script = False
            self._chunks = []


def extract_inline_scripts(html_text: str) -> list[tuple[int, str]]:
    parser = _InlineScriptExtractor()
    parser.feed(html_text)
    parser.close()
    return parser.blocks


def check_json_files(
    root: Path,
    rel_paths: tuple[str, ...] = DEFAULT_JSON_FILES,
) -> list[str]:
    errors: list[str] = []
    for rel in rel_paths:
        target = root / rel
        if not target.is_file():
            errors.append(f"JSON missing: {rel}")
            continue
        try:
            raw = target.read_text(encoding="utf-8")
            parsed = json.loads(raw)
        except Exception as exc:
            errors.append(f"JSON invalid ({rel}): {exc}")
            continue
        if not isinstance(parsed, dict):
            errors.append(f"JSON top-level must be an object: {rel}")
    return errors


def _can_exec_node(candidate: str) -> bool:
    try:
        proc = subprocess.run(
            [candidate, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
        return proc.returncode == 0
    except OSError:
        return False
    except subprocess.SubprocessError:
        return False


def find_working_node() -> str | None:
    seen: set[str] = set()
    candidates: list[str] = []

    primary = shutil.which("node")
    if primary:
        candidates.append(primary)

    path_env = os.environ.get("PATH", "")
    names = ("node.exe", "node") if os.name == "nt" else ("node",)
    for directory in path_env.split(os.pathsep):
        if not directory:
            continue
        for name in names:
            full = os.path.join(directory, name)
            if os.path.isfile(full):
                candidates.append(full)

    for cand in candidates:
        norm = os.path.normcase(os.path.abspath(cand))
        if norm in seen:
            continue
        seen.add(norm)
        if _can_exec_node(cand):
            return cand
    return None


def check_dashboard_scripts(
    root: Path,
    rel_path: str = DEFAULT_DASHBOARD_HTML,
    allow_no_node: bool = False,
    node_bin: str | None = None,
) -> tuple[list[str], int, bool]:
    errors: list[str] = []
    target = root / rel_path
    if not target.is_file():
        return [f"Dashboard HTML missing: {rel_path}"], 0, False

    html_text = target.read_text(encoding="utf-8")
    blocks = extract_inline_scripts(html_text)
    if not blocks:
        return [f"No inline <script> blocks found in {rel_path}"], 0, False

    resolved_node = node_bin if node_bin is not None else find_working_node()
    if not resolved_node:
        if allow_no_node:
            return [], len(blocks), True
        return [
            "Node.js executable not found or not runnable "
            "(install Node.js or pass --allow-no-node to skip JS check)"
        ], len(blocks), False

    for idx, (start_line, code) in enumerate(blocks, 1):
        if not code.strip():
            continue
        try:
            proc = subprocess.run(
                [resolved_node, "--check", "-"],
                input=code,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(
                f"{rel_path} <script> #{idx} (line {start_line}): failed to invoke node: {exc}"
            )
            continue
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            summary = " | ".join(detail[:4]) if detail else f"exit code {proc.returncode}"
            errors.append(
                f"{rel_path} <script> #{idx} (line {start_line}): JS syntax error: {summary}"
            )
    return errors, len(blocks), False


def list_tracked_files(root: Path) -> list[str]:
    proc = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z"],
        capture_output=True,
        check=True,
    )
    raw = proc.stdout.decode("utf-8", errors="surrogateescape")
    return [entry for entry in raw.split("\0") if entry]


def is_skipped_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    for prefix in SKIP_PREFIXES:
        if norm.startswith(prefix):
            return True
    ext = os.path.splitext(norm)[1].lower()
    return ext in SKIP_EXTENSIONS


def scan_text_for_violations(rel_path: str, text: str) -> list[str]:
    violations: list[str] = []
    for line_no, line in enumerate(text.splitlines(), 1):
        for rule_name, pattern in FORBIDDEN_PATTERNS:
            if pattern.search(line):
                violations.append(
                    f"{rel_path}:{line_no}: forbidden private pattern [{rule_name}]"
                )
    return violations


def check_tracked_files(root: Path) -> tuple[list[str], int]:
    try:
        tracked = list_tracked_files(root)
    except Exception as exc:
        return [f"Failed to list git-tracked files: {exc}"], 0

    violations: list[str] = []
    scanned = 0
    for rel in tracked:
        if is_skipped_path(rel):
            continue
        path = root / rel
        if not path.is_file():
            continue
        try:
            raw = path.read_bytes()
        except OSError as exc:
            violations.append(f"Unable to read tracked file {rel}: {exc}")
            continue
        if b"\x00" in raw:
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        scanned += 1
        violations.extend(scan_text_for_violations(rel, text))
    return violations, scanned


def run_checks(
    root: Path,
    allow_no_node: bool = False,
    verbose: bool = False,
) -> int:
    all_errors: list[str] = []

    json_errors = check_json_files(root)
    all_errors.extend(json_errors)
    if verbose or not json_errors:
        status = "OK" if not json_errors else f"FAIL ({len(json_errors)})"
        print(f"[hygiene] JSON files ({len(DEFAULT_JSON_FILES)}): {status}")

    js_errors, script_count, js_skipped = check_dashboard_scripts(
        root,
        allow_no_node=allow_no_node,
    )
    all_errors.extend(js_errors)
    if js_skipped:
        print(
            f"[hygiene] Dashboard JS ({script_count} blocks): SKIPPED "
            "(--allow-no-node, node unavailable)"
        )
    else:
        status = "OK" if not js_errors else f"FAIL ({len(js_errors)})"
        print(f"[hygiene] Dashboard JS ({script_count} blocks): {status}")

    leak_errors, scanned_count = check_tracked_files(root)
    all_errors.extend(leak_errors)
    status = "OK" if not leak_errors else f"FAIL ({len(leak_errors)})"
    print(f"[hygiene] Tracked text scan ({scanned_count} files): {status}")

    if all_errors:
        for err in all_errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    default_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(
        description="Validate JSON configs, dashboard inline JS syntax, and public repo hygiene."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=default_root,
        help="Repository root directory (defaults to parent of scripts/).",
    )
    parser.add_argument(
        "--allow-no-node",
        action="store_true",
        help="Gracefully skip node --check - if Node.js is not installed.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Print verbose status output.",
    )
    args = parser.parse_args(argv)
    return run_checks(
        root=args.root.resolve(),
        allow_no_node=args.allow_no_node,
        verbose=args.verbose,
    )


if __name__ == "__main__":
    raise SystemExit(main())
