# Repository instructions

- Keep resident and attached Codex reviewer settings aligned in `./plugin/bin/codex_insideman.py`. Test bridge routing and note-tool permissions alongside changes to those settings.
- Run the Python bridge and configuration tests with `python3 -m unittest discover -s ./tests -p 'test_*.py'`. Run the TypeScript core tests with `bun test`.
