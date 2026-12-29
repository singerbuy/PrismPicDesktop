# 棱镜图库 PrismPic（Windows 桌面版）

PrismPic 是一个基于 PySide6 的 Windows 桌面聚合浏览与下载客户端，采用与 Android 版一致的浅色暖橙视觉风格。它将 JM 漫画、多站点图库、Gynodiversity 多样性、Cosplay 聚合与本机/账号收藏整合在同一个窗口中，支持在线阅读、图集视频播放、标签全局汉化与绿色版免安装运行。

> 本项目仅用于个人学习与内容备份，不存储或分发任何第三方内容。请遵守所在地区法律法规及作品版权。

---

## 主要功能

### 首页（JM 漫画）
- 固定 6 列统一封面网格，等比居中裁剪，不拉伸变形；封面右上角显示分类徽标，汉化作品带橙色「汉化」标记。
- 分类单选、标签多选、自定义标签自由增删（默认标签不可删除）；分类与标签两行常驻，向下滚动自动收起、向上滚动出现。
- 触底自动分页加载，按页递增请求并做视口预加载，避免重复请求第 1 页。
- 作品详情支持本机收藏与「收藏到账号」分离；未登录点击账号收藏会弹出登录窗口，收藏同步后返回账号收藏夹自动刷新。
- 阅读器支持连贯长条与单图翻页两种模式，竖图优先完整显示、允许两侧留白，首次适配后记录用户缩放，再次进入沿用上次比例。

### 图库（多站点）
- 内置 12 个图库站点：yande、konachan、danbooru、gelbooru、wallhaven、allgirl、16knote、16kclub、anihonetwallpaper、animepictures、eshuushuu、uhdpaper。
- 顶部共享搜索框、横向站点按钮条、安全模式切换、列数选择、页面刷新、F11/F9 沉浸模式；向下浏览收起筛选栏，向上恢复。
- 瀑布流仅显示图片；按设备像素比与列宽请求高清缩略图，并在视口内优先升级到原图，避免 4 列及以下模糊。
- 支持 Cloudflare 等站点人机验证：内置浏览器拿到 Cookie 后立即落盘，并可自动从本机 Edge/Chrome/Chromium/Firefox 导入 Cookie。
- 全屏查看器支持缩放、整组下载、悬浮图集列表、图集内视频播放与悬浮控制条（点击画面暂停/播放、鼠标移动显示进度条、点击或拖动定位、音量与静音控制）。

### 多样性（Gynodiversity）
- 固定 4 行 × 6 列、每页 24 张正方形卡片，支持视图切换、筛选与排序。
- 适配新版 `/gallery-access` 门禁与 `/api/gallery/catalogue` 接口，自动勾选同意框并等待 Turnstile 通过后保存访问凭证。

### Cosplay
- 首页风格 6 列统一网格，无分类筛选，仅使用顶部搜索框。
- 聚合 Cosplaytele、Hentai Cosplay、MissKon 三个站点（MissKon 仅展示 `Cosplay` 分类作品），按站点轮插合并，单站失败不影响其他站点。
- 复用统一查看器：右侧详情显示作品名称，侧边按钮可隐藏详情并让画面同步扩展；下载仅保留「下载原文件」。

### 全局中文标签词库
- 内置 `all_tags_cn.json`（12,780 条，由多个社区词库按规范化键合并与质量择优生成），开箱即用。
- 启动时全站共享一份词库实例，首页、详情、搜索、图库、Cosplay、查看器与标签筛选栏统一生效；导入或重新加载后已打开控件即时热刷新。
- 展示中文译文或「原标签（中文）」，但点击标签、搜索与检索仍使用原始英文 tag，不影响功能。
- 可在「设置 → 关于与维护 / 图库设置」导入自定义词库，或在程序目录 `PrismPicData/all_tags_cn.json` 放置同名文件覆盖内置版本（格式：`{"tag": "中文"}`）。

### 检查更新
- 启动时每 24 小时静默检查一次 GitHub Releases；点击侧栏底部版本号或「设置 → 检查更新」可立即手动检查。
- 仅以无凭据 GET 请求公开 Releases API，走应用统一代理设置，客户端不包含任何 Token。
- 发现新版本时弹出更新说明，可直接下载绿色安装包、打开发布页或跳过该版本；自动检查失败不会打扰用户。

---

## 下载与运行

1. 在 [Releases](https://github.com/singerbuy/PrismPicDesktop/releases/latest) 下载最新 `PrismPic-Windows-x64-Portable-*.zip`。
2. 解压后直接运行 `PrismPic.exe`，无需安装。
3. 压缩包内附带 `portable.txt` 标记：设置、登录 Cookie、下载历史、缓存与自定义词库均保存在同目录 `PrismPicData` 中，整个文件夹可复制到其他 Windows 电脑或 U 盘运行；删除该标记后恢复到 `%APPDATA%\PrismPic`。

环境要求：Windows 10/11 x64（内置 QtWebEngine 与 QtMultimedia 多媒体插件）。

---

## 从源码运行与构建

```powershell
# 1. 安装依赖（建议 Python 3.11+，需包含 PySide6）
pip install -r requirements.txt
pip install pyinstaller

# 2. 生成 Qt 资源
pyside6-rcc resources.qrc -o jmdownloader/resources_rc.py

# 3. 直接运行
python main.py

# 4. 打包绿色版（仅输出 zip，不生成独立 exe）
powershell -ExecutionPolicy Bypass -File build.ps1
```

`build.ps1` 会读取 `jmdownloader/config.py` 中的 `APP_VERSION` 作为版本号与产物名称，并生成 `PrismPic-Windows-x64-Portable-<版本>.zip`。

---

## 项目结构

```text
PrismPicDesktop/
├── main.py                      # 程序入口
├── PrismPic.spec                # PyInstaller 打包配置
├── build.ps1                    # 绿色版构建脚本
├── resources.qrc                # Qt 资源清单
├── version_info.txt             # Windows 文件版本信息
├── all_tags_cn.json             # 合并后的中文标签词库（同时内置于 assets）
└── jmdownloader/
    ├── app.py                   # 启动、DPI、日志、主题与调色板
    ├── config.py                # 应用常量、路径与版本
    ├── main_window.py           # 主窗口、侧栏、搜索分发与更新检查入口
    ├── settings.py              # JSON 设置持久化
    ├── updater.py               # GitHub Releases 检查更新与下载
    ├── net/proxy.py             # 统一代理解析
    ├── pages/                   # home / gallery / diversity / cosplay / detail / search / favorites / downloads / reading / settings
    ├── widgets/                 # 封面卡片、瀑布流布局、阅读器、查看器、筛选栏、更新对话框
    └── gallery/                 # 多站点服务、适配器、规则、缩略图、Cookie、HLS 代理、标签词库
```

---

## 许可与免责声明

本项目代码仅供个人学习、研究与备份使用，不内置任何受版权保护的第三方图片或视频资源。所有内容均由用户本机网络访问对应站点获取，使用者须自行确认并遵守当地法律法规与站点服务条款。
