import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from petai.models import ModelRequest, ProviderError
from petai.providers.openai import OpenAIProvider


def make_request(**overrides):
    values = {
        "task_id": "task-1",
        "model": "test-model",
        "system": "You are concise.",
        "prompt": "Summarize the evidence.",
        "effort": "high",
    }
    values.update(overrides)
    return ModelRequest(**values)


def make_config(base_url, **overrides):
    values = {
        "model": "test-model",
        "base_url": base_url,
        "api_key": "secret-key",
        "api_key_env": "OPENAI_API_KEY",
        "timeout_s": 2.0,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def serve():
    servers = []

    def start(payload, *, status=200, headers=None):
        calls = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                calls.append(
                    {
                        "path": self.path,
                        "headers": self.headers,
                        "body": json.loads(body),
                    }
                )
                response_body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response_body)))
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(response_body)

            def log_message(self, _format, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        servers.append((server, thread))
        return f"http://127.0.0.1:{server.server_port}/v1", calls

    yield start
    for server, thread in servers:
        server.shutdown()
        server.server_close()
        thread.join()


def test_request_body_headers_and_response_parsing(serve):
    schema = {
        "type": "object",
        "properties": {"summary": {"type": "string"}},
        "required": ["summary"],
    }
    payload = {
        "id": "chatcmpl-123",
        "choices": [{"message": {"role": "assistant", "content": '{"summary":"All good"}'}}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
    }
    base_url, calls = serve(payload)
    provider = OpenAIProvider(make_config(base_url))

    result = asyncio.run(provider.invoke(make_request(response_schema=schema)))

    assert len(calls) == 1
    call = calls[0]
    assert call["path"] == "/v1/chat/completions"
    assert call["headers"]["Authorization"] == "Bearer secret-key"
    assert call["headers"]["Content-Type"] == "application/json"
    assert call["body"] == {
        "model": "test-model",
        "messages": [
            {"role": "system", "content": "You are concise."},
            {"role": "user", "content": "Summarize the evidence."},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "response", "schema": schema, "strict": True},
        },
    }
    assert result.text == '{"summary":"All good"}'
    assert result.structured == {"summary": "All good"}
    assert result.session_id == "chatcmpl-123"
    assert result.input_tokens == 11
    assert result.output_tokens == 7
    assert result.raw == payload


def test_local_endpoint_does_not_require_an_api_key(serve, monkeypatch):
    monkeypatch.delenv("PETAI_TEST_MISSING_API_KEY", raising=False)
    payload = {
        "id": "local-response",
        "choices": [{"message": {"content": "local answer"}}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2},
    }
    base_url, calls = serve(payload)
    provider = OpenAIProvider(make_config(base_url, api_key=None, api_key_env="PETAI_TEST_MISSING_API_KEY"))

    result = asyncio.run(provider.invoke(make_request()))

    assert result.text == "local answer"
    assert result.structured is None
    assert "Authorization" not in calls[0]["headers"]
    assert "response_format" not in calls[0]["body"]


@pytest.mark.parametrize(
    ("status", "kind", "retry_after_s"),
    [(401, "auth", None), (429, "rate_limited", 2.5)],
)
def test_http_errors_are_classified(serve, status, kind, retry_after_s):
    base_url, _ = serve(
        {"error": {"message": "request rejected"}},
        status=status,
        headers={"Retry-After": "2.5"},
    )
    provider = OpenAIProvider(make_config(base_url))

    with pytest.raises(ProviderError) as caught:
        asyncio.run(provider.invoke(make_request()))

    assert caught.value.kind == kind
    assert "request rejected" in str(caught.value)
    assert caught.value.retry_after_s == retry_after_s
