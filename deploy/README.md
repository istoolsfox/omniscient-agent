# omniscient-agent 部署与同步（服务器）

服务器：Ubuntu 24.04 / 2 核 1.6G / 阿里云 ECS `118.178.142.2`，SSH 别名 `toolsfox-ohmo`。

## 访问方式
- 站点（HTTPS 正门）：`https://118.178.142.2/`（自签证书，浏览器首次访问需"高级→继续访问"信任一次；`http://118.178.142.2/` 会被 301 跳转到 HTTPS）
- 公网 8000 直连已收口（2026-09-15）：应用仍监听 8000 但仅本机回环可达，唯一公网入口是 443
- SSH：`ssh toolsfox-ohmo`

## 服务器进程架构
| 组件 | 位置 | 说明 |
|------|------|------|
| Web 服务 | systemd `ohmo-agent` | FastAPI，监听 `0.0.0.0:8000`（公网已收口，仅本机可达；`MemoryMax=800M`） |
| HTTPS 反代 | nginx `ohmo-tls` 站点 | 443 自签证书（SAN IP）→ `127.0.0.1:8000`；证书 `/etc/ssl/{certs/ohmo.crt,private/ohmo.key}`，10 年期；80 端口同站点内做 301 → HTTPS |
| 主动关怀守护 | systemd `ohmo-proactive` | `proactive.py --daemon`，每 600s 一轮全用户调度（时间窗问候/事件提醒/记忆回访；`MemoryMax=200M`）。unit 文件在 `deploy/ohmo-proactive.service`
| 每日备份 | crontab 04:30 | `deploy/backup.sh` → `~/omniscient-agent-backup/`（PG dump + 沙箱 tar，保留 14 天），Mac 端 `deploy/pull_backup.sh` 拉回 |
| 运行 Python | `~/OpenHarness/.venv/bin/python` | **同时装有** openharness/ohmo + fastapi/psycopg（`uv pip install` 补过） |
| 项目代码 | `~/omniscient-agent/` | **非 git 仓库**，靠 scp 对齐 |
| OpenHarness | `~/OpenHarness/`（仓库外） | github.com/HKUDS/OpenHarness，`uv sync` 安装 |
| 数据库 | `ohmo`（PostgreSQL 16 本地） | 用户 ohmo，密码见后端 `.env` |
| 用户沙箱 | `~/.omniscient/users/<id>/` | 每用户 `.ohmo` 工作区 + `.openharness` 配置 |
| 防火墙 | ufw（22 + 80 + 443） | 阿里云安全组同（8000 于 2026-09-15 收口；80 仅供 301 跳转 HTTPS，443 为 HTTPS 反代） |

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
1b. **限流 env（缺省值够用，收紧才需要配）**：登录双桶
   `LOGIN_RATE_LIMIT_PER_MIN`（按 IP，10）+ `LOGIN_USER_RATE_LIMIT_PER_MIN`（按账号，10，
   伪造 X-Real-IP 也绕不掉的第二道）；聊天 `CHAT_RATE_LIMIT_PER_MIN`（30）；
   危机 `CRISIS_RATE_LIMIT_PER_MIN`（60）；游戏日志 `GAME_LOG_RATE_LIMIT_PER_MIN`（60）；
   位置 `LOCATION_RATE_LIMIT_PER_MIN`（10）；游戏分析 `ANALYSIS_RATE_LIMIT_PER_MIN`（6）；
   识人 `SHIREN_RATE_LIMIT_PER_MIN`（3——单次分析 token 成本高，独立严桶）。
   全部写在服务器 `backend/.env`，改后 restart 生效。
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
- `proxy_set_header X-Real-IP $remote_addr;`（已配置）：登录/进化等限流按来源 IP 计数，
  反代下直连地址恒为 127.0.0.1（不配 = 全体用户共享一个限流桶）。后端只在本机回环地址上
  采信该头，公网 8000 已收口后不存在直连伪造面。
