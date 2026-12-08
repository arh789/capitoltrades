"""Offline Capitol Trades replay. See README for definitions and limitations."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from statistics import median
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parent
RULE = "breadth-v1"
GROUPS = {
    "Public energy financing": ["BLACK BELT ENERGY GAS DISTRICT", "CALIFORNIA COMMUNITY CHOICE FINANCING AUTHORITY", "PUBLIC ENERGY AUTHORITY OF KENTUCKY"],
    "Chip design and manufacturing": ["Advanced Micro Devices Inc", "Intel Corp", "Micron Technology Inc", "NVIDIA Corporation", "Texas Instruments Inc"],
    "Defence procurement": ["General Dynamics Corp", "Lockheed Martin Corp", "Northrop Grumman Corp", "RTX Corp"],
    "Health insurance": ["Centene Corp", "Cigna Corp", "Elevance Health Inc", "Humana Inc", "Unitedhealth Group Inc"],
}
def compact(v):
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"), allow_nan=False)

def now():
    return datetime.now(timezone.utc).isoformat()

def month(d):
    return d.year*12+d.month-1

def label(m):
    return f"{m//12:04}-{m%12+1:02}"

def parse_date(s):
    s = " ".join(s.split()).replace("Sept ", "Sep ")
    try:
        return datetime.strptime(s, "%d %b %Y").date()
    except ValueError:
        return None

def read_snapshot(path):
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as c:
        c.row_factory=sqlite3.Row
        c.execute("BEGIN")
        run=c.execute("select * from collection_runs order by id desc limit 1").fetchone()
        if not run or run["status"]!="successful" or run["page_limit"] is not None:
            raise ValueError("A successful full collection is required")
        rows=[(k,(u,v)) for k,u,v in c.execute("select trade_id,detail_url,payload from trades order by trade_id")]
        digest=sha256(json.dumps(rows,ensure_ascii=False).encode()).hexdigest()
        if digest!=run["sample_sha256"] or len(rows)!=run["advertised"] or len(rows)!=run["distinct_ids"]:
            raise ValueError("Source does not match full-run snapshot; use a matching preserved database")
    return rows, dict(run)

def load(path):
    rows, run = read_snapshot(path)
    trades=[]; excluded=Counter()
    for k,(url,raw) in rows:
        s=json.loads(raw); pub=parse_date(s["published_display"]); td=parse_date(s["traded_display"])
        if s["type"] not in ("BUY","SELL"):
            excluded["non_buy_sell"]+=1; continue
        if not pub:
            excluded["unresolved_publication"]+=1; continue
        if not td: excluded["included_without_trade_date"]+=1
        # Retain reported owner; politician is a filer, not necessarily the trader.
        trades.append([k,pub.isoformat(),td.isoformat() if td else "",s["politician"].splitlines()[0],
                       s["issuer"].splitlines()[0],s["type"],s["owner"],s["size"]])
    return trades,dict(run),dict(excluded)

def pct(n,d):
    return 100*n/d if d else None

def classify(n,p,diff,base,share,ready):
    if not ready or diff is None or base is None: return "insufficient"
    if max(n,p)<3: return "sparse"
    if n>p and diff>=2 and share>base and (n-p>=2 or diff>=4):
        return "emerging" if p==0 else "rising"
    if p>n and diff<=-2 and share<base and (p-n>=2 or diff<=-4):
        return "falling"
    return "no alert"

SCHEMA="""
create table analysis_runs(started text, ended text, status text, metadata text, error text);
create table objects(id integer primary key, kind text, name text, members text);
create table evidence(trade_id text primary key,published text,traded text,profile text,issuer text,side text,owner text,size text);
create index evidence_pub on evidence(published,issuer,side);
create table monthly_metrics(month text, object_id int, side text, status text,
 n int,p int,den int,prior_den int,share real,change_pp real,baseline_share real,
 breadth int,prior_breadth int,entrants int,exits int,first_seen_profiles int,
 trades int,dates int,top_profile text,top_fraction real,without_top_delta_pp real,
 median_lag_days real,current_by_trade_date int,prior_by_trade_date int,
 participants_both_sides_union int,delta_count int,accel_pp real,
 primary key(month,object_id,side));
create table episodes(id integer primary key, object_id int,side text,direction text,
 first_month text,last_active_month text,ended_month text,confirmed_month text,
 peak_month text,peak_change_pp real,status text);
