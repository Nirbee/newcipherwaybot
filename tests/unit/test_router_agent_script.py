"""router-agent/agent.sh v8: syntax plus the behaviour of the light per-minute check, run in a real
POSIX shell against stub curl/jq/xkeen — no router, no network. Skips when dash isn't available.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
AGENT = REPO / "router-agent" / "agent.sh"
INSTALLER = REPO / "router-agent" / "install.sh"

pytestmark = pytest.mark.skipif(shutil.which("dash") is None, reason="dash not installed")


def _lf(path: Path) -> str:
    return path.read_bytes().decode("utf-8").replace("\r\n", "\n")


def _syntax_ok(text: str) -> None:
    res = subprocess.run(
        ["dash", "-n"], input=text.encode(), capture_output=True, timeout=20, check=False
    )
    assert res.returncode == 0, res.stderr.decode(errors="replace")


def test_agent_and_installer_parse_under_dash() -> None:
    _syntax_ok(_lf(AGENT))
    _syntax_ok(_lf(INSTALLER))


def test_agent_version_and_new_cron_schedule() -> None:
    match = re.search(r'^AGENT_VERSION="([^"]+)"', _lf(AGENT), re.M)
    assert match and int(match.group(1)) >= 8
    # A fresh install runs the light check every minute.
    assert re.search(r'cron_line="\*/1 ', _lf(INSTALLER))
    # An older router's own */5 line is rewritten in place, in both crontab locations.
    agent = _lf(AGENT)
    assert "ensure_minute_cron" in agent
    assert "/opt/var/spool/cron/crontabs/root /opt/etc/crontabs/root" in agent
    # self-update stays unconditional: ensure_minute_cron comes after it and never replaces it.
    assert agent.index('self_update "$advertised"') < agent.index("ensure_minute_cron || true")


CURL_STUB = r"""#!/bin/sh
# Stub curl: logs the URL, writes canned headers/body, prints the canned status.
url=""; headers=""; body="/dev/null"; prev=""
for a in "$@"; do
    case "$prev" in
        -D) headers="$a" ;;
        -o) body="$a" ;;
    esac
    case "$a" in http*) url="$a" ;; esac
    prev="$a"
done
echo "$url" >> "$FAKE_LOG"
case "$url" in
    */api/agent/rev)
        [ -z "$FAKE_REV_FAILS" ] || exit 7
        printf '%s' "${FAKE_REV_CODE:-304}" ;;
    */api/agent/config)
        code="${FAKE_CONFIG_CODE:-200}"
        if [ -n "$headers" ]; then
            printf 'etag: "newetag"\r\nx-config-rev: %s\r\n\r\n' \
                "${FAKE_NEW_REV:-rev-2}" > "$headers"
        fi
        printf '{"outbounds":[]}' > "$body"
        printf '%s' "$code" ;;
    *)  printf '200' ;;
