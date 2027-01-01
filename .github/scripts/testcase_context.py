"""Bounded source snapshots and independent contract harvesting; never execute PR code."""

import ast
import base64
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import PurePosixPath
from typing import Any, NotRequired, TypedDict
from urllib.parse import quote

import requests

MAX_FILES = 20
MAX_FILE_BYTES = 100_000
MAX_SOURCE_CHARS = 60_000
MAX_BASE_FILES = 8
MAX_BASE_CHARS = 30_000
MAX_FETCH_WORKERS = 6
MAX_TREE_BYTES = 1_000_000
MAX_TREE_ENTRIES = 5_000
MAX_TEST_SUBDIRS = 6
DOC_SUFFIXES = (".md", ".rst")
PROFILE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")


class SourceContext(TypedDict):
    files: dict[str, str]
    notes: list[str]
    base_files: NotRequired[dict[str, str]]
    review_blockers: NotRequired[list[dict[str, Any]]]


DEFAULT_PROJECT = {"working_directory": ".", "source_root": ".", "test_root": "tests"}
ALLOWED_PROJECT_KEYS = set(DEFAULT_PROJECT) | {"python_profile"}


class ProjectConfigurationError(ValueError):
    pass


def _valid_repo_sha(repo: str, sha: str) -> bool:
    return bool(re.fullmatch(r"[\w.-]+/[\w.-]+", repo) and re.fullmatch(r"[0-9a-f]{40}", sha))


def get_project_settings(pr_info, headers, deadline):
    """Read only bounded declarative paths/profile at the immutable PR head; never commands."""
    head = pr_info["head"]
    repo = (head.get("repo") or {}).get("full_name", "")
    sha = head["sha"]
    if not _valid_repo_sha(repo, sha):
        raise ProjectConfigurationError("Head repository or immutable SHA unavailable")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Project configuration time budget exhausted")
    url = f"https://api.github.com/repos/{repo}/contents/.gwen.json"
    with requests.get(url, headers=headers, params={"ref": sha}, timeout=min(4, remaining),
                      stream=True, allow_redirects=False) as response:
        if response.status_code == 404:
            return dict(DEFAULT_PROJECT)
        response.raise_for_status()
        if response.status_code != 200:
            raise ProjectConfigurationError("Unexpected project configuration response")
        raw = bytearray()
        for chunk in response.iter_content(4096):
            raw.extend(chunk)
            if len(raw) > 16_384 or time.monotonic() >= deadline:
                raise ProjectConfigurationError("Project configuration exceeds budget")
    try:
        item = json.loads(raw)
        if (item.get("type") != "file" or item.get("encoding") != "base64"
                or item.get("size", 0) > 8192 or item.get("target") or item.get("submodule_git_url")):
            raise ValueError("Expected bounded regular JSON file")
        content = base64.b64decode(item["content"].replace("\n", ""), validate=True)
        if len(content) > 8192:
            raise ValueError("Project configuration too large")
        return validate_project_settings(json.loads(content))
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ProjectConfigurationError("Invalid .gwen.json testcase configuration") from exc


ALLOWED_TOP_LEVEL_CONFIG_KEYS = {"testcase", "auto_review"}


def validate_project_settings(config):
    if not isinstance(config, dict) or set(config) - ALLOWED_TOP_LEVEL_CONFIG_KEYS:
        raise ValueError("Only testcase and auto_review configuration keys are supported")
    # Security boundary: auto_review policy is NEVER read or trusted from PR head SHA here.
    settings = config.get("testcase", {})
    if not isinstance(settings, dict) or set(settings) - ALLOWED_PROJECT_KEYS:
        raise ValueError("Only working_directory, source_root, test_root and python_profile are supported")
    cwd = settings.get("working_directory", ".")
    raw_project = {
        "working_directory": cwd,
        "source_root": settings.get("source_root", cwd),
        "test_root": settings.get("test_root", "tests" if cwd == "." else f"{cwd}/tests"),
    }
    project: dict[str, str] = {}
    for key, path in raw_project.items():
        if (not isinstance(path, str) or not re.fullmatch(r"[A-Za-z0-9_./-]{1,200}", path)
                or (path != "." and not safe_path(path))):
            raise ValueError("Project paths must be safe repository-relative paths")
        project[key] = path
    cwd_str = project["working_directory"]
    for key in ("source_root", "test_root"):
        if cwd_str != "." and project[key] != cwd_str and not project[key].startswith(cwd_str + "/"):
            raise ValueError("Source and test roots must be inside working_directory")
    if project["test_root"] in (".", cwd_str):
        raise ValueError("Use a dedicated test directory")
    if "python_profile" in settings:
        profile = settings["python_profile"]
        if not isinstance(profile, str) or not PROFILE_PATTERN.fullmatch(profile):
            raise ValueError("python_profile must be a safe declarative profile identifier")
        project["python_profile"] = profile
    return project


