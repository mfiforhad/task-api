# Chapter 12 verification probes

Runnable probes for the testing and code-quality chapter.

```bash
# Hypothesis property tests and the problem-details contract test
uv run pytest labs/ch12/test_pricing.py labs/ch12/test_contract.py -q

# Browser harness (static page always; API check needs a running server)
uv run pytest labs/ch12/test_browser.py -q
TASK_API_BASE_URL=http://127.0.0.1:8012 uv run pytest labs/ch12/test_browser.py -q
```

`test_browser.py` is a harness: the Task API is a JSON service with no HTML
UI, so it proves Chromium rendering plus Playwright's request context rather
than a product login flow.
