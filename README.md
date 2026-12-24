# SilverMeta

《白银之城》（Silver Palace）`SilverUID` 插件的静态资源与角色攻略仓库（以国服简体名称为标准名）。

## 目录结构

```text
SilverMeta/
├── char_meta.json                      # 角色 ID、国服标准名与预置别名
├── guide_meta.json                     # 攻略提供方映射（目录名 <-> 展示名）与专题攻略别名
├── sources.json                        # 自动同步数据源配置（B 站 UP 主图文/专栏 + 直链图片清单）
├── sync_state.json                     # 自动同步增量状态记录
├── guide/
│   ├── JMWB/                           # 叫我棉被（UID: 6014992）攻略目录
│   └── MengXuan/                       # 梦轩dada（UID: 27500557）攻略目录
├── scripts/
│   ├── sync_guides.py                  # 自动检查并拉取攻略图的同步脚本
│   └── validate_meta.py                # 元数据与攻略图命名校验脚本
└── .github/workflows/
    ├── daily-sync-guides.yml           # 每天 06:00 (UTC+8) 自动检查拉取、校验、提交并同步 CNB
    └── sync-cnb.yml                    # 手动 push 到 main 时自动校验并同步到 CNB
```

## 攻略图命名规范

支持 `.jpg` / `.jpeg` / `.png` / `.webp`：

- 单图攻略：`<国服标准角色名>.jpg`（例如：`厄什栗.jpg`、`侦探.webp`）
- 多图攻略：主图为 `<国服标准角色名>.jpg`，附图依次为 `<国服标准角色名>-1.jpg`、`<国服标准角色名>-2.jpg`
- 专题榜单：`强度榜.jpg`、`开荒攻略.jpg`、`配队榜.jpg`（多图同样使用 `-1`、`-2` 后缀）

## 每日定时检查拉取

仓库内置 `.github/workflows/daily-sync-guides.yml`，每天北京时间 **06:00** 自动运行（也可在 GitHub Actions 页面点击 **Run workflow** 手动触发，支持 `dry_run` 演练）：

1. **`bilibili_video_comments` 来源（主力）**：扫描 `sources.json` 中启用的 B 站 UP 主攻略视频（默认配置 `叫我棉被` 与 `梦轩dada`），筛选含「白银之城」关键词的攻略视频，自动提取 **UP 主置顶评论附图（含楼中楼补图）** 与 UP 主热评附图，将别名（如 `灰姑娘`）映射为国服标准名（如 `厄什栗`）或专题名（如 `强度榜`），统一转 JPG 落盘。
2. **`bilibili_opus` 来源（补充）**：同步扫描同 UP 主的图文动态与专栏，防止漏掉纯图文攻略。
3. **`direct_urls` 来源（兜底）**：可在 `sources.json` 中登记固定图片直链（例如网盘直链或自托管图床），按 SHA-256 自动比对增量更新：
   ```json
   "direct_urls": [
     {
       "provider_dir": "JMWB",
       "target": "厄什栗",
       "urls": ["https://example.com/cinderella-guide.jpg"]
     }
   ]
   ```
3. **`manual_locks` 保护**：将 `"JMWB/厄什栗"` 加入 `sources.json` 的 `manual_locks` 数组，可防止自动脚本覆盖手动精修的攻略图。

本地调试 / 演练命令：

```bash
python3 scripts/sync_guides.py --dry-run
python3 scripts/validate_meta.py
```

## GitHub Actions Secrets 配置

在 GitHub 仓库的 **Settings → Secrets and variables → Actions** 中按需配置：

| Secret 名称 | 必填 | 说明 | 示例 |
| :--- | :--- | :--- | :--- |
| `CNB_REPO_URL` | 开启 CNB 同步时必填 | CNB 目标仓库 HTTPS 地址 | `https://cnb.cool/<组织或用户名>/SilverMeta.git` |
| `CNB_TOKEN` | 开启 CNB 同步时必填 | CNB 个人访问令牌（需仓库写权限） | `cnb_xxx...` |
| `BILI_COOKIE` | 可选 | 若 GitHub Actions 节点遇到 B 站限流，可填入浏览器 Cookie 提升稳定性 | `buvid3=...; SESSDATA=...` |

## 版权与署名说明

- 本仓库收录的角色/动机图鉴结构化数据与高清头像/动机图标提取自开源社区项目 [mc-ctrl/SilverPalaceWiki](https://github.com/mc-ctrl/SilverPalaceWiki)（GPL-3.0 协议）及《白银之城》官方网站，谨此致谢。
- 本仓库收录的攻略图版权归原攻略作者（如 `叫我棉被`、`梦轩dada` 等）所有，仅供玩家查阅与非商业交流。收录公开攻略前请取得原作者授权并在图内/发送时保留署名。