- `client_max_body_size 16m;`（2026-09-15 已加，写在 ohmo-tls 的 server 块内）：语音转写上限
  15MB，nginx 默认 1m 会先拦掉正常录音。注意**必须写在 server 块内**——写到 http 层会
  改掉同机其他站点的上传上限。
- 改动后 `sudo nginx -t && sudo systemctl reload nginx`。
- 若日后有域名：certbot 签发 Let's Encrypt，替换 ssl_certificate 两行与 server_name 即可，后端零改动。

## 数据备份（每日 04:30）
- 服务器 cron 跑 `deploy/backup.sh`：`pg_dump` ohmo 库 + tar 用户沙箱 `~/.omniscient/users`，保留 14 天，目录 `~/omniscient-agent-backup/`。
- Mac 端随时 `./deploy/pull_backup.sh` 拉回本机 `~/Backups/ohmo-agent/`（异地容灾）。
- 恢复：库 `gunzip -c ohmo-db-*.sql.gz | psql "$DATABASE_URL"`；沙箱 `tar xzf users-sandbox-*.tar.gz -C ~/.omniscient`。

## 🧊 systemd 沙箱（2026-09-24 上线）

两个服务 unit（`deploy/ohmo-agent.service` / `ohmo-proactive.service`）已带全套加固：
- **文件系统**：`ProtectSystem=strict` + `ProtectHome=read-only`，唯一可写路径
  `/home/toolsfox/.omniscient`（用户会话/记忆）——代码、语料、系统文件全部只读，
  被攻破也无法篡改代码实现持久化；
- **内核面**：能力集清空、内核参数/模块/日志/时钟/主机名全保护、设备不可见、
  `NoNewPrivileges`、`RestrictNamespaces`；
- **系统调用**：白名单 `@system-service` + 放行 `seccomp`（进程内自锁要用），
  禁 `@privileged @mount @swap @debug @obsolete`（EPERM 模式）；
- **禁执行命令**：unit 层禁 execve 会连 ExecStart 一起杀（NoNewPrivileges 下
  systemd 在 exec 前装过滤器，实测 SIGSYS/203）——改由**进程内 seccomp 自锁**
  （`core/execlock.py`，`OMNISCIENT_NO_EXEC=1` 时启动后 TSYNC 全线程禁
  execve/execveat）。内核级证据：`grep Seccomp /proc/<pid>/status` = 2，
  过滤器层数 systemd 基线+1。

配套改造（无 exec 后的功能等价）：
- evolution 记忆提炼进程内化（sandbox_env 环境窗口，CLI 模式保留供部署调试）；
- 网关 `OMNISCIENT_NO_EXEC=1` 时不组装 subprocess 回退（异常收敛为可读文案）；
- **必打补丁** `deploy/patches/openharness-execlock-compat.patch`：OpenHarness
  `detect_git_info` 的异常捕获扩到 OSError——execlock 下 git 探测拿 EPERM，
  不补会炸每一条聊天。应用方式同其他 OpenHarness 补丁：
  `cd ~/OpenHarness && git apply ~/omniscient-agent/deploy/patches/openharness-execlock-compat.patch`

保留的能力（产品语义所需）：读代码/语料/用户自己的记忆与会话文件（`~/.omniscient`
内读写）、IPv4/IPv6 出网（LLM/语音 API）。剩余风险：出网未按目标限权（SF 是 CDN
多 IP，维护成本高未做）。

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

### 2. 收掉公网 8000 直连端口（已完成 2026-09-15）
```bash
ssh toolsfox-ohmo 'sudo ufw delete allow 8000/tcp'
# 阿里云控制台 → 安全组 → 删除 8000 的入方向规则（本次两处都已执行）
```

### 2b. 主动关怀守护上线（已完成 2026-09-15）
```bash
# unit 文件已入仓：deploy/ohmo-proactive.service
ssh toolsfox-ohmo 'sudo cp ~/omniscient-agent/deploy/ohmo-proactive.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now ohmo-proactive'
# 验证：systemctl status ohmo-proactive；journalctl -u ohmo-proactive -f
```
- `sync.sh` 已联动：部署时检测到 unit 存在会一并 restart。
- 改过 unit 文件后需重新 `cp` + `daemon-reload`（sync.sh 只同步仓库内的文件，不自动改 /etc）。
- 服务器时区已是 Asia/Shanghai（`timedatectl`），时间窗按北京时间走。