def safe_path(path: str) -> bool:
    return bool(path and len(path) < 512 and not any(c in path for c in "\\\x00\r\n:")
                and not path.startswith("/")
                and all(part not in ("", ".", "..") for part in path.split("/")))


def get_repo_tree(pr_info, headers, deadline) -> list[str] | None:
    """Fetch bounded recursive blob paths at head SHA in a single RTT; degrade to None."""
    head = pr_info.get("head") or {}
    repo = (head.get("repo") or {}).get("full_name", "")
    sha = head.get("sha", "")
    if not _valid_repo_sha(repo, sha):
        return None
    stop = min(deadline, time.monotonic() + 5)
    remaining = stop - time.monotonic()
    if remaining <= 0:
        return None
    url = f"https://api.github.com/repos/{repo}/git/trees/{sha}"
    try:
        with requests.get(
            url, headers=headers, params={"recursive": "1"},
            timeout=min(4, remaining), stream=True, allow_redirects=False,
        ) as response:
            response.raise_for_status()
            if response.status_code != 200:
                return None
            raw = bytearray()
            for chunk in response.iter_content(16_384):
                raw.extend(chunk)
                if len(raw) > MAX_TREE_BYTES or time.monotonic() >= stop:
                    return None
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("truncated"):
            return None
        tree = data.get("tree")
        if not isinstance(tree, list):
            return None
        paths: list[str] = []
        for entry in tree[:MAX_TREE_ENTRIES]:
            if isinstance(entry, dict) and entry.get("type") == "blob":
                path = entry.get("path", "")
                if isinstance(path, str) and safe_path(path):
                    paths.append(path)
        return paths
    except (requests.RequestException, ValueError, TypeError, TimeoutError):
        return None


def get_gwen_review_blockers(
    repo: str, pr_number: int, head_sha: str, headers: dict[str, str], deadline: float,
) -> list[dict[str, Any]]:
    """Read Gwen BLOCKER inline comments pinned to this exact head SHA as targeting hints."""
    if not _valid_repo_sha(repo, head_sha):
        return []
    remaining = min(deadline - time.monotonic(), 4.0)
    if remaining <= 0:
        return []
    url = f"https://api.github.com/repos/{repo}/pulls/{pr_number}/comments"
    try:
        response = requests.get(
            url, headers=headers, params={"per_page": 50},
            timeout=remaining, allow_redirects=False,
        )
        response.raise_for_status()
        items = response.json()
        if not isinstance(items, list):
            return []
    except (requests.RequestException, ValueError, TypeError):
        return []

    blockers: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for item in reversed(items):
        if not isinstance(item, dict):
            continue
        commit_id = item.get("commit_id") or item.get("original_commit_id")
        if commit_id != head_sha:
            continue
        body = str(item.get("body") or "")
        user = item.get("user") or {}
        is_bot = user.get("type") == "Bot"
        has_blocker_marker = "BLOCKER" in body.upper() or "🔴" in body
        if not (is_bot and has_blocker_marker):
            continue
        path = item.get("path")
        line = item.get("line") or item.get("original_line")
        if not isinstance(path, str) or not safe_path(path) or type(line) is not int or line < 1:
            continue
        key = (path, line)
        if key in seen:
            continue
        seen.add(key)
        # Strip suggestion blocks to keep only the problem description as a hint.
        summary = re.sub(r"```suggestion[\s\S]*?```", "", body).strip()
        blockers.append({
            "path": path,
            "line": line,
            "summary": summary[:300],
            "comment_id": item.get("id"),
        })
        if len(blockers) >= 10:
            break
    blockers.reverse()
    return blockers


def _read_contents(repo: str, sha: str, path: str, headers: dict[str, str], stop: float) -> Any:
    remaining = stop - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Source context time budget exhausted")
    url = f"https://api.github.com/repos/{repo}/contents/{quote(path, safe='/')}"
    with requests.get(
        url, headers=headers, params={"ref": sha},
        timeout=min(4, remaining), stream=True, allow_redirects=False,
    ) as response:
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("Unexpected contents response")
        raw = bytearray()
        for chunk in response.iter_content(16_384):
            raw.extend(chunk)
            if len(raw) > 200_000 or time.monotonic() >= stop:
                raise ValueError("Contents response exceeds budget")
        return json.loads(raw)


