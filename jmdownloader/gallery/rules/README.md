# 图库站点规则（JSON / Python）

这个目录是图库模块的扩展点。程序启动时以及点击「重载站点规则」时，会按顺序读取：

1. 内置目录：`jmdownloader/gallery/rules/`（随程序发布，建议只放示例）
2. 用户目录：`%APPDATA%\JMComicDownloader\gallery\rules\`
   （绿色版在 `JMComicDownloaderData\gallery\rules\`）

支持两种规则：

- `*.json`：声明式 API 规则，不执行代码，只做 GET + JSONPath 字段映射。
- `*.py`：本地可信适配器，可做 POST、动态签名、HTML 解析等复杂逻辑。

> 说明：`asadahimeka/yandere-masonry` 当前把站点接口放在 `src/api/`，因此默认同步路径前缀是
> `src/api/`；如果你同步的是别的仓库，再按实际目录改成 `api/`、`rules/` 等即可。
>
> 安全提示：`.py` 规则会被程序直接导入执行，只放自己信任的文件。

## 一、新增站点前先对照上游

参考仓库 `yandere-masonry-main/api/` 里的实现，把「页面内抓取」改写成「HTTP 请求 + 字段映射」：

| 参考文件 | 上游请求/结构 | 本目录对应写法 |
|---|---|---|
| `moebooru.ts` | `GET {base}/post.json?tags=&page=&limit=100`；字段 `id/tags/file_url/sample_url/preview_url/width/height/file_ext/score/rating`；榜单 `GET /post/popular_by_{day,week,month}.json` | JSON 规则，`search.request.path="/post.json"`，`list_path="$.posts[*]"` 仅适用于返回 `{posts:[...]}` 的站点；moebooru 返回裸数组时用 `list_path="$[*]"` |
| `danbooru.ts` | `GET {base}/posts.json?tags=&page=&limit=200`；`tag_string/tag_string_artist/file_url/large_file_url/image_width/image_height` | JSON 规则；标签类型需要 `.py` 适配器补 `tag_types` |
| `gelbooru.ts` | HTML 列表 `page=post&s=list&pid=`，缩略图路径推导原图；详情 `#tag-sidebar` | 列表/详情都是 HTML，建议用 `.py` 适配器（参考内置 `adapters/gelbooru.py`） |
| `wallhaven.ts` | `GET https://wallhaven.cc/api/v1/search`；`data[*]`，`dimension_x/dimension_y/thumbs/path` | JSON 规则，`list_path="$.data[*]"`，字段映射见下 |

内置 5 个站点已经覆盖上述来源；新增站点只需仿照字段名写规则，不必改 Python 代码。

## 二、声明式 JSON 规则

复制 `example_api.json` 改名，设置 `id`、`base_url`、`enabled: true`，然后点击图库工具栏的「重载站点规则」。

```json
{
  "schema": 1,
  "id": "my-site",
  "name": "My Site",
  "enabled": true,
  "override": false,
  "base_url": "https://example.com",
  "referer": "https://example.com/",
  "rate_limit": 0.6,
  "headers": {},
  "search": {
    "request": {
      "method": "GET",
      "path": "/api/posts",
      "query": {"q": "@tags", "page": "@page", "limit": "@limit"}
    },
    "list_path": "$.data[*]",
    "page_size": 40,
    "fields": {
      "id": "$.id",
      "preview": "$.thumb",
      "sample": "$.sample",
      "file": "$.file_url",
      "width": "$.width",
      "height": "$.height",
      "ext": "$.ext",
      "tags": "$.tags",
      "score": "$.score",
      "rating": "$.rating",
      "page_url": "$.page_url"
    }
  },
  "popular": [
    {
      "key": "week",
      "label": "周榜",
      "periods": ["week"],
      "request": {"path": "/api/popular", "query": {"page": "@page", "range": "@period"}}
    }
  ]
}
```

### 模板变量

`@tags`、`@page`、`@offset`、`@limit`、`@period`、`@rating`、`@sort`。

### 受限 JSONPath

支持：`$`、`$.a.b`、`$['a-b']`、`$.items[*]`、`$.items[0]`。
不支持递归 `$..`、过滤 `[?()]`、切片、函数。

### 限制

- 只支持 GET；POST / 签名 / Cookie 计算请写 `.py`。
- `fields.tags` 可以是空格或逗号分隔的字符串，也可以是字符串数组。
- 如果站点返回 HTML，请用 `.py` 适配器（JSON 规则不解析 HTML）。
- `popular[].request` 省略时复用 `search.request`。

## 三、Python 适配器

复制 `example_adapter.py.example` 为 `my_site.py`（去掉 `.example`），实现：

```python
class MySiteAdapter(SiteAdapter):
    id = "my-site"
    name = "My Site"
    base_url = "https://example.com"
    capabilities = Capabilities(...)
    override = False          # 与内置站点同名时设为 True 才覆盖

    def search(self, query): ...
    def popular(self, query): ...
    def detail(self, post): ...

def create_adapter(http, settings):
    return MySiteAdapter(http, settings)
```

适配器可调用 `self.http.get_json/get_text/get_bytes/download_to`，它们会自动继承系统代理、按站点限速并复用路由记忆。可参考：

- `jmdownloader/gallery/adapters/moebooru.py`
- `jmdownloader/gallery/adapters/gelbooru.py`（HTML + 详情标签）
- `jmdownloader/gallery/adapters/wallhaven.py`（API + HTML 兜底）

## 四、加载与排错

- 图库工具栏右侧的刷新图标 =「重载站点规则」；设置 → 图库设置 也有入口。
- 加载失败的规则不会影响其他站点，错误会以 Toast 提示，并在日志 `logs/app.log` 中记录文件名与原因。
- 规则 `id` 与内置站点重复时必须显式 `override: true`，否则跳过。
- 同名文件建议使用稳定的 `id`，因为它同时用于下载目录 `图库下载/<站点id>/`。
