# -*- coding: utf-8 -*-
"""NeroNet 登录入口（独立插件）。

从 private_companion 陪伴小屋的 QQ 空间行动页拆出：逻辑与旧入口一致，
只是不再挂在小屋页面里，private_companion 同步上游时不用再管这块冲突。

宿主侧不变：qr-sync 把二维码同步进插件数据目录并监听刷新/退出标记，
watchdog/run.sh 照旧。目录靠环境检测，迁移时改配置即可（旧逻辑保留：
private_companion 数据目录仍在候选里，过渡期宿主脚本不用改）。
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.star import Context, Star, StarTools, register
from astrbot.api.web import request

PLUGIN_NAME = "astrbot_plugin_neronet_login"
PLUGIN_VERSION = "1.0.0"
PREFIX = f"/{PLUGIN_NAME}"
# 刷新凭据本插件自己经 OneBot 取（get_cookies/get_credentials），
# 存本插件数据目录，并同步一份 qzone_cookie.txt 到 companion 数据目录，
# 让上游 companion 的手动 Cookie 路径能读到。不依赖 companion 路由。
COOKIE_DOMAINS = ("user.qzone.qq.com", "qzone.qq.com", "qq.com", "")
ONEBOT_NAMES = {"aiocqhttp", "onebot", "onebot_v11"}


def _ok(data: Any) -> dict[str, Any]:
    return {"status": "ok", "message": "", "data": data}


def _failed(code: str, reason: str) -> dict[str, Any]:
    # 页面桥只转发 message，机器码放 message、中文原因放 reason，
    # 与旧入口的 outcome_response 同口径。
    return {"status": "error", "message": code, "reason": reason,
            "data": {"code": code}}


class _Denied(Exception):
    def __init__(self, code: str, reason: str):
        super().__init__(reason)
        self.code = code
        self.reason = reason


@register(
    PLUGIN_NAME,
    "WWW-MuYu-Love",
    "NeroNet 个人 QQ 扫码登录入口：二维码、登录/刷新、退出、刷新凭据。",
    PLUGIN_VERSION,
)
class NeroNetLoginPlugin(Star):
    def __init__(self, context: Context, config: dict[str, Any] | None = None):
        super().__init__(context, config)
        self.config = config if config is not None else {}
        self._registered: list[tuple[str, object]] = []
        self._cred_last_attempt = 0.0
        try:
            self.data_root = Path(StarTools.get_data_dir(PLUGIN_NAME)).resolve()
            self.data_root.mkdir(parents=True, exist_ok=True)
        except Exception:
            logger.warning("[NeroNetLogin] 数据目录不可用，退回插件目录", exc_info=True)
            self.data_root = Path(__file__).resolve().parent
        self._register_routes()

    # ---- 路由 ----------------------------------------------------------

    def _register_routes(self) -> None:
        register_api = getattr(self.context, "register_web_api", None)
        if not callable(register_api):
            logger.warning("[NeroNetLogin] 宿主不支持插件 Web API，页面不可用")
            return
        routes = (
            (PREFIX + "/status", self.api_status, ["GET"],
             "Read the NeroNet QQ login state and QR code"),
            (PREFIX + "/refresh-qr", self.api_refresh_qr, ["POST"],
             "Ask the host to refresh the NeroNet login QR code"),
            (PREFIX + "/logout", self.api_logout, ["POST"],
             "Ask the host to log the NeroNet QQ account out"),
            (PREFIX + "/refresh-credentials", self.api_refresh_credentials,
             ["POST"], "Refresh QQ Zone credentials via OneBot directly"),
        )
        for route, handler, methods, description in routes:
            register_api(route, handler, methods, description)
            self._registered.append((route, handler))

    async def terminate(self) -> None:
        registered = getattr(self.context, "registered_web_apis", None)
        if isinstance(registered, list):
            mine = {id(handler) for _, handler in self._registered}
            registered[:] = [
                entry for entry in registered
                if not (isinstance(entry, (list, tuple)) and len(entry) > 1
                        and id(entry[1]) in mine)
            ]
        self._registered.clear()

    # ---- 授权 ----------------------------------------------------------
    # 与旧入口同口径：Dashboard 身份（已登录管理账号），api_key 不算。
    # 旧入口的 page.management 是 private_companion 内部权限，独立插件
    # 没有那套，页面本身只在已登录 Dashboard 里打开。

    @staticmethod
    def _require_operator() -> str:
        try:
            username = request.username
        except RuntimeError:
            username = None
        if type(username) is not str or not username.strip() \
                or username.startswith("api_key:"):
            raise _Denied("dashboard_identity_required",
                          "请从已登录的 AstrBot 管理页面打开本页")
        return username

    # ---- 环境检测（迁移友好，旧路径保留） ------------------------------

    def _sync_dirs(self) -> list[Path]:
        """宿主 qr-sync 同步二维码/监听标记的候选目录，按优先级。"""
        dirs: list[Path] = []
        configured = str(self.config.get("sync_data_dir") or "").strip()
        if configured:
            dirs.append(Path(os.path.expanduser(configured)))
        dirs.append(self.data_root)
        # 过渡期：宿主脚本仍同步进 private_companion 数据目录。
        dirs.append(self.data_root.parent / "astrbot_plugin_private_companion")
        seen: set[str] = set()
        unique = []
        for path in dirs:
            key = str(path)
            if key not in seen:
                seen.add(key)
                unique.append(path)
        return unique

    def _qr_candidates(self) -> list[Path]:
        candidates = [path / "neronet-login-qr.png" for path in self._sync_dirs()]
        candidates += [
            Path("/neronet/app/data/login-qr.png"),
            Path(os.path.expanduser("~/neronet/app/data/login-qr.png")),
        ]
        return candidates

    def _write_flag(self, name: str) -> bool:
        """刷新/退出标记写进每个存在的同步目录，宿主脚本消费哪份都行。"""
        written = False
        for directory in self._sync_dirs():
            try:
                if directory.is_dir():
                    (directory / name).write_text(
                        str(int(time.time())), encoding="utf-8")
                    written = True
            except OSError:
                continue
        return written

    # ---- NeroNet 状态/二维码 -------------------------------------------

    def _status_candidates(self) -> list[str]:
        # 环境判断：容器部署（/.dockerenv 存在）优先走 neronet:5101 代理
        # （5100 只绑 NeroNet 容器回环，配置里的 127.0.0.1:5100 是手机
        # 同机部署的旧值）；同机部署保持配置优先、旧地址兜底。
        configured = str(self.config.get("status_url") or "").strip()
        if Path("/.dockerenv").exists():
            urls = ["http://neronet:5101/"]
            if configured and configured not in urls:
                urls.append(configured)
        else:
            urls = [configured] if configured else []
            urls.append("http://neronet:5101/")
        if "http://127.0.0.1:5100/" not in urls:
            urls.append("http://127.0.0.1:5100/")
        return urls

    def _neronet_status(self) -> dict[str, Any]:
        """NeroNet supervisor 健康端点（无鉴权，仅回环）。"""
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        last_error = None
        for url in self._status_candidates():
            request_obj = urllib.request.Request(url)
            if "127.0.0.1" not in url and "localhost" not in url:
                # NeroNet 状态端点校验 Host，非回环地址要带回环 Host。
                request_obj.add_header("Host", "127.0.0.1:5100")
            try:
                return self._fetch_status(opener, request_obj)
            except Exception as error:  # 换下一个候选地址
                last_error = error
                continue
        return {"reachable": False, "waiting": False,
                "ready": False, "state": ""}

    def _fetch_status(self, opener, request_obj) -> dict[str, Any]:
        try:
            with opener.open(request_obj, timeout=3) as response:
                payload = json.loads(response.read(65536).decode("utf-8"))
        except urllib.error.HTTPError as error:
            # 等待扫码时 NeroNet 回 503（ready=false）：这是可达、未登录，
            # 不是没运行。读错误响应里的 JSON，与旧入口一致。
            try:
                payload = json.loads(error.read(65536).decode("utf-8"))
            except Exception:
                raise
        if not isinstance(payload, dict):
            raise ValueError("bad status payload")
        return {
            "reachable": True,
            "waiting": payload.get("waitingForLogin") is True,
            "ready": payload.get("ready") is True,
            "state": str(payload.get("state") or ""),
        }

    def _neronet_qr(self) -> dict[str, Any]:
        for candidate in self._qr_candidates():
            try:
                stat = candidate.stat()
                if stat.st_size <= 0 or stat.st_size > 512 * 1024:
                    continue
                raw = candidate.read_bytes()
            except OSError:
                continue
            return {
                "qr": "data:image/png;base64,"
                      + base64.b64encode(raw).decode("ascii"),
                "qr_at": int(stat.st_mtime * 1000),
            }
        return {"qr": "", "qr_at": 0}

    # ---- 接口 ----------------------------------------------------------

    async def api_status(self) -> dict[str, Any]:
        try:
            self._require_operator()
            result = await asyncio.to_thread(self._neronet_status)
            result.update(await asyncio.to_thread(self._neronet_qr))
            # 已登录且凭据文件缺失/超过 6 小时，顺手自己取一次，页面不再报错
            cred = self.data_root / "qzone-credential.json"
            stale = True
            try:
                stale = (time.time() - cred.stat().st_mtime) > 6 * 3600
            except OSError:
                stale = True
            if result.get("ready") and stale:
                # 页面 3 秒轮询，不能每次都打 OneBot：失败后 15 秒再试。
                if time.time() - self._cred_last_attempt >= 15:
                    self._cred_last_attempt = time.time()
                    try:
                        info = await self._fetch_credentials()
                        result["credential_ready"] = True
                        result["uin_masked"] = info.get("uin_masked", "")
                    except Exception as error:
                        logger.warning(
                            "[NeroNetLogin] 自动刷新凭据失败，15 秒后重试: %s",
                            error)
                        result["credential_ready"] = False
                else:
                    result["credential_ready"] = False
            else:
                result["credential_ready"] = cred.is_file()
            return _ok(result)
        except _Denied as error:
            return _failed(error.code, error.reason)

    async def api_refresh_qr(self) -> dict[str, Any]:
        try:
            self._require_operator()
            if not await asyncio.to_thread(
                    self._write_flag, "neronet-qr-refresh.request"):
                return _failed("neronet_refresh_failed",
                               "刷新请求没能写进数据目录")
            return _ok({"requested": True})
        except _Denied as error:
            return _failed(error.code, error.reason)

    async def api_logout(self) -> dict[str, Any]:
        try:
            self._require_operator()
            if not await asyncio.to_thread(
                    self._write_flag, "neronet-logout.request"):
                return _failed("neronet_logout_failed",
                               "退出请求没能写进数据目录")
            return _ok({"requested": True})
        except _Denied as error:
            return _failed(error.code, error.reason)

    async def api_refresh_credentials(self) -> dict[str, Any]:
        try:
            self._require_operator()
        except _Denied as error:
            return _failed(error.code, error.reason)
        try:
            info = await self._fetch_credentials()
        except _Denied as error:
            return _failed(error.code, error.reason)
        except Exception:
            logger.warning("[NeroNetLogin] 取凭据失败", exc_info=True)
            return _failed("neronet_credentials_failed", "刷新凭据没完成，稍后再试")
        return _ok(info)

    def _onebot_clients(self) -> list:
        clients, seen = [], set()
        manager = getattr(self.context, "platform_manager", None)
        insts = []
        if manager is not None:
            getter = getattr(manager, "get_insts", None)
            if callable(getter):
                try: insts += list(getter() or ())
                except Exception: pass
            insts += list(getattr(manager, "platform_insts", None) or ())
        for inst in insts:
            meta = getattr(inst, "meta", None)
            try: meta = meta() if callable(meta) else meta
            except Exception: meta = None
            if str(getattr(meta, "name", "") or "").lower() not in ONEBOT_NAMES:
                continue
            client = None
            get_client = getattr(inst, "get_client", None)
            if callable(get_client):
                try: client = get_client()
                except Exception: client = None
            if client is None:
                for attr in ("bot", "client"):
                    cand = getattr(inst, attr, None)
                    if cand is not None and (callable(getattr(cand, "call_action", None)) or callable(getattr(getattr(cand, "api", None), "call_action", None))):
                        client = cand; break
            if client is not None and id(client) not in seen:
                seen.add(id(client)); clients.append(client)
        return clients

    @staticmethod
    async def _call(bot, action, params):
        invokers = []
        method = getattr(bot, action, None)
        if callable(method): invokers.append(lambda: method(**params))
        api_call = getattr(getattr(bot, "api", None), "call_action", None)
        if callable(api_call): invokers.append(lambda: api_call(action, **params))
        bot_call = getattr(bot, "call_action", None)
        if callable(bot_call): invokers.append(lambda: bot_call(action, **params))
        last = None
        for invoke in invokers:
            try:
                result = invoke()
                if inspect.isawaitable(result):
                    result = await asyncio.wait_for(result, timeout=8)
                return result
            except Exception as error:
                last = error
        if last is not None: raise last
        return None

    @staticmethod
    def _parse_cookies(result, fields):
        stack = [result]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                stack += list(item.values())
            elif isinstance(item, (list, tuple)):
                stack += list(item)
            elif isinstance(item, str) and "=" in item:
                for part in item.split(";"):
                    if "=" in part:
                        k, v = part.split("=", 1)
                        k, v = k.strip(), v.strip()
                        if k and v and k not in fields:
                            fields[k] = v

    async def _fetch_credentials(self) -> dict[str, Any]:
        clients = self._onebot_clients()
        if not clients:
            raise _Denied("neronet_credentials_unavailable", "没有可用的 OneBot 连接")
        fields: dict[str, str] = {}
        for bot in clients:
            for action in ("get_cookies", "get_credentials"):
                for domain in COOKIE_DOMAINS:
                    params = {"domain": domain} if domain else {}
                    try:
                        result = await self._call(bot, action, params)
                    except Exception:
                        continue
                    self._parse_cookies(result, fields)
                    if (fields.get("uin") or fields.get("p_uin")) and (fields.get("p_skey") or fields.get("skey")):
                        break
                if (fields.get("uin") or fields.get("p_uin")) and (fields.get("p_skey") or fields.get("skey")):
                    break
            if fields: break
        uin = str(fields.get("uin") or fields.get("p_uin") or "").lstrip("oO")
        if not uin.isdigit() or not (fields.get("p_skey") or fields.get("skey")):
            raise _Denied("neronet_credentials_unavailable",
                          "OneBot 未返回可用的 QQ 空间凭据（缺 uin 或 p_skey/skey）")
        cookie_text = "; ".join(f"{k}={v}" for k, v in fields.items())
        record = {"uin_masked": uin[:1] + "*" * max(0, len(uin)-3) + uin[-2:],
                  "fields": sorted(fields), "fetched_at": int(time.time()),
                  "cookie": cookie_text}
        def _save():
            target = self.data_root / "qzone-credential.json"
            target.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
            os.chmod(target, 0o600)
            # 同步给 companion 上游手动 Cookie 路径（qzone_cookie.txt）
            companion_dir = self.data_root.parent / "astrbot_plugin_private_companion"
            if companion_dir.is_dir():
                cookie_file = companion_dir / "qzone_cookie.txt"
                cookie_file.write_text(cookie_text, encoding="utf-8")
                os.chmod(cookie_file, 0o600)
        await asyncio.to_thread(_save)
        logger.info("[NeroNetLogin] QQ空间凭据已刷新 fields=%s", sorted(fields))
        return {"requested": True, "credential_ready": True,
                "uin_masked": record["uin_masked"], "fields": record["fields"]}
