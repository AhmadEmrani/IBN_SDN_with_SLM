"""HTTP client only; no policy or safety decisions on the client side."""
import json
import os
from urllib.request import Request, urlopen, build_opener, ProxyHandler
from urllib.error import HTTPError, URLError
from uuid import uuid4


class APIError(RuntimeError):
    pass


class API:
    def __init__(self, base=None, requester='local-lab'):
        self.base = (base or os.getenv('LLNET_CLI_API', 'http://127.0.0.1:8000')).rstrip('/')
        self.requester = requester
        self.opener = build_opener(ProxyHandler({}))

    def request(self, path, method='GET', body=None, *, key=None, revision=None, timeout=20):
        headers = {'Content-Type': 'application/json', 'X-Client-Id': self.requester}
        if key:
            headers['Idempotency-Key'] = key
        if revision is not None:
            headers['If-Match'] = str(revision)
        req = Request(self.base + path, data=json.dumps(body).encode() if body is not None else None,
                      headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=timeout) as response:
                return json.load(response)
        except HTTPError as exc:
            raise APIError(f'HTTP {exc.code}: {exc.read().decode(errors="replace")}') from None
        except (URLError, OSError, ValueError) as exc:
            raise APIError(str(exc)) from None

    def create(self, text, network, execution_mode):
        return self.request('/api/v1/workflows/intents', 'POST', {'text': text, 'network_id': network,
                            'execution_mode': execution_mode}, key=uuid4().hex)

    def workflow(self, intent_id, suffix='', method='GET', body=None, timeout=20):
        return self.request('/api/v1/workflows/intents/' + intent_id + suffix, method, body, timeout=timeout)
