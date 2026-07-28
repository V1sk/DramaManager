## Context

运营分类页面目前管理四个按剧编排的固定分类，关系存于 `drama_featured_categories`，并通过 `featured_category_sync_state` 维护一份独立于剧内容的待发布状态。页面已有选择弹窗、直接移除、指针拖拽和键盘排序；`POST /admin/featured-categories/sync` 会把完整有序快照同步到业务服务器。

精选集与现有分类的主要差异是成员身份由单个剧 slug 变为 `(drama_slug, ep_number)`，选择器也必须从剧层级展开到集层级。该列表仍属于运营快照，不能借用单集内容的 `sync_status`。

## Goals / Non-Goals

**Goals:**

- 提供一个跨剧、去重、有序的精选集列表，并只允许选择当前可播放的 `ready` 集。
- 复用现有运营页面的卡片、移除、拖拽与键盘排序体验。
- 对保存、失效引用清理和同步脏状态提供事务性保证。
- 由现有“同步运营分类”按钮一次提交四个按剧分类和精选集列表。

**Non-Goals:**

- 不改变单集内容上传、转码或独立同步流程，也不自动同步尚未发布的剧/集内容。
- 不增加多个精选列表、定时发布、AB 实验、分页或单集自定义运营文案。
- 不修改 SDK 的 `/videos/...`、`/drm/...` host-relative URL 契约。

## Decisions

1. **使用独立的 `featured_episodes` 关系表。** 每行保存 `drama_slug`、`ep_number`、连续的 `sort_order` 和 `updated_at`，以 `(drama_slug, ep_number)` 去重，并通过复合外键引用 `episodes(drama_slug, ep_number) ON DELETE CASCADE`。相比在现有按剧分类表中引入可空集号，这能保持两类成员约束清晰，并让集删除自动清理引用。

2. **精选集与四个分类共享运营快照脏状态。** 任一列表发生有效变化，或被精选集引用的剧集进入删除流程，均更新 `featured_category_sync_state`。无效重复保存不改变 clean 状态；只有完整快照同步成功才清除 dirty。这样按钮语义仍是“所有运营编排是否已发布”。

3. **管理 API 使用显式复合引用。** `PUT /admin/featured-episodes` 接收 `{"episodes":[{"drama_slug": str,"ep_number": int}]}` 并原子替换。后端先规范化、去重并验证所有引用存在、为 `ready` 且不在 `pending_delete`，随后一次事务重写顺序。与传 `episode_id` 相比，复合字段与现有路由/同步协议一致，也不会依赖字符串拆分。

4. **选择数据按剧分组、服务端一次提供。** 运营页和 JSON 读接口返回可选剧及其 ready 集；弹窗在浏览器内完成搜索、展开和勾选。现阶段数据规模适合一次加载，避免为选择器引入分页状态和额外请求。已选顺序保存时保持不变，新选条目按剧列表及集号顺序追加。

5. **同步协议在现有端点增加 `featured_episodes`。** `build_featured_categories_payload()` 继续输出 `categories`，并新增有序对象数组 `featured_episodes`。业务服务器必须先验证所有剧和集均已存在，再在同一事务中替换五份集合；任何缺失引用都拒绝整个快照。

6. **删除意图立即移除精选引用。** 对已同步集的删除是两阶段流程，物理行可能暂留为 `pending_delete`。因此设置该状态时就删除精选关系并标脏；从未同步集的物理删除和 worker 的最终物理删除也做防御性检查。这样运营快照不会继续发布待删集。

## Risks / Trade-offs

- **[业务服务器尚未支持新字段会拒绝同步]** → 将协议变更明确标为需要 HLS 与业务端同步发布；失败时本地 dirty 状态保留，运营可重试。
- **[剧集很多时一次性选择数据变大]** → 当前以简单可靠为先，仅投影选择器需要的字段；未来达到规模阈值后可增量分页，不影响存储或同步协议。
- **[运营先同步精选、但所选内容尚未同步到业务端]** → 只允许选择本地 ready 集；业务端仍校验引用并原子返回 409，本地不清除 dirty，提示运营先同步内容。
- **[级联删除后 sort_order 出现空洞]** → 读取始终按 `sort_order` 排序；下一次替换会重写连续序号，空洞不影响展示或同步顺序。

## Migration Plan

1. 服务启动时通过 `CREATE TABLE IF NOT EXISTS` 增加空的 `featured_episodes` 表和唯一顺序索引，不改动现有四类数据。
2. 先部署支持新字段的业务服务器，再部署 HLS 管理端；空精选列表会作为 `featured_episodes: []` 发布。
3. 回滚 HLS 代码不会损坏旧分类数据，但旧业务服务器不认识新字段，因此协议两端应同批回滚。

## Open Questions

无。当前需求按一个全局精选集列表、仅选择 ready 集、复用现有同步动作实现。
