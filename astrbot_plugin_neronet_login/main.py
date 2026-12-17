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
import hashlib
import http.cookiejar
import inspect
import json
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.star import Context, Star, StarTools, register
from astrbot.api.web import request

PLUGIN_NAME = "astrbot_plugin_neronet_login"
PLUGIN_VERSION = "1.2.8"
PREFIX = f"/{PLUGIN_NAME}"
# 刷新凭据本插件自己经 OneBot 取（get_cookies/get_credentials），
# 存本插件数据目录，并同步一份 qzone_cookie.txt 到 companion 数据目录，
# 让上游 companion 的手动 Cookie 路径能读到。不依赖 companion 路由。
COOKIE_DOMAINS = ("user.qzone.qq.com", "qzone.qq.com", "qq.com", "")
ONEBOT_NAMES = {"aiocqhttp", "onebot", "onebot_v11"}
# QQ 空间扫码走 ptlogin 网页二维码（与 NeroNet 的 QQ 客户端扫码分开）：
# 扫码成功后 check_sig 下发 p_skey/pt4_token，写给 companion 手动
# Cookie 路径（qzone_cookie.txt，陪伴优先读它）。appid/daid 是空间
# 网页登录的固定值；网络先直连，失败再试配置/环境/本地 7890 代理
# （容器里是 mihomo 旁路，手机同机部署是 FlClash，旧环境都保留）。
QZONE_APPID = "549000912"
QZONE_DAID = "5"
QZONE_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36")
QZONE_QR_TTL = 180
# 空间扫码凭据在有效期内不被 OneBot 自动刷新覆盖（OneBot 那套网页
# 凭据过期时正是靠空间扫码救回来，覆盖回去等于白扫）。
QZONE_CRED_PROTECT_SECONDS = 24 * 3600
QZONE_CRED_SOURCES = {"qzone-qr", "qzone-password"}
# ptlogin 账号密码的 RSA 公钥（2048 位模数/e=65537，网页登录固定值）。
QZONE_RSA_MODULUS = int(
    "E9A815AB9D6E86ABBF33A4AC64E9196D5BE44A09BD0ED6AE052914E1A865AC8331"
    "FED863DE8EA697E9A7F63329E5E23CDA09C72570F46775B7E39EA9670086F847D3"
    "C9C51963B131409B1E04265D9747419C635404CA651BBCBC87F99B8008F7F5824"
    "653E3658BE4BA73E4480156B390BB73BC1F8B33578E7A4E12440E9396F2552C1A"
    "FF1C92E797EBACDC37C109AB7BCE2367A19C56A033EE04534723CC2558CB27368"
    "F5B9D32C04D12DBD86BBD68B1D99B7C349A8453EA75D1B2E94491AB30ACF6C46A"
    "36A75B721B312BEDF4E7AAD21E54E9BCBCF8144C79B6E3C05EB4A1547750D224C"
    "0085D80E6DA3907C3D945051C13C7C1DCEFD6520EE8379C4F5231ED", 16)
QZONE_RSA_EXPONENT = 65537
QZONE_JS_VER = "26111016"
QZONE_LOGIN_PAGE = ("https://ui.ptlogin2.qq.com/cgi-bin/login?daid=5"
                    "&target=self&style=40&mibao_css=m_qzone"
                    "&appid=549000912&enable_qlogin=0&no_verifyimg=1"
                    "&s_url=https%3A%2F%2Fuser.qzone.qq.com%2F"
                    "&f_url=loginerroralert")


def _ok(data: Any) -> dict[str, Any]:
    return {"status": "ok", "message": "", "data": data}


def _failed(code: str, reason: str) -> dict[str, Any]:
    # 页面桥只转发 message，message 必须放中文原因（机器码只进 data.code），
    # 不然页面直接把英文机器码显示出来。
    return {"status": "error", "message": reason, "reason": reason,
            "data": {"code": code}}


class _Denied(Exception):
    def __init__(self, code: str, reason: str):
        super().__init__(reason)
        self.code = code
        self.reason = reason


