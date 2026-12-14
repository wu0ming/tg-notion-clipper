import unittest

from app import _safe_failure


class TestSafeFailure(unittest.TestCase):
    def test_traceback_and_known_message_exclude_private_value(self):
        try:
            int("secret-private-value")
        except ValueError as exc:
            result = _safe_failure(exc)
        self.assertIn("ValueError: invalid literal for int() with base 10: [redacted]", result)
        self.assertIn("test_safe_failure.py:", result)
        self.assertNotIn("secret-private-value", result)

    def test_unknown_message_and_chained_exception_are_redacted(self):
        try:
            try:
                raise ValueError("private input and token")
            except ValueError as exc:
                raise RuntimeError("private request URL") from exc
        except RuntimeError as exc:
            result = _safe_failure(exc)
        self.assertIn("RuntimeError: [redacted]", result)
        self.assertIn("ValueError: [redacted]", result)
        self.assertNotIn("private", result)


if __name__ == "__main__":
    unittest.main()
