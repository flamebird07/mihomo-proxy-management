"""Source1 nodes in memory: isolated GET probes, measured geo, scoped Feishu sync."""
import argparse
import concurrent.futures
import contextlib
import json
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import yaml
from extract_source1_readonly import EXPECTED_EXE, collect_all_nodes
from node_provider import collect as provider_collect, feishu as provider_feishu, schema
from node_provider.runner import DEFAULT_APP_TOKEN as DEFAULT_SHARED_APP_TOKEN
from source3_compatible import eligible_candidates

LABEL = '源1独立Mihomo'
APP_EXE = Path(EXPECTED_EXE).with_name('wmsxwd.exe')
APP_START_TIMEOUT = 75
TARGETS = {'grok': 'https://grok.com/', 'chatgpt': 'https://chatgpt.com/robots.txt',
           'openai': 'https://api.openai.com'}


class ConsoleLog:
    """Console-only logger: source1 keeps no local log or result files."""

    def info(self, message):
        print(message, flush=True)

    def warn(self, message):
        print(f'WARN {message}', file=sys.stderr, flush=True)

    def error(self, message):
        print(f'ERROR {message}', file=sys.stderr, flush=True)


def installed_pids(executable):
    script = ("$ErrorActionPreference='Stop'; Get-CimInstance Win32_Process "
              f"-Filter \"Name='{executable.name}'\" | "
              "Where-Object { $_.ExecutablePath -eq "
              f"'{executable}' }} | "
              "Select-Object -ExpandProperty ProcessId")
    completed = subprocess.run(
        ['powershell', '-NoProfile', '-Command', script],
        capture_output=True, text=True, timeout=30,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if completed.returncode:
        raise RuntimeError('source1_process_query_failed')
    return [int(line) for line in completed.stdout.split() if line.isdigit()]


def stop_started_app(process):
    # Limit the close to the instance this run started and its children.
    if process.poll() is not None:
        return
    command = ['taskkill.exe', '/PID', str(process.pid), '/T']
    options = {'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL,
               'creationflags': getattr(subprocess, 'CREATE_NO_WINDOW', 0), 'timeout': 12}
    subprocess.run(command, **options)
    try:
        process.wait(timeout=8)
    except subprocess.TimeoutExpired:
        if process.poll() is None:
            subprocess.run([*command, '/F'], **options)
        process.wait(timeout=8)


@contextlib.contextmanager
def app_core(pid, *, start_app):
    if pid is not None:
        yield pid
        return
    process = None
    try:
        cores = installed_pids(EXPECTED_EXE)
        if not cores and start_app:
            apps = installed_pids(APP_EXE)
            if len(apps) > 1:
                raise RuntimeError('source1_multiple_app_instances')
            if not apps:
                process = subprocess.Popen([str(APP_EXE)], cwd=APP_EXE.parent)
            deadline = time.monotonic() + APP_START_TIMEOUT
            while not cores and time.monotonic() < deadline:
                time.sleep(1)
                cores = installed_pids(EXPECTED_EXE)
        if len(cores) != 1:
            raise RuntimeError(f'source1_core_count={len(cores)}')
        yield cores[0]
    finally:
        if process is not None:
            stop_started_app(process)


def read_app_nodes(pid):
    # A new AtlasCore process can exist before the App has handed it its nodes.
    deadline = time.monotonic() + 45
    while (remaining := deadline - time.monotonic()) > 0:
        nodes = collect_all_nodes(pid, max_seconds=remaining).get('nodes')
        if nodes:
            return nodes
        time.sleep(min(2, max(0, deadline - time.monotonic())))
    raise RuntimeError('source1_zero_extracted_nodes')


def accepted(label, result):
    return result.get('exit') == 0 and (result.get('status') == 200 or
                                      label == 'openai' and result.get('status') == 421)


def latency_fields(grok, chatgpt, openai):
    values = [float(value) for value in (grok, chatgpt, openai)
              if value is not None and float(value) > 0]
    return {'存活': bool(values), '延迟ms': int(min(values)) if values else -1,
            'Grok延迟ms': int(float(grok)) if grok is not None and float(grok) > 0 else -1,
            '延迟口径': '成功目标最小GET请求耗时；Grok/GPT/OpenAI分别记录',
            '测速目标': '; '.join(TARGETS.values())}


def ensure_latency_fields(client, table, log, helpers):
    helpers['ensure_fields'](client, table,
        [('Grok延迟ms', helpers['FT_NUMBER'], helpers['NUMBER_PROPERTY']),
         ('延迟口径', helpers['FT_TEXT'], None)], log)


def probe(port, helpers):
    result = {}
    for label, url in TARGETS.items():
        command = ['curl.exe', '-q', '--silent', '--noproxy', '', '--proxy', f'socks5h://127.0.0.1:{port}',
                   '--max-time', '8', '-o', 'NUL', '-D', '-', '-w', '%{http_code} %{time_total}', url]
        try:
            p = subprocess.run(command, capture_output=True, text=True, timeout=10,
                               creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            lines = p.stdout.splitlines()
            parts = lines[-1].split() if lines else []
            raw = '\n'.join(lines[:-1]).lower()
            result[label] = {'exit': p.returncode, 'status': int(parts[0]) if parts else 0,
                             'ms': max(1, int(float(parts[1])*1000)) if len(parts)>1 else None,
                             'challenge': 'cf-mitigated: challenge' in raw}
        except (ValueError, subprocess.TimeoutExpired):
            result[label] = {'exit': -1, 'status': 0, 'ms': None}
    result['region'] = helpers['fetch_geo_via_ninja_socks'](port)
    result['completed'] = True
    return result


def measure(nodes, helpers, log):
    directory = Path(tempfile.mkdtemp(prefix='source1-feishu-'))
    held = []
    process = None
    executor = None
    try:
        # Reserve distinct loopback ports until the config is ready to launch.
        ports = []
        for _ in range(len(nodes)+1):
            sock = socket.socket(); sock.bind(('127.0.0.1', 0)); held.append(sock)
            ports.append(sock.getsockname()[1])
        controller = ports.pop()
        config = {'allow-lan': False, 'mode': 'rule', 'log-level': 'warning', 'ipv6': False,
                  'profile': {'store-selected': False, 'store-fake-ip': False},
                  'external-controller': f'127.0.0.1:{controller}', 'tun': {'enable': False},
                  'proxies': nodes, 'rules': ['MATCH,REJECT'],
                  'listeners': [{'name': f's1-{i}', 'type': 'mixed', 'listen': '127.0.0.1',
                                 'port': port, 'proxy': node['name']} for i,(node,port) in enumerate(zip(nodes,ports))]}
        # Standard Mihomo reads YAML from stdin with `-f -`; no config file on disk.
        document = yaml.safe_dump(config, allow_unicode=True).encode('utf-8')
        for sock in held:
            sock.close()
        held = []
        process = subprocess.Popen(['C:/mihomo/mihomo.exe', '-d', str(directory), '-f', '-'],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        try:
            with process.stdin as stream:
                stream.write(document)
        finally:
            process.stdin = None
        for _ in range(60):
            if process.poll() is not None:
                raise RuntimeError('source1_isolated_core_exited')
            try:
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                        f'http://127.0.0.1:{controller}/proxies', timeout=1) as response:
                    loaded = json.load(response)['proxies']
                if not all(n['name'] in loaded for n in nodes):
                    raise RuntimeError('source1_nodes_missing')
                break
            except OSError:
                time.sleep(.25)
        else:
            raise RuntimeError('source1_core_not_ready')
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=4)
        futures = {executor.submit(probe, port, helpers): n['name']
                   for n, port in zip(nodes, ports)}
        done, pending = concurrent.futures.wait(futures, timeout=250)
        results = {futures[f]: f.result() for f in done}
        for f in pending:
            f.cancel()
        log.info(f'source1 probes completed={len(done)} pending={len(pending)}')
        return results
    finally:
        if executor:
            executor.shutdown(wait=True, cancel_futures=True)
        for sock in held:
            sock.close()
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill(); process.wait()
        shutil.rmtree(directory, ignore_errors=True)


def replace_scope(client, table, records, *, table_key, log, upsert):
    """Write-discipline ruling: upsert only - no payload-driven deletes.  Old
    rows of this channel expire through the shared time windows; the readback
    below is a SUBSET check (every payload row present and correct), so rows
    still inside their window may linger alongside."""
    upsert(client, table, records, log, table_key=table_key)
    saved = [r['fields'] for r in client.list_records(table)
             if r.get('fields', {}).get('测速路径') == LABEL]
    for record in records:
        want = record['fields']
        expected_config = provider_feishu.node_config_key(want)
        matches = (item for item in saved if item.get('节点名') == want['节点名']
                   and (expected_config is None or provider_feishu.node_config_key(item) == expected_config))
        row = max(matches, key=lambda item: item.get('同步时间') or 0, default=None)
        if row is None:
            raise RuntimeError('source1_readback_names_mismatch')
        _verify_row(row, want)
    return saved


def _text(value):
    if isinstance(value, list):
        return ''.join(str(item.get('text', '')) if isinstance(item, dict) else str(item)
                       for item in value).strip()
    return str(value).strip() if value is not None else ''


def _decode_config(value):
    if isinstance(value, dict):
        return value
    text = _text(value)
    if not text:
        return None
    try:
        decoded = json.loads(text)
    except ValueError:
        return None
    return decoded if isinstance(decoded, dict) else None


def _verify_row(row, want):
    for key in ('同步时间', '实际地区', '存活', 'GPT可用', 'Grok可用', '地区组', '测速目标', '地区检测时间'):
        if key in want and row.get(key) != want[key]:
            raise RuntimeError('source1_readback_mismatch:' + key)
    if '连续通过轮数' in want and int(row.get('连续通过轮数', -1)) != want['连续通过轮数']:
        raise RuntimeError('source1_streak_readback_mismatch')
    if '节点配置JSON' in want:
        expected = provider_feishu.node_config_key(want)
        if expected is None or provider_feishu.node_config_key(row) != expected:
            raise RuntimeError('source1_config_readback_mismatch')
    for key in ('延迟ms', 'Grok延迟ms', 'chatgpt延迟ms', 'openai延迟ms'):
        if key in want and float(row.get(key, -1)) != float(want[key]):
            raise RuntimeError('source1_delay_readback_mismatch:' + key)


def _advance_streaks(nodes, previous_rows, delays):
    """Streak from previous 表2 rows; increment only when the full config matches."""
    previous = {}
    for row in previous_rows:
        name = _text(row.get('节点名'))
        config = _decode_config(row.get('节点配置JSON'))
        if not name or config is None:
            continue
        previous.setdefault(name, []).append((config, int(row.get('连续通过轮数') or 0)))
    streaks, passed = {}, {}
    for node in nodes:
        name = node['name']
        both_ok = bool(delays['chatgpt'].get(name)) and bool(delays['openai'].get(name))
        passed[name] = both_ok
        if not both_ok:
            streaks[name] = 0
            continue
        prior = 0
        for config, count in previous.get(name, []):
            if config == node:
                prior = max(prior, count)
        streaks[name] = prior + 1
    return streaks, passed


def _verify_candidates(region_saved, candidates):
    # Dropped candidates leave stale True rows to the tombstone; only missing candidates fail.
    saved_true = {r.get('节点名') for r in region_saved if r.get('GPT可用')}
    if not set(candidates) <= saved_true:
        raise RuntimeError('source1_candidates_readback_mismatch')


def validate_nodes(nodes):
    if not nodes:
        raise RuntimeError('source1_zero_extracted_nodes')
    names = [n['name'] for n in nodes]
    if len(set(names)) != len(names):
        raise RuntimeError('invalid_source1_export')
    if any(n.get('dialer-proxy') or n.get('server') in ('127.0.0.1','localhost','::1') for n in nodes):
        raise RuntimeError('source1_external_dependency')


def publish_shared_nodes(client, nodes, log):
    """Publish Windows source1 to the table consumed by the node pipeline."""
    validate_nodes(nodes)
    source_number = 1
    source = schema.SOURCE_BY_INDEX[source_number]
    stamp = provider_collect.now_ms()
    collected = [provider_collect.CollectedNode(node, source, source_number) for node in nodes]
    records = provider_collect.build_records(collected, stamp)
    for record in records:
        fields = record['fields']
        # The shared node_ops job owns probe results and existing freshness.
        record['fields'] = {key: fields[key] for key in schema.NODES_IDENTITY_FIELDS}

    table_id = provider_feishu.ensure_table(client, schema.NODES_TABLE, log.info)['table_id']
    provider_feishu.append_source_rows(client, table_id, source_number, records, log.info)

    expected = {provider_feishu.node_config_key(record['fields']) for record in records}
    fields = [row.get('fields') or {} for row in client.list_records(table_id)]
    shared = {provider_feishu.node_config_key(row) for row in fields
              if _text(row.get('来源')) == source and _text(row.get('节点名'))}
    verified = len(expected & shared)
    if verified != len(expected):
        raise RuntimeError(f'source1_shared_readback_mismatch expected={len(expected)} verified={verified}')
    log.info(f'source1 shared table readback verified nodes={verified}')


def sync(client, node_table, region_table, log, helpers, nodes, *, shared_client=None):
    """All nodes in memory: probe, then scoped upsert to 表2/表3. No local data files."""
    if not node_table or not region_table:
        raise RuntimeError('missing_table_id')
    validate_nodes(nodes)
    names = [n['name'] for n in nodes]
    by_name = {n['name']: n for n in nodes}
    results = measure(nodes, helpers, log)
    stamp = int(time.time()*1000)
    delays = {label: {n: results[n][label]['ms'] if accepted(label, results[n][label]) else None
                     for n in results} for label in TARGETS}
    regions = {n: results.get(n, {}).get('region', '未知') for n in names}
    classifier = lambda area: helpers['group_from_actual_area'](area, include_japan=True)
    pool = [(n,'飞兔') for n in nodes]
    records = helpers['build_node_records'](pool, delays['grok'], TARGETS['grok'], stamp,
                                          regions, delays['chatgpt'], delays['openai'])
    for record in records:
        row = record['fields']; name = row['节点名']; tests = results.get(name, {})
        row['测速路径'] = LABEL
        row.update(latency_fields(delays['grok'].get(name), delays['chatgpt'].get(name), delays['openai'].get(name)))
        row['Grok可用'] = bool(delays['grok'].get(name))
        row['检测说明'] = ('未完成：本轮预算限制' if not tests else
            f"GET Grok={tests['grok']['status']}; ChatGPT={tests['chatgpt']['status']}; OpenAI={tests['openai']['status']}"
            + ('；Grok验证页' if tests['grok'].get('challenge') else ''))
        if regions[name] != '未知':
            row['地区检测时间'] = stamp
        if row['存活']:
            # Tombstone clock refreshes only for a row measured alive this round.
            row['同步时间'] = stamp
        else:
            # Freshly failed: keep the previous last-valid timestamp untouched.
            row.pop('同步时间', None)
        # Full node config only when at least one target was accepted this round.
        if any(delays[label].get(name) for label in TARGETS):
            row['节点配置JSON'] = json.dumps(by_name[name], ensure_ascii=False, sort_keys=True)
    valid_records = [record for record in records if record['fields']['存活']]
    if not valid_records:
        raise RuntimeError('source1_no_valid_nodes')
    hold = helpers.get('hold_writer_lock') if helpers else None
    lock_ctx = hold(log) if callable(hold) else contextlib.nullcontext()
    with lock_ctx:
        # Previous matching 表2 rows, read in memory under the writer lock.
        previous_rows = [row.get('fields') or {} for row in client.list_records(node_table)
                         if row.get('fields', {}).get('测速路径') == LABEL]
        streaks, passed = _advance_streaks(nodes, previous_rows, delays)
        for record in records:
            record['fields']['连续通过轮数'] = streaks.get(record['fields']['节点名'], 0)
        helpers['ensure_fields'](client, node_table,
            [('Grok可用', helpers['FT_CHECKBOX'], None), ('检测说明', helpers['FT_TEXT'], None),
             ('节点配置JSON', helpers['FT_TEXT'], None),
             ('连续通过轮数', helpers['FT_NUMBER'], helpers['NUMBER_PROPERTY'])], log)
        ensure_latency_fields(client, node_table, log, helpers)
        replace_scope(client, node_table, valid_records,
                               table_key='nodes', log=log,
                               upsert=helpers['upsert_records'])
        helpers['ensure_fields'](client, region_table,
            [('测速路径', helpers['FT_TEXT'], None), ('地区组', helpers['FT_SINGLE_SELECT'],
             {'options': [{'name': n} for n in ('美国','新加坡','日本')]})], log)
        candidates = eligible_candidates(names, regions, passed, streaks,
                                         delays['chatgpt'], classifier, 2)
        region_records = helpers['build_region_records'](pool, delays['chatgpt'], {}, stamp, regions, passed, streaks, include_japan=True)
        for record in region_records:
            record['fields']['测速路径'] = LABEL
            record['fields']['代理组'] = '源1独立GPT候选'
        region_saved = replace_scope(client, region_table,
                                     [record for record in region_records if record['fields'].get('GPT可用')],
                                     table_key='gpt_regions', log=log,
                                     upsert=helpers['upsert_records'])
        _verify_candidates(region_saved, candidates)
    if shared_client is not None:
        publish_shared_nodes(shared_client, [by_name[record['fields']['节点名']]
                                             for record in valid_records], log)
    # Counts cover only the current payload, never lingering rows from other rounds.
    report = {'path': LABEL, 'nodes': len(records), 'probed': len(results),
              'alive': len(valid_records),
              'grok': sum(bool(r['fields']['Grok可用']) for r in records),
              'regions': sum(r['fields']['实际地区']!='未知' for r in records),
              'chatgpt': sum(bool(v) for v in delays['chatgpt'].values()), 'openai': sum(bool(v) for v in delays['openai'].values()),
              'candidates': candidates, 'candidate_regions': {n:classifier(regions[n]) for n in candidates},
              'sync_ms':stamp, 'readback_verified':True}
    log.info('source1 independent readback ' + json.dumps(report, ensure_ascii=False))
    return report


if __name__ == '__main__':
    import runpy
    h = runpy.run_path(str(Path(__file__).with_name('sync-feishu-bitable.py')))
    defaults = h['parse_args']([])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pid', type=int,
                        help='source1 AtlasCore PID; auto-discovered via CIM when omitted')
    parser.add_argument('--start-app', action='store_true',
                        help='launch wmsxwd when absent and close the instance launched by this run')
    parser.add_argument('--env-file', default=defaults.env_file)
    parser.add_argument('--app-token', default=defaults.app_token)
    parser.add_argument('--state-file', default=defaults.state_file)
    args = parser.parse_args()
    log = ConsoleLog()
    # Shared writer mutex is hold_writer_lock inside sync(), which uses
    # writer_mutex_name() / SYNC_MUTEX_NAME. Probes run unlocked.
    env = h['read_env_file'](args.env_file)
    app_id = (env.get('FEISHU_APP_ID') or '').strip()
    app_secret = (env.get('FEISHU_APP_SECRET') or '').strip()
    if not app_id or not app_secret:
        raise SystemExit('credentials_missing: FEISHU_APP_ID/FEISHU_APP_SECRET not set in --env-file')
    app_token = h['resolve_app_token'](args.app_token, env)
    if not app_token:
        raise SystemExit('app_token_missing: FEISHU_BITABLE_APP_TOKEN (--app-token > env > --env-file)')
    shared_app_token = args.app_token or DEFAULT_SHARED_APP_TOKEN
    shared_client = provider_feishu.FeishuClient(app_id, app_secret, shared_app_token)
    client = h['FeishuClient'](app_id, app_secret, app_token, log)
    tables = h['load_state'](args.state_file).get('tables') or {}
    with app_core(args.pid, start_app=args.start_app) as pid:
        nodes = read_app_nodes(pid)
        sync(client, (tables.get('nodes') or {}).get('table_id'),
             (tables.get('gpt_regions') or {}).get('table_id'), log, h, nodes,
             shared_client=shared_client)
