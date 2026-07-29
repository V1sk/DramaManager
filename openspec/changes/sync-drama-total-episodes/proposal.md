## Why

业务服务器收到 `POST /sync/dramas` 时只有付费策略和连载状态，无法知道一部剧当前共有多少有效集，导致客户端剧信息需要额外推导或显示不完整。HLS 管理服务器已经持有权威的集记录，应在剧同步载荷中直接提供统计值。

## What Changes

- **BREAKING** 在 `POST /sync/dramas` 请求体新增必填整数 `total_episodes`。
- 将 `total_episodes` 定义为该剧所有未处于 `pending_delete` 状态的集记录数量。
- 新增集、恢复待删集或发起删集时同步更新 drama 的 dirty 状态和 `updated_at`，确保统计变化会触发剧同步。
- 更新业务服务器同步文档、OpenSpec 线协议和自动化测试。

## Capabilities

### New Capabilities

无。

### Modified Capabilities

- `business-server-sync`: 剧同步载荷增加总集数，并将会改变总集数的集新增/删除动作纳入 drama dirty 规则。

## Impact

- `app/db.py` 增加有效集数统计，并在集数变化时联动 drama dirty 状态。
- `app/sync.py::build_drama_payload` 增加 `total_episodes`。
- 业务服务器的 `/sync/dramas` parser 和 dramas 持久化字段需要同步升级。
- `docs/business-server-sync-api.md`、`docs/business-server-integration.md` 及相关测试需要更新。
