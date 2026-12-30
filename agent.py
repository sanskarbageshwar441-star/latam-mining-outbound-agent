#!/usr/bin/env python3
"""
FlytBase outbound agent
Input : config/brief.json (a target vertical and a reference account)
Output: runs/<time>/ with accounts.csv, contacts.csv, briefs, emails and report.html

The AI (Claude, through the Claude Code command line) searches and writes.
Plain Python decides: it scores accounts, opens the source pages, and blocks weak emails.

  python3 agent.py                     full run
  python3 agent.py --accounts 2        smaller run
  python3 agent.py --resume            continue the latest run where it stopped
  python3 agent.py --resume --rewrite  continue, and write all emails again
      add --only "NAME, NAME"          write emails only for these people (works with --demo too)
  python3 agent.py --demo              write 3 fresh emails live from the latest research
"""
import argparse, csv, datetime as dt, difflib, html, json, os, re, shutil, subprocess, sys, tempfile, threading, time, unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/130 Safari/537.36"
MODEL = os.environ.get("AGENT_MODEL", "sonnet")
LOCK = threading.Lock()
RUN = None


# ---------- small helpers ----------
def load(p): return json.loads(Path(p).read_text(encoding="utf-8"))
def save(name, data): (RUN / name).write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
def plain(s): return unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()

def log(stage, status, message, **extra):
    row = {"time": dt.datetime.now().isoformat(timespec="seconds"), "stage": stage, "status": status, "message": message, **extra}
    with LOCK:
        with open(RUN / "run_log.jsonl", "a", encoding="utf-8") as f: f.write(json.dumps(row, ensure_ascii=False) + "\n")
        mark = {"ok": "  +", "wall": "  !", "drop": "  -", "info": "   "}.get(status, "   ")
        print(f"{row['time'][11:]} {mark} [{stage}] {message}", flush=True)

def fill(template, **values):
    text = (ROOT / "prompts" / template).read_text(encoding="utf-8")
    for k, v in values.items():
        text = text.replace("{{" + k + "}}", v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, indent=1))
    left = re.findall(r"\{\{\w+\}\}", text)
    if left: raise ValueError(f"{template}: nothing given for {left}")
    return text

def find_json(text):
    """Take the first complete JSON object out of a reply."""
    for m in re.finditer(r"\{", text):
        try: return json.JSONDecoder().raw_decode(text[m.start():])[0]
        except ValueError: continue
    raise ValueError("no JSON in the reply")

def ask(stage, prompt, web=True, need=None, tries=2, minutes=12):
    """One AI call. It can only search and read web pages, nothing else on this computer."""
    exe = shutil.which("claude")
    if not exe: sys.exit("Claude Code is not installed. Install it, run `claude` once and sign in.")
    cmd = [exe, "-p", "--output-format", "json", "--model", MODEL,
           "--disallowedTools", "Bash,Edit,Write,NotebookEdit,Task" + ("" if web else ",WebSearch,WebFetch")]
    if web: cmd += ["--allowedTools", "WebSearch,WebFetch"]
    last = ""
    for n in range(1, tries + 1):
        start = time.time()
        try:
            with tempfile.TemporaryDirectory() as empty:
                r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, cwd=empty, timeout=minutes * 60)
            out = json.loads(r.stdout)
            if isinstance(out, list): out = [x for x in out if x.get("type") == "result"][-1]
            if out.get("is_error"): raise RuntimeError(str(out.get("result"))[:200])
            data = find_json(out["result"])
            if need and need not in data: raise ValueError(f"reply has no '{need}'")
            with LOCK:
                with open(RUN / "ai_calls.jsonl", "a", encoding="utf-8") as f:
                    f.write(json.dumps({"stage": stage, "seconds": round(time.time() - start), "prompt": prompt, "reply": out["result"]}, ensure_ascii=False) + "\n")
            return data
        except subprocess.TimeoutExpired: last = f"no answer in {minutes} minutes"
        except (ValueError, RuntimeError, KeyError, IndexError) as e: last = f"{type(e).__name__}: {e}"
        log(stage, "wall", f"AI call failed (try {n} of {tries}): {last}")
        if re.search(r"log ?in|signed in|authenticat", last, re.I): sys.exit("Open Terminal, type `claude`, sign in, then run this again with --resume.")
    return None


