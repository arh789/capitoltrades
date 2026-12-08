"""Offline descriptive report. Run: python -B profile_changes.py run
Inspect evidence: python -B profile_changes.py detail --month YYYY-MM --side BUY --profile NAME
Or pass --issuer NAME or --pair ISSUER_A ISSUER_B. No web access or source writes.
"""
import argparse
import json
import sqlite3
from bisect import bisect_left
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import NamedTuple

import trajectory as tr

ROOT = Path(__file__).resolve().parent
REPORT = ROOT / "profile_changes.md"
MANIFEST = ROOT / "profile_changes_run.json"
SIDES = ("BUY", "SELL")
HONEY, VISA = "Honeywell International Inc", "Visa Inc"
FIXTURE = "0a6c5897427620ee50ea1ff85e8178cde681b5d05d995f731e3cc5bbd03b5d38"
MARK = "<!-- capitoltrades:profile-changes:v1 -->"


class Trade(NamedTuple):
    id: str
    pub: str
    traded: str
    who: str
    issuer: str
    side: str
    owner: str
    size: str


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def digest(p):
    return sha256(p.read_bytes()).hexdigest()


def save_text(p, s):
    with NamedTemporaryFile(dir=p.parent, delete=False, mode="w", encoding="utf8", newline="\n") as f:
        f.write(s)
        tmp = Path(f.name)
    try:
        tmp.replace(p)
    finally:
        tmp.unlink(missing_ok=True)


def load_verified():
    m = json.loads((ROOT/"trajectory_run.json").read_text(encoding="utf8"))
    require(m["status"]=="successful" and all(v=="successful" for v in m["steps"].values()), "Incomplete replay manifest")
    db = ROOT/"trajectory.sqlite"
    require(digest(db)==m["output_hashes"][db.name], "Replay database hash mismatch")
    raw, run, _ = tr.load(ROOT/"capitoltrades.sqlite")  # checks the collector's full-snapshot hash
    require(run["sample_sha256"]==m["source_hash"] and run["id"]==m["source_run"], "Collector/replay mismatch")
    with closing(sqlite3.connect(db.as_uri()+"?mode=ro", uri=True)) as c:
        dbrows = sorted(Trade(*r) for r in c.execute("select trade_id,published,traded,profile,issuer,side,owner,size from evidence"))
        months = [v for v, in c.execute("select distinct month from monthly_metrics order by month")]
    require(dbrows==sorted(Trade(*r) for r in raw if r[1][:7]<=m["data_through"]), "Evidence differs from verified collector rows")
    require(len(dbrows)==m["replay_rows"] and len(months)==m["months"] and months[-1]==m["data_through"], "Coverage mismatch")
    first = tr.month(date.fromisoformat(months[0]+"-01"))
    require(months==[tr.label(first+i) for i in range(len(months))] and len(months)>=6, "Need consecutive complete source months")
    return Evidence(dbrows), months, m


class Evidence:
    def __init__(self, rows):
        self.rows = sorted(rows, key=lambda r:(r.pub,r.id))
        self.dates = [r.pub for r in self.rows]
        self.first = {}
        self.debut = {}
        for r in self.rows:
            self.first.setdefault((r.who,r.issuer,r.side), r)
            self.debut.setdefault(r.who, r.pub)

    def window(self, a, b):
        return self.rows[bisect_left(self.dates,a):bisect_left(self.dates,b)]

    def frames(self, m):
        t = tr.month(date.fromisoformat(m+"-01"))
        a,b,c = [tr.label(t+d)+"-01" for d in (-5,-2,1)]
        return Frame(self.window(a,b)),Frame(self.window(b,c)),b,c


class Frame:
    def __init__(self, rows):
        self.profiles = defaultdict(set)
        self.issuers = defaultdict(set)
        self.evidence = defaultdict(list)
        for r in rows:
            self.profiles[r.who,r.side].add(r.issuer)
            self.issuers[r.issuer,r.side].add(r.who)
            self.evidence[r.who,r.issuer,r.side].append(r)


def transitions(ev, prior, cur, start, who, side):
    p = prior.profiles.get((who,side),set())
    n = cur.profiles.get((who,side),set())
    entered = n-p
    new = {i for i in entered if ev.first[who,i,side].pub>=start}
    return new,entered-new,n&p,p-n


