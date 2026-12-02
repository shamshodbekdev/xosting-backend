#!/usr/bin/env bash
# Compare every sold hosting plan across the platform and print one table:
#   billing catalogue (billing_db: price + features)   what the website shows and sells
#   deploy/ispmanager/plans.tsv                         the source for the panel
#   ISPmanager presets (mgrctl)                         what new accounts get
# (Live accounts: deploy/tests/plans-e2e.sh checks the enforced LVE and quota limits.)
# Exit 1 on any mismatch. Root, on the ISPmanager host: deploy/ispmanager/check-plans.sh
set -euo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../.."
M=/usr/local/mgr5/sbin/mgrctl
SQL="select code, price, coalesce(annual_price,0), features from billing_plan
     where service_type='hosting' and is_active order by sort_order"
tmp=$(mktemp); trap 'rm -f "$tmp"' EXIT
deploy/xostingctl compose exec -T postgres psql -U postgres -d billing_db -AtF $'\t' -c "$SQL" > "$tmp"
python3 -I - "$tmp" deploy/ispmanager/plans.tsv "$M" <<'EOF'
import json, subprocess, sys

billing_file, tsv, mgrctl = sys.argv[1:4]
def num(v): return None if v in ("-", "", None) else int(v)

tsv_rows = {}
for line in open(tsv):
    if not line.strip() or line.startswith("#"):
        continue
    (name, sites, mail, dbs, _ftp, _cron, cpu, ram, _io, _np, _ep, backup, disk, inodes) = line.split()
    tsv_rows[name] = dict(sites=num(sites), mailboxes=num(mail), databases=num(dbs), cpu=num(cpu),
                          ram=num(ram), disk=num(disk), inodes=num(inodes), backup=backup == "on")

def preset(name):
    out = subprocess.run([mgrctl, "-m", "ispmgr", "preset.edit", f"elid={name}"],
                         capture_output=True, text=True, check=True).stdout
    kv = dict(l.split("=", 1) for l in out.splitlines() if "=" in l)
    q = num(kv.get("limit_quota"))
    return dict(sites=num(kv.get("limit_webdomains")), mailboxes=num(kv.get("limit_emails")),
                databases=num(kv.get("limit_db")), cpu=num(kv.get("limit_cl_cpu")),
                ram=num(kv.get("limit_cl_pmem")), disk=None if q is None else q // 1024,
                backup=kv.get("backup") == "on")

def fmt(v): return "∞" if v is None else f"{v:,}".replace(",", " ")
bad = []
rows = []
for line in open(billing_file):
    code, price, annual, features = line.rstrip("\n").split("\t")
    f = json.loads(features)
    key = code.removeprefix("hosting-")
    bill = dict(sites=f.get("sites"), mailboxes=f.get("mailboxes"), databases=f.get("databases"),
                cpu=f.get("cpu_percent"), ram=f.get("ram_mb"), disk=f.get("disk_gb"),
                inodes=f.get("inodes"), backup=bool(f.get("backup")))
    t, p = tsv_rows.get(key), preset(key)
    if t is None:
        bad.append(f"{code}: not in plans.tsv")
        continue
    for field in bill:
        if bill[field] != t[field]:
            bad.append(f"{code} {field}: billing {bill[field]} != plans.tsv {t[field]}")
        if field in p and p[field] != t[field]:
            bad.append(f"{code} {field}: preset {p[field]} != plans.tsv {t[field]}")
    rows.append([code, f"{float(price):,.0f}", f"{float(annual) / 12:,.0f}", f"{bill['disk']} GB",
                 f"{bill['cpu']}%", f"{bill['ram']} MB", fmt(bill["sites"]), fmt(bill["databases"]),
                 fmt(bill["mailboxes"]), fmt(bill["inodes"]), "yes" if bill["backup"] else "no"])

head = ["plan", "UZS/mo", "UZS/mo yearly", "disk", "CPU", "RAM", "sites", "DBs", "mailboxes",
        "inodes", "backup"]
w = [max(len(str(r[i])) for r in rows + [head]) for i in range(len(head))]
for r in [head] + rows:
    print("  ".join(str(c).ljust(w[i]) for i, c in enumerate(r)))
codes = [r[0] for r in rows]
print(f"\nsold hosting plans: {', '.join(codes)}")
if "express" in tsv_rows and "hosting-express" in codes:
    bad.append("express is sold")
print("\n".join(["", "MISMATCH:"] + bad) if bad else "billing = plans.tsv = ISPmanager presets: OK")
sys.exit(1 if bad else 0)
EOF
