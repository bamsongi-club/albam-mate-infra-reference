#!/usr/bin/env python3
"""Collect low-overhead 15-second host and role metrics for one performance Run."""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import signal
import subprocess
import time
from datetime import datetime, timezone


AUTH_TIMER_NAME = "auth.login.stage.duration"
AUTH_TIMER_STAGES = (
    ("requestLimit", "request-limit"),
    ("userLookup", "user-lookup"),
    ("bcryptPermit", "bcrypt-permit"),
    ("bcryptVerify", "bcrypt-verify"),
    ("sessionSave", "session-save"),
)
AUTH_TIMER_FIELDS = [
    f"auth{prefix}{suffix}"
    for prefix, _stage in AUTH_TIMER_STAGES
    for suffix in ("Count", "TotalSeconds", "MaxSeconds")
]


FIELDS = [
    "timestampUtc", "role", "hostCpuPercent", "hostLoad1", "hostMemAvailableBytes",
    "hostTcpEstablished", "hostTcpSynSent", "hostTcpSynRecv", "hostTcpTimeWait",
    "hostRedisTcpEstablished", "hostRedisTcpSynSent", "hostRedisTcpSynRecv", "hostRedisTcpTimeWait",
    "workloadTcpEstablished", "workloadTcpSynSent", "workloadTcpSynRecv", "workloadTcpTimeWait",
    "workloadRedisTcpEstablished", "workloadRedisTcpSynSent", "workloadRedisTcpSynRecv",
    "workloadRedisTcpTimeWait",
    "hostSocketsUsed", "hostTcpInUse", "hostTcpOrphan", "hostTcpTw", "hostTcpAlloc",
    "hostConntrackCount", "hostConntrackMax", "hostListenOverflows", "hostListenDrops",
    "containerCpuPercent", "containerMemUsageBytes", "containerMemLimitBytes", "containerPids",
    "jvmHeapUsedBytes", "jvmGcPauseCount", "jvmGcPauseTotalSeconds", "jvmThreadsLive",
    "tomcatThreadsBusy", "tomcatThreadsMax", "hikariActive", "hikariIdle", "hikariPending", "hikariMax",
    "processOpenFileDescriptors", "processMaxFileDescriptors",
    *AUTH_TIMER_FIELDS,
    "postgresConnections", "postgresActive", "postgresWaitingLocks",
    "postgresQueryCalls", "postgresQueryTimeMs", "postgresTransactionCount",
    "postgresTransactionDurationMs", "postgresSharedBuffersHit", "postgresSharedBuffersRead",
    "redisUsedMemoryBytes", "redisConnectedClients", "redisBlockedClients", "redisOpsPerSecond",
    "redisLatencyLatestMs", "redisTotalConnectionsReceived", "redisTotalCommandsProcessed",
    "redisRejectedConnections", "redisTotalErrorReplies",
    "k6CpuPercent", "k6RssBytes", "collectionErrors",
]

RUNNING = True


def stop(_signum, _frame):
    global RUNNING
    RUNNING = False


def command(args, timeout=8):
    return subprocess.check_output(args, text=True, stderr=subprocess.DEVNULL, timeout=timeout).strip()


def container_id(service):
    ids = command(["docker", "ps", "--filter", f"label=com.docker.compose.service={service}", "--format", "{{.ID}}"])
    return ids.splitlines()[0] if ids else ""


def parse_size(value):
    match = re.fullmatch(r"([0-9.]+)\s*([KMGTP]?i?B)", value.strip())
    if not match:
        return ""
    number = float(match.group(1))
    unit = match.group(2)
    powers = {"B": 0, "KB": 1, "MB": 2, "GB": 3, "TB": 4, "KiB": 1, "MiB": 2, "GiB": 3, "TiB": 4}
    base = 1024 if "i" in unit else 1000
    return int(number * (base ** powers[unit]))


def docker_stats(service, row):
    cid = container_id(service)
    if not cid:
        raise RuntimeError(f"missing {service} container")
    raw = command(["docker", "stats", "--no-stream", "--format", "{{.CPUPerc}}\t{{.MemUsage}}\t{{.PIDs}}", cid])
    cpu, memory, pids = raw.split("\t")
    usage, limit = [part.strip() for part in memory.split("/", 1)]
    row["containerCpuPercent"] = cpu.rstrip("%")
    row["containerMemUsageBytes"] = parse_size(usage)
    row["containerMemLimitBytes"] = parse_size(limit)
    row["containerPids"] = pids
    return cid


def actuator_metric(cid, name, statistic="VALUE", tag=None):
    url = f"http://127.0.0.1:9090/actuator/metrics/{name}"
    if tag:
        url += f"?tag={tag}"
    payload = json.loads(command(["docker", "exec", cid, "wget", "-qO-", url]))
    for measurement in payload.get("measurements", []):
        if measurement.get("statistic") == statistic:
            return measurement.get("value", "")
    return ""


