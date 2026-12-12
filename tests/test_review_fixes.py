"""Regression tests for bugs found in the 12 Dec 2026 code review."""

import asyncio
import json
from unittest.mock import patch

from agent.classifier import classify_error
from backend.memory.working_memory import WorkingMemory
from config import WORKING_MEMORY_SLIDING_WINDOW
from eval import benchmark
from orchestrator.parser import parse_tool_call
from orchestrator.tools import ToolBox


def test_assertion_failure_is_a_logic_error() -> None:
    stderr = "Traceback (most recent call last):\n  ...\nAssertionError"
    assert classify_error(stderr, "", "", "") == "LogicError"
    # Import and syntax rules still win when both appear
    assert classify_error("ModuleNotFoundError: x\nAssertionError", "", "", "") == "ImportError"


def test_parser_accepts_openai_style_string_arguments() -> None:
    call = parse_tool_call(
        json.dumps({"name": "read_file", "arguments": json.dumps({"path": "a.py"})})
    )
    assert call is not None and call.arguments == {"path": "a.py"}


def test_parser_turns_non_object_arguments_into_empty_dict() -> None:
    call = parse_tool_call('{"name": "finish", "arguments": "all done"}')
    assert call is not None and call.arguments == {}
    assert call.arguments.get("summary", "fallback") == "fallback"


def test_sliding_window_keeps_the_task_message() -> None:
    wm = WorkingMemory(repo_root="/tmp/project")
    wm.add_user_message("TASK: rename foo to bar")
    for i in range(WORKING_MEMORY_SLIDING_WINDOW + 5):
        wm.add_exchange(f"assistant turn {i}", f"tool result {i}")
    assert wm._recent[0]["content"] == "TASK: rename foo to bar"
    assert len(wm._recent) == 1 + WORKING_MEMORY_SLIDING_WINDOW * 2
    assert "assistant turn 0" not in " ".join(m["content"] for m in wm._recent)


def test_budget_trimming_keeps_the_task_message() -> None:
    wm = WorkingMemory(repo_root="/tmp/project")
    wm.add_user_message("TASK: rename foo to bar")
    for _ in range(10):
        wm.add_exchange("A" * 600, "B" * 600)
    contents = [m["content"] for m in wm.build_context(None, 2048)]
    assert "TASK: rename foo to bar" in contents


def test_debug_fix_does_not_wipe_file_on_empty_repair(tmp_path) -> None:
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a - b\n")

    class FakeSession:
        def exec(self, command, timeout=0):
            return {"stdout": "", "stderr": "AssertionError", "exit_code": 1, "timed_out": False}

    box = ToolBox(tmp_path, task="fix add")
    box._session = FakeSession()
    with patch("orchestrator.tools.repair_code", return_value="   "):
        msg = box.debug_fix("calc.py")
    assert "left unchanged" in msg
    assert "return a - b" in (tmp_path / "calc.py").read_text()


def test_mbpp_prompt_names_the_function_through_its_tests() -> None:
    problem = {
        "text": "Write a python function to remove first and last occurrence of a given character.",
        "test_list": ['assert remove_Occ("hello","l") == "heo"'],
        "test_setup_code": "",
    }
    assert "remove_Occ" in benchmark._mbpp_statement(problem)


def test_humaneval_check_prepends_prompt_when_function_missing() -> None:
    problem = {
        "prompt": "from typing import List\n\ndef f(xs: List[int]) -> int:\n",
        "entry_point": "f",
        "test": "def check(c):\n    assert c([1]) == 1\n",
    }
    body_only = "    return xs[0]\n"
    program = benchmark._humaneval_check_program(problem, body_only)
    assert program.startswith("from typing import List")
    full = "def f(xs):\n    return xs[0]\n"
    assert not benchmark._humaneval_check_program(problem, full).startswith("from typing")


def test_benchmark_sample_does_not_repair_after_last_attempt(monkeypatch) -> None:
    monkeypatch.setattr(benchmark, "MAX_ITERATIONS", 2)
    fail = {"stdout": "", "stderr": "AssertionError", "exit_code": 1, "timed_out": False}
    with (
        patch.object(benchmark, "generate_code", return_value="x"),
        patch.object(benchmark, "execute_code", return_value=fail),
        patch.object(benchmark, "repair_code", return_value="y") as repair,
    ):
        ok, iters, err = benchmark._run_one_sample("p", {}, lambda p, c: c)
    assert (ok, iters, err) == (False, 2, "LogicError")
    assert repair.call_count == 1


def test_update_after_task_runs_llm_off_the_event_loop(tmp_path) -> None:
    from backend.memory import long_term_memory as ltm

    with patch("agent.generator.call_ollama", return_value="- note"):
        asyncio.run(ltm.update_after_task("t", "s", str(tmp_path), "m"))
    assert "- note" in ltm.load(str(tmp_path))
