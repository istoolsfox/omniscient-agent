# omniscient-agent 部署与同步（服务器）

服务器：Ubuntu 24.04 / 2 核 1.6G / 阿里云 ECS `118.178.142.2`，SSH 别名 `toolsfox-ohmo`。

## 访问方式
- 站点（HTTP）：`http://118.178.142.2:8000/`（直连应用）
- 站点（HTTPS）：`https://118.178.142.2/`（自签证书，浏览器首次访问需"高级→继续访问"信任一次；`http://118.178.142.2/` 会被 301 跳转到 HTTPS）
- SSH：`ssh toolsfox-ohmo`

## 服务器进程架构
| 组件 | 位置 | 说明 |
|------|------|------|
| Web 服务 | systemd `ohmo-agent` | FastAPI，监听 `0.0.0.0:8000` |
| HTTPS 反代 | nginx `ohmo-tls` 站点 | 443 自签证书（SAN IP）→ `127.0.0.1:8000`；证书 `/etc/ssl/{certs/ohmo.crt,private/ohmo.key}`，10 年期；80 端口同站点内做 301 → HTTPS |
| 每日备份 | crontab 04:30 | `deploy/backup.sh` → `~/omniscient-agent-backup/`（PG dump + 沙箱 tar，保留 14 天），Mac 端 `deploy/pull_backup.sh` 拉回 |
| 运行 Python | `~/OpenHarness/.venv/bin/python` | **同时装有** openharness/ohmo + fastapi/psycopg（`uv pip install` 补过） |
| 项目代码 | `~/omniscient-agent/` | **非 git 仓库**，靠 scp 对齐 |
| OpenHarness | `~/OpenHarness/`（仓库外） | github.com/HKUDS/OpenHarness，`uv sync` 安装 |
| 数据库 | `ohmo`（PostgreSQL 16 本地） | 用户 ohmo，密码见后端 `.env` |
| 用户沙箱 | `~/.omniscient/users/<id>/` | 每用户 `.ohmo` 工作区 + `.openharness` 配置 |
| 防火墙 | ufw（22 + 80 + 8000 + 443） | 阿里云安全组放行 22 + 80 + 8000 + 443（80 仅供 301 跳转 HTTPS，443 为 HTTPS 反代） |

## 为什么不慢一次、以后怎么同步最快

### 根因：手动 scp + 手动重启 + 手动改 systemd（多次易错才跑通）
本次慢是因为连锁排查：
1. **OpenHarness 缺失** → 每次对话 `subprocess` 冷启动（43s→14s），且 `No such file` 报错；
2. **新版 ohmo `--print` 只认 `OPENAI_API_KEY` 环境变量**，不读 credentials.json → 在 `user_env()` 注入才生效；
3. **`users.user_env` 的 PYTHONPATH 死磕 `REPO_ROOT/OpenHarness`**，但服务器 OpenHarness 在仓库外 → import 失败，inproc 提速不生效；
4. **`_run_ohmo_inproc` 没注入 openharness/ohmo 源码到 sys.path** → 仍回退 subprocess；
5. **后端 `.venv` 没有 openharness**，而 OpenHarness venv 没有 fastapi → 单一 venv 无法同时满足，最后靠 OH-venv 补 fastapi 解决。
6. 期间 SSH 公钥还一度被换成别的机器（`pc@DESKTOP-2LHPERS`），中断排查。

### 固化后的最快流程（一条命令）
```bash
# 在 Mac 项目根目录：
./deploy/sync.sh          # rsync 增量同步源码 + 重启 + 健康检查
./deploy/sync.sh --check  # rsync --dry-run 只核对差异，不改动服务器
./deploy/sync.sh --full   # 连 knowledge/ 大语料一起同步（首次/补全，rsync 常驻连接高效）
```
脚本承诺：**只推有差异的文件**（md5 校验）、自动 `mkdir -p`、自动重启 + 健康检查、失败给出排查命令。

## 手动步骤（脚本失败时的兜底）
```bash
# 0. 本机 SSH 别名已配好，直接用
ssh toolsfox-ohmo

# 1. 推单个文件（Mac，从项目根目录）
scp backend/chat/ohmo_chat.py toolsfox-ohmo:~/omniscient-agent/backend/chat/ohmo_chat.py

# 2. 重启服务
ssh toolsfox-ohmo 'sudo systemctl restart ohmo-agent && sudo systemctl is-active ohmo-agent'

# 3. 看日志
ssh toolsfox-ohmo 'sudo journalctl -u ohmo-agent -f'
```

