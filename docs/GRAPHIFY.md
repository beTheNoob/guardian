# Graphify in Guardian

Guardian uses [Graphify](https://github.com/Graphify-Labs/graphify) (PyPI package `graphifyy`, CLI
`graphify`) to give every repair a map of the code. Graphify parses the repository with tree-sitter
and writes a graph of files, functions, classes, methods and the calls, imports and references
between them. For code it is fully local: no model, no API key, nothing leaves the machine, and
nothing from the repository is executed. Guardian installs it as a normal dependency.

Graphify supplies context and evidence. It does not detect failures or write fixes: Guardian
detects the failure, the configured model writes the fix, and Guardian's own test run and impact
check decide whether the fix is proven.

![The Code map tab of a run: what Guardian told the fixer, the half fix it refused, the verified fix](code-map.png)

## Where it is used in a run

```
reproduce ─► bisect ─► Graphify: map HEAD and the last green commit ─► code map to the fixer
                                                                         │  + code_map tool
fixer edits ─► full suite passes ─► Graphify: map the fixed tree ─► impact check ─► publish
                                                                     │ a caller still uses a
                                                                     ▼ removed symbol
                                                         refused, the fixer is told which callers
```

1. **Code map before the fix** (`codemap.before_fix`). Guardian runs `graphify update <clone>
   --no-cluster` with `GRAPHIFY_OUT` pointing into the run folder, and again on the culprit's parent
   (exported with `git archive`). From the graphs it writes at most 1,800 characters for the fixer:
   - the failing tests and the functions they call;
   - the functions the tracebacks point at, with their callers, callees and how many tests reach them;
   - the symbols the culprit commit removed or added;
   - **broken links**: callers that used a symbol the culprit removed and still name it in their
     code, each marked when no test reaches it.
2. **The `code_map` tool.** The fixer can ask about any function, class or file: definition,
   callers, callees, tests that reach it. For a symbol the culprit removed it answers from the last
   green commit's map and lists the callers that still exist. This replaces a series of
   `read_file`/`search` calls with one small answer.
3. **Impact check after the fix** (`codemap.after_fix`). Once the full suite passes, Guardian maps
   the fixed tree and lists the symbols the diff touched, their callers and the tests that reach
   them. If a caller still uses a symbol that no longer exists, the change is **refused**, even
   with every test green, and the fixer gets the list. The PR body carries the impact check:
   what changed, its callers, how many tests reach it, and anything no test reaches.
4. **Impact map on the dashboard.** Each run's Code map tab draws both steps: tests, callers, the
   code that breaks or changed, what it uses, and lost links as red dashed lines. The run report
   (`report.md`/`.html`) has a Code map section, and every step is in the hash-chained trace
   (`codemap.built`, `codemap.context`, `codemap.impact`, `codemap.skipped`).

The `map` phase takes about a second per graph on the demo repositories. A larger repository takes
longer the first time; Graphify only parses code, so it is still far below a test run.

## The scenario that shows the difference: bug 16

`guardian demo-repo /tmp/r16 --bug 16` builds shopkit with two commits. The first adds
`checkout.order_total()` (tested) and `invoice.invoice_line()` (no test imports it), both calling
`pricing.apply_discount()`. The second renames `apply_discount` to `discounted_price` and updates
the pricing tests. The checkout tests fail.

- **Without the code map** a fixer that follows the failing test fixes `checkout.py`, the suite goes
  green, Guardian's stage 8 verification passes, and the patch ships with `invoice.py` still
  importing a function that no longer exists. It breaks the first time an invoice is printed.
- **With the code map** the fixer is told up front that `invoice_line()` still uses the removed
  `apply_discount()` and that no test reaches it. If it fixes only `checkout.py` anyway, the impact
  check refuses the change and names `invoice.py`. The published patch fixes both.

The dashboard showcase has this as **"A rename breaks code no test covers (Graphify)"**. To compare:

1. Run it with Graphify on (the default): the timeline shows the impact check refusing the half
   fix, then the verified two-file fix. Open the **Code map** tab.
2. Settings → Code map (Graphify) → **Use the Graphify code map: off** → Save.
3. Run the same scenario again: green suite, one-file patch, `invoice.py` still broken. The run's
   Code map tab says the map was switched off.
4. Switch it back on.

From the terminal, with the live model:

```bash
guardian demo-repo /tmp/r16-on --bug 16 && guardian fix /tmp/r16-on --no-publish
guardian demo-repo /tmp/r16-off --bug 16 && guardian fix /tmp/r16-off --no-publish --no-graphify
```

## Measuring it with your model

```bash
guardian eval --compare-graphify --bugs hard     # scenarios 11-16, each with and without the map
```

Each case runs twice on a fresh copy of the same repository. `traces/eval-graphify.md` lists status,
steps and tokens for both, and a **latent bug** check that Guardian does after each run, independent
of the code map: it imports every module of the fixed repository and reports any that fail. Six
cases twice is twelve runs, so about twice the tokens of `guardian eval --bugs hard`; on Groq's free
tier set `GUARDIAN_LLM_MAX_OUTPUT_TOKENS=900`, or start with `--bugs 13,16` (four runs). Whether the map saves tokens depends on the model (it adds about 250
tokens to the first message and can save several file reads); the table measures it rather than
claiming it.

## Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `GUARDIAN_GRAPHIFY` | `1` | `0` switches the code map off: no graphs, no `code_map` tool, no impact check (stage 8 behaviour). Settings page: Code map (Graphify). |
| `GUARDIAN_GRAPHIFY_BIN` | empty | How to run Graphify. Empty: `graphify` on `PATH`, else `python -m graphify` from Guardian's environment. |
| `guardian fix --no-graphify` / `--graphify` | | Overrides the setting for one run (also on `guardian patch`). |

`guardian check` prints the Graphify version it found. Graphify needs Python 3.11.5 or newer; on an
older Python, Guardian installs without it and runs exactly as in stage 8.

## What it does not do

- The map is static analysis. A call made through `getattr`, a string import or a plugin registry
  may not be in the graph, so "no test reaches it" means "no test reaches it that the map can see".
- The impact check refuses only the one case it can prove from the code: a caller that still names
  a symbol that no longer exists. Untested callers are reported, not refused.
- Guardian uses only the local, open-source Graphify. No Graphify Cloud account or key is needed.

## Measured on bug 16

**With Graphify, Guardian fixed the whole bug instead of a small fix that only satisfied the tests.** The real traces of bug 16 with the map on and off are in
[traces/graphify-bug16/](../traces/graphify-bug16/README.md): without the map the run ends "fixed" and ships
`invoice.py` broken; with it both callers are fixed, by the scripted model after the impact check refused its half
fix, and by the live model (Groq `openai/gpt-oss-120b`, 38,200 tokens, 132 s) on its first attempt. Each graph took
0.34 to 0.72 s. There is no live run with the map off, so no token or time saving is claimed.
