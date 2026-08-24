"""
Passwords and tokens. Small surface, but it is the surface that decides whether
someone is who they claim to be, so it gets its own file.
"""

from .base import AppTestCase  # imported first: sets the test environment
from backend import auth


class PasswordTests(AppTestCase):
    def test_a_correct_password_verifies(self):
        stored = auth.hash_password("correct horse battery staple")
        self.assertTrue(auth.verify_password("correct horse battery staple", stored))

    def test_a_wrong_password_is_rejected(self):
        stored = auth.hash_password("correct horse battery staple")
        self.assertFalse(auth.verify_password("Correct Horse Battery Staple", stored))

    def test_the_same_password_hashes_differently_each_time(self):
        """A per-hash salt means two identical passwords never collide on disk."""
        one = auth.hash_password("same")
        two = auth.hash_password("same")
        self.assertNotEqual(one, two)
        self.assertTrue(auth.verify_password("same", one))
        self.assertTrue(auth.verify_password("same", two))

    def test_the_stored_hash_records_its_own_cost(self):
        # The iteration count lives in the string, which is what lets the cost be
        # raised later without invalidating existing hashes.
        stored = auth.hash_password("x")
        self.assertTrue(stored.startswith("pbkdf2_sha256${}$".format(auth.PBKDF2_ITERATIONS)))

    def test_a_malformed_hash_verifies_false_rather_than_raising(self):
        self.assertFalse(auth.verify_password("anything", "not-a-valid-hash"))
        self.assertFalse(auth.verify_password("anything", ""))


class TokenTests(AppTestCase):
    def test_a_token_round_trips_its_claims(self):
        token = auth.create_token(42, "organiser")
        payload = auth.decode_token(token)
        self.assertEqual("42", payload["sub"])
        self.assertEqual("organiser", payload["role"])

    def test_a_tampered_token_does_not_decode(self):
        token = auth.create_token(42, "customer")
        self.assertIsNone(auth.decode_token(token + "x"))

    def test_garbage_does_not_decode(self):
        self.assertIsNone(auth.decode_token("not.a.jwt"))