def record_metric(row, errors, field, name, statistic="VALUE", tag=None):
    try:
        row[field] = actuator_metric(row["_containerId"], name, statistic=statistic, tag=tag)
    except Exception as error:
        errors.append(f"{field}:{type(error).__name__}:{error}")


def app_metrics(row, errors):
    cid = docker_stats("spring", row)
    row["_containerId"] = cid
    record_metric(row, errors, "jvmHeapUsedBytes", "jvm.memory.used", tag="area:heap")
    record_metric(row, errors, "jvmGcPauseCount", "jvm.gc.pause", statistic="COUNT")
    record_metric(row, errors, "jvmGcPauseTotalSeconds", "jvm.gc.pause", statistic="TOTAL_TIME")
    record_metric(row, errors, "jvmThreadsLive", "jvm.threads.live")
    record_metric(row, errors, "tomcatThreadsBusy", "tomcat.threads.busy")
    record_metric(row, errors, "tomcatThreadsMax", "tomcat.threads.config.max")
    record_metric(row, errors, "hikariActive", "hikaricp.connections.active")
    record_metric(row, errors, "hikariIdle", "hikaricp.connections.idle")
    record_metric(row, errors, "hikariPending", "hikaricp.connections.pending")
    record_metric(row, errors, "hikariMax", "hikaricp.connections.max")
    record_metric(row, errors, "processOpenFileDescriptors", "process.files.open")
    record_metric(row, errors, "processMaxFileDescriptors", "process.files.max")
    for prefix, stage in AUTH_TIMER_STAGES:
        tag = f"stage:{stage}"
        record_metric(row, errors, f"auth{prefix}Count", AUTH_TIMER_NAME, statistic="COUNT", tag=tag)
        record_metric(
            row, errors, f"auth{prefix}TotalSeconds", AUTH_TIMER_NAME,
            statistic="TOTAL_TIME", tag=tag)
        record_metric(row, errors, f"auth{prefix}MaxSeconds", AUTH_TIMER_NAME, statistic="MAX", tag=tag)
    del row["_containerId"]


def postgres_metrics(row):
    cid = docker_stats("postgres", row)
    query = (
        "SELECT count(*), count(*) FILTER (WHERE state = 'active'), "
        "(SELECT count(*) FROM pg_locks WHERE NOT granted), "
        "COALESCE((SELECT sum(calls) FROM pg_stat_statements), 0), "
        "COALESCE((SELECT sum(total_exec_time) FROM pg_stat_statements), 0), "
        "COALESCE((SELECT sum(shared_blks_hit) FROM pg_stat_statements), 0), "
        "COALESCE((SELECT sum(shared_blks_read) FROM pg_stat_statements), 0), "
        "count(*) FILTER (WHERE xact_start IS NOT NULL), "
        "COALESCE((SELECT max(EXTRACT(EPOCH FROM "
        "(clock_timestamp() - xact_start)) * 1000) "
        "FROM pg_stat_activity WHERE xact_start IS NOT NULL), 0) "
        "FROM pg_stat_activity;"
    )
    raw = command(["docker", "exec", cid, "sh", "-c", f'exec psql -At -F "|" -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "{query}"'])
    (
        connections,
        active,
        waiting,
        query_calls,
        query_time,
        shared_buffers_hit,
        shared_buffers_read,
        transaction_count,
        transaction_duration,
    ) = raw.split("|", 8)
    row["postgresConnections"] = connections
    row["postgresActive"] = active
    row["postgresWaitingLocks"] = waiting
    row["postgresQueryCalls"] = query_calls
    row["postgresQueryTimeMs"] = query_time
    row["postgresSharedBuffersHit"] = shared_buffers_hit
    row["postgresSharedBuffersRead"] = shared_buffers_read
    row["postgresTransactionCount"] = transaction_count
    row["postgresTransactionDurationMs"] = transaction_duration


def parse_redis_substats(values, prefix):
    result = {}
    for key, raw in values.items():
        if not key.startswith(prefix):
            continue
        fields = {}
        for item in raw.split(","):
            name, separator, value = item.partition("=")
            if not separator:
                continue
            try:
                fields[name] = float(value) if "." in value else int(value)
            except ValueError:
                fields[name] = value
        result[key.removeprefix(prefix)] = fields
    return result


