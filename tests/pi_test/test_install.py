"""Public installer behavior with controlled external npm packages."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from agentloom.runtimes.pi.install import install_pi
from agentloom.runtimes.pi.metadata import SDK_VERSION
from click.testing import CliRunner


@pytest.fixture
def installation(tmp_path, monkeypatch):
    from agentloom.runtimes.pi import install

    source = Path(install.__file__).parent
    bridge = tmp_path / "pi/bridge"
    bridge.mkdir(parents=True)
    sources = [source / "bridge" / name for name in ("package.json", "package-lock.json", "tsconfig.json")]
    sources.extend((source / "bridge").glob("*.ts"))
    for path in sources:
        shutil.copyfile(path, bridge / path.name)
    for schema in source.glob("bridge-v*.schema.json"):
        shutil.copyfile(schema, bridge.parent / schema.name)
    binary = tmp_path / "bin"
    binary.mkdir()
    log = tmp_path / "npm-calls.jsonl"
    tsc_log = tmp_path / "tsc-calls.jsonl"
    # The same launcher must support both direct and proxy-enabled test cases.
    # Otherwise find_node can bypass it when a case enables environment proxies.
    from agentloom.runtimes.pi.environment import build_pi_subprocess_env

    node_env = build_pi_subprocess_env()
    node_env["NODE_USE_ENV_PROXY"] = "1"
    node = install.find_node(node_env)
    launcher = binary / "node"
    launcher.write_text(f'''#!{sys.executable}
import json,os,sys
from pathlib import Path
if os.environ.get('TEST_PI_ENV_LOG'):
 with Path(os.environ['TEST_PI_ENV_LOG']).open('a') as f:
  f.write(json.dumps({{'command':['node',*sys.argv[1:]],'env':{{k:v for k,v in os.environ.items() if k.startswith(('PI_','NODE_'))}}}})+'\\n')
os.execv({node!r}, [{node!r}, *sys.argv[1:]])
''')
    launcher.chmod(0o755)
    tsc_script = r"""
