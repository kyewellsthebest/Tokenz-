import asyncio
import json
import types

import pytest

import swarm
from transports import (AnthropicTransport, OpenAICompatTransport, Reply, Request,
                        SimulatedTransport, TransportError)

anthropic = pytest.importorskip("anthropic")
try:  # the SDK's HTTP library: httpx2 from SDK 1.0, httpx before
    import httpx2 as httpx
except ImportError:
    httpx = pytest.importorskip("httpx")

REQUEST = Request(model="m", static="SYSTEM", user="USER", max_tokens=64,
                  stop=("}",), prefill="{", profile={"prefill": True})


def run(coro):
    return asyncio.run(coro)


# -- Anthropic (mocked client; api.anthropic.com is never contacted) --------- #

class FakeMessages:
    def __init__(self, result):
        self.result = result
        self.kwargs = None

    async def create(self, **kwargs):
        self.kwargs = kwargs
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def fake_client(result):
    return types.SimpleNamespace(messages=FakeMessages(result))


def message(text="ok", stop_reason="stop_sequence", blocks=None, **usage):
    usage = {"input_tokens": 120, "output_tokens": 9, "cache_read_input_tokens": 0,
             "cache_creation_input_tokens": 0, **usage}
    content = blocks or [types.SimpleNamespace(type="text", text=text)]
    return types.SimpleNamespace(content=content, stop_reason=stop_reason,
                                 usage=types.SimpleNamespace(**usage))


def test_anthropic_request_shape_with_prefill_cache_and_stop():
    client = fake_client(message('"0":[]'))
    reply = run(AnthropicTransport(client).complete(REQUEST))
    sent = client.messages.kwargs
    assert sent["model"] == "m" and sent["max_tokens"] == 64
    assert sent["system"] == [{"type": "text", "text": "SYSTEM",
                               "cache_control": {"type": "ephemeral"}}]
    assert sent["messages"] == [{"role": "user", "content": "USER"},
                                {"role": "assistant", "content": "{"}]
    assert sent["stop_sequences"] == ["}"]
    assert "tools" not in sent and "thinking" not in sent and "output_config" not in sent
    assert "temperature" not in sent
    assert reply == Reply('"0":[]', 120, 9)


def test_anthropic_omits_prefill_and_sets_thinking_for_models_that_need_it():
    cfg = swarm.load_config()
    profile = swarm.model_profile(cfg, "claude-haiku-5-5")
    request = Request("claude-haiku-5-5", "S", "U", 64, ("}",), "{", profile)
    sent = AnthropicTransport.build_kwargs(request)
    assert sent["messages"] == [{"role": "user", "content": "U"}]   # prefill would be a 400
    assert sent["thinking"] == {"type": "adaptive"}    # measured: off loses 4 in 10 hard items
    assert sent["output_config"] == {"effort": "low"}

    budgeted = Request("claude-haiku-4-5", "S", "U", 2000, (), "",
                       {"thinking": "enabled", "thinking_budget": 1024})
    assert AnthropicTransport.build_kwargs(budgeted)["thinking"] == {
        "type": "enabled", "budget_tokens": 1024}

    legacy = Request("claude-haiku-4-5", "S", "U", 64, ("}",), "{",
                     {**swarm.model_profile(cfg, "claude-haiku-4-5"), "prefill": True})
    sent = AnthropicTransport.build_kwargs(legacy)
    assert sent["messages"][-1] == {"role": "assistant", "content": "{"}   # opt-in only
    assert "thinking" not in sent and "output_config" not in sent  # effort errors on 4.5


def test_anthropic_reads_text_blocks_by_type_and_cache_usage():
    blocks = [types.SimpleNamespace(type="thinking", thinking=""),
              types.SimpleNamespace(type="text", text='{"0":[]')]
    client = fake_client(message(blocks=blocks, cache_read_input_tokens=900,
                                 cache_creation_input_tokens=30))
    reply = run(AnthropicTransport(client).complete(REQUEST))
    assert reply.text == '{"0":[]'
    assert reply.cache_read_tokens == 900 and reply.cache_write_tokens == 30
    assert reply.input_tokens == 120 + 900 + 30    # total input = uncached + read + written


@pytest.mark.parametrize("stop_reason,field", [("max_tokens", "truncated"), ("refusal", "refused")])
def test_anthropic_stop_reasons(stop_reason, field):
    reply = run(AnthropicTransport(fake_client(message(stop_reason=stop_reason))).complete(REQUEST))
    assert getattr(reply, field) is True


def _status_error(cls, status, headers=None):
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx.Response(status, headers=headers or {}, request=request)
    return cls("boom", response=response, body=None)


def test_anthropic_rate_limit_maps_to_retryable_429_with_retry_after():
    error = _status_error(anthropic.RateLimitError, 429, {"retry-after": "7"})
    with pytest.raises(TransportError) as caught:
        run(AnthropicTransport(fake_client(error)).complete(REQUEST))
    assert caught.value.status == 429 and caught.value.retry_after == 7.0
    assert caught.value.retryable


@pytest.mark.parametrize("cls,status,retryable", [
    (anthropic.InternalServerError, 500, True),
    (anthropic.APIStatusError, 529, True),
    (anthropic.BadRequestError, 400, False),
    (anthropic.AuthenticationError, 401, False),
])
def test_anthropic_status_errors(cls, status, retryable):
    with pytest.raises(TransportError) as caught:
        run(AnthropicTransport(fake_client(_status_error(cls, status))).complete(REQUEST))
    assert caught.value.status == status and caught.value.retryable is retryable


