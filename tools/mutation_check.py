"""Small AST mutation tester for the decision logic (compare.py, typed.py, gate.py).

For every mutation site it copies ``src`` to a temp dir, applies ONE mutation, runs the fast test subset against
that copy, and records whether any test failed (killed) or all passed (survived). A survivor is either a missing
test or an equivalent mutant; each one is listed so it can be judged. Usage:

    python tools/mutation_check.py [--jobs N] [--limit N] [--out docs/mutation-report.json]
"""

from __future__ import annotations

import argparse
import ast
import json
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGETS = ["compare.py", "typed.py", "gate.py"]
FAST = ["tests/offline/test_oracle.py", "tests/unit/test_compare_rules.py", "tests/unit/test_typed.py", "tests/unit/test_gate_and_cases.py",
        "tests/unit/test_mutation_survivors_v05.py"]
SLOW = ["tests/offline/test_types_and_false_positives.py", "tests/unit/test_hardening_v03.py"]  # only run for mutants the fast tests miss

CMP = {ast.Eq: ast.NotEq, ast.NotEq: ast.Eq, ast.Lt: ast.GtE, ast.GtE: ast.Lt, ast.Gt: ast.LtE, ast.LtE: ast.Gt,
       ast.Is: ast.IsNot, ast.IsNot: ast.Is, ast.In: ast.NotIn, ast.NotIn: ast.In}


def sites(tree: ast.AST) -> list[tuple[str, ast.AST, int]]:
    found: list[tuple[str, ast.AST, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            for i, op in enumerate(node.ops):
                if type(op) in CMP:
                    found.append(("cmp", node, i))
        elif isinstance(node, ast.BoolOp):
            found.append(("bool", node, 0))
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            found.append(("not", node, 0))
        elif isinstance(node, ast.Constant) and isinstance(node.value, bool):
            found.append(("const", node, 0))
        elif isinstance(node, ast.If):
            found.append(("if-true", node, 0))
            found.append(("if-false", node, 0))
    return found


def mutate(source: str, index: int) -> tuple[str, str] | None:
    tree = ast.parse(source)
    all_sites = sites(tree)
    if index >= len(all_sites):
        return None
    kind, node, op_index = all_sites[index]
    if kind == "cmp":
        node.ops[op_index] = CMP[type(node.ops[op_index])]()  # type: ignore[attr-defined]
    elif kind == "bool":
        node.op = ast.Or() if isinstance(node.op, ast.And) else ast.And()  # type: ignore[attr-defined]
    elif kind == "not":
        node.op = ast.UAdd()  # type: ignore[attr-defined]  # drops the negation
    elif kind == "const":
        node.value = not node.value  # type: ignore[attr-defined]
    elif kind == "if-true":
        node.test = ast.Constant(value=True)  # type: ignore[attr-defined]
    elif kind == "if-false":
        node.test = ast.Constant(value=False)  # type: ignore[attr-defined]
    ast.fix_missing_locations(tree)
    return ast.unparse(tree), f"{kind} at line {getattr(node, 'lineno', '?')}"


def run_one(job: tuple[str, int, str, str]) -> dict:
    target, index, mutated, label = job
    work = Path(tempfile.mkdtemp(prefix="mut-"))
    try:
        shutil.copytree(ROOT / "src", work / "src", ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
        (work / "src" / "backstep" / target).write_text(mutated)
        env = {"PYTHONPATH": f"{work / 'src'}:{ROOT}", "PATH": "/usr/bin:/bin", "HOME": str(work), "PYTHONDONTWRITEBYTECODE": "1"}
        for stage, tests in (("fast", FAST), ("slow", SLOW)):
            proc = subprocess.run(
                [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "-o", "addopts=", "--tb=no", *tests],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=600,
            )
            if proc.returncode != 0:
                return {"file": target, "site": index, "mutation": label, "killed": True, "by": stage, "tail": proc.stdout.strip().splitlines()[-1:]}
        return {"file": target, "site": index, "mutation": label, "killed": False, "tail": proc.stdout.strip().splitlines()[-1:]}
    except subprocess.TimeoutExpired:
        return {"file": target, "site": index, "mutation": label, "killed": True, "by": "timeout", "tail": ["timeout (counted as killed)"]}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--only", default="")
    parser.add_argument("--out", default="")
    parser.add_argument("--rerun", default="", help="only re-try the survivors listed in an earlier --out report")
    args = parser.parse_args()
    again = {(r["file"], r["site"]) for r in json.loads(Path(args.rerun).read_text())["survivors"]} if args.rerun else None
    jobs: list[tuple[str, int, str, str]] = []
    for target in TARGETS:
        if args.only and args.only != target:
            continue
        source = (ROOT / "src/backstep" / target).read_text()
        for index in range(len(sites(ast.parse(source)))):
            result = mutate(source, index)
            if again is not None and (target, index) not in again:
                continue
            if result and result[0] != ast.unparse(ast.parse(source)):
                jobs.append((target, index, result[0], result[1]))
    if args.limit:
        jobs = jobs[: args.limit]
    print(f"{len(jobs)} mutants", flush=True)
    with ThreadPoolExecutor(args.jobs) as pool:
        results = list(pool.map(run_one, jobs))
    killed = sum(r["killed"] for r in results)
    print(f"killed {killed}/{len(results)} ({100 * killed / max(len(results), 1):.1f}%)")
    for r in results:
        if not r["killed"]:
            print("SURVIVED", r["file"], r["mutation"])
    if args.out:
        Path(args.out).write_text(json.dumps({"killed": killed, "total": len(results), "survivors": [r for r in results if not r["killed"]]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
