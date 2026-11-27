#!/usr/bin/python3
"""Read-only infrastructure checks. No automated repairs."""
import argparse
import json
import os
import pathlib
import re
import socket
import subprocess
import time
import urllib.request

CONFIG = pathlib.Path("/etc/infra-monitor/config.json")
STATE = pathlib.Path("/var/lib/infra-monitor/state.json")
HOST = socket.gethostname()
PATTERNS = {
    "EXT4": r"EXT4-fs (?:error|.*(?:aborted journal|Remounting filesystem read-only))|JBD2:.*(?:error|abort)",
    "IO": r"Buffer I/O error|I/O error, dev|blk_update_request: I/O error|critical medium error",
    "OOM": r"Out of memory: Killed process|oom-kill:|Memory cgroup out of memory|invoked oom-killer",
}

def read_config(path):
    cfg = json.loads(pathlib.Path(path).read_text())
    token = cfg.get("telegram_bot_token", "")
    chat = str(cfg.get("telegram_chat_id", ""))
    ping = cfg.get("healthchecks_url", "")
    if bool(token) != bool(chat):
        raise ValueError("Both Telegram settings required")
    if token and not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise ValueError("Invalid Telegram token")
    if chat and not re.fullmatch(r"-?[0-9]+", chat):
        raise ValueError("Invalid Telegram chat ID")
    if ping and not re.fullmatch(r"https://hc-ping\.com/[0-9a-fA-F-]{36}/?", ping):
        raise ValueError("Expected Healthchecks UUID ping URL")
    return cfg

def command(*args, check=True):
    return subprocess.run(args, text=True, capture_output=True, timeout=8,
                          check=check, env=dict(os.environ, LC_ALL="C"))

def request(url, data=None):
    req = urllib.request.Request(url, data=data,
        headers={"Content-Type": "application/json"} if data is not None else {})
    with urllib.request.urlopen(req, timeout=8) as response:
        return response.read(8192)

def telegram(cfg, text):
    data = json.dumps({"chat_id": str(cfg["telegram_chat_id"]), "text": text}).encode()
    response = request("https://api.telegram.org/bot" + cfg["telegram_bot_token"] + "/sendMessage", data)
    if not json.loads(response).get("ok"):
        raise RuntimeError("Telegram rejected alert")

def save(state):
    tmp = STATE.with_suffix(".tmp")
    with tmp.open("w") as stream:
        json.dump(state, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, STATE)

