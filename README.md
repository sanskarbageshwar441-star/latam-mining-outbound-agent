# FlytBase outbound agent

Input: a target vertical and one reference account (`config/brief.json`).
Output: ranked accounts, real contacts, a research brief per company, and one email per contact.

## How it works
| Step | What the AI does | What plain Python does |
|---|---|---|
| 1. Accounts | Finds mining companies like SQM, with a source for every score | Applies my weights (`config/icp_weights.json`), gives 0 when a link is dead, removes companies that are already FlytBase customers |
| 2. Contacts | Finds site, operations and HSE heads on public pages, their LinkedIn link, and when they started the job | Opens the source page and looks for the name. Then a second AI call tries to prove the person has left |
| 3. Research | Collects dated facts, each with one link | Opens each page and checks that the numbers are there. Facts that fail are thrown out |
| 4. Emails | Writes two drafts per round in Spanish or Portuguese, plus English. One call checks the facts, another reads both as the person receiving them and scores them 1 to 5 | Takes accidents, investigations and court cases out before the AI writes. Blocks placeholders, stock phrases, numbers that are not in the facts, copied sentences, and emails too similar to each other. Sends weak drafts back, up to 3 rounds. An email that still fails is marked for a person to look at, not hidden |

The AI searches and writes. The code decides what is allowed through.

## Run it
Needs Python 3.9+ and Claude Code, signed in. No other packages and no API key.

    python3 agent.py              # full run
    python3 agent.py --accounts 2 # smaller run
    python3 agent.py --resume     # continue the latest run
    python3 agent.py --resume --rewrite  # continue, and write all emails again
    python3 agent.py --demo       # write 3 fresh emails live
    python3 agent.py --demo --only "NAME, NAME, NAME"                  # the same, for the people you name
    python3 agent.py --resume --rewrite --only "NAME"                   # write one email again, keep the others

Change `config/brief.json` to run it for another vertical or another reference account.

## What you get in `runs/<time>/`
- `report.html`: everything on one page, with sources
- `accounts.csv`, `contacts.csv`, `emails.csv`
- `run_log.jsonl`: what was dropped, and where the agent hit a wall
- `ai_calls.jsonl`: every prompt and every reply

## Known limits
- It does not guess email addresses and does not scrape LinkedIn. Many contacts have no public email, so that field stays empty. With a budget I would add Apollo or Clay here.
- PDFs and pages that block robots cannot be checked by the code. Those facts are marked in the report.
- Contacts marked "check by hand" need a person to look before anything is sent.
- It never sends emails. A person approves first.
