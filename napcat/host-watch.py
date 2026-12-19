#!/usr/bin/env python3
# NapCat 宿主 watcher：把登录状态/二维码同步进 QQ扫码登录插件数据目录，
# 消费插件的刷新/退出标记，登录后自动配 OneBot 反向 WS 连 AstrBot。
# 环境判断：没有 napcat 容器就退出（手机/NeroNet 环境不受影响，旧 watcher 照旧）。
import fcntl, hashlib, json, os, subprocess, sys, time, urllib.request
from pathlib import Path

HOME = Path.home()
NAPCAT_DIR = HOME / "migrate/napcat"
PLUGIN_DATA = HOME / "migrate/astrbot/data/plugin_data/astrbot_plugin_neronet_login"
WEBUI = "http://127.0.0.1:6099"
ONEBOT_WS = "ws://astrbot:6199/ws"

def log(*a):
    print(time.strftime("%F %T"), *a, flush=True)

def docker(*args, timeout=30):
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)

class WebUI:
    def __init__(self):
        self.cred = None
        self.cred_at = 0
    def _auth(self):
        token = json.load(open(NAPCAT_DIR / "config/webui.json")).get("token", "")
        h = hashlib.sha256((token + ".napcat").encode()).hexdigest()
        data = self._post("/api/auth/login", {"hash": h}, auth=False)
        self.cred = data["data"]["Credential"]
        self.cred_at = time.time()
    def _post(self, path, body, auth=True, timeout=8):
        if auth and (not self.cred or time.time() - self.cred_at > 3000):
            self._auth()
        req = urllib.request.Request(WEBUI + path, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json",
                     **({"Authorization": "Bearer " + self.cred} if auth and self.cred else {})})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    def post(self, path, body=None, timeout=8, retry=True):
        try:
            return self._post(path, body or {}, timeout=timeout)
        except Exception:
            if not retry:
                raise
            self.cred = None
            return self._post(path, body or {}, timeout=timeout)

def atomic_write(path, data_bytes):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data_bytes)
    os.replace(tmp, path)

def onebot_config():
    return {
        "network": {
            "httpServers": [{"name": "http-server", "enable": True, "port": 3000,
                             "host": "0.0.0.0", "enableWebsocket": False,
                             "messagePostFormat": "array", "token": "", "debug": False}],
            "httpClients": [],
            "websocketServers": [],
            "websocketClients": [{"name": "astrbot", "enable": True, "url": ONEBOT_WS,
                                  "messagePostFormat": "array", "reportSelfMessage": False,
                                  "reconnectInterval": 5000, "token": "", "debug": False,
                                  "heartInterval": 30000}],
        },
        "musicSignUrl": "", "enableLocalFile2Url": False, "parseMultMsg": False,
    }

def ensure_onebot_file(uin):
    """预写 onebot11_<uin>.json，登录时 NapCat 直接加载（已有配置则合并补反向 WS）。"""
    if not uin:
        return
    path = NAPCAT_DIR / "config" / f"onebot11_{uin}.json"
    cfg = onebot_config()
    if path.is_file():
        try:
            old = json.load(open(path))
            clients = old.get("network", {}).get("websocketClients", [])
            if any(c.get("url") == ONEBOT_WS and c.get("enable") for c in clients):
                return
            old.setdefault("network", {}).setdefault("websocketClients", []).append(
                cfg["network"]["websocketClients"][0])
            cfg = old
        except Exception:
            pass
    atomic_write(path, json.dumps(cfg, ensure_ascii=False, indent=2).encode())
    log("onebot config written for uin ***" + str(uin)[-4:])


def clear_auto_login():
    """清 WebUI autoLoginAccount，防容器重启后自动快速登录回原账号。"""
    path = NAPCAT_DIR / "config" / "webui.json"
    try:
        cfg = json.load(open(path))
        if cfg.get("autoLoginAccount"):
            cfg["autoLoginAccount"] = ""
            atomic_write(path, json.dumps(cfg, ensure_ascii=False, indent=2).encode())
            log("autoLoginAccount cleared")
    except Exception as e:
        log("clear autoLoginAccount failed:", e)

def do_logout(ui):
    """退出 QQ 登录。

    NapCat 4.18.x WebUI 没有 QQ 退出路由（/api/QQLogin/Logout 实测 404，
    路由表只有 RestartNapCat/RefreshQRcode 等），先试该路由，将来版本
    若提供则直接用；不可用时走兜底：停容器使账号离线、清
    autoLoginAccount 防自动快速登录、重启容器重新出二维码。与 NeroNet
    watcher 停 QQ 清登录态同一思路，QQ 数据本身保留。
    """
    try:
        r = ui.post("/api/QQLogin/Logout")
        log("Logout", r.get("code"), r.get("message"))
        if r.get("code") == 0:
            return True
    except Exception as e:
        log("Logout route unavailable:", repr(e)[:120])
    log("logout fallback: stop napcat, clear auto login, start")
    docker("stop", "napcat", timeout=60)
    clear_auto_login()
    try:
        (PLUGIN_DATA / "neronet-login-qr.png").unlink()
    except OSError:
        pass
    r = docker("start", "napcat", timeout=60)
    log("napcat start rc", r.returncode)
    return r.returncode == 0

