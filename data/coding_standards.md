# BitElevate Coding Standards (v1.0)

The rulebook that the PR Co-Pilot retrieves from (RAG). Each rule is one `##` section so it can be
chunked, embedded/indexed and cited by ID in review comments. Rules are intentionally short: a learner
should be able to read one in under a minute.

Format of every rule: metadata bullets, then **Rule**, **Why**, **Mentor hint**.
The mentor hint is a *guiding question or pointer*, never the finished solution.

## STD-SEC-01 · Use parameterized SQL queries
- **Severity:** critical
- **Applies to:** all
- **Keywords:** sql injection query execute cursor database f-string format concatenation parameterized placeholder orm where username
**Rule:** Never build SQL with string concatenation, `%` formatting, `.format()` or f-strings that contain variables. Pass values as bound parameters (`?`, `%s`, `:name`) or use the ORM query builder.
**Why:** Interpolated input becomes part of the SQL grammar, so an attacker can read, change or delete data (`' OR '1'='1`).
**Mentor hint:** What happens if the username is `' OR '1'='1`? Look up how your database driver's placeholders keep data separate from the query text.

## STD-SEC-02 · Keep secrets out of source code
- **Severity:** high
- **Applies to:** all
- **Keywords:** secret api key token password credential hardcoded env environment variable vault rotate leak commit
**Rule:** API keys, tokens, passwords and private keys must come from environment variables or a secret manager, never from string literals. Commit a `.env.example`, never a `.env`.
**Why:** Anything committed lives in Git history forever and bots scan public repositories within minutes.
**Mentor hint:** If this repository became public today, who could use this value? Where do twelve-factor apps keep configuration, and how would you rotate this key?

## STD-SEC-03 · Never evaluate dynamic code
- **Severity:** high
- **Applies to:** all
- **Keywords:** eval exec function dynamic code injection literal_eval json parse expression calculator remote code execution
**Rule:** Do not call `eval`, `exec` or `new Function` on data that did not originate in your own code. Parse data with a data-only parser (`json`, `ast.literal_eval`, `JSON.parse`) or use an explicit lookup table.
**Why:** Evaluating input hands the caller a programming language running with your server's privileges.
**Mentor hint:** Which characters could a user send that turn this "expression" into a command? Is there a data-only format that already expresses what you need?

## STD-SEC-04 · Do not shell out with untrusted input
- **Severity:** high
- **Applies to:** python
- **Keywords:** subprocess shell os.system os.popen command injection argv list popen run
**Rule:** Prefer library APIs over spawning processes. When you must, pass an argument list with `shell=False`; never build a command string from user input.
**Why:** Shell metacharacters (`;`, `&&`, `$()`) let input append its own commands.
**Mentor hint:** What does the shell do with a semicolon in this string? How could `subprocess.run([...])` avoid involving a shell at all?

## STD-SEC-05 · Use modern password hashing and safe deserialization
- **Severity:** high
- **Applies to:** python
- **Keywords:** md5 sha1 hash password bcrypt argon2 scrypt salt pickle yaml load deserialize safe_load marshal checksum
**Rule:** Hash passwords with bcrypt, scrypt or argon2 (salted, deliberately slow). Never use MD5/SHA-1 for security. Never unpickle untrusted data; use `yaml.safe_load` and JSON.
**Why:** Fast hashes can be brute-forced at billions per second, and `pickle.loads` executes arbitrary code embedded in the payload.
**Mentor hint:** Which property should a *password* hash have that a file checksum does not? Read the OWASP password storage cheat sheet and compare the options.

## STD-COR-01 · Await every coroutine
- **Severity:** high
- **Applies to:** python
- **Keywords:** async await coroutine asyncio never awaited task create_task gather fastapi endpoint
**Rule:** Calling an `async def` function only creates a coroutine. Use `await`, or schedule it explicitly with `asyncio.create_task` / `asyncio.gather` and keep a reference to the task.
**Why:** A coroutine that is never awaited never runs; the bug is silent apart from a runtime warning, and results are used as if they were values.
**Mentor hint:** What type does this call actually return? Print `type(result)` and compare it with what the next line expects.

