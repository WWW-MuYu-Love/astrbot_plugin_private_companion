"use strict";
/* NapCat 登录入口（独立插件版）：逻辑照搬陪伴小屋旧入口。
 * 等待扫码/未登录期间每 3 秒自动重读状态：新码一同步就显示，
 * 码过期自动换新码不用手动刷新，扫码成功自动跳已登录并刷新凭据；
 * 已登录后停止轮询。退出期间每 5 秒重读一次（最多约 90 秒）。
 * 退出确认用页面内按钮，不用 window.confirm（沙箱 iframe 里被拦）。 */
(() => {
  const $ = (id) => document.getElementById(id);
  const escapeHTML = (value) => String(value ?? "").replace(/[&<>\"']/g,
    (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  const state = {info: null, busy: false, action: "", error: "", confirmLogout: false, mode: ""};
  const qz = {info: null, busy: false, qr: "", qrAt: 0, mode: "", confirmLogout: false, action: "", knownLoggedIn: false};
  let bridge = null;
  let pollTimer = null;
  let qzTimer = null;

  /* 未登录时轮询：二维码有效期约 1 分钟，宿主会自动换新码，
     页面必须跟上，不然显示的是过期旧码。已登录就停。 */
  function schedulePoll() {
    if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
    if (state.info && !state.busy
        && (!state.info.ready || !state.info.credential_ready)) {
      pollTimer = setTimeout(() => { void load(); }, 3000);
    }
  }

  function clock(ms) {
    const d = new Date(ms);
    const pad = (n) => String(n).padStart(2, "0");
    return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  }
  function notice(text, error = false) {
    const el = $("notice");
    el.hidden = !text;
    el.textContent = text || "";
    el.classList.toggle("error", Boolean(error));
  }
  function unwrap(response) {
    let current = response;
    for (let i = 0; i < 4; i++) {
      if (current?.status === "error") {
        const raw = current.reason || current.message || "";
        const error = new Error(/[\u4e00-\u9fff]/.test(raw) ? raw : "请求没完成，稍后再试。");
        error.code = current.data?.code || current.message || "";
        throw error;
      }
      if (current?.status === "ok" && Object.hasOwn(current, "data")) {
        current = current.data;
        continue;
      }
      return current;
    }
    return current;
  }
  async function api(method, endpoint, body = {}) {
    if (!bridge) throw new Error("AstrBot 页面桥未加载，请从已登录的插件管理页面打开本页。");
    const pending = method === "GET" ? bridge.apiGet(endpoint, {}) : bridge.apiPost(endpoint, body);
    let timer;
    const timeout = new Promise((_, reject) => {
      timer = window.setTimeout(() => reject(Object.assign(
        new Error("请求未及时返回，操作结果暂时无法确认。"), {code: "bridge_timeout"})), 30000);
    });
    try { return unwrap(await Promise.race([pending, timeout])); }
    finally { window.clearTimeout(timer); }
  }
  async function fetchApi(method, endpoint, body) {
    try { return {ok: true, data: await api(method, endpoint, body)}; }
    catch (error) { return {ok: false, error}; }
  }

  function paint() {
    const info = state.info;
    const busy = state.busy;
    let body = "";
    if (state.error) {
      body = `<p class="hint">${escapeHTML(state.error)}</p>`;
    } else if (!info) {
      body = `<p class="hint" role="status">正在读取 QQ 登录状态…</p>`;
    } else if (info.ready) {
      body = `<p class="hint">个人 QQ 已登录。</p>`;
    } else if (!info.reachable) {
      body = `<p class="hint">QQ 状态暂时读不到，正在自动重试…</p>`;
    } else if (info.waiting) {
      body = state.mode === "qr"
        ? `<p class="hint">用手机 QQ 扫码登录机器人账号，勾选「下次登录无需手机确认」。码过期点「二维码」刷新。</p>`
          + (info.qr
            ? `<p class="qr"><img alt="QQ 登录二维码" src="${info.qr}" width="220" height="220"></p>`
              + (info.qr_at ? `<p class="qr-at">二维码生成于 ${escapeHTML(clock(info.qr_at))}，码过期点「二维码」刷新。</p>` : "")
            : `<p class="hint" role="status">二维码还没同步过来，稍等几秒或点「二维码」刷新。</p>`)
        : `<p class="hint">QQ 还没登录，点「二维码」扫码。</p>`;
    } else {
      body = `<p class="hint">QQ 状态：${escapeHTML(info.state || "未知")}。</p>`;
    }
    $("body").innerHTML = body;
    /* 与空间块一致：点「二维码」隐藏账号密码框显示二维码；
       已登录默认隐藏表单，点「登录/重新登录」才显示。 */
    $("qq-pw").hidden = !info || state.mode === "qr"
      || (Boolean(info.ready) && state.mode !== "pw");
    $("card").setAttribute("aria-busy", String(busy || !info));
    $("qq-pw-login").disabled = busy;
    $("qq-qr-btn").disabled = busy;
    $("qq-qr-btn").textContent = busy && state.action === "refresh" ? "正在出码…" : "二维码";
    $("qq-relogin-btn").disabled = busy;
    const dis = busy ? "disabled" : "";
    const readyDis = busy || !(info && info.ready) ? "disabled" : "";
    let actions = `<button type="button" data-action="reload" ${dis}>重新获取</button>`;
    actions += `<button type="button" data-action="credentials" ${readyDis}>${busy && state.action === "credentials" ? "正在刷新…" : "刷新凭据"}</button>`;
    actions += state.confirmLogout
      ? `<button class="danger" type="button" data-action="logout-confirm" ${dis}>${busy ? "正在退出…" : "确定"}</button>`
        + `<button type="button" data-action="logout-cancel" ${dis}>取消</button>`
      : `<button type="button" data-action="logout" ${readyDis}>退出登录</button>`;
    $("actions").innerHTML = actions;
  }

  async function load() {
    const result = await fetchApi("GET", "status");
    if (!result.ok) {
      state.error = "登录入口还没生效：重启 AstrBot 后刷新本页再试。";
      state.info = null;
      paint();
      return;
    }
    state.error = "";
    notice("");
    const prev = state.info;
    const next = result.data && typeof result.data === "object" ? result.data : null;
    state.info = next;
    paint();
    schedulePoll();
    /* 扫码登录刚成功（未登录→已登录）自动刷新一次凭据；
       首次打开页面 prev 为空不触发，避免每次进页面都刷。 */
    if (prev && !prev.ready && next && next.ready && !next.credential_ready) {
      notice("QQ 已登录，凭据正在自动刷新…");
    }
  }

  async function refreshQr(action) {
    state.action = action;
    state.busy = true;
    notice("");
    paint();
    const result = await fetchApi("POST", "refresh-qr", {});
    if (!result.ok) notice((action === "login" ? "登录" : "刷新") + "请求没发出去，重启 AstrBot 后再试。", true);
    /* 宿主脚本消费标记后重新出码要几秒，等一下手动读一次新码。
       刷新必须换新码由宿主脚本保证（删旧码再出码）。 */
    await new Promise((resolve) => setTimeout(resolve, 3000));
    state.busy = false;
    state.action = "";
    await load();
  }

  async function refreshCredentials(quiet = false) {
    if (!quiet) { state.action = "credentials"; state.busy = true; paint(); }
    const result = await fetchApi("POST", "refresh-credentials", {});
    if (!quiet) { state.busy = false; state.action = ""; }
    if (result.ok) {
      if (!quiet) notice("凭据已刷新。");
    } else {
      notice(quiet ? "凭据还没刷新出来，正在自动重试。"
                   : (result.error?.message || "刷新凭据没完成。"), true);
    }
    paint();
  }

  async function logout() {
    state.confirmLogout = false;
    state.busy = true;
    state.action = "logout";
    paint();
    const result = await fetchApi("POST", "logout", {});
    if (!result.ok) {
      state.busy = false;
      state.action = "";
      notice("退出请求没发出去，重启 AstrBot 后再试。", true);
      paint();
      return;
    }
    state.mode = "qr";
    notice("正在退出登录，稍等会重新出二维码。");
    /* 宿主脚本停 QQ、清登录态、重启 NapCat 要几十秒。退出期间保持 busy，
       每 5 秒重新读取一次，等它真的变成未登录（或最多约 60 秒），
       然后自动刷新凭据清掉旧账号状态，不用再手动点。 */
    for (let i = 0; i < 18; i++) {
      await new Promise((resolve) => setTimeout(resolve, 5000));
      await load();
      if (state.info && !state.info.ready) break;
    }
    state.busy = false;
    state.action = "";
    await load();
  }

  /* ---- QQ 空间扫码（与 QQ 登录分开） ---- */
  function qzNotice(text, error = false) {
    const el = $("qz-notice");
    el.hidden = !text;
    el.textContent = text || "";
    el.classList.toggle("error", Boolean(error));
  }
  function paintQzone() {
    const info = qz.info;
    const st = info?.state || "idle";
    if (st === "success" || st === "logged_in" || info?.credential_ready) qz.knownLoggedIn = true;
    /* 已登录不显示二维码：只有明确点「二维码」(mode=qr)重登才出码，
       刷新凭据/重新获取时轮询回 waiting 也不能把旧码闪出来。 */
    const showQr = (st === "waiting" || st === "scanned")
      && (!qz.knownLoggedIn || qz.mode === "qr");
    let body = "";
    if (showQr) {
      body = `<p class="hint">${st === "scanned" ? "已扫码，在手机上确认登录。" : "用机器人 QQ 扫码登录空间。"}</p>`
        + (qz.qr ? `<p class="qr"><img alt="QQ 空间登录二维码" src="${qz.qr}" width="220" height="220"></p>`
          + (qz.qrAt ? `<p class="qr-at">二维码生成于 ${escapeHTML(clock(qz.qrAt))}，过期点「刷新二维码」。</p>` : "") : "");
    } else if (st === "success" || st === "logged_in" || info?.credential_ready || qz.knownLoggedIn) {
      body = `<p class="hint">空间已登录${info.uin_masked ? `（${escapeHTML(info.uin_masked)}）` : ""}，凭据已写给陪伴。`
        + (info.feed_ok ? "动态接口验证通过。" : "刷新页面仍保持登录。") + `</p>`;
    } else if (st === "expired") {
      body = `<p class="hint">二维码过期了，点「二维码」重新出码。</p>`;
    } else if (st === "failed") {
      body = `<p class="hint">空间扫码没成功，重新出码再试。</p>`;
    } else if (info?.credential_ready) {
      body = `<p class="hint">空间凭据已就绪${info.uin_masked ? `（${escapeHTML(info.uin_masked)}）` : ""}`
        + ((info.credential_source === "qzone-qr" || info.credential_source === "qzone-password") ? "，来自空间登录。" : "，来自 OneBot。失效时在这里扫码重登。") + `</p>`;
    } else {
      body = `<p class="hint">空间还没登录，点「二维码」扫码。</p>`;
    }
    $("qz-body").innerHTML = body;
    const qzLoggedIn = st === "success" || st === "logged_in" || Boolean(info?.credential_ready) || qz.knownLoggedIn;
    /* 已登录不显示账号密码框：状态轮询偶尔只回 waiting/expired
       不带 credential_ready，也不能误判未登录把表单闪出来；
       只有点「登录/重新登录」(mode=pw) 才显示。 */
    $("qz-pw").hidden = qz.mode === "qr" || (qzLoggedIn && qz.mode !== "pw");
    $("qz-card").setAttribute("aria-busy", String(qz.busy));
    $("qz-qr-btn").disabled = qz.busy;
    $("qz-qr-btn").textContent = qz.busy && qz.action === "qr" ? "正在出码…" : "二维码";
    $("qz-pw-login").disabled = qz.busy;
    $("qz-relogin-btn").disabled = qz.busy;
    $("qz-reget-btn").disabled = qz.busy;
    $("qz-cred-btn").disabled = qz.busy;
    $("qz-cred-btn").textContent = qz.busy && qz.action === "credentials" ? "正在刷新…" : "刷新凭据";
    $("qz-logout-btn").disabled = qz.busy || !qzLoggedIn;
    $("qz-logout-btn").textContent = qz.confirmLogout ? "确定" : "退出登录";
    $("qz-logout-btn").classList.toggle("danger", qz.confirmLogout);
    $("qz-logout-cancel-btn").hidden = !qz.confirmLogout;
    $("qz-logout-cancel-btn").disabled = qz.busy;
  }
  function scheduleQzonePoll() {
    if (qzTimer) { clearTimeout(qzTimer); qzTimer = null; }
    const st = qz.info?.state;
    if (st === "waiting" || st === "scanned") {
      qzTimer = setTimeout(() => { void pollQzone(); }, 3000);
    }
  }
  async function pollQzone() {
    const result = await fetchApi("GET", "qzone-status");
    if (result.ok) {
      if (qz.knownLoggedIn && result.data && !("credential_ready" in result.data)) {
        result.data = {...result.data, credential_ready: true};
      }
      qz.info = result.data;
      if (result.data?.state === "logged_in" || result.data?.credential_ready) qz.qr = "";
      if (result.data?.state === "success") {
        qz.qr = ""; qz.mode = "";
        qzNotice("空间登录成功，凭据已刷新。");
        void load();
      }
    }
    paintQzone();
    scheduleQzonePoll();
  }
  async function startQzone() {
    qz.busy = true; qz.action = "qr";
    qzNotice("");
    paintQzone();
    const result = await fetchApi("POST", "qzone-start", {});
    qz.busy = false; qz.action = "";
    if (!result.ok) {
      qzNotice(result.error?.message || "空间二维码没拿到，稍后再试。", true);
      paintQzone();
      return;
    }
    qz.info = result.data;
    qz.qr = result.data?.qr || "";
    qz.qrAt = result.data?.qr_at || 0;
    paintQzone();
    scheduleQzonePoll();
  }
  /* ---- 账号密码登录（QQ 无接口只提示；空间走 ptlogin） ---- */
  /* QQ 块布局与空间块一致，但 QQ 本体没有验证码/密码接口：
     图框点击只刷新占位并说明不用验证码，不拿空间 ptlogin 验证码冒充。 */
  $("qq-uin").addEventListener("input", () => {
    $("qq-captcha").value = "";
    $("qq-captcha-placeholder").textContent = "点这里出验证码";
  });
  $("qq-captcha-box").addEventListener("click", () => {
    $("qq-captcha-placeholder").textContent = "不用验证码";
    notice("QQ 本体不支持账号密码登录，验证码不用填，点「二维码」扫码。", true);
  });
  $("qq-pw-login").addEventListener("click", () => {
    if ($("qq-pw").hidden) {
      state.mode = "pw"; paint(); $("qq-uin").focus(); return;
    }
    if (!$("qq-uin").value.trim() || !$("qq-password").value) {
      notice("填 QQ 号和密码。", true); return;
    }
    $("qq-password").value = "";
    notice("QQ 本体只支持扫码登录，密码没有发送。", true);
  });
  $("qq-qr-btn").addEventListener("click", () => {
    if (state.info?.ready) {
      notice("QQ 已登录，要换账号先点「退出登录」。", true); return;
    }
    state.mode = "qr"; paint();
    if (!state.busy) void refreshQr("refresh");
  });
  $("qq-relogin-btn").addEventListener("click", () => {
    state.mode = "pw"; paint(); $("qq-uin").focus();
  });
  /* 验证码行默认显示：右边是可点的占位图框，空着也能点。
     填完 QQ 号自动出验证码（停顿 800ms 才查，避免逐字打 ptlogin），
     点图框强制刷新；同一号码不重复查。 */
  let qzPwUin = "";
  let qzPwTimer = null;
  let qzCaptchaState = "empty"; /* empty/loading/ready/none/slider */
  function paintCaptchaBox() {
    const img = $("qz-captcha-img");
    const placeholder = $("qz-captcha-placeholder");
    const texts = {
      empty: "点这里出验证码",
      loading: "正在出验证码…",
      none: "不用验证码",
      slider: "要滑块验证",
    };
    img.hidden = qzCaptchaState !== "ready";
    placeholder.hidden = qzCaptchaState === "ready";
    if (texts[qzCaptchaState]) placeholder.textContent = texts[qzCaptchaState];
  }
  async function refreshQzoneCaptcha(force = false) {
    const uin = $("qz-uin").value.trim();
    if (!/^\d{5,12}$/.test(uin)) {
      if (force) {
        qzNotice("先填 QQ 号，再点图框出验证码。", true);
        $("qz-uin").focus();
      }
      return false;
    }
    if (!force && uin === qzPwUin) return true;
    qzCaptchaState = "loading";
    paintCaptchaBox();
    qzNotice("正在检查账号…");
    const result = await fetchApi("POST", "qzone-password-start", {uin});
    if (!result.ok) {
      qzCaptchaState = "empty";
      paintCaptchaBox();
      qzNotice(result.error?.message || "检查没通，点图框再试。", true);
      return false;
    }
    qzPwUin = uin;
    $("qz-captcha").value = "";
    if (result.data?.captcha) {
      $("qz-captcha-img").src = result.data.captcha;
      qzCaptchaState = "ready";
      qzNotice("输入验证码和密码后点登录，点图片可刷新验证码。");
    } else if (result.data?.captcha_slider) {
      qzCaptchaState = "slider";
      qzNotice("这个账号要滑块验证，账号密码登不了，点「二维码」扫码。", true);
    } else {
      qzCaptchaState = "none";
      qzNotice("不用验证码，填密码点登录。");
    }
    paintCaptchaBox();
    return true;
  }
  $("qz-uin").addEventListener("input", () => {
    if ($("qz-uin").value.trim() !== qzPwUin) {
      qzCaptchaState = "empty";
      $("qz-captcha").value = "";
      paintCaptchaBox();
    }
    if (qzPwTimer) clearTimeout(qzPwTimer);
    qzPwTimer = setTimeout(() => { void refreshQzoneCaptcha(); }, 800);
  });
  $("qz-uin").addEventListener("change", () => { void refreshQzoneCaptcha(); });
  $("qz-captcha-box").addEventListener("click", () => { void refreshQzoneCaptcha(true); });
  paintCaptchaBox();
  $("qz-pw-login").addEventListener("click", async () => {
    if ($("qz-pw").hidden) {
      qz.mode = "pw"; paintQzone(); $("qz-uin").focus(); return;
    }
    const uin = $("qz-uin").value.trim();
    const password = $("qz-password").value;
    const captcha = $("qz-captcha").value.trim();
    if (!uin || !password) { qzNotice("填 QQ 号和密码。", true); return; }
    if (uin !== qzPwUin) {
      if (await refreshQzoneCaptcha()) {
        qzNotice(qzCaptchaState === "none"
          ? "不用验证码，再点一次登录。"
          : "验证码已出，输入后点登录。");
      }
      return;
    }
    $("qz-password").value = "";
    qzNotice("正在登录空间…");
    const result = await fetchApi("POST", "qzone-password-login", {uin, password, captcha});
    if (!result.ok) { qzNotice(result.error?.message || "空间登录没成功。", true); return; }
    qz.info = result.data;
    qz.qr = "";
    paintQzone();
    qzNotice("空间登录成功，凭据已刷新。");
    void load();
  });
  $("qz-qr-btn").addEventListener("click", () => {
    qz.mode = "qr"; paintQzone();
    if (!qz.busy) void startQzone();
  });
  $("qz-relogin-btn").addEventListener("click", () => {
    qz.mode = "pw"; paintQzone(); $("qz-uin").focus();
  });

  $("qz-reget-btn").addEventListener("click", async () => {
    qz.confirmLogout = false;
    if (qz.knownLoggedIn) { qz.mode = ""; paintQzone(); }
    await pollQzone();
    qzNotice(qz.info?.credential_ready ? "空间已登录，状态已重新获取。" : "状态已重新获取。");
  });
  $("qz-cred-btn").addEventListener("click", async () => {
    qz.confirmLogout = false; if (qz.knownLoggedIn) qz.mode = "";
    qz.busy = true; qz.action = "credentials"; paintQzone();
    const result = await fetchApi("POST", "qzone-refresh-credentials", {});
    qz.busy = false; qz.action = "";
    if (!result.ok) { qzNotice(result.error?.message || "刷新凭据没完成。", true); paintQzone(); return; }
    qz.info = {...qz.info, ...result.data, credential_ready: true};
    qz.mode = ""; paintQzone();
    qzNotice("空间凭据已刷新。");
    void load();
  });
  $("qz-logout-cancel-btn").addEventListener("click", () => {
    qz.confirmLogout = false; paintQzone();
  });
  $("qz-logout-btn").addEventListener("click", async () => {
    if (!qz.confirmLogout) { qz.confirmLogout = true; paintQzone(); return; }
    qz.confirmLogout = false; qz.busy = true; qz.action = "logout"; paintQzone();
    const result = await fetchApi("POST", "qzone-logout", {});
    qz.busy = false; qz.action = "";
    if (!result.ok) { qzNotice(result.error?.message || "退出没完成。", true); paintQzone(); return; }
    qz.info = {state: "idle", credential_ready: false}; qz.knownLoggedIn = false;
    qz.qr = ""; qz.mode = "pw"; paintQzone();
    qzNotice("已退出 QQ空间，凭据已清除。QQ 本体不受影响。");
  });

  $("actions").addEventListener("click", (event) => {
    const button = event.target.closest("[data-action]");
    if (!button || button.disabled) return;
    const action = button.dataset.action;
    if (action === "login" && !state.busy) void refreshQr("login");
    else if (action === "refresh" && !state.busy) void refreshQr("refresh");
    else if (action === "reload" && !state.busy) {
      if (state.info?.waiting) { state.mode = "qr"; paint(); void refreshQr("refresh"); }
      else void (async () => {
        await load();
        if (!state.error) notice(state.info?.ready ? "QQ 已登录，状态已重新获取。" : "状态已重新获取。");
      })();
    }
    else if (action === "credentials" && !state.busy) void refreshCredentials();
    else if (action === "logout") { state.confirmLogout = true; paint(); }
    else if (action === "logout-cancel") { state.confirmLogout = false; paint(); }
    else if (action === "logout-confirm" && !state.busy) void logout();
  });

  /* 页面桥由 /api/plugin/page/bridge-sdk.js 定义，index.html 已显式引入；
     若宿主注入方式不同导致没加载上，这里再动态拉候选地址兜底，
     并等它出现（最多 10 秒），不要一打开就报未加载。 */
  async function waitForBridge(timeout = 10000) {
    const candidates = [
      "/api/plugin/page/bridge-sdk.js",
      "api/plugin/page/bridge-sdk.js",
      "../api/plugin/page/bridge-sdk.js",
    ];
    let attempt = 0;
    const started = Date.now();
    while (Date.now() - started < timeout) {
      if (window.AstrBotPluginPage) return window.AstrBotPluginPage;
      const present = [...document.querySelectorAll("script[src]")]
        .some((s) => String(s.getAttribute("src") || "").includes("bridge-sdk.js"));
      if (!present && attempt < candidates.length) {
        const script = document.createElement("script");
        script.src = candidates[attempt++];
        script.addEventListener("error", () => script.remove());
        document.head.appendChild(script);
      }
      await new Promise((resolve) => setTimeout(resolve, 120));
    }
    return window.AstrBotPluginPage || null;
  }

  (async () => {
    try {
      bridge = await waitForBridge();
      if (!bridge) throw new Error("AstrBot 页面桥未加载，请从已登录的插件管理页面打开本页。");
      await bridge.ready();
      paint();
      paintQzone();
      await load();
      await pollQzone();
    } catch (error) {
      state.error = error?.message || "页面初始化失败。";
      paint();
    }
  })();
})();
