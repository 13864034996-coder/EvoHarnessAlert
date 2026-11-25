from unittest.mock import Mock, patch
from types import SimpleNamespace
import json

import pytest
import httpx

from app.core.config import Settings
from app.schemas.dtos import AiMessage
from app.services.ai import AiClient
from app.services.alerting import AlertIngestService


@pytest.mark.parametrize('terminal,success', [('response.completed',True),('response.failed',False),('response.incomplete',False),('[DONE]',False)])
def test_responses_stream_requires_complete_text(terminal, success):
    response = Mock()
    response.iter_lines.return_value = [
        'data: ' + json.dumps({'type':'response.output_text.delta','delta':'成功'}),
        'data: ' + (terminal if terminal == '[DONE]' else json.dumps({'type':terminal})),
    ]
    with patch('app.services.ai.httpx.Client') as client:
        client.return_value.__enter__.return_value.stream.return_value.__enter__.return_value = response
        ai = AiClient(Settings(ai_provider='openai',openai_wire_api='responses',openai_responses_stream=True))
        if success:
            assert ai.complete([]) == '成功'
        else:
            with pytest.raises(ValueError):
                ai.complete([])


def test_responses_protocol_and_output():
    settings = Settings(ai_provider='openai', openai_wire_api='responses', openai_responses_stream=False, openai_api_key='test-key', openai_base_url='https://example.test/v1/')
    response = Mock()
    response.json.return_value = {'status':'completed', 'output':[{'type':'reasoning'}, {'type':'message','content':[{'type':'output_text','text':'成功'}]}]}
    with patch('app.services.ai.httpx.post', return_value=response) as post:
        assert AiClient(settings).complete([AiMessage(role='user',content='测试')]) == '成功'
        assert post.call_args.args[0] == 'https://example.test/v1/responses'
        assert post.call_args.kwargs['json']['store'] is False


def test_responses_wraps_runtime_assistant_draft_as_user_input():
    settings = Settings(ai_provider='openai', openai_wire_api='responses', openai_api_key='test-key',
                        openai_base_url='https://example.test/v1')
    response = Mock()
    response.json.return_value = {'status':'completed','output':[{'type':'message','content':[{'type':'output_text','text':'回复'}]}]}
    with patch('app.services.ai.httpx.post', return_value=response) as post:
        AiClient(settings).complete([AiMessage(role='assistant',content='Prepared cautious draft')])
    request_input = post.call_args.kwargs['json']['input']
    assert [item['role'] for item in request_input] == ['system','user']
    assert 'Prepared cautious draft' in request_input[1]['content'][0]['text']


def test_responses_preserves_conversation_message_roles():
    settings = Settings(ai_provider='openai', openai_wire_api='responses', openai_api_key='test-key',
                        openai_base_url='https://example.test/v1')
    response = Mock()
    response.json.return_value = {'status':'completed','output':[{'type':'message','content':[{'type':'output_text','text':'回复'}]}]}
    messages = [AiMessage(role='system',content='System'),AiMessage(role='user',content='Question')]
    with patch('app.services.ai.httpx.post', return_value=response) as post:
        AiClient(settings).complete(messages)
    assert [item['role'] for item in post.call_args.kwargs['json']['input']] == ['system','user']


@pytest.mark.parametrize('data', [{'status':'incomplete'}, {'status':'completed','output':[]}])
def test_responses_rejects_incomplete_or_empty(data):
    response = Mock()
    response.json.return_value = data
    with patch('app.services.ai.httpx.post', return_value=response):
        with pytest.raises(ValueError):
            AiClient(Settings(ai_provider='openai',openai_wire_api='responses',openai_responses_stream=False)).complete([])


def test_responses_http_error_logs_only_allowlisted_fields(caplog):
    request = httpx.Request('POST', 'https://example.test/v1/responses')
    response = httpx.Response(400, request=request, json={
        'error': {
            'type': 'invalid_request_error',
            'code': 'unsupported_parameter',
            'param': 'max_output_tokens',
            'message': 'sensitive body text must not enter logs',
        }
    })
    with patch('app.services.ai.httpx.post', return_value=response):
        with pytest.raises(httpx.HTTPStatusError):
            AiClient(Settings(ai_provider='openai', openai_wire_api='responses',
                              openai_api_key='test-key', openai_base_url='https://example.test/v1')).complete([])
    assert 'provider_error_type=invalid_request_error' in caplog.text
    assert 'code=unsupported_parameter' in caplog.text
    assert 'param=max_output_tokens' in caplog.text
    assert 'sensitive body text' not in caplog.text


def test_responses_http_error_drops_unrecognized_error_fields(caplog):
    request = httpx.Request('POST', 'https://example.test/v1/responses')
    response = httpx.Response(400, request=request, json={
        'error': {'type': 'private prompt content', 'code': 'sensitive-value', 'param': 'secret'}
    })
    with patch('app.services.ai.httpx.post', return_value=response):
        with pytest.raises(httpx.HTTPStatusError):
            AiClient(Settings(ai_provider='openai', openai_wire_api='responses',
                              openai_api_key='test-key', openai_base_url='https://example.test/v1')).complete([])
    assert 'private prompt content' not in caplog.text
    assert 'sensitive-value' not in caplog.text
    assert 'param=secret' not in caplog.text
    assert 'status=400' in caplog.text


def test_responses_error_message_reduced_to_safe_category(caplog):
    request = httpx.Request('POST', 'https://example.test/v1/responses')
    response = httpx.Response(400, request=request, json={
        'error': {'type':'invalid_request_error',
                  'message':"Unsupported parameter 'max_output_tokens'; echoed private sample"}
    })
    with patch('app.services.ai.httpx.post', return_value=response):
        with pytest.raises(httpx.HTTPStatusError):
            AiClient(Settings(ai_provider='openai', openai_wire_api='responses',
                              openai_api_key='test-key', openai_base_url='https://example.test/v1')).complete([])
    assert 'class=unsupported_or_unknown_parameter' in caplog.text
    assert 'param=max_output_tokens' in caplog.text
    assert 'echoed private sample' not in caplog.text


def test_webhook_model_assessment_cached_and_failure_visible():
    alert = SimpleNamespace(id=1,title='测试告警',description='联系人 13812345678',severity='P1',alert_type='PROBLEM',status='FIRING')
    service = AlertIngestService(Mock(),Settings(ai_provider='openai'))
    result = {k:'待验证' for k in ['summary','impact','rootCauseHint','runbookHint']}
    with patch('app.services.alerting.AiClient.complete',return_value=json.dumps(result)) as call:
        first = service._assessment(alert,{}, {})
        assert first['modelStatus'] == 'SUCCESS'
        assert service._assessment(alert,{}, {}) is first
        assert call.call_count == 1
        assert '13812345678' not in str(call.call_args)
    alert.id = 2
    with patch('app.services.alerting.AiClient.complete',side_effect=ValueError('secret')):
        result = service._assessment(alert,{}, {})
        assert result['modelStatus'] == 'FALLBACK'
        assert result['modelError'] == 'ValueError'
        assert 'secret' not in str(result)