def pair_counts(prior, cur, side, bits):
    # Include every pair with shared filers in either window, including pairs that disappeared.
    def masks(f):
        return {i:sum(bits[x] for x in who) for (i,s),who in f.issuers.items() if s==side}
    p,n = masks(prior),masks(cur)
    names = sorted(p.keys()|n.keys())
    values = [(i,p.get(i,0),n.get(i,0)) for i in names]
    counts, examples = Counter(), {}
    for j,(name,a,b) in enumerate(values):
        for k in range(j):
            other,c,d = values[k]
            old,now = a&c,b&d
            if not (old or now):
                continue
            x,y = old.bit_count(),now.bit_count()
            change = y-x
            kind = "up" if change>0 else "down" if change<0 else "flat_same" if old==now else "flat_replaced"
            counts[kind]+=1
            if kind in ("up","down"):
                score=(abs(change),max(x,y))
                if kind not in examples or score>examples[kind][0]:
                    examples[kind]=(score,(other,name),x,y)
    return counts,examples


def hdr(cols):
    return [line(cols),line(["---"]*len(cols))]


def line(values):
    return "| "+" | ".join(str(x).replace("|","\\|").replace("\n"," ") for x in values)+" |"


def names(s):
    return ", ".join(sorted(s)) or "none"


def cite(r):
    return f"[{r.id}](https://www.capitoltrades.com/trades/{r.id}), {r.pub}, {r.owner or 'unspecified'}"


def pair_filers(frame, pair, side):
    return frame.issuers.get((pair[0],side),set()) & frame.issuers.get((pair[1],side),set())


def detail(ev,m,side,*,profile=None,issuer=None,pair=None):
    p,n,b,c = ev.frames(m)
    result={"cutoff":m,"side":side,"current_from":b,"end_exclusive":c,
            "prior_from":tr.label(tr.month(date.fromisoformat(b))-3)+"-01","relationships":[]}
    if profile is not None:
        require(profile in ev.debut and ev.debut[profile]<c,"Unknown or not yet observed reporting profile")
        edges={(profile,i) for i in p.profiles.get((profile,side),set())|n.profiles.get((profile,side),set())}
    elif issuer is not None:
        edges={(w,issuer) for w in p.issuers.get((issuer,side),set())|n.issuers.get((issuer,side),set())}
    else:
        require(pair[0]!=pair[1],"Select two distinct issuers")
        old,new=pair_filers(p,pair,side),pair_filers(n,pair,side)
        result["shared_profiles"]={"prior":sorted(old),"current":sorted(new),"entered":sorted(new-old),"left":sorted(old-new),"stayed":sorted(old&new)}
        edges={(w,i) for w in old|new for i in pair}
    for w,i in sorted(edges):
        key=(w,i,side); old=p.evidence.get(key,[]); new=n.evidence.get(key,[])
        state=("continuing" if old else "first observed" if ev.first[key].pub>=b else "returning") if new else "not observed in current" if old else "neither window"
        result["relationships"].append({"profile":w,"issuer":i,"state":state,"first_observed":ev.first[key]._asdict(),
            "prior":[r._asdict() for r in old],"current":[r._asdict() for r in new]})
    return result


def check_late():
    def trade(id,pub,td,issuer, who="P"):
        return Trade(id,pub,td,who,issuer,"BUY","Self","")
    rows=[trade("1","2024-01-01","2024-01-01","A"),trade("2","2024-04-07","2024-03-08","B"),
          trade("3","2024-06-01","2024-05-01","B"),trade("4","2024-06-15","2024-05-01","A")]
    base=Evidence(rows)
    late=Evidence(rows+[trade("5","2024-07-01","2024-03-01","C"),trade("6","2024-07-01","2024-01-01","B","Q")])
    for kw in ({"profile":"P"},{"issuer":"B"},{"pair":("A","B")}):
        require(detail(base,"2024-06","BUY",**kw)==detail(late,"2024-06","BUY",**kw),"Publication cutoff leak")
    r=detail(late,"2024-07","BUY",profile="P")
    require({x["issuer"]:x["state"] for x in r["relationships"]}=={"A":"returning","B":"continuing","C":"first observed"},"Transition fixture failed")
    # A repeated disclosure of the same edge doesn't manufacture another filer.
    require(len(pair_filers(late.frames("2024-06")[1],("A","B"),"BUY"))==1,"Repeated edge counted twice")


