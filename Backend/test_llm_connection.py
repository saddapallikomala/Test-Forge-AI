#!/usr/bin/env python3
"""Smoke test for Gemini LLM connectivity.

This script checks that the backend can load the configured Gemini model and
make a tiny live request. It is intentionally minimal so rate-limit or key
configuration issues surface quickly.
"""

import os
import sys
import unittest


CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
if CURRENT_DIR not in sys.path:
	sys.path.insert(0, CURRENT_DIR)


from app.config import Config  # noqa: E402


class TestLLMConnection(unittest.TestCase):
	def test_model_is_configured(self):
		self.assertTrue(
			Config.GEMINI_MODEL_NAME,
			"GEMINI_MODEL_NAME is not configured",
		)
		self.assertTrue(
			Config.llm is not None,
			"LLM client is not initialized",
		)

	def test_key_pool_is_available(self):
		key_pool = getattr(Config.llm, "_entries", None)
		self.assertIsInstance(key_pool, list, "LLM key pool is missing")
		self.assertGreater(
			len(key_pool),
			0,
			"No API keys were loaded. Set GOOGLE_API_KEYS or GOOGLE_API_KEY.",
		)

	def test_live_invoke_returns_text(self):
		response = Config.llm.invoke("Reply with exactly: OK")
		content = getattr(response, "content", "").strip()

		self.assertTrue(content, "LLM returned an empty response")
		self.assertIn(
			"OK",
			content.upper(),
			f"Unexpected response text: {content}",
		)


if __name__ == "__main__":
	unittest.main(verbosity=2)
