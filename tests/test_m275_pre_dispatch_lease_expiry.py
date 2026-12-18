import ast
from pathlib import Path


def test_pre_dispatch_finalization_checks_lease_expiry():
    path = Path(__file__).parents[1] / 'core/orchestrator/workers.py'
    source = path.read_text(encoding='utf-8-sig')
    tree = ast.parse(source)
    coordinator = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == 'WorkerCoordinator'
    )
    method = next(
        node for node in coordinator.body
        if isinstance(node, ast.FunctionDef)
        and node.name == 'fail_pre_dispatch_execution'
    )
    segment = ast.get_source_segment(source, method)
    assert (
        'SELECT worker_id, lease_token, expires_at > CURRENT_TIMESTAMP, '
        'CURRENT_TIMESTAMP' in segment
    )
    assert 'not lease_row[2]' in segment
    assert 'now = lease_row[3]' in segment
    assert 'FOR UPDATE' in segment