# ---------- source checker: Python opens the page itself ----------
PAGES = {}
def page_text(url):
    """Returns (state, text). state: ok, dead, blocked."""
    if not re.match(r"https?://", url or ""): return "dead", ""
    if url in PAGES: return PAGES[url]
    if "linkedin.com" in url: res = ("blocked", "")          # we do not scrape LinkedIn
    else:
        with tempfile.NamedTemporaryFile() as tmp:
            r = subprocess.run(["curl", "-sL", "--compressed", "--max-time", "25", "--max-filesize", "20000000", "-A", UA, "-o", tmp.name,
                                "-w", "%{http_code} %{content_type}", "--", url], capture_output=True, text=True)
            code, _, kind = r.stdout.partition(" ")
            raw = Path(tmp.name).read_bytes()
        if code in ("404", "410"): res = ("dead", "")
        elif code != "200" or "pdf" in kind or len(raw) < 500: res = ("blocked", "")
        else:
            t = raw.decode("utf-8", "ignore")
            t = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", t)
            t = html.unescape(re.sub(r"(?s)<[^>]+>", " ", t))
            res = ("ok", plain(re.sub(r"\s+", " ", t)))
            if len(res[1]) < 400: res = ("blocked", "")      # page is drawn by script, nothing to read
    PAGES[url] = res
    return res

def numbers(s):
    out = set()
    for n in re.findall(r"\d[\d.,]*", s or ""):
        n = re.sub(r"[.,]+$", "", n)
        out.add(re.sub(r"[.,]", "", n).lstrip("0") or "0")
    return out

def company_words(company):
    skip = {"sa", "minera", "mineracao", "compania", "company", "mining", "group", "grupo", "corporation", "corp", "ltd", "limited", "inc", "the", "de", "del", "la", "y", "and", "plc", "spa", "resources", "minerals"}
    w = [x for x in re.findall(r"[a-z0-9]+", plain(re.sub(r"\(.*?\)", " ", company))) if x not in skip and len(x) > 1]
    return w or re.findall(r"[a-z0-9]+", plain(company))

def check_fact(fact, company, site):
    """checked: Python found it on the page. unread: page exists but blocks robots or is a PDF. failed: not there."""
    state, text = page_text(fact.get("url"))
    if state == "dead": return "failed", "link does not open"
    if state == "blocked": return "unread", "page could not be read by the checker"
    names = company_words(company) + [w for w in re.findall(r"[a-z]{4,}", plain(site))]
    if not any(re.search(rf"\b{re.escape(w)}\b", text) for w in names): return "failed", "page does not mention the company or site"
    want = {n for n in numbers(fact.get("claim")) if len(n) > 1}
    missing = want - numbers(text)
    if missing: return "failed", f"numbers not on the page: {', '.join(sorted(missing))}"
    return "checked", ""


# ---------- stage 1: accounts ----------
def stage_accounts(brief):
    if (RUN / "accounts.json").exists(): return load(RUN / "accounts.json")
    log("1 accounts", "info", f"Looking for {brief['accounts_to_find']} companies like {brief['reference_account']}")
    data = ask("1 accounts", fill("1_accounts.txt", target_vertical=brief["target_vertical"], reference_account=brief["reference_account"],
               angle=brief["angle"], accounts_to_find=str(brief["accounts_to_find"]), exclude=", ".join(brief["exclude_companies"])), need="accounts", minutes=20)
    if not data: sys.exit("Stage 1 failed. See run_log.jsonl.")
    weights = {k: v for k, v in load(ROOT / "config/icp_weights.json").items() if not k.startswith("_")}
    keep, seen = [], set()
    for a in data["accounts"]:
        name = plain(a.get("company"))
        hit = next((why for x, why in brief["exclude_companies"].items() if re.search(rf"\b{re.escape(plain(x))}\b", name)), None)
        if hit: log("1 accounts", "drop", f"{a['company']}: {hit}"); continue
        if not name or name in seen: continue
        seen.add(name)
        total = 0
        with ThreadPoolExecutor(6) as ex:
            states = dict(zip(weights, ex.map(lambda k: page_text((a.get("criteria", {}).get(k) or {}).get("url"))[0], weights)))
        for k, w in weights.items():
            c = a.setdefault("criteria", {}).setdefault(k, {"score": 0, "evidence": "", "url": ""})
            try: s = max(0, min(3, int(c.get("score") or 0)))
            except (TypeError, ValueError): s = 0
            c["source"] = states[k]
            if states[k] == "dead": s = 0                    # no working link, no points
            c["score"] = s
            total += w * s / 3
        a["icp_score"] = round(total)
        keep.append(a)
    keep.sort(key=lambda a: -a["icp_score"])
    for i, a in enumerate(keep, 1):
        a["rank"] = i
        log("1 accounts", "ok", f"{i:>2}. {a['company']} ({a['site']}, {a['country']}, {a['mineral']}) score {a['icp_score']}")
    save("accounts.json", keep)
    return keep


