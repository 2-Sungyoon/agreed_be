"""선택 실험. Python 3.11 이상 별도 환경에서 langgraph==1.3.6 설치 후 이 파일만 실행한다.

같은 프로세스에서 종합 직전 한 번 중단한다. 합성 단계 호출만 세며 그래프 노드
진입 횟수, 실제 모델 비용, DB 저장, 프로세스 재시작 복구를 측정하지 않는다.
"""
import asyncio
import os
from collections import Counter
from functools import partial
from importlib.metadata import version
from platform import python_version
from typing import TypedDict

for flag in ("LANGCHAIN_TRACING", "LANGCHAIN_TRACING_V2", "LANGSMITH_TRACING"):
    os.environ[flag] = "false"

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

FIRST = ("contract", "development")
SECOND = ("impact", "feasibility")
MODES = ("python-restart", "python-recheck", "graph-recheck", "graph-resume")


class State(TypedDict, total=False):
    request: str
    contract: str
    development: str
    impact: dict
    feasibility: dict
    answer: list


class BeforeSynthesis(Exception):
    pass


async def trial(mode, change):
    evidence = {"contract": "계약1", "development": "코드1"}
    request = "티켓1/수량 변경"
    calls = Counter()
    pair = asyncio.Barrier(2)
    stop = True

    async def step(name, state):
        if name == "synthesis":
            if stop:
                raise BeforeSynthesis()
            calls[name] += 1
            return {"answer": [state["request"], state["contract"], state["development"],
                               state["impact"]["value"], state["feasibility"]["value"]]}

        if name in SECOND:
            key = [state["request"], *(state[k] for k in FIRST)]
            # 어떤 결과든 없거나 근거가 달라지면 두 판단을 다시 수행한다.
            if all(state.get(k, {}).get("key") == key for k in SECOND):
                return {name: state[name]}
        calls[name] += 1
        # 두 작업이 실제로 동시에 시작해야 진행할 수 있다.
        await asyncio.wait_for(pair.wait(), timeout=3)
        if name in FIRST:
            return {name: evidence[name]}
        return {name: {"key": key, "value": f"{name}({state['development']})"}}

    saved = {}

    async def python_attempt():
        state = {"request": request, **saved}
        for group in (FIRST, SECOND):
            for update in await asyncio.gather(*(step(k, state) for k in group)):
                state.update(update)
        if mode == "python-recheck":
            saved.update({k: state[k] for k in SECOND})
        return await step("synthesis", state)

    async def graph_attempt():
        # 변경된 요청은 새 실행으로 시작한다. 외부 자료의 변화는 요청 ID에 드러나지 않는다.
        config = {"configurable": {"thread_id": request}}
        resume = False
        if not stop and mode == "graph-resume":
            saved_state = await graph.aget_state(config)
            resume = saved_state.next == ("synthesis",)
        return await graph.ainvoke(None if resume else {"request": request}, config)

    if mode.startswith("graph"):
        builder = StateGraph(State)
        for name in (*FIRST, *SECOND, "synthesis"):
            builder.add_node(name, partial(step, name))
        for name in FIRST:
            builder.add_edge(START, name)
        for name in SECOND:
            builder.add_edge(list(FIRST), name)
        builder.add_edge(list(SECOND), "synthesis")
        builder.add_edge("synthesis", END)
        graph = builder.compile(checkpointer=InMemorySaver())
        attempt = graph_attempt
    else:
        attempt = python_attempt

    try:
        await attempt()
    except BeforeSynthesis:
        assert calls == Counter((*FIRST, *SECOND))
    else:
        raise AssertionError("종합 직전 중단 실패")

    stop = False
    calls.clear()
    if change == "request":
        request = "티켓1/납기 변경"
    elif change in FIRST:
        evidence[change] += " 수정"
    result = await attempt()
    return calls, result["answer"]


async def main():
    print("Python", python_version(), "langgraph", version("langgraph"),
          "langgraph-checkpoint", version("langgraph-checkpoint"))
    print("재시도 배열은 계약, 개발, 영향, 가능성, 종합 순서이며 합계에는 중단 전 4회도 포함합니다.")
    print("변경          방식             재시도          | 합계 | 최신 결과 일치")
    for change in ("same", *FIRST, "request"):
        for mode in MODES:
            calls, answer = await trial(mode, change)
            if mode == "python-restart":
                fresh = answer
            resumed = mode == "graph-resume" and change != "request"
            reused = change == "same" and mode.endswith("recheck")
            expected = Counter(["synthesis"])
            if not resumed:
                expected.update(FIRST)
                if not reused:
                    expected.update(SECOND)
            assert calls == expected, (mode, change, calls)
            assert (answer == fresh) == (not resumed or change == "same"), (mode, change)
            counts = [calls[k] for k in (*FIRST, *SECOND, "synthesis")]
            print(f"{change:13} {mode:16} {counts} | {4 + calls.total()} | {answer == fresh}")


if __name__ == "__main__":
    asyncio.run(main())
