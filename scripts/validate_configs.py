#!/usr/bin/env python3
"""Validate the YAML, JSON, and CSV configs in this monitoring stack.

Checks syntax, required keys, alert rule coverage, and Grafana dashboard
panel integrity. Exits non-zero if any check fails.

Usage: python3 scripts/validate_configs.py
"""

import csv
import json
import sys
from pathlib import Path

try:
    import yaml
except ImportError:
    print("PyYAML is required: pip install pyyaml")
    sys.exit(2)

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {".git", "__pycache__"}

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))


def repo_files():
    for p in sorted(ROOT.rglob("*")):
        if p.is_file() and not (set(p.relative_to(ROOT).parts) & SKIP_DIRS):
            yield p


def load_yaml(rel):
    path = ROOT / rel
    try:
        with path.open(encoding="utf-8") as f:
            data = yaml.safe_load(f)
        check(f"{rel}: valid YAML", True)
        return data
    except Exception as e:  # noqa: BLE001
        check(f"{rel}: valid YAML", False, str(e))
        return None


def load_json(rel):
    path = ROOT / rel
    try:
        with path.open(encoding="utf-8") as f:
            data = json.load(f)
        check(f"{rel}: valid JSON", True)
        return data
    except Exception as e:  # noqa: BLE001
        check(f"{rel}: valid JSON", False, str(e))
        return None


def has_keys(rel, data, keys, where=""):
    missing = [k for k in keys if not isinstance(data, dict) or k not in data]
    label = f"{rel}: required keys{(' in ' + where) if where else ''}"
    check(label, not missing, f"missing {missing}" if missing else "")


def validate_all_parse():
    """Make sure every YAML, JSON, and CSV file in the repo parses."""
    for p in repo_files():
        rel = p.relative_to(ROOT).as_posix()
        suffix = p.suffix.lower()
        try:
            if suffix in (".yml", ".yaml"):
                with p.open(encoding="utf-8") as f:
                    yaml.safe_load(f)
            elif suffix == ".json":
                with p.open(encoding="utf-8") as f:
                    json.load(f)
            elif suffix == ".csv":
                with p.open(encoding="utf-8", newline="") as f:
                    rows = list(csv.reader(f))
                bad = [i + 1 for i, r in enumerate(rows)
                       if r and not r[0].lstrip().startswith("#") and len(r) != 3]
                if bad:
                    raise ValueError(f"rows without 3 columns: {bad}")
            else:
                continue
            check(f"{rel}: parses", True)
        except Exception as e:  # noqa: BLE001
            check(f"{rel}: parses", False, str(e))


def validate_ascii():
    for p in repo_files():
        rel = p.relative_to(ROOT).as_posix()
        data = p.read_bytes()
        bad = [i for i, b in enumerate(data) if b > 127]
        check(f"{rel}: plain ASCII", not bad,
              f"{len(bad)} non-ASCII bytes, first at offset {bad[0]}" if bad else "")


def validate_compose(compose):
    if compose is None:
        return
    has_keys("docker-compose.yml", compose, ["services"])
    services = compose.get("services", {}) if isinstance(compose, dict) else {}
    for svc in ["dcgm-exporter", "prometheus", "alertmanager", "grafana"]:
        check(f"docker-compose.yml: service {svc} defined", svc in services)
        if svc in services:
            has_keys("docker-compose.yml", services[svc], ["image"], f"services.{svc}")

    dcgm = services.get("dcgm-exporter", {})
    try:
        devices = dcgm["deploy"]["resources"]["reservations"]["devices"]
        gpu = any("gpu" in d.get("capabilities", []) for d in devices)
    except (KeyError, TypeError):
        gpu = False
    check("docker-compose.yml: dcgm-exporter reserves NVIDIA GPUs", gpu)

    mounts = [str(v) for v in dcgm.get("volumes", [])]
    check("docker-compose.yml: dcgm-exporter mounts custom metrics CSV",
          any("dcp-metrics-included.csv" in m for m in mounts))

    pm = [str(v) for v in services.get("prometheus", {}).get("volumes", [])]
    check("docker-compose.yml: prometheus mounts config",
          any("prometheus.yml" in m for m in pm))
    check("docker-compose.yml: prometheus mounts alert rules",
          any("/etc/prometheus/rules" in m for m in pm))

    gf = [str(v) for v in services.get("grafana", {}).get("volumes", [])]
    check("docker-compose.yml: grafana mounts provisioning",
          any("/etc/grafana/provisioning" in m for m in gf))
    check("docker-compose.yml: grafana mounts dashboards",
          any("/var/lib/grafana/dashboards" in m for m in gf))


