#!/usr/bin/env python3
"""
vault_diff.py - Diff the file structure and contents of two or more Obsidian vaults.

Fast by design:
  - Walks each vault once, collecting relative paths + sizes + mtimes.
  - Only hashes files whose size differs from... well, we hash everything needed
    for correctness, but we skip full-content line diffs unless a file's hash
    actually differs (cheap SHA-256 check first, expensive difflib second).
  - Binary files are flagged as "differs (binary)" without attempting a text diff.

Usage:
  python3 vault_diff.py /path/to/VaultA /path/to/VaultB [more vaults...]

Options:
  --ignore PATTERN      Glob pattern to exclude (repeatable). Defaults include
                         .obsidian, .trash, .git, .DS_Store
  --ext .md,.canvas      Comma-separated list of extensions to content-diff
                         (default: all text files are attempted; binaries auto-skip)
  --show-diff            Print unified diffs for changed files (can be long)
  --max-diff-lines N     Truncate printed diffs to N lines per file (default 40)
  --output report.md     Write a Markdown report to this path instead of/along
                         with stdout
  --quiet                Only print the summary counts, not per-file lists

Examples:
  python3 vault_diff.py ~/VaultWork ~/VaultBackup
  python3 vault_diff.py ~/VaultA ~/VaultB --show-diff --output diff_report.md
  python3 vault_diff.py ~/VaultA ~/VaultB ~/VaultC --ignore "*.png" --ignore "Attachments/*"
"""

import argparse
import difflib
import fnmatch
import hashlib
import os
import sys
from dataclasses import dataclass, field

DEFAULT_IGNORES = [".obsidian*", ".trash*", ".git*", ".DS_Store", "*.tmp"]


@dataclass
class FileInfo:
    rel_path: str
    abs_path: str
    size: int
    mtime: float


@dataclass
class VaultIndex:
    root: str
    files: dict = field(default_factory=dict)  # rel_path -> FileInfo


def should_ignore(rel_path: str, ignore_patterns) -> bool:
    parts = rel_path.replace("\\", "/").split("/")
    for pat in ignore_patterns:
        if fnmatch.fnmatch(rel_path, pat):
            return True
        for p in parts:
            if fnmatch.fnmatch(p, pat):
                return True
    return False


def index_vault(root: str, ignore_patterns) -> VaultIndex:
    idx = VaultIndex(root=root)
    for dirpath, dirnames, filenames in os.walk(root):
        # prune ignored directories in-place for efficiency
        dirnames[:] = [
            d for d in dirnames
            if not should_ignore(os.path.relpath(os.path.join(dirpath, d), root), ignore_patterns)
        ]
        for fname in filenames:
            abs_path = os.path.join(dirpath, fname)
            rel_path = os.path.relpath(abs_path, root).replace("\\", "/")
            if should_ignore(rel_path, ignore_patterns):
                continue
            try:
                st = os.stat(abs_path)
            except OSError:
                continue
            idx.files[rel_path] = FileInfo(rel_path, abs_path, st.st_size, st.st_mtime)
    return idx


