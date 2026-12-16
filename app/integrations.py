"""External read-only adapters. No adapter writes into DingTalk or bi_center."""
from __future__ import annotations

import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import quote, urlsplit
import httpx

from . import genre as genre_mod
from .config import Settings, get_settings
from .http_client import outbound_client
from .api_usage import reserve_call


class IntegrationError(RuntimeError):
    def __init__(self, code: str, message: str, status_code: int = 503):
        super().__init__(message)
        self.code, self.status_code = code, status_code


class DingtalkClient:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._shared_http = None

    @asynccontextmanager
    async def reuse_http(self):
        """A scan slice reuses TCP/TLS connections and closes them on every exit."""
        async with outbound_client(self.settings, timeout=20) as client:
            self._shared_http = client
            try:
                yield
            finally:
                self._shared_http = None

    async def _request(self, method, url, **kwargs):
        if self._shared_http is not None:
            return await self._shared_http.request(method, url, **kwargs)
        async with outbound_client(self.settings, timeout=20) as client:
            return await client.request(method, url, **kwargs)

    def configured(self) -> bool:
        return bool(self.settings.dingtalk_app_key and self.settings.dingtalk_app_secret)

    async def _token_value(self) -> str:
        if not self.configured():
            raise IntegrationError("dingtalk_not_configured", "缺少 DINGTALK_APP_KEY 或 DINGTALK_APP_SECRET。")
        from .dingtalk_tokens import access_token
        return await access_token(self.settings, self._fetch_token)

    async def _fetch_token(self):
        reserve_call(self.settings, "oauth.accessToken")
        response = await self._request("POST",
                "https://api.dingtalk.com/v1.0/oauth2/accessToken",
                json={"appKey": self.settings.dingtalk_app_key, "appSecret": self.settings.dingtalk_app_secret},
            )
        if response.is_error:
            raise IntegrationError("dingtalk_token_failed", "钉钉应用 token 获取失败。", response.status_code)
        payload = response.json()
        token = payload.get("accessToken", "") if isinstance(payload, dict) else ""
        if not isinstance(token, str) or not token:
            raise IntegrationError("dingtalk_token_invalid", "钉钉 token 响应缺少 accessToken。")
        try:
            return token, max(0, int(payload.get("expireIn", 7200)))
        except (TypeError, ValueError, OverflowError):
            raise IntegrationError("dingtalk_token_invalid", "钉钉令牌有效期异常。", 502) from None

    async def _get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        interface = {"/wiki/nodes": "wiki.nodes", "/wiki/workspaces": "wiki.workspaces"}.get(path, "wiki.workspaceDetail")
        reserve_call(self.settings, interface)
        token = await self._token_value()
        # httpx serializes None as an empty string; DingTalk rejects e.g. nextToken= with HTTP 400.
        cleaned = {key: value for key, value in params.items() if value not in (None, "")}
        response = await self._request("GET", f"https://api.dingtalk.com/v2.0{path}", params=cleaned, headers={"x-acs-dingtalk-access-token": token})
        if response.is_error:
            from .dingtalk_errors import from_response
            raise from_response(response, endpoint=interface, secrets=(token, self.settings.dingtalk_app_key,
                                self.settings.dingtalk_app_secret, self.settings.dingtalk_sync_operator_id, params.get('operatorId')))
        return response.json()

    async def list_workspaces(self, operator_id: str, next_token: str = "", max_results: int = 30) -> dict[str, Any]:
        if not operator_id:
            raise IntegrationError("dingtalk_operator_missing", "缺少钉钉 operatorId（UnionID），不能伪造身份调用知识库接口。", 400)
        payload = await self._get("/wiki/workspaces", {"operatorId": operator_id, "nextToken": next_token or None, "maxResults": max(1, min(max_results, 30))})
        items = payload.get("workspaces", payload.get("data", []))
        return {"items": [normalize_workspace(item) for item in items], "next_token": payload.get("nextToken", "")}

    async def workspace_detail(self, workspace_id: str, operator_id: str) -> dict[str, Any]:
        payload = await self._get(f"/wiki/workspaces/{workspace_id}", {"operatorId": operator_id, 'withPermissionRole': 'true'})
        workspace = payload.get('workspace', payload) if isinstance(payload, dict) else None
        if not isinstance(workspace, dict) or not workspace.get('workspaceId') or not workspace.get('rootNodeId'):
            raise IntegrationError('dingtalk_workspace_invalid', '知识库详情响应缺少有效的根目录。', 502)
        return normalize_workspace(workspace)

    async def list_nodes(self, workspace_id: str, operator_id: str, parent_node_id: str = "", next_token: str = "", max_results: int = 100) -> dict[str, Any]:
        if not parent_node_id:
            parent_node_id = (await self.workspace_detail(workspace_id, operator_id)).get("root_node_id", "")
        # Respect the provider's documented page cap; all pages share budgets.
        payload = await self._get("/wiki/nodes", {"workspaceId": workspace_id, "operatorId": operator_id, "parentNodeId": parent_node_id, "nextToken": next_token or None, "maxResults": max(1, min(max_results, 30))})
        items = payload.get("nodes", payload.get("data", []))
        return {"items": [normalize_node(item) for item in items], "next_token": payload.get("nextToken", ""), "parent_node_id": parent_node_id}

    async def resolve_user_id(self, union_id: str) -> str:
        """unionId -> userId via the legacy contact endpoint (same access token)."""
        if not union_id:
            return ""
        reserve_call(self.settings, "contact.getByUnionId")
        token = await self._token_value()
        async with outbound_client(self.settings, timeout=15) as client:
            response = await client.post(
                "https://oapi.dingtalk.com/topapi/user/getbyunionid",
                params={"access_token": token}, json={"unionid": union_id},
            )
        if response.is_error:
            raise IntegrationError("dingtalk_union_resolve_failed", f"unionId 解析失败（HTTP {response.status_code}）。", response.status_code)
        payload = response.json()
        if payload.get("errcode") != 0:
            raise IntegrationError("dingtalk_union_resolve_denied", f"unionId 解析被拒：{payload.get('errmsg', '')}", 403)
        return str(payload.get("result", {}).get("userid", ""))

    async def send_robot_markdown(self, user_ids: list[str], title: str, text: str) -> dict[str, Any]:
        """One-to-one robot push. Requires the robot capability plus its send scope."""
        if getattr(self.settings, "metadata_only", False):
            raise IntegrationError("notification_paused", "元数据采集模式不发送消息。", 423)
        if not getattr(self.settings, "notify_enabled", False):
            raise IntegrationError("notification_disabled", "消息通知已关闭。", 423)
        if not user_ids:
            raise IntegrationError("dingtalk_no_recipient", "缺少接收人 userId。", 400)
        robot_code = self.settings.robot_code or self.settings.dingtalk_app_key
        reserve_call(self.settings, "robot.batchSend")
        token = await self._token_value()
        async with outbound_client(self.settings, timeout=20) as client:
            response = await client.post(
                "https://api.dingtalk.com/v1.0/robot/oToMessages/batchSend",
                headers={"x-acs-dingtalk-access-token": token},
                json={"robotCode": robot_code, "userIds": user_ids[:20], "msgKey": "sampleMarkdown",
                      "msgParam": json.dumps({"title": title, "text": text}, ensure_ascii=False)},
            )
        if response.status_code == 403:
            raise IntegrationError("dingtalk_robot_permission_denied", "机器人发送权限不足，请在开发者后台开通并发布版本。", 403)
        if response.is_error:
            raise IntegrationError("dingtalk_robot_send_failed", f"机器人消息发送失败（HTTP {response.status_code}）。", response.status_code)
        return response.json()

    async def list_dentry_permissions(self, dentry_uuid: str, operator_union_id: str, max_results: int = 100) -> list[dict]:
        """Storage-layer permission roster for one dentry (a KB root node gives
        the workspace's member list with roles). Endpoint per official SDK:
        POST /v2.0/storage/spaces/dentries/{uuid}/permissions/query."""
        reserve_call(self.settings, "storage.permissions")
        token = await self._token_value()
        async with outbound_client(self.settings, timeout=20) as client:
            response = await client.post(
                f"https://api.dingtalk.com/v2.0/storage/spaces/dentries/{dentry_uuid}/permissions/query",
                params={"unionId": operator_union_id},
                headers={"x-acs-dingtalk-access-token": token},
                json={"option": {"maxResults": max(1, min(max_results, 100))}},
            )
        if response.is_error:
            raise IntegrationError("dingtalk_permissions_failed", f"权限名册查询失败（HTTP {response.status_code}）。", response.status_code)
        payload = response.json()
        rows = payload.get("permissions", payload.get("items", [])) or []
        result = []
        for row in rows:
            member = row.get("member") or {}
            role = row.get("role") or {}
            result.append({"user_id": str(member.get("id", "")), "name": str(member.get("name", "")),
                           "type": str(member.get("type", "")),
                           "role": str(role.get("id", "") or role.get("name", ""))})
        return result

    async def search_dentries(self, keyword: str, operator_id: str, space_ids: list[str] | None = None,
                              max_results: int = 20) -> list[dict]:
        """Storage-layer name search (POST /v2.0/storage/dentries/search). Hits
        carry dentryUuid — which equals the wiki nodeId — plus name and path."""
        if not keyword or not operator_id:
            return []
        reserve_call(self.settings, "storage.search")
        token = await self._token_value()
        option: dict[str, Any] = {"maxResults": max(1, min(max_results, 50))}
        if space_ids:
            option["spaceIds"] = space_ids
        async with outbound_client(self.settings, timeout=20) as client:
            response = await client.post(
                "https://api.dingtalk.com/v2.0/storage/dentries/search",
                params={"operatorId": operator_id},
                headers={"x-acs-dingtalk-access-token": token},
                json={"keyword": keyword[:100], "option": option},
            )
        if response.is_error:
            raise IntegrationError("dingtalk_dentry_search_failed", f"存储搜索失败（HTTP {response.status_code}）。", response.status_code)
        try:
            payload = response.json()
        except ValueError:
            raise IntegrationError('dingtalk_dentry_search_invalid', '存储搜索返回格式无效。', 502) from None
        items = payload.get('items', []) if isinstance(payload, dict) else None
        if isinstance(payload, dict) and items is None:
            items = []
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise IntegrationError('dingtalk_dentry_search_invalid', '存储搜索返回格式无效。', 502)
        if any(item.get(k) is not None and type(item[k]) not in (str, int)
               for item in items for k in ('dentryUuid', 'name')):
            raise IntegrationError('dingtalk_dentry_search_invalid', '存储搜索返回格式无效。', 502)
        normalized = []
        for item in items:
            path = item.get('path')
            # Storage v2 returns a Path object; older responses used a string.
            # Only its display path is needed. Never persist its URL or object repr.
            if isinstance(path, dict):
                if any(path.get(k) is not None and not isinstance(path[k], str) for k in ('longPath', 'path')):
                    raise IntegrationError('dingtalk_dentry_search_invalid', '存储搜索返回格式无效。', 502)
                path = path.get('longPath') or path.get('path') or ''
            if path is not None and type(path) not in (str, int):
                raise IntegrationError('dingtalk_dentry_search_invalid', '存储搜索返回格式无效。', 502)
            normalized.append({'dentry_uuid': str(item.get('dentryUuid', '')), 'name': str(item.get('name', '')),
                               'path': str(path or '')[:1024]})
        return normalized

    async def storage_links(self, ids: list[str]) -> dict[str, dict]:
        """Read exact storage keys in the configured space. Display names are not Wiki names."""
        space = self.settings.wiki_storage_space_id
        operator = self.settings.dingtalk_sync_operator_id
        keys = list(dict.fromkeys(ids))
        if not keys:
            return {}
        if not space or not operator or len(keys) > 20 or not all(
                k.isascii() and k.isdecimal() and 0 < len(k) <= 64 for k in keys):
            raise IntegrationError("storage_keys_invalid", "缺少有效的存储空间、身份或文件编号。", 400)
        reserve_call(self.settings, "storage.dentryDetails")
        token = await self._token_value()
        response = await self._request(
            "POST", f"https://api.dingtalk.com/v1.0/storage/spaces/{quote(space, safe='')}/dentries/query",
            params={"unionId": operator}, headers={"x-acs-dingtalk-access-token": token},
            json={"dentryIds": keys, "option": {"withThumbnail": False}})
        if response.is_error:
            raise IntegrationError("storage_details_failed", "存储条目查询失败。", response.status_code)
        try:
            items = response.json()["resultItems"]
            if not isinstance(items, list) or len(items) > len(keys):
                raise ValueError
            result, seen = {}, set()
            for item in items:
                if not isinstance(item, dict):
                    raise ValueError
                if item.get("success") is not True and item.get("dentryId") is None:
                    continue
                key = str(item.get("dentryId", ""))
                if key not in keys or key in seen:
                    raise ValueError
                seen.add(key)
                if item.get("success") is not True:
                    continue
                entry = item.get("dentry")
                if not isinstance(entry, dict) or str(entry.get("id")) != key or str(entry.get("spaceId")) != space:
                    raise ValueError
                node = entry.get("uuid")
                if (not isinstance(node, str) or not node.strip() or len(node) > 128
                        or entry.get("type") not in ("FILE", "FOLDER")
                        or entry.get("status") not in ("NORMAL", "DELETED")):
                    continue
                parent = str(entry.get("parentId", ""))
                result[key] = dict(node=node, parent=parent if parent.isascii() and parent.isdecimal()
                                   and len(parent) <= 64 and parent != "0" else "",
                                   kind=entry["type"], deleted=entry["status"] == "DELETED")
            return result
        except (KeyError, TypeError, ValueError):
            raise IntegrationError("storage_details_invalid", "存储条目标识无法核实。", 502) from None

    async def batch_query_wiki_nodes(self, node_ids: list[str], operator_id: str) -> list[dict]:
        """POST /v2.0/wiki/nodes/batchQuery — nodeIds -> full nodes incl. workspaceId."""
        # Listing a folder accepts 30, batchQuery accepts 20. Never trust a
        # partial set as proof that a same-title search had exactly one hit.
        keys = list(dict.fromkeys(node_ids))
        rows = []
        for offset in range(0, len(keys), 20):
            rows.extend(await self._wiki_batch(keys[offset:offset + 20], operator_id))
        return rows

    async def _wiki_batch(self, node_ids: list[str], operator_id: str) -> list[dict]:
        reserve_call(self.settings, "wiki.batchQuery")
        token = await self._token_value()
        async with outbound_client(self.settings, timeout=20) as client:
            response = await client.post(
                "https://api.dingtalk.com/v2.0/wiki/nodes/batchQuery",
                params={"operatorId": operator_id},
                headers={"x-acs-dingtalk-access-token": token},
                json={"nodeIds": node_ids},
                extensions={"kg_node_count": len(node_ids)},
            )
        if response.is_error:
            raise IntegrationError("dingtalk_nodes_batch_failed", f"节点批量查询失败（HTTP {response.status_code}）。", response.status_code)
        try:
            payload = response.json()
        except ValueError:
            raise IntegrationError('dingtalk_nodes_batch_invalid', '节点查询返回格式无效。', 502) from None
        items = payload.get('nodes', payload.get('data', [])) if isinstance(payload, dict) else None
        if isinstance(payload, dict) and items is None:
            items = []
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise IntegrationError('dingtalk_nodes_batch_invalid', '节点查询返回格式无效。', 502)
        normalized = []
        for item in items:
            row = dict(item)
            try:
                for key in ('nodeId', 'workspaceId', 'creatorId', 'creatorUnionId', 'creatorUserId', 'modifierId'):
                    value = row.get(key)
                    if value is not None and type(value) not in (str, int):
                        raise ValueError()
                    if value is not None:
                        row[key] = str(value)
                for key in ('name', 'type', 'category', 'extension', 'url', 'docUrl', 'createTime', 'modifiedTime'):
                    if row.get(key) is not None and not isinstance(row[key], str):
                        raise ValueError()
                stats = row.get('statisticalInfo')
                if stats is not None and not isinstance(stats, dict):
                    raise ValueError()
                children = row.get('hasChildren')
                if children is not None and (type(children) not in (bool, int) or children not in (True, False)):
                    raise ValueError()
                row['size'] = int(row.get('size') or 0)
                stats = dict(stats or {})
                stats['wordCount'] = int(stats.get('wordCount') or 0)
                row['statisticalInfo'] = stats
                if row['size'] < 0 or stats['wordCount'] < 0:
                    raise ValueError()
            except (ValueError, TypeError, OverflowError):
                raise IntegrationError('dingtalk_nodes_batch_invalid', '节点查询返回格式无效。', 502) from None
            normalized.append(normalize_node(row))
        return normalized

    async def download_file_bytes(self, space_id: str, numeric_dentry_id: str, max_bytes: int = 50_000_000) -> bytes:
        """Two-step storage download by NUMERIC dentry id — which is exactly
        the audit trail's bizId (cross-verified 2026-08-12). Bytes live only
        in the caller's memory for the duration of one review."""
        operator = self.settings.dingtalk_sync_operator_id
        if not operator:
            raise IntegrationError("dingtalk_operator_missing", "缺少钉钉 operatorId（UnionID），不能下载文件。", 400)
        max_bytes = max(1, int(max_bytes))
        token = await self._token_value()
        async with outbound_client(self.settings, timeout=30) as client:
            try:
                reserve_call(self.settings, "storage.downloadInfo")
                response = await client.post(
                    f"https://api.dingtalk.com/v1.0/storage/spaces/{space_id}/dentries/{numeric_dentry_id}/downloadInfos/query",
                    params={"unionId": operator},
                    headers={"x-acs-dingtalk-access-token": token},
                    json={"option": {}},
                )
            except httpx.RequestError as exc:
                raise IntegrationError("dingtalk_download_info_network_failed", "获取文件下载信息时网络异常。") from exc
        if response.is_error:
            raise IntegrationError("dingtalk_download_info_failed", f"下载信息获取失败（HTTP {response.status_code}）。", response.status_code)
        try:
            payload = response.json()
        except ValueError as exc:
            raise IntegrationError("dingtalk_download_info_invalid", "下载信息响应格式无效。") from exc
        if not isinstance(payload, dict):
            raise IntegrationError("dingtalk_download_info_invalid", "下载信息响应格式无效。")
        info = payload.get("headerSignatureInfo") or {}
        if not isinstance(info, dict):
            raise IntegrationError("dingtalk_download_info_invalid", "下载信息响应格式无效。")
        urls = info.get("resourceUrls") or []
        headers = info.get("headers") or {}
        if not isinstance(urls, list) or not urls or not isinstance(urls[0], str):
            raise IntegrationError("dingtalk_download_url_missing", "下载信息响应缺少资源地址。")
        if not isinstance(headers, dict):
            raise IntegrationError("dingtalk_download_info_invalid", "下载信息响应格式无效。")
        data = bytearray()
        async with outbound_client(self.settings, timeout=60, follow_redirects=True) as client:
            try:
                async with client.stream("GET", urls[0], headers=headers) as download:
                    if download.is_error:
                        raise IntegrationError(
                            "dingtalk_download_failed",
                            f"文件下载失败（HTTP {download.status_code}）。",
                            download.status_code,
                        )
                    try:
                        declared_size = int(download.headers.get("content-length") or 0)
                    except ValueError:
                        declared_size = 0
                    if declared_size > max_bytes:
                        raise IntegrationError("dingtalk_download_too_large", "文件超出下载上限。")
                    async for chunk in download.aiter_bytes():
                        data.extend(chunk)
                        if len(data) > max_bytes:
                            raise IntegrationError("dingtalk_download_too_large", "文件超出下载上限。")
            except httpx.RequestError as exc:
                raise IntegrationError("dingtalk_download_network_failed", "文件下载时网络异常。") from exc
        return bytes(data)

    def _trusted_adoc_download_url(self, url: str) -> bool:
        """Accept only HTTPS URLs on explicitly configured DingTalk/OSS hosts.

        The export API returns a short-lived signed OSS URL.  It is upstream
        data, not a URL supplied by our caller, but it is still validated to
        keep the worker from becoming an SSRF client if that response is ever
        malformed or compromised.
        """
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError:
            return False
        host = (parsed.hostname or "").lower().rstrip(".")
        suffixes = {
            value.strip().lower().lstrip(".")
            for value in self.settings.adoc_export_download_host_suffixes.split(",")
            if value.strip()
        }
        return bool(
            parsed.scheme == "https"
            and host
            and not parsed.username
            and not parsed.password
            and port in (None, 443)
            and any(host == suffix or host.endswith(f".{suffix}") for suffix in suffixes)
        )

    async def export_native_document_docx(self, dentry_uuid: str, max_bytes: int = 20_000_000) -> bytes:
        """Export one DingTalk native document as DOCX, entirely in memory.

        Official ``doc_2.0`` flow:
        POST ``/v2.0/doc/me/export/submit`` -> taskId, then poll
        GET ``/v2.0/doc/me/export/task/query`` -> signed downloadUrl.
        Neither the URL nor the downloaded bytes are persisted or logged.
        """
        operator = self.settings.dingtalk_sync_operator_id
        if not operator:
            raise IntegrationError(
                "dingtalk_operator_missing",
                "缺少钉钉 operatorId（UnionID），不能获取原生文档正文。",
                400,
            )
        if not dentry_uuid:
            raise IntegrationError("dingtalk_adoc_node_missing", "原生文档缺少节点标识。", 400)

        max_bytes = max(1, int(max_bytes))
        token = await self._token_value()
        headers = {"x-acs-dingtalk-access-token": token}
        timeout_seconds = max(1.0, float(self.settings.adoc_export_timeout_seconds))
        poll_interval = max(0.0, float(self.settings.adoc_export_poll_interval_seconds))
        deadline = time.monotonic() + timeout_seconds

        async with outbound_client(self.settings, timeout=min(timeout_seconds, 60.0), follow_redirects=False) as client:
            try:
                reserve_call(self.settings, "doc.exportSubmit")
                response = await client.post(
                    "https://api.dingtalk.com/v2.0/doc/me/export/submit",
                    headers=headers,
                    json={"dentryUuid": dentry_uuid, "operatorId": operator, "targetFormat": "docx"},
                )
            except httpx.RequestError as exc:
                raise IntegrationError(
                    "dingtalk_adoc_export_network_failed",
                    "原生文档导出任务提交时网络异常。",
                ) from exc
            if response.status_code == 403:
                raise IntegrationError(
                    "dingtalk_adoc_export_permission_denied",
                    "原生文档导出权限不足，请确认数字员工拥有该文档的下载权限。",
                    403,
                )
            if response.is_error:
                raise IntegrationError(
                    "dingtalk_adoc_export_submit_failed",
                    f"原生文档导出任务提交失败（HTTP {response.status_code}）。",
                    response.status_code,
                )
            try:
                payload = response.json()
            except ValueError:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            task_id = str(payload.get("taskId") or "")
            download_url = str(payload.get("downloadUrl") or "")
            if not task_id and not download_url:
                raise IntegrationError("dingtalk_adoc_export_task_missing", "原生文档导出响应缺少任务标识。")

            failure_statuses = {"failed", "failure", "error", "cancelled", "canceled"}
            while not download_url and time.monotonic() < deadline:
                if poll_interval:
                    await asyncio.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))
                if time.monotonic() >= deadline:
                    break
                try:
                    reserve_call(self.settings, "doc.exportQuery")
                    response = await client.get(
                        "https://api.dingtalk.com/v2.0/doc/me/export/task/query",
                        headers=headers,
                        params={"operatorId": operator, "taskId": task_id},
                    )
                except httpx.RequestError as exc:
                    raise IntegrationError(
                        "dingtalk_adoc_export_network_failed",
                        "查询原生文档导出任务时网络异常。",
                    ) from exc
                if response.status_code == 403:
                    raise IntegrationError(
                        "dingtalk_adoc_export_permission_denied",
                        "原生文档导出权限不足，请确认数字员工拥有该文档的下载权限。",
                        403,
                    )
                if response.is_error:
                    raise IntegrationError(
                        "dingtalk_adoc_export_poll_failed",
                        f"原生文档导出任务查询失败（HTTP {response.status_code}）。",
                        response.status_code,
                    )
                try:
                    payload = response.json()
                except ValueError:
                    payload = {}
                if not isinstance(payload, dict):
                    payload = {}
                status = str(payload.get("status") or "").strip().lower()
                download_url = str(payload.get("downloadUrl") or "")
                if status in failure_statuses:
                    raise IntegrationError("dingtalk_adoc_export_failed", "钉钉未能完成原生文档导出。")

            if not download_url:
                raise IntegrationError(
                    "dingtalk_adoc_export_timeout",
                    "原生文档导出等待超时。",
                    504,
                )
            if not self._trusted_adoc_download_url(download_url):
                raise IntegrationError(
                    "dingtalk_adoc_export_url_invalid",
                    "原生文档导出返回了不受信任的下载地址。",
                )

            data = bytearray()
            try:
                async with client.stream("GET", download_url) as download:
                    if 300 <= download.status_code < 400:
                        raise IntegrationError("dingtalk_adoc_export_redirected", "原生文档下载发生了未允许的重定向。")
                    if download.is_error:
                        raise IntegrationError(
                            "dingtalk_adoc_download_failed",
                            f"原生文档下载失败（HTTP {download.status_code}）。",
                            download.status_code,
                        )
                    try:
                        declared_size = int(download.headers.get("content-length") or 0)
                    except ValueError:
                        declared_size = 0
                    if declared_size > max_bytes:
                        raise IntegrationError("dingtalk_adoc_export_too_large", "原生文档导出文件超出大小上限。")
                    async for chunk in download.aiter_bytes():
                        data.extend(chunk)
                        if len(data) > max_bytes:
                            raise IntegrationError("dingtalk_adoc_export_too_large", "原生文档导出文件超出大小上限。")
            except httpx.RequestError as exc:
                raise IntegrationError(
                    "dingtalk_adoc_download_network_failed",
                    "下载原生文档导出文件时网络异常。",
                ) from exc
            return bytes(data)

    async def fetch_ephemeral_content(self, node_id: str) -> str:
        """Fetches text only when an explicitly verified content gateway is configured.

        The returned string is intentionally never written to DB, jobs, logs, or disk.
        """
        template = self.settings.dingtalk_doc_content_url_template
        if not template:
            return ""
        reserve_call(self.settings, "doc.contentGateway")
        token = await self._token_value()
        async with outbound_client(self.settings, timeout=40) as client:
            response = await client.get(template.format(node_id=node_id), headers={"x-acs-dingtalk-access-token": token})
        if response.is_error:
            raise IntegrationError("dingtalk_content_fetch_failed", "文档正文临时获取失败。", response.status_code)
        payload = response.json()
        return str(payload.get("content", payload.get("text", "")))