esac
exit 0
"""


def _write_exec(path: Path, text: str) -> None:
    path.write_bytes(text.encode())
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


@pytest.fixture
def sandbox(tmp_path: Path) -> dict[str, object]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state = tmp_path / "state"
    confdir = tmp_path / "conf"
    fake_log = tmp_path / "curl.log"
    _write_exec(bin_dir / "curl", CURL_STUB)
    # jq and the Xray/XKeen side: present and happy, without doing anything.
    _write_exec(bin_dir / "jq", "#!/bin/sh\nexit 0\n")
    _write_exec(bin_dir / "xray", "#!/bin/sh\nexit 0\n")
    _write_exec(bin_dir / "xkeen", "#!/bin/sh\nexit 0\n")
    _write_exec(bin_dir / "pidof", "#!/bin/sh\nexit 0\n")
    _write_exec(bin_dir / "sleep", "#!/bin/sh\nexit 0\n")
    conf = tmp_path / "agent.conf"
    conf.write_bytes(  # bytes: a CRLF on Windows would land inside the values
        f'API_BASE="https://example.invalid"\nTOKEN="t"\nCONFDIR="{confdir.as_posix()}"\n'.encode()
    )
    return {
        "tmp": tmp_path,
        "bin": bin_dir,
        "state": state,
        "conf": conf,
        "lock": tmp_path / "lock.d",
        "fake_log": fake_log,
        "agent_log": tmp_path / "agent.log",
        "confdir": confdir,
    }


def _run(sandbox: dict[str, object], **env: str) -> subprocess.CompletedProcess[bytes]:
    full_env = {
        **os.environ,
        "PATH": str(sandbox["bin"]) + os.pathsep + os.environ.get("PATH", ""),
        # Forward slashes: on Windows these paths land in a POSIX shell.
        "CIPHERWAY_AGENT_CONF": Path(str(sandbox["conf"])).as_posix(),
        "CIPHERWAY_AGENT_STATE_DIR": Path(str(sandbox["state"])).as_posix(),
        "CIPHERWAY_AGENT_LOG": Path(str(sandbox["agent_log"])).as_posix(),
        "CIPHERWAY_AGENT_LOCK": Path(str(sandbox["lock"])).as_posix(),
        "FAKE_LOG": Path(str(sandbox["fake_log"])).as_posix(),
        **env,
    }
    return subprocess.run(
        ["dash", "-"],
        input=_lf(AGENT).encode(),
        env=full_env,
        capture_output=True,
        timeout=60,
        check=False,
    )


def _prime(sandbox: dict[str, object], rev: str = "rev-1") -> None:
    """A run in between full cycles: the last full one was just now."""
    state = sandbox["state"]
    assert isinstance(state, Path)
    state.mkdir(exist_ok=True)
    (state / "last_full").write_text(str(int(time.time())), encoding="utf-8")
    (state / "rev").write_text(rev, encoding="utf-8")


def _urls(sandbox: dict[str, object]) -> list[str]:
    log = sandbox["fake_log"]
    assert isinstance(log, Path)
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def test_light_check_with_no_change_touches_nothing(sandbox: dict[str, object]) -> None:
    _prime(sandbox)
    res = _run(sandbox, FAKE_REV_CODE="304")
    assert res.returncode == 0, res.stderr
    urls = _urls(sandbox)
    assert urls == ["https://example.invalid/api/agent/rev"]  # one question, no /config fetch
    state = sandbox["state"]
    assert isinstance(state, Path)
    assert (state / "rev").read_text(encoding="utf-8") == "rev-1"
    assert not Path(str(sandbox["lock"])).exists()  # lock released


def test_light_check_with_changed_revision_fetches_and_stores_it(
    sandbox: dict[str, object],
) -> None:
    _prime(sandbox)
    res = _run(sandbox, FAKE_REV_CODE="200", FAKE_NEW_REV="rev-2")
    assert res.returncode == 0, res.stderr
    urls = _urls(sandbox)
    assert urls[0].endswith("/api/agent/rev")
    assert any(u.endswith("/api/agent/config") for u in urls)
    # A light run does not run a heartbeat, self-test or pulse.
    assert not any("/api/agent/heartbeat" in u for u in urls)
    state = sandbox["state"]
    assert isinstance(state, Path)
    assert (state / "rev").read_text(encoding="utf-8") == "rev-2"


def test_light_check_failure_leaves_the_stored_revision_alone(
    sandbox: dict[str, object],
) -> None:
    """A network failure, or /config answering 503 for a new revision, must simply end the run:
    the revision stays unsaved so the next minute retries."""
    _prime(sandbox)
    res = _run(sandbox, FAKE_REV_FAILS="1")
    assert res.returncode == 0, res.stderr
    assert not any(u.endswith("/api/agent/config") for u in _urls(sandbox))

    log_path = sandbox["fake_log"]
    assert isinstance(log_path, Path)
    log_path.write_text("", encoding="utf-8")
    res = _run(sandbox, FAKE_REV_CODE="200", FAKE_CONFIG_CODE="503")
    assert res.returncode == 0, res.stderr
    state = sandbox["state"]
    assert isinstance(state, Path)
    assert (state / "rev").read_text(encoding="utf-8") == "rev-1"
    assert not (state / "stopped_by_agent").exists()


def test_a_busy_lock_means_nothing_runs(sandbox: dict[str, object]) -> None:
    _prime(sandbox)
    lock = sandbox["lock"]
    assert isinstance(lock, Path)
    lock.mkdir()
    res = _run(sandbox, FAKE_REV_CODE="200")
    assert res.returncode == 0, res.stderr
    assert _urls(sandbox) == []  # never touched the network on top of the other run
    assert lock.exists()  # and did not remove another run's lock


def test_watchdog_state_is_left_to_the_full_cycle(sandbox: dict[str, object]) -> None:
    _prime(sandbox)
    state = sandbox["state"]
    assert isinstance(state, Path)
    (state / "stopped_by_agent").write_text("", encoding="utf-8")
    res = _run(sandbox, FAKE_REV_CODE="200")
    assert res.returncode == 0, res.stderr
    assert _urls(sandbox) == []


# --- cron schedule rewrite (functions run on their own, without main) ----------------------


def _run_function(tmp_path: Path, call: str, crontabs: list[Path]) -> None:
    script = _lf(AGENT)
    assert script.rstrip().endswith('main "$@"')
    script = script.rstrip()[: -len('main "$@"')] + call + "\n"
    env = {
        **os.environ,
        "CIPHERWAY_AGENT_CRONTABS": " ".join(p.as_posix() for p in crontabs),
        "CIPHERWAY_AGENT_STATE_DIR": (tmp_path / "state").as_posix(),
        "CIPHERWAY_AGENT_LOG": (tmp_path / "agent.log").as_posix(),
    }
    (tmp_path / "state").mkdir(exist_ok=True)
    res = subprocess.run(
        ["dash", "-"], input=script.encode(), env=env, capture_output=True, timeout=30, check=False
    )
    assert res.returncode == 0, res.stderr.decode(errors="replace")


LINE = "/opt/etc/cipherway-agent/agent.sh >/dev/null 2>&1"


def test_cron_goes_to_every_minute_in_place(tmp_path: Path) -> None:
    crlf = tmp_path / "root-crlf"
    crlf.write_bytes(f"*/5 * * * * {LINE}\r\n0 4 * * * xkeen -ug\r\n".encode())
    twice = tmp_path / "root-twice"
    twice.write_bytes(f"*/5 * * * * {LINE}\n*/5 * * * * {LINE}\n".encode())
    foreign = tmp_path / "root-foreign"
    foreign.write_bytes(b"*/5 * * * * /opt/sbin/other-job\n")
    missing = tmp_path / "no-such-file"

    _run_function(tmp_path, "ensure_minute_cron", [crlf, twice, foreign, missing])

    # (Git Bash's sed drops the CR on Windows; busybox keeps it — the line is what matters.)
    assert crlf.read_bytes().replace(b"\r", b"") == (
        f"*/1 * * * * {LINE}\n0 4 * * * xkeen -ug\n".encode()
    )
    # Rewritten in place — never a line added, so nothing doubles.
    assert twice.read_bytes() == f"*/1 * * * * {LINE}\n*/1 * * * * {LINE}\n".encode()
    assert foreign.read_bytes() == b"*/5 * * * * /opt/sbin/other-job\n"
    assert not missing.exists()

    # Idempotent: a second pass changes nothing.
    _run_function(tmp_path, "ensure_minute_cron", [crlf, twice])
    assert twice.read_bytes() == f"*/1 * * * * {LINE}\n*/1 * * * * {LINE}\n".encode()


def test_going_back_below_v8_restores_the_five_minute_cron(tmp_path: Path) -> None:
    cron = tmp_path / "root"
    cron.write_bytes(f"*/1 * * * * {LINE}\n*/1 * * * * /opt/sbin/other-job\n".encode())
    _run_function(tmp_path, "restore_five_minute_cron", [cron])
    assert cron.read_bytes() == f"*/5 * * * * {LINE}\n*/1 * * * * /opt/sbin/other-job\n".encode()
    # self_update does it only for a version below 8, after its checks and before replacing
    # itself.
    agent = _lf(AGENT)
    body = agent[agent.index("self_update() {") : agent.index("# --- diagnostics")]
    assert "[0-7]) restore_five_minute_cron" in body
    assert body.index('grep -q "^AGENT_VERSION=') < body.index("restore_five_minute_cron")
    assert body.index("restore_five_minute_cron") < body.index('mv "$tmp" "$SELF"')


# --- «Устройства без VPN» (v9): device list, collected only on request ----------------------
# Sample outputs use documentation-style placeholder MACs/addresses. The real ndmc layout on
# KeeneticOS 5.x is checked on a live router; both alignments Keenetic CLI uses are covered.

NDMC_RIGHT_ALIGNED = """
               host:
                    mac: 02:00:00:00:00:01
                    via: 02:00:00:00:00:01
                     ip: 192.168.1.20
               hostname: webos-tv
                   name: Living room TV
              interface:
                         id: Bridge0
                       name: Home
                description: Home network
                 active: yes
             registered: yes

               host:
                    mac: 00:16:3E:00:00:02
                     ip: 192.168.1.30
               hostname: gaming-pc
              interface:
                         id: Bridge0
                       name: Home
                 active: no
