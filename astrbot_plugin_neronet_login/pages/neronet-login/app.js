"use strict";
/* NeroNet 登录入口（独立插件版）：逻辑照搬陪伴小屋旧入口。
 * 等待扫码/未登录期间每 3 秒自动重读状态：新码一同步就显示，
 * 码过期自动换新码不用手动刷新，扫码成功自动跳已登录并刷新凭据；
 * 已登录后停止轮询。退出期间每 5 秒重读一次（最多约 90 秒）。
 * 退出确认用页面内按钮，不用 window.confirm（沙箱 iframe 里被拦）。 */
(() => {
  const $ = (id) => document.getElementById(id);
  const escapeHTML = (value) => String(value ?? "").replace(/[&<>\"']/g,
    (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  const state = {info: null, busy: false, action: "", error: "", confirmLogout: false};
  let bridge = null;
  let pollTimer = null;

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
        const error = new Error(current.reason || current.message || "请求未完成");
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
      body = `<p class="hint" role="status">正在读取 NeroNet 登录状态…</p>`;
    } else if (info.ready) {
      body = `<p class="hint">个人 QQ 已登录，QQ 空间通道走 OneBot。`
        + (info.credential_ready ? "凭据已就绪。" : "凭据正在自动刷新…") + `</p>`;
    } else if (!info.reachable) {
      body = `<p class="hint">NeroNet 状态暂时读不到，正在自动重试…</p>`;
    } else if (info.waiting) {
      body = `<p class="hint">用手机 QQ 扫码登录机器人账号，勾选「下次登录无需手机确认」。码过期点刷新。</p>`
        + (info.qr
          ? `<p class="qr"><img alt="NeroNet QQ 登录二维码" src="${info.qr}" width="220" height="220"></p>`
            + (info.qr_at ? `<p class="qr-at">二维码生成于 ${escapeHTML(clock(info.qr_at))}，码过期点「刷新二维码」。</p>` : "")
          : `<p class="hint" role="status">二维码还没同步过来，稍等几秒或点刷新。</p>`);
    } else {
      body = `<p class="hint">NeroNet 状态：${escapeHTML(info.state || "未知")}。</p>`;
    }
    $("body").innerHTML = body;
    $("card").setAttribute("aria-busy", String(busy || !info));
    const dis = busy ? "disabled" : "";
    let actions = "";
    if (info && !info.ready) {
      actions += `<button class="primary" type="button" data-action="login" ${dis}>${busy && state.action === "login" ? "正在出码…" : "登录"}</button>`
        + `<button type="button" data-action="refresh" ${dis}>${busy && state.action === "refresh" ? "正在刷新…" : "刷新二维码"}</button>`;
    }
    actions += `<button type="button" data-action="reload" ${dis}>重新读取状态</button>`;
    if (info && info.ready) {
      actions += `<button type="button" data-action="credentials" ${dis}>${busy && state.action === "credentials" ? "正在刷新…" : "刷新凭据"}</button>`;
      actions += state.confirmLogout
        ? `<button class="danger" type="button" data-action="logout-confirm" ${dis}>${busy ? "正在退出…" : "确认退出，空间会断开"}</button>`
          + `<button type="button" data-action="logout-cancel" ${dis}>取消</button>`
        : `<button type="button" data-action="logout" ${dis}>退出登录</button>`;
    }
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
    notice("正在退出登录，稍等会重新出二维码。");
    /* 宿主脚本停 QQ、清登录态、重启 NeroNet 要几十秒。退出期间保持 busy，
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

  $("actions").addEventListener("click", (event) => {
    const button = event.target.closest("[data-action]");
    if (!button || button.disabled) return;
    const action = button.dataset.action;
    if (action === "login" && !state.busy) void refreshQr("login");
    else if (action === "refresh" && !state.busy) void refreshQr("refresh");
    else if (action === "reload" && !state.busy) void load();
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
      await load();
    } catch (error) {
      state.error = error?.message || "页面初始化失败。";
      paint();
    }
  })();
})();
