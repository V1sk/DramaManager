## Why

当前运营分类只能按整部剧进行编排，无法挑选真正有吸引力的单集作为客户端高光入口。运营人员需要从不同剧中组合一个有序的精选集列表，并通过现有的运营分类同步动作一次发布。

## What Changes

- 在运营分类页面增加“精选”列表，视觉与排序交互沿用现有运营分类模块。
- 新增可展开剧集的选择弹窗，允许跨剧选择特定集、去重并保存为有序列表。
- 持久化精选集顺序；删除剧或集时自动移除失效条目，并将运营快照标记为待同步。
- **BREAKING** 扩展“同步运营分类”快照，将精选集与四个现有按剧分类一并提交业务服务器；业务服务器的该端点需同步升级。
- 保持现有四个运营分类、剧内容同步状态和 SDK 的 host-relative URL 契约不变。

## Capabilities

### New Capabilities

- `featured-episode-curation`: 定义跨剧精选集的有序存储、管理 API、运营页面选择与排序行为。

### Modified Capabilities

- `featured-category-curation`: 运营分类页面和脏状态扩展为同时管理四个按剧分类与一个精选集列表。
- `business-server-sync`: 运营分类专用同步快照新增有序精选集引用，并继续由同一个同步按钮原子发布。

## Impact

- 数据库新增精选集排序关系及兼容迁移。
- `app/db.py`、`app/routers/admin.py`、`app/templates/featured_categories.html`、`app/sync.py` 和相关前端样式/脚本会调整。
- `PUT /sync/featured-categories` 的请求体将新增 `featured_episodes` 字段，业务服务器需同步支持该字段。
- 将新增数据库、管理页面/API 与同步载荷测试，不引入第三方依赖。
