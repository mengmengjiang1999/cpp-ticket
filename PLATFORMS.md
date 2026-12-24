# 平台与本地数据说明

## 支持的平台

- macOS 12+（Apple Silicon / Intel）
- Windows 10/11 x64

界面会启动一个仅监听本机的 HTTP 服务，默认地址为 `http://127.0.0.1:17880`。
从桌面版或源码启动后，浏览器会自动打开该地址；也可以手动在浏览器中打开。

## 数据目录

默认优先使用 `~/.cpp-ticket`。可通过环境变量 `CPP_TICKET_DATA_DIR` 覆盖：

```bash
CPP_TICKET_DATA_DIR=/path/to/data cppt ui
```

目录内的主要文件：

| 文件/目录 | 内容 |
| --- | --- |
| `credentials.json` | 下单账号登录态（Cookie/token、账号昵称、账号状态），POSIX 下权限为 `600` |
| `query_credentials.json` | 可选的独立余票查询账号登录态，权限同样为 `600` |
| `settings.json` | 上次使用的活动、票档、数量、重试参数 |
| `exports/` | 用户主动导出的登录态 JSON |
| `pay/` | 下单成功后的微信支付二维码图片、支付宝付款 HTML |
| `logs/app.log` | 本地运行日志 |

> **隐私提醒**：`credentials.json`、`query_credentials.json`、`exports/*.json` 和 `pay/*` 可能包含可登录账号的信息或
> 订单信息。请勿上传、分享或提交到代码仓库；在公共电脑上使用后请退出登录并删除数据目录。

## 源码运行

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -e .
.venv/bin/python main.py ui --no-browser --port 17880
```

Windows：

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe main.py ui --no-browser --port 17880
```

## 打包

```bash
.venv/bin/pip install "pyinstaller~=6.20.0"
.venv/bin/pyinstaller main.spec
```

产物在 `dist/`：

- macOS：`dist/CppTicket.app`
- Windows：`dist/CppTicket.exe`

## 权限与安全

- 默认只监听 `127.0.0.1`，不要把 `--host 0.0.0.0` 暴露到不可信网络。
- 工具不会自动付款，也不会修改观演人、账号资料或订单。
- 工具不会绕过验证码、答题、限流或设备指纹；遇到这些情况需要人工在官方渠道处理。
- 请仅使用本人账号，并遵守目标平台规则与当地法律。
