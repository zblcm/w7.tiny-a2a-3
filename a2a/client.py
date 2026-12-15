"""通过 Unix socket 访问本机 daemon 的异步和同步 SDK."""

import asyncio
from functools import wraps
import os
from pathlib import Path
from urllib.parse import quote

import aiohttp

from .identity import Endpoint, current_endpoint, default_socket_path


class A2AError(Exception):
    def __init__(self, message, *, code="transport", status=None):
        super().__init__(message)
        self.code = code
        self.status = status


def _selectors(value):
    if value is None:
        return []
    if isinstance(value, (str, Endpoint)):
        return [str(value)]
    return [str(v) if isinstance(v, Endpoint) else v for v in value]


class AsyncClient:
    def __init__(self, socket_path=None, endpoint=None, *, env=None):
        self.env = os.environ if env is None else env
        self.socket_path = socket_path or default_socket_path()
        ep = current_endpoint(self.env) if endpoint is None else Endpoint.parse(str(endpoint))
        self.endpoint = str(ep) if ep else None

    async def _http(self, session, path, payload, *, get=False):
        options = {"params": payload} if get else {"json": payload}
        async with session.request("GET" if get else "POST", "http://localhost" + path, **options) as resp:
            if resp.content_type != "application/json":
                raise A2AError(f"daemon 响应异常: HTTP {resp.status} {await resp.text()}", status=resp.status)
            result = await resp.json()
            if resp.status >= 400:
                raise A2AError(result["message"], code=result["code"], status=resp.status)
            return result

    def _credentials(self, address=None, csrf_token=None, agentapi_exe=None):
        return {"address": address or self.env.get("ANTIGRAVITY_LS_ADDRESS"),
                "csrfToken": csrf_token or self.env.get("ANTIGRAVITY_CSRF_TOKEN"),
                "agentapiExe": agentapi_exe or self.env.get("ANTIGRAVITY_AGENTAPI_EXE")}

    async def _request(self, path, *, get=False, **payload):
        headers = {"X-A2A-Cwd": quote(os.getcwd())}
        if self.endpoint:
            headers["X-A2A-Endpoint"] = self.endpoint
        connector = aiohttp.UnixConnector(path=self.socket_path)
        try:
            async with aiohttp.ClientSession(connector=connector, headers=headers,
                                             timeout=aiohttp.ClientTimeout(total=60)) as session:
                # 同一请求使用同一连接同步凭证. 纯本地查询不会进入这里.
                if path == "agy-sync":
                    return await self._http(session, "/local/harnesses/agy", payload)
                creds = self._credentials()
                if creds["address"] and creds["csrfToken"]:
                    await self._http(session, "/local/harnesses/agy", creds)
                return await self._http(session, "/v1/" + path, payload, get=get)
        except (aiohttp.ClientError, OSError) as exc:
            raise A2AError(f"无法完成 daemon 请求 ({self.socket_path}): {exc!r}") from exc

    async def whoami(self, *, local_only: bool = False) -> dict:
        if local_only:
            return {"endpoint": self.endpoint}
        return await self._request("whoami", get=True)

    async def get_name(self, target: str | Endpoint = "self") -> str | None:
        return await self._request("name/get", target=str(target))

    async def my_name(self) -> str | None:
        return await self.get_name()

    async def my_twin(self, *, inspect: bool = True, full: bool = False) -> dict | None:
        return await self._request("twin", get=True, inspect="true" if inspect else "false",
                                   **({"full": "true"} if full else {}))

    async def twin_endpoint(self) -> str | None:
        twin = await self.my_twin(inspect=False)
        return twin["endpoint"] if twin else None

    async def resolve(self, selector: str | Endpoint) -> list[str]:
        return await self._request("resolve", selector=str(selector))

    async def set_name(self, name: str, target: str | Endpoint | None = None, *, force: bool = False) -> dict:
        return await self._request("name/set", name=name, target="self" if target is None else str(target), force=force)

    async def remove_name(self, target: str | Endpoint | None = None) -> dict:
        return await self._request("name/rm", target="self" if target is None else str(target))

    async def set_group(self, group_id: str, members: list[str]) -> dict:
        return await self._request("group/set", group_id=group_id, members=members)

    async def remove_group(self, group_id: str) -> dict:
        return await self._request("group/rm", group_id=group_id)

    async def groups(self) -> dict[str, list[str]]:
        return await self._request("groups", get=True)

    async def bind_twin(self, target: str | Endpoint, *, replace: bool = False) -> dict:
        return await self._request("twin/bind", target=str(target), replace=replace)

    async def unbind_twin(self) -> dict:
        return await self._request("twin/unbind")

    async def archive_twin(self, *, force: bool = False) -> dict:
        return await self._request("archive", twin_only=True, force=force)

    async def spawn_twin(self, *, prompt: str | None = None, model: str | None = None, effort: str | None = None,
                         harness: str | None = None, cwd: str | Path | None = None,
                         name: str | None = None, replace: bool = False) -> dict:
        return await self.spawn(harness=harness, prompt=prompt, model=model, effort=effort, cwd=cwd,
                                name=name, as_twin=True, replace_twin=replace)

    async def spawn(self, *, harness: str | None, prompt: str | None = None, model: str | None = None,
                    effort: str | None = None, cwd: str | Path | None = None, name: str | None = None,
                    as_twin: bool = False, replace_twin: bool = False) -> dict:
        options = {} if cwd is None else {"cwd": str(Path(cwd).expanduser().resolve())}
        return await self._request("spawn", harness=harness, prompt=prompt, model=model, effort=effort,
                                   name=name, as_twin=as_twin, replace_twin=replace_twin, **options)

    async def send(self, body: str, *, to: list[str] | str | None = None, cc: list[str] | str | None = None) -> dict:
        return await self._request("send", body=body, to=_selectors(to), cc=_selectors(cc))

    async def status(self, *targets: str) -> dict:
        return await self._request("status", targets=_selectors(targets))

    async def models(self, *, harness: str | None = None) -> dict:
        return await self._request("models", get=True, **({"harness": harness} if harness is not None else {}))

    async def meter(self, *, refresh: bool = False) -> dict:
        if type(refresh) is not bool:
            raise ValueError("refresh 必须是布尔值")
        return await self._request("meter", get=True, refresh="true" if refresh else "false")

    async def archive(self, *targets: str, force: bool = False, alone: bool = False) -> dict:
        return await self._request("archive", targets=_selectors(targets), force=force, alone=alone)

    async def gc(self) -> dict:
        return await self._request("gc")

    async def set_alarm(self, *, every: str | None = None, count: int | None = None,
                        until: str | None = None, delay: str | None = None, at: str | None = None,
                        message: str | None = None, to: str | Endpoint | None = None, wild: bool = False) -> dict:
        return await self._request("alarm/set", to=None if to is None else str(to), body=message,
                                   every=every, count=count, until=until, delay=delay, at=at, wild=wild)

    async def alarms(self, *, to: str | Endpoint | None = None, all: bool = False) -> list[dict]:
        return await self._request("alarms", to=None if to is None else str(to), all=all)

    async def cancel_alarm(self, *ids: str, to: str | Endpoint | None = None, all: bool = False) -> dict:
        return await self._request("alarm/cancel", ids=list(ids),
                                   to=None if to is None else str(to), all=all)

    async def sync_agy_credentials(self, *, address: str | None = None, csrf_token: str | None = None,
                                   agentapi_exe: str | None = None) -> dict:
        return await self._request("agy-sync", **self._credentials(address, csrf_token, agentapi_exe))