## STD-COR-02 · Never block the event loop
- **Severity:** high
- **Applies to:** python
- **Keywords:** blocking sleep requests async event loop executor httpx aiohttp thread time.sleep synchronous latency throughput
**Rule:** Inside `async def`, do not call blocking APIs (`time.sleep`, `requests.*`, blocking file or database drivers). Use `await asyncio.sleep`, an async client (`httpx.AsyncClient`, `aiohttp`) or `loop.run_in_executor`.
**Why:** One blocked coroutine freezes every other request served by the same event loop.
**Mentor hint:** While this line runs, what can the event loop do for the next request? Which awaitable alternative exists for this call?

## STD-COR-03 · Every network call needs a timeout
- **Severity:** medium
- **Applies to:** python
- **Keywords:** timeout requests http get post retry hang socket connect read
**Rule:** Pass an explicit `timeout=` to every HTTP request and decide what happens when it expires (retry, fallback, or a clear error).
**Why:** `requests` waits forever by default, so one slow dependency can exhaust all workers.
**Mentor hint:** If the other service never answers, how long does this request wait? What should the caller see after, say, five seconds?

## STD-COR-04 · Catch specific exceptions and never swallow them silently
- **Severity:** medium
- **Applies to:** all
- **Keywords:** except bare exception pass error handling logging swallow try catch empty traceback
**Rule:** Catch the narrowest exception type you can handle. Never write a bare `except:` or an empty `catch {}`; at minimum log with context and re-raise or return an explicit error.
**Why:** Silent failures hide real bugs and also swallow `KeyboardInterrupt` and `SystemExit`.
**Mentor hint:** Which exact failure are you expecting here? What would you want to see in the logs at 2 a.m. if something *else* went wrong?

## STD-COR-05 · No mutable default arguments
- **Severity:** medium
- **Applies to:** python
- **Keywords:** mutable default list dict argument shared state none sentinel function parameter
**Rule:** Never use `[]`, `{}` or `set()` as a default argument. Default to `None` and create the object inside the function.
**Why:** Defaults are evaluated once at definition time, so every call shares the same object.
**Mentor hint:** When is a default value evaluated — on every call or once? Call the function twice and print the default to find out.

## STD-COR-06 · Manage resources with context managers
- **Severity:** low
- **Applies to:** python
- **Keywords:** open close file with context manager resource leak connection handle finally
**Rule:** Open files, sockets and connections with `with` so they are released even when an exception occurs.
**Why:** Leaked handles cause "too many open files" errors and locked files that only appear under load.
**Mentor hint:** If an exception is raised between `open()` and `close()`, which line runs next? How does `with` change that?

## STD-COR-07 · Handle empty and boundary inputs
- **Severity:** medium
- **Applies to:** all
- **Keywords:** edge case empty none zero division len average guard validation boundary input off-by-one null
**Rule:** Decide what each function does for empty collections, `None`, zero and maximum sizes, and guard before dividing by `len(...)` or indexing `[0]`. Add a test for each edge case.
**Why:** Most production incidents come from the input nobody tried: the empty list, the missing key, the zero.
**Mentor hint:** What does this function return for an empty list? Write the test first and see which line fails.

## STD-QUA-01 · Document public functions
- **Severity:** low
- **Applies to:** python
- **Keywords:** docstring documentation public function describe args returns
**Rule:** Every public function and class has a one-line docstring stating what it does; add `Args`/`Returns` when behaviour is not obvious from the signature.
**Why:** Docstrings are what teammates (and your future self) read first, and what tooling surfaces in editors.
**Mentor hint:** Could a teammate use this function correctly without reading its body? Write the sentence that would let them.

## STD-QUA-02 · Add type hints to function signatures
- **Severity:** low
- **Applies to:** python
- **Keywords:** type hints annotations typing signature mypy return type parameter optional
**Rule:** Annotate all parameters and return types of new Python functions. Use `Optional[...]` / `X | None` for values that can be missing.
**Why:** Hints document intent and let editors and `mypy` catch mistakes before runtime.
**Mentor hint:** What types go in and what comes out? Add the annotations and see whether your editor flags any caller.

