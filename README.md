# Wellington exhibitions guide

A one-page guide to art exhibitions on in Te Whanganui-a-Tara Wellington, with filters for venue type (public gallery, museum, university gallery, dealer gallery, artist-run space, community and arts centre, photography gallery, auction house, gift shop and maker store, café), area, status and closing date. Every listing links to its source.

Site: https://jacksonhcnz.github.io/wellington-exhibitions/

## How it updates

`.github/workflows/update.yml` runs `scripts/update.py` every morning (5:30am Wellington time in summer) and commits any changes, which GitHub Pages then publishes.

- **Always:** shows whose closing date has passed are removed, and undated shows not seen for 45 days drop off.
- **With an `ANTHROPIC_API_KEY` repository secret:** each venue's exhibitions page is fetched and Claude extracts current and upcoming shows as structured data. A venue's listings are only replaced when its page was read successfully and returned at least one show, so a site outage never wipes good data.
- Model: `claude-opus-5-5` by default. Set a repository variable `CLAUDE_MODEL` (for example `claude-haiku-5-5`, much cheaper) to change it.

Run it by hand from the Actions tab (Daily update, Run workflow) or locally:

```sh
pip install -r scripts/requirements.txt
python scripts/update.py            # add --no-fetch to only prune
python scripts/update.py --only bowen page
```

## Editing data

- `data/venues.json`: venues with `type`, `area`, `address` and the `exhibitions_url` the updater reads (`null` to skip).
- `data/exhibitions.json`: the running list. Each show has `mediums` from a fixed list (see `MEDIUMS` in `scripts/update.py`); the updater fills these in from venue pages. Add `"pinned": true` to a hand-entered show to stop the updater replacing it; `"long_term": true` marks ongoing displays (collections, maker stores).

The first set of listings was gathered by hand from venue websites on 5 December 2026.
