"""DeepSeek configuration and transport contracts, without external model calls."""
from io import BytesIO
import json

import pytest

from fit_model import agent_model
from fit_model.agent_model import ChatModel, ModelUnavailable, NoRedirect


EMPTY_RESULT = {'fields': [], 'requirements': [], 'clarifications': []}


def local_config(tmp_path, config, encoding='utf-8'):
    path = tmp_path / 'agent.local.json'
    path.write_text(json.dumps(config, ensure_ascii=False), encoding=encoding)
    return path


def fake_provider(monkeypatch, envelope):
    seen = []

    class Opener:
        def open(self, request, timeout):
            seen.append((request, timeout))
            return BytesIO(json.dumps(envelope).encode('utf-8'))

    def build(*handlers):
        assert len(handlers) == 1 and isinstance(handlers[0], NoRedirect)
        return Opener()

    monkeypatch.setattr(agent_model, 'build_opener', build)
    return seen


def test_blank_deepseek_key_never_sends_an_unauthenticated_request(tmp_path, monkeypatch):
    path = local_config(tmp_path, {'provider': 'deepseek', 'api_key': '  '}, 'utf-8-sig')
    model = ChatModel.from_config(path, environ={})
    monkeypatch.setattr(agent_model, 'build_opener', lambda *_: pytest.fail('must not contact provider'))
    assert model.endpoint == 'https://api.deepseek.com/chat/completions'
    assert model.model == 'deepseek-flash'
    assert model.public_status()['mode'] == 'MANUAL'
    with pytest.raises(ModelUnavailable, match='^NOT_CONFIGURED$'):
        model.extract({'messages': []})


def test_deepseek_request_uses_json_non_thinking_and_server_side_bearer_key(tmp_path, monkeypatch):
    path = local_config(tmp_path, {'provider': 'deepseek', 'api_key': 'fixture-only-key'})
    model = ChatModel.from_config(path, environ={})
    seen = fake_provider(monkeypatch, {'choices': [
        {'finish_reason': 'stop', 'message': {'content': json.dumps(EMPTY_RESULT),
                                            'reasoning_content': 'never forwarded'}}]})
    context = {'messages': [{'message_id': 'm1', 'text': '明天需要陪伴', 'sent_at': '2026-11-05T10:00:00+08:00'}]}
    assert model.extract(context) == EMPTY_RESULT
    request, timeout = seen[0]
    body = json.loads(request.data)
    assert request.full_url == 'https://api.deepseek.com/chat/completions'
    assert request.get_header('Authorization') == 'Bearer fixture-only-key'
    assert timeout == 20
    assert body['model'] == 'deepseek-flash'
    assert body['response_format'] == {'type': 'json_object'}
    assert body['thinking'] == {'type': 'disabled'}
    assert body['max_tokens'] == 4096 and body['stream'] is False
    assert json.loads(body['messages'][1]['content']) == context
    assert 'tools' not in body and 'reasoning_content' not in str(body)
    status = json.dumps(model.public_status())
    assert model.public_status()['configured'] is True
    assert 'fixture-only-key' not in status and 'api.deepseek.com' not in status


@pytest.mark.parametrize('env,expected_key', [
    ({'DEEPSEEK_API_KEY': 'env-deepseek'}, 'env-deepseek'),
    ({'CARE_AGENT_API_KEY': 'env-care', 'DEEPSEEK_API_KEY': 'env-deepseek'}, 'env-care'),
    ({'CARE_AGENT_API_KEY': '', 'DEEPSEEK_API_KEY': 'env-deepseek'}, ''),
])
def test_environment_keys_override_local_file_and_can_explicitly_disable(tmp_path, env, expected_key):
    path = local_config(tmp_path, {'provider': 'deepseek', 'api_key': 'file-fixture-key'})
    model = ChatModel.from_config(path, environ=env)
    assert model.api_key == expected_key
    assert model.public_status()['configured'] == bool(expected_key)


def test_environment_only_deepseek_and_model_override_work_without_local_file(tmp_path):
    model = ChatModel.from_config(tmp_path / 'absent.json', environ={
        'CARE_AGENT_PROVIDER': 'deepseek', 'DEEPSEEK_API_KEY': 'fixture-only-key',
        'CARE_AGENT_MODEL': 'deepseek-v4-pro',
    })
    assert model.public_status()['configured'] is True
    assert model.model == 'deepseek-v4-pro'
    assert model.endpoint == 'https://api.deepseek.com/chat/completions'


