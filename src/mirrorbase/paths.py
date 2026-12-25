"""Which paths are tests, used for ranking and to skip embedding."""

import re

_TEST_PATH = re.compile(
    r"(^|/)(__tests__|__mocks__|tests?|spec|e2e|fixtures?)/|\.(test|spec|stories)\.[a-z]+$|Tests?\.(java|kt)$"
)


def is_test_path(path: str) -> bool:
    return _TEST_PATH.search(path) is not None
