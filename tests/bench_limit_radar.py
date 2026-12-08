"""Replay one recorded quote window through /state with and without a radar writer.

Run PYTHONPATH=. python tests/bench_limit_radar.py --db data/market.sqlite3.
The source database is opened read-only. All writes use a temporary database.
"""
import argparse
import datetime as dt
import json
import multiprocessing
import sqlite3
import statistics
import tempfile
import time
from contextlib import closing
from pathlib import Path
from urllib.request import urlopen

from market_ladder.core.db import open_database
from market_ladder.core.time_utils import SHANGHAI
from market_ladder.limit.engine import Radar
from market_ladder.limit.store import flush
from market_ladder.workbench.server import make_server


def load_window(path):
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        for day, in db.execute("SELECT DISTINCT day FROM sprite_ticks ORDER BY day DESC"):
            stamp=dt.datetime.fromisoformat(day+"T14:48:00").replace(tzinfo=SHANGHAI).timestamp()
            rows=db.execute("""SELECT symbol,stamp,price FROM sprite_ticks WHERE day=?
                AND stamp BETWEEN ? AND ? ORDER BY stamp""",(day,stamp-12,stamp+48)).fetchall()
            if rows:
                return day,stamp,rows
        raise ValueError("该库缺少 14:48 回放片段")


def writer(path,day,ready,stop):
    symbols=[f"sh{600000+i:06}" for i in range(5000)]
    groups=[{"name":f"板块{i}","kind":"concept","symbols":symbols[i:i+200]} for i in range(0,4800,20)]
    radar=Radar(day,{s:s for s in symbols},groups,{})
    with closing(open_database(path)) as db:
        start=dt.datetime.fromisoformat(day+"T10:00:00").replace(tzinfo=SHANGHAI).timestamp()
        step=0
        while not stop.is_set():
            now=start+step*3
            step+=1
            for i,s in enumerate(symbols):
                hit=i%25==0
                price=11 if hit else 10.01
                q={"symbol":s,"stamp":now,"close":price,"high":price,"upper":11,"previous":10,
                   "source":"回放","book":hit,"down":False,"change":10 if hit else .1,"amount":5e7,"fund":1e6}
                if i%50==1:
                    # Exercise 100 down-limit queues and their turnover windows in the isolated writer.
                    q.update(close=9,high=10,down=True,lower=9,down_book=True,ask=9,
                             sell_fund=60e6 if step<12 else 25e6,amount=5e7+step*2e6,change=-10,vwap=9.3)
                radar.quote(q,now)
            flush(db,radar,radar.snapshot(now))
            ready.set()
            stop.wait(.2)


def sample(port,view,window):
    day,start,rows=window
    times=[]; covers=[]
    for i in range(16):
        until=start+3*i
        latest={s:(t,p) for s,t,p in rows if t<=until}
        fresh={s for s,(t,p) in latest.items() if t>=until-9}
        view[0]={"day":day,"phase":"实盘回放","fresh":len(fresh),"rows":[
            {"symbol":s,"quote":{"price":p,"time":t}} for s,(t,p) in latest.items()],"events":[]}
        for _ in range(12):
            before=time.perf_counter()
            with urlopen(f"http://127.0.0.1:{port}/state",timeout=2) as response:
                frame=json.load(response)
            times.append((time.perf_counter()-before)*1000)
            time.sleep(.008)
        covers.append(frame["fresh"])
    return {"calls":len(times),"p50ms":round(statistics.median(times),3),"p95ms":round(sorted(times)[int(.95*len(times))],3),
            "fresh":covers,"symbols":len(view[0]["rows"])}


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--db",type=Path,required=True)
    window=load_window(parser.parse_args().db)
    with tempfile.TemporaryDirectory() as folder:
        db=Path(folder)/"bench.sqlite3"
        view=[{}]
        server=make_server(0,view,db)
        try:
            sample(server.server_port,view,window)
            before=sample(server.server_port,view,window)
            ready,stop=multiprocessing.Event(),multiprocessing.Event()
            proc=multiprocessing.Process(target=writer,args=(db,window[0],ready,stop))
            proc.start()
            try:
                if not ready.wait(15):
                    raise RuntimeError("压测写入进程未启动")
                after=sample(server.server_port,view,window)
            finally:
                stop.set(); proc.join(10)
                if proc.is_alive():
                    proc.terminate(); proc.join()
            print(json.dumps({"day":window[0],"without":before,"with":after},ensure_ascii=False))
            assert before["fresh"]==after["fresh"] and after["p95ms"]<max(5,before["p95ms"]*1.5)
        finally:
            server.stop_schedule.set(); server.shutdown(); server.server_close()
            for executor in (server.chart_executor,server.details_executor,server.demand_executor):
                executor.shutdown(wait=True)


if __name__=="__main__":
    main()