# ---------- stage 2: contacts ----------
def title_points(c):
    t = plain(c.get("title"))
    p = {"site": 3, "operations": 3, "hse": 3}.get(c.get("function"), 0)
    p += {"C-level": 2, "VP": 3, "Director": 3, "Manager": 1}.get(c.get("seniority"), 0)
    if re.search(r"general manager|gerente general|site director|mine manager|gerente de mina|diretor|director|vice|head", t): p += 1
    return p

def stage_contacts(brief, a):
    data = ask("2 contacts", fill("2_contacts.txt", company=a["company"], site=a["site"], country=a["country"], goal=brief["goal"]), need="contacts")
    if not data: return []
    if data.get("wall"): log("2 contacts", "wall", f"{a['company']}: {data['wall']}")
    people = sorted([c for c in data["contacts"] if c.get("name") and c.get("title")], key=lambda c: -title_points(c))
    good, functions = [], set()
    for c in people:
        if len(good) >= brief["contacts_per_account"]: break
        if c.get("function") == "operations" and "operations" in functions and any(x.get("function") not in functions for x in people): continue   # prefer a mix of jobs
        c.update(company=a["company"], site=a["site"], country=a["country"], mineral=a["mineral"])
        if c.get("email") and plain(c["email"]) not in page_text(c.get("email_source_url"))[1]:
            log("2 contacts", "drop", f"{c['name']}: email removed, not found on the page given"); c["email"] = ""
        state, text = page_text(c.get("source_url"))
        parts = [w for w in re.findall(r"[a-z]+", plain(c["name"])) if len(w) > 2]
        on_page = state == "ok" and len(parts) > 1 and parts[0] in text and any(w in text for w in parts[1:])
        if state == "dead" or (state == "ok" and not on_page):
            log("2 contacts", "drop", f"{c['name']}: name is not on the source page"); continue
        v = ask("2 contacts", fill("2b_contact_check.txt", name=c["name"], title=c["title"], company=a["company"], site=a["site"], country=a["country"], source_url=c["source_url"]), need="verdict")
        if not v: continue
        c["check"] = v
        if v["verdict"] in ("outdated", "wrong"):
            log("2 contacts", "drop", f"{c['name']}, {c['title']}: {v['reason']}"); continue
        c["status"] = "verified" if on_page and v["verdict"] == "confirmed" else "check by hand"
        good.append(c); functions.add(c.get("function"))
        log("2 contacts", "ok", f"{c['name']}, {c['title']}, {a['company']} ({c['status']})")
    if not good: log("2 contacts", "wall", f"{a['company']}: no contact passed the checks")
    return good


# ---------- stage 3: research ----------
def stage_research(brief, a):
    data = ask("3 research", fill("3_research.txt", company=a["company"], site=a["site"], country=a["country"], mineral=a["mineral"], angle=brief["angle"]), need="facts", minutes=15)
    if not data: return None
    kept = []
    for i, f in enumerate(data["facts"], 1):
        f["check"], f["check_note"] = check_fact(f, a["company"], a["site"])
        if f["check"] == "failed": log("3 research", "drop", f"{a['company']} {f.get('id')}: {f['check_note']}")
        else: kept.append(f)
    data["dropped"] = [f for f in data["facts"] if f["check"] == "failed"]
    data["facts"] = kept
    data["company"] = a["company"]
    log("3 research", "ok" if kept else "wall", f"{a['company']}: {len(kept)} facts kept, {len(data['dropped'])} dropped")
    return data


# ---------- stage 4: emails ----------
BANNED = ["hope this finds you", "came across", "revolutioni", "cutting-edge", "cutting edge", "game-changer", "game changer", "synergy", "leverage", "unlock", "reach out", "reaching out", "impressive", "\u2014", "\u2013"]

