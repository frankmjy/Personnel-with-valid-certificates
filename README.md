# Personnel With Valid Certificates

证书查询系统，用于从飞书多维表读取人员信息，查询持证状态，并将结果同步回飞书多维表。

## 功能

- 飞书多维表人员读取与结果回填
- 应急管理部证书查询自动化
- 指定岗位免查询规则
- 定时任务：每日增量检查、每周全量检查
- 本地 Web 控制台与管理员页面
- Windows 源码部署脚本
- 可选 HTTPS 自签名证书启动

## 安全说明

这是公共仓库，真实运行配置不会提交：

- `app/user_configs.json`
- `app/users.json`
- `app/security_config.json`
- `https_hosts.txt`
- `outputs/`
- `logs/`
- `build_output/`
- `runtime/`
- `certs/`

请参考 `*.example.*` 文件创建本地配置。不要提交真实的飞书 `app_secret`、多维表 token、用户密码哈希、服务器证书私钥、查询结果或日志。

## 快速启动

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m app.server
```

默认启用 HTTPS。首次使用自签名证书时，浏览器会提示证书不受信任，可以继续访问。需要临时使用 HTTP：

```powershell
$env:CERT_ENABLE_HTTPS="0"
.\.venv\Scripts\python.exe -m app.server
```

## 本地配置

复制示例文件并填入自己的值：

```powershell
Copy-Item app\user_configs.example.json app\user_configs.json
Copy-Item app\security_config.example.json app\security_config.json
Copy-Item app\users.example.json app\users.json
Copy-Item https_hosts.example.txt https_hosts.txt
```

也可以直接在 Web 页面里保存飞书应用配置，系统会写入本地 `app/user_configs.json`。

## 部署包

源码部署包可用：

```powershell
python scripts\build_source_dist.py
```

生成内容会放在 `build_output/`，该目录不会提交到 Git。