def _decode_regular_text(item: Any) -> str:
    if (not isinstance(item, dict) or item.get("type") != "file"
            or item.get("encoding") != "base64" or item.get("size", 0) > MAX_FILE_BYTES
            or item.get("submodule_git_url") or item.get("target")):
        raise ValueError("Not a bounded regular text file")
    raw = base64.b64decode(item["content"].replace("\n", ""), validate=True)
    if len(raw) > MAX_FILE_BYTES or b"\x00" in raw:
        raise ValueError("Binary or oversized source")
    return raw.decode("utf-8-sig")


def _extract_direct_imports(
    path: str, content: str, changed_lines: set[int], project: dict[str, str],
) -> list[str]:
    """Return bounded direct local Python import paths referenced by changed symbols."""
    try:
        tree = ast.parse(content)
    except (SyntaxError, ValueError, RecursionError):
        return []
    targets: list[ast.AST] = [
        node for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(node.lineno <= line <= (node.end_lineno or node.lineno) for line in changed_lines)
    ]
    used_names = {
        child.id for node in (targets or [tree])
        for child in ast.walk(node) if isinstance(child, ast.Name)
    }
    imports = [
        node for node in tree.body
        if isinstance(node, (ast.Import, ast.ImportFrom))
        and any((alias.asname or alias.name.split(".")[0]) in used_names for alias in node.names)
    ]
    dependencies: list[str] = []
    for item in imports[:4]:
        if isinstance(item, ast.ImportFrom):
            modules = [item.module or ""]
            sub_aliases = [alias.name for alias in item.names if alias.name != "*"][:2]
        else:
            modules = [alias.name for alias in item.names]
            sub_aliases = []
        for module in modules[:2]:
            if not module or module.split(".")[0] in sys.stdlib_module_names | {"pytest", "django", "requests"}:
                continue
            level = item.level if isinstance(item, ast.ImportFrom) else 0
            parent = PurePosixPath(path).parent if level else PurePosixPath(project["source_root"])
            for _ in range(max(0, level - 1)):
                parent = parent.parent
            dependency = str(parent / (module.replace(".", "/") + ".py"))
            if safe_path(dependency):
                dependencies.append(dependency)
            # Also handle `from pkg import submod` where `submod` is a sibling module file.
            for sub in sub_aliases:
                sub_dep = str(parent / module.replace(".", "/") / (sub + ".py"))
                if safe_path(sub_dep) and sub_dep != dependency:
                    dependencies.append(sub_dep)
    return dependencies


def _discover_tests_from_tree(
    tree_paths: list[str], test_root: str, stems: set[str],
) -> tuple[list[str], set[str]]:
    prefix = test_root.rstrip("/") + "/"
    discovered: list[str] = []
    discovered_stems: set[str] = set()
    conftests: list[str] = []
    for path in tree_paths:
        if not path.startswith(prefix):
            continue
        name = PurePosixPath(path).name
        if name == "conftest.py":
            conftests.append(path)
            continue
        for stem in stems:
            if name in (f"test_{stem}.py", f"{stem}_test.py"):
                discovered.append(path)
                discovered_stems.add(stem)
                break
    # Prefer shallowest conftest.py files first (capped at 4).
    conftests.sort(key=lambda item: (item.count("/"), item))
    return discovered + conftests[:4], discovered_stems


