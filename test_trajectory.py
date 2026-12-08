"""Offline regression tests, including the frozen 8 December 2026 arithmetic check."""
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path
import unittest
import trajectory as tr


def inspect(rows, cutoff):
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(tr.SCHEMA)
        tr.replay(db, rows, tr.month(cutoff))
        return db.execute("""select m.month,o.name,side,n,p,share,change_pp,breadth,status
                             from monthly_metrics m join objects o on o.id=m.object_id
                             order by 1,2,3""").fetchall()


class ReplayTests(unittest.TestCase):
    def test_late_filing_cannot_rewrite_earlier_metrics(self):
        rows=[[str(i),f"2025-{i:02d}-05",f"2025-{i:02d}-01","A","Test issuer","BUY","Self","1K"]
              for i in range(1,12)]
        later=rows+[["99","2025-11-08","2025-04-01","Late filer","Test issuer","BUY","Spouse","1K"]]
        cutoff=date(2025,11,30)
        a,b=inspect(rows,cutoff),inspect(later,cutoff)
        self.assertEqual([r for r in a if r[0]<"2025-11"],[r for r in b if r[0]<"2025-11"])
        self.assertNotEqual(a,b)

    def test_dedup_union_dropout_and_history(self):
        rows=[["1","2025-01-12","2025-01-01","P","Unmapped","BUY","Self","1K"]]
        members=tr.GROUPS["Public energy financing"]
        for j in range(3):
            rows.append([str(j+2),"2025-02-12","2025-02-01","P",members[j%2],"BUY","Self","1K"])
        rows.append(["5","2025-02-12","2025-02-01","P",members[0],"SELL","Self","1K"])
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(tr.SCHEMA); tr.replay(db,rows,tr.month(date(2025,7,31)))
            def check(month):
                return db.execute("""select n,p,breadth,participants_both_sides_union from monthly_metrics
                    where object_id=0 and side='BUY' and month=?""",(month,)).fetchone()
            self.assertEqual(check("2025-04"),(1,0,2,1))
            self.assertEqual(check("2025-07"),(0,1,0,0))

    def test_baseline_and_threshold(self):
        self.assertEqual(tr.classify(3,0,4,1,5,True),"emerging")
        self.assertEqual(tr.classify(3,0,4,1,5,False),"insufficient")
        self.assertEqual(tr.classify(0,3,-4,2,0,True),"falling")
        self.assertEqual(tr.classify(2,0,5,1,5,True),"sparse")

    def test_frozen_energy_fixture(self):
        rows,run,_=tr.load(Path(__file__).with_name("capitoltrades.sqlite"))
        if run["sample_sha256"]!="0a6c5897427620ee50ea1ff85e8178cde681b5d05d995f731e3cc5bbd03b5d38":
            self.skipTest("Reference check belongs to the 2026-12-08 snapshot")
        # Include all filers for the global denominators, without replaying unrelated objects.
        members=set(tr.GROUPS["Public energy financing"])
        rows=[r if r[4] in members else [*r[:4],"Other",*r[5:]] for r in rows if r[1]<'2026-12']
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(tr.SCHEMA);tr.replay(db,rows,tr.month(date(2026,11,30)))
            result=db.execute("""select p,prior_den,n,den,prior_breadth,breadth,change_pp
                 from monthly_metrics where month='2026-11' and object_id=0 and side='BUY'""").fetchone()
            self.assertEqual(result[:6],(4,70,5,48,3,2))
            self.assertAlmostEqual(result[6],100*(5/48-4/70))


if __name__=="__main__":
    unittest.main()

