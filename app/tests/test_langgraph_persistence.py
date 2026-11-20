"""P0 compatibility check using synthetic state and a separate SQLite file."""

import os
from pathlib import Path
import subprocess
import sys
from typing import TypedDict

import pytest


class State(TypedDict, total=False):
    case_id: str
    reply: str


def run_phase(phase: str, database: str) -> None:
    from langgraph.checkpoint.sqlite import SqliteSaver
    from langgraph.graph import END, START, StateGraph
    from langgraph.types import Command, interrupt

    def wait_for_reply(state: State) -> dict:
        return {"reply": interrupt({"case_id": state["case_id"], "question": "Keep the time?"})}

    builder = StateGraph(State)
    builder.add_node("wait_for_reply", wait_for_reply)
    builder.add_edge(START, "wait_for_reply")
    builder.add_edge("wait_for_reply", END)
    config = {"configurable": {"thread_id": "p0-synthetic-case"}}

    with SqliteSaver.from_conn_string(database) as saver:
        graph = builder.compile(checkpointer=saver)
        if phase == "pause":
            result = graph.invoke({"case_id": "synthetic-001"}, config, durability="sync")
            assert result["__interrupt__"][0].value["case_id"] == "synthetic-001"
            assert "reply" not in result
            return

        waiting = graph.get_state(config)
        assert waiting.values == {"case_id": "synthetic-001"}
        assert waiting.next == ("wait_for_reply",)
        result = graph.invoke(Command(resume="keep-time"), config, durability="sync")
        assert result == {"case_id": "synthetic-001", "reply": "keep-time"}
        assert graph.get_state(config).next == ()


def test_sqlite_interrupt_resumes_in_new_process(tmp_path):
    pytest.importorskip("langgraph.checkpoint.sqlite")
    database = tmp_path / "agent_checkpoints.sqlite3"
    env = {**os.environ, "LANGGRAPH_STRICT_MSGPACK": "true", "LANGSMITH_TRACING": "false"}
    for phase in ("pause", "resume"):
        completed = subprocess.run(
            [sys.executable, "-B", str(Path(__file__).resolve()), phase, str(database)],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert database.is_file()


if __name__ == "__main__":
    run_phase(sys.argv[1], sys.argv[2])
