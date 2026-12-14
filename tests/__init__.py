"""Marks tests as a package so modules can import shared helpers.

Without this, `from tests.test_split_service import FakeProvider` fails with
"ModuleNotFoundError: No module named 'tests'".
"""