## 关键铁律
1. **运行时源码靠仓库 + `deploy/sync.sh` 对齐，别手动 scp 单文件**（容易漏改 systemd / venv）。
2. **`.env` 与 `OpenHarness/` 不进 git**——服务器本地已有，改动 `backend/.env` 后 `systemctl restart ohmo-agent` 即可；别把本地 `.env` 覆盖到服务器（本地含开发 DB URL）。
 3. **OpenHarness 必须在仓库外 `~/OpenHarness`**，`systemd` 必须用 `~/OpenHarness/.venv/bin/python` 启动（`server.py` 里 `_run_ohmo_inproc` 需要它，否则回退 subprocess 变慢）。
 4. **OpenHarness 源码补丁（安全加固，必用）**：`build_runtime` 增加 `enable_tools` 参数（纯聊天关闭工具面，防注入驱动工具）。补丁存于仓库 `deploy/patches/openharness-disable-tools.patch`。服务器/新环境需应用（editable 安装，改源码即生效）：
    ```bash
    cd ~/OpenHarness && git apply ~/omniscient-agent/deploy/patches/openharness-disable-tools.patch
    sudo systemctl restart ohmo-agent
    ```
    若已应用过会报 conflict，用 `git apply --check` 先验证。
 4.1 **OpenHarness 源码补丁（提速，必用）**：`openai_client.py` 对 deepseek 模型默认关
    thinking（实测首字 3.5s→0.8s、全文 5.3s→1.2s）。补丁存于
    `deploy/patches/openharness-disable-thinking.patch`，应用方式同上：
    ```bash
    cd ~/OpenHarness && git apply ~/omniscient-agent/deploy/patches/openharness-disable-thinking.patch
    sudo systemctl restart ohmo-agent
    ```
    需要恢复 thinking 时在服务器 .env 设 `OPENHARNESS_THINKING=on`。
 5. **改 `chat/ohmo_chat.py` 或 `users.py` 后务必测试**：`sync.sh` 做了重启 + health，但真实对话需 `curl /v1/chat/<user>` 验证；安全改动还要复测注入。
 6. **SSH 公钥**：服务器 `~/.ssh/authorized_keys` 若被改动会被拒，必要时在阿里云控制台 VNC 修复（属主 toolsfox、600、含本机 jintunda@jintundadeMini 公钥）。
 7. **服务器 `.env` 必须含 `OMNISCIENT_ALLOWED_HOSTS`**（如 `118.178.142.2`），否则 `/health` 之外的请求会被 host guard 拦成 403。sync.sh 排除 `.env` 不会覆盖它，但若 .env 被本地版覆盖会丢白名单——部署后 `curl http://<ip>:8000/health` 若 403，先查这行。rsync 同步排查路径：`ssh toolsfox-ohmo; grep ALLOWED ~/omniscient-agent/backend/.env`。sync.sh 在重启前会校验这行，缺失直接中止。

## HTTPS（nginx 自签反代）
- 无域名，故自签 10 年期证书（CN=ohmo-118.178.142.2，SAN IP:118.178.142.2）；浏览器首访需手动信任。
- nginx 站点 `/etc/nginx/sites-available/ohmo-tls`：443 → `127.0.0.1:8000`（`proxy_read_timeout 300s` 兼顾长回复）；同站点内 80 端口只做 `301 → https://$host$request_uri`，明文不进应用（需 ufw + 安全组同时放行 80）。
- 改动后 `sudo nginx -t && sudo systemctl reload nginx`。
- 若日后有域名：certbot 签发 Let's Encrypt，替换 ssl_certificate 两行与 server_name 即可，后端零改动。

## 数据备份（每日 04:30）
- 服务器 cron 跑 `deploy/backup.sh`：`pg_dump` ohmo 库 + tar 用户沙箱 `~/.omniscient/users`，保留 14 天，目录 `~/omniscient-agent-backup/`。
- Mac 端随时 `./deploy/pull_backup.sh` 拉回本机 `~/Backups/ohmo-agent/`（异地容灾）。
- 恢复：库 `gunzip -c ohmo-db-*.sql.gz | psql "$DATABASE_URL"`；沙箱 `tar xzf users-sandbox-*.tar.gz -C ~/.omniscient`。

## 🔐 安全运维（2026-09 审计后必做清单）

### 1. 吊销并更换 DeepSeek key（backend/.env 已出库 git）
`backend/.env` 曾经随 git 提交（历史里还有更早的硬编码 key）。文件本体已
`git rm --cached` 移出跟踪，但**历史提交仍然带着旧 key**，必须当作已泄露处理：

```bash
# 1) DeepSeek 控制台吊销旧 key，生成新 key
# 2) 本地 backend/.env 与服务器 backend/.env 都换成新 key
ssh toolsfox-ohmo 'vi ~/omniscient-agent/backend/.env'
./deploy/sync.sh   # 同步代码并重启（sync.sh 本来就不推 .env，服务器那份要手改）
# 3) （可选，彻底清洗历史；会改写全部 commit hash，协作者需重新 clone）
pip install git-filter-repo
git filter-repo --path backend/.env --invert-paths
git push --force --all
```

### 2. 收掉公网 8000 直连端口
8000 端口此前对公网开放（ufw + 阿里云安全组），允许绕过 HTTPS 明文访问
（token 走明文）。HTTPS 反代（nginx 443）才是正门：

```bash
ssh toolsfox-ohmo 'sudo ufw delete allow 8000/tcp'
# 阿里云控制台 → 安全组 → 删除 8000 的入方向规则
```

### 3. 登录接口已切 POST
token 不再走 URL query（旧 GET /v1/auth/login 仅兼容保留）。前端已切换，
nginx 访问日志不会再出现 token。
