import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parents[1]/'scripts'))
import pytest
import source1_independent as s1
from node_ops.runner import entries_from_rows
from node_ops.feishu import upsert_node_rows


def test_auto_launch_closes_only_the_app_started_by_the_run(monkeypatch):
    process = object()
    replies = iter(([], [], [17]))
    monkeypatch.setattr(s1, 'installed_pids', lambda executable: next(replies))
    monkeypatch.setattr(s1.time, 'sleep', lambda seconds: None)
    monkeypatch.setattr(s1.subprocess, 'Popen', lambda *args, **kwargs: process)
    stopped = []
    monkeypatch.setattr(s1, 'stop_started_app', stopped.append)
    with s1.app_core(None, start_app=True) as pid:
        assert pid == 17
        assert stopped == []
    assert stopped == [process]


def test_existing_app_is_not_closed(monkeypatch):
    monkeypatch.setattr(s1, 'installed_pids', lambda executable: [17])
    monkeypatch.setattr(s1, 'stop_started_app', lambda process: pytest.fail('existing process closed'))
    with s1.app_core(None, start_app=True) as pid:
        assert pid == 17


def test_new_core_can_take_time_to_load_its_nodes(monkeypatch):
    replies = iter(({'exported': 0}, {'nodes': [{'name': 'ready'}]}))
    monkeypatch.setattr(s1, 'collect_all_nodes', lambda pid, max_seconds: next(replies))
    monkeypatch.setattr(s1.time, 'sleep', lambda seconds: None)
    assert s1.read_app_nodes(17) == [{'name': 'ready'}]


def test_status_not_delay_controls_success():
    assert not s1.accepted('grok', {'exit':0, 'status':403, 'ms':500})
    assert s1.accepted('chatgpt', {'exit':0, 'status':200, 'ms':500})
    assert not s1.accepted('chatgpt', {'exit':0, 'status':421})
    assert s1.accepted('openai', {'exit':0, 'status':421})
    assert not s1.accepted('grok', {'exit':28, 'status':200})


def test_live_gpt_with_blocked_grok_has_valid_general_delay():
    fields=s1.latency_fields(None, 750, 1006)
    assert fields['存活'] is True
    assert fields['延迟ms']==750
    assert fields['Grok延迟ms']==-1


def test_all_failed_and_numeric_strings():
    fields=s1.latency_fields('-1', None, '-1')
    assert fields['存活'] is False and fields['延迟ms']==-1
    assert s1.latency_fields('900', '700', '800')['延迟ms']==700


def test_scoped_upsert_never_deletes_any_channel():
    """Write-discipline ruling: the channel writer upserts only.  Other
    channels AND its own old rows survive the write; only the shared time
    windows ever delete."""
    class Client:
        def __init__(self):
            self.rows = [{'record_id':'other', 'fields':{'节点名':'same','测速路径':'源3独立兼容内核'}},
                         {'record_id':'old', 'fields':{'节点名':'same','测速路径':s1.LABEL}}]
        def list_records(self, table):
            return self.rows[:]
    c = Client()
    upserts = []
    def fake_upsert(client, table, records, log, *, table_key):
        upserts.append((table, table_key, records))
        c.rows += [{'record_id': f'new{i}', **r} for i, r in enumerate(records)]
        return {'created': len(records), 'updated': 0, 'deleted': 0}
    class Log:
        def info(self, _m): pass
        def warn(self, _m): pass
        def error(self, _m): pass
    result = s1.replace_scope(
        c, 'table',
        [{'fields': {'节点名': 'new', '测速路径': s1.LABEL, '存活': True, '同步时间': 123}}],
        table_key='nodes', log=Log(), upsert=fake_upsert)
    assert upserts and upserts[0][1] == 'nodes'
    assert any(r['record_id'] == 'other' for r in c.rows), "other channel kept"
    assert any(r['record_id'] == 'old' for r in c.rows), "own old row kept (no delete)"
    assert any(r['fields'].get('节点名') == 'new' for r in c.rows)
    assert any(r.get('节点名') == 'new' for r in result)


def test_candidates_readback_tolerates_lingering_true_rows():
    saved = [{'节点名': 'cand', 'GPT可用': True},
             {'节点名': 'dropped', 'GPT可用': True}]
    s1._verify_candidates(saved, ['cand'])


def test_candidates_readback_fails_when_candidate_row_missing():
    saved = [{'节点名': 'other', 'GPT可用': True},
             {'节点名': 'cand', 'GPT可用': False}]
    with pytest.raises(RuntimeError, match='source1_candidates_readback_mismatch'):
        s1._verify_candidates(saved, ['cand'])


