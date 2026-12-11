"""Rule-based curriculum for the AI Automation Mentor.

No LLM call is used here: every lesson, explanation and practice task is authored content, grounded in
the digested reference books (Software Train/Automation guide/digest_batch*.md). Every lesson ends in a
mandatory hands-on practice task, not a quiz — either editing a real file in the student's own generated
project ('file' type, checked by looking for a required marker in that file), or writing a short
reflection applying the concept to their own project ('reflect' type, checked for real effort since
grading correctness needs the LLM, which is off for now).

sync_lessons() keeps the DB in sync with this list (idempotent — safe to call every request).
'{slug}' in practice_file is substituted with the project-name-derived slug at check time.
"""

LESSONS = [
    # ---------------- Level 1: Automation Beginner ----------------
    dict(level=1, order=1, topic='Why Automate? (and When Not To)',
         explanation=(
             "Not every test should be automated. Automation pays off for tests that are repeated often "
             "(regression, smoke tests run on every build) and that follow a fixed, predictable set of steps. "
             "It is a poor fit for one-time exploratory testing, or anything that needs human judgement "
             "(visual design taste, usability feel). Before automating anything, ask: will this test run many "
             "times, and does it have a clear, checkable expected result? If yes to both, it is a good candidate."
         ),
         practice_type='reflect',
         practice_task=(
             "Look at your own project. Name ONE real or planned test case that would be a GOOD automation "
             "candidate, and explain why using this lesson's two criteria (repeats often + clear checkable result)."
         ),
         hint='Mention how often it repeats AND what the checkable expected result would be — both, not just one.',
         source_note='Automated Defect Prevention; Experiences of Test Automation (Fewster & Graham)'),

    dict(level=1, order=2, topic='The Test Oracle — How Do You Know It Passed?',
         explanation=(
             "A 'test oracle' is whatever tells you if a result is right or wrong. A True Oracle compares "
             "against an independently-known correct answer (rare and expensive). Most real automation uses a "
             "Heuristic Oracle: a rule of thumb that is usually right but not guaranteed — e.g. 'the page should "
             "load within 2 seconds, based on what we've seen before', or 'the response should look like the last "
             "10 successful responses'. Knowing which oracle you are using tells you how much to trust a 'pass'."
         ),
         practice_type='reflect',
         practice_task=(
             "Pick one check you would automate on your own project. What tells you it passed — a True Oracle "
             "or a Heuristic Oracle? Explain which, and why."
         ),
         hint='Say explicitly which of the two oracle types it is, and what makes it that type.',
         source_note='A Course on Software Test Automation Design (Hoffman & Kaner)'),

    dict(level=1, order=3, topic='Automation Frameworks — The Big Picture',
         explanation=(
             "Different application types need different tools. Playwright and Selenium drive web browsers. "
             "Appium drives mobile apps (Android/iOS) using the same WebDriver-style protocol. Desktop apps need "
             "OS-specific tools (e.g. FlaUI, Pywinauto on Windows). API-only testing doesn't need a browser at "
             "all — a simple HTTP client is enough. Picking the right tool starts with one question: what kind "
             "of application is this?"
         ),
         practice_type='reflect',
         practice_task=(
             "Given your project's application type(s), which framework would YOU pick to start automating it, "
             "and why does it fit that application type specifically?"
         ),
         hint="Name an actual framework (Playwright/Selenium/Appium/etc.) and tie it to your project's app type.",
         source_note='Experiences of Test Automation; Selenium WebDriver Absolute Beginner'),

    dict(level=1, order=4, topic='Locators — Finding Elements Reliably',
         explanation=(
             "A locator is how your script finds a button, field or link on the page. Reliability order (most to "
             "least stable): a unique ID or an accessible role/label (what a screen reader would use) is best — "
             "it rarely changes. A CSS selector on a stable class is next. A deep XPath built from the page's "
             "visual layout (e.g. the 3rd div inside the 2nd div) is the LEAST reliable — it breaks the moment "
             "a developer changes the layout, even if the button itself didn't change."
         ),
         practice_type='file', practice_file='pages/base_page.py', practice_pattern='def find_by_role',
         practice_task=(
             "Open Code Studio, open pages/base_page.py, and add this method to the BasePage class:\n\n"
             "    def find_by_role(self, role, name):\n"
             "        return self.page.get_by_role(role, name=name)\n\n"
             "Save the file, then come back and click \"Check my work\"."
         ),
         hint="Make sure you saved the file and the method is named exactly find_by_role inside pages/base_page.py.",
         source_note='"50 Things Every Automation Engineer Should Know"; Selenium WebDriver Absolute Beginner'),

    dict(level=1, order=5, topic='Your First Automated Test — Arrange, Act, Assert',
         explanation=(
             "Almost every good automated test follows the same 3-part shape: ARRANGE (open the browser, "
             "navigate, set up any data you need), ACT (perform the one user action you are actually testing — "
             "e.g. click Login), ASSERT (check the actual result matches what you expected — e.g. the dashboard "
             "page appeared). Keeping these three parts clearly separate makes tests easy to read and easy to "
             "fix when something breaks."
         ),
         practice_type='file', practice_file='tests/test_{slug}_smoke.py', practice_pattern='def test_',
         practice_task=(
             "Open your smoke test file in Code Studio and add a SECOND test function below the first one, "
             "following Arrange-Act-Assert (Arrange: use the page fixture; Act: nothing extra needed; Assert: "
             "check something true about the page, e.g. its URL is not empty). Give it any new test_ name. Save, "
             "then click \"Check my work\"."
         ),
         hint='The file needs a second function starting with "def test_" — not just the original one.',
         source_note='Automate the Boring Stuff with Python; Selenium WebDriver Absolute Beginner'),

    # ---------------- Level 2: Automation Tester ----------------
    dict(level=2, order=1, topic='Waits & Synchronization',
         explanation=(
             "A hard-coded time.sleep(5) is one of the most common automation mistakes. It always waits the "
             "full 5 seconds even if the element appeared in 1, wasting time across hundreds of tests — and it "
             "still FAILS if the app is ever slower than 5 seconds. An explicit/smart wait (e.g. 'wait until this "
             "element is visible') adapts automatically: it continues the instant the condition is true, and "
             "only times out if something is genuinely wrong."
         ),
         practice_type='file', practice_file='pages/base_page.py', practice_pattern='def wait_until_ready',
         practice_task=(
             "In pages/base_page.py, add this method to BasePage:\n\n"
             "    def wait_until_ready(self):\n"
             "        self.page.wait_for_load_state(\"networkidle\")\n\n"
             "This is an explicit wait, not a sleep(). Save, then click \"Check my work\"."
         ),
         hint='The method must be named exactly wait_until_ready inside pages/base_page.py.',
         source_note='"50 Things Every Automation Engineer Should Know"; Selenium WebDriver Absolute Beginner'),

    dict(level=2, order=2, topic='Assertions — Checking What Actually Matters',
         explanation=(
             "A good assertion checks ONE specific, meaningful outcome tied to what the test claims to verify — "
             "not just 'something changed on the page'. A login test that only checks the URL changed can still "
             "PASS even if login actually failed and redirected to an error page with a similar-looking URL. "
             "Always ask: if this exact assertion passes, am I certain the feature actually worked?"
         ),
         practice_type='reflect',
         practice_task=(
             "Pick one assertion you'd write for a real flow in your project. What SPECIFIC, meaningful thing "
             "does it check — and what weaker assertion could falsely pass even if the feature were broken?"
         ),
         hint='Describe the specific real assertion AND a weaker one that could give a false pass.',
         source_note='Automated Defect Prevention; "50 Things Every Automation Engineer Should Know"'),

    dict(level=2, order=3, topic='Test Data & Parameterization',
         explanation=(
             "Hardcoding a value like 'test@test.com' causes trouble the moment a test runs twice — the second "
             "run can fail on a 'duplicate account' error that has nothing to do with the feature you're "
             "testing. Generating a unique or random value per run (a random email, a timestamp-based username) "
             "avoids this collision entirely, and parameterizing a test lets the SAME logic run across many data "
             "rows instead of being copy-pasted per value."
         ),
         practice_type='file', practice_file='test_data/sample_data.json', practice_pattern='environment',
         practice_task=(
             "Open test_data/sample_data.json in Code Studio and add an \"environment\" key to the object, e.g. "
             '"environment": "QA". Save, then click "Check my work".'
         ),
         hint='The file must contain the exact text "environment" as a JSON key.',
         source_note='Automate the Boring Stuff with Python; data-driven testing notes across the digested books'),

    dict(level=2, order=4, topic='Evidence — Screenshots & Logs on Failure',
         explanation=(
             "When a test fails in CI, nobody is watching the screen live — a screenshot, short video, or log "
             "captured at the exact moment of failure is often the ONLY way to diagnose what went wrong later. "
             "Capturing evidence automatically but only on failure (not on every single step) keeps storage "
             "reasonable while still giving you exactly what you need when something breaks."
         ),
         practice_type='reflect',
         practice_task=(
             "Where in your framework (which file/fixture) would you add automatic screenshot-on-failure, and "
             "why only on failure instead of every step?"
         ),
         hint='Name an actual file (e.g. conftest.py) and explain the storage/noise reason for "only on failure".',
         source_note='"50 Things Every Automation Engineer Should Know"'),

    dict(level=2, order=5, topic='Running Tests & Reading Reports',
         explanation=(
             "A test run produces a Pass/Fail/Skipped result per test, but a good report (e.g. Allure) goes "
             "further: it shows trends over time and flags tests that are inconsistent — passing sometimes and "
             "failing other times with no code change in between. This kind of test is called 'flaky', and it "
             "erodes trust in the whole suite if left unaddressed, because people stop believing a 'fail' means "
             "a real problem."
         ),
         practice_type='reflect',
         practice_task=(
             "A test in your project passes 8/10 runs with no code changes in between. What would you actually "
             "DO before deciding whether to trust or distrust that test?"
         ),
         hint='Give concrete investigation steps, not just "mark it flaky".',
         source_note='Experiences of Test Automation (Fewster & Graham)'),

    # ---------------- Level 3: Automation Developer ----------------
    dict(level=3, order=1, topic='Page Object Model',
         explanation=(
             "Page Object Model (POM) puts every locator and action for one page into a single class — e.g. a "
             "LoginPage with enter_username(), enter_password(), click_login(). Tests then call these readable "
             "methods instead of repeating raw locators everywhere. When the login button's locator changes, you "
             "fix it in exactly ONE place: the LoginPage class — not in every test that happens to log in."
         ),
         practice_type='file', practice_file='pages/{slug}_home_page.py', practice_pattern='def is_loaded',
         practice_task=(
             "Open your home page object in Code Studio and add this method to its class:\n\n"
             "    def is_loaded(self):\n"
             "        return self.page.url is not None\n\n"
             "This is a page-specific check that belongs on the Page Object, not in a test. Save, then click "
             "\"Check my work\"."
         ),
         hint='The method must be named exactly is_loaded inside your home page class.',
         source_note='Complete Guide to Test Automation; Experiences of Test Automation'),

    dict(level=3, order=2, topic='Fixtures & Setup/Teardown',
         explanation=(
             "A fixture prepares something a test needs — opening the browser, logging in, creating test data — "
             "before the test runs, and cleans it up afterward (closing the browser), even if the test fails. "
             "In Pytest this typically lives in conftest.py and is shared across many tests, so setup code is "
             "written once instead of being copy-pasted into every test function."
         ),
         practice_type='file', practice_file='conftest.py', practice_pattern='def base_url',
         practice_task=(
             "In conftest.py, add a new fixture:\n\n"
             "    @pytest.fixture\n"
             "    def base_url():\n"
             "        from config.settings import BASE_URL\n"
             "        return BASE_URL\n\n"
             "Save, then click \"Check my work\"."
         ),
         hint='conftest.py must contain a function named exactly base_url.',
         source_note='Automate the Boring Stuff with Python; Complete Guide to Test Automation'),

    dict(level=3, order=3, topic='Reusable Components & DRY',
         explanation=(
             "DRY means Don't Repeat Yourself. If ten tests all need to log in first, write ONE reusable "
             "login function or component and call it from all ten — instead of copy-pasting the same five "
             "login steps into every test. The payoff: when the login screen changes, you fix one function, "
             "and all ten tests are automatically fixed with it."
         ),
         practice_type='file', practice_file='utilities/logger.py', practice_pattern='def log_step',
         practice_task=(
             "In utilities/logger.py, add a small reusable helper:\n\n"
             "    def log_step(message):\n"
             "        logger.info(message)\n\n"
             "Any test can now call log_step(...) instead of repeating logging.info(...) everywhere. Save, "
             "then click \"Check my work\"."
         ),
         hint='utilities/logger.py must contain a function named exactly log_step.',
         source_note='"50 Things Every Automation Engineer Should Know"; general clean-code practice noted in the digests'),

    dict(level=3, order=4, topic='Data-Driven Testing',
         explanation=(
             "Instead of writing one near-identical test per input (20 separate tests for 20 usernames), a "
             "data-driven test runs the SAME test logic once per row of a data set — a list, CSV, or database "
             "table. Adding a new test case then means adding one row of data, not writing and maintaining an "
             "entire new test function."
         ),
         practice_type='file', practice_file='tests/test_{slug}_smoke.py', practice_pattern='parametrize',
         practice_task=(
             "In your test file, add this data-driven test using Pytest's parametrize:\n\n"
             "    import pytest\n\n"
             "    @pytest.mark.parametrize(\"path\", [\"/\", \"/about\"])\n"
             "    def test_paths_resolve(path):\n"
             "        assert path.startswith(\"/\")\n\n"
             "Save, then click \"Check my work\"."
         ),
         hint='The file must contain the word "parametrize".',
         source_note='Data-driven testing patterns noted across the digested reference books'),

    dict(level=3, order=5, topic='Folder & File Architecture',
         explanation=(
             "A maintainable framework separates concerns into clear folders: pages/ (Page Objects), tests/ "
             "(the actual test files), test_data/ (data sets), utilities/ (shared helpers), config/ (settings "
             "per environment), reports/ (output). This structure is what lets a new team member find things "
             "quickly, and it is the direct foundation for later CI/CD integration."
         ),
         practice_type='reflect',
         practice_task=(
             "If your project also needed API testing added to this same framework, which NEW top-level folder "
             "would you create, and what files would go inside it?"
         ),
         hint='Name the folder and at least one concrete file that would live inside it.',
         source_note='Experiences of Test Automation; Complete Guide to Test Automation'),

    # ---------------- Level 4: Senior Automation Engineer ----------------
    dict(level=4, order=1, topic='API + UI Hybrid Automation',
         explanation=(
             "UI automation is slow and more fragile than a direct API call. A hybrid approach uses fast API "
             "calls to set up state you don't actually care about testing right now (e.g. creating a user, "
             "adding items to a cart), and only drives the UI for the specific feature under test. This cuts "
             "total test time dramatically and removes flakiness from unrelated UI steps you didn't need anyway."
         ),
         practice_type='reflect',
         practice_task=(
             "Pick one UI flow in your project that needs some setup first (e.g. a logged-in user, existing "
             "data). Which part would you set up via API instead of clicking through the UI, and why?"
         ),
         hint='Name the specific setup step and the API call that could replace the UI clicks for it.',
         source_note='API Testing module patterns; "50 Things Every Automation Engineer Should Know"'),

    dict(level=4, order=2, topic='Parallel & Cross-Browser Execution',
         explanation=(
             "Running tests one-by-one on a single browser is slow, and only proves the app works in THAT one "
             "browser. Running tests in parallel (multiple workers at once) cuts total run time; running the "
             "same suite across Chromium/Firefox/WebKit catches browser-specific bugs. Both require tests to be "
             "independent — no two tests should read or write the same shared record — or parallel runs will "
             "produce random, hard-to-explain failures."
         ),
         practice_type='file', practice_file='pytest.ini', practice_pattern='markers',
         practice_task=(
             "In pytest.ini, register a custom marker so tests can be grouped and run selectively (a first step "
             "toward safe parallel/selective execution):\n\n"
             "    [pytest]\n"
             "    markers =\n"
             "        smoke: fast checks safe to run in parallel\n\n"
             "Save, then click \"Check my work\"."
         ),
         hint='pytest.ini must contain the word "markers".',
         source_note='Experiences of Test Automation; Appium/cross-platform notes from the digested books'),

    dict(level=4, order=3, topic='CI/CD Integration',
         explanation=(
             "Running automation manually on your own laptop, 'when you remember to', misses regressions until "
             "someone happens to run it. Wiring tests into CI/CD — on every pull request, or nightly — runs them "
             "automatically, fails the build on a real regression, and gets results to the team fast. This turns "
             "automation from a side activity into an actual safety net for the codebase."
         ),
         practice_type='reflect',
         practice_task=(
             "Write the exact pytest command you would put in a CI pipeline step to run your suite and produce "
             "a junit/allure report, and say WHEN it should trigger (every PR? nightly? both?)."
         ),
         hint='Give a real runnable command (pytest ... --junitxml=... or similar) plus the trigger timing.',
         source_note='Automated Defect Prevention (CI/CD and governance chapters)'),

    dict(level=4, order=4, topic='Debugging Failed Automation — Finding the Real Root Cause',
         explanation=(
             "Not every failing test means a real application bug. Common causes, roughly in order of "
             "likelihood: a locator that silently changed, a timing/wait issue, stale or bad test data, an "
             "environment problem (wrong URL, a dependent service down) — and only then, a genuine defect. "
             "Before reporting a bug, check the screenshot/trace/logs and rule out the other categories first."
         ),
         practice_type='reflect',
         practice_task=(
             "One of your tests fails with 'element not found', but the feature works fine when you check it "
             "manually. List the first THREE things you would check, in order, before reporting a bug."
         ),
         hint='Give three concrete, ordered checks — not just "investigate more".',
         source_note='Automated Defect Prevention; AI Debugger root-cause categories (digest batches 1 & 3)'),

    dict(level=4, order=5, topic='Logging & Reporting at Scale',
         explanation=(
             "As a suite grows to hundreds of tests, a raw pass/fail count stops being useful on its own. Good "
             "reporting (e.g. Allure) groups failures by likely category, tracks flaky tests over time, and "
             "attaches logs/screenshots/traces per failure — so a human can triage a failed run in minutes "
             "instead of re-running everything manually to see what actually happened."
         ),
         practice_type='reflect',
         practice_task=(
             "Your suite has 300 tests and 12 failed overnight. What is the FIRST thing you'd look at in the "
             "report to decide which of the 12 to investigate first?"
         ),
         hint='Name a specific report feature/grouping, not just "look at the failures".',
         source_note='Reporting/Allure patterns noted across the digested reference books'),

    # ---------------- Level 5: Automation Architect ----------------
    dict(level=5, order=1, topic='Framework Selection & Architecture Decision Records (ADR)',
         explanation=(
             "An Architect doesn't pick a framework just because it's popular — they document WHY: the "
             "project's actual requirements, the alternatives considered, why those alternatives were rejected, "
             "and the limitations of the choice made. This record (an ADR) lets a future team member — or "
             "future you — understand the reasoning months later, instead of inheriting an unexplained decision."
         ),
         practice_type='reflect',
         practice_task=(
             "Write a short ADR for your own project's stack choice: the chosen stack, one alternative you "
             "rejected, why you rejected it, and one limitation of your final choice."
         ),
         hint='Cover all four parts: chosen stack, a rejected alternative, why rejected, and a known limitation.',
         source_note="Experiences of Test Automation (Fewster & Graham); this platform's own Architecture Decision Record feature"),

    dict(level=5, order=2, topic='Scalability & Maintainability',
         explanation=(
             "A framework that works fine for 20 tests can collapse under 2000 if it wasn't designed for scale: "
             "shared test data colliding, no parallelization support, locators duplicated everywhere instead of "
             "centralised. An Architect designs for the suite the project WILL have in a year — without "
             "over-engineering for scale that may never come."
         ),
         practice_type='reflect',
         practice_task=(
             "If your project's suite grows from 20 to 2000 tests next year, what is the FIRST architectural "
             "weakness in your current setup that would start to hurt, and how would you fix it ahead of time?"
         ),
         hint='Name one concrete weakness (duplication, shared data, etc.) and a concrete fix.',
         source_note='Experiences of Test Automation; Automated Defect Prevention (infrastructure maturity tiers)'),

    dict(level=5, order=3, topic='Governance & Standards',
         explanation=(
             "As more people contribute automation, an Architect sets shared standards: naming conventions, "
             "where new Page Objects go, how test data is managed, what must be reviewed before merging, and "
             "who can approve framework-level changes. Without this, a framework slowly becomes inconsistent "
             "and hard for anyone but its original author to maintain."
         ),
         practice_type='reflect',
         practice_task=(
             "Write one naming-convention rule and one code-review rule you would enforce for anyone adding "
             "automation to your project."
         ),
         hint='Give one concrete naming rule AND one concrete review rule — both required.',
         source_note='Automated Defect Prevention (governance and process chapters)'),

    dict(level=5, order=4, topic='Test Oracle Strategy at Scale',
         explanation=(
             "An Architect decides, project-wide, what KINDS of oracles the team relies on and where: true "
             "oracles for critical calculations (e.g. payments), heuristic oracles for lower-risk checks, and "
             "explicitly documents where no reliable oracle exists yet — meaning an automated 'pass' there "
             "should not be fully trusted without an added human review step."
         ),
         practice_type='reflect',
         practice_task=(
             "Name the single highest-risk feature in your project. What oracle strategy (true vs heuristic) "
             "would you insist on for it, and why?"
         ),
         hint='Name the actual feature and justify true-vs-heuristic by its business risk.',
         source_note='A Course on Software Test Automation Design (Hoffman & Kaner)'),

    dict(level=5, order=5, topic='Mentoring & Code Review',
         explanation=(
             "An Architect's job isn't only writing the best code themselves — it's making sure the whole team "
             "can write good automation without needing them for every decision. That means reviewing others' "
             "Page Objects and tests, explaining WHY a change matters rather than just demanding it, and "
             "gradually handing off decisions as team members prove they understand the reasoning — the exact "
             "same principle this Mentor has followed with you throughout this course."
         ),
         practice_type='reflect',
         practice_task=(
             "A junior engineer submits a fragile, deeply-nested XPath locator in a PR for your project. Write "
             "the actual review comment you would leave them — one that teaches, not just corrects."
         ),
         hint='Write a real review comment: explain WHY it is fragile and suggest the better alternative.',
         source_note="Synthesized from the digested teaching-methodology material and this Mentor's own operating principle"),
]


def sync_lessons():
    """Idempotent: create/update every Lesson row from LESSONS above."""
    from .models import Lesson
    for data in LESSONS:
        Lesson.objects.update_or_create(level=data['level'], order=data['order'], defaults=data)