"""

def replay(c,rows,cut):
    first=min(month(date.fromisoformat(r[1])) for r in rows)
    start=first+1  # conservative: first observed month might be incomplete
    if cut<start: raise ValueError("No complete observation month")
    months=list(range(start,cut+1))
    issuer_names=sorted({r[4] for r in rows}); objects=[("issue",g,v) for g,v in GROUPS.items()]+[("issuer",i,[i]) for i in issuer_names]
    ids=defaultdict(list); buckets=defaultdict(list); whole=defaultdict(set); debut={}; profile_first={}; history=defaultdict(dict)
    lag={}; traded_m={}
    for o,(_,name,members) in enumerate(objects):
        for i in members: ids[i].append(o)
    c.executemany("insert into objects values(?,?,?,?)",[(o,ty,n,compact(v)) for o,(ty,n,v) in enumerate(objects)])
    c.executemany("insert into evidence values(?,?,?,?,?,?,?,?)",rows)
    # Index by disclosure month. No row with a later disclosure enters an earlier cutoff.
    for r in rows:
        k,pub,td,who,issuer,side,owner,size=r
        day=date.fromisoformat(pub); m=month(day)
        if td:
            d=date.fromisoformat(td); lag[k]=(day-d).days; traded_m[k]=month(d)
        whole[m,side].add(who)
        for o in ids[issuer]:
            buckets[o,side,m].append(r); debut[o]=min(m,debut.get(o,m))
            key=(o,side,who); profile_first[key]=min(m,profile_first.get(key,m))
    ui=[]; epi={}; open_eps={}; peaks={}; last_delta={}; all_known=defaultdict(list)
    for m in months:
        batch=[]; cards=[]
        for o,obj in enumerate(objects):
            if debut.get(o,cut+1)>m: continue
            both=set()
            for side in ("BUY","SELL"):
                both.update(r[3] for j in range(max(start,m-2),m+1) for r in buckets.get((o,side,j),()))
            for side in ("BUY","SELL"):
                key=(o,side)
                # Dates in initial partial month are usable for first-seen history only.
                cur=[r for j in range(max(start,m-2),m+1) for r in buckets.get((o,side,j),())]
                prior=[r for j in range(max(start,m-5),m-2) for r in buckets.get((o,side,j),())]
                a={r[3] for r in cur}; b={r[3] for r in prior}
                den=set().union(*(whole[j,side] for j in range(max(start,m-2),m+1)))
                pd=set().union(*(whole[j,side] for j in range(max(start,m-5),m-2)))
                sh=pct(len(a),len(den)); ps=pct(len(b),len(pd)); diff=None if sh is None or ps is None else sh-ps
                hist=history[key]
                base_vals=[hist[j] for j in range(m-3,start+1,-3) if hist.get(j) is not None]
                base=median(base_vals) if base_vals else None
                status=classify(len(a),len(b),diff,base,sh,m-start>=5 and m-debut[o]>=3)
                hist[m]=sh
                counts=Counter(r[3] for r in cur); top=sorted(counts,key=lambda x:(-counts[x],x))[0] if counts else None
                removed={top} if top else set()
                d1=pct(len(a-removed),len(den-removed)); d0=pct(len(b-removed),len(pd-removed))
                without=None if d0 is None or d1 is None else d1-d0
                lags=[lag[r[0]] for r in cur if r[0] in lag]
                breadth=len({r[4] for r in cur}); oldbreadth=len({r[4] for r in prior})
                all_known[key].extend(buckets.get((o,side,m),()))
                # Carry forward late filings while their trade dates fall in the last six months.
                all_known[key]=[r for r in all_known[key] if traded_m.get(r[0],-1)>=max(start,m-5)]
                tc=len({r[3] for r in all_known[key] if m-2<=traded_m[r[0]]<=m})
                tp=len({r[3] for r in all_known[key] if m-5<=traded_m[r[0]]<=m-3})
                accel=None if diff is None or last_delta.get((key,m-3)) is None else diff-last_delta[key,m-3]
                last_delta[key,m]=diff
                row=(label(m),o,side,status,len(a),len(b),len(den),len(pd),sh,diff,base,breadth,oldbreadth,len(a-b),len(b-a),
                     sum(profile_first[o,side,x]>=max(start,m-2) for x in a-b),len(cur),len({r[2] for r in cur if r[2]}),
                     top,counts[top]/len(cur) if top else None,without,median(lags) if lags else None,tc,tp,len(both),len(a)-len(b),accel)
                batch.append(row)
                direction="up" if status in ("emerging","rising") else "down" if status=="falling" else None
                eid=open_eps.get(key)
                if eid and epi[eid][3]!=direction:
                    epi[eid][6]=label(m);epi[eid][-1]="closed";open_eps.pop(key);eid=None
                if direction:
                    if not eid:
                        eid=len(epi)+1;open_eps[key]=eid
                        epi[eid]=[eid,o,side,direction,label(m),label(m),None,None,label(m),diff,"open"];peaks[eid]=m
                    e=epi[eid];e[5]=label(m)
                    if m-peaks[eid]>=3 and e[7] is None:e[7]=label(m)
                    if abs(diff)>abs(e[9]):e[8:10]=[label(m),diff]
                # Compact dashboard rows; zero periods after debut are retained.
                cards.append([o,side,status,len(a),len(b),round(sh,2) if sh is not None else None,
                              round(diff,2) if diff is not None else None,breadth,oldbreadth,len(den),len(pd),epi[eid][4] if direction else None,
                              round(base,2) if base is not None else None,round(without,2) if without is not None else None,len(a-b),len(b-a)])
        if batch:c.executemany("insert into monthly_metrics values("+",".join("?"*len(batch[0]))+")",batch)
        ui.append(cards)
    c.executemany("insert into episodes values(?,?,?,?,?,?,?,?,?,?,?)",epi.values())
    return {"months":[label(m) for m in months],"objects":objects,"frames":ui,"trades":rows}

def build(src,out):
    src,out=Path(src).resolve(),Path(out).resolve()
    html=out.parent/"dashboard.html"; manifest=out.parent/"trajectory_run.json"
    if out in (src,html,manifest) or src in (html,manifest):raise ValueError("Overlapping input/output paths")
    if out.exists():
        with closing(sqlite3.connect(out.as_uri()+"?mode=ro",uri=True)) as old:
            if old.execute("pragma application_id").fetchone()[0]!=0x4354524A:raise ValueError("Refusing to overwrite unrelated database")
    if html.exists() and "CT-REPLAY-HTML" not in html.read_bytes()[:250].decode(errors="ignore"):
        raise ValueError("Refusing to overwrite unrelated HTML")
    steps=dict.fromkeys(("source","replay","dashboard","integrity","publish"),"pending")
    md={"status":"running","started":now(),"source":str(src),"rules":RULE,"mapping_sha256":sha256(compact(GROUPS).encode()).hexdigest(),"steps":steps}
    def log():
        work=manifest.with_suffix(".json.tmp")
        work.write_text(json.dumps(md,indent=2),encoding="utf-8");work.replace(manifest)
    log()
    try:
        rows,run,exc=load(src);md.update(source_hash=run["sample_sha256"],source_rows=run["distinct_ids"],source_run=run["id"],exclusions=exc)
        steps["source"]="successful";log()
        cut=month(datetime.fromisoformat(run["ended"]).date())-1
        rows=[r for r in rows if month(date.fromisoformat(r[1]))<=cut]
        mapped=set(sum(GROUPS.values(),[]))
        md.update(data_through=label(cut),replay_rows=len(rows),mapped_rows=sum(r[4] in mapped for r in rows))
        with TemporaryDirectory(dir=out.parent) as tmp:
            tmp=Path(tmp); dest=tmp/"result.sqlite"
            with closing(sqlite3.connect(dest)) as c:
                c.execute("pragma application_id=1129599562")  # CTRJ
                c.executescript(SCHEMA)
                data=replay(c,rows,cut)
                md["metrics"],=c.execute("select count(*) from monthly_metrics").fetchone()
                md["episodes"],=c.execute("select count(*) from episodes").fetchone()
                md["months"]=len(data["months"])
                steps["replay"]="successful";log()
                data["meta"]={k:v for k,v in md.items() if k not in ("steps","status","source")}
                output=(ROOT/"dashboard.template.html").read_text(encoding="utf-8").replace("__DATA__",compact(data).replace("<","\\u003c"))
                (tmp/"dashboard.html").write_text(output,encoding="utf-8")
                steps["dashboard"]="successful";log()
                end=now()
                c.execute("insert into analysis_runs values(?,?,?,?,?)",(md["started"],end,"successful",compact({k:v for k,v in md.items() if k not in ("steps","status")}),None))
                c.commit()
                if c.execute("pragma integrity_check").fetchone()!=("ok",):raise ValueError("Analysis SQLite integrity check failed")
            steps["integrity"]="successful";log()
            md["output_hashes"]={name:sha256(path.read_bytes()).hexdigest() for name,path in [(out.name,dest),(html.name,tmp/"dashboard.html")]}
            dest.replace(out); (tmp/"dashboard.html").replace(html)
        steps["publish"]="successful";md.update(status="successful",ended=now());log()
        print(json.dumps(md,indent=2))
    except BaseException as exc:
        for k,v in steps.items():
            if v=="pending":steps[k]="failed";break
        md.update(status="failed",ended=now(),error=repr(exc)); log();raise

if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("command",choices=["run"]);cli.add_argument("--db",required=True);cli.add_argument("--out",required=True)
    args=cli.parse_args();build(args.db,args.out)

