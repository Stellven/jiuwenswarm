"""One public, read-only search using the Factory's structured providers."""
import json
import sys
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))


def public_get(method, url, *, headers, timeout):
    import requests
    target = urlsplit(url)
    routes = {('html.duckduckgo.com', '/html/'), ('r.jina.ai', '/https://duckduckgo.com/html/')}
    if method != 'GET' or target.scheme != 'https' or (target.netloc, target.path) not in routes:
        raise ValueError('Unauthorized public search destination')
    with requests.Session() as session:
        # No inherited proxies, credentials, CA overrides, redirects or unrelated domains.
        session.trust_env = False
        response = session.get(url, headers=headers, timeout=timeout, verify=True, allow_redirects=False)
        if 300 <= response.status_code < 400:
            raise ValueError('Unexpected search provider redirect')
        return response


def search_web(query):
    terms = json.loads(Path(__file__).with_name('web-search-policy.json').read_text())['public_terms']
    words = set(query.split(' '))
    canonical = ' '.join(t for t in terms if t in words)
    if not canonical or canonical != query:
        return dict(status='rejected', provider='factory_free_search', results=[],
                    error='Expected canonical public research terms.')
    from jiuwenswarm.agents.harness.common.tools.search_tools import run_free_search_structured
    provider, rows = run_free_search_structured(query, max_results=5, timeout_seconds=6,
                                                ddg_only_transport=public_get)
    results = []
    for row in rows:
        url = row['url']
        if len(url) > 512 or urlsplit(url).scheme not in ('http', 'https'):
            continue
        results.append(dict(title=row['title'][:160], url=url, snippet=row['snippet'][:280]))
    return dict(provider=provider, results=results, status='ok' if results else 'empty')


if __name__ == '__main__':
    try:
        report = search_web(json.load(sys.stdin)['query'])
    except Exception as exc:
        # HTTP exceptions may contain proxy credentials. Publish only their class.
        report = dict(status='unavailable', provider='factory_free_search', results=[],
                      error='Search provider did not return results (' + type(exc).__name__ + ').')
    print('RSI_SEARCH ' + json.dumps(report, ensure_ascii=False), flush=True)
