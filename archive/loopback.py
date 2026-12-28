"""HTTP transport for the local release rehearsal. No configurable host, proxies or credentials."""
from contextlib import contextmanager
import http.client
import os
import re
import stat
from urllib.parse import urlsplit, urlencode

import manifest

_REPO = "/chosenecho/weimingzi_archive"
_API = "/repos" + _REPO
_HOST = "127.0.0.1"
_LIMIT = 8 * 1024**2


def download_path(tag, name):
    manifest.tag_order(tag)
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", name):
        raise ValueError("附件名非法")
    return f"{_REPO}/releases/download/{tag}/{name}"


class StatusError(OSError):
    def __init__(self, status):
        super().__init__(f"本机模拟服务返回 HTTP {status}")
        self.status = status


def _local_path(path, port):
    if not path or "\\" in path or "#" in path or path.startswith("//") or any(ord(c) < 33 for c in path):
        raise ValueError("无效的本机请求路径")
    url = urlsplit(path)
    if url.scheme or url.netloc:
        if url.scheme != "http" or url.netloc != f"{_HOST}:{port}":
            raise ValueError("拒绝跳转到模拟服务以外的地址")
    if not url.path.startswith("/") or url.path.startswith("//"):
        raise ValueError("请求必须为本机绝对路径")
    return url.path + ("?" + url.query if url.query else "")


class _Body:
    """Count delivered entity bytes, including short reads before a failed request."""
    def __init__(self, client, response):
        self.client = client
        self.response = response
        self.status = response.status
        self.headers = response.headers

    def getheader(self, name, default=None):
        return self.response.getheader(name, default)

    def read(self, amt=None):
        try:
            data = self.response.read(amt)
        except http.client.IncompleteRead as exc:
            self.client.received += len(exc.partial)
            raise OSError("模拟下载被截断") from None
        self.client.received += len(data)
        return data


class Client:
    def __init__(self, port):
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("请提供本机模拟服务的端口号")
        self.port = port
        self.received = self.sent = 0

    @contextmanager
    def _request(self, method, path, *, payload=None, stream=None, headers=None):
        path = _local_path(path, self.port)
        conn = http.client.HTTPConnection(_HOST, self.port, timeout=30)
        try:
            if stream is None:
                conn.request(method, path, payload, headers or {})
            else:
                length = os.fstat(stream.fileno()).st_size
                conn.putrequest(method, path)
                conn.putheader("Content-Length", str(length))
                conn.putheader("Content-Type", "application/octet-stream")
                conn.endheaders()
                while length:
                    chunk = stream.read(min(length, 1024**2))
                    if not chunk:
                        raise OSError("本机上传源被截断")
                    conn.send(chunk)
                    self.sent += len(chunk)
                    length -= len(chunk)
                if stream.read(1):
                    raise OSError("本机上传源长度已变化")
            with conn.getresponse() as response:
                yield response
        except http.client.HTTPException:
            raise OSError("本机模拟服务的 HTTP 响应无效或中断") from None
        finally:
            conn.close()

    def _confirm(self):
        if self.json("GET", "/archive-simulation") != {"simulation": manifest.FORMAT}:
            raise ValueError("目标端口没有运行归档模拟服务")

    @staticmethod
    def _decode(response):
        if not 200 <= response.status < 300:
            raise StatusError(response.status)
        expected = response.length
        data = response.read(_LIMIT + 1)
        if len(data) > _LIMIT or (expected is not None and len(data) != expected):
            raise OSError("模拟 API 响应过大或被截断")
        return manifest.decode(data)

    def json(self, method, path, body=None):
        if method not in ("GET", "POST", "PATCH"):
            raise ValueError("模拟服务只支持查询、暂存和状态切换")
        if method != "GET":
            self._confirm()
        data = manifest.canonical(body) if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        with self._request(method, path, payload=data, headers=headers) as response:
            return self._decode(response)

    def upload(self, release_id, name, path):
        if type(release_id) is not int or release_id < 1:
            raise ValueError("模拟发布标识不合法")
        self._confirm()
        url = f"{_API}/releases/{release_id}/assets?" + urlencode({"name": name})
        path = manifest.direct(path)
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("只允许暂存普通文件")
        with path.open("rb") as stream, self._request("POST", url, stream=stream) as response:
            return self._decode(response)

    @contextmanager
    def open(self, path, start=None, length=None):
        """Resolve temporary locations afresh. Never store them in reports or exceptions."""
        headers = {"Accept": "application/octet-stream", "Accept-Encoding": "identity"}
        if start is not None or length is not None:
            if type(start) is not int or type(length) is not int or start < 0 or length <= 0:
                raise ValueError("无效下载范围")
            headers["Range"] = f"bytes={start}-{start + length - 1}"
        stable = current = _local_path(path, self.port)
        retried = False
        for _ in range(8):
            with self._request("GET", current, headers=headers) as response:
                if response.status in (301, 302, 303, 307, 308):
                    current = _local_path(response.getheader("Location"), self.port)
                    continue
                if current != stable and response.status in (403, 410) and not retried:
                    retried = True
                    current = stable
                    continue
                if response.status not in (200, 206):
                    raise StatusError(response.status)
                if (len(response.headers.get_all("Content-Length", [])) != 1
                        or response.length is None or response.getheader("Transfer-Encoding")
                        or response.getheader("Content-Encoding", "identity") != "identity"
                        or len(response.headers.get_all("Content-Range", [])) > 1):
                    raise OSError("模拟附件的传输头不明确")
                yield _Body(self, response)
                return
        raise OSError("模拟服务重定向次数超限")