class BiCenterClient:
    def __init__(self, settings: Settings):
        self.settings = settings

    def configured(self) -> bool:
        return bool(self.settings.bi_center_base_url and self.settings.bi_center_internal_token)

    async def resolve_batch(self, items: list[dict[str, Any]], month_key: str = "") -> list[dict[str, Any]]:
        if not self.configured():
            return [{"matched": False, "includeInOfficialStats": False, "status": "integration_not_configured"} for _ in items]
        payload = {"items": [{"sourceSystem": "dingtalk_knowledge_governance", "monthKey": month_key, "identity": item} for item in items]}
        async with outbound_client(self.settings, timeout=15) as client:
            response = await client.post(f"{self.settings.bi_center_base_url.rstrip('/')}/api/internal/v1/employee-identity/resolve-batch", json=payload, headers={"Authorization": f"Bearer {self.settings.bi_center_internal_token}"})
        if response.is_error:
            raise IntegrationError("bi_center_request_failed", f"bi_center 身份解析失败（HTTP {response.status_code}）。", response.status_code)
        body = response.json()
        data = body.get("data", {}) or {}
        return data.get("results", data.get("items", body.get("items", [])))

    async def employee_directory_month_page(self, month_key: str, limit: int = 500,
                                            offset: int = 0) -> dict[str, Any]:
        """Read one authoritative monthly directory page from bi_center.

        bi_center owns snapshot fallback and the ``isRdSystem`` policy.  The
        caller stores the returned resolved month instead of reimplementing
        either rule locally.
        """
        if not self.configured():
            raise IntegrationError(
                "bi_center_not_configured",
                "未配置 BI_CENTER_BASE_URL 或 BI_CENTER_INTERNAL_TOKEN。",
                503,
            )
        async with outbound_client(self.settings, timeout=20) as client:
            response = await client.get(
                f"{self.settings.bi_center_base_url.rstrip('/')}/api/internal/v1/employee-directory/monthly",
                params={"month": month_key, "limit": max(1, min(limit, 500)), "offset": max(0, offset)},
                headers={"Authorization": f"Bearer {self.settings.bi_center_internal_token}"},
            )
        if response.is_error:
            message = "bi_center 月度组织目录读取失败。"
            try:
                detail = response.json().get("detail")
                if isinstance(detail, dict):
                    message = str(detail.get("message") or message)
                elif detail:
                    message = str(detail)
            except (ValueError, AttributeError):
                pass
            raise IntegrationError(
                "bi_center_monthly_directory_failed",
                f"{message}（HTTP {response.status_code}）",
                response.status_code,
            )
        try:
            body = response.json()
        except ValueError as exc:
            raise IntegrationError(
                "bi_center_monthly_directory_invalid",
                "bi_center 月度组织目录响应不是有效 JSON。",
            ) from exc
        if isinstance(body, dict) and body.get("code") not in (None, 0):
            raise IntegrationError(
                "bi_center_monthly_directory_failed",
                str(body.get("message") or "bi_center 月度组织目录读取失败。"),
            )
        data = body.get("data", {}) if isinstance(body, dict) else {}
        if not isinstance(data, dict):
            raise IntegrationError("bi_center_monthly_directory_invalid", "bi_center 月度组织目录响应格式无效。")
        return data

    async def check(self) -> dict[str, Any]:
        if not self.configured():
            return {"status": "not_configured", "message": "未配置 BI_CENTER_BASE_URL 或 BI_CENTER_INTERNAL_TOKEN。"}
        async with outbound_client(self.settings, timeout=10) as client:
            response = await client.get(f"{self.settings.bi_center_base_url.rstrip('/')}/api/internal/v1/employee-directory/current?limit=1&offset=0", headers={"Authorization": f"Bearer {self.settings.bi_center_internal_token}"})
        return {"status": "healthy" if response.is_success else "failed", "message": "目录契约可访问。" if response.is_success else f"HTTP {response.status_code}"}