const fs = require('node:fs');
fs.appendFileSync(process.env.TEST_TSC_CALLS, JSON.stringify(process.argv.slice(2)) + '\n');
fs.mkdirSync('dist', {recursive: true});
const sources = fs.readdirSync('.').filter(path => path.endsWith('.ts'));
for (const source of sources) {
  fs.writeFileSync('dist/' + source.replace(/\.ts$/, '.js'), 'export const fixture=true;');
}
const sourceText = sources.map(source => fs.readFileSync(source, 'utf8')).join('\n');
const mismatch = sourceText.includes('TEST_HANDSHAKE_SDK_MISMATCH');
const missingNewline = sourceText.includes('TEST_HANDSHAKE_MISSING_NEWLINE');
const oversized = sourceText.includes('TEST_HANDSHAKE_OVERSIZED');
const sdkVersion = mismatch ? '0.0.0' : require('@earendil-works/pi-coding-agent/package.json').version;
fs.writeFileSync('dist/index.js', `import {createInterface} from 'node:readline';
import {realpathSync} from 'node:fs';
const input=createInterface({input:process.stdin,crlfDelay:Infinity});
input.on('line',line=>{
 if(process.env.TEST_HANDSHAKE_FAIL) process.exit(4);
 const privateDir=realpathSync(process.argv[2]);
 if(realpathSync(process.cwd())!==privateDir ||
    realpathSync(process.env.HOME)!==privateDir ||
    realpathSync(process.env.XDG_CONFIG_HOME)!==privateDir ||
    realpathSync(process.env.TMPDIR)!==privateDir) process.exit(5);
 const frame=JSON.parse(line);
 const payload={method:'handshake',runtime_id:'pi',protocol_version:2,bridge_version:1,sdk_version:'${sdkVersion}',node_version:process.versions.node,native_tool_contract:1,capabilities:{structured_tools:true,parallel_tools:true,checkpoint_resume:true,subagents:true,goal:true,stop_hooks:true,structured_output:true}};
 const response=JSON.stringify({version:2,kind:'response',instance_id:frame.instance_id,run_id:null,request_id:frame.request_id,payload,error:null});
 process.stdout.write(response+(${oversized} ? ' '.repeat(8*1024*1024) : '')+(${missingNewline} ? '' : '\\n'));
});
`);
"""
    npm = binary / "npm"
    npm.write_text(f'''#!{sys.executable}
import json,os,sys
from pathlib import Path
root=Path.cwd()
if os.environ.get('TEST_PI_ENV_LOG'):
 with Path(os.environ['TEST_PI_ENV_LOG']).open('a') as f:
  f.write(json.dumps({{'command':['npm',*sys.argv[1:]],'env':{{k:v for k,v in os.environ.items() if k.startswith(('PI_','NODE_'))}}}})+'\\n')
with Path(os.environ['TEST_NPM_CALLS']).open('a') as f:f.write(json.dumps(sys.argv[1:])+'\\n')
if os.environ.get('TEST_NPM_FAIL'):
 print('PRIVATE-REGISTRY-CREDENTIAL');sys.exit(3)
dependencies=json.loads((root/'package.json').read_text())['dependencies']
sdk=root/'node_modules/@earendil-works/pi-coding-agent';sdk.mkdir(parents=True,exist_ok=True)
(sdk/'package.json').write_text(json.dumps({{'version':dependencies['@earendil-works/pi-coding-agent'],'type':'module','main':'index.js'}}))
(sdk/'index.js').write_text('export const fixture = true;')
ai=root/'node_modules/@earendil-works/pi-ai';ai.mkdir(parents=True,exist_ok=True)
(ai/'package.json').write_text(json.dumps({{'version':dependencies['@earendil-works/pi-ai'],'type':'module','main':'index.js'}}))
tsc=root/'node_modules/typescript/bin/tsc';tsc.parent.mkdir(parents=True,exist_ok=True)
tsc.write_text({tsc_script!r})
''')
    npm.chmod(0o755)
    monkeypatch.setenv("PATH", str(binary) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("TEST_NPM_CALLS", str(log))
    monkeypatch.setenv("TEST_TSC_CALLS", str(tsc_log))
    return bridge, tmp_path / "runtime", log, tsc_log


def source_bridge(installation):
    return installation[0]


def runtime_root(installation):
    return installation[1]


def npm_log(installation):
    return installation[2]


def tsc_log(installation):
    return installation[3]


def installed_bridge(installation):
    return runtime_root(installation) / "bridge"


def calls(installation):
    path = npm_log(installation)
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def tsc_calls(installation):
    path = tsc_log(installation)
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@pytest.mark.parametrize("proxy_value,ca_value", [
    (None, None), ("0", ""), ("1", "/etc/ssl/certs/ca-certificates.crt"),
])
def test_install_build_handshake_and_readiness_share_environment_policy(
    installation, monkeypatch, proxy_value, ca_value,
):
    from agentloom.runtimes.pi.install import installed_pi_entry, pi_runtime_status

    log = source_bridge(installation).parent / "env-calls.jsonl"
    monkeypatch.setenv("TEST_PI_ENV_LOG", str(log))
    expected = {}
    if proxy_value is None and any(os.environ.get(name) for name in
                                  ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy")):
        expected["NODE_USE_ENV_PROXY"] = "1"
    for name, value in (("NODE_USE_ENV_PROXY", proxy_value), ("NODE_EXTRA_CA_CERTS", ca_value)):
        monkeypatch.delenv(name, raising=False)
        if value is not None:
            monkeypatch.setenv(name, value)
            expected[name] = value
    for name, value in (("NODE_OPTIONS", "--max-old-space-size=256"),
                        ("NODE_PATH", "/ignored/node/path"),
                        ("NODE_TLS_REJECT_UNAUTHORIZED", "0"),
                        ("PI_CODING_AGENT_DIR", "/ignored/pi/dir"),
                        ("PI_TEST_SETTING", "must-be-removed")):
        monkeypatch.setenv(name, value)

    entry = install_pi(source_bridge(installation), runtime_root(installation))
    assert installed_pi_entry(runtime_root(installation), source_bridge=source_bridge(installation)) == entry
    assert pi_runtime_status(runtime_root(installation), source_bridge=source_bridge(installation))["state"] == "ready"
    records = [json.loads(line) for line in log.read_text().splitlines()]
    assert records and all(record["env"] == expected for record in records)
    commands = [record["command"] for record in records]
    assert any(command[:2] == ["npm", "ci"] for command in commands)
    assert any(any(arg.endswith("typescript/bin/tsc") for arg in command) for command in commands)
    assert any("--input-type=module" in command for command in commands)
    assert any(any(arg.endswith("dist/index.js") for arg in command) for command in commands)
    assert sum(command[1:3] == ["-p", "process.versions.modules"] for command in commands) >= 3


def assert_installed_entry_handshakes(entry: Path) -> None:
    request = {
        "version": 2,
        "kind": "request",
        "instance_id": "installed-runtime-probe",
        "run_id": None,
        "request_id": "host:installed-runtime-probe",
        "payload": {
            "method": "handshake",
            "protocol_version": 2,
            "bridge_version": 1,
            "native_tool_contract": 1,
        },
    }
    with tempfile.TemporaryDirectory() as private_dir:
        env = os.environ.copy()
        env.update(
            HOME=private_dir,
            XDG_CONFIG_HOME=private_dir,
            TMPDIR=private_dir,
        )
        result = subprocess.run(
            ["node", str(entry), private_dir],
            cwd=private_dir,
            env=env,
            input=json.dumps(request) + "\n",
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
    response = json.loads(result.stdout)
    assert response["payload"]["runtime_id"] == "pi"
    assert response["payload"]["sdk_version"] == SDK_VERSION


@pytest.mark.parametrize("changed_file", ["index.ts", "tools.ts", "model.ts", "nested/helper.ts"])
def test_install_downloads_lock_builds_once_and_rebuilds_changed_source(installation, changed_file):
    entry = install_pi(source_bridge(installation), runtime_root(installation))
    assert entry.is_file()
    assert not (source_bridge(installation) / "node_modules").exists()
    assert not (source_bridge(installation) / "dist").exists()
    assert calls(installation) == [["ci", "--ignore-scripts", "--include=dev", "--no-audit", "--no-fund"]]
    assert len(tsc_calls(installation)) == 1
    assert install_pi(source_bridge(installation), runtime_root(installation)) == entry
    assert len(calls(installation)) == 1
    assert len(tsc_calls(installation)) == 1
    changed = source_bridge(installation) / changed_file
    changed.parent.mkdir(exist_ok=True)
    with changed.open("a") as stream:
        stream.write("\n// changed bridge source\n")
    assert install_pi(source_bridge(installation), runtime_root(installation)) == entry
    assert len(calls(installation)) == 2
    assert len(tsc_calls(installation)) == 2


@pytest.mark.parametrize("package", ["@earendil-works/pi-coding-agent", "@earendil-works/pi-ai"])
def test_version_mismatch_fails_before_download(installation, package):
    manifest = source_bridge(installation) / "package.json"
    data = json.loads(manifest.read_text())
    data["dependencies"][package] = "0.0.1"
    manifest.write_text(json.dumps(data))
    with pytest.raises(RuntimeError, match="version.*lock"):
        install_pi(source_bridge(installation), runtime_root(installation))
    assert not calls(installation)


@pytest.mark.parametrize("source", ["model.ts", "tools.ts"])
def test_installer_rebuilds_when_a_tool_or_model_bridge_changes(installation, source):
    install_pi(source_bridge(installation), runtime_root(installation))
    with (source_bridge(installation) / source).open("a") as stream:
        stream.write("\n// changed installed bridge behavior\n")
    install_pi(source_bridge(installation), runtime_root(installation))
    assert len(calls(installation)) == 2


def test_installer_repairs_a_missing_compiled_tool_module(installation):
    install_pi(source_bridge(installation), runtime_root(installation))
    (installed_bridge(installation) / "dist/tools.js").unlink()
    install_pi(source_bridge(installation), runtime_root(installation))
    assert (installed_bridge(installation) / "dist/tools.js").is_file()
    assert len(calls(installation)) == 2


def test_installer_tracks_a_renamed_protocol_schema(installation):
    install_pi(source_bridge(installation), runtime_root(installation))
    schema = next(source_bridge(installation).parent.glob("bridge-v*.schema.json"))
    version = int(schema.name.split("-v")[1].split(".")[0])
    schema.rename(schema.with_name(f"bridge-v{version + 1}.schema.json"))
    assert install_pi(source_bridge(installation), runtime_root(installation)).is_file()
    assert len(calls(installation)) == 2


def test_missing_protocol_schema_fails_before_download(installation):
    for schema in source_bridge(installation).parent.glob("bridge-v*.schema.json"):
        schema.unlink()
    with pytest.raises(RuntimeError, match="schema"):
        install_pi(source_bridge(installation), runtime_root(installation))
    assert not calls(installation)


def test_failed_install_can_retry_without_a_false_ready_marker(installation, monkeypatch):
    monkeypatch.setenv("TEST_NPM_FAIL", "1")
    with pytest.raises(RuntimeError) as caught:
        install_pi(source_bridge(installation), runtime_root(installation))
    assert "PRIVATE-REGISTRY-CREDENTIAL" not in str(caught.value)
    assert not (runtime_root(installation) / "ready.json").exists()
    monkeypatch.delenv("TEST_NPM_FAIL")
    assert install_pi(source_bridge(installation), runtime_root(installation)).is_file()
    assert len(calls(installation)) == 2


def test_failed_bridge_handshake_never_publishes_ready_runtime(
    installation,
    monkeypatch,
):
    monkeypatch.setenv("TEST_HANDSHAKE_FAIL", "1")

    with pytest.raises(RuntimeError, match="handshake"):
        install_pi(source_bridge(installation), runtime_root(installation))

    assert not runtime_root(installation).exists()
    monkeypatch.delenv("TEST_HANDSHAKE_FAIL")
    assert install_pi(source_bridge(installation), runtime_root(installation)).is_file()
    assert len(calls(installation)) == 2


@pytest.mark.parametrize(
    ("failure_marker", "error"),
    [
        ("TEST_HANDSHAKE_SDK_MISMATCH", "handshake mismatch"),
        ("TEST_HANDSHAKE_MISSING_NEWLINE", "handshake process failed"),
        ("TEST_HANDSHAKE_OVERSIZED", "exceeds 8 MiB"),
    ],
)
def test_invalid_staged_handshake_preserves_the_ready_runtime(
    installation,
    failure_marker,
    error,
):
    old_entry = install_pi(source_bridge(installation), runtime_root(installation))
    ready = runtime_root(installation) / "ready.json"
    old_ready = ready.read_bytes()
    old_entry_contents = old_entry.read_bytes()
    source = source_bridge(installation) / "index.ts"
    with source.open("a") as stream:
        stream.write(f"\n// {failure_marker}\n")

    with pytest.raises(RuntimeError, match=error):
        install_pi(source_bridge(installation), runtime_root(installation))

    assert ready.read_bytes() == old_ready
    assert old_entry.read_bytes() == old_entry_contents
    assert_installed_entry_handshakes(old_entry)
    assert not list(runtime_root(installation).parent.glob(".pi-staging-*"))

    source.write_text(
        source.read_text().replace(f"// {failure_marker}", "// corrected bridge handshake")
    )
    assert install_pi(source_bridge(installation), runtime_root(installation)) == old_entry
    assert len(calls(installation)) == 3
    assert len(tsc_calls(installation)) == 3
    assert not list(runtime_root(installation).parent.glob(".pi-old-*"))
    assert_installed_entry_handshakes(old_entry)


def test_concurrent_processes_share_one_installation(installation):
    command = [sys.executable, "-c", "from pathlib import Path; from agentloom.runtimes.pi.install import install_pi; import sys; install_pi(Path(sys.argv[1]), Path(sys.argv[2]))", str(source_bridge(installation)), str(runtime_root(installation))]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: subprocess.run(command, capture_output=True, text=True, timeout=30), range(2)))
    assert all(result.returncode == 0 for result in results), [r.stderr for r in results]
    assert len(calls(installation)) == 1


def test_install_runtime_command_is_discoverable_and_rejects_unknown_runtime():
    from agentloom.__main__ import main

    runner = CliRunner()
    assert "runtime" in runner.invoke(main, ["--help"]).output
    assert main.commands["runtime"].callback.__module__ == "agentloom.runtimes.pi.cli"
    assert "install" in runner.invoke(main, ["runtime", "--help"]).output
    assert runner.invoke(main, ["runtime", "install", "unknown"]).exit_code == 2


def test_node_abi_timeout_is_not_misreported_as_missing_sdk(installation, monkeypatch):
    from agentloom.runtimes.pi import install

    def timeout(command, **options):
        raise subprocess.TimeoutExpired(command, options['timeout'])

    monkeypatch.setattr(install, '_probe', timeout)
    monkeypatch.setattr(install, 'find_node', lambda env: '/fixture/node')
    with pytest.raises(RuntimeError, match='ABI probe timed out') as raised:
        install.installed_pi_entry(runtime_root(installation), source_bridge=source_bridge(installation))
    assert isinstance(raised.value.__cause__, subprocess.TimeoutExpired)
    status = install.pi_runtime_status(runtime_root(installation), source_bridge=source_bridge(installation))
    assert status['state'] == 'error' and 'ABI probe timed out' in status['error']


def test_node_version_probe_timeout_does_not_select_another_abi(monkeypatch):
    from agentloom.runtimes.pi import install

    commands = []
    monkeypatch.setattr(install.os, 'get_exec_path', lambda env: ['/first', '/second'])
    monkeypatch.setattr(install.shutil, 'which', lambda name, path: path + '/node')

    def probe(command, **options):
        commands.append((command, options['timeout']))
        if command[0] == '/first/node':
            raise subprocess.TimeoutExpired(command, options['timeout'])
        return subprocess.CompletedProcess(command, 0, 'v24.15.0\n', '')

    monkeypatch.setattr(install, '_probe', probe)
    with pytest.raises(RuntimeError, match='version probe timed out') as raised:
        install.find_node({})
    assert commands == [(['/first/node', '--version'], 5), (['/first/node', '--version'], 30)]
    assert raised.value.retryable


@pytest.mark.parametrize('operation,output', [('version', 'v22.23.3\n'), ('ABI', '127\n')])
def test_node_probe_recovers_from_a_startup_timeout(monkeypatch, operation, output):
    from agentloom.runtimes.pi import install

    calls = []

    def probe(command, **options):
        calls.append((command, options['timeout']))
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(command, options['timeout'])
        return subprocess.CompletedProcess(command, 0, output, '')

    monkeypatch.setattr(install, '_probe', probe)
    if operation == 'version':
        monkeypatch.setattr(install.os, 'get_exec_path', lambda env: ['/fixture'])
        monkeypatch.setattr(install.shutil, 'which', lambda name, path: '/fixture/node')
        assert install.find_node({}) == '/fixture/node'
        command = ['/fixture/node', '--version']
    else:
        assert install._node_abi('/fixture/node', {}) == '127'
        command = ['/fixture/node', '-p', 'process.versions.modules']
    assert calls == [(command, 5), (command, 30)]


def test_unreadable_installation_metadata_is_not_reported_as_missing(installation, monkeypatch):
    import errno

    from agentloom.runtimes.pi import install

    original = Path.read_text

    def read_text(path, *args, **kwargs):
        if path == runtime_root(installation) / install.READY_MANIFEST:
            raise OSError(errno.EMFILE, 'fixture descriptor limit')
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'read_text', read_text)
    with pytest.raises(RuntimeError, match='installation metadata.*errno=24'):
        install.installed_pi_entry(runtime_root(installation), source_bridge=source_bridge(installation))
