"""Configured server-side OpenAI JSON adapter. No keys enter the browser."""
import json
import os
import urllib.request
import urllib.error
import socket

class ProviderError(RuntimeError):
    def __init__(self,code,message):super().__init__(message);self.code=code

OPENAI_URL='https://api.openai.com/v1'

def base_url():
    """Round 104b (Jefe: "should i use the latest kimi model"). Any chat
    completions host that speaks the OpenAI shape: OPENAI_API_KEY stays the
    key, SEPT_OPTIMIZATION_BASE_URL picks the host (Moonshot's Kimi is
    https://api.moonshot.ai/v1). Unset means OpenAI, unchanged."""
    return (os.environ.get('SEPT_OPTIMIZATION_BASE_URL') or OPENAI_URL).rstrip('/')

# Round 104c (Jefe: "one feature defaults at a specific model and the other
# defaults at another model ... its in the backend"). Every call names its
# job in inputs['analysis_kind']; the job maps to a feature, and a feature
# may carry its own model, host and key in the environment:
#   SEPT_MODEL_COPY, SEPT_BASE_URL_COPY, SEPT_API_KEY_COPY
# Anything unset falls back to SEPT_OPTIMIZATION_MODEL,
# SEPT_OPTIMIZATION_BASE_URL and OPENAI_API_KEY. The model name never leaves
# this module: replies carry the parsed content and errors carry an HTTP
# code, so no page, client facing or not, can show which model answered.
FEATURES={
    'ad_copy':'COPY',
    'message_match':'MESSAGE_MATCH','message_match_assets':'MESSAGE_MATCH',
    'message_match_build':'MESSAGE_MATCH',
    'page_audit':'PAGE_AUDIT',
    'search_terms':'SEARCH_TERMS','keywords':'SEARCH_TERMS',
    'context_scan':'CONTEXT_SCAN',
    # Round 601: the check in note drafted from a client's quiet report opens.
    'checkin_note':'CHECKIN',
}

def feature_of(inputs):
    return FEATURES.get(str((inputs or {}).get('analysis_kind') or ''),'')

def route(inputs):
    """(feature, model, host, key) for this call, with the fallbacks applied."""
    feature=feature_of(inputs)
    pick=lambda name,default: (os.environ.get(f'{name}_{feature}') if feature else None) or default
    model=pick('SEPT_MODEL',os.environ.get('SEPT_OPTIMIZATION_MODEL'))
    host=(pick('SEPT_BASE_URL',os.environ.get('SEPT_OPTIMIZATION_BASE_URL')) or OPENAI_URL).rstrip('/')
    key=pick('SEPT_API_KEY',os.environ.get('OPENAI_API_KEY'))
    return feature,model,host,key

# Round 673: the host app sets USAGE_SINK(feature, usage) to write one row
# per answered call. usage is the provider's own token counts, whole numbers
# only; the model name never leaves this module. A sink that fails never
# fails the call.
USAGE_SINK=None
USAGE_FIELDS=('prompt_tokens','completion_tokens','total_tokens')
# Review R673-B2: work that runs outside a client's page (the Brain's
# context scan, the Message Match worker) names its client with scoped(slug),
# so its rows are counted to the right agency.
import contextlib
import contextvars
SCOPE=contextvars.ContextVar('ai_usage_scope',default='')

@contextlib.contextmanager
def scoped(slug):
    token=SCOPE.set(str(slug or ''))
    try:
        yield
    finally:
        SCOPE.reset(token)

def usage_of(raw):
    """The provider's token counts as whole numbers (0 when absent or odd)."""
    out={}
    for name in USAGE_FIELDS:
        try:
            value=int((raw or {}).get(name) or 0)
        except (TypeError,ValueError,AttributeError):
            value=0
        out[name]=value if 0<=value<10**9 else 0
    if not out['total_tokens']:
        out['total_tokens']=out['prompt_tokens']+out['completion_tokens']
    return out

def _record_usage(feature,raw):
    sink=USAGE_SINK
    if sink is None:
        return
    try:
        sink(feature or 'other',usage_of(raw),SCOPE.get())
    except Exception:  # noqa: BLE001 - metering never fails a model call
        pass

def generate(system, inputs):
    feature,model,host,key=route(inputs)
    if not key or not model:
        raise ProviderError('provider_configuration','Configure OPENAI_API_KEY and SEPT_OPTIMIZATION_MODEL.')
    limit=12000 if inputs.get('analysis_kind')=='message_match_assets' else 4000
    payload={'model':model,'response_format':{'type':'json_object'},'messages':[
                 {'role':'system','content':system},
                 {'role':'user','content':json.dumps(inputs,allow_nan=False)}]}
    if host==OPENAI_URL:
        payload['store']=False; payload['max_completion_tokens']=limit
    else:
        # The two OpenAI only fields. A compatible host may refuse an
        # unknown field outright, so they are not sent to one.
        payload['max_tokens']=limit
    body=json.dumps(payload).encode()
    request=urllib.request.Request(host+'/chat/completions',data=body,
        headers={'Authorization':'Bearer '+key,'Content-Type':'application/json'})
    try:
        with urllib.request.urlopen(request,timeout=90 if inputs.get('analysis_kind')=='message_match_assets' else 45) as response:
            result=json.loads(response.read(1_000_000))
    except urllib.error.HTTPError as exc:
        code={401:'provider_auth',403:'provider_access',429:'provider_rate_limit'}.get(exc.code,'provider_http')
        raise ProviderError(code,f'Model provider returned HTTP {exc.code}.') from exc
    except (TimeoutError,socket.timeout) as exc:
        raise ProviderError('provider_timeout','Model request timed out.') from exc
    except urllib.error.URLError as exc:
        raise ProviderError('provider_network','Model provider connection failed.') from exc
    # Round 673 (circles audit Oct 31, rank 10): every answered call is
    # metered, refused or not, because the provider bills for it either way.
    _record_usage(feature,result.get('usage') if isinstance(result,dict) else None)
    choice=result['choices'][0]
    if choice.get('finish_reason')!='stop' or choice['message'].get('refusal'):
        raise ProviderError('provider_incomplete','Model refused or returned incomplete output.')
    return json.loads(choice['message']['content'])