# No manager answers a stranger about these. Python takes such facts out before the AI writes, and checks the draft again.
TOUCHY = r"\b(died|deaths?|killed|fatal\w*|injur\w+|accidents?|rescued|overturned|collided|gave way|caught fire|collapse|investigation|inquiry|court|judges?|lawsuit|fined|protests?|blockades?)\b"

def email_problems(e, c, facts, fb, others):
    """Rules that do not need an AI. An empty list means the draft is clean."""
    en, loc = e.get("body_english") or "", e.get("body_local") or ""
    out, words = [], len(en.split())
    if not 70 <= words <= 110: out.append(f"English version is {words} words, keep it 80 to 100")
    if re.search(r"[\[{<]\s*[A-Za-z_ ]+\s*[\]}>]", en + loc + str(e.get("subject_local"))): out.append("it still has a placeholder")
    out += [f'remove "{b}"' for b in BANNED if b in en.lower() or b in loc.lower()]
    hook = next((f for f in facts if f["id"] == e.get("hook_fact_id")), None)
    proof = next((f for f in fb["customers"] if f["id"] == e.get("flytbase_fact_id")), None)
    if not hook: out.append("hook_fact_id is not one of the facts given")
    if re.search(TOUCHY, plain(en) + " " + plain((hook or {}).get("claim"))): out.append("do not use an accident, an investigation or a court case, open with another fact")
    if not proof: out.append("flytbase_fact_id is not one of the customers given")
    elif plain(proof["customer"]) not in plain(en): out.append(f"name the customer {proof['customer']}")
    allowed = set()
    for f in facts + fb["customers"] + fb["what_it_does"]: allowed |= numbers(f["claim"]) | numbers(f.get("date"))
    for f in facts: allowed |= set(re.findall(r"\d{4}", f.get("date") or ""))
    allowed |= numbers(c["title"] + c["site"]) | set(re.findall(r"\d{4}", c.get("in_role_since") or "")) | {str(n) for n in range(1, 11)} | {"24", "247"}
    for name, body in (("English", en), (c["language"], loc)):
        bad = numbers(body) - allowed
        if bad: out.append(f"{name} version has numbers that are not in the facts: {', '.join(sorted(bad))}")
    names = company_words(c["company"]) + re.findall(r"[a-z0-9]{3,}", plain(c["site"]))
    if not any(w in plain(en) for w in names): out.append("name the company or the site")
    if "?" not in en: out.append("end with a question")
    long = lambda t: {plain(x).strip() for x in re.split(r"(?<=[.?!])\s+", t) if len(x.split()) >= 9}
    copied = [f for f in fb["customers"] if long(en) & long(f["claim"])]
    if copied: out.append("the customer sentence is copied from our notes, say it in your own words")
    for o in others:
        if long(en) & long(o["body_english"]): out.append(f"a full sentence is the same as in the email for {o['name']}, write a new one")
        same = difflib.SequenceMatcher(None, plain(en), plain(o["body_english"])).ratio()
        if same > 0.62: out.append(f"too similar to the email for {o['name']} ({same:.0%}), use another opening and another idea")
    return out