"""

NDMC_LEFT_ALIGNED = """host:
  mac: 00:16:3e:00:00:03
  ip: 192.168.1.40
  hostname: phone
  interface:
    id: Bridge0
    name: Home
  active: yes
"""

ARP = (
    "IP address       HW type     Flags       HW address            Mask     Device\n"
    "192.168.1.20     0x1         0x2         02:00:00:00:00:01     *        br0\n"
    "192.168.1.50     0x1         0x0         00:00:00:00:00:00     *        br0\n"
    "10.0.0.1         0x1         0x2         00:16:3e:00:00:09     *        eth3\n"
)


def _lan_run(tmp_path: Path, call: str, ndmc: str | None, arp: str | None = None) -> str:
    """Runs one agent function with a stub ndmc (printing ``ndmc``; None = not installed)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    if ndmc is not None:
        sample = tmp_path / "ndmc.out"
        sample.write_bytes(ndmc.replace("\n", "\r\n").encode())  # ndmc may end lines with CR
        _write_exec(bin_dir / "ndmc", f"#!/bin/sh\ncat '{sample.as_posix()}'\n")
    arp_file = tmp_path / "arp"
    if arp is not None:
        arp_file.write_bytes(arp.encode())
    script = _lf(AGENT).rstrip()[: -len('main "$@"')] + call + "\n"
    path = os.environ.get("PATH", "")
    if ndmc is None:
        # No ndmc anywhere on PATH: only our bin dir plus the basics the functions use.
        path = os.pathsep.join(p for p in path.split(os.pathsep) if "ndmc" not in p)
    env = {
        **os.environ,
        "PATH": str(bin_dir) + os.pathsep + path,
        "CIPHERWAY_AGENT_STATE_DIR": (tmp_path / "state").as_posix(),
        "CIPHERWAY_AGENT_LOG": (tmp_path / "agent.log").as_posix(),
        "CIPHERWAY_AGENT_ARP": arp_file.as_posix(),
        "CIPHERWAY_AGENT_RCI": (tmp_path / "rci.json").as_uri(),
    }
    (tmp_path / "state").mkdir(exist_ok=True)
    res = subprocess.run(
        ["dash", "-"], input=script.encode(), env=env, capture_output=True, timeout=30, check=False
    )
    assert res.returncode == 0, res.stderr.decode(errors="replace")
    return res.stdout.decode()


