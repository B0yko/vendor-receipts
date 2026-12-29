"""The batch runner (lane L5): the one command behind make batch / eval / holdout / smoke / one.

  python3 -m app.run --cases FILE --out FILE [--only id,url,...] [--concurrency N] [--wall-cap S] [--runs-dir DIR]
                     [--submit DIR]
  python3 -m app.run --cases FILE --from-jsonl FILE [--submit DIR]  # rebuild exports without running research

Single-wave batches stop new model calls at start + cap + 60s. At a product's cap + 120s, or Ctrl-C,
the coordinator saves finished verdicts and marks unfinished cases before exiting without joining workers.

Cases: CSV with a url column (the blind file: id,url,product,vendor; quoted fields and a BOM are fine), JSONL
({"url", "id"?, "product"?, "vendor"?} per line), or one URL per line (# comments allowed). A missing id is the slug.
Each case's hints {"id", "product", "vendor"} go to research_fn(url, deadline=..., hints=...); the id lands in
verdict["id"].
RUN_ID (env) or a timestamp names runs/<run_id>/; each product runs in runs/<run_id>/<slug>/ with its own deadline
(start + wall cap). Each verdict is appended to --out as it completes (locked, flushed). --out is truncated first,
except with --only, which replaces just the selected cases' lines. At the end: <out stem>.csv and <out stem>.full.csv
in input order, and runs/<run_id>/manifest.json (git hash and dirty flag, model id, LLM_*_EXTRA values, DISCONFIRM,
JUDGE_VIEWS, AUDIT, wall cap, concurrency, start/end, mode, per step n/median/max seconds; per case seconds, overall,
error, tool_calls, llm_calls, capped, receipts kept/rejected, disconfirmation, audit, steps). Progress goes to stderr:
"[3/10] <slug> Yellow 412s (research 220 · check 4 · disconfirm 60 · judge 110 · audit 0)".
--submit DIR: Stackgini's submission, DIR/stackgini-verdicts.csv (id,url,product,vendor,overall,green_flags,
yellow_flags,red_flags,reasoning; input order; product and vendor from the input when given) and DIR/traces/<id>.md.
RECEIPTS_FAKE=1 swaps research for tests/fixtures/research/<slug>.json (RECEIPTS_FIXTURES overrides the folder).
Concurrency: --concurrency or CONC (default 8); wall cap: --wall-cap or WALL_CAP (default 1200 s).
"""
import argparse, concurrent.futures as cf, csv, datetime, io, json, math, os, statistics, subprocess, sys, time

from app import ledger, model, pipeline
from app.out import writer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _unique(value, seen):
    # Generated suffixes occupy names too: a, a, a-2 must not share a result or run directory.
    n = seen.get(value, 0) + 1
    candidate = value if n == 1 else f"{value}-{n}"
    while candidate in seen:
        n += 1
        candidate = f"{value}-{n}"
    seen[value] = n
    seen.setdefault(candidate, 1)
    return candidate


def read_cases(path):
    """-> [{"url", "id", "slug", "product", "vendor"}] in file order. Ids default to the slug; a repeated slug or id
    gets -2, -3 so run folders and trace files never collide."""
    with open(path, encoding="utf-8-sig", newline="") as f:
        text = f.read()
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    raw = []
    if lines and lines[0].startswith("{"):
        for ln in lines:
            d = json.loads(ln)
            if not isinstance(d, dict) or not isinstance(d.get("url"), str) or not d["url"].strip():
                raise ValueError(f"{path}: expected an object with a nonempty URL (case {len(raw) + 1})")
            raw.append({k: str(d[k]).strip() if d.get(k) is not None else ""
                        for k in ("url", "id", "product", "vendor")})
    elif lines and "url" in [c.strip().lower() for c in next(csv.reader([lines[0]]))]:
        # Skip only the preamble. Quoted cells may span lines beginning with '#'.
        source = io.StringIO(text)
        while True:
            pos = source.tell()
            line = source.readline()
            if not line or (line.strip() and not line.lstrip().startswith("#")):
                source.seek(pos)
                break
        for r in csv.DictReader(source, strict=True):
            r = {(k or "").strip().lower(): (v or "").strip() for k, v in r.items() if isinstance(v, str) or v is None}
            raw.append({k: r.get(k, "") for k in ("url", "id", "product", "vendor")})
    else:
        raw = [{"url": ln, "id": "", "product": "", "vendor": ""} for ln in lines]
    cases, slugs, ids = [], {}, {}
    for c in raw:
        if not c["url"]:
            raise ValueError(f"{path}: missing URL (case {len(cases) + 1})")
        s = _unique(ledger.slug(c["url"]), slugs)
        cases.append({"url": c["url"], "id": _unique(c["id"] or s, ids), "slug": s, "product": c["product"],
                      "vendor": c["vendor"]})
    return cases