def stage_email(brief, c, research, others, fb):
    """Up to 3 rounds of 2 drafts. Code checks the rules, one AI call checks facts, another reads it as the buyer."""
    facts = research["facts"]
    usable = [f for f in facts if not re.search(TOUCHY, plain(f["claim"]))] or facts
    c["language"] = "Portuguese (Brazil)" if plain(c["country"]) in ("brazil", "brasil") else "Spanish"
    used = [f"{o['hook_fact_id']}: {o['body_english'][:160]}" for o in others if o["company"] == c["company"]]
    person = {k: c.get(k) for k in ("name", "title", "function", "company", "site", "country", "in_role_since")}
    proven = [f"{f['id']} ({f.get('date') or 'no date'}): {f['claim']}" for f in facts] + [f["claim"] for f in fb["customers"] + fb["what_it_does"]]
    proven.append(f"The sender is {brief['sender_name']} from FlytBase. FlytBase is software that flies drones from docks on a schedule. It has published a case study about every customer named here.")
    if c.get("in_role_since"): proven.append(f"{c['name']} started as {c['title']} in {c['in_role_since']}")
    feedback, best = "", None
    for attempt in range(1, 4):
        r = ask("4 emails", fill("4_email.txt", contact=person, facts=[{k: f.get(k) for k in ("id", "claim", "date")} for f in usable],
                angle_link=str(research.get("angle_link", "")), already_uses_drones=str(research.get("already_uses_drones", "unknown")),
                capabilities=[{k: f[k] for k in ("id", "claim")} for f in fb["what_it_does"]],
                flytbase_facts=[{k: f[k] for k in ("id", "customer", "best_for", "claim")} for f in fb["customers"]],
                used_hooks="\n".join(used) or "none", feedback=feedback, language=c["language"], country=c["country"],
                country_note=brief.get("country_notes", {}).get(c["country"], "none known")), web=False, need="drafts", minutes=6)
        drafts = {d["draft"]: d for d in (r or {}).get("drafts", []) if d.get("draft") in ("A", "B") and d.get("body_english") and d.get("body_local")}
        if not drafts: continue
        shown = "\n\n".join(f"DRAFT {k}\nSubject: {d.get('subject_english')}\n{d['body_english']}" for k, d in drafts.items())
        jobs = {"facts": ("4b_factcheck.txt", dict(facts="\n".join(proven), drafts=shown)),
                "reader": ("4c_reader.txt", dict(title=c["title"], company=c["company"], country=c["country"], drafts=shown))}
        with ThreadPoolExecutor(2) as ex:
            res = {k: ex.submit(ask, "4 emails", fill(t, **v), False, None, 2, 5) for k, (t, v) in jobs.items()}
            checked, reader = (res["facts"].result(), res["reader"].result())
        notes = []
        for k, e in drafts.items():
            e["problems"] = email_problems(e, c, facts, fb, others)
            wrong = (checked or {}).get(k)
            if wrong is None: e["problems"].append("the fact check did not run")
            else: e["problems"] += [f"not supported: {x}" for x in wrong]
            verdict = (reader or {}).get(k) or {}
            try: e["reply_score"] = int(verdict.get("score") or 0)
            except (TypeError, ValueError): e["reply_score"] = 0
            if c["country"] in brief.get("country_notes", {}) and re.search(r"no pilot|without (a |any )?pilot|pilot-free|nobody (has to |needs to )?(travel|go|be)|no one (has to |needs to )?(travel|go|be)|sin piloto|nadie (tenga|tiene|viaj)", e["body_english"] + " " + e["body_local"], re.I):
                e["problems"].append(f"{c['country']} rule: do not promise flights without a pilot or without people on site")
            if verdict.get("fits_any_mine") is True: e["problems"].append("it would also fit another mine")
            e["reader_fix"] = verdict.get("fix", "")
            e.update({x: c.get(x) for x in ("name", "title", "company", "site", "country", "language", "email", "linkedin_url", "in_role_since", "status")}, attempts=attempt)
            e["result"] = "passed" if not e["problems"] and e["reply_score"] >= 3 else "needs a human look"
            if best is None or (len(e["problems"]), -e["reply_score"]) < (len(best["problems"]), -best["reply_score"]): best = e
            notes.append(f"Draft {k} (score {e['reply_score']}/5):\n{e['body_english']}\nFix: " + "; ".join(e["problems"] + [e["reader_fix"]]))
        if best["result"] == "passed": break
        log("4 emails", "info", f"{c['name']}: round {attempt} sent back, best draft {best['reply_score']}/5 ({'; '.join(best['problems']) or best['reader_fix']})"[:420])
        feedback = "\nYOUR LAST TWO DRAFTS WERE SENT BACK. Write two better ones, keep what worked.\n" + "\n\n".join(notes) + "\n"
    if best:
        best["body_local"] = best["body_local"].strip() + f"\n\n{brief['sender_name']}\n{brief['sender_company']}"
        best["body_english"] = best["body_english"].strip() + f"\n\n{brief['sender_name']}\n{brief['sender_company']}"
        log("4 emails", "ok" if best["result"] == "passed" else "wall", f"{c['name']} ({c['company']}): {best['result']}, reply score {best['reply_score']}/5, round {best['attempts']}")
    else: log("4 emails", "wall", f"{c['name']}: no email written")
    return best

