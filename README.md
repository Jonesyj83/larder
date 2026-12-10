# Larder

Know what's in the house, buy only what you need, at the cheapest stores.

Four screens:

- **Pantry**: every item is Got, Low or Out. One tap. Star the staples and they go on the list by themselves when they run low.
- **List**: one shopping list. It warns you if you add something you've already got, and works out the cheapest way to shop: one store, or two when the second stop saves more than $10 (you can change that). Your Woolies 10% monthly discount (capped at $50) is counted until you've used it.
- **Meals**: the handful of meals you actually cook, just names and ingredients. Tick the ones for this break and anything you don't have goes on the list.
- **Prices**: what each store charges, the price history graph, and a list of specials on your stuff that are actually cheaper than usual.

**Import receipt** works with any store. It reads PDFs, emailed e-receipts (save as HTML) and pasted text with plain Python. Photos and scanned PDFs need a Claude API key (Settings, or `ANTHROPIC_API_KEY`), which costs about a cent a receipt. The API is billed separately from a Claude subscription. Imported items get marked Got and come off the list, and the price you paid shows as a dot on the graph.

FastAPI, one SQLite file, plain HTML and Alpine.js, no build step.

## Running it

Python 3.11+.

    ./run.sh

Go to http://localhost:8000. The first login creates your account. Data lives in `data/` (or `LARDER_DATA`).

Coming from v1: on first start the old pantry, recipes, meal plan and lists are dropped. The store catalogues and all their price history are kept.

## Keeping store prices fresh

An existing product/store link is kept until someone changes or removes it.
Automatic matching never searches that store again, even if its catalogue changes.
For an empty store slot, a remembered purchase at that store comes first, then
remembered brand/type and retailer classification from the household's other
choices. Explicit details in the item name still apply. With no usable history,
it picks the closest plain option and uses shelf price to settle a tie.

A quiet ≈ on a store chip means a substitute rather than the same product, such
as a private label standing in for a national brand. It is separate from Review,
which means several candidates remained tied. Keeping a match clears Review;
a substitute stays marked as a substitute. New shopping-history entries retain
the chosen store item so that removing a link does not erase the buying choice.
Older quantity-only history cannot supply an item identity it never recorded.

Where a retailer supplies a product type, matching uses it as another clue to
separate similar names, such as sausages from sausage rolls or sausage mince.
Specific wording and remembered choices still take priority, and a missing label
leaves the existing matching behavior alone.

Matching a product to a store (via the shopping list) is a one-off search of
that store's local catalogue. Prices come from the weekly catalogue crawls, not
from asking the stores. Once a night `scripts/refresh_prices.py` looks up every
matched item in its store's catalogue by retailer ID and records a price only
when it differs from the last one recorded, dated by the crawl that saw it. It
also matches products to stores they aren't linked to yet and refreshes Aldi's
dated Special Buys. The app shows each price "as of" the crawl that saw it.

A product missing from two weekly crawls in a row (15 days) is treated as no
longer sold: it isn't matched, and an existing link shows when it was last seen
instead of its old price. The specials page uses the same rule.

The weekly catalogue crawlers visit every product page for Coles, Woolworths,
Aldi and the configured IGA store, appending each observation to that store's
catalogue history. The product price-history API and graph combine those older
catalogue observations with the prices recorded for a linked item, so linking it
later does not hide the prices recorded before the link existed. Purchase history
remains a separate series. Whether a special is really cheaper than usual is
judged against the weekly catalogue history alone, and only once an item has
been seen on at least four separate days; before that the graph says there
isn't enough history yet.

The supplied systemd user timers run full-catalogue passes on Wednesday in
AWST: Coles 14:00, Woolworths 17:30, Aldi 20:00 and the configured IGA 22:00.
Each timer uses a 20-minute randomized delay and `Persistent=true`. Coles and
Woolworths weekly specials roll over Wednesday; ALDI Special Buys
also arrive Saturday and are refreshed by the existing nightly job. IGA's
local rollover day and the retailers' exact publication hours have not been
verified, so treat these as our observation times, not retailer change-time
claims. The schedule leaves the nightly 03:15 linked-price refresh in place
before Thursday shopping.
Install all four services and timers with:

    cp scripts/larder-{coles,woolworths,aldi,iga}-catalogue.{service,timer} ~/.config/systemd/user/
    systemctl --user daemon-reload
    systemctl --user enable --now larder-coles-catalogue.timer larder-woolworths-catalogue.timer larder-aldi-catalogue.timer larder-iga-catalogue.timer

The service templates assume the checkout is `/home/jonesy/larder`; adjust
`WorkingDirectory`, `ExecStart` and log paths if yours differs. Each crawl is
stopped (and counted as failed) if it's still going after 6 hours for Coles or
3 hours for the others, so a wedged browser can't hold up every later run; a
full Coles pass normally takes about 3 hours and Woolworths under 2.

