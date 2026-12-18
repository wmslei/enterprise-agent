"""Contract tests for the acceptance checklist in docs/00 §9.

These run against the three live services (tests/harness.py) over real HTTP,
verifying the cross-service contract at the wire level. Items that are pure
intra-service behavior are already automated at the app level; the mapping:

- 绑定: state 一次性/过期 410、cookie nonce 不匹配、第二账号 409、绑定失败
  无 vault 残留 -> tests/connection/test_binding_flow.py,
  tests/agent_core/test_identity.py (本目录另含 callback 缺 cookie 的 wire 用例)
- 消息与渠道无关性: push 默认单渠道 / must_deliver、旧 seq 忽略、更新降级
  -> tests/connection/test_router.py (本目录另含核心/common 无渠道字段的静态检查)
- 可靠性: webhook 运行期间快速 202、发送方退避重试/死信
  -> tests/agent_core/test_webhooks.py, tests/agent_core/test_lifecycle_outbox_audit.py,
  tests/connection/test_core_outbox.py
- action.invoked 点击者不一致 -> tests/agent_core/test_pending.py
"""
import pytest

from tests.harness import ThreeServices


@pytest.fixture()
def services(tmp_path):
    """Fresh agent_core + mock_internal + connection on ephemeral ports, seeded."""
    with ThreeServices(str(tmp_path)) as s:
        yield s