def normalize_workspace(item: dict[str, Any]) -> dict[str, Any]:
    return {"source": "dingtalk", "workspace_id": item.get("workspaceId", ""), "name": item.get("name", ""), "description": item.get("description", ""), "type": item.get("type", ""), "team_id": item.get("teamId", ""), "root_node_id": item.get("rootNodeId", ""), "url": item.get("url", ""), "permission_role": item.get("permissionRole", ""), "creator_id": item.get("creatorId", ""), "created_at": item.get("createTime", ""), "updated_at": item.get("modifiedTime", "")}


def normalize_node(item: dict[str, Any]) -> dict[str, Any]:
    stats = item.get("statisticalInfo") or {}
    return {"source": "dingtalk", "node_id": item.get("nodeId", ""), "workspace_id": item.get("workspaceId", ""), "name": item.get("name", ""), "type": item.get("type", ""), "category": item.get("category", ""), "extension": item.get("extension", ""), "url": item.get("url", "") or item.get("docUrl", ""), "size": item.get("size", 0) or 0, "has_children": bool(item.get("hasChildren")), "word_count": stats.get("wordCount", 0) or 0, "permission_role": item.get("permissionRole", ""), "creator_id": item.get("creatorUnionId") or item.get("creatorUserId") or item.get("creatorId", ""), "creator_kind": "union_id" if item.get("creatorUnionId") else "user_id" if item.get("creatorUserId") else "unknown", "modifier_id": item.get("modifierId", ""), "created_at": item.get("createTime", ""), "updated_at": item.get("modifiedTime", "")}