def run(cfg):
    now = int(time.time())
    boot = pathlib.Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    active = state.setdefault("active", {})
    counts = state.setdefault("counts", {})
    pending = state.setdefault("pending", [])
    previous_boot = state.get("boot")
    same_boot = previous_boot == boot
    if not same_boot or not 0 < now - state.get("time", 0) <= 180:
        counts.clear()
    def event(severity, message):
        text = f"{severity} | {HOST} | {message}"
        print(text, flush=True)
        if cfg.get("telegram_bot_token"):
            pending.append(text)
    def check(key, severity, message, cycles=1):
        previous = active.get(key, "")
        if severity:
            old_severity, old_count = counts.get(key, ["", 0])
            count = old_count + 1 if old_severity == severity else 1
            counts[key] = [severity, count]
            if count >= cycles and severity != previous:
                event(severity, message)
                active[key] = severity
        else:
            counts.pop(key, None)
            if previous:
                event("RECOVERY", key + " returned to normal")
                active.pop(key, None)
    if previous_boot and not same_boot:
        event("WARNING", "VPS reboot detected; planned status unknown")
    fs = os.statvfs("/")
    disk = 100 * (fs.f_blocks-fs.f_bfree) / max(1, fs.f_blocks-fs.f_bfree+fs.f_bavail)
    inode = 100 * (fs.f_files-fs.f_ffree) / max(1, fs.f_files)
    for key, value in (("disk", disk), ("inode", inode)):
        level = "CRITICAL" if value >= 90 else "WARNING" if value >= 75 else ""
        check(key, level, f"Root {key} usage {value:.1f}%", 1 if level == "CRITICAL" else 3)
    check("root-readonly", "CRITICAL" if fs.f_flag & os.ST_RDONLY else "",
          "Root filesystem is read-only")
    mem = {line.split(":")[0]: int(line.split(":")[1].split()[0])
           for line in pathlib.Path("/proc/meminfo").read_text().splitlines()}
    available = 100 * mem["MemAvailable"] / mem["MemTotal"]
    check("memory", "WARNING" if available < 10 else "", f"Available memory {available:.1f}%", 5)
    cpu = list(map(int, pathlib.Path("/proc/stat").read_text().splitlines()[0].split()[1:9]))
    prev = state.get("cpu")
    if same_boot and prev and 0 < now-state.get("time", 0) <= 180:
        delta = [a-b for a,b in zip(cpu, prev)]
        total = sum(delta)
        if total > 0 and min(delta) >= 0:
            busy = 100*(total-delta[3]-delta[4]-delta[7])/total
            steal = 100*delta[7]/total
            check("cpu", "WARNING" if busy >= 90 else "", f"CPU busy {busy:.1f}%", 10)
            check("steal", "WARNING" if steal >= 15 else "", f"CPU steal {steal:.1f}%", 10)
    for service in ("ssh", "docker", "nginx", "tailscaled"):
        status = command("systemctl", "is-active", service, check=False)
        if status.returncode not in (0, 3, 4):
            raise RuntimeError("Unexpected systemctl error")
        check(service, "" if status.stdout.strip() == "active" else "CRITICAL",
              service + " not active", 2)
    ufw = command("/usr/sbin/ufw", "status").stdout
    check("ufw", "" if ufw.splitlines()[0].strip() == "Status: active" else "CRITICAL", "UFW not active")
    failed = command("systemctl", "--failed", "--type=service", "--no-legend", "--plain").stdout
    units = [line.split()[0] for line in failed.splitlines() if line.strip()]
    units = [u for u in units if u not in ("infra-monitor.service", "ssh.service",
             "docker.service", "nginx.service", "tailscaled.service")]
    check("failed-units", "WARNING" if units else "", "Failed systemd services: " + ", ".join(units)[:600])
    check("reboot-required", "WARNING" if pathlib.Path("/run/reboot-required").exists() else "",
          "System update requires reboot")
    # Read persistent journal across boots, with overlap and deduplication.
    since = min(now, state.get("journal_until", now-300))-120
    seen = state.get("kernel_seen", {})
    events = {}
    journal = command("journalctl", "--no-pager", "-o", "json", "--since", "@"+str(since),
                      "--until", "@"+str(now), "_TRANSPORT=kernel").stdout
    for line in journal.splitlines():
        row = json.loads(line)
        cursor = row.get("__CURSOR")
        message = row.get("MESSAGE", "")
        if not cursor or cursor in seen or not isinstance(message, str):
            continue
        for key, pattern in PATTERNS.items():
            if re.search(pattern, message, re.I):
                events[key] = events.get(key, 0)+1
                seen[cursor] = int(row.get("__REALTIME_TIMESTAMP", "0"))//1000000
    for key, count in events.items():
        event("CRITICAL", f"New kernel {key} events: {count}; inspect journalctl -k; no automatic repair")
    state.update(boot=boot, time=now, cpu=cpu, journal_until=now,
                 kernel_seen={k:v for k,v in seen.items() if v >= now-300})
    if len(pending) > 100:
        pending[:] = ["WARNING | "+HOST+" | Alert backlog truncated; inspect journal"] + pending[-99:]
    # Try delivery even if state storage has become read-only.
    try:
        save(state)
    except OSError:
        if cfg.get("telegram_bot_token"):
            telegram(cfg, "CRITICAL | "+HOST+" | Cannot persist monitoring state; check disk")
        raise
    if cfg.get("telegram_bot_token") and pending:
        telegram(cfg, "\n".join(pending[:8])[:3900])
        del pending[:8]
        save(state)
    if cfg.get("healthchecks_url"):
        request(cfg["healthchecks_url"])
    if not cfg.get("telegram_bot_token") and not cfg.get("healthchecks_url"):
        print("Local-only monitoring: remote destinations not configured", flush=True)

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--validate-config")
    parser.add_argument("--test-alert", action="store_true")
    args = parser.parse_args()
    try:
        cfg = read_config(args.validate_config or CONFIG)
        if args.validate_config:
            print("Configuration valid")
        elif args.test_alert:
            if not cfg.get("telegram_bot_token") and not cfg.get("healthchecks_url"):
                raise ValueError("No remote destination")
            if cfg.get("telegram_bot_token"):
                telegram(cfg, "TEST | "+HOST+" | Infrastructure monitoring")
            if cfg.get("healthchecks_url"):
                request(cfg["healthchecks_url"])
            print("Remote destinations responded")
        else:
            run(cfg)
    except Exception as exc:
        # Never log request URLs or response bodies containing secrets.
        print("Monitoring failed: "+type(exc).__name__, flush=True)
        raise SystemExit(1)

if __name__ == "__main__":
    main()
