# Contributing to stocker

Thank you for helping. A fix, a translation or a clearer sentence in the
README is as welcome as a feature.

## Setting up

You need [uv](https://docs.astral.sh/uv/). From a checkout:

```bash
uv sync
uvx pre-commit install
STOCKER_PROVIDER=fake STOCKER_DATA_DIR=/tmp/stocker-dev uv run stocker serve
```

`STOCKER_PROVIDER=fake` serves made-up prices for `DEMO.A`, `DEMO.B` and
`DEMO-USD`, so nothing asks a real price source while you work.

## The checks

Every change passes the full check before it is sent:

```bash
uv run pytest -q && uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pybabel extract -F babel.cfg -c "Translators:" -o /tmp/stocker.pot src
```

A change to a page also passes `uv run pytest -m browser -q`, which opens every
page in headless Chromium at phone and laptop width in both themes. It needs
the stylesheet built and Chromium fetched once: the README's "Tests" section
says how.

`uv run pytest -m live` asks a real price source. It is opt-in, never part of
the full check, and only for seeing whether a source still answers as stocker
expects.

## What never goes in

- No real provider data: no saved answer from Yahoo or any other source, in a
  test, a fixture or anywhere else. Tests use the fake provider or numbers
  written by hand.
- No secret: no password, token, key or notification address that works.
  Name a made-up one plainly in a test (`SAMPLE_VALUE`). The commit hook that
  `uvx pre-commit install` sets up runs gitleaks on each commit and refuses
  anything that seems like a secret; never skip it with `--no-verify`. A
  release runs gitleaks again over the whole history.
- No personal details, home-directory paths or real portfolios, in code, docs
  or screenshots. A screenshot is taken on the fake provider.

## Migrations and patch releases

A patch release (`0.1.1`, `0.1.2`) never adds, removes or changes a file in
`src/stocker/db/migrations/versions`: the image tag `0.1` moves to each patch
release, and the README promises its users that it brings no change of the
database. A change that needs a migration waits for the next minor release
(`0.2.0`). `scripts/release_check.sh` compares a patch release's migrations
with those of the tag `v0.1.0` and refuses the release if they differ. It
compares `src/stocker/db/migrations/env.py`, which runs them, in the same way.

That is all it compares. `src/stocker/db/models.py`, `src/stocker/db/session.py`
and the rest of the code are not compared, so a patch release that changes what
is written to the database without a migration is for its author and its
reviewer to catch: keep such a change for a minor release too.

## The Unraid icon

`unraid/stocker.png` is `unraid/stocker.svg` drawn at 512 by 512 pixels. After
changing the drawing, make it again with the browser the tests use:

```bash
uv run python -c 'from pathlib import Path; from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    b = p.chromium.launch(); page = b.new_page(viewport={"width": 512, "height": 512})
    page.set_content("<style>body{margin:0}svg{display:block}</style>" + Path("unraid/stocker.svg").read_text())
    page.screenshot(path="unraid/stocker.png", omit_background=True)'
```

## Licence

stocker is released under the MIT licence, and so is what you contribute to
it. A new library, font or icon set that ships with stocker comes with its
licence text in `THIRD_PARTY_LICENSES`.