def resolve_model_key(config: dict[str, Any]) -> str:
    """Stored key first, env fallback second."""
    return config.get("api_key") or os.getenv(config.get("api_key_env_name", "KG_MODEL_API_KEY") or "KG_MODEL_API_KEY", "")


async def model_connection_check(config: dict[str, Any], settings: Settings) -> dict[str, Any]:
    if not config.get("enabled"):
        return {"status": "disabled", "message": "模型配置未启用，评审将使用规则引擎。"}
    if not config.get("base_url") or not config.get("model_name"):
        return {"status": "not_configured", "message": "缺少模型基础地址或模型名称。"}
    if settings.metadata_only:
        return {"status": "paused", "message": "模型调用已暂停，已保存的模型配置保留。"}
    key = resolve_model_key(config)
    if not key:
        return {"status": "not_configured", "message": "未配置 API Key（页面填写或注入环境变量均可）。"}
    try:
        async with outbound_client(settings, timeout=min(int(config.get("timeout_seconds", 30)), 60)) as client:
            response = await client.get(f"{config['base_url'].rstrip('/')}/models", headers={"Authorization": f"Bearer {key}"})
        return {"status": "healthy" if response.is_success else "failed", "message": "模型服务可访问。" if response.is_success else f"HTTP {response.status_code}"}
    except httpx.HTTPError:
        return {"status": "failed", "message": "模型服务连接失败。"}


