"""Small fixture-client library. A verified SSH forward terminates on loopback."""

import http.client
import json
from urllib.parse import quote

from .journal import check_name


class Client:
    def __init__(self, port, token, timeout=30):
        self.port, self.token, self.timeout = port, token, timeout

    def open(self, path, body=None, offset=0):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=self.timeout)
        headers = {"Authorization": "Bearer " + self.token}
        if offset:
            headers["Range"] = f"bytes={offset}-"
        raw = None if body is None else json.dumps(body, allow_nan=False).encode()
        try:
            conn.request("GET" if body is None else "POST", "/v1/" + path, raw, headers)
            response = conn.getresponse()
            if response.status != (206 if offset else 200):
                detail = response.read(1024).decode(errors="replace")
                response.close()
                raise ValueError(f"HTTP {response.status}: {detail}")
            if offset and not response.getheader("Content-Range", "").startswith(f"bytes {offset}-"):
                response.close()
                raise ValueError("Server did not resume at the requested offset")
            return response
        finally:
            conn.close()  # HTTPResponse owns the remaining file handle.

    def json(self, path, body=None):
        with self.open(path, body) as response:
            raw = response.read(8 * 1024 * 1024 + 1)
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError("Oversized control reply")
        return json.loads(raw)

    def artifact(self, attempt, name, offset=0):
        return self.open(f"jobs/{check_name(attempt)}/files/{quote(name)}", offset=offset)