def test_config_readback_rejects_same_name_with_old_config():
    current = {'节点配置JSON': '{"name":"client","server":"current.invalid"}'}
    s1._verify_row({'节点配置JSON': [{'text': current['节点配置JSON']}]}, current)
    with pytest.raises(RuntimeError, match='source1_config_readback_mismatch'):
        s1._verify_row({'节点配置JSON': '{"name":"client","server":"old.invalid"}'}, current)


def test_streak_is_carried_over_only_for_the_same_current_config():
    node = {'name': 'client', 'server': 'current.invalid'}
    delays = {'chatgpt': {'client': 10}, 'openai': {'client': 20}}
    previous = [{'节点名': 'client', '节点配置JSON': node, '连续通过轮数': 2}]
    assert s1._advance_streaks([node], previous, delays) == ({'client': 3}, {'client': True})
    changed = {**node, 'server': 'changed.invalid'}
    assert s1._advance_streaks([changed], previous, delays) == ({'client': 1}, {'client': True})
    delays['openai'] = {}
    assert s1._advance_streaks([node], previous, delays) == ({'client': 0}, {'client': False})


def test_windows_source1_nodes_are_readable_by_shared_pipeline(monkeypatch):
    class SharedTable:
        def __init__(self):
            self.rows = [
                {'record_id': 'existing', 'fields': {
                    '节点名': 'existing', '来源': '飞兔', '源编号': 1,
                    '节点配置JSON': '{"name":"existing","server":"old.invalid"}',
                    '同步时间': 99, '延迟ms': 20, '存活': True,
                }},
                {'record_id': 'other', 'fields': {'节点名': 'existing', '来源': 'CoffeeCloud'}},
            ]

        def list_records(self, table_id):
            assert table_id == 'shared'
            return [
                {**row, 'fields': {key: str(value) if key == '源编号' else value
                                   for key, value in row['fields'].items()}}
                for row in self.rows
            ]

        def batch_create(self, table_id, records):
            assert table_id == 'shared'
            ids = [f'new-{len(self.rows) + i}' for i in range(len(records))]
            self.rows.extend({'record_id': rid, **record} for rid, record in zip(ids, records))
            return ids

        def update_record(self, table_id, record_id, fields):
            assert table_id == 'shared'
            assert record_id == 'existing'
            self.rows[0]['fields'].update(fields)

    def ensure_table(client, spec, log):
        assert spec['name'] == '节点测速总表'
        return {'table_id': 'shared'}

    monkeypatch.setattr(s1.provider_feishu, 'ensure_table', ensure_table)
    client = SharedTable()
    nodes = [{'name': name, 'type': 'ss', 'server': f'{name}.invalid'}
             for name in ('existing', 'new')]
    log = s1.ConsoleLog()
    s1.publish_shared_nodes(client, nodes, log)
    s1.publish_shared_nodes(client, nodes, log)
    entries, skipped = entries_from_rows(client.rows, log)
    assert skipped == 1
    assert {entry.name: entry.config for entry in entries} == {
        'existing': {'name': 'existing', 'server': 'old.invalid'},
        'existing [2]': {**nodes[0], 'name': 'existing [2]'},
        'new': nodes[1],
    }
    assert all(entry.source_number == 1 for entry in entries)
    assert client.rows[0]['fields']['同步时间'] == 99
    assert client.rows[0]['fields']['延迟ms'] == 20
    assert client.rows[0]['fields']['存活'] is True
    assert client.rows[1]['fields']['来源'] == 'CoffeeCloud'

    # A measurement update can advance only the measurement fields.
    upsert_node_rows(client, 'shared', [{'fields': {
        '节点名': 'existing', '来源': '飞兔', '源编号': 1,
        '节点配置JSON': '{"name":"existing","server":"stale.invalid"}',
        '延迟ms': 30,
    }}, {'fields': {
        '节点名': 'expired', '来源': '飞兔', '存活': True,
    }}], 100, log.info)
    entries, _ = entries_from_rows(client.rows, log)
    assert entries[0].config['server'] == 'old.invalid'
    assert client.rows[0]['fields']['延迟ms'] == 20
    assert len(client.rows) == 4

    monkeypatch.setattr(client, 'list_records', lambda _: client.rows[:3])
    with pytest.raises(RuntimeError, match='source1_shared_readback_mismatch expected=2 verified=1'):
        s1.publish_shared_nodes(client, nodes, log)