def hints_of(case):
    return {"id": case["id"], "product": case.get("product", ""), "vendor": case.get("vendor", "")}


def select(cases, only):
    """--only: comma-separated ids, urls or slugs (urls compare by slug, so scheme and www. do not matter)."""
    if not only:
        return cases
    want = {w.strip() for w in only.split(",") if w.strip()}
    keys = want | {ledger.slug(w) for w in want}
    return [c for c in cases if c["id"] in want or c["url"] in want or c["slug"] in keys
            or ledger.slug(c["url"]) in keys]


def fake_research_fn(url, deadline=None, hints=None):
    d = os.environ.get("RECEIPTS_FIXTURES") or os.path.join(ROOT, "tests", "fixtures", "research")
    path = os.path.join(d, ledger.slug(url) + ".json")
    with open(path, encoding="utf-8") as f:
        r = json.load(f)
    r["url"] = url
    return r


def git_state():
    try:
        h = subprocess.run(["git", "-C", ROOT, "rev-parse", "--short", "HEAD"], capture_output=True, text=True,
                           timeout=10).stdout.strip()
        dirty = bool(subprocess.run(["git", "-C", ROOT, "status", "--porcelain", "--untracked-files=no"],
                                    capture_output=True, text=True, timeout=10).stdout.strip())
        return {"commit": h or None, "dirty": dirty}
    except (OSError, subprocess.SubprocessError):
        return {"commit": None, "dirty": None}


def llm_extras():
    """The provider extras (reasoning effort and similar) per endpoint; only *_EXTRA values, never a key."""
    return {k: v for k, v in sorted(os.environ.items()) if k.startswith("LLM_") and k.endswith("_EXTRA")}


def check_paths(cases_path, out, submit):
    """Refuse collisions before truncating a source file, including CSV companions."""
    csv_path = os.path.splitext(out)[0] + ".csv"
    paths = [out, csv_path, writer.full_path(csv_path)]
    if submit:
        paths.append(os.path.join(submit, writer.SUBMIT_CSV))
    if cases_path:
        paths.append(cases_path)
    for i, path in enumerate(paths):
        for other in paths[:i]:
            if (os.path.realpath(path) == os.path.realpath(other)
                    or os.path.exists(path) and os.path.exists(other) and os.path.samefile(path, other)):
                raise ValueError(f"input and output paths must be distinct: {path} and {other}")


def positive_int(value):
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("concurrency must be positive")
    return n


def positive_seconds(value):
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("wall cap must be finite and positive")
    return seconds


def _load_lines(path, *, strict=False):
    out = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for n, ln in enumerate(f, 1):
                if not ln.strip():
                    continue
                try:
                    verdict = json.loads(ln)
                    if not isinstance(verdict, dict) or not (verdict.get("id") or verdict.get("url")):
                        raise ValueError
                except ValueError:
                    if strict:
                        raise ValueError(f"{path}:{n}: invalid verdict; refusing to rewrite") from None
                    print(f"warning: skipping invalid verdict at {path}:{n}", file=sys.stderr)
                    continue
                out.append(verdict)
    return out


def _key(v):
    """A verdict's case key: its id (every verdict since L5-2 carries one), else the slug of its url."""
    return v.get("id") or ledger.slug(v.get("url", ""))


STAT_KEYS = ("tool_calls", "llm_calls", "capped", "receipts_kept", "receipts_rejected", "disconfirmation", "audit",
             "steps")


def steps_text(v):
    st = (v.get("stats") or {}).get("steps") or {}
    parts = [f"{k} {round(x)}" for k, x in st.items() if x is not None]
    return f" ({' · '.join(parts)})" if parts else ""


def steps_overview(verdicts):
    """Per step over the cases that reached it: n, median and max wall seconds (where the wall cap goes)."""
    out = {}
    for k in pipeline.STEPS:
        xs = sorted(x for x in (((v.get("stats") or {}).get("steps") or {}).get(k) for v in verdicts) if x is not None)
        if xs:
            out[k] = {"n": len(xs), "median": round(statistics.median(xs), 1), "max": xs[-1]}
    return out


def case_record(case, v):
    st = v.get("stats") or {}
    return {"id": case["id"], "url": case["url"], "slug": case["slug"], "seconds": v.get("seconds"),
            "overall": v.get("overall"), "reliability": v.get("reliability"), "error": v.get("error"),
            **{k: st.get(k) for k in STAT_KEYS}, "trace": v.get("trace")}