FORM_NOTES = {
    "sheet": "这是一份电子表格，正文是提取出的单元格文本，顺序可能与表格布局不同。",
    "slide": "这是一份演示文稿，正文是逐页提取的文字。",
}


def _genre_menu() -> str:
    """文体清单与要点一律由 app.genre 生成。两处各抄一份就会漂移——组织里
    五份"部门专属"文档标准正文一字不差，就是抄完再没人同步的结果。"""
    return "\n".join("· " + name + "（" + genre_mod.GENRE_TIERS[name] + " 档）：" + rubric
                     for name, rubric in genre_mod.GENRE_RUBRICS.items())


JSON_CONTRACT = ('只返回 JSON：{"genre":"文体","score":0-100,'
                 '"dimensions":{"要素完整":0-25,"准确清晰":0-25,"结构可读":0-25,"文体专属":0-25},'
                 '"findings":[{"rule":"维度名","deduction":整数,'
                 '"message":"不引用原文的具体问题与可执行的整改建议"}]}。'
                 '不要复述或引用文档原文。')


def build_review_prompt(file_class: str, filename: str) -> str:
    """两段式提词：先判文体，再按该文体的要点评**内容质量**。

    形式合规（版本号、文件命名、段落长度、日期与单位写法）由确定性规则引擎
    单独计分，这里明确要求模型不要重复扣——两边职责不重叠，合成分才解释得清。
    """
    parts = ["你是企业知识库评审员。"]
    note = FORM_NOTES.get(file_class, "")
    if note:
        parts.append(note)
    parts.append("第一步·文体判定，从下列文体中选一个最贴切的（括号内为约束档位）：")
    parts.append(_genre_menu())
    parts.append("第二步·按该文体的要点评内容质量（总分 100，四维各 25）："
                 "要素完整（该文体应有的要素是否齐全）、准确清晰（表述明确、术语一致、不自相矛盾）、"
                 "结构可读（组织合理、便于查阅）、文体专属（上表中该文体的要点）。")
    parts.append("注意：文件命名、版本号格式、段落长度、日期与单位写法由规则引擎另行判定，"
                 "不要因这些形式问题扣分；也不要因某文体本就不需要的要素（如会议纪要没有摘要）扣分。")
    parts.append(JSON_CONTRACT)
    parts.append("文件名：" + filename)
    return "\n".join(parts)


