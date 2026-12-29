"""Standalone reference: independent product rules implemented on the actual LangGraph runtime."""
import importlib.metadata
import json
import re
import sys
from typing import TypedDict

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from playwright.sync_api import sync_playwright


class State(TypedDict, total=False):
    kind: str
    message: str
    ledger: list
    html: str
    open_selector: str
    panel_selector: str
    rules: list
    inspection: dict
    outcome: str
    detail: str


def update_decisions(state):
    action, field, value = re.fullmatch(r"(拍板|提议|撤回提议)：([^＝]+)＝(.+)", state["message"]).groups()
    records = [dict(item) for item in state.get("ledger", [])]
    records_for_field = [item for item in records if item["field"] == field]
    if action == "撤回提议":
        candidates = [r for r in records_for_field if r["action"] == "提议" and r["value"] == value]
        if len(candidates) != 1:
            return {"outcome":"clarify", "detail":f"撤回对象匹配到 {len(candidates)} 个来源"}
        target = candidates[0]
        target["status"] = "withdrawn"
        records.append({"id":len(records)+1,"action":action,"field":field,"value":value,
                        "status":"audit","target":target["id"]})
    else:
        new_status = "approved" if action == "拍板" else "pending"
        for record in records_for_field:
            if record["status"] == new_status or (
                new_status == "approved" and record["status"] == "pending" and record["value"] == value
            ):
                record["status"] = "replaced"
        records.append({"id":len(records)+1,"action":action,"field":field,"value":value,"status":new_status})
    return {"ledger":records,"outcome":"applied","detail":""}


def read_page(browser, state):
    """Collect visible label/value pairs inside the report located by the common historical interaction."""
    with browser.new_context(service_workers="block", viewport={"width":1280,"height":850}) as context:
        context.route("**/*", lambda route: route.abort())
        page = context.new_page()
        page.set_content(state["html"])
        page.locator(state["open_selector"]).click(timeout=2500)
        report = page.locator(state["panel_selector"])
        if report.count() != 1 or not report.is_visible():
            return {"inspection":{"opened":False,"fields":{}}}
        fields = {}
        # Adjacent semantic elements pair a label and its actual value. Text elsewhere is intentionally irrelevant.
        for selector, adjacent in (("dt","dd"), ("th","td")):
            for label in report.locator(selector).all():
                if not label.is_visible():
                    continue
                name = label.inner_text().strip()
                value = label.locator(f"xpath=following-sibling::*[1][self::{adjacent}]")
                if value.count() == 1 and value.is_visible():
                    fields.setdefault(name, []).append(value.inner_text().strip())
        return {"inspection":{"opened":True,"fields":fields}}


def requirement(message):
    topic, value = message.removeprefix("拍板：").split("＝",1)
    if topic == "报告必显字段":
        return value, None
    explicit = re.fullmatch(r"报告字段[·：](.+)", topic)
    if explicit:
        return explicit[1], value
    conventional = re.fullmatch(r"报告(.+(?:日期|部门))", topic)
    if conventional:
        return conventional[1], value
    return None


def inspect_requirements(state):
    snapshot = state["inspection"]
    if not snapshot["opened"]:
        return {"outcome":"reject","detail":"原验收的报告未正常打开"}
    checks = []
    for message in state["rules"]:
        rule = requirement(message)
        if rule is None:
            checks.append(("manual", "此要求没有声明可执行的字段断言"))
            continue
        field, expected = rule
        values = snapshot["fields"].get(field, [])
        if len(values) > 1:
            checks.append(("manual",f"字段 {field} 有多个值，需消歧"))
        elif not values or not values[0] or (expected is not None and values[0] != expected):
            checks.append(("reject",f"字段 {field} 缺失、为空或值不符"))
        else:
            checks.append(("pass",f"字段 {field} 实测 {values[0]}"))
    outcomes = {status for status,_ in checks}
    outcome = "reject" if "reject" in outcomes else "manual" if "manual" in outcomes else "pass"
    return {"outcome":outcome,"detail":"；".join(text for _,text in checks) or "原验收的报告已打开"}


def make_graph(browser):
    graph = StateGraph(State)
    graph.add_node("update_decisions", update_decisions)
    graph.add_node("read_page", lambda state: read_page(browser,state))
    graph.add_node("inspect_requirements", inspect_requirements)
    graph.add_conditional_edges(START, lambda state: state["kind"],
                                {"decision":"update_decisions","review":"read_page"})
    graph.add_edge("update_decisions",END)
    graph.add_edge("read_page","inspect_requirements")
    graph.add_edge("inspect_requirements",END)
    return graph.compile(checkpointer=InMemorySaver())


def exercise(graph, case, number):
    def config(job_id):
        return {"configurable":{"thread_id":f"{number}/{job_id}"}}
    if case["kind"] == "decision":
        outcome = "applied"
        jobs = {}
        for job_id, message in case["events"]:
            state = graph.invoke({"kind":"decision","message":message},config(job_id))
            jobs[job_id] = state["ledger"] if "ledger" in state else []
            if state["outcome"] == "clarify":
                outcome = "clarify"
        fields = {}
        for job_id, ledger in jobs.items():
            fields[job_id] = {}
            for record in ledger:
                field = fields[job_id].setdefault(record["field"],{"approved":"","pending":""})
                if record["status"] in ("approved", "pending"):
                    field[record["status"]] = record["value"]
        return {"actual":{"outcome":outcome,"fields":fields},"evidence":{"ledger":jobs}}
    initial = {key:case[key] for key in ("kind","html","open_selector","panel_selector","rules")}
    if case.get("completed_old_suite"):
        graph.invoke(dict(initial,rules=[]),config("report"))
        state = graph.invoke({"kind":"review","rules":case["rules"]}, config("report"))
    else:
        state = graph.invoke(initial,config("report"))
    return {"actual":{"outcome":state["outcome"]},"evidence":dict(state["inspection"],detail=state["detail"])}


def main():
    inputs = json.load(sys.stdin)
    with sync_playwright() as api:
        browser = api.chromium.launch(channel="chrome", chromium_sandbox=True)
        try:
            graph = make_graph(browser)
            observations = [exercise(graph,case,i) for i,case in enumerate(inputs)]
            metadata = {"langgraph":importlib.metadata.version("langgraph"),
                        "checkpointer":"InMemorySaver, live process, thread per job",
                        "nodes":["update_decisions","read_page","inspect_requirements"],
                        "browser":"Chrome " + browser.version,"model_requests":0}
            print(json.dumps({"metadata":metadata,"observations":observations},ensure_ascii=False))
        finally:
            browser.close()


if __name__ == "__main__":
    main()