def test_ndmc_host_list_is_parsed_on_the_host_level_only(tmp_path: Path) -> None:
    out = _lan_run(tmp_path, "lan_hosts_ndmc", NDMC_RIGHT_ALIGNED)
    assert out.splitlines() == [
        "02:00:00:00:00:01\t192.168.1.20\t1\tLiving room TV",
        # no own name: the DHCP hostname, never the interface's «Home»
        "00:16:3e:00:00:02\t192.168.1.30\t0\tgaming-pc",
    ]
    out = _lan_run(tmp_path, "lan_hosts_ndmc", NDMC_LEFT_ALIGNED)
    assert out.splitlines() == ["00:16:3e:00:00:03\t192.168.1.40\t1\tphone"]


def test_unknown_or_missing_ndmc_output_yields_nothing(tmp_path: Path) -> None:
    assert _lan_run(tmp_path, "lan_hosts_ndmc", "Command::Base error: unknown command\n") == ""
    assert _lan_run(tmp_path, "lan_hosts_ndmc", "") == ""
    assert _lan_run(tmp_path / "none", "lan_hosts_ndmc", None) == ""


def test_arp_fallback_takes_complete_lan_entries_only(tmp_path: Path) -> None:
    out = _lan_run(tmp_path, "lan_hosts_arp", None, ARP)
    assert out.splitlines() == ["02:00:00:00:00:01\t192.168.1.20\t1\t"]
    assert _lan_run(tmp_path / "x", "lan_hosts_arp", None, None) == ""  # no arp file


