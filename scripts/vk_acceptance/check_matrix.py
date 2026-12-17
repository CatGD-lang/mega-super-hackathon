"""Check the §5–7 evidence index against the plan and collected pytest nodes.

Run with the project interpreter. For a git archive outside the workspace,
pass the directory containing VK_PLAN.md and the two evidence files as --ref.
Collection is structural evidence, not a test pass or a live capability grant.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

BOT = Path(__file__).resolve().parents[2]
TOTALS = dict(C=56, L=58, S=132, K=10, B=10, E=48, T=21, W=37, X=49)
ROW = r"[CLSKBETWX]\d{2,3}"
ROW_LIST = re.compile(rf"\|\s*({ROW}[^|]*)\|([^|]+)\|")
TEST = re.compile(r"`((?:tests/[\w/]+\.py|[\w/]+)::\w+(?:\[[^`]+\])?)`")
PYTEST_PATHS = [
    "tests/vk_bot", "tests/vk_e2e", "tests/vk_storage", "tests/vk_transport", "tests/vk_web",
    "tests/test_portal_moderation_permission.py", "tests/test_transport_api.py",
]


def expand(label: str) -> list[str]:
    result = []
    for item in label.split(","):
        match = re.fullmatch(rf"({ROW})(?:[–-]({ROW}))?", item.strip())
        if match is None:
            raise ValueError(f"Invalid evidence row label: {item.strip()}")
        first, last = match.groups()
        last = last or first
        if first[0] != last[0] or int(first[1:]) > int(last[1:]):
            raise ValueError(f"Invalid range: {item.strip()}")
        result.extend(f"{first[0]}{n:02}" for n in range(int(first[1:]), int(last[1:]) + 1))
    return result


def table_rows(path: Path):
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        match = ROW_LIST.match(line)
        if match is not None:
            yield expand(match[1]), match[2]


def collect_nodes() -> set[str]:
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "pytest", "-o", "addopts=", "--collect-only", "-q",
         *PYTEST_PATHS],
        cwd=BOT, capture_output=True, encoding="utf-8", check=False,
    )
    if result.returncode:
        raise ValueError(f"pytest collection failed:\n{result.stdout}{result.stderr}")
    nodes = set()
    for line in result.stdout.splitlines():
        path, sep, test = line.strip().partition("::")
        path = path.replace("\\", "/")
        if sep and path.startswith("tests/") and test.startswith("test_"):
            nodes.add(f"{path}::{test}")
    return nodes


def node_selector(ref: str) -> str:
    module, test = ref.split("::", 1)
    if not module.startswith("tests/"):
        suite, _, name = module.rpartition("/")
        module = f"tests/{suite or 'vk_bot'}/test_{name}.py"
    return f"{module}::{test if test.startswith('test_') else 'test_' + test}"


def matching(selector: str, nodes: set[str]) -> set[str]:
    if selector.endswith("*]"):
        return {node for node in nodes if node.startswith(selector[:-2])}
    if "[" in selector:
        return {selector} & nodes
    return {node for node in nodes if node == selector or node.startswith(selector + "[")}


def golden(row: str, nodes: set[str]) -> set[str]:
    if row[0] in "CL":
        test = ("vk_command_scope_access_and_help" if row[0] == "C"
                else "vk_alias_resolves_to_canonical_plan_row")
        return matching(node_selector(f"command_matrix::{test}[{row}]"), nodes)
    if row[0] == "S":
        tag = re.compile(rf"(?<![A-Z0-9]){row}(?!\d)")
        return {node for node in nodes if node.startswith("tests/vk_bot/test_syntax_matrix.py::")
                and tag.search(node.split("::", 1)[1])}
    if row[0] in "KB" and int(row[1:]) <= 7:
        n = row[1:]
        return matching(node_selector(f"review_matrix::inline_review_golden_decision[K{n}-B{n}]"),
                        nodes)
    return set()


def check(ref: Path, nodes: set[str]) -> list[str]:
    expected = Counter({f"{kind}{i:02}": 1 for kind, total in TOTALS.items()
                        for i in range(1, total + 1)})
    plan = Counter(row for group, _ in table_rows(ref / "VK_PLAN.md") for row in group)
    errors = []
    if plan != expected:
        errors.append(f"Plan rows: missing {dict(expected - plan)}, extra {dict(plan - expected)}")
    evidence: Counter[str] = Counter()
    for name in ("VK_MATRIX_EVIDENCE.md", "VK_WEB_EVIDENCE.md"):
        for rows, text in table_rows(ref / name):
            evidence.update(rows)
            refs = TEST.findall(text)
            for item in refs:
                if not matching(node_selector(item), nodes):
                    errors.append(f"{', '.join(rows)}: cannot collect {item}")
            for row in rows:
                required = row[0] in "CLS" or row[0] in "KB" and int(row[1:]) <= 7
                if required and not golden(row, nodes):
                    errors.append(f"{row}: missing collected golden case")
                if row[0] not in "LS" and not refs:
                    errors.append(f"{row}: missing named assertion reference")
    if evidence != expected:
        errors.append(f"Evidence: missing {dict(expected - evidence)}, "
                      f"extra/duplicate {dict(evidence - expected)}")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ref", type=Path, default=BOT.parent / "ref")
    args = parser.parse_args()
    try:
        nodes = collect_nodes()
        errors = check(args.ref, nodes)
    except (OSError, ValueError) as exc:
        errors = [str(exc)]
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print(f"{sum(TOTALS.values())} matrix rows; golden cases and named evidence collect "
          f"({len(nodes)} pytest nodes checked). No live approvals inferred.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
