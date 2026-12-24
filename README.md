# Herdr Notes

小而精的 [Herdr](https://herdr.dev) 纯 TUI 备忘录插件，用于在终端内随手暂存 **Agent Prompt**、**待办任务 (`- [ ]`)** 与 **常用文本/命令片段**。

- **零第三方依赖**：纯 Python 3.10+ 标准库，本地及任意远程 SSH 机器一键安装即用。
- **Agent 原生联动**：支持一键填入当前 Agent 输入框（`p` 不回车 / `P` 确认后发送）、提取单个代码块（`c`）、OSC 52 跨 SSH 复制（`y`）与选中捕获（`notes.capture`）。
- **双模编辑 + 主题自适应**：内置支持中文软折行与智能列表续写的行内编辑器，也可一键切入 **Helix (`hx`) / Neovim / Vim** 等外部编辑器；全 ANSI 16 色自然适配浅色/深色主题。
- **桌面双栏 + 移动端窄屏触屏**：`< 68` 列自动切换为单栏页面，支持点击、滚轮、上下拖拽滚动与左右滑动手势。

---

## 安装与快捷键

```bash
# 从 GitHub 安装（适用于本机与远程 SSH 机器）
herdr plugin install Jasaxion/herdr-notes

# 或本地开发链接
herdr plugin link /path/to/herdr-notes
```

在 `~/.config/herdr/config.toml` 中绑定 `prefix+n`：

```toml
[keys]
# Herdr 默认将 prefix+n 用于下一标签，改绑到 prefix+] 即可让给备忘录
next_tab = ["prefix+]", "ctrl+alt+]"]

[[keys.command]]
key = "prefix+n"
type = "plugin_action"
command = "notes.open"
description = "打开备忘录"
```

执行热重载生效（无需重启 Herdr）：

```bash
herdr config check && herdr server reload-config
```

> 插件同时提供 `notes.new`（直接新建空白备忘）与 `notes.capture`（将终端选中文本或剪贴板存为新备忘）两个动作，可按需绑定额外快捷键。

---

## 常用操作（弹窗内按 `?` 查看完整速查）

| 场景 | 按键 / 鼠标与触屏手势 |
| :--- | :--- |
| **记录与编辑** | `n` 新建 · `i`/`Enter`/双击 行内编辑 · `e`/`Ctrl+G` 用外部编辑器（如 Helix）打开 · `Esc` 保存返回 |
| **整理与查找** | `/` 实时搜索 · `*` 置顶 · `m` 移入/新建分类 · `f` 文件夹管理 · `a` 归档 · `d` 回收站（`u` 恢复） |
| **待办与输出** | 点击或 `l`+`Space` 勾选 `- [ ]` · `y` 复制全文 · `c` 提取代码块 · `p` 填入 Agent · `P` 直接发送 |
| **选段与局部操作** | 浏览态 `v` 选行（再按 `v` 选整段）后 `y` 复制 / `p` 填入 / `d` 删除（`u` 撤销）；编辑态鼠标拖选或 `Shift+方向键` 选字后 `Ctrl+P` 填入 / `Ctrl+C` 复制 / `Del` 删除 |
| **触屏与手势** | 点击标签/条目/按钮/待办框 · 滚轮或浏览态上下拖拽滚动 · 窄屏右滑返回列表 / 左滑进入详情 |

---

## 自定义配置与多机器同步

编辑 `$(herdr plugin config-dir notes)/config.json`（均为可选项）：

```json
{
  "editor": "hx",
  "notes_dir": "~/my-herdr-notes"
}
```

- **外部编辑器优先级**：`HERDR_NOTES_EDITOR` > `config.json` 的 `editor` > `$VISUAL` / `$EDITOR` > 自动探测（`hx` / `helix` / `nvim` / `vim` / `vi` / `nano`）。
- **多机器 Git 同步**：笔记以纯 Markdown 文件存放在 `notes_dir`（默认 `$HERDR_PLUGIN_STATE_DIR/notes`）。将该目录 `git init` 并绑定私有远程仓库后，在任意机器的 Herdr Notes 界面按 **`S` (`Shift+s`)** 即可一键提交、拉取并推送。

---

## 本地调试与测试

```bash
bash bin/launch.sh ui
python3 -m unittest discover -s tests -v
```