@register(
    PLUGIN_NAME,
    "WWW-MuYu-Love",
    "QQ 与 QQ 空间分开登录：QQ 二维码/退出/凭据（NapCat/NeroNet 宿主 watcher 同步），ptlogin 空间二维码与账号密码。",
    PLUGIN_VERSION,
)
class NeroNetLoginPlugin(Star):
    def __init__(self, context: Context, config: dict[str, Any] | None = None):
        super().__init__(context, config)
        self.config = config if config is not None else {}
        self._registered: list[tuple[str, object]] = []
        self._cred_last_attempt = 0.0
        self._qzone_session: dict[str, Any] | None = None
        self._qzone_pw_session: dict[str, Any] | None = None
        self._qzone_lock = asyncio.Lock()
        try:
            self.data_root = Path(StarTools.get_data_dir(PLUGIN_NAME)).resolve()
            self.data_root.mkdir(parents=True, exist_ok=True)
        except Exception:
            logger.warning("[NeroNetLogin] 数据目录不可用，退回插件目录", exc_info=True)
            self.data_root = Path(__file__).resolve().parent
        self._register_routes()
        try:
            asyncio.get_running_loop().create_task(self._startup_refresh_credentials())
        except RuntimeError:
            pass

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
            (PREFIX + "/qzone-start", self.api_qzone_start, ["POST"],
             "Start QQ Zone ptlogin QR code login"),
            (PREFIX + "/qzone-status", self.api_qzone_status, ["GET"],
             "Poll QQ Zone ptlogin QR code login state"),
            (PREFIX + "/qzone-password-start", self.api_qzone_password_start,
             ["POST"], "Check QQ Zone ptlogin account, fetch captcha if needed"),
            (PREFIX + "/qzone-password-login", self.api_qzone_password_login,
             ["POST"], "QQ Zone ptlogin account/password login (password not stored)"),
            (PREFIX + "/qq-password-login", self.api_qq_password_login,
             ["POST"], "QQ account/password login (NeroNet has no such API)"),
            (PREFIX + "/qzone-refresh-credentials",
             self.api_qzone_refresh_credentials, ["POST"],
             "Refresh QQ Zone credentials (protected login kept)"),
            (PREFIX + "/qzone-logout", self.api_qzone_logout, ["POST"],
             "Clear QQ Zone credentials (log out of QZone only)"),
        )
        for route, handler, methods, description in routes:
            register_api(route, handler, methods, description)
            self._registered.append((route, handler))

    async def _startup_refresh_credentials(self) -> None:
        await asyncio.sleep(15)
        if (self.data_root / "qzone-logout.marker").is_file():
            return
        if self._qzone_credential_protected():
            logger.info("[NeroNetLogin] 空间扫码凭据有效期内，跳过启动自动刷新")
            return
        try:
            await self._fetch_credentials()
        except Exception as error:
            logger.warning("[NeroNetLogin] 启动刷新凭据失败: %s", error)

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

    def _napcat_status(self) -> dict[str, Any] | None:
        """NapCat 宿主 watcher 同步的状态文件（新鲜才用，旧 NeroNet 路径保留兜底）。

        watcher 在宿主侧经 NapCat WebUI 查登录状态、同步二维码进数据目录，
        插件不持有 WebUI token。文件超过 20 秒没更新视为 watcher 不在跑。
        """
        for directory in self._sync_dirs():
            try:
                payload = json.loads(
                    (directory / "napcat-status.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            if time.time() - float(payload.get("ts") or 0) > 20:
                continue
            return {
                "reachable": payload.get("reachable") is True,
                "waiting": payload.get("waiting") is True,
                "ready": payload.get("ready") is True,
                "state": str(payload.get("state") or ""),
            }
        return None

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
            result = await asyncio.to_thread(self._napcat_status)
            if result is None:
                result = await asyncio.to_thread(self._neronet_status)
            result.update(await asyncio.to_thread(self._neronet_qr))
            # 已登录且凭据文件缺失/超过 6 小时，顺手自己取一次，页面不再报错
            cred = self.data_root / "qzone-credential.json"
            stale = True
            try:
                stale = (time.time() - cred.stat().st_mtime) > 6 * 3600
            except OSError:
                stale = True
            record = self._credential_record()
            result["credential_source"] = str(record.get("source") or "")
            if self._qzone_credential_protected(record):
                stale = False
            if (self.data_root / "qzone-logout.marker").is_file():
                stale = False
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
        record = self._credential_record()
        if self._qzone_credential_protected(record):
            # 手动点 QQ「刷新凭据」也不能覆盖空间扫码/密码凭据，
            # OneBot 网页凭据过期时覆盖回去空间就又断了。
            return {"requested": True, "credential_ready": True,
                    "uin_masked": str(record.get("uin_masked") or ""),
                    "fields": record.get("fields") or [],
                    "source": str(record.get("source") or ""),
                    "protected": True}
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
                    got: dict[str, str] = {}
                    self._parse_cookies(result, got)
                    if got:
                        import hashlib
                        logger.info("[NeroNetLogin] 凭据来源 action=%s domain=%s fields=%s p_skey_hash=%s",
                                    action, domain or "-", sorted(got),
                                    hashlib.sha256(str(got.get("p_skey") or "").encode()).hexdigest()[:8])
                        for _k, _v in got.items():
                            fields.setdefault(_k, _v)
            if fields: break
        return await self._store_credentials(fields, "onebot")

    def _credential_record(self) -> dict[str, Any]:
        try:
            record = json.loads(
                (self.data_root / "qzone-credential.json")
                .read_text(encoding="utf-8"))
            return record if isinstance(record, dict) else {}
        except Exception:
            return {}

    def _qzone_credential_protected(self, record=None) -> bool:
        record = self._credential_record() if record is None else record
        if record.get("source") not in QZONE_CRED_SOURCES:
            return False
        fetched = record.get("fetched_at")
        return isinstance(fetched, (int, float)) and \
            (time.time() - fetched) < QZONE_CRED_PROTECT_SECONDS

    async def _store_credentials(self, fields, source):
        uin = str(fields.get("uin") or fields.get("p_uin") or "").lstrip("oO")
        if not uin.isdigit() or not (fields.get("p_skey") or fields.get("skey")):
            raise _Denied("neronet_credentials_unavailable",
                          "未拿到可用的 QQ 空间凭据（缺 uin 或 p_skey/skey）")
        order = ("uin", "p_uin", "skey", "p_skey", "pt4_token", "pt_key",
                 "qzonetoken", "RK", "ptcz", "ptui_loginuin")
        keys = [k for k in order if fields.get(k)] + \
            [k for k in fields if k not in order and fields.get(k)]
        cookie_text = "; ".join(f"{k}={fields[k]}" for k in keys)
        record = {"uin_masked": uin[:1] + "*" * max(0, len(uin)-3) + uin[-2:],
                  "fields": sorted(fields), "fetched_at": int(time.time()),
                  "source": source, "cookie": cookie_text}
        def _save():
            (self.data_root / "qzone-logout.marker").unlink(missing_ok=True)
            target = self.data_root / "qzone-credential.json"
            target.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
            os.chmod(target, 0o600)
            # 同步给 companion 上游手动 Cookie 路径（qzone_cookie.txt），
            # 陪伴取凭据时手动 Cookie 优先于 OneBot。
            companion_dir = self.data_root.parent / "astrbot_plugin_private_companion"
            if companion_dir.is_dir():
                cookie_file = companion_dir / "qzone_cookie.txt"
                cookie_file.write_text(cookie_text, encoding="utf-8")
                os.chmod(cookie_file, 0o600)
        await asyncio.to_thread(_save)
        logger.info("[NeroNetLogin] QQ空间凭据已保存 source=%s fields=%s",
                    source, sorted(fields))
        return {"requested": True, "credential_ready": True,
                "uin_masked": record["uin_masked"], "fields": record["fields"],
                "source": source}

    # ---- QQ 空间扫码（ptlogin，与 QQ 登录分开） ------------------------

    def _qzone_proxy_candidates(self) -> list[str | None]:
        candidates: list[str | None] = [None]  # 先直连
        configured = str(self.config.get("qzone_proxy") or "").strip()
        env_proxy = str(os.environ.get("https_proxy")
                        or os.environ.get("HTTPS_PROXY") or "").strip()
        for proxy in (configured, env_proxy, "http://127.0.0.1:7890"):
            if proxy and proxy not in candidates:
                candidates.append(proxy)
        return candidates

    @staticmethod
    def _qzone_opener(proxy):
        jar = http.cookiejar.CookieJar()
        proxy_map = {"http": proxy, "https": proxy} if proxy else {}
        opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(jar),
            urllib.request.ProxyHandler(proxy_map))
        return opener, jar

    @staticmethod
    def _qzone_get(opener, url, referer="https://qzone.qq.com/"):
        request_obj = urllib.request.Request(url, headers={
            "User-Agent": QZONE_UA, "Referer": referer})
        with opener.open(request_obj, timeout=12) as response:
            return response.read(2 * 1024 * 1024)

    @staticmethod
    def _hash33(value: str) -> int:
        result = 0
        for char in value:
            result += (result << 5) + ord(char)
        return result & 2147483647

    @staticmethod
    def _gtk(secret: str) -> int:
        result = 5381
        for char in secret:
            result += (result << 5) + ord(char)
        return result & 2147483647

    def _start_qzone_login(self) -> dict[str, Any]:
        url = ("https://ssl.ptlogin2.qq.com/ptqrshow?"
               + urllib.parse.urlencode({
                   "appid": QZONE_APPID, "e": "2", "l": "M", "s": "3",
                   "d": "72", "v": "4", "t": f"{time.time():.6f}",
                   "daid": QZONE_DAID, "pt_3rd_aid": "0"}))
        last_error = None
        for proxy in self._qzone_proxy_candidates():
            opener, jar = self._qzone_opener(proxy)
            try:
                png = self._qzone_get(opener, url)
            except Exception as error:
                last_error = error
                continue
            qrsig = next((c.value for c in jar if c.name == "qrsig"), "")
            if not png.startswith(b"\x89PNG") or not qrsig:
                last_error = ValueError("ptlogin 未返回二维码")
                continue
            self._qzone_session = {
                "opener": opener, "jar": jar, "qrsig": qrsig,
                "created": time.time(), "state": "waiting",
                "last_poll": 0.0, "result": None}
            logger.info("[NeroNetLogin] QQ空间二维码已生成 route=%s",
                        "proxy" if proxy else "direct")
            return {"state": "waiting",
                    "qr": "data:image/png;base64,"
                          + base64.b64encode(png).decode("ascii"),
                    "qr_at": int(time.time() * 1000),
                    "expires_in": QZONE_QR_TTL}
        raise _Denied("qzone_qr_failed",
                      f"空间二维码没拿到：{last_error}")

    def _qzone_credential_state(self) -> dict[str, Any]:
        record = self._credential_record()
        if not record or (self.data_root / "qzone-logout.marker").is_file():
            return {"state": "idle", "credential_ready": False,
                    "credential_source": "", "uin_masked": ""}
        return {"state": "logged_in", "credential_ready": True,
                "credential_source": str(record.get("source") or ""),
                "uin_masked": str(record.get("uin_masked") or ""),
                "fetched_at": record.get("fetched_at")}

    def _poll_qzone_login(self) -> dict[str, Any]:
        session = self._qzone_session
        if not session:
            return self._qzone_credential_state()
        if session.get("result"):
            result = dict(session["result"])
            result.pop("fields", None)
            result.setdefault("credential_ready", True)
            return result
        if time.time() - session["created"] > QZONE_QR_TTL:
            session["state"] = "expired"
            # 旧二维码会话过期不能盖掉已登录凭据（密码登录成功后
            # 刷新页面曾误显二维码过期）：有凭据就报已登录。
            cred = self._qzone_credential_state()
            return cred if cred["credential_ready"] else {"state": "expired"}
        if time.time() - session["last_poll"] < 1.5:
            return {"state": session["state"],
                    "credential_ready": self._qzone_credential_state()["credential_ready"]}
        session["last_poll"] = time.time()
        params = {
            "u1": "https://user.qzone.qq.com/",
            "ptqrtoken": self._hash33(session["qrsig"]),
            "ptredirect": "0", "h": "1", "t": "1", "g": "1",
            "from_ui": "1", "ptlang": "2052",
            "action": f"0-0-{int(time.time() * 1000)}",
            "js_ver": "24020516", "js_type": "1", "login_sig": "",
            "pt_uistyle": "40", "aid": QZONE_APPID, "daid": QZONE_DAID}
        url = ("https://ssl.ptlogin2.qq.com/ptqrlogin?"
               + urllib.parse.urlencode(params))
        try:
            text = self._qzone_get(session["opener"], url).decode(
                "utf-8", "replace")
        except Exception as error:
            logger.warning("[NeroNetLogin] 空间扫码轮询失败: %s", error)
            return {"state": session["state"],
                    "credential_ready": self._qzone_credential_state()["credential_ready"]}
        parts = re.findall(r"'([^']*)'", text)
        code = parts[0] if parts else ""
        if code == "66":
            session["state"] = "waiting"
        elif code == "67":
            session["state"] = "scanned"
        elif code == "65":
            session["state"] = "expired"
        elif code == "0" and len(parts) > 2 and parts[2]:
            return self._finish_qzone_login(session, parts[2])
        else:
            session["state"] = "failed"
            logger.warning("[NeroNetLogin] 空间扫码返回 code=%s", code)
            cred = self._qzone_credential_state()
            if cred["credential_ready"]:
                return cred
        return {"state": session["state"],
                "credential_ready": self._qzone_credential_state()["credential_ready"]}

    def _finish_qzone_login(self, session, redirect_url):
        opener, jar = session["opener"], session["jar"]
        try:
            self._qzone_get(opener, redirect_url,
                            referer="https://ssl.ptlogin2.qq.com/")
        except Exception as error:
            logger.warning("[NeroNetLogin] 空间 check_sig 失败: %s", error)
        fields = {c.name: c.value for c in jar if c.value}
        if not fields.get("p_skey"):
            # 有的链路 check_sig 只下发 pt4_token，再访空间首页补 p_skey。
            uin = str(fields.get("uin") or fields.get("p_uin") or "").lstrip("oO")
            for extra in ("https://user.qzone.qq.com/" + uin,
                          "https://h5.qzone.qq.com/mqzone/index"):
                try:
                    self._qzone_get(opener, extra)
                except Exception:
                    continue
                fields = {c.name: c.value for c in jar if c.value}
                if fields.get("p_skey"):
                    break
        fields.pop("qrsig", None)
        feed_ok, feed_code = self._verify_qzone_feed(opener, fields)
        result = {"state": "success", "fields": fields,
                  "feed_ok": feed_ok, "feed_code": feed_code}
        session["state"] = "success"
        session["result"] = {k: v for k, v in result.items() if k != "fields"}
        logger.info("[NeroNetLogin] QQ空间扫码成功 fields=%s feed_ok=%s code=%s",
                    sorted(fields), feed_ok, feed_code)
        return result

    def _verify_qzone_feed(self, opener, fields):
        uin = str(fields.get("uin") or fields.get("p_uin") or "").lstrip("oO")
        secret = fields.get("p_skey") or fields.get("skey") or ""
        if not uin.isdigit() or not secret:
            return False, "missing"
        params = {
            "uin": uin, "hostUin": uin, "inCharset": "utf-8",
            "outCharset": "utf-8", "notice": "0", "sort": "0", "pos": "0",
            "num": "1", "code_version": "1", "format": "jsonp",
            "need_private_comment": "1", "g_tk": self._gtk(secret)}
        url = ("https://user.qzone.qq.com/proxy/domain/taotao.qq.com"
               "/cgi-bin/emotion_cgi_msglist_v6?"
               + urllib.parse.urlencode(params))
        try:
            text = self._qzone_get(
                opener, url,
                referer=f"https://user.qzone.qq.com/{uin}").decode(
                    "utf-8", "replace")
        except Exception as error:
            logger.warning("[NeroNetLogin] 空间动态验证失败: %s", error)
            return False, "request_failed"
        match = re.search(r'"code"\s*:\s*(-?\d+)', text)
        code = match.group(1) if match else "unknown"
        return code == "0", code

    # ---- QQ 空间账号密码（ptlogin，与扫码分开） ------------------------
    # 密码只在本请求内存里加密后发给 ptlogin，不落盘、不写日志；
    # 验证码图片只回页面显示，会话（cookie/salt）只存内存 3 分钟。

    @staticmethod
    def _ptlogin_parts(text: str) -> list[str]:
        return re.findall(r"'([^']*)'", text or "")

    @staticmethod
    def _ptlogin_salt(raw: str) -> bytes:
        # check 返回的 salt 是 \xNN 转义串，还原成原始字节。
        return re.sub(r"\\x([0-9a-fA-F]{2})",
                      lambda m: chr(int(m.group(1), 16)), raw or "") \
            .encode("latin-1", "replace")

    @staticmethod
    def _tx_tea_encrypt(data: bytes, key: bytes) -> bytes:
        # 腾讯 TEA 变体：16 轮、随机填充、CBC 反馈（与 ptlogin 网页一致）。
        def u32(buf, off):
            return int.from_bytes(buf[off:off + 4].ljust(4, b"\0"), "big")

        def block(buf):
            v0, v1 = u32(buf, 0), u32(buf, 4)
            k = [u32(key, i * 4) for i in range(4)]
            delta, total = 2654435769, 0
            for _ in range(16):
                total = (total + delta) & 0xFFFFFFFF
                v0 = (v0 + ((((v1 << 4) & 0xFFFFFFFF) + k[0]) & 0xFFFFFFFF
                            ^ ((v1 + total) & 0xFFFFFFFF)
                            ^ (((v1 >> 5) + k[1]) & 0xFFFFFFFF))) & 0xFFFFFFFF
                v1 = (v1 + ((((v0 << 4) & 0xFFFFFFFF) + k[2]) & 0xFFFFFFFF
                            ^ ((v0 + total) & 0xFFFFFFFF)
                            ^ (((v0 >> 5) + k[3]) & 0xFFFFFFFF))) & 0xFFFFFFFF
            return v0.to_bytes(4, "big") + v1.to_bytes(4, "big")

        pad = (8 - (len(data) + 10) % 8) % 8
        plain = bytearray()
        plain.append((secrets.randbelow(256) & 0xF8) | pad)
        plain += secrets.token_bytes(pad + 2)
        plain += data
        plain += b"\0" * 7
        # 反馈顺序与 c_login_2.js 一致：明文先异或上一密文块，
        # TEA 输出再异或上一明文块（写反服务端解不开，报 code=7）。
        out, prev_out, prev_in = bytearray(), bytes(8), bytes(8)
        for off in range(0, len(plain), 8):
            chunk = bytes(a ^ b for a, b in zip(plain[off:off + 8], prev_out))
            enc = block(chunk)
            out += bytes(a ^ b for a, b in zip(enc, prev_in))
            prev_out, prev_in = bytes(out[off:off + 8]), chunk
        return bytes(out)

    @classmethod
    def _qzone_encrypt_password(cls, password: str, salt: bytes,
                                vcode: str) -> str:
        # ptlogin getEncryption（现行 c_login_2.js）：先 TEA 后 RSA。
        # TEA 明文 = md5(密码)原始字节 + salt + 验证码长度(2字节) + 验证码大写，
        # TEA 密钥 = md5(md5(密码)原始字节 + salt)；
        # RSA 明文 = TEA 密文长度(2字节) + TEA 密文，PKCS#1 v1.5，e=65537。
        h1 = hashlib.md5(password.encode("utf-8")).digest()
        s2 = hashlib.md5(h1 + salt).digest()
        vcode_bytes = (vcode or "").upper().encode("utf-8")
        plain = h1 + salt + len(vcode_bytes).to_bytes(2, "big") + vcode_bytes
        tea = cls._tx_tea_encrypt(plain, s2)
        rsa_plain = len(tea).to_bytes(2, "big") + tea
        size = (QZONE_RSA_MODULUS.bit_length() + 7) // 8
        padding = bytearray()
        while len(padding) < size - len(rsa_plain) - 3:
            padding += bytes(b for b in secrets.token_bytes(64) if b)
        em = (b"\x00\x02" + bytes(padding[:size - len(rsa_plain) - 3])
              + b"\x00" + rsa_plain)
        rsa = pow(int.from_bytes(em, "big"), QZONE_RSA_EXPONENT,
                  QZONE_RSA_MODULUS).to_bytes(size, "big")
        encoded = base64.b64encode(rsa).decode()
        return encoded.translate(str.maketrans({"/": "-", "+": "*", "=": "_"}))

    async def _request_json(self) -> dict[str, Any]:
        try:
            raw = await request.body()
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            data = {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _valid_uin(value) -> str:
        uin = str(value or "").strip()
        return uin if uin.isdigit() and 5 <= len(uin) <= 12 else ""

    def _qzone_password_start(self, uin: str) -> dict[str, Any]:
        last_error = None
        for proxy in self._qzone_proxy_candidates():
            opener, jar = self._qzone_opener(proxy)
            try:
                # 先访登录页拿 pt_login_sig，check/login 都要带 login_sig。
                self._qzone_get(opener, QZONE_LOGIN_PAGE,
                                referer="https://qzone.qq.com/")
                login_sig = next((c.value for c in jar
                                  if c.name == "pt_login_sig"), "")
                params = {
                    "regmaster": "", "pt_tea": "2", "pt_vcode": "1",
                    "uin": uin, "appid": QZONE_APPID,
                    "js_ver": QZONE_JS_VER, "js_type": "1",
                    "login_sig": login_sig,
                    "u1": "https://user.qzone.qq.com/",
                    "r": f"{time.time() % 1:.6f}", "pt_uistyle": "40",
                    "daid": QZONE_DAID, "pt_3rd_aid": "0"}
                url = ("https://ssl.ptlogin2.qq.com/check?"
                       + urllib.parse.urlencode(params))
                text = self._qzone_get(
                    opener, url, referer=QZONE_LOGIN_PAGE).decode(
                        "utf-8", "replace")
            except Exception as error:
                last_error = error
                continue
            parts = self._ptlogin_parts(text)
            if len(parts) < 4:
                last_error = ValueError("ptlogin check 返回异常")
                continue
            # ptui_checkVC(ret, code/cap_cd, salt, verifysession,
            #              isRandSalt, ptdrvs, sessionID)
            code = parts[0]
            if code == "2":
                raise _Denied("qzone_account_invalid",
                              "这个账号不存在或状态异常，换扫码试试")
            need_captcha = code == "1"
            session = {
                "opener": opener, "jar": jar, "uin": uin,
                "salt": self._ptlogin_salt(parts[2]),
                "verifycode": "" if need_captcha else parts[1],
                "cap_cd": parts[1] if need_captcha else "",
                "verifysession": parts[3] if len(parts) > 3 else "",
                "randsalt": parts[4] if len(parts) > 4 else "0",
                "ptdrvs": parts[5] if len(parts) > 5 else "",
                "sid": parts[6] if len(parts) > 6 else "",
                "login_sig": login_sig,
                "need_captcha": need_captcha,
                "created": time.time(), "state": "waiting", "result": None}
            captcha = ""
            if need_captcha:
                cap_url = ("https://ssl.captcha.qq.com/getimage?"
                           + urllib.parse.urlencode({
                               "aid": QZONE_APPID, "uin": uin,
                               "cap_cd": session["cap_cd"],
                               "r": f"{time.time() % 1:.6f}"}))
                try:
                    image = self._qzone_get(opener, cap_url,
                                            referer=QZONE_LOGIN_PAGE)
                except Exception:
                    image = b""
                if image.startswith(b"\xff\xd8") or image.startswith(b"\x89PNG"):
                    mime = "image/jpeg" if image.startswith(b"\xff\xd8") \
                        else "image/png"
                    captcha = (f"data:{mime};base64,"
                               + base64.b64encode(image).decode("ascii"))
            self._qzone_pw_session = session
            logger.info("[NeroNetLogin] 空间账号密码 check code=%s captcha=%s",
                        code, bool(captcha))
            return {"need_captcha": need_captcha, "captcha": captcha,
                    "captcha_slider": bool(need_captcha and not captcha)}
        raise _Denied("qzone_password_check_failed",
                      "空间登录检查没通，网络异常，稍后再试或换扫码")

    def _qzone_password_login(self, uin: str, password: str,
                              captcha: str) -> dict[str, Any]:
        session = self._qzone_pw_session
        if not session or session.get("uin") != uin \
                or time.time() - session["created"] > QZONE_QR_TTL:
            raise _Denied("qzone_password_session_expired",
                          "验证码会话过期，点验证码图片刷新再登录")
        vcode = (captcha or session.get("verifycode") or "").strip()
        if session["need_captcha"] and not vcode:
            raise _Denied("qzone_captcha_required", "请输入验证码")
        encrypted = self._qzone_encrypt_password(password, session["salt"], vcode)
        jar_cookies = {c.name: c.value for c in session["jar"] if c.value}
        params = {
            "u": uin, "p": encrypted, "verifycode": vcode,
            # 要验证码时 pt_vcode_v1=1（图片/滑块都算），免验证码的
            # 默认 verifycode（! 开头）才是 0，与 c_login_2.js 一致。
            "pt_vcode_v1": "1" if session["need_captcha"] else "0",
            "pt_verifysession_v1": session.get("verifysession")
            or jar_cookies.get("verifysession")
            or jar_cookies.get("ptvfsession") or "",
            "pt_randsalt": session.get("randsalt") or "0",
            "aid": QZONE_APPID, "daid": QZONE_DAID,
            "u1": "https://user.qzone.qq.com/", "ptredirect": "0",
            "h": "1", "t": "1", "g": "1", "from_ui": "1",
            "ptlang": "2052", "js_ver": QZONE_JS_VER, "js_type": "1",
            "login_sig": session.get("login_sig") or "",
            "pt_uistyle": "40",
            "action": f"{3 if session['need_captcha'] else 2}-1-"
                      f"{int(time.time() * 1000)}",
            "mibao_css": "m_qzone", "o1vId": ""}
        if session.get("ptdrvs"):
            params["ptdrvs"] = session["ptdrvs"]
        if session.get("sid"):
            params["sid"] = session["sid"]
        url = ("https://ssl.ptlogin2.qq.com/login?"
               + urllib.parse.urlencode(params))
        try:
            text = self._qzone_get(session["opener"], url,
                                   referer=QZONE_LOGIN_PAGE).decode(
                                       "utf-8", "replace")
        except Exception:
            raise _Denied("qzone_password_login_failed",
                          "空间登录请求没通，网络异常，稍后再试或换扫码")
        parts = self._ptlogin_parts(text)
        code = parts[0] if parts else ""
        if code == "0" and len(parts) > 2 and parts[2]:
            result = self._finish_qzone_login(session, parts[2])
            logger.info("[NeroNetLogin] QQ空间账号密码登录成功 feed_ok=%s",
                        result.get("feed_ok"))
            return result
        message = re.sub(r"<[^>]+>", "", parts[4] if len(parts) > 4 else "") \
            .strip()[:120]
        logger.warning("[NeroNetLogin] 空间账号密码登录失败 code=%s 原因=%s",
                       code, message)
        hints = {"3": "账号或密码不对，请重新输入",
                 "4": "验证码不对，点图片刷新验证码",
                 "7": "提交参数错误，点图片刷新验证码再试，不行换扫码",
                 "19": "账号要安全验证，换扫码登录",
                 "10009": "要滑块验证，换扫码登录"}
        raise _Denied("qzone_password_login_failed",
                      message or hints.get(
                          code, "空间登录没成功，换扫码试试"))

    async def api_qzone_password_start(self) -> dict[str, Any]:
        try:
            self._require_operator()
            data = await self._request_json()
            uin = self._valid_uin(data.get("uin"))
            if not uin:
                return _failed("qzone_uin_invalid", "请输入正确的 QQ 号")
            async with self._qzone_lock:
                return _ok(await asyncio.to_thread(
                    self._qzone_password_start, uin))
        except _Denied as error:
            return _failed(error.code, error.reason)

    async def api_qzone_password_login(self) -> dict[str, Any]:
        password = ""
        try:
            self._require_operator()
            data = await self._request_json()
            uin = self._valid_uin(data.get("uin"))
            password = str(data.get("password") or "")
            captcha = str(data.get("captcha") or "")
            data.clear()
            if not uin or not password:
                return _failed("qzone_password_required", "请输入 QQ 号和密码")
            async with self._qzone_lock:
                result = await asyncio.to_thread(
                    self._qzone_password_login, uin, password, captcha)
                fields = result.pop("fields", None)
                if result.get("state") == "success" and fields:
                    info = await self._store_credentials(
                        fields, "qzone-password")
                    result.update(info)
                    self._qzone_pw_session = None
                    self._qzone_session = None
                return _ok(result)
        except _Denied as error:
            return _failed(error.code, error.reason)
        finally:
            password = ""

    async def api_qq_password_login(self) -> dict[str, Any]:
        # NeroNet 只有 QQ 客户端扫码/VNC 登录，没有账号密码接口
        # （它的 /api/login 是管理界面密码，不是 QQ 密码）。
        try:
            self._require_operator()
        except _Denied as error:
            return _failed(error.code, error.reason)
        return _failed("qq_password_unsupported",
                       "QQ 本体只支持扫码登录，账号密码没有发送")

    async def api_qzone_start(self) -> dict[str, Any]:
        try:
            self._require_operator()
            async with self._qzone_lock:
                return _ok(await asyncio.to_thread(self._start_qzone_login))
        except _Denied as error:
            return _failed(error.code, error.reason)

    async def api_qzone_status(self) -> dict[str, Any]:
        try:
            self._require_operator()
            async with self._qzone_lock:
                result = await asyncio.to_thread(self._poll_qzone_login)
                fields = result.pop("fields", None)
                if result.get("state") == "success" and isinstance(fields, dict):
                    info = await self._store_credentials(fields, "qzone-qr")
                    result.update(info)
                    if self._qzone_session:
                        cached = dict(result); cached.pop("fields", None)
                        self._qzone_session["result"] = cached
                return _ok(result)
        except _Denied as error:
            return _failed(error.code, error.reason)


    async def api_qzone_refresh_credentials(self) -> dict[str, Any]:
        try:
            self._require_operator()
            record = self._credential_record()
            if self._qzone_credential_protected(record):
                # 空间扫码/密码凭据保护期内不被 OneBot 覆盖，
                # 只把现有凭据重新同步给陪伴并续期。
                fields = {}
                for part in str(record.get("cookie") or "").split(";"):
                    if "=" in part:
                        k, v = part.split("=", 1)
                        fields[k.strip()] = v.strip()
                info = await self._store_credentials(
                    fields, str(record.get("source") or "qzone-qr"))
                info["state"] = "logged_in"
                return _ok(info)
            info = await self._fetch_credentials()
            info["state"] = "logged_in"
            return _ok(info)
        except _Denied as error:
            return _failed(error.code, error.reason)
        except Exception:
            logger.warning("[NeroNetLogin] 空间刷新凭据失败", exc_info=True)
            return _failed("qzone_credentials_failed",
                           "空间刷新凭据没完成，稍后再试")

    async def api_qzone_logout(self) -> dict[str, Any]:
        try:
            self._require_operator()
            def _clear():
                (self.data_root / "qzone-credential.json").unlink(
                    missing_ok=True)
                companion_dir = (self.data_root.parent
                                 / "astrbot_plugin_private_companion")
                (companion_dir / "qzone_cookie.txt").unlink(missing_ok=True)
                # 标记防 QQ 已登录时自动刷新把空间凭据又取回来；
                # 下次空间登录/手动刷新凭据时清除。
                (self.data_root / "qzone-logout.marker").write_text(
                    str(int(time.time())), encoding="utf-8")
            await asyncio.to_thread(_clear)
            self._qzone_session = None
            self._qzone_pw_session = None
            logger.info("[NeroNetLogin] QQ空间凭据已清除（退出空间）")
            return _ok({"state": "idle", "credential_ready": False})
        except _Denied as error:
            return _failed(error.code, error.reason)
