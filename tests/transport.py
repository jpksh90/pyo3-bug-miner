"""Adapters that let the offline fake worlds (requests-session style) back the githubkit-based GitHubClient."""
import json

import httpx


def transport_for(world) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url.copy_with(query=None))
        body = json.loads(request.content) if request.content else None
        r = world.request(request.method, url, params=dict(request.url.params), json=body, headers=dict(request.headers))
        return httpx.Response(r.status_code, content=r.text.encode(), headers=r.headers)

    return httpx.MockTransport(handler)
