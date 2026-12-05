"""A second OS process must restore the model projection from the native saver."""

import os
import subprocess
import sys
import textwrap
from pathlib import Path
from uuid import uuid4

import pytest


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_projection_survives_process_restart_and_historical_resume(tmp_path, backend):
    if backend == "postgres" and not os.getenv("KSADK_TEST_FRAMEWORK_DSN"):
        pytest.skip("KSADK_TEST_FRAMEWORK_DSN is required for real PostgreSQL verification")
    script = textwrap.dedent("""
        import asyncio, json, os, sys
        from contextlib import asynccontextmanager
        from pathlib import Path
        from types import SimpleNamespace
        from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
        from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
        from langgraph.graph import START, END, MessagesState, StateGraph
        from langgraph.types import interrupt
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
        from ksadk.runners.langgraph_runner import LangGraphRunner

        phase, backend, directory, session = sys.argv[1:]
        directory = Path(directory)
        @asynccontextmanager
        async def database():
            if backend == 'sqlite':
                path = str(directory / 'graph.sqlite')
                async with AsyncSqliteSaver.from_conn_string(path) as saver:
                    yield saver
            else:
                from ksadk.harness.engine.postgres_checkpointer import create_bounded_postgres_saver
                dsn = os.environ['KSADK_TEST_FRAMEWORK_DSN']
                saver, pool = await create_bounded_postgres_saver(dsn)
                try:
                    yield saver
                finally:
                    await pool.close()

        def ask(state):
            return {'messages': [AIMessage(content='', tool_calls=[
                {'id': 'lookup-1', 'name': 'lookup', 'args': {}}])]}
        def tool(state):
            assert interrupt('approve') is True
            with (directory / 'executions').open('a') as output:
                output.write('one execution\\n')
            return {'messages': [ToolMessage(content='native result', tool_call_id='lookup-1')]}
        async def answer(state):
            messages = state["messages"]
            expected = ['frozen summary', 'current', '', 'native result']
            assert [m.content for m in messages] == expected
            assert messages[-2].tool_calls[0]['id'] == messages[-1].tool_call_id
            model = FakeMessagesListChatModel(responses=[AIMessage(content='done')])
            return {'messages': [await model.ainvoke(messages)]}
        async def main():
            async with database() as saver:
                builder = StateGraph(MessagesState)
                for name, node in [('ask', ask), ('tool', tool), ('answer', answer)]:
                    builder.add_node(name, node)
                for a, b in [(START, 'ask'), ('ask', 'tool'), ('tool', 'answer'), ('answer', END)]:
                    builder.add_edge(a, b)
                graph = builder.compile(checkpointer=saver)
                runner = LangGraphRunner(SimpleNamespace(), str(directory))
                runner._agent = graph
                config = await runner._get_session_config(session)
                if phase == 'start':
                    await graph.aupdate_state(config, {'messages': [
                        HumanMessage(content='raw old question'),
                        AIMessage(content='raw old answer')]})
                    old = await graph.aget_state(config)
                    (directory / 'old.json').write_text(json.dumps(old.config['configurable']))
                    await runner.invoke({'session_id': session, 'input': 'current',
                        '_ksadk_force_graph_invoke': True,
                        'langgraph_model_context': {'version': 1, 'invocation_id': 'original-turn',
                            'history': [{'role': 'model', 'content': 'frozen summary'}]}})
                    snapshot = await graph.aget_state(config)
                    assert snapshot.interrupts
                    (directory / 'ref.json').write_text(json.dumps(snapshot.config['configurable']))
                else:
                    ref = json.loads((directory / 'ref.json').read_text())
                    saved = await graph.aget_state({'configurable': ref})
                    result = await runner.invoke({'session_id': session, 'input': True,
                        'checkpoint_resume': True, 'resume_payload_provided': True,
                        'framework_ref': {'langgraph': ref}, '_ksadk_force_graph_invoke': True,
                        'langgraph_model_context': {'version': 1, 'invocation_id': 'wrong-turn',
                            'history': [{'role': 'model', 'content': 'wrong summary'}]}})
                    assert result['output'] == 'done', result
                    assert (directory / 'executions').read_text() == 'one execution\\n'
                    original = await graph.aget_state({'configurable': ref})
                    assert original.values == saved.values and original.interrupts
                    assert original.values['messages'][0].content == 'frozen summary'
                    old_ref = json.loads((directory / 'old.json').read_text())
                    old = await graph.aget_state({'configurable': old_ref})
                    assert old.values['messages'][0].content == 'raw old question'
                    if backend == 'postgres':
                        await saver.adelete_thread(config['configurable']['thread_id'])
        asyncio.run(main())
    """)
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
        "KSADK_LANGGRAPH_AUTO_CHECKPOINT": "0",
    }
    session = "projection-recovery-" + uuid4().hex
    for phase in ("start", "resume"):
        result = subprocess.run(
            [sys.executable, "-c", script, phase, backend, str(tmp_path), session],
            env=env,
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=45,
        )
        assert result.returncode == 0, result.stdout + result.stderr