def validate_metrics_csv():
    rel = "dcgm/dcp-metrics-included.csv"
    path = ROOT / rel
    if not path.exists():
        check(f"{rel}: exists", False)
        return
    fields = []
    types_ok = True
    with path.open(encoding="utf-8", newline="") as f:
        for row in csv.reader(f):
            if not row or row[0].lstrip().startswith("#"):
                continue
            if len(row) != 3:
                types_ok = False
                continue
            fields.append(row[0].strip())
            if row[1].strip() not in ("gauge", "counter", "label"):
                types_ok = False
    check(f"{rel}: rows have field, type, help", types_ok and bool(fields))
    dupes = sorted({f for f in fields if fields.count(f) > 1})
    check(f"{rel}: no duplicate fields", not dupes, f"duplicates {dupes}" if dupes else "")
    required = {
        "SM/memory utilization": ["DCGM_FI_DEV_GPU_UTIL", "DCGM_FI_DEV_MEM_COPY_UTIL"],
        "power": ["DCGM_FI_DEV_POWER_USAGE"],
        "temperature": ["DCGM_FI_DEV_GPU_TEMP"],
        "Xid errors": ["DCGM_FI_DEV_XID_ERRORS"],
        "double-bit ECC": ["DCGM_FI_DEV_ECC_DBE_VOL_TOTAL"],
        "NVLink bandwidth": ["DCGM_FI_PROF_NVLINK_TX_BYTES", "DCGM_FI_DEV_NVLINK_BANDWIDTH_TOTAL"],
        "NVLink errors": ["DCGM_FI_DEV_NVLINK_REPLAY_ERROR_COUNT_TOTAL"],
        "PCIe throughput": ["DCGM_FI_PROF_PCIE_TX_BYTES", "DCGM_FI_PROF_PCIE_RX_BYTES"],
        "framebuffer memory": ["DCGM_FI_DEV_FB_USED"],
        "throttle reasons": ["DCGM_FI_DEV_CLOCK_THROTTLE_REASONS"],
    }
    for label, names in required.items():
        missing = [n for n in names if n not in fields]
        check(f"{rel}: covers {label}", not missing, f"missing {missing}" if missing else "")


def validate_prometheus(prom):
    rel = "prometheus/prometheus.yml"
    if prom is None:
        return
    has_keys(rel, prom, ["global", "scrape_configs", "rule_files", "alerting"])
    jobs = {j.get("job_name"): j for j in prom.get("scrape_configs", []) if isinstance(j, dict)}
    for job in ["dcgm-exporter", "prometheus"]:
        check(f"{rel}: scrape job {job}", job in jobs)
    targets = []
    for sc in jobs.get("dcgm-exporter", {}).get("static_configs", []) or []:
        targets.extend(sc.get("targets", []))
    check(f"{rel}: dcgm-exporter target uses port 9400", any(str(t).endswith(":9400") for t in targets))
    check(f"{rel}: references gpu_alerts.yml",
          "/etc/prometheus/rules/gpu_alerts.yml" in (prom.get("rule_files") or []))
    ams = []
    for am in (prom.get("alerting") or {}).get("alertmanagers", []) or []:
        for sc in am.get("static_configs", []) or []:
            ams.extend(sc.get("targets", []))
    check(f"{rel}: alertmanager target configured", any("alertmanager" in str(t) for t in ams))


def validate_rules(rules):
    rel = "prometheus/rules/gpu_alerts.yml"
    if rules is None:
        return
    has_keys(rel, rules, ["groups"])
    alerts = {}
    for g in rules.get("groups", []) or []:
        for r in g.get("rules", []) or []:
            if "alert" in r:
                alerts[r["alert"]] = r
    expected = {
        "NvidiaGpuXidError": "DCGM_FI_DEV_XID_ERRORS",
        "NvidiaGpuEccUncorrectableErrors": "DCGM_FI_DEV_ECC_DBE_VOL_TOTAL",
        "NvidiaGpuHighTemperature": "DCGM_FI_DEV_GPU_TEMP",
        "NvidiaGpuPowerThrottling": "DCGM_FI_DEV_CLOCK_THROTTLE_REASONS",
        "NvidiaGpuIdleAllocation": "DCGM_FI_DEV_FB_USED",
        "DcgmExporterDown": 'up{job="dcgm-exporter"}',
    }
    for name, metric in expected.items():
        rule = alerts.get(name)
        check(f"{rel}: alert {name} present", rule is not None)
        if rule is None:
            continue
        has_keys(rel, rule, ["expr", "labels", "annotations"], f"alert {name}")
        expr = str(rule.get("expr", ""))
        check(f"{rel}: alert {name} uses {metric}", metric in expr)
        sev = (rule.get("labels") or {}).get("severity")
        check(f"{rel}: alert {name} has severity label", sev in ("critical", "warning", "info"),
              f"severity={sev}")


def validate_alertmanager(am):
    rel = "alertmanager/alertmanager.yml"
    if am is None:
        return
    has_keys(rel, am, ["route", "receivers"])
    names = {r.get("name") for r in am.get("receivers", []) or [] if isinstance(r, dict)}
    route = am.get("route") or {}
    check(f"{rel}: default receiver exists", route.get("receiver") in names)
    for sub in route.get("routes", []) or []:
        check(f"{rel}: route receiver {sub.get('receiver')} exists", sub.get("receiver") in names)