def redis_metrics(row, diagnostic):
    cid = docker_stats("redis", row)
    info = command([
        "docker", "exec", cid, "redis-cli", "INFO",
        "memory", "clients", "stats", "errorstats", "commandstats",
    ])
    values = {}
    for line in info.splitlines():
        if ":" in line and not line.startswith("#"):
            key, value = line.rstrip("\r").split(":", 1)
            values[key] = value
    row["redisUsedMemoryBytes"] = values.get("used_memory", "")
    row["redisConnectedClients"] = values.get("connected_clients", "")
    row["redisBlockedClients"] = values.get("blocked_clients", "")
    row["redisOpsPerSecond"] = values.get("instantaneous_ops_per_sec", "")
    row["redisTotalConnectionsReceived"] = values.get("total_connections_received", "")
    row["redisTotalCommandsProcessed"] = values.get("total_commands_processed", "")
    row["redisRejectedConnections"] = values.get("rejected_connections", "")
    row["redisTotalErrorReplies"] = values.get("total_error_replies", "")
    diagnostic["redis"] = {
        "errorstats": parse_redis_substats(values, "errorstat_"),
        "commandstats": parse_redis_substats(values, "cmdstat_"),
    }
    latest = command(["docker", "exec", cid, "redis-cli", "--raw", "LATENCY", "LATEST"])
    latency_numbers = [int(item) for item in re.findall(r"(?m)^\d+$", latest)]
    row["redisLatencyLatestMs"] = max(latency_numbers[2::4], default="") if latency_numbers else ""


def load_generator_metrics(row):
    result = subprocess.run(
        ["ps", "-C", "k6", "-o", "%cpu=,rss="], text=True, capture_output=True, timeout=3, check=False)
    if result.returncode not in (0, 1):
        raise RuntimeError(f"ps returned {result.returncode}: {result.stderr.strip()}")
    processes = result.stdout.strip()
    cpu = 0.0
    rss_kib = 0
    for line in processes.splitlines():
        parts = line.split()
        if len(parts) == 2:
            cpu += float(parts[0])
            rss_kib += int(parts[1])
    row["k6CpuPercent"] = cpu
    row["k6RssBytes"] = rss_kib * 1024


def proc_cpu(previous):
    with open("/proc/stat", encoding="utf-8") as source:
        values = [int(value) for value in source.readline().split()[1:]]
    idle = values[3] + values[4]
    total = sum(values)
    percent = ""
    if previous:
        total_delta = total - previous[0]
        idle_delta = idle - previous[1]
        if total_delta > 0:
            percent = round(100.0 * (total_delta - idle_delta) / total_delta, 3)
    return (total, idle), percent


def mem_available():
    with open("/proc/meminfo", encoding="utf-8") as source:
        for line in source:
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    return ""


def read_integer(path):
    try:
        with open(path, encoding="utf-8") as source:
            return int(source.read().strip())
    except (FileNotFoundError, PermissionError, ValueError):
        return ""


def proc_netstat_counters():
    with open("/proc/net/netstat", encoding="utf-8") as source:
        lines = source.read().splitlines()
    for index in range(0, len(lines) - 1, 2):
        header = lines[index].split()
        values = lines[index + 1].split()
        if header and values and header[0] == "TcpExt:" and values[0] == "TcpExt:":
            return dict(zip(header[1:], (int(value) for value in values[1:])))
    return {}


def sockstat_counters():
    result = {}
    with open("/proc/net/sockstat", encoding="utf-8") as source:
        for line in source:
            parts = line.replace(":", "").split()
            if not parts:
                continue
            family = parts[0].lower()
            for index in range(1, len(parts) - 1, 2):
                try:
                    result[f"{family}.{parts[index]}"] = int(parts[index + 1])
                except ValueError:
                    continue
    return result


def tcp_state_counts():
    general = {"established": 0, "synSent": 0, "synRecv": 0, "timeWait": 0}
    redis = dict.fromkeys(general, 0)
    aliases = {
        "ESTAB": "established", "SYN-SENT": "synSent", "SYN-RECV": "synRecv", "TIME-WAIT": "timeWait",
    }
    output = command(["ss", "-tanH"], timeout=3)
    for line in output.splitlines():
        parts = line.split()
        if not parts:
            continue
        key = aliases.get(parts[0].upper())
        if not key:
            continue
        general[key] += 1
        if any(":6379" in part for part in parts[1:]):
            redis[key] += 1
    return general, redis


def proc_tcp_state_counts(container_pid):
    states = {"01": "established", "02": "synSent", "03": "synRecv", "06": "timeWait"}
    general = {name: 0 for name in states.values()}
    redis = dict.fromkeys(general, 0)
    for family in ("tcp", "tcp6"):
        with open(f"/proc/{container_pid}/net/{family}", encoding="utf-8") as source:
            next(source, None)
            for line in source:
                fields = line.split()
                if len(fields) < 4 or fields[3] not in states:
                    continue
                state = states[fields[3]]
                general[state] += 1
                local_port = fields[1].rsplit(":", 1)[-1].upper()
                remote_port = fields[2].rsplit(":", 1)[-1].upper()
                if "18EB" in {local_port, remote_port}:
                    redis[state] += 1
    return general, redis


