# astrbot_plugin_missAV

MissAV视频信息查询插件

## 功能

- `/missav <视频ID>` - 获取视频信息和封面图。别名为 `/番号`、`/车牌`。
- `/missavsearch <关键词>` - 搜索视频。别名为 `/搜av`。

## 配置

在 AstrBot 管理面板中可设置：

- `missav_mirrors` - MissAV 镜像域名列表，按顺序尝试，可填域名或网址。默认 `missav.media` / `missav.fans` / `missav.live` / `missav123.com`。
- `auto_lookup_enabled` - 自动识别番号，默认关闭。开启后，单独发送如 `SSIS-001` 的番号即可查询，查不到或查询失败时不回复。
- `auto_lookup_prefixes` - 自动识别的前缀白名单，预填 24 个前缀，可增删。每项只填字母前缀，例如 `SSIS`，忽略大小写。番号需带连字符和至少三位数字。列表为空时不触发自动查询。
- `enable_emoji_reaction` - 自动识别时给原消息贴表情，默认开启。查到贴「成功」表情，查不到或失败贴「未找到」表情（仅支持 aiocqhttp 平台）。
- `display_fields` - 显示属性选择。可选：番号、标题、中文标题、发行日期、详情、女优、男优、类型、发行商、系列、磁链、封面。
- `enable_forward` - 是否开启合并转发形式发送影片信息（仅支持 aiocqhttp 平台）。
- `missav_blur_level` - 封面图模糊程度（0为不模糊，默认5）。
- `missav_timeout` - 单域名请求超时（秒），默认 12。
- `missav_proxy` - 代理地址，例如 `http://127.0.0.1:7890`。

## 安装

通过AstrBot插件管理安装：
```
https://github.com/vmoranv/astrbot_plugin_missAV
```

## 依赖

- aiohttp
- Pillow
- beautifulsoup4
- lxml

## 📝 更新日志

详见 [CHANGELOG.md](./CHANGELOG.md)
