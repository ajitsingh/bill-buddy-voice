# Contributing

```bash
pip install -r requirements-dev.txt
make check
```

Conventions:

* **Money is `Decimal`.** Never let the model do arithmetic; tools compute totals.
* **New tool?** Add `tool_<name>` to `ShopAssistant`, its schema to `TOOL_SCHEMAS`, and a test. `test_every_declared_tool_exists` keeps them in step.
* **Writes need a draft and a confirmation.** Don't add tools that write directly.
* **Changing the noise gate?** Change `capture-worklet.js` and `app/noise_gate.py` together; `test_python_gate_matches_browser_worklet` checks the constants. Re-run `make eval-noise`.
* **Changing the prompt?** Re-run `make eval-text` and note the score in the PR.
* No network in unit tests: use `FakeConnector` from `tests/conftest.py`.
* Commit messages in the imperative mood ("Add stock alert"), one logical change per PR.
