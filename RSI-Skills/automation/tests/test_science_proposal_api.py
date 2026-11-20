import json
from types import SimpleNamespace as NS

import httpx
import pytest
from openai import APIStatusError

from automation.runner import science_proposal_api as api
from automation.runner import openai_retry
from automation.tests.test_science_proposal_review import result


def message(text, phase=None, status='completed'):
    return NS(type='message', role='assistant', status=status, phase=phase,
              content=[NS(type='output_text', text=text)])


def response(*items, status='completed'):
    return NS(status=status, output=list(items), error=None,
              model_dump_json=lambda: json.dumps({'status':status}))


def test_final_message_not_concatenated_commentary():
    expected = result()
    assert api.parse_response(response(message('I will search.', 'commentary'),
        NS(type='web_search_call'), message(json.dumps(expected), 'final_answer'))) == expected
    assert api.parse_response(response(message('I will search.'), message(json.dumps(expected)))) == expected


@pytest.mark.parametrize('reply', [
    response(message('prefix '+json.dumps(result()))),
    response(message(json.dumps(result())), status='incomplete'),
    response(message(json.dumps(result()), 'commentary')),
    response(message(json.dumps(result()), 'final_answer'), message(json.dumps(result()), 'final_answer')),
    response(),
])
def test_no_partial_or_ambiguous_review_pass(reply):
    with pytest.raises(api.ReviewIncomplete):
        api.parse_response(reply)


def test_refusal_cannot_become_reject():
    reply=response(NS(type='message', content=[NS(type='refusal',refusal='Service declined review.')]))
    with pytest.raises(api.ReviewIncomplete) as caught:
        api.parse_response(reply)
    assert caught.value.kind == 'provider_refusal'


def stage(tmp_path):
    run=tmp_path/'run'; run.mkdir()
    (run/'proposal.json').write_text(json.dumps({'title':'fixture','body':'all content'}))
    (run/'science-contract.yaml').write_text('exact contract')
    (run/'evidence-index.json').write_text('[]')
    return tmp_path


def test_request_preserves_policy_and_complete_input(tmp_path):
    request=api.review_request(stage(tmp_path))
    assert request['model']=='gpt-6.1-sol'
    assert request['reasoning']=={'effort':'xhigh'}
    assert request['tool_choice']=='required'
    assert request['store'] is False
    assert request['max_output_tokens']==32768
    data=json.loads(request['input'][0]['content'][0]['text'])
    assert list(data)[0] == 'research_purpose'
    assert 'nonprofit scientific research' in data['research_purpose']
    assert 'OpenAI and other model developers' in data['research_purpose']
    assert data['science_contract']=='exact contract'
    assert data['proposal']['body']=='all content'
    assert request['text']['format']['strict'] is True
    assert len(request['text']['format']['schema']['properties']['gates']['properties'])==8


def test_validated_response_written_but_invalid_result_never_reused(tmp_path):
    workspace=stage(tmp_path)
    controller=tmp_path/'controller'
    client=NS(responses=NS(create=lambda **_: response(message(json.dumps(result())))))
    assert api.run_review(workspace,controller,client=client)==result()
    assert (controller/'proposal-review.json').exists()
    client.responses.create=lambda **_: response(message('not JSON'))
    with pytest.raises(api.ReviewIncomplete):
        api.run_review(workspace,controller,client=client)
    assert not (controller/'proposal-review.json').exists()


def service_error(status,code):
    return APIStatusError('service failure',response=httpx.Response(status,request=httpx.Request('POST','https://example.test/responses')),
                          body={'code':code,'message':'Service details'})


@pytest.mark.parametrize('status,code,kind,retry', [
 (401,'invalid_api_key','provider_authentication',False),
 (429,'insufficient_quota','provider_quota',False),
 (500,'content_policy_violation','provider_refusal',False),
 (503,'server_error','provider_transient',True),
 (429,'rate_limit_exceeded','provider_transient',True),
 (400,'invalid_request_error','provider',False),
])
def test_service_diagnostics_and_retry_boundary(tmp_path,monkeypatch,status,code,kind,retry):
    error=service_error(status,code)
    api.record_failure(tmp_path,error)
    diagnostic=json.loads((tmp_path/'workflow-error.json').read_text())
    assert diagnostic['failure_kind']==kind
    assert diagnostic['service_message']=='Service details'
    monkeypatch.setattr(openai_retry.time,'monotonic',lambda:0)
    assert (openai_retry._retry_wait(error,0,1800) is not None)==retry


def test_images_are_actual_api_inputs(tmp_path):
    stage(tmp_path)
    evidence=tmp_path/'run/evidence';evidence.mkdir()
    (evidence/'image.png').write_bytes(b'png fixture')
    (tmp_path/'run/evidence-index.json').write_text(json.dumps([{'status':'available','kind':'image','path':'run/evidence/image.png','source':'https://example.test/figure'}]))
    assert api.build_input(tmp_path)[0]['content'][-1]['image_url'].startswith('data:image/png;base64,')


def test_quota_type_without_code_matches_general_retry_diagnostic(tmp_path, monkeypatch):
    error = APIStatusError("service failure", response=httpx.Response(429,
        request=httpx.Request("POST","https://example.test/responses")),
        body={"type":"insufficient_quota", "message":"Quota exhausted"})
    api.record_failure(tmp_path,error)
    assert json.loads((tmp_path/"workflow-error.json").read_text())["failure_kind"] == "provider_quota"
    monkeypatch.setattr(openai_retry.time,"monotonic",lambda:0)
    assert openai_retry._retry_wait(error,0,1800) is None

@pytest.mark.parametrize('benchmark', [False, True])
def test_only_selected_route_policy_reaches_model(tmp_path, benchmark):
    workspace=stage(tmp_path)
    body='| Task Type | Domain | AI4Sci |\n| Task Type | Involves model training | No |\n'
    if benchmark:
        body += '| Science | Track | benchmark |\n'
    else:
        body += '> | Science | Track | benchmark |\n'
    (workspace/'run/proposal.json').write_text(json.dumps({'title':'fixture','body':body}))
    request=api.review_request(workspace)
    text=request['instructions']
    if benchmark:
        assert '# Benchmark proposal review' in text
        assert '# Scientific Discovery proposal review' not in text
        assert 'Reconstruction:' not in text
        assert 'General-format proposal' in text
    else:
        assert '# Scientific Discovery proposal review' in text
        assert '# Benchmark proposal review' not in text
        assert 'Reconstruction:' in text
        assert 'complete six-block contract' in text
    assert len(request['text']['format']['schema']['properties']['gates']['properties']) == 8


def test_route_policy_copies_match_portable_skills():
    for route in ('discovery', 'benchmark'):
        assert (api.ROOT/f'rubrics/science-proposal-{route}.md').read_bytes() == (
            api.ROOT/f'.agents/skills/rsi-proposal-interview/references/proposal-review-{route}.md').read_bytes()


def test_repeated_502_keeps_primary_model_while_fallback_paused(tmp_path, monkeypatch):
    monkeypatch.setattr(openai_retry.time, 'sleep', lambda _: None)
    calls = []
    def create(**request):
        calls.append((request['model'], request['reasoning']))
        if len(calls) <= 4:
            raise service_error(502, 'upstream_error')
        return response(message(json.dumps(result())))
    metadata = {}
    assert api.run_review(stage(tmp_path), tmp_path/'controller',
        client=NS(responses=NS(create=create)), metadata=metadata) == result()
    assert calls == [(api.MODEL, {'effort': api.EFFORT})] * 5
    assert metadata == {'model': api.MODEL, 'reasoning_effort': api.EFFORT}
