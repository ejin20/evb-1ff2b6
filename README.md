# EV scanner

A research tool that finds sportsbook prices that beat a fair price taken from a sharp book, shows them on a board in your browser, and grades every flag against the closing line. **It never places bets.** Nothing here is financial advice.

Python 3.9+ with only the standard library, so there is nothing to install.

## Setup (5 minutes)

1. Get a free API key at oddspapi.io (free tier: 250 requests a month).
2. Set it as an environment variable (or paste it into `config.json` as `api_key`):
   - Windows PowerShell: `setx ODDSPAPI_KEY "your-key"`, then open a new PowerShell window
   - Mac/Linux: `export ODDSPAPI_KEY=your-key`
3. Find your leagues and check the books (about 5 requests, once):
   ```
   python evscan.py discover
   ```
   It picks the NFL, NBA and men's college basketball and saves them to `config.json`. Run `python evscan.py discover -v` to see every league if you want others.
4. See what your quota allows:
   ```
   python evscan.py plan
   ```

## Daily use

```
python evscan.py scan --open          # one scan, then open the board
python evscan.py scan --every 240     # rescan every 4 hours while the budget lasts
python evscan.py report --open        # reopen the board without spending requests
python evscan.py export               # ev_data/flags.csv for a spreadsheet
python evscan.py usage                # requests used this month, from OddsPapi
```

Each scan also grades any flags whose games have started. Grading uses OddsPapi's historical odds, which don't count against your quota.

The board (`ev_data/board.html`) has these tabs:
- **Board**: one row per bet, OddsJam-style. If several books or several lines on the same side are +EV, the best one is shown and the rest are listed underneath, with one stake for the group. Sorted by edge or start time, with fair price, suggested stake, how the line has moved, and warnings. On a phone it shows cards instead of a table.
- **Odds**: line shopping. Every book's price on each game's moneyline, main spread and main total, with the best price (after fees) highlighted and its edge against fair.
- **Parlays**: parlays built automatically from the scan, at one book (DraftKings by default), every leg from a different game. *Most likely to hit* (the default) finds the parlays with the highest chance of winning that still pay at least your target (for example +150), using legs that are more likely than not (`likely_min_prob` 0.55 to `likely_max_prob` 0.93) and favouring legs where the book's cut is smallest; it shows the chance, the price and the expected cost per $10. *+EV parlays* uses only +EV legs; *Best use of a parlay boost* also uses near-fair legs and ranks by boosted value. Shows the chance it hits, price vs fair, edge and a small stake (capped at 1% of bankroll).
- **Promos**: the best bets for a bonus bet, a profit boost or a no-sweat bet (see below).
- **Arbs**: arbitrage across your books.
- **Results**: your own bets, then closing line value (CLV) overall and by league, book and bet type. This is how you find out whether the flags are real.
- **How to read**: what each number means.

## Promos, player props, phone alerts and the bet tracker

**Promos tab.** Pick a promo, a book and an amount; it ranks that book's bets by expected value:
- *Bonus bet*: a winning bonus bet pays only the profit, so value = fair chance × (price − 1). "Keeps" is the share you'd expect to turn into cash.
- *Profit boost*: boosted price = 1 + (price − 1) × (1 + boost); value = fair chance × boosted price − 1.
- *No-sweat / second-chance*: a losing bet is refunded as a bonus bet worth "refund worth" (default 70%); value = fair chance × (price − 1) − (1 − fair chance) × (1 − refund worth).

Game lines only, from high-confidence fair prices; part-game winner bets (which can end tied) and anything that looks mispriced are left out. Settings: `bonus_amount` (25), `promo_min_decimal` / `promo_max_decimal` (1.5 / 11).

**Player props.** Priced exactly like game lines, against the sharp book's own prop prices, with looser confidence limits because sharps price props with more margin (`prop_reliable_sharp_vig` 0.065, `prop_low_sharp_limit` 250). They're marked "prop · new" on the board, have their own filter and their own row on the Results tab, and stay out of phone alerts (`alert_props`: false) until the results show they hold up. Turn them off with `include_player_props: false`.

**Phone alerts (free).** Run `python evscan.py alerts setup` (or the **EV Alerts Setup** shortcut). Install the free **ntfy** app, subscribe to the private topic it prints, and you'll get a test alert. After that, every scan sends one alert per *new* high-confidence bet, with the board ID and suggested stake; tapping it opens the bet slip when the book provides a link. `alerts off` turns them off; `alerts setup --new` makes a new topic. Settings: `alert_min_edge` (0.02), `alert_low_confidence` (false).

**Bet tracker.** Log the bets you actually place by their board ID:
```
python evscan.py bets                       # menu: log, settle, results, remove (or the EV Bets shortcut)
python evscan.py bet 512 10 --price +120    # $10 on board ID 512 at +120
python evscan.py bet 512 25 --bonus         # a $25 bonus bet at the board price
python evscan.py settle 3 win               # win, loss, push or void
```
The Results tab's **My bets** section shows cash profit, ROI, expected profit, bonus-bet cash, and your own closing line value (price you got × sharp closing fair probability − 1), filled in automatically as games are graded.

## The request budget