## STD-QUA-03 · Keep functions small and simple
- **Severity:** medium
- **Applies to:** all
- **Keywords:** complexity cyclomatic length parameters refactor single responsibility long function nested branches
**Rule:** Aim for functions of at most 50 lines, cyclomatic complexity of at most 10 and at most 5 parameters. Extract helpers when a function does more than one thing.
**Why:** Small functions are easier to test, review and reuse.
**Mentor hint:** Can you describe what this function does without using the word "and"? Where is the natural seam to split it?

## STD-QUA-04 · Use logging, not print or console.log
- **Severity:** low
- **Applies to:** all
- **Keywords:** print logging console log debug logger level handler output
**Rule:** Use the `logging` module (Python) or the project logger (JavaScript) with levels. Remove debug prints before opening a PR.
**Why:** Prints cannot be filtered, redirected or structured in production, and they leak data into stdout.
**Mentor hint:** How would you turn this message off in production but keep it while debugging? Which log level fits it?

## STD-QUA-05 · Follow naming and comparison conventions
- **Severity:** low
- **Applies to:** python
- **Keywords:** pep8 none is comparison line length naming style equality identity snake_case
**Rule:** Compare with `None` using `is` / `is not`, keep lines to 100 characters, and use `snake_case` for functions and variables.
**Why:** Consistent style keeps diffs small and reviews focused on logic.
**Mentor hint:** What is the difference between `==` and `is`? Which one does PEP 8 recommend for `None`, and why?

## STD-PERF-01 · Avoid accidental quadratic work
- **Severity:** medium
- **Applies to:** all
- **Keywords:** performance nested loop quadratic big-o set dict membership string concatenation join range len enumerate list comprehension complexity
**Rule:** Do not nest loops over the same data, loop with `range(len(x))`, test membership in a list inside a loop, or build strings with `+=` in a loop. Use sets/dicts for lookups, `enumerate`, and `"".join(...)`.
**Why:** Quadratic code works on ten rows and falls over on ten thousand.
**Mentor hint:** If the input grows 10x, how many times does the inner line run? Which data structure answers "have I seen this?" in constant time?

## STD-JS-01 · Modern JavaScript declarations and equality
- **Severity:** low
- **Applies to:** javascript
- **Keywords:** javascript var const let strict equality triple equals hoisting scope
**Rule:** Use `const` by default and `let` when you must reassign; never `var`. Compare with `===` / `!==`.
**Why:** `var` is function-scoped and hoisted, and `==` applies surprising type coercion.
**Mentor hint:** What does `"0" == false` evaluate to, and why? What scope does `var` give this variable compared with `let`?

## STD-JS-02 · Never inject untrusted data into the DOM
- **Severity:** high
- **Applies to:** javascript
- **Keywords:** xss innerhtml textcontent dom sanitize document.write cross-site scripting html escape
**Rule:** Use `textContent` (or a framework's escaped bindings) for user data. Never assign untrusted strings to `innerHTML` or `document.write`; sanitize with a vetted library when HTML is required.
**Why:** Injected `<script>` or event-handler attributes run with the victim's session.
**Mentor hint:** What happens if `userInput` contains `<img src=x onerror=alert(1)>`? Which DOM property treats the same string as plain text?

## STD-GIT-01 · Pull request hygiene
- **Severity:** info
- **Applies to:** all
- **Keywords:** pull request commit todo fixme small focused tests description review debug leftover
**Rule:** Keep PRs small and focused, resolve `TODO`/`FIXME` markers or link an issue, remove debug code, and include tests for new behaviour.
**Why:** Small PRs get faster, better reviews and are easier to revert.
**Mentor hint:** Could a reviewer understand this change in ten minutes? What would you split out into its own PR?

## STD-MENT-01 · Mentor review style for BitElevate learners
- **Severity:** info
- **Applies to:** all
- **Pinned:** true
- **Keywords:** mentor feedback hint socratic tone learner growth encouragement review
**Rule:** Review like a mentor, not a linter. Start with what the learner did well, name the concept behind each issue, ask a guiding question or point to documentation before revealing the fix, and keep every comment actionable and kind.
**Why:** Learners improve fastest when they discover the fix themselves; pasted answers teach copying, not reasoning.
**Mentor hint:** Offer a hint first. Give the full solution only when the learner has already tried twice or the issue is a security risk that must not ship.
