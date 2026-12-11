"""Rule-based AI Architecture Expert — recommends a stack by project type, no LLM call."""

RECOMMENDATIONS = {
    'Web': dict(
        framework='Playwright', language='Python', test_runner='Pytest',
        architecture_pattern='Page Object Model', reporting_tool='Allure',
        reasoning=(
            'Playwright automates real browsers with built-in auto-waiting, so tests are less flaky than '
            'older WebDriver-based tools. Python is the most beginner-friendly language for writing and '
            'reading automation code. Pytest gives clean fixtures and parameterised tests. Page Object Model '
            'keeps locators and page logic separate from test logic, so a UI change only needs one file updated.'
        ),
        alternatives=(
            'Selenium is older and more widely documented but needs extra wait-handling and driver management. '
            'Cypress is JavaScript-only and runs inside the browser, which limits multi-tab/multi-origin testing.'
        ),
        limitations='Playwright does not test native mobile apps; revisit this stack if the project adds a mobile app.'),
    'Mobile': dict(
        framework='Appium', language='Python', test_runner='Pytest',
        architecture_pattern='Page Object Model (Screen Object)', reporting_tool='Allure',
        reasoning=(
            'Appium is the standard cross-platform tool for automating Android and iOS apps using the same '
            'WebDriver protocol most automation engineers already know. Python + Pytest keeps the same '
            'ecosystem as web automation if this project also has a web app.'
        ),
        alternatives='Espresso (Android-only) and XCUITest (iOS-only) are faster but platform-specific and need native language knowledge (Kotlin/Swift).',
        limitations='Appium needs real devices or emulators/simulators set up and is generally slower than native frameworks.'),
    'Desktop': dict(
        framework='Pywinauto', language='Python', test_runner='Pytest',
        architecture_pattern='Page Object Model (Window Object)', reporting_tool='Allure',
        reasoning='Pywinauto automates native Windows UI elements directly and pairs naturally with the same Python/Pytest stack used elsewhere in this platform.',
        alternatives='FlaUI (built on Windows UI Automation, C#-based) is more robust for modern WPF/UWP apps but requires .NET.',
        limitations='Desktop automation is OS-specific; a Mac or Linux desktop app needs a different tool entirely.'),
    'API / Backend': dict(
        framework='Playwright (API testing mode)', language='Python', test_runner='Pytest',
        architecture_pattern='Client/Service Object Model', reporting_tool='Allure',
        reasoning='No browser is needed for pure API testing — Playwright\'s API request context (or plain `requests`) combined with Pytest fixtures for auth/setup keeps this lightweight and fast.',
        alternatives='REST Assured is popular but Java-based; Postman/Newman is good for manual exploration but weaker for structured, maintainable suites.',
        limitations='If the project later adds a UI, this stack should be extended rather than replaced, since Playwright already covers both.'),
    'Hybrid': dict(
        framework='Playwright + Appium', language='Python', test_runner='Pytest',
        architecture_pattern='Hybrid Page Object Model', reporting_tool='Allure',
        reasoning='A hybrid project (web + mobile, or web + API) benefits from one language and one test runner across both tools, so engineers do not context-switch between ecosystems.',
        alternatives='Keeping fully separate frameworks per platform is simpler at first but duplicates fixtures, reporting and CI setup.',
        limitations='Requires a slightly more disciplined folder structure to keep web and mobile page objects from colliding.'),
    'Data / ETL': dict(
        framework='Pytest + SQL validation', language='Python', test_runner='Pytest',
        architecture_pattern='Data Validation Pipeline', reporting_tool='Allure',
        reasoning='ETL/data projects are mostly validated by querying source and target data stores and comparing row counts, checksums or sampled values, not by driving a UI.',
        alternatives='Great Expectations is a dedicated data-quality framework worth adopting once the suite grows large.',
        limitations='Does not cover any UI the data platform might also expose — add a UI framework for that layer if needed.'),
}

DEFAULT_TYPE = 'Web'


def recommend(workspace):
    return dict(RECOMMENDATIONS.get(workspace.project.project_type, RECOMMENDATIONS[DEFAULT_TYPE]))


# Keyed by AutomationWorkspace.APP_TYPES codes (Mentor's multi-select), not projects.Project.project_type.
APP_TYPE_RECOMMENDATIONS = {
    'Web': RECOMMENDATIONS['Web'],
    'Mobile': RECOMMENDATIONS['Mobile'],
    'Desktop': RECOMMENDATIONS['Desktop'],
    'API': RECOMMENDATIONS['API / Backend'],
    'Hybrid': RECOMMENDATIONS['Hybrid'],
    'PWA': dict(
        framework='Playwright', language='Python', test_runner='Pytest',
        architecture_pattern='Page Object Model', reporting_tool='Allure',
        reasoning=('A PWA is still a web app at heart, so the same Playwright + Python + Pytest stack applies. '
                   'Playwright can also emulate offline mode and check the service worker/manifest, which a plain '
                   'web stack would miss.'),
        alternatives='Lighthouse CI is worth adding alongside this for PWA-specific installability/offline scoring.',
        limitations='This stack checks behaviour, not performance/installability scoring — pair it with Lighthouse CI for that.'),
    'Embedded': dict(
        framework='Pytest + hardware-in-the-loop harness', language='Python', test_runner='Pytest',
        architecture_pattern='Hardware Abstraction Layer', reporting_tool='Allure',
        reasoning=('Embedded/IoT devices are usually tested through a serial/MQTT/REST interface the firmware '
                   'exposes, with Python driving the harness and asserting on device responses or sensor readback.'),
        alternatives='Vendor-specific test rigs (e.g. Robot Framework with hardware libraries) can be more turnkey but lock you into that vendor.',
        limitations='Real hardware-in-the-loop testing needs physical device access or a simulator — this stack does not provide one by itself.'),
    'AI_ML': dict(
        framework='Pytest + model-output assertions', language='Python', test_runner='Pytest',
        architecture_pattern='Model Contract Testing', reporting_tool='Allure',
        reasoning=('AI/ML-driven features are usually tested by asserting on output ranges, confidence thresholds, '
                   'or known input/output pairs (golden datasets), since exact output matching is rarely reliable.'),
        alternatives='Deepchecks or Great Expectations add real rigor for data/model validation once the test surface grows.',
        limitations='This covers "does the feature behave as contracted", not model accuracy/evaluation metrics.'),
}


def recommend_for_app_types(app_types):
    """Used by the AI Automation Mentor (multi-select app_types), unlike recommend() above which Direct Mode uses."""
    types = app_types or ['Web']
    if 'Web' in types and 'Mobile' in types:
        return dict(APP_TYPE_RECOMMENDATIONS['Hybrid'])
    for t in types:
        if t in APP_TYPE_RECOMMENDATIONS:
            return dict(APP_TYPE_RECOMMENDATIONS[t])
    return dict(APP_TYPE_RECOMMENDATIONS['Web'])