def _sync(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        return asyncio.run(method(self._async, *args, **kwargs))
    return call


class Client:
    """同步入口与 AsyncClient 共享签名和序列化逻辑. 事件循环内请用 AsyncClient."""

    def __init__(self, socket_path=None, endpoint=None, *, env=None):
        self._async = AsyncClient(socket_path, endpoint, env=env)
        self.endpoint = self._async.endpoint

    whoami = _sync(AsyncClient.whoami)
    get_name = _sync(AsyncClient.get_name)
    my_name = _sync(AsyncClient.my_name)
    my_twin = _sync(AsyncClient.my_twin)
    twin_endpoint = _sync(AsyncClient.twin_endpoint)
    resolve = _sync(AsyncClient.resolve)
    set_name = _sync(AsyncClient.set_name)
    remove_name = _sync(AsyncClient.remove_name)
    set_group = _sync(AsyncClient.set_group)
    remove_group = _sync(AsyncClient.remove_group)
    groups = _sync(AsyncClient.groups)
    bind_twin = _sync(AsyncClient.bind_twin)
    unbind_twin = _sync(AsyncClient.unbind_twin)
    archive_twin = _sync(AsyncClient.archive_twin)
    spawn_twin = _sync(AsyncClient.spawn_twin)
    spawn = _sync(AsyncClient.spawn)
    send = _sync(AsyncClient.send)
    status = _sync(AsyncClient.status)
    models = _sync(AsyncClient.models)
    meter = _sync(AsyncClient.meter)
    archive = _sync(AsyncClient.archive)
    gc = _sync(AsyncClient.gc)
    set_alarm = _sync(AsyncClient.set_alarm)
    alarms = _sync(AsyncClient.alarms)
    cancel_alarm = _sync(AsyncClient.cancel_alarm)
    sync_agy_credentials = _sync(AsyncClient.sync_agy_credentials)