def test_a_failing_device_list_never_fails_the_run(tmp_path: Path) -> None:
    """set -eu: ndmc crashing, no ARP table, no jq output — the function still returns 0."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_exec(bin_dir / "jq", "#!/bin/sh\ncat >/dev/null\nexit 5\n")
    out = _lan_run(tmp_path, "lan_devices_json; echo done", "boom\n")
    assert out.strip().endswith("done")
    assert not (tmp_path / "state" / "lan.tsv").exists()


def test_device_list_only_on_request_and_never_in_the_log() -> None:
    agent = _lf(AGENT)
    assert re.search(r'^AGENT_VERSION="9"$', agent, re.M)
    hb = agent[agent.index("send_heartbeat() {") : agent.index("# --- main")]
    # Collected only behind the server's «X-Lan-Scan: 1».
    assert 'if [ "${LAN_SCAN:-0}" = "1" ]; then' in hb
    assert hb.index('if [ "${LAN_SCAN:-0}" = "1" ]') < hb.index("lan_devices_json")
    assert "x-lan-scan:" in agent
    # The log line carries a count, never the list.
    log_lines = [ln for ln in hb.splitlines() if "log " in ln and "lan" in ln]
    assert log_lines and all(".items | length" in ln for ln in log_lines)
    assert (
        "event " not in agent[agent.index("lan_hosts_ndmc() {") : agent.index("send_heartbeat() {")]
    )


# RCI answer in the shape XKeen reads it ({"host": [{mac, ip, name, hostname, active}]}).
RCI = {
    "host": [
        {
            "mac": "02:00:00:00:00:01",
            "ip": "192.168.1.20",
            "hostname": "webos-tv",
            "name": 'TV "x" $(id) `id` \\ \t end',
            "interface": {"id": "Bridge0", "name": "Home"},
            "active": True,
        },
        {"mac": "00:16:3E:00:00:02", "ip": "0.0.0.0", "hostname": "pc", "active": False},
        {"mac": "00:16:3E:00:00:03"},
    ]
}


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs the real jq")
def test_device_list_with_the_real_jq(tmp_path: Path) -> None:
    (tmp_path / "rci.json").write_text(json.dumps(RCI), encoding="utf-8")
    out = json.loads(_lan_run(tmp_path, "lan_devices_json", None))
    assert out["source"] == "rci"
    assert out["items"] == [
        {
            "mac": "02:00:00:00:00:01",
            "ip": "192.168.1.20",
            "active": True,
            "name": 'TV "x" $(id) `id` \\   end',
        },
        {"mac": "00:16:3e:00:00:02", "ip": "0.0.0.0", "active": False, "name": "pc"},
        {"mac": "00:16:3e:00:00:03", "ip": "", "active": False, "name": ""},
    ]
    # No RCI, or an answer without hosts: the text list, then ARP.
    (tmp_path / "rci.json").write_text('{"host": []}', encoding="utf-8")
    out = json.loads(_lan_run(tmp_path, "lan_devices_json", NDMC_LEFT_ALIGNED))
    assert out["source"] == "ndmc" and out["items"][0]["name"] == "phone"
    out = json.loads(_lan_run(tmp_path / "arp", "lan_devices_json", None, ARP))
    assert out["source"] == "arp" and len(out["items"]) == 1
    out = json.loads(_lan_run(tmp_path / "none", "lan_devices_json", None))
    assert out["source"] == "none" and out["items"] == []


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs the real jq")
@pytest.mark.parametrize("scan", ["1", "0"])
def test_heartbeat_body_with_the_real_jq(tmp_path: Path, scan: str) -> None:
    """A jq mistake here would stop heartbeats on every v9 router (set -eu)."""
    tmp_path.joinpath("rci.json").write_text(json.dumps(RCI), encoding="utf-8")
    call = (
        "is_xray_running() { return 0; }; xray_version() { echo 26.7.28; }\n"
        "build_diagnostics() { echo '{\"agent_version\":\"9\"}'; }; events_json() { echo '[]'; }\n"
        'curl() { case "$*" in *hotspot*|*rci.json*) command curl "$@";; '
        '*) for a in "$@"; do case "$a" in "{"*) printf %s "$a";; esac; done;; esac; }\n'
        f"TOKEN=t; API_BASE=http://x; LAN_SCAN={scan}; PULSE_JSON=null; send_heartbeat"
    )
    _lan_run(tmp_path, call, None)
    # send_heartbeat keeps curl's stdout there; the stub printed the body it was given.
    sent = (tmp_path / "state" / "last_heartbeat_code").read_text(encoding="utf-8")
    body = json.loads(sent)
    assert body["diagnostics"] == {"agent_version": "9"}
    assert ("lan_devices" in body) is (scan == "1")
    if scan == "1":
        assert len(body["lan_devices"]["items"]) == 3