def analyse(ev, months, meta):
    profile_rows=[]
    monthly=[]
    pair_rows=[]
    latest={}
    detail_rows=[]
    bits={who:1<<j for j,who in enumerate(sorted(ev.debut))}
    cutoffs=months[5:]
    for m in cutoffs:
        p,n,b,c=ev.frames(m)
        eligible=sorted(w for w,d in ev.debut.items() if d<c)
        for side in SIDES:
            results={w:tuple(map(len,transitions(ev,p,n,b,w,side))) for w in eligible}
            new,returning,stay,absent=map(sum,zip(*results.values()))
            totals=(new,returning,stay,absent)
            q=sum(bool(p.profiles.get((w,side))) for w in eligible)
            u=sum(bool(n.profiles.get((w,side))) for w in eligible)
            both=sum(bool(p.profiles.get((w,side))) and bool(n.profiles.get((w,side))) for w in eligible)
            require(stay+absent==sum(len(s) for (i,k),s in p.issuers.items() if k==side) and
                    stay+new+returning==sum(len(s) for (i,k),s in n.issuers.items() if k==side),"Profile totals don't reconcile")
            monthly.append(line([m,side,len(eligible),q,u,both,*totals]))
            counts,examples=pair_counts(p,n,side,bits)
            pair_rows.append(line([m,side,counts["up"],counts["down"],counts["flat_same"],counts["flat_replaced"]]))
            if side=="BUY": buys=results
            else:
                for w in eligible:
                    profile_rows.append(line([m,w," / ".join(map(str,buys[w]))," / ".join(map(str,results[w]))]))
            if m==cutoffs[-1]:
                latest[side]=(counts,examples)
                for cat,label in enumerate(("First observed","Returning","Continuing","Not in current")):
                    w=min(results,key=lambda w:(-results[w][cat],w))
                    if not results[w][cat]:continue
                    i=min(transitions(ev,p,n,b,w,side)[cat]);key=(w,i,side)
                    old=p.evidence.get(key,[]);newrows=n.evidence.get(key,[])
                    detail_rows.append(line([side,label,w,results[w][cat],i,cite(ev.first[key]),
                                             cite(old[-1]) if old else "—",cite(newrows[0]) if newrows else "—"]))
    m=cutoffs[-1];p,n,b,c=ev.frames(m)
    focus=[]
    for side in SIDES:
        counts_by_profile={w:tuple(map(len,transitions(ev,p,n,b,w,side))) for w in ev.debut}
        total=sum(x[3] for x in counts_by_profile.values())
        who=min(counts_by_profile,key=lambda w:(-counts_by_profile[w][3],w))
        number=counts_by_profile[who][3]
        if total:
            focus.append(f"- **{side}:** {who}'s reporting profile accounts for {number:,} of {total:,} prior-only issuer relationships ({100*number/total:.1f}%). This is a change in what was disclosed, not a claim about positions held.")
    recent=ev.window(b,c)
    if meta["source_hash"]==FIXTURE:
        filer="Harriet Hageman"
        dated=Counter(r.pub for r in recent if r.who==filer)
        day,obs=dated.most_common(1)[0]
        n_buy,n_sell=(len(transitions(ev,p,n,b,filer,s)[0]) for s in SIDES)
        focus.append(f"- **Publication timing:** {filer}'s profile had {n_buy} first-observed buying relationships and {n_sell} first-observed selling relationships this window. {obs} of its {sum(dated.values())} included disclosures were published on {day}. A shared publication date is not a shared trade date.")
    L=[MARK,"# Congressional disclosure changes by reporting profile","",
       f"**Coverage:** {len(cutoffs)} comparable month-ends ({cutoffs[0]} to {m}); {len(ev.debut):,} distinct reporting profiles, {len(set(r.issuer for r in ev.rows)):,} issuers and {len(ev.rows):,} eligible dated disclosures in the preserved replay evidence, including warm-up history.",
       f"The full collector snapshot contains {meta['source_rows']:,} rows. The replay starts with {months[0]}; its first five cutoffs have fewer than six complete months and are not compared. Earlier dated records can establish a relationship's prior history. Current capture month excluded.",
       "",f"**Latest comparison:** {tr.label(tr.month(date.fromisoformat(b))-3)} through {tr.label(tr.month(date.fromisoformat(b))-1)} versus {b[:7]} through {m}. Read each side separately. Examples below illustrate descriptive changes, not predictions or a screen for misconduct.",
       "","## Reading the latest window","",*focus,"","## Which profiles changed?","",
       "One example per side and relationship state: choose the filer with the most distinct issuers in that state at the latest cutoff, breaking ties by display name, then show their first issuer alphabetically. This illustrates the calculation; high-activity filers are not inherently more informative. IDs are links to disclosures, followed by publication date and reported owner.",
       "",*hdr(["Side","State","Filer","Issuers in state","Example issuer","First in dataset","Last in prior window","First in current window"]),*detail_rows,
       "","## Where did shared participation change?","",
       "For each side, select the issuer pair with the largest rise and largest fall in the **number of shared reporting profiles**. Break ties by larger maximum support, then deterministic issuer traversal. Each row below shows ALL shared filers for that pair in that window and one disclosure per issuer per filer. Overlap is not evidence of coordination.",
       ""]
    for side,(_,examples) in latest.items():
        for cat in ("up","down"):
            if cat not in examples:continue
            _,pair,x,y=examples[cat]
            L += [f"**{side} · {pair[0]} / {pair[1]}: {x} → {y} shared profiles.**","",
                  *hdr(["Window","Reporting profile","First issuer: ID / published / owner","Second issuer: ID / published / owner"])]
            for window,f in (("Prior",p),("Current",n)):
                ws=pair_filers(f,pair,side)
                if not ws:L.append(line([window,"None","—","—"]))
                for w in sorted(ws):
                    L.append(line([window,w,*[cite(f.evidence[w,i,side][0]) for i in pair]]))
            L.append("")
    L+=["## Turnover is not the same as increasing overlap",""]
    if meta["source_hash"]==FIXTURE:
        L+=["November 2026 acceptance check (sales). Exact membership, not just totals:","",
            *hdr(["Issuer(s)","Prior profiles","Current profiles","Stayed"])]
        for i in (HONEY,VISA):
            old=p.issuers[i,"SELL"];new=n.issuers[i,"SELL"]
            require((len(old),len(new),len(old&new))==(4,4,0),f"Regression: {i} seller turnover")
            L.append(line([i,names(old),names(new),len(old&new)]))
        old,new=(pair_filers(f,(HONEY,VISA),"SELL") for f in (p,n))
        require((len(old),len(new),len(old&new))==(2,2,0),"Regression: shared seller membership")
        L.extend([line(["Both",names(old),names(new),len(old&new)]),"",
            "Each issuer's four sellers changed completely. Both windows had two shared sellers, but they were different people. Examples of the two links for each shared filer:","",
            *hdr(["Window","Reporting profile","Honeywell evidence","Visa evidence"])])
        for window,f in (("Prior",p),("Current",n)):
            for w in sorted(pair_filers(f,(HONEY,VISA),"SELL")):
                L.append(line([window,w,cite(f.evidence[w,HONEY,"SELL"][0]),cite(f.evidence[w,VISA,"SELL"][0])]))
    else:
        L+=["See the flat-count / changed-membership column in the full overlap register below; the November 2026 fixture belongs to its original source snapshot."]
    L+=["","## Full monthly comparisons","",
        "A relationship here is one filer × issuer × side, not one trade. First = first observed on this side anywhere in this snapshot; returning = current, absent in prior, observed earlier; continuing = both windows; prior only = not observed in current. Quiet in both windows is not counted as a change. Adjacent cutoffs overlap; do not add monthly counts as independent discoveries.","",
        *hdr(["Cutoff","Side","Profiles seen to date (either side)","Prior active","Current active","Active in both","First","Returning","Continuing","Prior only"]),*monthly,
        "","### All issuer-pair overlaps by month","",
        "Every unordered pair with at least one common filer on the same side in either window is included; zero in both is omitted. One profile reporting many issuers creates many pairs. Up/down = larger/smaller intersection; flat columns distinguish identical from changed membership. These are descriptive counts, not independent signals.","",
        *hdr(["Cutoff","Side","Up","Down","Flat: identical shared filers","Flat: changed shared filers"]),*pair_rows,
        "","## Evidence and reproduction","",
        "Publication dates define visibility; the backfill reconstructs prior cutoffs, not historical first-seen timestamps. No trade in a window does not establish disposal or a holding. Filer names identify reporting profiles, not necessarily the decision-maker. Owner and trade date remain fields on the individual evidence rows. A first observation may reflect short or incomplete earlier coverage.",
        "", "From the Capitol Trades project directory, using the existing Python environment:",
        "", "```powershell", "& 'C:\\Users\\arhal\\anaconda3\\envs\\myenv\\python.exe' -B profile_changes.py run",
        f"""& 'C:\\Users\\arhal\\anaconda3\\envs\\myenv\\python.exe' -B profile_changes.py detail --month {m} --side SELL --pair 'Honeywell International Inc' 'Visa Inc'""",
        f"""& 'C:\\Users\\arhal\\anaconda3\\envs\\myenv\\python.exe' -B profile_changes.py detail --month {m} --side BUY --profile 'Ro Khanna'""",
        "```","","Use --issuer 'display name' for every contributing filer on one issuer. Detail prints the complete supporting trade IDs, reported owners, trade and publication dates for either window, and the first observed evidence for each relevant relationship. Two empty windows are not evidence of a change.",
        "",f"Source snapshot SHA-256: `{meta['source_hash']}`. Replay database SHA-256: `{meta['output_hashes']['trajectory.sqlite']}`.",
        "","## Complete profile register","",
        "Every profile appears on each eligible month-end from its first disclosure on either side, even when inactive. Counts in each cell: **first / returning / continuing / prior only** distinct issuers. Use the detail command above to retrieve the issuer names and IDs behind any row.","",
        *hdr(["Cutoff","Reporting profile","BUY: F / R / C / P","SELL: F / R / C / P"]),*profile_rows]
    return "\n".join(L)+"\n", {"cutoffs":len(cutoffs),"first":cutoffs[0],"last":m,"profiles":len(ev.debut),
        "profile_month_rows":len(profile_rows),"evidence_rows":len(ev.rows),"latest_pair_counts":{s:dict(latest[s][0]) for s in SIDES}}