def _discover_tests_via_contents(
    repo: str, sha: str, test_root: str, stems: set[str], headers: dict[str, str], stop: float,
) -> tuple[list[str], set[str]]:
    discovered: list[str] = []
    discovered_stems: set[str] = set()
    conftests: list[str] = []
    subdirs: list[str] = []

    def scan_listing(listing: Any, collect_dirs: bool) -> None:
        if not isinstance(listing, list):
            return
        for item in listing[:30]:
            if not isinstance(item, dict):
                continue
            name = item.get("name", "")
            item_type = item.get("type")
            item_path = item.get("path", "")
            if item_type == "file" and isinstance(item_path, str) and safe_path(item_path):
                if name == "conftest.py":
                    conftests.append(item_path)
                    continue
                for stem in stems:
                    if name in (f"test_{stem}.py", f"{stem}_test.py"):
                        discovered.append(item_path)
                        discovered_stems.add(stem)
                        break
            elif (collect_dirs and item_type == "dir" and isinstance(item_path, str)
                  and safe_path(item_path) and not name.startswith((".", "__"))):
                subdirs.append(item_path)

    listing = _read_contents(repo, sha, test_root, headers, stop)
    scan_listing(listing, collect_dirs=True)

    if subdirs and stems and time.monotonic() < stop:
        target_dirs = subdirs[:MAX_TEST_SUBDIRS]

        def fetch_dir(dir_path: str) -> Any:
            try:
                return _read_contents(repo, sha, dir_path, headers, stop)
            except (requests.RequestException, ValueError, TimeoutError):
                return None

        if len(target_dirs) > 1:
            with ThreadPoolExecutor(max_workers=min(MAX_FETCH_WORKERS, len(target_dirs))) as pool:
                sub_listings = list(pool.map(fetch_dir, target_dirs))
        else:
            sub_listings = [fetch_dir(target_dirs[0])]
        for sub_listing in sub_listings:
            scan_listing(sub_listing, collect_dirs=False)

    return discovered + conftests[:4], discovered_stems


def _fetch_batch(
    repo: str, sha: str, paths: list[str], headers: dict[str, str], stop: float, parallel: bool,
) -> list[tuple[str, str | None, str | None]]:
    """Fetch bounded regular text files in parallel while preserving input order."""
    if not paths:
        return []

    def fetch_one(path: str) -> tuple[str, str | None, str | None]:
        try:
            item = _read_contents(repo, sha, path, headers, stop)
            return path, _decode_regular_text(item), None
        except (requests.RequestException, ValueError, KeyError, UnicodeError, TimeoutError) as exc:
            return path, None, str(exc)

    if parallel and len(paths) > 1:
        with ThreadPoolExecutor(max_workers=min(MAX_FETCH_WORKERS, len(paths))) as pool:
            return list(pool.map(fetch_one, paths))
    return [fetch_one(path) for path in paths]


