from backend.tools import general
import pytest
from general_agent_tools import web_search
from tests.test_general_agent_web_tools import FakeClient, FakeResponse


def client():
    html=''.join(f'<a class="result__a" href="https://example.test/{i}">Result {i}</a>' for i in range(13))
    return FakeClient(FakeResponse(html.encode(),headers={'content-type':'text/html'}))


def test_all_admitted_search_results_have_continuation():
    http=client()
    page=web_search('sample',client=http,max_results=5)
    rows=list(page['results'])
    while page['hasMore']:
        request=page['nextRequest']
        page=web_search(request['query'],client=http,max_results=request['maxResults'],
                        offset=request['offset'])
        rows.extend(page['results'])
    assert [row['title'] for row in rows]==[f'Result {i}' for i in range(13)]
    assert page['nextRequest'] is None


def test_continuation_reads_current_search_results():
    http = client()
    first = web_search('dynamic-sample', client=http, max_results=5)
    http.response.content += b'<a class="result__a" href="https://example.test/new">New result</a>'

    request = first['nextRequest']
    page = web_search(request['query'], client=http, max_results=request['maxResults'],
                      offset=request['offset'])

    assert [row['title'] for row in page['results']] == ['Result 5', 'Result 6', 'Result 7', 'Result 8', 'Result 9']
    assert len(http.calls) == 2 and page["totalCount"] == 14


def test_new_query_and_live_continuation_are_independent():
    http=client()
    first=web_search('sample',client=http,max_results=5)
    different=web_search('different',client=http,offset=5)
    assert different['query']=='different' and different['results'][0]['title']=='Result 5'
    http.response.content+=b'<a class="result__a" href="https://example.test/new">New</a>'
    request=first['nextRequest']
    page=web_search(request['query'],client=http,max_results=request['maxResults'],
                    offset=request['offset'])
    assert [row['title'] for row in page['results']]==['Result 5','Result 6','Result 7','Result 8','Result 9']
    assert len(http.calls)==3 and page["totalCount"]==14


def test_offset_reads_without_prior_cached_search():
    http=client()
    page=web_search('fresh-query',client=http,max_results=5,offset=5)
    assert page['results'][0]['title']=='Result 5'
    assert len(http.calls)==1

def test_registered_search_adapter_forwards_continuation(monkeypatch):
    from backend.host import composition
    html = ''.join(f'<a class="result__a" href="https://example.test/{i}">Result {i}</a>' for i in range(7))
    http = FakeClient(FakeResponse(html.encode(), headers={"content-type": "text/html"}))
    monkeypatch.setattr(general, "general_web_search", lambda query, **kwargs: web_search(query, client=http, **kwargs))
    handler = composition.AGENT_GATEWAY._tools["vrcforge_web_search"].handler
    first = handler({"query": "sample", "maxResults": 5})
    second = handler(first["nextRequest"])
    assert [row["title"] for row in second["results"]] == ["Result 5", "Result 6"]
    assert not second["hasMore"]
