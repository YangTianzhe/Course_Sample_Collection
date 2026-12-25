"""Canvas requests. Only send the bearer token to the configured origin."""

from urllib.parse import urlsplit

import requests

BASE = "https://oc.sjtu.edu.cn"


class InvalidToken(ValueError):
    pass


class Canvas:
    def __init__(self, token: str):
        self._headers = {"Authorization": f"Bearer {token}"}

    def get(self, url: str) -> requests.Response:
        if urlsplit(url).scheme != "https":
            raise ValueError("仅支持 HTTPS")
        headers = self._headers if url.startswith(BASE + "/") else {}
        response = requests.get(url, headers=headers, timeout=60, allow_redirects=False)
        if response.status_code == 401 and headers:
            raise InvalidToken("Canvas HTTP 401")
        if response.status_code != 200 and not response.is_redirect:
            raise ValueError(f"HTTP {response.status_code}")
        return response

    def api(self, url: str) -> requests.Response:
        response = self.get(url)
        if response.is_redirect:
            raise ValueError("Canvas API 返回重定向，请检查凭据")
        return response

    def profile(self) -> dict:
        return self.api(f"{BASE}/api/v1/users/self/profile").json()

    def items(self, path: str, include: str | None = None) -> list[dict]:
        endpoint = f"{BASE}/api/v1/{path}?"
        url = endpoint + "per_page=100"
        if include:
            url += f"&include[]={include}"
        seen = set()
        items = {}
        while url:
            if not url.startswith(endpoint) or url in seen:
                raise ValueError("Canvas 分页地址异常")
            seen.add(url)
            response = self.api(url)
            page = response.json()
            if not isinstance(page, list):
                raise ValueError("Canvas 未返回列表")
            items.update((row["id"], row) for row in page)
            url = response.links.get("next", {}).get("url")
        return list(items.values())

    def download(self, url: str) -> bytes:
        for _ in range(6):
            response = self.get(url)
            if not response.is_redirect:
                return response.content
            next_request = response.next
            if next_request is None or not next_request.url:
                raise ValueError("附件重定向缺少目标地址")
            url = next_request.url
        raise ValueError("附件重定向过多")