NO_VERDICT = "No verdict: the run did not finish for this product."
WALL_ERROR = "wall cap reached; partial research is in its run dir"


def unfinished(case, error):
    v = pipeline.error_verdict(case["url"], error)
    v.update(hints_of(case), trace="")
    if error == NO_VERDICT:
        v.update(reasoning=NO_VERDICT, reasons=[])
    return v


def export(cases, lines, out, submit, fill_missing=False):
    """Join by case id in input order. An errored rerun cannot displace a valid verdict."""
    best = {}
    for v in lines:
        key = _key(v)
        if not v.get("error") or key not in best or best[key].get("error"):
            best[key] = v
    rows = [(c, best[c['id']] if c['id'] in best else unfinished(c, NO_VERDICT))
            for c in cases if fill_missing or c['id'] in best]
    stem, _ = os.path.splitext(out)
    writer.write_csv([v for _, v in rows], stem + ".csv")
    if submit:
        csv_path, traces = writer.write_submission(rows, submit)
        print(f"submission: {csv_path} ({len(rows)} rows of {len(cases)} cases), {len(traces)} traces in "
              f"{os.path.join(submit, 'traces')}", file=sys.stderr, flush=True)


def run_cases(cases, out, concurrency=8, wall_cap=1200, run_id=None, runs_dir="runs", research_fn=None,
              replace_only=False, all_cases=None, submit=None):
    """Runs `cases`, appends verdicts to `out`, writes the CSVs, the manifest and (with `submit`) the submission;
    returns the verdicts of `cases` in input order."""
    run_id = run_id or os.environ.get("RUN_ID") or datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    if research_fn is None and os.environ.get("RECEIPTS_FAKE") == "1":
        research_fn = fake_research_fn
    all_cases = all_cases or cases
    if run_id in (".", "..") or os.path.basename(run_id) != run_id:
        raise ValueError("RUN_ID must be a single directory name")
    run_root = os.path.join(runs_dir, run_id)
    os.makedirs(run_root, exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    selected = {c["id"] for c in cases}
    kept = [v for v in _load_lines(out, strict=True) if _key(v) not in selected] if replace_only else []
    with open(out, "w", encoding="utf-8") as f:
        f.writelines(writer.jsonl_line(v) + "\n" for v in kept)
    started, t0 = datetime.datetime.now().isoformat(timespec="seconds"), time.time()
    results, pending, starts = {}, {}, {}
    workers = max(1, int(concurrency))

    def one(c, start):
        try:
            v = pipeline.check_vendor(c["url"], os.path.join(run_root, c["slug"]), deadline=start + wall_cap,
                                      research_fn=research_fn, hints=hints_of(c))
        except Exception as e:  # noqa: BLE001 (check_vendor catches its own; this guards the disk writes)
            v = pipeline.error_verdict(c["url"], f"{type(e).__name__}: {e}")
            v.update({"trace": "", "run_id": run_id, "seconds": round(time.time() - start, 1),
                      "mode": model.mode(), "model": model.model_id()})
        v["id"] = c["id"]
        return v

    def record(c, v):
        writer.append_jsonl(v, out)
        results[c['id']] = v
        err = f" error: {v['error']}" if v.get('error') else ''
        print(f"[{len(results)}/{len(cases)}] {c['slug']} {v.get('overall')} {round(v.get('seconds') or 0)}s"
              f"{steps_text(v)}{err}", file=sys.stderr, flush=True)

    def record_unfinished(c, msg):
        start = starts.get(c['id'])
        v = unfinished(c, msg)
        v.update(run_id=run_id, seconds=round(time.time() - start, 1) if start is not None else 0,
                 mode=model.mode(), model=model.model_id(), stats={'capped': msg == WALL_ERROR})
        record(c, v)

    previous_stop = os.environ.pop('MODEL_HARD_STOP', None)
    if workers >= len(cases):
        os.environ['MODEL_HARD_STOP'] = str(t0 + wall_cap + 60)
    else:
        print('warning: multiple waves; MODEL_HARD_STOP unset (per-product deadlines still apply)', file=sys.stderr)
    ex = cf.ThreadPoolExecutor(max_workers=workers)
    exit_code = None
    todo = iter(cases)
    try:
        while True:
            # Dispatch only into free slots: queued products do not spend their wall budget waiting.
            while len(pending) < workers and (c := next(todo, None)) is not None:
                start = starts[c['id']] = time.time()
                pending[ex.submit(one, c, start)] = c
            if not pending:
                break
            limit = min(starts[c['id']] for c in pending.values()) + wall_cap + 120
            ready, _ = cf.wait(pending, timeout=max(0, limit - time.time()), return_when=cf.FIRST_COMPLETED)
            for future in ready:
                record(pending[future], future.result())
                del pending[future]
            now = time.time()
            for future, c in list(pending.items()):
                if now >= starts[c['id']] + wall_cap + 120 and not future.done():
                    record_unfinished(c, WALL_ERROR)
                    del pending[future]
                    workers -= 1  # this thread may never return; other products keep their own deadline
                    exit_code = 0
    except KeyboardInterrupt:
        exit_code = 130
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
        if exit_code is None:
            os.environ.pop('MODEL_HARD_STOP', None)
            if previous_stop is not None:
                os.environ['MODEL_HARD_STOP'] = previous_stop
    if exit_code is not None:
        # SIGINT can arrive between the successful JSONL append and its in-memory bookkeeping.
        results.update((_key(v), v) for v in _load_lines(out) if _key(v) in selected)
        for future, c in pending.items():
            if c['id'] not in results and future.done() and not future.cancelled():
                try:
                    record(c, future.result())
                except KeyboardInterrupt:
                    exit_code = 130
        for c in cases:
            if c['id'] not in results:
                record_unfinished(c, 'interrupted by user' if exit_code == 130 else NO_VERDICT)
    ordered = [results[c["id"]] for c in cases]
    # CSVs hold every verdict in --out (kept lines from earlier runs too), in the order of the full case list.
    export(all_cases, kept + ordered, out, submit)
    stem, _ = os.path.splitext(out)
    manifest = {"run_id": run_id, "git": git_state(), "model": model.model_id(), "mode": model.mode(),
                "llm_extra": llm_extras(), "disconfirm": os.environ.get("DISCONFIRM", "1"),
                "judge_views": os.environ.get("JUDGE_VIEWS", ""), "audit": os.environ.get("AUDIT", "1"),
                "single_view_below": pipeline.SINGLE_VIEW_BELOW, "wall_cap": wall_cap, "concurrency": int(concurrency),
                "out": out, "submit": submit, "start": started,
                "end": datetime.datetime.now().isoformat(timespec="seconds"), "seconds": round(time.time() - t0, 1),
                "steps": steps_overview(ordered), "cases": [case_record(c, results[c["id"]]) for c in cases]}
    with open(os.path.join(run_root, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    errors = sum(1 for v in ordered if v.get("error"))
    print(f"done {len(ordered)} cases in {manifest['seconds']}s, {errors} errors; {out}, {stem}.csv, "
          f"{os.path.join(run_root, 'manifest.json')}", file=sys.stderr, flush=True)
    if exit_code is not None:
        os._exit(exit_code)  # executor threads may be stuck; interpreter shutdown would join them
    return ordered


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--cases", required=True)
    dest = ap.add_mutually_exclusive_group(required=True)
    dest.add_argument("--out")
    dest.add_argument("--from-jsonl", help="rebuild exports from saved verdicts; do not run any product")
    ap.add_argument("--only", default="")
    ap.add_argument("--concurrency", type=positive_int, default=os.environ.get("CONC") or 8)
    ap.add_argument("--wall-cap", type=positive_seconds, default=os.environ.get("WALL_CAP") or 1200)
    ap.add_argument("--runs-dir", default=os.environ.get("RUNS_DIR") or "runs")
    ap.add_argument("--submit", default="", help="write DIR/stackgini-verdicts.csv and DIR/traces/<id>.md")
    a = ap.parse_args(argv)
    try:
        return execute(a, ap)
    except (OSError, ValueError, csv.Error) as exc:
        ap.error(str(exc))


def execute(a, ap):
    check_paths(a.cases, a.out or a.from_jsonl, a.submit)
    all_cases = read_cases(a.cases)
    cases = select(all_cases, a.only)
    if not cases:
        print(f"no cases selected from {a.cases}" + (f" with --only {a.only}" if a.only else ""), file=sys.stderr)
        return 2
    if a.from_jsonl:
        if not os.path.isfile(a.from_jsonl):
            ap.error("--from-jsonl must name an existing verdict file")
        export(cases, _load_lines(a.from_jsonl), a.from_jsonl, a.submit, fill_missing=True)
        return 0
    run_cases(cases, a.out, a.concurrency, a.wall_cap, runs_dir=a.runs_dir, replace_only=bool(a.only),
              all_cases=all_cases, submit=a.submit or None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