def write_emails(brief, contacts, research, fb, emails, on_new=lambda: None):
    """Companies run side by side. People at the same company run one after another, so their emails differ."""
    groups = {}
    for c in contacts:
        if c["company"] in research and not any(e["name"] == c["name"] and e["company"] == c["company"] for e in emails): groups.setdefault(c["company"], []).append(c)
    def company(people):
        for c in people:
            with LOCK: others = list(emails)
            e = stage_email(brief, c, research[c["company"]], others, fb)
            if e:
                with LOCK: emails.append(e); on_new()
    with ThreadPoolExecutor(3) as ex: list(ex.map(company, groups.values()))
    return emails

def add_extras(c):
    """LinkedIn link and start date. A link is kept only when it is a real profile link from a search result."""
    if "in_role_since" in c: return
    x = ask("2 contacts", fill("2c_contact_extra.txt", name=c["name"], title=c["title"], company=c["company"], country=c["country"]), minutes=6) or {}
    url = x.get("linkedin_url") or ""
    c["linkedin_url"] = url if re.match(r"https?://([a-z]+\.)?linkedin\.com/in/[^/\s]+", url) else ""
    c["linkedin_seen_as"] = x.get("linkedin_seen_as", "") if c["linkedin_url"] else ""
    c["in_role_since"] = x.get("in_role_since", "") if page_text(x.get("in_role_url"))[0] != "dead" else ""
    try: new = (dt.date.today() - dt.date.fromisoformat(c["in_role_since"][:7] + "-01")).days < 200
    except ValueError: new = False
    c["signal"] = "new in the job" if new else ""
    log("2 contacts", "ok", f"{c['name']}: LinkedIn {'found' if c['linkedin_url'] else 'not found'}{', new in the job since ' + c['in_role_since'] if new else ''}")


# ---------- output files ----------
def write_csv(name, rows, cols):
    with open(RUN / name, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, cols, extrasaction="ignore"); w.writeheader(); w.writerows(rows)

