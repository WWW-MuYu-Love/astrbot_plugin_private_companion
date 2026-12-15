# NeroNet 登录（astrbot_plugin_neronet_login）

NeroNet 个人 QQ 扫码登录入口，从 private_companion 陪伴小屋的 QQ 空间行动页拆出的独立 AstrBot 插件。private_companion 以后同步上游不用再管这块冲突。

## 页面

AstrBot 插件管理 → 本插件 → 「NeroNet 登录」页面（`pages/neronet-login/`）。

- 未登录：二维码（220px + 生成时间）、「登录」、「刷新二维码」（只未登录显示，每次换新码）、「重新读取状态」
- 已登录：「刷新凭据」、「退出登录」（页面内确认，不用 window.confirm）
- 无常驻自动刷新：状态只在进页面和点按钮时读；退出期间每 5 秒重读一次（最多约 60 秒），退出后自动刷新凭据；扫码登录刚成功自动刷新一次凭据，首次打开页面不触发

## 后端接口

`register_web_api` 注册，全部要求 Dashboard 已登录身份（api_key 不算）：

| 路由 | 方法 | 说明 |
|---|---|---|
| `/astrbot_plugin_neronet_login/status` | GET | NeroNet 状态（5100，503 按等待扫码处理）+ 二维码 data URL 与生成时间 |
| `/astrbot_plugin_neronet_login/refresh-qr` | POST | 写 `neronet-qr-refresh.request` 标记，宿主脚本重新出码 |
| `/astrbot_plugin_neronet_login/logout` | POST | 写 `neronet-logout.request` 标记，宿主脚本停 QQ、清登录态、重启出码 |
| `/astrbot_plugin_neronet_login/refresh-credentials` | POST | 转发 private_companion 已注册的刷新凭据路由；它没加载时明说，不假装刷了 |

## 宿主侧（不变）

qr-sync / watchdog / run.sh 照旧。二维码与标记目录靠环境检测，候选顺序：

1. 配置 `sync_data_dir`（迁移环境时填）
2. 本插件数据目录
3. private_companion 数据目录（过渡期宿主脚本仍同步到这里，不用改）
4. `/neronet/app/data/login-qr.png`、`~/neronet/app/data/login-qr.png`（二维码直读）

标记会写进每个存在的同步目录，宿主脚本消费哪份都行。状态端点配置 `status_url`，默认 `http://127.0.0.1:5100/`。

## 部署（待确认后执行）

1. 插件目录放进手机 AstrBot `data/plugins/astrbot_plugin_neronet_login`
2. 重启 AstrBot（先告知），插件管理里打开页面验证状态/二维码
3. 验证无误后，private_companion 新版部署时小屋里旧入口自然消失，不用再处理
4. 可选：把宿主 qr-sync 同步目标改到本插件数据目录（不改也能用，候选里有旧目录）