def main():
    # 开机时容器可能还没起来：等最多10分钟再判无容器，避免watcher先退出后无人拉起
    for i in range(120):
        try:
            if docker("inspect", "napcat").returncode == 0:
                break
        except Exception as e:
            log("docker inspect wait:", repr(e)[:80])
        if i == 0:
            log("waiting napcat container...")
        time.sleep(5)
    else:
        log("no napcat container, exit")
        return
    lock = open(NAPCAT_DIR / "host-watch.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("already running, exit")
        return
    PLUGIN_DATA.mkdir(parents=True, exist_ok=True)
    # 预写 OneBot 配置：uin 从已有空间凭据文件取（不打印全号）
    try:
        try:
            rec = json.load(open(PLUGIN_DATA / "qzone-credential.json"))
        except PermissionError:
            out = docker("exec", "astrbot", "python3", "-c",
                         "import json,re;c=json.load(open('/AstrBot/data/plugin_data/"
                         "astrbot_plugin_neronet_login/qzone-credential.json'))"
                         ".get('cookie','');m=re.search(r'uin=o?(\\d+)',c);"
                         "print(m.group(1) if m else '')").stdout.strip()
            rec = {"fields": {"uin": out}}
        fields = rec.get("fields") or rec
        uin = str(fields.get("uin") or "").lstrip("o") if isinstance(fields, dict) else ""
        if not uin:
            import re as _re
            m = _re.search(r"uin=o?(\d+)", str(rec.get("cookie") or ""))
            uin = m.group(1) if m else ""
        ensure_onebot_file(uin)
    except Exception as e:
        log("prewrite onebot config skipped:", e)
    ui = WebUI()
    last_qr_url = ""
    onebot_done = False
    last_restart_at = 0.0   # 最近一次停/启 napcat 的时间（退出兜底/自愈重启）
    offline_since = None    # 未登录且无二维码的起始时间
    last_refresh_at = 0.0
    while True:
        try:
            # 插件标记
            for flag, action in (("neronet-qr-refresh.request", "refresh"),
                                 ("neronet-logout.request", "logout")):
                p = PLUGIN_DATA / flag
                if p.is_file():
                    p.unlink()
                    # 插件把标记写进每个同步目录，陪伴目录那份一并清掉防残留
                    try:
                        (PLUGIN_DATA.parent / "astrbot_plugin_private_companion" / flag).unlink()
                    except OSError:
                        pass
                    log("flag", action)
                    if action == "refresh":
                        if time.time() - last_refresh_at < 5:
                            log("refresh skipped (cooldown)")
                        else:
                            last_refresh_at = time.time()
                            try:
                                r = ui.post("/api/QQLogin/RefreshQRCode",
                                            timeout=15, retry=False)
                                log("RefreshQRCode", r.get("code"), r.get("message"))
                            except Exception as e:
                                # 刷新失败不拖死本轮：状态查询照常走，
                                # 核心没初始化的自愈由下方离线无码看门狗处理
                                log("RefreshQRCode failed:", repr(e)[:160])
                    else:
                        do_logout(ui)
                        onebot_done = False
                        last_qr_url = ""
                        last_restart_at = time.time()
                        offline_since = None
            data = ui.post("/api/QQLogin/CheckLoginStatus").get("data") or {}
            is_login = data.get("isLogin") is True
            status = {
                "reachable": True,
                "waiting": not is_login,
                "ready": is_login,
                "state": "napcat:" + str(data.get("loginPhase") or ("online" if is_login else "waiting_qrcode")),
                "source": "napcat",
                "ts": int(time.time()),
            }
            atomic_write(PLUGIN_DATA / "napcat-status.json",
                         json.dumps(status).encode())
            qr_url = data.get("qrcodeurl") or ""
            if not is_login and qr_url and qr_url != last_qr_url:
                r = docker("cp", "napcat:/app/napcat/cache/qrcode.png",
                           str(PLUGIN_DATA / "neronet-login-qr.png.tmp"))
                if r.returncode == 0:
                    os.replace(PLUGIN_DATA / "neronet-login-qr.png.tmp",
                               PLUGIN_DATA / "neronet-login-qr.png")
                    last_qr_url = qr_url
                    log("qr synced")
            if is_login and not onebot_done:
                info = ui.post("/api/QQLogin/GetQQLoginInfo").get("data") or {}
                uin = str(info.get("uin") or "")
                ensure_onebot_file(uin)
                if uin:
                    r = ui.post("/api/QQLogin/SetQuickLoginQQ", {"uin": uin})
                    log("SetQuickLoginQQ", r.get("code"))
                # 经 WebUI 热应用 OneBot 配置（文件已预写时这步是双保险）
                cur = ui.post("/api/OB11Config/GetConfig")
                clients = ((cur.get("data") or {}).get("network") or {}).get("websocketClients") or []
                if not any(c.get("url") == ONEBOT_WS and c.get("enable") for c in clients):
                    r = ui.post("/api/OB11Config/SetConfig", {"config": onebot_config()})
                    log("OB11 SetConfig", r.get("code"), r.get("message"))
                onebot_done = True
                log("login ready, onebot configured")
            if not is_login:
                onebot_done = False
            phase = str(data.get("loginPhase") or "")
            if not is_login and not qr_url and phase in ("offline", "generating_qrcode", ""):
                if offline_since is None:
                    offline_since = time.time()
                elif (time.time() - offline_since > 75
                        and time.time() - last_restart_at > 180):
                    running = docker("inspect", "-f", "{{.State.Running}}",
                                     "napcat").stdout.strip()
                    if running == "true":
                        log("offline without qrcode >75s, restart napcat")
                        docker("restart", "napcat", timeout=60)
                        last_restart_at = time.time()
                        last_qr_url = ""
                    offline_since = None
            else:
                offline_since = None
        except Exception as e:
            try:
                starting = time.time() - last_restart_at < 75
                atomic_write(PLUGIN_DATA / "napcat-status.json", json.dumps({
                    "reachable": starting, "waiting": starting, "ready": False,
                    "state": "napcat:starting" if starting else "napcat:unreachable",
                    "source": "napcat",
                    "ts": int(time.time())}).encode())
            except Exception:
                pass
            log("loop error:", repr(e)[:200])
        time.sleep(3)

if __name__ == "__main__":
    main()