### 3. 登录接口已切 POST
token 不再走 URL query（旧 GET /v1/auth/login 仅兼容保留）。前端已切换，
nginx 访问日志不会再出现 token。

### 4. 健康告警（2026-09-17 上线）
`backend/scripts/health_alert.py` 由服务器 crontab 每 5 分钟巡检
（ohmo-agent / ohmo-proactive systemd 状态 + /health），异常推送飞书。
```bash
# 1) 飞书群里加"自定义机器人"，拿到 webhook URL
# 2) 写进服务器 .env：
ssh toolsfox-ohmo 'vi ~/omniscient-agent/backend/.env'   # 加 FEISHU_WEBHOOK_URL=https://open.feishu.cn/...
# 3) 装 crontab（已安装过就跳过）：
ssh toolsfox-ohmo 'crontab -l | grep -q health_alert || (crontab -l 2>/dev/null; echo "*/5 * * * * cd ~/omniscient-agent/backend && set -a && . ./.env && set +a && .venv/bin/python scripts/health_alert.py >> .health_alert.log 2>&1") | crontab -'
# 4) 手动验证一次：ssh toolsfox-ohmo 'cd ~/omniscient-agent/backend && set -a && . ./.env && set +a && .venv/bin/python scripts/health_alert.py'
```
- 未配 webhook 时只写 `.health_alert.log`（不阻塞）；恢复时会发恢复通知。
- 持续异常每 30 分钟重发一次，不刷屏。

### 5. 正式域名 + 免费 HTTPS 证书（待办，需先买域名）
当前自签证书，新用户首访要点"高级→继续访问"。有域名后：
```bash
# 1) 域名 DNS 加 A 记录指向 118.178.142.2
# 2) 服务器装 certbot 并签发（nginx 插件自动改配置）：
ssh toolsfox-ohmo 'sudo apt install -y certbot python3-certbot-nginx && sudo certbot --nginx -d 你的域名'
# 3) 服务器 backend/.env 的 OMNISCIENT_ALLOWED_HOSTS 加上域名，./deploy/sync.sh 重启生效
# 4) 续期自动（certbot 定时任务），可用 sudo certbot renew --dry-run 验证
```
换掉自签证书后，浏览器不再弹警告，分享链接/邮件里的可信度也会正常。

### 6. 部署测试门（2026-09-17 上线）
`sync.sh` 在重启前会先在服务器上跑 `pytest tests -q`（约 20s），
红了直接中止（代码已同步但服务保持旧版本）。紧急情况可 `SKIP_TESTS=1 ./deploy/sync.sh` 带病上线。
服务器 venv 需有 pytest：`.venv/bin/pip install -r requirements-dev.txt`（一次性）。

### 7. 备份异副本（2026-09-18 上线，Mac 端自动拉取）
服务器每日备份只在本机 = 机房一盘全丢。本机 LaunchAgent 每 6 小时执行
`deploy/pull_backup.sh` 把备份 rsync 到 `~/Backups/ohmo-agent/`：
```bash
# 已安装：~/Library/LaunchAgents/com.toolsfox.ohmo-backup-pull.plist
# 查看/管理：
launchctl print gui/$(id -u)/com.toolsfox.ohmo-backup-pull | grep -E "state|run interval"
launchctl kickstart gui/$(id -u)/com.toolsfox.ohmo-backup-pull   # 立即拉一次
tail -5 ~/Backups/ohmo-agent/pull-launchd.log
# 注意：Mac 合盖/休眠时跳过该轮，唤醒后 launchd 会补跑；换 Mac 时需重装 plist
```
恢复演练（在服务器）：`zcat ohmo-db-日期.sql.gz | psql ohmo` + 解开 users-sandbox tar 回 `~/.omniscient/users/`。
2026-09-18 已全量校验：30 个备份包（14 天 DB + 沙箱）完整可用。
