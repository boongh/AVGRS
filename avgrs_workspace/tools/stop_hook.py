"""Stop hook enforcing source size, AST, Ruff and CPU smoke checks with bounded retries."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

_TOOLS_PARENT = Path(__file__).resolve().parent.parent
if str(_TOOLS_PARENT) not in sys.path:
    sys.path.insert(0, str(_TOOLS_PARENT))

from tools._common import (
    load_config,
    resolve_path,
    resolve_python_tool,
    resolve_workspace_root,
    utc_now_iso,
)
from tools._hook_context import is_native_payload, resolve_worker
from tools.db_cli import increment_attempt, set_status

FORBIDDEN_IMPORT_ROOTS = {
    "os",
    "sys",
    "subprocess",
    "socket",
    "shutil",
    "pathlib",
    "importlib",
    "ctypes",
    "pickle",
    "builtins",
    "marshal",
    "multiprocessing",
    "urllib",
    "http",
    "requests",
    "pty",
    "fcntl",
    "tempfile",
    "glob",
    "io",
    "codecs",
    "asyncio",
    "threading",
    "concurrent",
    "socketserver",
    "xmlrpc",
    "ftplib",
    "smtplib",
    "poplib",
    "imaplib",
    "telnetlib",
    "ssl",
    "webbrowser",
    "zipfile",
    "tarfile",
    "gzip",
    "bz2",
    "lzma",
    "sqlite3",
    "inspect",
    "runpy",
    "pkgutil",
    "platform",
    "signal",
    "resource",
    "mmap",
    "termios",
    "tty",
    "grp",
    "pwd",
    "code",
    "codeop",
    "dis",
    "linecache",
    "traceback",
    "tokenize",
    "ast",
    "types",
    "gc",
    "weakref",
    "venv",
    "ensurepip",
    "pip",
    "setuptools",
    "distutils",
    "sysconfig",
    "site",
    "selectors",
    "select",
    "shelve",
    "dbm",
    "csv",
    "configparser",
    "logging",
    "atexit",
    "faulthandler",
    "tracemalloc",
    "pdb",
    "cProfile",
    "profile",
    "timeit",
    "urllib3",
    "aiohttp",
    "httpx",
}

ALLOWED_IMPORT_ROOTS = {
    "__future__",
    "abc",
    "array",
    "bisect",
    "collections",
    "copy",
    "dataclasses",
    "einops",
    "enum",
    "functools",
    "heapq",
    "itertools",
    "json",
    "math",
    "numbers",
    "numpy",
    "random",
    "re",
    "src",
    "statistics",
    "string",
    "time",
    "torch",
    "torchvision",
    "typing",
    "warnings",
}

FORBIDDEN_NAMES = {
    "open",
    "eval",
    "exec",
    "__import__",
    "compile",
    "getattr",
    "setattr",
    "delattr",
    "globals",
    "locals",
    "vars",
    "breakpoint",
}

FORBIDDEN_DUNDER_ATTRS = {
    "__subclasses__",
    "__globals__",
    "__code__",
    "__closure__",
    "__builtins__",
    "__import__",
    "__dict__",
    "__class__",
    "__bases__",
    "__mro__",
    "__setattr__",
    "__getattribute__",
    "__delattr__",
    "__loader__",
    "__spec__",
}

FORBIDDEN_REEXPORT_ATTRS = {
    "os",
    "_os",
    "sys",
    "builtins",
    "importlib",
    "subprocess",
    "socket",
    "shutil",
    "pathlib",
    "inspect",
    "hub",
    "codecs",
}

FORBIDDEN_TORCH_IO_ATTRS = {
    "load",
    "save",
}

FORBIDDEN_NUMPY_IO_ATTRS = {
    "fromfile",
    "save",
    "savez",
    "savez_compressed",
    "load",
    "loadtxt",
    "savetxt",
    "genfromtxt",
    "memmap",
}


def _within_dir(real_path: str, real_dir: str) -> bool:
    prefix = real_dir.rstrip(os.sep) + os.sep
    return real_path.startswith(prefix)


def _root_name(node: ast.AST) -> str | None:
    cur = node
    while True:
        if isinstance(cur, (ast.Attribute, ast.Subscript, ast.NamedExpr)):
            cur = cur.value
        else:
            break
    if isinstance(cur, ast.Name):
        return cur.id
    return None


def _iter_assign_targets(target: ast.AST) -> list[ast.AST]:
    if isinstance(target, (ast.Tuple, ast.List)):
        leaves: list[ast.AST] = []
        for elt in target.elts:
            leaves.extend(_iter_assign_targets(elt))
        return leaves
    if isinstance(target, ast.Starred):
        return _iter_assign_targets(target.value)
    return [target]


def _is_torch_ref(node: ast.AST | None, aliases: set[str]) -> bool:
    if node is None:
        return False
    if isinstance(node, ast.Name):
        return node.id in aliases
    if isinstance(node, (ast.Attribute, ast.Subscript)):
        return _root_name(node) in aliases
    if isinstance(node, ast.NamedExpr):
        return _is_torch_ref(node.value, aliases)
    if isinstance(node, (ast.Tuple, ast.List)):
        return any(_is_torch_ref(elt, aliases) for elt in node.elts)
    return False


def _bind_torch_target(target: ast.AST, value: ast.AST | None, aliases: set[str]) -> bool:
    changed = False
    if isinstance(target, ast.Name):
        if _is_torch_ref(value, aliases) and target.id not in aliases:
            aliases.add(target.id)
            changed = True
        return changed
    if isinstance(target, (ast.Tuple, ast.List)):
        if (
            isinstance(value, (ast.Tuple, ast.List))
            and len(target.elts) == len(value.elts)
            and not any(isinstance(e, ast.Starred) for e in target.elts + value.elts)
        ):
            for t_elt, v_elt in zip(target.elts, value.elts, strict=True):
                if _bind_torch_target(t_elt, v_elt, aliases):
                    changed = True
        elif _is_torch_ref(value, aliases):
            for leaf in _iter_assign_targets(target):
                if isinstance(leaf, ast.Name) and leaf.id not in aliases:
                    aliases.add(leaf.id)
                    changed = True
    return changed


def _collect_module_aliases(
    tree: ast.AST,
    root_module: str,
    initial: set[str],
) -> set[str]:
    aliases: set[str] = set(initial)
    nodes = list(ast.walk(tree))
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == root_module or alias.name.startswith(f"{root_module}."):
                    aliases.add(alias.asname or alias.name.split(".")[0])
        elif (
            isinstance(node, ast.ImportFrom)
            and node.module
            and (node.module == root_module or node.module.startswith(f"{root_module}."))
        ):
            for alias in node.names:
                if alias.name != "*":
                    aliases.add(alias.asname or alias.name)

    changed = True
    while changed:
        changed = False
        for node in nodes:
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if _bind_torch_target(tgt, node.value, aliases):
                        changed = True
            elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)):
                if _bind_torch_target(node.target, node.value, aliases):
                    changed = True
            elif isinstance(node, ast.For):
                if (
                    isinstance(node.target, ast.Name)
                    and isinstance(node.iter, (ast.Tuple, ast.List, ast.Set))
                    and any(_is_torch_ref(elt, aliases) for elt in node.iter.elts)
                    and node.target.id not in aliases
                ):
                    aliases.add(node.target.id)
                    changed = True
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                pos_args = list(node.args.posonlyargs) + list(node.args.args)
                defaults = list(node.args.defaults)
                for arg, default in zip(
                    pos_args[len(pos_args) - len(defaults) :], defaults, strict=True
                ):
                    if _is_torch_ref(default, aliases) and arg.arg not in aliases:
                        aliases.add(arg.arg)
                        changed = True
                for arg, default in zip(
                    node.args.kwonlyargs, node.args.kw_defaults, strict=True
                ):
                    if _is_torch_ref(default, aliases) and arg.arg not in aliases:
                        aliases.add(arg.arg)
                        changed = True
    return aliases


def _collect_torch_aliases(tree: ast.AST) -> set[str]:
    return _collect_module_aliases(tree, "torch", {"torch"})


def _collect_numpy_aliases(tree: ast.AST) -> set[str]:
    return _collect_module_aliases(tree, "numpy", {"numpy", "np"})


def check_source_file_sizes(wt_path: Path, limit: int) -> tuple[bool, str]:
    """Check each source file before reading or executing candidate code."""
    source = wt_path / "src"
    try:
        for path in sorted(source.rglob("*")):
            relative = path.relative_to(wt_path)
            if "__pycache__" in relative.parts or path.suffix == ".pyc":
                continue
            if path.is_symlink():
                return False, f"Source symlink is not allowed: {relative}"
            if path.is_file():
                size = path.stat().st_size
                if size > limit:
                    return False, f"{relative} is {size} bytes, exceeding the {limit}-byte limit. Split or shorten it."
    except OSError as exc:
        return False, f"Unable to check source file sizes: {exc}"
    return True, "Source files fit the size limit"


def check_ast_and_interface(wt_path: Path, workspace_dir: Path) -> tuple[bool, str]:
    """Validate interface.py immutability and AST rules across worktree src/*.py."""
    real_wt = os.path.realpath(str(wt_path))
    wt_src = wt_path / "src"
    wt_interface = wt_src / "interface.py"
    base_interface = workspace_dir / "src" / "interface.py"

    if not wt_interface.is_file():
        return False, "Missing src/interface.py in worktree"
    if not _within_dir(os.path.realpath(str(wt_interface)), real_wt):
        return False, "src/interface.py escapes worktree root"
    if base_interface.is_file() and wt_interface.read_bytes() != base_interface.read_bytes():
        return False, "src/interface.py was modified; interface is locked"

    py_files = sorted(p for p in wt_src.rglob("*.py") if p.resolve() != wt_interface.resolve())
    if not py_files:
        return False, "No candidate Python files found in src/"

    found_base_learner_subclass = False

    for py_file in py_files:
        rel_name = py_file.relative_to(wt_path).as_posix()
        if not _within_dir(os.path.realpath(str(py_file)), real_wt):
            return False, f"File {rel_name} escapes worktree root"
        rel_src_parts = py_file.relative_to(wt_src).parts
        try:
            source = py_file.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=rel_name)
        except UnicodeDecodeError as exc:
            return False, f"UnicodeDecodeError in {rel_name}: {exc}"
        except SyntaxError as exc:
            return False, f"SyntaxError in {rel_name}:{exc.lineno}: {exc.msg}"
        except ValueError as exc:
            return False, f"Invalid source in {rel_name}: {exc}"

        torch_aliases = _collect_torch_aliases(tree)
        numpy_aliases = _collect_numpy_aliases(tree)

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    parts = alias.name.split(".")
                    root = parts[0]
                    if root in FORBIDDEN_IMPORT_ROOTS:
                        return False, f"Forbidden import {alias.name!r} in {rel_name}:{node.lineno}"
                    if root not in ALLOWED_IMPORT_ROOTS:
                        return (
                            False,
                            f"Disallowed import {alias.name!r} (not in safe ML allowlist) in {rel_name}:{node.lineno}",
                        )
                    for seg in parts[1:]:
                        if seg in FORBIDDEN_REEXPORT_ATTRS or seg in FORBIDDEN_DUNDER_ATTRS:
                            return (
                                False,
                                f"Forbidden submodule import {alias.name!r} in {rel_name}:{node.lineno}",
                            )
            elif isinstance(node, ast.ImportFrom):
                if any(alias.name == "*" for alias in node.names):
                    return (
                        False,
                        f"Forbidden wildcard import from {node.module!r} in {rel_name}:{node.lineno}",
                    )
                mod_root = ""
                if node.level > 0:
                    if node.level > len(rel_src_parts):
                        return (
                            False,
                            f"Forbidden relative import escaping src/ in {rel_name}:{node.lineno}",
                        )
                    if node.module:
                        parts = node.module.split(".")
                        mod_root = parts[0]
                        if mod_root in FORBIDDEN_IMPORT_ROOTS:
                            return (
                                False,
                                f"Forbidden from-import {node.module!r} in {rel_name}:{node.lineno}",
                            )
                        for seg in parts[1:]:
                            if seg in FORBIDDEN_REEXPORT_ATTRS or seg in FORBIDDEN_DUNDER_ATTRS:
                                return (
                                    False,
                                    f"Forbidden from-import submodule {node.module!r} in {rel_name}:{node.lineno}",
                                )
                elif node.module:
                    parts = node.module.split(".")
                    mod_root = parts[0]
                    if mod_root in FORBIDDEN_IMPORT_ROOTS:
                        return (
                            False,
                            f"Forbidden from-import {node.module!r} in {rel_name}:{node.lineno}",
                        )
                    if mod_root not in ALLOWED_IMPORT_ROOTS:
                        return (
                            False,
                            f"Disallowed from-import {node.module!r} (not in safe ML allowlist) in {rel_name}:{node.lineno}",
                        )
                    for seg in parts[1:]:
                        if seg in FORBIDDEN_REEXPORT_ATTRS or seg in FORBIDDEN_DUNDER_ATTRS:
                            return (
                                False,
                                f"Forbidden from-import submodule {node.module!r} in {rel_name}:{node.lineno}",
                            )
                for alias in node.names:
                    if (
                        alias.name in FORBIDDEN_REEXPORT_ATTRS
                        or alias.name in FORBIDDEN_DUNDER_ATTRS
                        or alias.name in FORBIDDEN_NAMES
                    ):
                        return (
                            False,
                            f"Forbidden imported symbol {alias.name!r} in {rel_name}:{node.lineno}",
                        )
                    if mod_root == "torch" and alias.name in FORBIDDEN_TORCH_IO_ATTRS:
                        return (
                            False,
                            f"Forbidden torch IO import {alias.name!r} in {rel_name}:{node.lineno}",
                        )
                    if mod_root == "numpy" and alias.name in FORBIDDEN_NUMPY_IO_ATTRS:
                        return (
                            False,
                            f"Forbidden numpy IO import {alias.name!r} in {rel_name}:{node.lineno}",
                        )
            elif isinstance(node, ast.Name):
                if node.id in FORBIDDEN_NAMES:
                    return False, f"Forbidden identifier {node.id!r} in {rel_name}:{node.lineno}"
            elif isinstance(node, ast.Attribute):
                if node.attr in FORBIDDEN_DUNDER_ATTRS:
                    return False, f"Forbidden attribute {node.attr!r} in {rel_name}:{node.lineno}"
                if node.attr in FORBIDDEN_REEXPORT_ATTRS:
                    return (
                        False,
                        f"Forbidden module-reexport attribute {node.attr!r} in {rel_name}:{node.lineno}",
                    )
                attr_root = _root_name(node.value)
                if attr_root in torch_aliases and node.attr in FORBIDDEN_TORCH_IO_ATTRS:
                    return (
                        False,
                        f"Forbidden torch IO attribute {attr_root}.{node.attr} in {rel_name}:{node.lineno}",
                    )
                if attr_root in numpy_aliases and node.attr in FORBIDDEN_NUMPY_IO_ATTRS:
                    return (
                        False,
                        f"Forbidden numpy IO attribute {attr_root}.{node.attr} in {rel_name}:{node.lineno}",
                    )
            elif isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Delete)):
                targets = (
                    node.targets
                    if isinstance(node, ast.Assign)
                    else (node.targets if isinstance(node, ast.Delete) else [node.target])
                )
                for tgt in targets:
                    for leaf in _iter_assign_targets(tgt):
                        if isinstance(leaf, (ast.Attribute, ast.Subscript)):
                            root = _root_name(leaf)
                            if root in torch_aliases:
                                return (
                                    False,
                                    f"Forbidden monkey-patch of torch global {root!r} in {rel_name}:{node.lineno}",
                                )
            elif isinstance(node, ast.ClassDef):
                for base in node.bases:
                    if (
                        (isinstance(base, ast.Name) and base.id == "BaseLearner")
                        or (isinstance(base, ast.Attribute) and base.attr == "BaseLearner")
                    ):
                        found_base_learner_subclass = True

    if not found_base_learner_subclass:
        return False, "No BaseLearner subclass defined in src/"

    return True, "AST and interface check passed"


def _run_ruff_gate(wt_path: Path, ws_root: Path) -> tuple[bool, str]:
    cmd = [*resolve_python_tool("ruff", ws_root), "check", str(wt_path / "src")]
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            cwd=str(wt_path),
            text=True,
            capture_output=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return False, "ruff check timed out after 30s"
    if proc.returncode != 0:
        detail = (proc.stdout + "\n" + proc.stderr).strip()
        return False, detail or f"ruff check exited with code {proc.returncode}"
    return True, "ruff check passed"


def _run_smoke_test_gate(
    wt_path: Path,
    ws_root: Path,
    workspace_dir: Path | None = None,
) -> tuple[bool, str]:
    smoke_path = wt_path / "tests" / "smoke_test.py"
    if not smoke_path.is_file():
        return False, f"Missing smoke test: {smoke_path}"
    if not _within_dir(os.path.realpath(str(smoke_path)), os.path.realpath(str(wt_path))):
        return False, f"tests/smoke_test.py escapes worktree root: {smoke_path}"

    ref_ws = (
        workspace_dir
        if workspace_dir is not None
        else resolve_path(load_config(ws_root), "workspace_dir")
    )
    base_smoke = ref_ws / "tests" / "smoke_test.py"
    if not base_smoke.is_file():
        return False, f"Missing reference smoke test: {base_smoke}"
    if smoke_path.read_bytes() != base_smoke.read_bytes():
        return False, "tests/smoke_test.py was modified; smoke test is locked"

    env = os.environ.copy()
    env["PYTHONPATH"] = str(wt_path)
    env["CUDA_VISIBLE_DEVICES"] = ""
    cmd = [*resolve_python_tool("pytest", ws_root), "-q", str(smoke_path)]
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            cwd=str(wt_path),
            env=env,
            text=True,
            capture_output=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        return False, "pytest smoke_test.py timed out after 60s"
    if proc.returncode != 0:
        detail = (proc.stdout + "\n" + proc.stderr).strip()
        return False, detail or f"pytest smoke_test.py exited with code {proc.returncode}"
    return True, "CPU smoke_test.py passed"


def evaluate_stop(
    payload: dict[str, Any],
    workspace_root: str | Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """Evaluate Stop hook gates and 5-attempt loop breaker."""
    native = is_native_payload(payload)
    ws_root = resolve_workspace_root(workspace_root)
    cfg = load_config(ws_root)
    db_path = resolve_path(cfg, "db_path")
    workspace_dir = resolve_path(cfg, "workspace_dir")
    worktrees_dir = resolve_path(cfg, "worktrees_dir")
    exp_artifacts_dir = resolve_path(cfg, "experiments_artifacts_dir")
    max_attempts = int(cfg.get("max_worker_attempts", 5))

    try:
        exp = resolve_worker(payload, db_path)
    except ValueError as exc:
        return 2, {"decision": "block", "reason": str(exc)}
    if exp is None:
        return 0, {"decision": "allow", "reason": "Non-worker conversation"}

    exp_id = str(exp["exp_id"])
    if exp["status"] != "IN_PROGRESS":
        return 0, {"decision": "allow", "exp_id": exp_id, "status": exp["status"]}
    if native and (
        payload.get("fullyIdle") is False
        or payload.get("terminationReason") in {"ERROR", "USER_CANCELED"}
    ):
        return 0, {"decision": "allow", "reason": "Worker has not completed an implementation turn"}

    real_worktrees_dir = os.path.realpath(str(worktrees_dir))
    expected_wt_real = os.path.realpath(str(worktrees_dir / exp_id))
    if not _within_dir(expected_wt_real, real_worktrees_dir):
        return 2, {
            "decision": "block",
            "exp_id": exp_id,
            "reason": f"Assigned worktree escapes worktrees_dir: {expected_wt_real}",
        }

    wt_raw_str = str(payload.get("worktree_path") or "").strip()
    if wt_raw_str:
        cwd_raw = str(payload.get("cwd") or "").strip()
        candidate_wt = (
            wt_raw_str
            if os.path.isabs(wt_raw_str) or not cwd_raw
            else os.path.join(cwd_raw, wt_raw_str)
        )
        provided_wt_real = os.path.realpath(candidate_wt)
        if provided_wt_real != expected_wt_real:
            return 2, {
                "decision": "block",
                "exp_id": exp_id,
                "reason": f"Payload worktree_path escapes worktrees/{exp_id}: {provided_wt_real}",
            }
        wt_path = Path(provided_wt_real)
    else:
        wt_path = Path(expected_wt_real)

    gate_name = "worktree_check"
    gate_ok = wt_path.is_dir() and (wt_path / "src").is_dir()
    gate_detail = f"Worktree missing src/: {wt_path}" if not gate_ok else "Worktree present"

    if gate_ok:
        gate_name = "file_size_check"
        gate_ok, gate_detail = check_source_file_sizes(wt_path, cfg["max_source_file_bytes"])

    if gate_ok:
        gate_name = "ast_interface_check"
        gate_ok, gate_detail = check_ast_and_interface(wt_path, workspace_dir)

    if gate_ok:
        gate_name = "ruff_check"
        gate_ok, gate_detail = _run_ruff_gate(wt_path, ws_root)

    if gate_ok:
        gate_name = "smoke_test"
        gate_ok, gate_detail = _run_smoke_test_gate(wt_path, ws_root, workspace_dir=workspace_dir)

    if gate_ok:
        set_status(exp_id=exp_id, status="IMPL_READY", db_path=db_path)
        return 0, {
            "decision": "allow",
            "exp_id": exp_id,
            "status": "IMPL_READY",
            "reason": "All Stop gates passed (file size, AST, ruff, CPU smoke_test)",
        }

    attempts = increment_attempt(exp_id=exp_id, db_path=db_path)
    err_dir = exp_artifacts_dir / exp_id
    err_dir.mkdir(parents=True, exist_ok=True)
    err_path = err_dir / "error.log"
    err_entry = (
        f"=== Attempt {attempts}/{max_attempts} [{utc_now_iso()}] "
        f"exp_id={exp_id} gate={gate_name} ===\n{gate_detail}\n\n"
    )
    with err_path.open("a", encoding="utf-8") as fh:
        fh.write(err_entry)

    if attempts >= max_attempts:
        set_status(
            exp_id=exp_id,
            status="IMPL_FAILED",
            error_log_path=str(err_path.resolve()),
            db_path=db_path,
        )
        return 0, {
            "decision": "allow",
            "exp_id": exp_id,
            "attempts": attempts,
            "max_attempts": max_attempts,
            "status": "IMPL_FAILED",
            "gate": gate_name,
            "error_log_path": str(err_path.resolve()),
            "reason": f"Worker reached {attempts}/{max_attempts} failures; marked IMPL_FAILED",
        }

    if native:
        gate_detail = (
            f"AVGRS {gate_name} failed on attempt {attempts}/{max_attempts}. "
            f"Fix the issue in the assigned worktree and call finish again.\n{gate_detail}"
        )
    return 2, {
        "decision": "continue" if native else "block",
        "exp_id": exp_id,
        "attempts": attempts,
        "max_attempts": max_attempts,
        "gate": gate_name,
        "reason": gate_detail,
    }


def main() -> int:
    native = False
    try:
        raw = sys.stdin.read().strip()
        if not raw:
            payload: dict[str, Any] = {}
        else:
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as exc:
                print(json.dumps({"decision": "block", "reason": f"Invalid JSON payload: {exc}"}))
                return 2
            if not isinstance(parsed, dict):
                print(json.dumps({"decision": "block", "reason": "Hook payload must be a JSON object"}))
                return 2
            payload = parsed

        native = is_native_payload(payload)
        code, response = evaluate_stop(payload)
        if native:
            response = {k: v for k, v in response.items() if k in {"decision", "reason"}}
        print(json.dumps(response))
        return 0 if native else code
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"decision": "block", "reason": f"Internal stop_hook error: {exc}"}))
        return 0 if native else 2


if __name__ == "__main__":
    raise SystemExit(main())
