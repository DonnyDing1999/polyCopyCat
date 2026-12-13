# 部署到 Google Compute Engine（常驻纸面 dry run）

paper dry run 是个 7×24 常驻引擎（挂实时 WebSocket、跑信号循环、写账本），不适合 Cloud Run / Cloud Functions 那种无服务器（无请求就缩到零、文件系统临时、要求监听 $PORT）。用一台小 VM 最省事：现有代码原样跑，持久磁盘存账本。`e2-micro` 有永久免费额度，这负载（大部分时间挂着等 WebSocket）绰绰有余。

## 1. 建 VM（浏览器，GCP 控制台）

Compute Engine → 虚拟机实例 → 创建：

- **区域**：`us-central1`（或 `us-west1` / `us-east1`）——`e2-micro` 免费额度只在这三个区
- **机器类型**：`e2-micro`
- **启动磁盘**：Debian 12 或 Ubuntu 22.04，标准永久磁盘 10 GB 够了
- 防火墙不用勾 HTTP/HTTPS（引擎只往外连，不收入站请求）
- 创建

## 2. 跑部署脚本（VM 的 SSH 里）

点实例的 **SSH** 按钮进终端，跑：

```bash
curl -fsSL https://raw.githubusercontent.com/DonnyDing1999/polyCopyCat/main/deploy/setup.sh | bash
```

（脚本内容可先在 GitHub 上看：`deploy/setup.sh`）。它会装依赖、拉代码、建 venv，并**做连通性自检**。

⚠️ **重点看自检里 CLOB 那行**：

- `CLOB: ✓` → 云机能连 CLOB，继续第 3 步
- `CLOB: ✗ 被拦截` → 云厂商出口 IP 被 Polymarket 的 Cloudflare 防护挡了。换个区域重建 VM 再试，或挂代理；不通就下不了单

## 3. 提供两样东西

**配置**（含你的 7 个跟单目标，不在仓库里）——本地机器上传：

```bash
gcloud compute scp paper-week.json <VM名>:~/polyCopyCat/paper-week.json
```

**Discord webhook**——VM 上写进环境文件：

```bash
echo 'POLYCOPYCAT_DISCORD_WEBHOOK=<你的webhook地址>' > ~/polyCopyCat/deploy.env
```

## 4. 启动

```bash
sudo systemctl enable --now polycopycat     # 启动 + 开机自启
journalctl -u polycopycat -f                # 看实时日志
```

日志里应看到「启动自检」通过、「实时成交流已连接」，之后目标一有新成交就跟单、并推到 Discord 频道。

## 运维速查

| 需求 | 命令 |
|---|---|
| 看日志 | `journalctl -u polycopycat -f` |
| 看战绩 | `cd ~/polyCopyCat && .venv/bin/python -m polycopycat report --config paper-week.json --by-target` |
| 改配置后重启 | `sudo systemctl restart polycopycat` |
| 更新代码 | `git -C ~/polyCopyCat pull && sudo systemctl restart polycopycat` |
| 停 | `sudo systemctl stop polycopycat` |
| 急停不下新单 | `touch ~/polyCopyCat/STOP`（删掉恢复）|

VM 一直开着即可，不受你本地电脑关机影响。跑一周后 `report --by-target` 看谁值得真金白银跟；加 `--mark` 再把未平持仓的浮动盈亏按目标分摊（会联网读盘口，建议对账本拷贝跑）。

---

# 部署到 Mac mini（家里那台常开的机器）

不走 systemd，也不用 sudo：cron 每分钟跑一次 `deploy/macmini/watchdog.sh`，引擎没在跑就拉起，所以开机后不用有人登录也会自己起来。

## 首次安装

```bash
git clone https://github.com/DonnyDing1999/polyCopyCat.git ~/polyCopyCat && cd ~/polyCopyCat
uv venv --python 3.15 .venv && uv pip install --python .venv/bin/python -e '.[dev,os-certs]'
.venv/bin/python -m pytest -q
```

crontab 里加两行（`crontab -e`，别整份替换，里面还有别的项目）：

```
* * * * * /bin/bash $HOME/polyCopyCat/deploy/macmini/watchdog.sh >> $HOME/polyCopyCat/logs/watchdog-cron.log 2>&1
30 4 * * * POLYCOPYCAT_DIR=$HOME/polyCopyCat /bin/bash $HOME/polyCopyCat/deploy/backup.sh >> $HOME/polyCopyCat/logs/backup.log 2>&1
```

## 提供两样东西（和 GCE 一样，都不在仓库里）

- **配置** `~/polyCopyCat/paper-week.json`（含跟单目标）。放进去之后一分钟内看门狗就会拉起引擎；没有这个文件时看门狗什么都不做。
- **Discord webhook**（可选）写进 `~/polyCopyCat/deploy.env`：`POLYCOPYCAT_DISCORD_WEBHOOK=<地址>`，看门狗启动引擎前会读它。

## 运维速查

| 需求 | 命令 |
|---|---|
| 看状态 | `~/polyCopyCat/deploy/macmini/ctl.sh status` |
| 看日志 | `tail -f ~/polyCopyCat/logs/engine.log`（超过 50 MB 自动留一份 `.1` 并清空） |
| 看战绩 | `cd ~/polyCopyCat && .venv/bin/python -m polycopycat report --config paper-week.json --by-target` |
| 改配置 / 更新代码后重启 | `~/polyCopyCat/deploy/macmini/ctl.sh restart` |
| 停（看门狗不再拉起） | `~/polyCopyCat/deploy/macmini/ctl.sh stop`，恢复用 `ctl.sh start` |
| 急停不下新单 | `touch ~/polyCopyCat/STOP`（删掉恢复） |