def write_outputs(brief, accounts, contacts, research, emails):
    write_csv("accounts.csv", [{**a, **{k: f"{v['score']}/3 | {v['evidence']} | {v['url']}" for k, v in a["criteria"].items()}} for a in accounts],
              ["rank", "company", "site", "country", "mineral", "icp_score", "why_like_reference"] + [k for k in load(ROOT / "config/icp_weights.json") if not k.startswith("_")])
    write_csv("contacts.csv", contacts, ["name", "title", "seniority", "function", "company", "site", "country", "status", "signal", "in_role_since", "linkedin_url", "email", "source_url", "source_date"])
    write_csv("emails.csv", emails, ["name", "title", "company", "site", "country", "status", "linkedin_url", "email", "subject_local", "body_local", "subject_english", "body_english", "hook_fact_id", "capability_id", "flytbase_fact_id", "why_this_hook", "reply_score", "attempts", "result", "problems"])
    h = lambda s: html.escape(str(s if s is not None else ""))
    link = lambda u: f'<a href="{h(u)}">source</a>' if re.match(r"https?://", u or "") else ""
    fb = {f["id"]: f for f in load(ROOT / "config/flytbase_facts.json")["customers"]}
    logs = [json.loads(x) for x in (RUN / "run_log.jsonl").read_text(encoding="utf-8").splitlines()]
    o = [f"""<!DOCTYPE html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Outbound agent run {h(RUN.name)}</title>
<style>body{{font:16px/1.55 system-ui,sans-serif;max-width:980px;margin:40px auto;padding:0 20px;color:#1c2321;background:#fff}}h1{{font-size:28px}}h2{{font-size:21px;margin-top:44px;border-top:1px solid #ccd3cf;padding-top:20px}}h3{{margin:28px 0 6px}}table{{border-collapse:collapse;width:100%;font-size:14px}}td,th{{text-align:left;vertical-align:top;padding:7px 8px;border-bottom:1px solid #dfe5e2}}.mail{{background:#f4f7f5;padding:16px 18px;margin:10px 0;white-space:pre-wrap}}.small{{font-size:14px;color:#55605b}}.wall{{color:#9a3412}}.scroll{{overflow-x:auto}}a{{color:#0b6b57}}</style>
<h1>Outbound agent: live run output</h1><p>Vertical: {h(brief['target_vertical'])}<br>Reference account: {h(brief['reference_account'])}<br>Run: {h(RUN.name)}, model: {h(MODEL)}</p>
<h2>1. Accounts, ranked</h2><div class="scroll"><table><tr><th>#<th>Company<th>Site<th>Mineral<th>Score<th>Why it fits, with sources</tr>"""]
    for a in accounts:
        ev = "<br>".join(f"<b>{h(k.replace('_', ' '))}</b> {v['score']}/3: {h(v['evidence'])} {link(v['url'])}" for k, v in a["criteria"].items() if v["score"])
        o.append(f"<tr><td>{a['rank']}<td>{h(a['company'])}<td>{h(a['site'])}, {h(a['country'])}<td>{h(a['mineral'])}<td>{a['icp_score']}<td>{h(a['why_like_reference'])}<br><span class=small>{ev}</span></tr>")
    o.append("</table></div><h2>2. Contacts</h2><div class=scroll><table><tr><th>Name<th>Job<th>Company<th>Status<th>LinkedIn or email<th>Source</tr>")
    for c in contacts:
        li = f'<a href="{h(c["linkedin_url"])}">LinkedIn</a>' if re.match(r"https?://", c.get("linkedin_url") or "") else ""
        o.append(f"<tr><td>{h(c['name'])}<td>{h(c['title'])}<td>{h(c['company'])}<td>{h(c['status'])}{'<br><b>' + h(c['signal']) + '</b> since ' + h(c['in_role_since']) if c.get('signal') else ''}<td>{li} {h(c.get('email')) or ('' if li else 'not public')}<td>{link(c.get('source_url'))} {h(c.get('source_date'))}</tr>")
    o.append("</table></div><h2>3. Research</h2>")
    for r in research.values():
        o.append(f"<h3>{h(r['company'])}</h3><p>{h(r.get('angle_link'))}</p><p class=small>Already uses drones: {h(r.get('already_uses_drones'))}. Not found: {h(r.get('not_found'))}</p><div class=scroll><table>")
        o += [f"<tr><td>{h(f['id'])}<td>{h(f.get('date'))}<td>{h(f['claim'])} {link(f['url'])}<td class=small>{'checked by code' if f['check'] == 'checked' else 'page not readable by code'}</tr>" for f in r["facts"]]
        o.append("</table></div>")
    o.append("<h2>4. Emails</h2>")
    for e in emails:
        facts = {f["id"]: f for f in research.get(e["company"], {}).get("facts", [])}
        hook, pf = facts.get(e.get("hook_fact_id"), {}), fb.get(e.get("flytbase_fact_id"), {})
        o.append(f"<h3>{h(e['name'])}, {h(e['title'])}, {h(e['company'])}</h3><p class=small>{h(e['result'])}. Reply score {e['reply_score']}/5, round {e['attempts']}.{' Open points: ' + h('; '.join(e['problems'])) if e['problems'] else ''}</p>"
                 f"<div class=mail><b>{h(e.get('subject_local'))}</b>\n\n{h(e['body_local'])}</div><div class=mail><b>{h(e.get('subject_english'))}</b>\n\n{h(e['body_english'])}</div>"
                 f"<p class=small>Hook: {h(hook.get('claim'))} {link(hook.get('url'))}<br>Why: {h(e.get('why_this_hook'))}<br>Proof: {h(pf.get('claim'))} {link(pf.get('url'))}</p>")
    o.append("<h2>5. Where the agent hit a wall or threw something out</h2><p class=small>Nothing is deleted here. Lines from earlier versions stay, so a person can be listed below and still have an email that passes now. Section 4 shows the current result.</p><div class=scroll><table>")
    o += [f"<tr><td class=small>{h(x['time'][5:16].replace('T', ' '))}<td>{h(x['stage'])}<td class={'wall' if x['status'] == 'wall' else 'small'}>{h(x['message'])}</tr>" for x in logs if x["status"] in ("wall", "drop")]
    o.append("</table></div></html>")
    (RUN / "report.html").write_text("\n".join(o), encoding="utf-8")


# ---------- run ----------
def latest():
    runs = sorted(p for p in (ROOT / "runs").glob("2*") if (p / "accounts.json").exists())
    if not runs: sys.exit("No earlier run found. Start with: python3 agent.py")
    return runs[-1]