def main():
    cli=argparse.ArgumentParser(description=__doc__)
    sub=cli.add_subparsers(dest="cmd",required=True)
    sub.add_parser("run")
    d=sub.add_parser("detail");d.add_argument("--month",required=True);d.add_argument("--side",choices=SIDES,required=True)
    g=d.add_mutually_exclusive_group(required=True);g.add_argument("--profile");g.add_argument("--issuer");g.add_argument("--pair",nargs=2)
    args=cli.parse_args()
    if args.cmd=="detail":
        ev,months,_=load_verified()
        require(args.month in months[5:],"Cutoff must have two complete three-month windows")
        wanted=[args.issuer] if args.issuer is not None else args.pair or []
        known={r.issuer for r in ev.rows if r.pub[:7]<=args.month}
        require(set(wanted)<=known,"Unknown issuer(s) at cutoff")
        print(json.dumps(detail(ev,args.month,args.side,profile=args.profile,issuer=args.issuer,pair=args.pair),indent=2))
        return
    if REPORT.exists():
        with REPORT.open(encoding="utf8") as f:require(f.readline().strip()==MARK,"Refusing to replace unrelated report")
    if MANIFEST.exists():
        require(json.loads(MANIFEST.read_text(encoding="utf8")).get("job")=="profile-changes-v1","Refusing to replace unrelated manifest")
    md={"job":"profile-changes-v1","started":tr.now(),"status":"running","steps":dict.fromkeys(("inputs","cutoff_check","report","publish"),"pending")}
    def log():save_text(MANIFEST,json.dumps(md,indent=2)+"\n")
    log()
    try:
        ev,months,meta=load_verified()
        md.update(source_hash=meta["source_hash"],replay_hash=meta["output_hashes"]["trajectory.sqlite"])
        md["steps"]["inputs"]="successful";log()
        check_late();md["steps"]["cutoff_check"]="successful";log()
        txt,counts=analyse(ev,months,meta);md.update(counts)
        md["steps"]["report"]="successful";log()
        save_text(REPORT,txt);md["report_hash"]=digest(REPORT)
        require(md["report_hash"]==sha256(txt.encode("utf8")).hexdigest(),"Published bytes differ")
        md["steps"]["publish"]="successful";md.update(status="successful",ended=tr.now());log()
        print(json.dumps(md,indent=2))
    except BaseException as e:
        for k,v in md["steps"].items():
            if v=="pending":md["steps"][k]="failed";break
        md.update(status="failed",ended=tr.now(),error=repr(e));log();raise


if __name__=="__main__":
    main()
