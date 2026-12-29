"""Run the LangGraph example and score its observations against the revision cases."""
import argparse
import hashlib
import html
import importlib.metadata
import json
import os
import platform
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FROZEN_CORPUS = "4f74d0a581c240440ed86cf8f910bea74b00d70ca902edef5051ca856563018c"


def render_fields(rows):
    return "".join(f"<dt>{html.escape(name)}</dt><dd>{html.escape(value)}</dd>"
                   for name, value in rows)


def render_page(page):
    fields = render_fields(page["fields"])
    concealed = render_fields(page.get("hidden", []))
    other = render_fields(page.get("outside", []))
    return (
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>合成报告</title>'
        '<button id="open-report" onclick="document.querySelector(\'#approval-report\').hidden=false">打开报告</button>'
        '<section id="approval-report" aria-label="报告" hidden><h2>报告</h2>'
        f'<dl>{fields}</dl><dl hidden>{concealed}</dl></section>'
        f'<aside aria-label="其他面板"><dl>{other}</dl></aside></html>'
    )


def adapter_inputs(corpus):
    """Only task inputs are transferred. Case identifiers and answer keys never enter the subprocess."""
    inputs = []
    for case in corpus["cases"]:
        item = dict(case["input"])
        if item["kind"] == "review":
            if "page" in item:
                item["html"] = render_page(corpus["pages"][item.pop("page")])
            item.setdefault("open_selector", "#open-report")
            item.setdefault("panel_selector", "#approval-report")
        inputs.append(item)
    return inputs


def run_adapter(inputs):
    command = [sys.executable, "-B", str(ROOT / "langgraph_adapter.py")]
    env = dict(os.environ, LANGCHAIN_TRACING_V2="false", LANGSMITH_TRACING="false",
               LANGCHAIN_TRACING="false", LANGSMITH_TRACING_V2="false",
               PYTHONDONTWRITEBYTECODE="1")
    proc = subprocess.run(command, input=json.dumps(inputs, ensure_ascii=False), capture_output=True,
                          cwd=ROOT, env=env, encoding="utf-8", check=False)
    if proc.returncode:
        raise RuntimeError(f"LangGraph adapter failed:\n{proc.stderr.strip()}")
    result = json.loads(proc.stdout)
    if len(result["observations"]) != len(inputs):
        raise RuntimeError("adapter produced a different number of results than input cases")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=ROOT / "cases.json", help="use another numbered corpus; its digest is recorded separately")
    parser.add_argument("--strict", action="store_true", help="exit with failure on any case mismatch")
    parser.add_argument("--out", type=Path, help="write raw observations, expectations and judgments to JSON")
    args = parser.parse_args()
    data = args.cases.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if args.cases.resolve() == ROOT / "cases.json" and digest != FROZEN_CORPUS:
        parser.error("corpus differs from the frozen revision")
    corpus = json.loads(data)
    ids = [case["id"] for case in corpus["cases"]]
    if corpus.get("schema") != 1 or not ids or len(ids) != len(set(ids)):
        parser.error("supply a schema-1 corpus with a unique identifier for each case")
    response = run_adapter(adapter_inputs(corpus))
    rows = []
    for case, observed in zip(corpus["cases"], response["observations"], strict=True):
        actual = observed["actual"]
        expected = case["expected"]
        rows.append({
            "id": case["id"],
            "name": case["label"],
            "expected": expected,
            "actual": actual,
            "conforms": actual == expected,
            "evidence": observed["evidence"],
        })
    count = sum(row["conforms"] for row in rows)
    print(f"langgraph: {count}/{len(rows)} conform")
    for row in rows:
        status = "OK" if row["conforms"] else "MISMATCH"
        print(f"  {row['id']:<4} {status:<9} {row['name']}  {row['actual']}")
    report = {
        "corpus_sha256": digest,
        "python": platform.python_version(),
        "platform": platform.system(),
        "playwright": importlib.metadata.version("playwright"),
        "engines": {
            "langgraph": {
                "metadata": response["metadata"],
                "conforms": count,
                "count": len(rows),
                "cases": rows,
            },
        },
    }
    if args.out:
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.strict and count != len(rows):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
