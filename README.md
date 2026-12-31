# 我的 A 股高股息观察池（每日自动更新看板 + 买点邮件提醒）

本工具针对 51 只 A 股高股息标的，每个交易日收盘后自动抓取最新行情、官方 PE/PB、近 5 年估值与股息率分位、分红明细及财报排雷指标，按**分行业买点阈值**判定买卖信号，自动更新静态网页并在触发强买点时发送提醒邮件。

## 目录结构

```text
├── config/stocks.json              # 51只股票代码、9大行业阈值、排雷红线与邮件规则
├── scripts/update_data.py          # 数据抓取、异常校验修复、买点判定与SMTP邮件发送
├── web/
│   ├── index.html                  # 响应式静态交互看板（内置目标买入价与吃息计算器）
│   └── data/latest.json            # 每日自动更新的数据文件
├── .github/workflows/daily_update.yml  # GitHub Actions 定时任务与 Pages 自动部署
└── requirements.txt                # Python 依赖
```

## 5 分钟零成本上线指南（GitHub Pages）

### 第 1 步：创建仓库并上传代码
1. 登录 [GitHub](https://github.com/)，点击右上角 `+` → `New repository`，创建一个仓库（例如 `a-share-dividend-radar`）。
2. 将本项目解压后的全部文件（注意保留 `.github/workflows/daily_update.yml` 隐藏目录）上传或推送到该仓库的 `main` 分支。

### 第 2 步：开启 GitHub Pages
1. 进入仓库页面 → **Settings** → 左侧 **Pages**。
2. 在 **Build and deployment → Source** 中选择 **GitHub Actions**。

### 第 3 步：配置邮箱提醒 Secrets（可选，不配则仅更新网页）
进入仓库 **Settings → Secrets and variables → Actions → New repository secret**，依次添加以下 6 个加密变量：

| Secret 名称 | 说明 | 示例 |
| :--- | :--- | :--- |
| `SMTP_HOST` | 发件箱 SMTP 服务器 | Gmail: `smtp.gmail.com` / QQ: `smtp.qq.com` / 163: `smtp.163.com` |
| `SMTP_PORT` | SMTP 端口（SSL 通常 465） | `465` |
| `SMTP_USER` | 发件邮箱账号 | `yourname@gmail.com` |
| `SMTP_PASS` | **应用专用密码 / SMTP 授权码**（不是登录密码） | 16 位授权码 |
| `ALERT_TO` | 收件邮箱（支持逗号分隔多个） | `yourname@gmail.com` |
| `SITE_URL` | 你的 GitHub Pages 网页地址 | `https://<用户名>.github.io/a-share-dividend-radar/` |

### 第 4 步：手动测试运行
1. 点击仓库顶部 **Actions** → 左侧选择 **Daily A-Share Dividend Radar Update**。
2. 点击右侧 **Run workflow**（可将 `test_email` 设为 `true` 验证邮件是否送达）。
3. 等待 1~2 分钟运行变绿后，打开你的 GitHub Pages 网址即可每天查看最新买点。

## 自定义配置
* **增删股票或调整行业阈值**：直接在线编辑 `config/stocks.json`，下次收盘自动生效。
* **本地测试运行**：
  ```bash
  pip install -r requirements.txt
  python scripts/update_data.py --dry-run
  ```