# ADVISORY_GENRES 已删除：不适用维度现在由 app.genre 的档位机制在评分前
# 直接排除，而不是先扣分再标注"仅提示"。


async def model_score_content(config: dict[str, Any], content: str, filename: str,
                              file_class: str = "document") -> dict[str, Any] | None:
    """Invoke an OpenAI-compatible model without persisting or logging document text.

    The model receives a bounded temporary body only after the caller has enforced the
    explicit data-transfer policy. Its output is schema-checked before use.
    """
    if getattr(get_settings(), "metadata_only", False):
        raise IntegrationError("model_paused", "元数据采集模式不调用模型。", 423)
    key = resolve_model_key(config)
    if not key or not content:
        return None
    prompt = build_review_prompt(file_class, filename) + "\n正文：\n" + content[:60000]
    payload: dict[str, Any] = {"model": config["model_name"], "response_format": {"type": "json_object"},
                               "messages": [{"role": "system", "content": "Return strict JSON only."}, {"role": "user", "content": prompt}]}
    payload["temperature"] = config.get("temperature") if config.get("temperature") is not None else 0
    if config.get("thinking_mode") == "on":
        payload["enable_thinking"] = True
    elif config.get("thinking_mode") == "off":
        payload["enable_thinking"] = False
    try:
        async with outbound_client(get_settings(), timeout=min(int(config.get("timeout_seconds", 30)), 120)) as client:
            response = await client.post(
                f"{config['base_url'].rstrip('/')}/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json=payload,
            )
        if response.is_error:
            return None
        payload = response.json()
        text = payload.get("choices", [{}])[0].get("message", {}).get("content", "")
        import json
        result = json.loads(text)
        score = float(result.get("score"))
        if not 0 <= score <= 100:
            return None
        findings = result.get("findings", [])
        if not isinstance(findings, list): findings = []
        safe_findings = []
        for item in findings[:20]:
            if isinstance(item, dict):
                safe_findings.append({"rule": str(item.get("rule", "model"))[:32], "deduction": max(0, min(100, int(item.get("deduction", 0) or 0))), "message": str(item.get("message", "模型发现问题。"))[:240]})
        raw_dims = result.get("dimensions", {})
        dimensions = {}
        if isinstance(raw_dims, dict):
            for key, value in list(raw_dims.items())[:8]:
                try:
                    dimensions[str(key)[:16]] = max(0, min(100, round(float(value), 1)))
                except (TypeError, ValueError):
                    continue
        return {"score": score, "genre": str(result.get("genre", "") or "")[:16],
                "dimensions": dimensions, "findings": safe_findings}
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        return None