def main():
    global RUN
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--accounts", type=int, help="how many of the ranked accounts to work")
    ap.add_argument("--resume", action="store_true", help="continue the latest run")
    ap.add_argument("--rewrite", action="store_true", help="with --resume: write all emails again")
    ap.add_argument("--demo", action="store_true", help="write 3 fresh emails from the latest research")
    ap.add_argument("--only", default="", help="names, separated by commas: write emails only for these people")
    args = ap.parse_args()
    only = [plain(n).strip() for n in args.only.split(",") if n.strip()]
    chosen = lambda x: any(n in plain(x["name"]) for n in only)
    brief, fb = load(ROOT / "config/brief.json"), load(ROOT / "config/flytbase_facts.json")
    if args.accounts: brief["accounts_to_work"] = args.accounts
    (ROOT / "runs").mkdir(exist_ok=True)

    if args.demo:
        src = latest()
        contacts, research = load(src / "contacts.json"), load(src / "research.json")
        RUN = ROOT / "runs" / ("demo-" + dt.datetime.now().strftime("%Y%m%d-%H%M%S")); RUN.mkdir()
        picked, seen = [], set()
        for c in sorted(contacts, key=lambda c: c["status"] != "verified"):
            if c["company"] not in seen and c["company"] in research: picked.append(c); seen.add(c["company"])
        picked = (picked + [c for c in contacts if c not in picked and c["company"] in research])[:3]
        if only: picked = [c for c in contacts if chosen(c) and c["company"] in research]
        print("Writing to:"); [print(f"  {c['name']}, {c['title']}, {c['company']}") for c in picked]; print()
        emails = write_emails(brief, picked, research, fb, [])
        for e in emails: print(f"\n{'=' * 70}\n{e['name']}, {e['title']}, {e['company']}\n\n{e['subject_local']}\n\n{e['body_local']}\n\n--- English ---\n{e['subject_english']}\n\n{e['body_english']}", flush=True)
        save("emails.json", emails)
        return print(f"\n{len(emails)} emails written live. Saved in {RUN}")

    if args.resume: RUN = latest()
    else: RUN = ROOT / "runs" / dt.datetime.now().strftime("%Y%m%d-%H%M%S"); RUN.mkdir()
    print(f"Run folder: {RUN}\n")
    accounts = stage_accounts(brief)
    contacts = load(RUN / "contacts.json") if (RUN / "contacts.json").exists() else []
    research = load(RUN / "research.json") if (RUN / "research.json").exists() else {}
    emails = load(RUN / "emails.json") if (RUN / "emails.json").exists() else []
    if args.rewrite: emails = [e for e in emails if only and not chosen(e)]     # with --only, everyone else keeps their email
    emails = [e for e in emails if "reply_score" in e]

    # Work down the ranked list until enough accounts have both contacts and facts.
    tried = set(load(RUN / "tried.json")) if (RUN / "tried.json").exists() else set()
    def work(a): return a, stage_contacts(brief, a), stage_research(brief, a)
    while True:
        done = [a for a in accounts if a["company"] in research]
        todo = [a for a in accounts if a["company"] not in tried and a["icp_score"] >= brief["min_icp_score"]][: max(0, brief["accounts_to_work"] - len(done))]
        if not todo: break
        with ThreadPoolExecutor(3) as ex:
            for a, people, r in ex.map(work, todo):
                tried.add(a["company"])
                if people and r and r["facts"]:
                    contacts += people; research[a["company"]] = r
                else: log("1 accounts", "wall", f"{a['company']}: skipped, trying the next account on the list")
                save("contacts.json", contacts); save("research.json", research); save("tried.json", sorted(tried))

    with ThreadPoolExecutor(4) as ex: list(ex.map(add_extras, contacts))
    save("contacts.json", contacts)
    write_emails(brief, contacts, research, fb, emails, lambda: save("emails.json", emails))
    order = {a["company"]: a["rank"] for a in accounts}
    emails.sort(key=lambda e: order.get(e["company"], 99)); save("emails.json", emails)
    write_outputs(brief, accounts, contacts, research, emails)
    print(f"\nDone. {len(accounts)} accounts, {len(contacts)} contacts, {len(emails)} emails ({sum(e['result'] == 'passed' for e in emails)} passed).\nOpen: {RUN / 'report.html'}")

if __name__ == "__main__":
    main()