def test_generic_local_provider_still_works_without_key_or_deepseek_parameters(tmp_path, monkeypatch):
    path = local_config(tmp_path, {'provider': 'deepseek', 'api_key': 'deepseek-file-secret',
                                   'api_url': 'https://api.deepseek.com/chat/completions', 'model': 'deepseek-flash'})
    model = ChatModel.from_config(path, environ={
        'CARE_AGENT_PROVIDER': 'openai-compatible',
        'CARE_AGENT_API_URL': 'http://127.0.0.1:9999/chat/completions',
        'CARE_AGENT_MODEL': 'local-model', 'DEEPSEEK_API_KEY': 'unrelated-fixture-secret',
    })
    seen = fake_provider(monkeypatch, {'choices': [{'message': {'content': json.dumps(EMPTY_RESULT)}}]})
    assert model.extract({'messages': []}) == EMPTY_RESULT
    request, _ = seen[0]
    assert request.get_header('Authorization') is None
    assert 'thinking' not in json.loads(request.data)


@pytest.mark.parametrize('config', [
    [], {'provider': 'unknown'}, {'provider': 'deepseek', 'api_key': 123},
    {'provider': 'deepseek', 'model': []}, {'provider': 'deepseek', 'timeout_seconds': 31},
    {'provider': 'deepseek', 'timeout_seconds': True}, {'provider': 'deepseek', 'max_tokens': 0},
    {'provider': 'deepseek', 'max_tokens': 8193}, {'provider': 'deepseek', 'unknown': 'private-diagnostic'},
])
def test_invalid_local_configuration_fails_closed_without_leaking_details(tmp_path, monkeypatch, config):
    path = local_config(tmp_path, config)
    model = ChatModel.from_config(path, environ={})
    monkeypatch.setattr(agent_model, 'build_opener', lambda *_: pytest.fail('must not contact provider'))
    assert model.public_status()['mode'] == 'MANUAL'
    assert 'private-diagnostic' not in json.dumps(model.public_status())
    with pytest.raises(ModelUnavailable, match='^NOT_CONFIGURED$'):
        model.extract({'messages': []})


def test_unreadable_json_keeps_the_default_workflow_available(tmp_path, monkeypatch):
    from fit_model.workflow import Workflow
    path = tmp_path / 'broken.json'
    path.write_text('{"api_key": "fixture-secret",', encoding='utf-8')
    monkeypatch.setattr(agent_model, 'DEFAULT_CONFIG_PATH', path)
    workflow = Workflow(tmp_path / 'isolated.sqlite3', automatic_travel=False)
    status = workflow._agent_model.public_status()
    assert status['configured'] is False and 'fixture-secret' not in json.dumps(status)
    assert workflow.agent_overview('local-admin')['model'] == status


@pytest.mark.parametrize('content,finish', [
    ('   ', 'stop'), ('', 'stop'), (None, 'stop'), ('[]', 'stop'),
    ('{"fields":', 'stop'), ('{"fields":NaN}', 'stop'),
    (json.dumps(EMPTY_RESULT), 'length'), (json.dumps(EMPTY_RESULT), 'content_filter'),
    (json.dumps(EMPTY_RESULT), 'insufficient_system_resource'),
])
def test_blank_truncated_and_failed_completions_are_recoverable(monkeypatch, content, finish):
    model = ChatModel(endpoint='https://api.deepseek.com/chat/completions', model='deepseek-flash',
                      api_key='fixture-only-key', provider='deepseek')
    fake_provider(monkeypatch, {'choices': [{'finish_reason': finish, 'message': {'content': content}}]})
    with pytest.raises(ModelUnavailable, match='^MODEL_UNAVAILABLE$'):
        model.extract({'messages': []})


def test_provider_errors_are_sanitized(monkeypatch):
    class BrokenOpener:
        def open(self, *_args, **_kwargs):
            raise OSError('fixture-secret and raw provider diagnostic')
    monkeypatch.setattr(agent_model, 'build_opener', lambda *_: BrokenOpener())
    model = ChatModel(endpoint='https://api.deepseek.com/chat/completions', model='deepseek-flash',
                      api_key='fixture-secret', provider='deepseek')
    with pytest.raises(ModelUnavailable) as error:
        model.extract({'messages': []})
    assert str(error.value) == 'MODEL_UNAVAILABLE'


@pytest.mark.parametrize('endpoint', [
    'http://remote.example/chat/completions', 'https://user:pass@remote.example/chat/completions',
    'file:///private/credentials', 'https://[malformed',
])
def test_invalid_endpoint_never_reaches_transport(monkeypatch, endpoint):
    monkeypatch.setattr(agent_model, 'build_opener', lambda *_: pytest.fail('must not contact provider'))
    model = ChatModel(endpoint=endpoint, model='fixture', api_key='fixture-key')
    with pytest.raises(ModelUnavailable, match='^MODEL_UNAVAILABLE$'):
        model.extract({'messages': []})
