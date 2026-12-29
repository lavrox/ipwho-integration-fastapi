# Contributing to ipwho-fastapi

Notes for maintainers. To use the package, see the [README](README.md).

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e . uvicorn websockets
python -m unittest                # a real FastAPI app under Uvicorn, against a stand-in API
bash scripts/check_package.sh     # builds, installs the wheel and type-checks it with mypy (needs network for pip)
```

CI (`.github/workflows/ci.yml`) runs both on every pull request, the tests on Python 3.10 with the oldest supported FastAPI (0.133.0) and Starlette (1.0.1) and on Python 3.15 with FastAPI 0.170. It has no API key and makes no calls to api.ipwho.org.

`tests/reply-91.0.0.1.json` is a reply captured from the live API.

## Publishing to PyPI

Set the version in `src/ipwho_fastapi/_version.py` (the tests check the `User-Agent` for it). Then, from a fresh clone of `main`: `python -m unittest`, `python -m build`, `twine check --strict dist/*`, `twine upload dist/*`. Before the first release, delete the "Until the first release" line from the README.

## Layout

`src/ipwho_fastapi/_core.py` (address cleaning, the API call, the cache and the country rules; no FastAPI in it, and the same file is used in our other Python integrations) · `middleware.py` · `rules.py` · `tests/` · `example/app.py` · `scripts/`.