def get_source_context(
    pr_info,
    files,
    headers,
    deadline,
    project=None,
    *,
    tree_paths: list[str] | None = None,
    use_git_tree: bool = False,
    include_base: bool = False,
    repo: str | None = None,
    pr_number: int | None = None,
) -> SourceContext:
    project = project or DEFAULT_PROJECT
    head = pr_info["head"]
    head_repo = (head.get("repo") or {}).get("full_name", "")
    sha = head["sha"]
    result: SourceContext = {"files": {}, "notes": []}
    if not _valid_repo_sha(head_repo, sha):
        result["notes"].append("Head repository or immutable SHA unavailable")
        return result
    stop = min(deadline, time.monotonic() + 25)

    # Fetch recursive Git Tree and Gwen BLOCKER comments in parallel when enabled.
    if (use_git_tree and tree_paths is None) or (repo and pr_number):
        with ThreadPoolExecutor(max_workers=2) as pool:
            tree_future = (
                pool.submit(get_repo_tree, pr_info, headers, stop)
                if use_git_tree and tree_paths is None
                else None
            )
            blockers_future = (
                pool.submit(get_gwen_review_blockers, repo, pr_number, sha, headers, stop)
                if repo and pr_number
                else None
            )
            if tree_future is not None:
                tree_paths = tree_future.result()
            if blockers_future is not None:
                blockers = blockers_future.result()
                if blockers:
                    result["review_blockers"] = blockers

    changed_py = [
        f["filename"] for f in files
        if f.get("filename", "").endswith(".py") and f.get("status") != "removed"
    ]
    changed_docs = [
        f["filename"] for f in files
        if f.get("filename", "").lower().endswith(DOC_SUFFIXES) and f.get("status") != "removed"
    ][:3]
    stems = {PurePosixPath(path).stem for path in changed_py}
    discovered_test_stems: set[str] = set()
    discovered_tests: list[str] = []

    if tree_paths is not None:
        discovered_tests, discovered_test_stems = _discover_tests_from_tree(
            tree_paths, project["test_root"], stems,
        )
    else:
        try:
            discovered_tests, discovered_test_stems = _discover_tests_via_contents(
                head_repo, sha, project["test_root"], stems, headers, stop,
            )
        except (requests.RequestException, ValueError, TimeoutError):
            result["notes"].append(f"{project['test_root']}/ listing unavailable; test conventions may be incomplete")

    description = (pr_info.get("body") or "")[:12_000]
    referenced_docs = [
        match[1] for match in re.finditer(r"`([\w./-]+\.(?:md|rst))`", description)
        if safe_path(match[1])
    ][:3]

    wave1 = list(dict.fromkeys(changed_py + discovered_tests + changed_docs + referenced_docs))
    speculative_tests: list[str] = []
    for path in wave1:
        if path.endswith(".py") and not PurePosixPath(path).name.startswith("test_"):
            stem = PurePosixPath(path).stem
            if stem not in discovered_test_stems:
                speculative_tests.append(str(PurePosixPath(path).with_name(f"test_{stem}.py")))
    speculative_set = set(speculative_tests)

    used = 0
    seen: set[str] = set()
    counted_attempts = 0
    max_attempts = MAX_FILES * 2
    truncated = False
    changed_map = {
        file.get("filename"): set(file.get("testcase_lines", []))
        for file in files if file.get("filename")
    }
    direct_imports: list[str] = []

    def process_wave(candidates: list[str], *, is_speculative_wave: bool) -> None:
        nonlocal used, counted_attempts, truncated
        if truncated:
            return
        pending: list[str] = []
        remaining_slots = max(0, MAX_FILES - counted_attempts)
        if remaining_slots == 0:
            truncated = True
            return
        for path in candidates:
            if path in seen or not safe_path(path):
                continue
            if len(seen) + len(pending) >= max_attempts:
                truncated = True
                break
            if not is_speculative_wave and len(pending) >= remaining_slots:
                truncated = True
                break
            pending.append(path)
        if not pending:
            return
        if time.monotonic() >= stop or used >= MAX_SOURCE_CHARS:
            truncated = True
            return
        for path in pending:
            seen.add(path)
        # Keep sequential fetch when only 1 slot remains to avoid overshooting strict caps.
        use_parallel = len(pending) > 1 and remaining_slots > 1
        fetched = _fetch_batch(head_repo, sha, pending, headers, stop, parallel=use_parallel)
        for path, content, error in fetched:
            if counted_attempts >= MAX_FILES or used >= MAX_SOURCE_CHARS or time.monotonic() >= stop:
                truncated = True
                break
            is_speculative = is_speculative_wave or path in speculative_set
            if content is None:
                if not is_speculative:
                    counted_attempts += 1
                    result["notes"].append(f"Source unavailable: {path}")
                continue
            if len(content) > MAX_SOURCE_CHARS - used:
                result["notes"].append(f"Skipped oversized context: {path}")
                if not is_speculative:
                    counted_attempts += 1
                continue
            result["files"][path] = content
            used += len(content)
            counted_attempts += 1
            if path.endswith(".py") and path in changed_map:
                deps = _extract_direct_imports(path, content, changed_map[path], project)
                for dep in deps:
                    if tree_paths is None or dep in tree_paths:
                        direct_imports.append(dep)

    process_wave(wave1, is_speculative_wave=False)
    if direct_imports:
        process_wave(list(dict.fromkeys(direct_imports)), is_speculative_wave=False)
    if speculative_tests:
        process_wave(list(dict.fromkeys(speculative_tests)), is_speculative_wave=True)

    if truncated:
        result["notes"].append("Source context truncated by file, size or time limit")

    if include_base:
        base = pr_info.get("base") or {}
        base_repo = (base.get("repo") or {}).get("full_name", "") or head_repo
        base_sha = base.get("sha", "")
        base_stop = min(stop, time.monotonic() + 6)
        if _valid_repo_sha(base_repo, base_sha) and base_sha != sha and time.monotonic() < base_stop:
            # Fetch base snapshots of modified Python files and existing tests for independent contracts.
            base_targets: list[str] = []
            modified_py = {
                f["filename"] for f in files
                if f.get("filename", "").endswith(".py") and f.get("status") == "modified"
            }
            for path in discovered_tests:
                if path in result["files"] and path not in base_targets:
                    base_targets.append(path)
            for path in changed_py:
                if path in modified_py and path in result["files"] and path not in base_targets:
                    base_targets.append(path)
            base_targets = base_targets[:MAX_BASE_FILES]
            if base_targets:
                base_files: dict[str, str] = {}
                base_used = 0
                for path, content, _ in _fetch_batch(
                    base_repo, base_sha, base_targets, headers, base_stop, parallel=True,
                ):
                    if content is not None and base_used + len(content) <= MAX_BASE_CHARS:
                        base_files[path] = content
                        base_used += len(content)
                if base_files:
                    result["base_files"] = base_files

    return result
