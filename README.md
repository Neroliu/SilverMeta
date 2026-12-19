# SilverMeta

《白银之城》（Silver Palace）`SilverUID` 插件的静态资源与角色攻略仓库（以国服简体名称为标准名）。

## 目录结构

```text
SilverMeta/
├── char_meta.json          # 角色 ID、国服标准名与预置别名
├── guide_meta.json         # 攻略提供方映射（目录名 <-> 展示名）与专题攻略别名
├── guide/
│   ├── JMWB/               # 叫我棉被 攻略目录
│   └── MengXuan/           # 梦轩dada 攻略目录
├── scripts/
│   └── validate_meta.py    # 元数据与攻略图命名校验脚本
└── .github/workflows/
    └── sync-cnb.yml        # GitHub -> CNB 自动镜像同步工作流
```

## 攻略图命名规范

支持 `.jpg` / `.jpeg` / `.png` / `.webp`：

- 单图攻略：`<国服标准角色名>.jpg`（例如：`厄什栗.jpg`、`侦探.webp`）
- 多图攻略：主图为 `<国服标准角色名>.jpg`，附图依次为 `<国服标准角色名>-1.jpg`、`<国服标准角色名>-2.jpg`
- 专题榜单：`强度榜.jpg`、`开荒攻略.jpg`、`配队榜.jpg`（多图同样使用 `-1`、`-2` 后缀）

提交前可运行校验脚本检查命名是否全部命中 `char_meta.json` / `guide_meta.json`：

```bash
python3 scripts/validate_meta.py
```

## 开启 CNB 自动同步

在 GitHub 仓库的 **Settings → Secrets and variables → Actions** 中添加以下两个 Secret 后，每次推送到 `main` 分支都会自动同步到 CNB：

| Secret 名称 | 说明 | 示例 |
| :--- | :--- | :--- |
| `CNB_REPO_URL` | CNB 目标仓库 HTTPS 地址 | `https://cnb.cool/<你的组织或用户名>/SilverMeta.git` |
| `CNB_TOKEN` | CNB 个人访问令牌（需具备仓库写权限） | `cnb_xxx...` |

配置完成后，可在 `SilverUID` 插件配置中将 `SilverResourceCNBUrl` 指向该 CNB 仓库地址，插件会优先走 CNB 拉取并在失败时自动回退到 GitHub。

## 版权与署名说明

本仓库收录的攻略图版权归原攻略作者（如 `叫我棉被`、`梦轩dada` 等）所有，仅供玩家查阅与非商业交流。收录公开攻略前请取得原作者授权并在图内/发送时保留署名。