def sha256_of(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def is_probably_text(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            chunk = f.read(8192)
        if b"\x00" in chunk:
            return False
        chunk.decode("utf-8")
        return True
    except (UnicodeDecodeError, OSError):
        return False


def read_lines(path: str):
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.readlines()


def diff_pair(vault_a: VaultIndex, vault_b: VaultIndex, args):
    a_files = set(vault_a.files)
    b_files = set(vault_b.files)

    only_in_a = sorted(a_files - b_files)
    only_in_b = sorted(b_files - a_files)
    in_both = sorted(a_files & b_files)

    identical = []
    changed = []

    for rel in in_both:
        fa = vault_a.files[rel]
        fb = vault_b.files[rel]
        # quick path: same size doesn't guarantee same content, so hash both
        try:
            ha = sha256_of(fa.abs_path)
            hb = sha256_of(fb.abs_path)
        except OSError as e:
            changed.append((rel, f"error reading file: {e}"))
            continue
        if ha == hb:
            identical.append(rel)
        else:
            changed.append((rel, None))

    return {
        "only_in_a": only_in_a,
        "only_in_b": only_in_b,
        "identical": identical,
        "changed": changed,
    }


def format_diff_text(rel, path_a, path_b, max_lines):
    if not (is_probably_text(path_a) and is_probably_text(path_b)):
        return "  (binary or non-text file — content differs, no diff shown)\n"
    lines_a = read_lines(path_a)
    lines_b = read_lines(path_b)
    diff = list(difflib.unified_diff(lines_a, lines_b, fromfile="A/" + rel, tofile="B/" + rel, lineterm=""))
    if not diff:
        return "  (hash differs but no line-level diff detected — check trailing whitespace/encoding)\n"
    truncated = diff[:max_lines]
    out = "\n".join(truncated)
    if len(diff) > max_lines:
        out += f"\n  ... ({len(diff) - max_lines} more diff lines truncated)"
    return out


def report_pair(name_a, vault_a, name_b, vault_b, result, args, out):
    def w(line=""):
        out.append(line)

    w(f"## {name_a}  vs  {name_b}")
    w()
    w(f"- Only in **{name_a}**: {len(result['only_in_a'])}")
    w(f"- Only in **{name_b}**: {len(result['only_in_b'])}")
    w(f"- Identical in both: {len(result['identical'])}")
    w(f"- Present in both but **different content**: {len(result['changed'])}")
    w()

    if args.quiet:
        return

    if result["only_in_a"]:
        w(f"### Files only in {name_a}")
        for f in result["only_in_a"]:
            w(f"- `{f}`")
        w()

    if result["only_in_b"]:
        w(f"### Files only in {name_b}")
        for f in result["only_in_b"]:
            w(f"- `{f}`")
        w()

    if result["changed"]:
        w(f"### Files with different content")
        for rel, err in result["changed"]:
            if err:
                w(f"- `{rel}` — {err}")
                continue
            w(f"- `{rel}`")
            if args.show_diff:
                path_a = vault_a.files[rel].abs_path
                path_b = vault_b.files[rel].abs_path
                diff_text = format_diff_text(rel, path_a, path_b, args.max_diff_lines)
                w("```diff")
                w(diff_text)
                w("```")
        w()


def main():
    parser = argparse.ArgumentParser(description="Diff file structure and contents of two or more Obsidian vaults.")
    parser.add_argument("vaults", nargs="+", help="Paths to two or more vault directories")
    parser.add_argument("--ignore", action="append", default=[], help="Glob pattern to ignore (repeatable)")
    parser.add_argument("--show-diff", action="store_true", help="Print unified diffs for changed text files")
    parser.add_argument("--max-diff-lines", type=int, default=40, help="Max diff lines to print per file")
    parser.add_argument("--output", type=str, default=None, help="Write Markdown report to this file")
    parser.add_argument("--quiet", action="store_true", help="Only print summary counts")
    args = parser.parse_args()

    if len(args.vaults) < 2:
        print("Error: provide at least two vault paths to compare.", file=sys.stderr)
        sys.exit(1)

    for v in args.vaults:
        if not os.path.isdir(v):
            print(f"Error: not a directory: {v}", file=sys.stderr)
            sys.exit(1)

    ignore_patterns = DEFAULT_IGNORES + args.ignore

    print("Indexing vaults...", file=sys.stderr)
    indices = []
    names = []
    for v in args.vaults:
        name = os.path.basename(os.path.normpath(v)) or v
        names.append(name)
        idx = index_vault(v, ignore_patterns)
        indices.append(idx)
        print(f"  {name}: {len(idx.files)} files", file=sys.stderr)

    out_lines = []
    out_lines.append(f"# Obsidian Vault Diff Report")
    out_lines.append("")

    # Compare consecutively: A vs B, B vs C, ... plus a full pairwise matrix if >2
    n = len(indices)
    pairs = [(i, j) for i in range(n) for j in range(i + 1, n)]

    for i, j in pairs:
        print(f"Comparing {names[i]} vs {names[j]}...", file=sys.stderr)
        result = diff_pair(indices[i], indices[j], args)
        report_pair(names[i], indices[i], names[j], indices[j], result, args, out_lines)

    report_text = "\n".join(out_lines)

    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(report_text)
        print(f"\nReport written to {args.output}")
    else:
        print()
        print(report_text)


if __name__ == "__main__":
    main()