On the free tier, requests are the limiting resource. One scan costs **one request per book per group of up to 3 leagues**. With the default 1 sharp + 5 target books and 3 leagues, that's 6 requests, or about 40 scans a month (team names and market lists are cached for a week).

The scanner checks your real usage before every scan and refuses to start one that would go over `monthly_request_budget` minus `request_reserve`. To scan more often, cut target books down to the ones you actually have accounts with, or upgrade the plan and raise `monthly_request_budget`.

## Settings (`config.json`)

| Setting | Default | Meaning |
|---|---|---|
| `sharp_books` | `["pinnacle"]` | Books used to calculate the fair price. Adding `circasports` averages two sharps (costs 1 more request per scan). |
| `target_books` | DraftKings, FanDuel, BetMGM, Caesars, Fanatics | Books you can bet at. Edit to match your accounts. |
| `min_edge` | 0.02 | Only flag prices at least 2% above fair. |
| `suspicious_edge` | 0.10 | Edges above 10% are marked "check line" and hidden by default. They're usually a mismatched line or a stale price. |
| `reliable_sharp_vig`, `low_sharp_limit` | 0.045, 500 | Flags where the sharp book's margin is above 4.5% or its limit is under $500 are marked low-confidence and hidden by default. They're still logged and graded. |
| `arb_total_stake`, `arb_hours_ahead`, `suspicious_arb` | 100, 168, 0.05 | Arbs tab: stakes shown for a $100 total, games up to a week out, and arbs above 5% get a warning. |
| `devig_method` | `multiplicative` | Or `power`, which assigns more of the margin to longshots. |
| `min_decimal_odds` / `max_decimal_odds` | 1.2 / 6.0 | Skip heavy favourites and longshots, where fair prices are least reliable. |
| `hours_ahead` | 48 | Only games starting in the next 48 hours. |
| `bankroll`, `kelly_multiplier`, `max_stake_pct` | 1000, 0.25, 0.02 | Stake = quarter Kelly, never more than 2% of bankroll. |
| `include_player_props` | true | Player props: no extra requests, since they come in the same responses. See above. |
| `fees` | Kalshi taker fee | Applied when a fee book is a target. Kalshi's rate is assumed at 7% × p × (1−p); check it. |

## How the numbers are calculated

- **Fair probability**: take the sharp book's prices for every side of a market, convert to implied probabilities, and scale them to sum to 100%. Markets where the sharp book is missing a side, suspended, or shows an implausible margin are skipped.
- **Edge** = book price (decimal) × fair probability − 1.
- **Stake** = bankroll × min(Kelly × multiplier, max %), rounded down to the dollar.
- **CLV** = the price when first flagged × the sharp book's fair probability just before the game started − 1. Positive average CLV over a few hundred flags is the evidence that matters. Win/loss records need thousands of bets.

## What is and isn't verified

The code was built from OddsPapi's public v4 documentation (read 2026-11-11) and tested only against a mock server built from those docs (`python tests/run_tests.py`, 65 checks: odds math by hand, budget limits, rate-limit retries, flag logic, grading). The workspace it was written in could not reach the real API, so:

- **Run `discover` first** and read its output. If it can't find a league, use `discover -v` and add the right `tournament_id` to `config.json`.
- **Spread and total lines**: the board shows OddsPapi's market name (for example "Total Points 220.5"). Always confirm the exact line and side on the sportsbook before betting; a spread matched to the wrong side is the classic source of fake edges.
- **Team order**: outcome "1" is shown as the first-listed team and "2" as the second. Check the matchup on the book.
- The free tier's bookmaker coverage for US books hasn't been confirmed; `discover` warns if your plan doesn't list a book.

## Known limitations

- Prices are snapshots. A flag can be gone by the time you open the app; the board shows when each flag was first seen.
- Books limit accounts that consistently beat the closing line.
- Massachusetts: sports contracts on Kalshi face an active court case, which is why Kalshi isn't a default target.
- OddsPapi's free plan has no live (WebSocket) feed, so this is a pre-game tool.

## Cloud scans (GitHub Actions)

`.github/workflows/scan.yml` runs on GitHub's servers and publishes the board to this repo's GitHub Pages site. GitHub starts scheduled jobs late or skips them, so the workflow tries every hour from about 10 am to 9 pm ET, and `cloud_due.py` lets only the first try after each slot scan: 11:30 am and 5:30 pm ET, plus 2:45 pm ET on Sundays. A slot stays open for 5 hours. Every other try stops at once and uses no requests. Run a scan anytime from the Actions tab with **Run workflow**; a run started by hand always scans.

- Secrets (Settings > Secrets and variables > Actions > Secrets): `ODDSPAPI_KEY` (required), `NTFY_TOPIC` (phone alerts).
- Variable (same page, Variables tab): `BOARD_URL`, the Pages address, so the "more bets" alert opens the board.
- Settings > Pages > Source must be **GitHub Actions**.
- The database carries over between runs through the Actions cache. If the cache is evicted, the next run starts fresh. It loses old CLV grades but nothing else.
- Requests: 2 per scan (5 on the first run, to load market names), about 130 a month on this schedule. Cloud and PC share the 250 because the budget is read from OddsPapi's own count.
- Never put the API key or alert topic in config.json: this repo is public.