def validate_grafana_provisioning(ds, dash_prov):
    rel = "grafana/provisioning/datasources/prometheus.yml"
    if ds is not None:
        has_keys(rel, ds, ["apiVersion", "datasources"])
        items = ds.get("datasources") or []
        prom = [d for d in items if d.get("type") == "prometheus"]
        check(f"{rel}: Prometheus datasource defined", bool(prom))
        if prom:
            check(f"{rel}: datasource points at prometheus:9090",
                  "prometheus:9090" in str(prom[0].get("url", "")))
    rel = "grafana/provisioning/dashboards/dashboards.yml"
    if dash_prov is not None:
        has_keys(rel, dash_prov, ["apiVersion", "providers"])
        providers = dash_prov.get("providers") or []
        paths = [str((p.get("options") or {}).get("path", "")) for p in providers]
        check(f"{rel}: provider reads /var/lib/grafana/dashboards",
              "/var/lib/grafana/dashboards" in paths)


def iter_panels(panels):
    for p in panels or []:
        yield p
        if p.get("type") == "row":
            yield from iter_panels(p.get("panels"))


def validate_dashboard(dash, ds_uids):
    rel = "grafana/dashboards/nvidia-gpu-cluster.json"
    if dash is None:
        return
    has_keys(rel, dash, ["title", "uid", "schemaVersion", "panels"])
    panels = list(iter_panels(dash.get("panels")))
    check(f"{rel}: has panels", bool(panels))

    ids = [p.get("id") for p in panels]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    check(f"{rel}: panel ids unique", not dupes, f"duplicates {dupes}" if dupes else "")

    boxes = []
    layout_ok = True
    for p in panels:
        g = p.get("gridPos") or {}
        if not all(isinstance(g.get(k), int) for k in ("x", "y", "w", "h")):
            check(f"{rel}: panel {p.get('id')} has gridPos", False)
            layout_ok = False
            continue
        if g["x"] < 0 or g["w"] <= 0 or g["h"] <= 0 or g["x"] + g["w"] > 24:
            check(f"{rel}: panel {p.get('id')} fits 24-column grid", False, str(g))
            layout_ok = False
        boxes.append((p.get("id"), g))
    overlaps = []
    for i in range(len(boxes)):
        for j in range(i + 1, len(boxes)):
            a, b = boxes[i][1], boxes[j][1]
            if (a["x"] < b["x"] + b["w"] and b["x"] < a["x"] + a["w"]
                    and a["y"] < b["y"] + b["h"] and b["y"] < a["y"] + a["h"]):
                overlaps.append((boxes[i][0], boxes[j][0]))
    check(f"{rel}: panels within grid and no overlap", layout_ok and not overlaps,
          f"overlaps {overlaps}" if overlaps else "")

    exprs = []
    ds_ok = True
    for p in panels:
        if p.get("type") in ("row", "text"):
            continue
        targets = p.get("targets") or []
        if not targets:
            check(f"{rel}: panel '{p.get('title')}' has queries", False)
        for t in targets:
            exprs.append(str(t.get("expr", "")))
            for src in (p.get("datasource"), t.get("datasource")):
                if isinstance(src, dict) and src.get("uid") not in ds_uids:
                    ds_ok = False
    check(f"{rel}: panel datasources reference provisioned uid", ds_ok)

    joined = " ".join(exprs)
    coverage = {
        "GPU utilization": "DCGM_FI_DEV_GPU_UTIL",
        "framebuffer memory used": "DCGM_FI_DEV_FB_USED",
        "temperature": "DCGM_FI_DEV_GPU_TEMP",
        "power draw": "DCGM_FI_DEV_POWER_USAGE",
        "Xid errors": "DCGM_FI_DEV_XID_ERRORS",
        "ECC errors": "DCGM_FI_DEV_ECC_DBE",
        "NVLink throughput": "NVLINK",
        "PCIe throughput": "PCIE",
    }
    for label, metric in coverage.items():
        check(f"{rel}: panel for {label}", metric in joined)


def main():
    validate_all_parse()
    validate_ascii()

    for rel in ["README.md", "LICENSE", ".gitignore", "docker-compose.yml"]:
        check(f"{rel}: exists", (ROOT / rel).is_file())

    validate_compose(load_yaml("docker-compose.yml"))
    validate_metrics_csv()
    validate_prometheus(load_yaml("prometheus/prometheus.yml"))
    validate_rules(load_yaml("prometheus/rules/gpu_alerts.yml"))
    validate_alertmanager(load_yaml("alertmanager/alertmanager.yml"))

    ds = load_yaml("grafana/provisioning/datasources/prometheus.yml")
    validate_grafana_provisioning(ds, load_yaml("grafana/provisioning/dashboards/dashboards.yml"))
    ds_uids = {d.get("uid") for d in (ds or {}).get("datasources", []) or []}
    validate_dashboard(load_json("grafana/dashboards/nvidia-gpu-cluster.json"), ds_uids)

    passed = sum(1 for _, ok, _ in results if ok)
    for name, ok, detail in results:
        line = f"[{'PASS' if ok else 'FAIL'}] {name}"
        if detail and not ok:
            line += f" -- {detail}"
        print(line)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