def test_anthropic_connection_error_is_retryable():
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    error = anthropic.APIConnectionError(request=request)
    with pytest.raises(TransportError) as caught:
        run(AnthropicTransport(fake_client(error)).complete(REQUEST))
    assert caught.value.status is None and caught.value.retryable


def test_anthropic_end_to_end_through_the_swarm_with_a_mocked_client():
    def answer(**kwargs):
        count = kwargs["messages"][0]["content"].count("\n") + 1
        body = ",".join(f'"{i}":["a"]' for i in range(count))
        return message(body)

    class Messages:
        calls = []

        async def create(self, **kwargs):
            self.calls.append(kwargs)
            return answer(**kwargs)

    cfg = swarm.load_config()
    cfg["models"]["worker"] = "claude-haiku-4-5"
    cfg["model_profiles"]["claude-haiku-4-5"]["prefill"] = True     # opt-in capability
    transport = AnthropicTransport(types.SimpleNamespace(messages=Messages()))
    job = swarm.Job("Check.", ["a", "b"], [(f"t{i}", f"item {i}") for i in range(12)])
    result = run(swarm.run_job(job, cfg, transport))
    assert result.masks == {f"t{i}": 1 for i in range(12)}
    assert len(Messages.calls) == 2
    assert all(c["messages"][-1] == {"role": "assistant", "content": "{"} for c in Messages.calls)


# -- OpenAI-compatible ------------------------------------------------------- #

def poster(status=200, body=None, headers=None, capture=None):
    def post(url, request_headers, payload, timeout):
        if capture is not None:
            capture.update(url=url, headers=request_headers, body=json.loads(payload))
        return status, headers or {}, json.dumps(body or {}).encode()
    return post


def completion(text, finish="stop", **usage):
    return {"choices": [{"message": {"content": text}, "finish_reason": finish}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 7, **usage}}


def test_openai_request_shape(monkeypatch):
    monkeypatch.setenv("MY_KEY", "sk-dummy")
    seen = {}
    transport = OpenAICompatTransport("https://host/v1/", "MY_KEY",
                                      post=poster(body=completion("x"), capture=seen))
    reply = run(transport.complete(REQUEST))
    assert seen["url"] == "https://host/v1/chat/completions"
    assert seen["headers"]["Authorization"] == "Bearer sk-dummy"
    assert seen["body"] == {
        "model": "m", "max_tokens": 64, "stop": ["}"],
        "messages": [{"role": "system", "content": "SYSTEM"},
                     {"role": "user", "content": "USER"},
                     {"role": "assistant", "content": "{"}]}
    assert reply == Reply("x", 50, 7)


def test_openai_profile_controls_prefill_cap_name_and_extra_body():
    profile = {"prefill": False, "max_tokens_param": "max_completion_tokens",
               "extra_body": {"reasoning": {"enabled": False}}}
    body = OpenAICompatTransport.build_body(Request("m", "S", "U", 9, ("}",), "{", profile))
    assert body["messages"][-1]["role"] == "user"
    assert body["max_completion_tokens"] == 9 and "max_tokens" not in body
    assert body["reasoning"] == {"enabled": False}


def test_openai_truncation_cached_tokens_and_null_content():
    data = completion(None, finish="length", prompt_tokens_details={"cached_tokens": 40})
    reply = run(OpenAICompatTransport("https://h", post=poster(body=data)).complete(REQUEST))
    assert reply.text == "" and reply.truncated and reply.cache_read_tokens == 40


@pytest.mark.parametrize("status,retryable", [(429, True), (500, True), (503, True),
                                              (400, False), (401, False), (404, False)])
def test_openai_http_errors(status, retryable):
    post = poster(status, {"error": {"message": "nope"}}, {"Retry-After": "3"})
    with pytest.raises(TransportError) as caught:
        run(OpenAICompatTransport("https://h", post=post).complete(REQUEST))
    assert caught.value.status == status and caught.value.retryable is retryable
    assert caught.value.retry_after == 3.0 and "nope" in str(caught.value)


def test_openai_network_and_malformed_responses_are_retryable():
    def offline(*args):
        raise OSError("connection refused")
    with pytest.raises(TransportError) as caught:
        run(OpenAICompatTransport("https://h", post=offline).complete(REQUEST))
    assert caught.value.status is None and caught.value.retryable

    def garbage(*args):
        return 200, {}, b"<html>gateway</html>"
    with pytest.raises(TransportError) as caught:
        run(OpenAICompatTransport("https://h", post=garbage).complete(REQUEST))
    assert caught.value.retryable


def test_openai_key_never_appears_in_errors(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-super-secret")
    post = poster(401, {"error": "bad"})
    with pytest.raises(TransportError) as caught:
        run(OpenAICompatTransport("https://h", post=post).complete(REQUEST))
    assert "sk-super-secret" not in str(caught.value)


# -- simulated --------------------------------------------------------------- #

def test_simulated_transport_counts_static_user_and_reply():
    transport = SimulatedTransport(lambda request: "a b c")
    reply = run(transport.complete(Request("m", "one two", "three", 10)))
    assert (reply.input_tokens, reply.output_tokens, transport.calls) == (3, 3, 1)


def test_openai_cache_control_is_sent_only_when_the_profile_asks():
    plain = OpenAICompatTransport.build_body(Request("m", "S", "U", 64))
    assert plain["messages"][0] == {"role": "system", "content": "S"}
    marked = OpenAICompatTransport.build_body(Request("m", "S", "U", 64, profile={"cache_control": True}))
    assert marked["messages"][0]["content"] == [
        {"type": "text", "text": "S", "cache_control": {"type": "ephemeral"}}]
