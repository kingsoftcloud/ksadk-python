"""Exercise the real web/run bootstrap, agent import, HTTP routes and model input."""

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest


@pytest.mark.parametrize("command", ["web", "run"])
@pytest.mark.parametrize(
    "checkpoint,api,stream",
    [
        (False, "chat", False),
        (True, "chat", True),
        (False, "responses", True),
        (True, "responses", False),
    ],
)
def test_cli_context_and_business_logs(tmp_path, command, checkpoint, api, stream):
    (tmp_path / "agentengine.yaml").write_text(
        "name: context-fixture\nframework: langgraph\n"
        "entry_point: agent.py\nagent_variable: graph\n"
    )
    (tmp_path / ".env").write_text("LOG_LEVEL=INFO\n")
    (tmp_path / "agent.py").write_text(textwrap.dedent(f"""
        import json, logging, os
        from langchain_core.messages import AIMessage
        from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
        from langgraph.graph import START, END, MessagesState, StateGraph
        from langgraph.checkpoint.memory import InMemorySaver
        logger = logging.getLogger("business.fixture")
        logger.info("IMPORT_INFO_MARKER")
        async def chat(state):
            messages = state["messages"]
            with open(os.environ["CAPTURE_PATH"], "a") as output:
                rows = [{{"type": m.type, "content": m.content}} for m in messages]
                output.write(json.dumps(rows) + "\\n")
            logger.debug("NODE_DEBUG_MARKER")
            logger.info("NODE_INFO_MARKER")
            logger.warning("NODE_WARNING_MARKER")
            model = FakeMessagesListChatModel(responses=[AIMessage(content="fixture answer")])
            return {{"messages": [await model.ainvoke(messages)]}}
        builder = StateGraph(MessagesState)
        builder.add_node("chat", chat)
        builder.add_edge(START, "chat")
        builder.add_edge("chat", END)
        graph = builder.compile(checkpointer={'InMemorySaver()' if checkpoint else 'False'})
    """))
    script = textwrap.dedent("""
        import importlib, json, os, sys
        from unittest.mock import patch
        from click.testing import CliRunner
        from fastapi.testclient import TestClient
        import uvicorn
        command, api, stream = sys.argv[2], sys.argv[3], sys.argv[4] == 'True'
        cli = getattr(importlib.import_module('ksadk.cli.cmd_' + command), command)
        all_messages = []
        def serve(app, **kwargs):
            uvicorn.Config(app)
            with TestClient(app) as client:
                for i in range(8):
                    all_messages.append({'role': 'user', 'content': f'round-{i}:' + 'x' * 1800})
                    data = {'model': 'fixture', 'user': 'user', 'session_id': 'session',
                            'model_metadata': {'context_window': 2000, 'max_output_tokens': 200},
                            'stream': stream}
                    if api == 'chat':
                        data['messages'] = all_messages
                        path = '/v1/chat/completions'
                    else:
                        data['input'] = all_messages
                        path = '/v1/responses'
                    response = client.post(path, json=data)
                    assert response.status_code == 200, response.text
                    if stream:
                        assert 'fixture answer' in response.text, response.text
                        assert 'run.failed' not in response.text, response.text
                    else:
                        assert 'fixture answer' in response.text, response.text
                    all_messages.append({'role': 'assistant', 'content': 'fixture answer'})
        with patch('ksadk.cli.cmd_' + command + '.uvicorn.run', side_effect=serve):
            args = [sys.argv[1]] + (['--no-open'] if command == 'web' else ['--no-trace'])
            result = CliRunner().invoke(cli, args)
        assert result.exit_code == 0, (result.output, repr(result.exception))
        assert result.output.count('IMPORT_INFO_MARKER') >= 1, result.output
        assert result.output.count('NODE_INFO_MARKER') == 8, result.output
        assert result.output.count('NODE_WARNING_MARKER') == 8, result.output
        assert 'NODE_DEBUG_MARKER' not in result.output, result.output
        records = [json.loads(line) for line in open(os.environ['CAPTURE_PATH'])]
        assert len(records) == 8, records
        assert len(records[-1]) <= 9, records[-1]
        humans = [m['content'] for m in records[-1] if m['type'] == 'human']
        assert not any(text.startswith('round-0:') for text in humans)
        assert sum(m['content'] == all_messages[-2]['content'] for m in records[-1]) == 1
    """)
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
        "KSADK_LANGGRAPH_AUTO_CHECKPOINT": "0",
        "KSADK_SESSION_BACKEND": "memory",
        "KSADK_STM_BACKEND": "memory",
        "COMPACTION_DISABLE_SEMANTIC": "1",
        "OTEL_SDK_DISABLED": "true",
        "CAPTURE_PATH": str(tmp_path / "model-inputs.jsonl"),
        "OPENAI_BASE_URL": "http://127.0.0.1:1/v1",
        "OPENAI_MODEL_NAME": "fixture",
    }
    completed = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path), command, api, str(stream)],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
