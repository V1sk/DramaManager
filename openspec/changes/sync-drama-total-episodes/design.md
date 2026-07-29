## Context

`build_drama_payload()` currently同步剧元数据、付费配置和连载状态，但没有集数。业务服务器可以从自己已同步的 episodes 表临时统计，却无法在子集尚未同步完成或删除采用两阶段流程时准确知道 HLS 端当前的权威总数。

集记录的 `pending_delete` 状态表示运营已经发起删除，只是等待业务端确认后再物理删行。因此总集数必须在物理删除之前排除该状态。新增、删除或恢复待删集也会改变剧 payload，必须联动 drama 的 dirty 状态与 `updated_at`。

## Goals / Non-Goals

**Goals:**

- 在每次 `POST /sync/dramas` 中发送权威、非负的 `total_episodes`。
- 确保有效集数变化后 drama 一定进入 dirty，下一次剧同步携带新统计和新 `client_updated_at`。
- 覆盖新建集、待删集恢复、删除意图和直接物理删除的状态转换。

**Non-Goals:**

- 不新增 dramas 数据库列；总集数始终从 episodes 实时统计。
- 不把编码状态、ready 状态或已同步状态作为计数条件。
- 不改变单集同步载荷、集编号或客户端 URL 契约。

## Decisions

1. **字段名使用 `total_episodes`。** 与现有 `free_episodes` 命名一致，值为整数且必须大于等于零。

2. **统计所有未处于 `pending_delete` 的集记录。** pending / encoding / ready / failed 都代表仍存在的有效集；`pending_delete` 已经退出运营集合，即使物理行暂存也不应计入。相比只统计 ready，这个口径不会因临时转码失败而改变剧的总集数。

3. **实时 COUNT，不在 dramas 表冗余存储。** 每次剧 payload 构建执行一次按 slug 的索引查询，避免维护重复状态和迁移旧数据。单剧集数规模小，查询成本可忽略。

4. **只在有效数量实际变化时标记 drama dirty。** 新插入集、把 pending_delete 行恢复为 active、active 行进入 pending_delete、active 行被直接物理删除会改变统计；普通重传和 pending_delete 行的最终物理清理不会再次改变统计，因此不重复 dirty。

5. **业务服务器持久化该快照值。** 接收端在 upsert dramas 时写入 `total_episodes`，客户端读取剧摘要时直接使用该字段，不自行以已同步 episode 行数覆盖。

## Risks / Trade-offs

- **[业务端 parser 尚未接受新字段]** → 这是线协议变更，先部署接收端再部署 HLS；同步失败仍走现有 `sync_failed` 回显。
- **[业务端暂时只有部分 episode 行]** → `total_episodes` 是 HLS 权威声明，可以大于业务端当时的 episode 行数；剧同步成功后 worker 会继续补齐 dirty 集。
- **[直接只同步删除集，未同步 dirty drama]** → 业务端删除接口可自行维护行关系，但 HLS 仍保留 drama dirty，后续同步会最终收敛权威总数。

## Migration Plan

1. 业务服务器 dramas 表增加非负整数 `total_episodes`，并让 `/sync/dramas` parser 接收和持久化该字段。
2. 部署 HLS 更新；已有剧会在下一次 dirty/人工同步时补齐统计。
3. 无需 HLS 数据库迁移。回滚时业务端可保留该列但暂时停止更新。

## Open Questions

无。当前数据模型只能表达已创建集记录，因此“总集数量”采用未待删集记录数，而不是未来计划集数。