A crawl that gets blocked saves its place and exits with a failure. So a block
on Wednesday doesn't cost the whole week, each store also has a daily catch-up
(every day but Wednesday, same time as its weekly run) that runs the crawl with
`--resume-only`: it carries on an unfinished pass from the saved page and does
nothing at all when the last pass finished. Only one crawl per store runs at a
time; a catch-up that finds one going leaves it be. Install them with:

    cp scripts/larder-{coles,woolworths,aldi,iga}-catalogue-resume.{service,timer} ~/.config/systemd/user/
    systemctl --user daemon-reload
    systemctl --user enable --now larder-coles-catalogue-resume.timer larder-woolworths-catalogue-resume.timer larder-aldi-catalogue-resume.timer larder-iga-catalogue-resume.timer

If you're running this as a systemd user service alongside `larder.service`,
the nightly linked-price refresh uses these unit files:

    cp scripts/larder-price-refresh.service scripts/larder-price-refresh.timer ~/.config/systemd/user/
    systemctl --user daemon-reload
    systemctl --user enable --now larder-price-refresh.timer

Or a plain cron line does the same thing - see the example in the script's own
docstring.

Every scheduled unit has `OnFailure=larder-failure@%n.service`. When one fails,
that runs `scripts/failure_alert.py`, which appends a line saying which unit failed,
when and how to `data/failures.log` (and to the journal). Nothing is sent anywhere.
Install it with the others; it's never enabled on its own:

    cp scripts/larder-failure@.service ~/.config/systemd/user/
    systemctl --user daemon-reload

Every catalogue run is also recorded in the `crawl_runs` table. Settings shows when
each store's catalogue last got through a good full pass, and flags it once that's
more than 9 days ago.

## Backups

`scripts/backup_db.py` takes a copy of the database. It uses SQLite's own online
backup instead of copying the file, so it's fine to run while the app or a catalogue
crawl is writing, and it doesn't miss whatever is still sitting in `larder.db-wal`
(a plain `cp` does). The copy is then opened again and has to pass
`PRAGMA integrity_check` and have the same number of products as the database had
when it was copied. If either check fails the copy is thrown away, the older copies
are left alone, and the script exits non-zero with the reason.

Copies go in `data/backups/` as `nightly-YYYY-MM-DD.db`, with `secret.key` next to each
one as `nightly-YYYY-MM-DD.secret.key` (restore without it and everyone has to log in
again). Set `LARDER_BACKUP_DIR` to put them somewhere else. It keeps the newest 14
copies plus the Sunday copy for each of the last 8 weeks, and doesn't touch
`update.sh`'s own `larder-*.db` copies in the same folder. Everything it writes is
readable by your user only.

To run it every night at 04:00 AWST, after the 03:15 price refresh:

    cp scripts/larder-backup.service scripts/larder-backup.timer ~/.config/systemd/user/
    systemctl --user daemon-reload
    systemctl --user enable --now larder-backup.timer

It logs one line per run to `data/backup.log`. Same caveat as the other units about the
`/home/jonesy/larder` paths. You can also just run `.venv/bin/python scripts/backup_db.py`
by hand, or from cron (there's an example in the script).

A copy on the same disk is no help when that disk dies. Get the copies off the
machine: point `LARDER_BACKUP_DIR` at a mounted NAS share, or sync the folder
somewhere else after the timer has run, e.g.

    rsync -a ~/larder/data/backups/ nas:larder-backups/
    rclone copy ~/larder/data/backups remote:larder-backups

The folder has the key files and everyone's password hashes in it, so wherever it
ends up should be somewhere only you can read.

To restore, stop the app, swap the copy in for `larder.db`, clear out the old
database's `-wal`/`-shm` files so they can't be replayed over the restored one, and
start it again:

    systemctl --user stop larder          # or stop run.sh however you started it
    cp data/backups/nightly-2026-10-28.db data/larder.db
    cp data/backups/nightly-2026-10-28.secret.key data/secret.key
    rm -f data/larder.db-wal data/larder.db-shm
    systemctl --user start larder

## Updating

    ./update.sh

Backs up the database first, the same way as the nightly backup above (keeps the last
20 as `data/backups/larder-*.db`), and stops right there without pulling anything if
that copy fails its checks. Then it pulls the latest code with `git pull --ff-only` so
it never overwrites a local change without telling you, and restarts the server -
`run.sh` picks up any new Python packages and the app applies any new database
columns/tables on its own when it starts. Nothing in your data gets touched; schema
changes are additive. The one exception is the two leftover tables from the old
suggestion feature, which get dropped (after blanking the provider key that was
stored in one of them).

If you run it under systemd instead of calling `run.sh` directly, set `LARDER_SERVICE`
to your unit's name and `update.sh` will restart that instead:

    LARDER_SERVICE=larder ./update.sh

If you changed something locally and `git pull --ff-only` refuses because of that,
either commit/stash your change first or just pull manually and sort it out - the
script won't guess for you.

### On your phone

Put it behind HTTPS (e.g. Caddy) and use "Add to home screen" on your phone so it opens like an app.

## Things to know

- Sessions last 90 days. Changing your password logs out everywhere else.
- Writes are refused unless they come from the app's own pages.
- Ten wrong passwords locks that login for 15 minutes.
- Receipt files are kept in `data/receipts/`.
