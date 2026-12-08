# zhidao-radar

🎯 **雷达扫描「百度知道」上的求资源问题，自动应答分享资源**

## ✨ 特性

- 🔍 **真实浏览器检索**：Playwright 驱动 Chromium 执行 `site:` 站内检索，突破 HTTP 空响应与安全验证
- 🧩 **多来源**：支持百度知道、百度贴吧，结果合并去重并标注来源
- 🛡️ **人工验证**：Docker 面板遇到验证页时可暂停采集，由手机接管浏览器
- 🎯 **智能分类**：关键词规则识别「求资源/求下载/求分享」类问题
- 📚 **资源库管理**：按关键词自动匹配最合适的资源
- 🤖 **自动答题**：Playwright 模拟浏览器提交答案（带资源链接+提取码）
- 📊 **可视化面板**：Streamlit 一站式操控 + 统计仪表盘

## 🚀 快速开始

### 1. 安装

```bash
python -m venv venv
venv\Scripts\pip install -r requirements.txt
venv\Scripts\playwright install chromium
```

### 2. 配置

复制模板文件并按需修改：

```bash
copy data\settings.example.json data\settings.json
copy data\resources.example.json data\resources.json
```

- `settings.json`：填入你的百度 Cookie、搜索关键词、节流参数
- `resources.json`：填入你的资源库（百度云/夸克链接 + 提取码 + 关键词）

### 3. 启动面板

```bash
venv\Scripts\streamlit run app.py
```

浏览器打开 http://localhost:8501

## 处理求资源问题

在「问题检索」完成采集后，打开「资源处理」选题。原帖明确无人回答的问题优先，同一状态下按提问时间倒序。原帖未提供的信息显示为未知。

默认保存到夸克网盘，也可选百度网盘。在「指定网盘账号」里填写要使用的账号标识，在对应网盘的官方页面登录该账号。选好候选资源后，先在官方页面转存或上传，再创建分享。回面板填入新链接和提取码，确认账号后生成回答。已经登记为来自当前指定账号的分享可以复用。到原问题页发布后，可以回面板标记为已回答。队列存放在 `data/work_queue.sqlite3`，换设备或更新容器后可以继续处理。

Docker 面板支持绑定夸克会话。在「指定网盘账号」里保存夸克账号标识，打开夸克扫码登录窗口。在官方页面登录完成后点「确认并绑定当前夸克登录」。选中夸克候选分享后，点「一键保存到夸克」转存到绑定账号的网盘根目录。夸克确认保存后，点「一键生成分享链接」，面板会保存新分享并生成回答，也可以手动填入分享链接。会话、转存和分享任务记录留在服务端的 `data/` 目录。

容器入口默认打开「审核工作台」。选中问题后，查找或粘贴一条夸克分享，审核文件清单后可转存并生成回答草稿。百度知道的最终回答由用户提交。采集、资源库和账号设置可从工作台顶部进入原面板。

搜索时，面板会向 PanSou 的公开搜索接口提交关键词。如有自己的 PanSou 服务，可通过应用环境变量 `PANSOU_SEARCH_URL` 指定完整的 `/api/search` 地址。

## Docker 自动部署

推送到 `main` 后，GitHub Actions 构建镜像并检查面板和 Chromium 能否启动，通过后将对应提交的镜像发布到 GitHub Releases。服务器每分钟检查新版本，健康检查失败时恢复上一镜像。配置、资源和登录会话均保存在服务器的部署目录 `data/` 下。

首次设置时，用能执行 `docker compose` 的 Linux x86-64 用户，从仓库根目录运行以下命令。服务器需要能访问 GitHub Releases。

```bash
install -d -m 700 ~/.local/share/zhidao-radar ~/.config/systemd/user
install -m 600 deploy/compose.yaml deploy/update.sh ~/.local/share/zhidao-radar/
install -m 644 deploy/zhidao-radar-update.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user start zhidao-radar-update.service
systemctl --user enable --now zhidao-radar-update.timer
loginctl enable-linger "$(id -un)"
```

面板绑定服务器的 `127.0.0.1:8501`。可通过 SSH 本地转发访问，或接入带身份验证的反向代理。面板侧边栏显示运行的提交号。

手机接管通过现有的 HTTPS 登录入口访问。采集暂停后，点「在手机上接管浏览器」，完成验证并等待百度返回原页面，再回面板点「继续采集」。远程窗口最多保留 5 分钟，期间可以停止采集。部署时请将 `8501` 保持在宿主机回环地址，由有身份验证的 HTTPS 代理转发 HTTP 和 WebSocket，保留原始 Host。

```bash
journalctl --user -u zhidao-radar-update.service -n 50
curl -fsS http://127.0.0.1:8501/_stcore/health
```

加载新镜像前，Docker 数据目录所在分区至少要有 5 GiB 可用空间。启动新版前，Docker 数据和面板数据所在分区均须至少有 512 MiB。空间不足时，更新脚本记录原因并退出。确认最新版本健康后，脚本清理未被任何容器引用的旧发布镜像，保留当前版和上一健康版。

健康检查失败的镜像会等下一次发布。如果服务器上的故障已修复，删除部署目录下的 `.failed-image` 即可重试。面板和 Python 代码随镜像更新。修改 `deploy/` 中的主机配置后，重新执行首次设置里的安装命令。

## 📂 项目结构

```
zhidao-radar/
├── app.py               # Streamlit 可视化面板（主入口）
├── crawler.py           # 问题检索 + 详情爬取
├── classifier.py        # 求资源问题分类器
├── resources.py         # 资源库管理
├── answerer.py          # Playwright 自动答题
├── login_helper.py      # 手动登录并保存会话（data/login_state.json）
├── config.py            # 设置持久化
├── data/
│   ├── settings.example.json    # 配置模板
│   ├── resources.example.json   # 资源库模板
│   ├── settings.json            # 你的配置（gitignore）
│   ├── resources.json           # 你的资源（gitignore）
│   ├── collected.json           # 采集的问题（运行时）
│   └── answered.json            # 已答记录（运行时）
└── requirements.txt
```

## ⚠️ 注意事项

- Cookie 有效期约 1–2 周，失效后重新登录复制
- 答题间隔默认 15s，过密会被百度风控
- 资源库中请只放你**有权分享**的资源，注意版权合规
- 本工具仅供学习交流，请勿用于违反百度用户协议的行为

## 📜 License

MIT