def workload_network_metrics(service, row, diagnostic):
    cid = container_id(service)
    if not cid:
        raise RuntimeError(f"missing {service} container for workload network metrics")
    pid = int(command(["docker", "inspect", "--format", "{{.State.Pid}}", cid]))
    general, redis = proc_tcp_state_counts(pid)
    row.update({
        "workloadTcpEstablished": general["established"],
        "workloadTcpSynSent": general["synSent"],
        "workloadTcpSynRecv": general["synRecv"],
        "workloadTcpTimeWait": general["timeWait"],
        "workloadRedisTcpEstablished": redis["established"],
        "workloadRedisTcpSynSent": redis["synSent"],
        "workloadRedisTcpSynRecv": redis["synRecv"],
        "workloadRedisTcpTimeWait": redis["timeWait"],
    })
    diagnostic["workloadNetwork"] = {
        "containerId": cid,
        "containerPid": pid,
        "tcpStates": general,
        "redisTcpStates": redis,
    }


def host_network_metrics(row, diagnostic):
    general, redis = tcp_state_counts()
    sockstat = sockstat_counters()
    netstat = proc_netstat_counters()
    conntrack = {
        "count": read_integer("/proc/sys/net/netfilter/nf_conntrack_count"),
        "max": read_integer("/proc/sys/net/netfilter/nf_conntrack_max"),
    }
    row.update({
        "hostTcpEstablished": general["established"],
        "hostTcpSynSent": general["synSent"],
        "hostTcpSynRecv": general["synRecv"],
        "hostTcpTimeWait": general["timeWait"],
        "hostRedisTcpEstablished": redis["established"],
        "hostRedisTcpSynSent": redis["synSent"],
        "hostRedisTcpSynRecv": redis["synRecv"],
        "hostRedisTcpTimeWait": redis["timeWait"],
        "hostSocketsUsed": sockstat.get("sockets.used", ""),
        "hostTcpInUse": sockstat.get("tcp.inuse", ""),
        "hostTcpOrphan": sockstat.get("tcp.orphan", ""),
        "hostTcpTw": sockstat.get("tcp.tw", ""),
        "hostTcpAlloc": sockstat.get("tcp.alloc", ""),
        "hostConntrackCount": conntrack["count"],
        "hostConntrackMax": conntrack["max"],
        "hostListenOverflows": netstat.get("ListenOverflows", ""),
        "hostListenDrops": netstat.get("ListenDrops", ""),
    })
    diagnostic["hostNetwork"] = {
        "tcpStates": general,
        "redisTcpStates": redis,
        "sockstat": sockstat,
        "conntrack": conntrack,
        "listenOverflows": netstat.get("ListenOverflows", ""),
        "listenDrops": netstat.get("ListenDrops", ""),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--role", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--diagnostic-output", required=True)
    parser.add_argument("--interval", type=int, default=15)
    args = parser.parse_args()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    os.makedirs(os.path.dirname(args.output), exist_ok=True)
    previous_cpu = None
    with open(args.output, "w", encoding="utf-8", newline="") as output, open(
            args.diagnostic_output, "w", encoding="utf-8") as diagnostic_output:
        writer = csv.DictWriter(output, fieldnames=FIELDS)
        writer.writeheader()
        while RUNNING:
            started = time.monotonic()
            row = {field: "" for field in FIELDS}
            row["timestampUtc"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            row["role"] = args.role
            previous_cpu, row["hostCpuPercent"] = proc_cpu(previous_cpu)
            row["hostLoad1"] = os.getloadavg()[0]
            row["hostMemAvailableBytes"] = mem_available()
            errors = []
            diagnostic = {"timestampUtc": row["timestampUtc"], "role": args.role}
            try:
                host_network_metrics(row, diagnostic)
                if args.role in {"app1", "app2"}:
                    workload_network_metrics("spring", row, diagnostic)
                    app_metrics(row, errors)
                elif args.role == "postgres":
                    workload_network_metrics("postgres", row, diagnostic)
                    postgres_metrics(row)
                elif args.role == "redis":
                    workload_network_metrics("redis", row, diagnostic)
                    redis_metrics(row, diagnostic)
                elif args.role == "load-generator":
                    load_generator_metrics(row)
            except Exception as error:
                errors.append(type(error).__name__ + ":" + str(error))
            row["collectionErrors"] = ";".join(errors)
            writer.writerow(row)
            output.flush()
            diagnostic["collectionErrors"] = errors
            diagnostic_output.write(json.dumps(diagnostic, sort_keys=True) + "\n")
            diagnostic_output.flush()
            remaining = args.interval - (time.monotonic() - started)
            if remaining > 0:
                time.sleep(remaining)


if __name__ == "__main__":
    main()
