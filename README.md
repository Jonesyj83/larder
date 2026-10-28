# Larder

A self-hosted pantry, meal-planning and shopping app built for Australian households.

Track what's in the fridge, freezer and cupboards; keep use-by dates, recipes and
household preferences together; plan meals around what you have; and compare saved
prices from Coles, Woolworths, Aldi and your local IGA. It defaults to Australian
date formats and metric units, with support for batch cooking and leftovers.

It's a FastAPI app with a single SQLite file. The frontend is plain HTML with Alpine.js,
so there's no build step. [CHANGELOG.md](CHANGELOG.md) has what's new.

## Running it

You need Python 3.11 or newer.

    ./run.sh

The first run makes a `.venv` and installs everything from requirements.txt. After that
it just starts. Go to http://localhost:8000. The first account you make is the admin, and
you can add the rest of the house from Settings.

Port and host can be changed with `LARDER_PORT` and `LARDER_HOST`. Everything the app
stores (database, uploaded pictures, session secret) goes in `data/`, or wherever
`LARDER_DATA` points. Back that folder up and you've backed up everything - but don't
just copy `larder.db` while the app is running, use the backup script below.
The database and folder are only readable by the user running the app.

If you'd rather do it by hand:

    python3 -m venv .venv
    .venv/bin/pip install -r requirements.txt
    .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000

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

## Connecting an AI assistant

Larder ships its own MCP server (`mcp_server/`) so Claude, Hermes or anything else that
speaks MCP can read and write your stock, shopping list, recipes, meal plan and household
memory - the same data the web pages use, through the same API key system.

    python3 -m venv .venv-mcp
    .venv-mcp/bin/pip install -r mcp_server/requirements.txt
    export LARDER_URL=http://127.0.0.1:8000
    export LARDER_API_KEY=your-personal-key   # made in Settings
    .venv-mcp/bin/python mcp_server/server.py

Point your MCP client's config at that command and those two environment variables.
Full setup, the JSON config example, and what each tool expects: [mcp_server/README.md](mcp_server/README.md).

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

### Phones and the camera

Browsers only allow the camera on https (localhost is the exception). On the LAN over
plain http the scan page still works, you just have to type barcodes in. Putting it behind
something like Caddy with a real certificate sorts that out. Once it's on https you can
use "Add to home screen" and it opens like an app.

The scanner uses the browser's built-in BarcodeDetector where there is one (Chrome on
Android is fine). Firefox and iOS Safari don't have it, so the page loads zxing from a CDN
instead. You can also pick zxing yourself for QR codes and Data Matrix.

## How things fit together

- **Locations** - Fridge, Pantry and Freezer to start with, add whatever else you've got.
- **Units** - each product is counted in one unit (pieces, g and so on). It can also have
  a "bought as" unit with a conversion, e.g. bought as 1 pack = 20 pieces for frozen
  chicken strips. General conversions like kg to g are on the Locations & units page.
- **Products** - name, default location, unit, picture, and whether the date on it is a
  "Best by" or a "Use by". Past dates show in red, dates within three days in amber,
  later dates in green.
- **Stock** - purchase adds stock, consume takes it away (oldest date first). Ticking
  "spoiled" logs it as thrown out instead of eaten.
- **Shopping** - The Order list compares prices; matched retailer items go straight to
  one of the Aldi, Coles, IGA or Woolworths lists. Custom lists are still available.
  "Got it" adds a linked item to stock with the store's listed price for that amount
  (left blank when the price isn't known); the checkbox just ticks it off.
- **Recipes** - ingredients and amounts. Each recipe shows what you have and what's
  short, scaled to however many servings you want. "Put missing on shopping list" does
  what it says, and "Cooked it" takes the ingredients out of stock. Optional nutrition
  values can be shown per serving, with batch totals and a note for estimates.
- **Meal plan** - a week at a time, breakfast / lunch / dinner / snack / dessert. Everyone
  has a portion size (small, regular, large) in Settings. Pick who's eating and the
  servings get worked out from that (small = half, large = one and a half). "What we need"
  adds up the week's ingredients against stock.

## Scanning

Scan or type a barcode on the Scan page. If it's a known barcode you get the product with
its picture and can add or use some straight away. If it isn't, it asks OpenFoodFacts and
fills in a name and picture, and you can either make a new product or attach the barcode
to one you already have. The location you last used for each barcode is remembered in the
browser.

## Household memory

The Memory page keeps household likes, dislikes, conditions, habits, buying patterns,
recipe notes and cost notes - things worth remembering about how the house eats that
don't belong on any one product or recipe. Edit notes inline or add and delete them
manually; search works across every category at once. This is also what makes the
MCP server (above) worth connecting day to day - an assistant reading stock and
writing down a new household preference keeps it useful, rather than something
you fill in by hand once and forget about.

Purchase prices stay in the stock log after stock is consumed; the API provides
product price history and spending totals. A receipt has its own record too
(`/api/receipts`) - its own total, store and date, separate from the individual
items bought on it, since whole-receipt discounts don't split evenly per product.

## API

Everything the web pages do goes through the JSON API under `/api`, and FastAPI's docs
for it are at `/docs`. Make a key in Settings and send it as `X-API-Key: your-key-here` (or
`Authorization: Bearer your-key-here`).

    curl -H "X-API-Key: your-key-here" http://localhost:8000/api/stock

    curl -X POST -H "X-API-Key: your-key-here" -H "Content-Type: application/json" \
         -d '{"product_id": 3, "amount": 1}' http://localhost:8000/api/stock/consume

    # barcode lookup, encode the barcode since QR codes can have slashes in them
    curl -H "X-API-Key: your-key-here" http://localhost:8000/api/scan/5000157024671

## Things to know

- Uploaded pictures under `/uploads` don't need a login to view. Didn't seem worth the
  hassle for photos of tins.
- Logging out clears the cookie. Sessions last 60 days otherwise. Changing a password (or
  an admin resetting it) logs that account out everywhere else.
- Scripts should use an API key. Changes made with just the login cookie are refused
  unless they come from the app's own pages.
- Ten wrong passwords for the same username from the same address locks that login for
  15 minutes (it's kept in memory, so a restart clears it).
- There's no import from Grocy, at least not yet.

## What's next

Things I know are missing and might get to:

- A simple page for the spending data that's already being tracked - the API can
  already tell you what you've spent over the last N days and a product's price
  history, there's just no screen that shows it to a human yet.
- A proper receipt importer that actually handles Coles, Woolworths and Aldi
  PDFs/eReceipts on its own, instead of the one-off script I used to get my own
  data in. The matching-against-existing-products logic already works, it just
  needs a real upload page instead of me hand-typing a receipt in.
- A country and currency setting, with a list of supermarkets that updates based on which
  country you pick (Woolworths, Coles, Aldi for Australia, wherever makes sense elsewhere).
  Pick the ones you actually shop at and it pulls live prices for your shopping list from
  each one, side by side. Realistically this will roll out country by country as the price
  data becomes available rather than all at once - some places just don't publish anything
  usable yet.
- Proper import from Grocy's export, instead of the one-off script I used for my own data.

If you build any of these first, a pull request is very welcome.
